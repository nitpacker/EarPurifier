"""
EarPurifier - Streaming Overlapped-Window Local Separator.

Processes long audio files in bounded-RAM 5-minute overlapped windows with:
- Pass-0 streaming global peak scan (uniform scaling; zero quiet-chunk gain drops)
- Exact rational resampling (e.g. 48 kHz -> 44.1 kHz via 147/160 polyphase filter)
- STFT context padding outside raised-cosine crossfade overlap zones
- Single model load with upstream precision/autocast parity
- Direct incremental FLAC output via soundfile (Binding Rule #21 compliant past 4 GiB)
- Deduplicated, strictly monotonic `EP_PROGRESS: N%` stdout telemetry
"""

import argparse
import contextlib
import gc
import inspect
import logging
import math
import os
import sys
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

DEFAULT_CHUNK_SEC = 300.0
DEFAULT_FADE_SEC = 2.0
DEFAULT_PAD_SEC = 2.0
DEFAULT_MIN_TAIL_SEC = 30.0
PEAK_SCAN_BLOCK_FRAMES = 1_000_000
MAX_INPUT_PEAK = 0.9


def _align_down(frames: int, unit: int) -> int:
    if frames <= 0:
        return 0
    if unit <= 1:
        return frames
    aligned = (frames // unit) * unit
    return aligned if aligned > 0 else unit


def compute_chunk_plan(
    total_frames: int,
    in_sr: int,
    target_sr: int,
    chunk_sec: float = DEFAULT_CHUNK_SEC,
    fade_sec: float = DEFAULT_FADE_SEC,
    pad_sec: float = DEFAULT_PAD_SEC,
    min_tail_sec: float = DEFAULT_MIN_TAIL_SEC,
) -> List[Dict[str, Any]]:
    """
    Computes an exact, drift-free overlapped-window chunk plan in input frames
    and corresponding resampled output frames.

    Interior boundaries, fades, and pads are aligned to the rational downsampling
    factor `down = in_sr // gcd(target_sr, in_sr)` so resampled pad/fade lengths
    are exact integers with zero fractional-sample drift. Any trailing remainder
    shorter than `min_tail_sec` is merged into the preceding chunk.
    """
    if total_frames <= 0:
        return []
    if in_sr <= 0 or target_sr <= 0:
        raise ValueError(f"Sample rates must be positive (got in_sr={in_sr}, target_sr={target_sr})")

    g = math.gcd(int(target_sr), int(in_sr))
    up = int(target_sr) // g
    down = int(in_sr) // g

    chunk_frames = max(down, _align_down(int(round(chunk_sec * in_sr)), down))
    fade_frames = _align_down(int(round(fade_sec * in_sr)), down) if fade_sec > 0 else 0
    pad_frames = _align_down(int(round(pad_sec * in_sr)), down) if pad_sec > 0 else 0
    min_tail_frames = max(0, int(round(min_tail_sec * in_sr)))

    # Ensure fade never exceeds 1/4 of chunk so step stays strictly positive
    if fade_frames > chunk_frames // 4:
        fade_frames = _align_down(chunk_frames // 4, down) if (chunk_frames // 4) >= down else 0

    spans: List[Tuple[int, int]] = []
    if total_frames <= chunk_frames:
        spans.append((0, total_frames))
    else:
        u_start = 0
        while u_start < total_frames:
            u_end = u_start + chunk_frames
            if u_end >= total_frames:
                spans.append((u_start, total_frames))
                break
            remaining = total_frames - u_end
            if remaining < min_tail_frames:
                spans.append((u_start, total_frames))
                break
            spans.append((u_start, u_end))
            u_start = u_end - fade_frames

    fade_frames_out = (fade_frames * up) // down
    plan: List[Dict[str, Any]] = []
    total_chunks = len(spans)
    for idx, (u_start, u_end) in enumerate(spans):
        left_pad = min(pad_frames, u_start)
        right_pad = min(pad_frames, total_frames - u_end)
        if right_pad > 0 and down > 1 and (right_pad % down) != 0:
            right_pad = (right_pad // down) * down
        if left_pad > 0 and down > 1 and (left_pad % down) != 0:
            left_pad = (left_pad // down) * down

        read_start = u_start - left_pad
        read_end = u_end + right_pad
        left_pad_out = (left_pad * up) // down
        right_pad_out = (right_pad * up) // down

        plan.append({
            "index": idx,
            "u_start": u_start,
            "u_end": u_end,
            "read_start": read_start,
            "read_end": read_end,
            "left_pad": left_pad,
            "right_pad": right_pad,
            "left_pad_out": left_pad_out,
            "right_pad_out": right_pad_out,
            "fade_frames_out": fade_frames_out,
            "is_first": idx == 0,
            "is_last": idx == total_chunks - 1,
        })
    return plan


def compute_scale_factors(global_peak: float) -> Tuple[float, float]:
    """
    Computes uniform (in_scale, out_scale) from the whole-file peak amplitude.
    Always returns `out_scale = 1.0` to prevent both quiet-chunk attenuation
    and PCM_16 digital hard-clipping on full-scale mastered audio.
    """
    if global_peak > MAX_INPUT_PEAK:
        return (MAX_INPUT_PEAK / float(global_peak), 1.0)
    return (1.0, 1.0)


def raised_cosine_curves(fade_len: int):
    """Returns (fade_out, fade_in) 1D float32 arrays summing identically to 1.0."""
    import numpy as np

    if fade_len <= 0:
        empty = np.zeros((0,), dtype=np.float32)
        return empty, empty
    if fade_len == 1:
        half = np.array([0.5], dtype=np.float32)
        return half, half.copy()
    t = np.linspace(0.0, 1.0, fade_len, dtype=np.float32)
    fade_in = (0.5 * (1.0 - np.cos(np.pi * t))).astype(np.float32)
    fade_out = (1.0 - fade_in).astype(np.float32)
    return fade_out, fade_in


def scan_global_peak(input_path: str, block_frames: int = PEAK_SCAN_BLOCK_FRAMES) -> Tuple[float, int, int, int]:
    """
    Pass-0 streaming peak scan in bounded-RAM blocks (~8 MB for 1M stereo float32 frames).
    Returns (global_peak, total_frames, sample_rate, channels).
    """
    import numpy as np
    import soundfile as sf

    global_peak = 0.0
    total_frames = 0
    with sf.SoundFile(input_path, mode="r") as f:
        in_sr = int(f.samplerate)
        channels = int(f.channels)
        for block in f.blocks(blocksize=block_frames, dtype="float32", always_2d=True):
            if block.size == 0:
                continue
            total_frames += int(block.shape[0])
            abs_block = np.abs(block)
            block_peak = float(np.max(abs_block))
            if not math.isfinite(block_peak):
                finite_vals = abs_block[np.isfinite(abs_block)]
                block_peak = float(np.max(finite_vals)) if finite_vals.size > 0 else 0.0
            if block_peak > global_peak:
                global_peak = block_peak
    return global_peak, total_frames, in_sr, channels


def ensure_stereo_frames(audio_2d):
    """Normalizes (frames, channels) audio array to stereo (frames, 2) float32."""
    import numpy as np

    arr = np.asarray(audio_2d, dtype=np.float32)
    if arr.ndim == 1:
        arr = np.stack([arr, arr], axis=1)
    elif arr.shape[1] == 1:
        arr = np.repeat(arr, 2, axis=1)
    elif arr.shape[1] > 2:
        arr = arr[:, :2]
    return np.ascontiguousarray(arr, dtype=np.float32)


def resample_window(audio_frames_2d, in_sr: int, target_sr: int):
    """
    Resamples (frames, channels) float32 audio from `in_sr` to `target_sr` using
    exact rational polyphase filtering (`scipy.signal.resample_poly`).
    """
    import numpy as np

    if in_sr == target_sr or audio_frames_2d.shape[0] == 0:
        return np.asarray(audio_frames_2d, dtype=np.float32)

    from scipy.signal import resample_poly

    g = math.gcd(int(target_sr), int(in_sr))
    up = int(target_sr) // g
    down = int(in_sr) // g
    resampled = resample_poly(audio_frames_2d, up, down, axis=0)
    return np.ascontiguousarray(resampled, dtype=np.float32)


def get_autocast_context_factory(sep: Any, mi: Any) -> Callable[[], Any]:
    """
    Matches upstream `audio_separator.separator.separator` precision handling:
    returns a factory yielding `torch.amp.autocast_mode.autocast(device_type)`
    when `sep.effective_precision` is AUTOCAST on a supported device, or
    `contextlib.nullcontext` otherwise.
    """
    effective_precision = getattr(sep, "effective_precision", None)
    autocast_token = None
    try:
        from audio_separator.separator.execution_policy import AUTOCAST
        autocast_token = AUTOCAST
    except Exception:
        autocast_token = "autocast"

    is_autocast = (
        effective_precision == autocast_token
        or str(effective_precision).lower() == "autocast"
        or (effective_precision is None and bool(getattr(sep, "use_autocast", False)))
    )
    if not is_autocast:
        return contextlib.nullcontext

    inference_device = getattr(mi, "torch_device", getattr(sep, "torch_device", None))
    inference_device_type = (
        getattr(inference_device, "type", str(inference_device))
        if inference_device is not None
        else "cpu"
    )
    if inference_device_type == "privateuseone":
        return contextlib.nullcontext

    try:
        import torch.amp.autocast_mode as autocast_mode
        return lambda: autocast_mode.autocast(inference_device_type)
    except Exception:
        return contextlib.nullcontext


def _normalize_vocals_output(arr, expected_samples: int):
    """Normalizes model output tensor/array to shape (2, expected_samples) float32."""
    import numpy as np

    if hasattr(arr, "detach"):
        arr = arr.detach().cpu().numpy()
    out = np.asarray(arr, dtype=np.float32)
    if out.ndim == 3 and out.shape[0] == 1:
        out = out[0]
    if out.ndim == 1:
        out = np.stack([out, out], axis=0)
    elif out.ndim == 2 and out.shape[0] != 2 and out.shape[1] == 2:
        out = out.T
    if out.ndim != 2 or out.shape[0] != 2:
        raise RuntimeError(f"Unexpected demix output shape: {out.shape}")

    cur_len = int(out.shape[1])
    if cur_len < expected_samples:
        pad_width = expected_samples - cur_len
        out = np.pad(out, ((0, 0), (0, pad_width)), mode="constant")
    elif cur_len > expected_samples:
        out = out[:, :expected_samples]
    return np.ascontiguousarray(out, dtype=np.float32)


def demix_vocals_chunk(
    mi: Any,
    mix_2d,
    target_sr: int,
    autocast_ctx_factory: Callable[[], Any] = contextlib.nullcontext,
):
    """
    Runs a single chunk `(2, N)` through `mi.demix(...)` and returns the Vocals
    stem as `(2, N)` float32, enforcing:
    - `MDXSeparator` primary stem guard (`primary_stem_name.lower() == "vocals"`)
      so Pass 2 (`is_match_mix=True`) is never needlessly executed.
    - `MDXCSeparator` `override_model_segment_size` signature check and
      case-insensitive `"Vocals"` stem extraction.
    """
    expected_samples = int(mix_2d.shape[1])
    demix_fn = mi.demix
    try:
        params = inspect.signature(demix_fn).parameters
    except (TypeError, ValueError):
        params = {}

    accepts_segment_override = "override_model_segment_size" in params
    is_mdxc_class = (
        accepts_segment_override
        or type(mi).__name__ == "MDXCSeparator"
        or hasattr(mi, "model_data_cfgdict")
    )
    primary_stem = str(getattr(mi, "primary_stem_name", "") or "")

    if not is_mdxc_class:
        if primary_stem.lower() != "vocals":
            raise RuntimeError(
                f"Streaming MDX separation requires primary_stem_name='Vocals', "
                f"got '{primary_stem or 'unknown'}'."
            )

    with autocast_ctx_factory():
        if accepts_segment_override:
            if hasattr(mi, "_use_model_segment_override"):
                override = bool(mi._use_model_segment_override(expected_samples / float(target_sr)))
            else:
                override = bool(getattr(mi, "override_model_segment_size", False))
            raw_source = demix_fn(mix_2d, override_model_segment_size=override)
        else:
            raw_source = demix_fn(mix_2d)

    if isinstance(raw_source, dict):
        vocals_arr = None
        for key, val in raw_source.items():
            if str(key).lower() == "vocals":
                vocals_arr = val
                break
        if vocals_arr is None and primary_stem and primary_stem in raw_source and primary_stem.lower() == "vocals":
            vocals_arr = raw_source[primary_stem]
        if vocals_arr is None:
            raise RuntimeError(
                f"Vocals stem not found in demix output keys: {list(raw_source.keys())}"
            )
        return _normalize_vocals_output(vocals_arr, expected_samples)

    if primary_stem and primary_stem.lower() != "vocals":
        raise RuntimeError(
            f"Expected Vocals stem from model, but primary_stem_name is '{primary_stem}'."
        )
    return _normalize_vocals_output(raw_source, expected_samples)


class MonotonicProgressEmitter:
    """Tracks weighted multi-chunk progress and emits deduplicated `EP_PROGRESS: N%` lines."""

    def __init__(self, chunk_weights: List[float], emit_fn: Optional[Callable[[int], None]] = None):
        total = float(sum(max(1.0, w) for w in chunk_weights)) if chunk_weights else 1.0
        self._weights = [max(1.0, w) / total for w in chunk_weights] if chunk_weights else [1.0]
        self._cum_before: List[float] = []
        acc = 0.0
        for w in self._weights:
            self._cum_before.append(acc)
            acc += w
        self._emit_fn = emit_fn or (lambda pct: print(f"EP_PROGRESS: {pct}%", flush=True))
        self.last_pct = -1
        self.current_chunk = 0

    def emit(self, pct: int) -> None:
        clamped = max(0, min(100, int(pct)))
        if clamped > self.last_pct:
            self.last_pct = clamped
            self._emit_fn(clamped)

    def set_chunk(self, chunk_idx: int) -> None:
        self.current_chunk = max(0, min(len(self._weights) - 1, int(chunk_idx)))
        pct = min(99, int(self._cum_before[self.current_chunk] * 100.0))
        self.emit(pct)

    def update_chunk_fraction(self, frac: float) -> None:
        clamped_frac = max(0.0, min(1.0, float(frac)))
        global_frac = self._cum_before[self.current_chunk] + clamped_frac * self._weights[self.current_chunk]
        pct = min(99, int(global_frac * 100.0))
        self.emit(pct)

    def make_tqdm_replacement(self) -> Callable[..., Any]:
        emitter = self

        class _ChunkTqdm:
            def __init__(self, iterable: Optional[Iterable[Any]] = None, *args, **kwargs):
                self._iterable = iterable
                total = kwargs.get("total")
                if total is None and iterable is not None:
                    try:
                        total = len(iterable)  # type: ignore[arg-type]
                    except TypeError:
                        total = None
                self.total = total
                self.n = 0

            def __iter__(self):
                if self._iterable is None:
                    return
                for item in self._iterable:
                    yield item
                    self.update(1)

            def update(self, n: int = 1) -> None:
                self.n += n
                if self.total and self.total > 0:
                    emitter.update_chunk_fraction(self.n / float(self.total))

            def close(self) -> None:
                pass

            def set_description(self, *args, **kwargs) -> None:
                pass

            def set_postfix(self, *args, **kwargs) -> None:
                pass

            def refresh(self, *args, **kwargs) -> None:
                pass

            @staticmethod
            def write(*args, **kwargs) -> None:
                pass

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc_val, exc_tb):
                self.close()
                return False

        return _ChunkTqdm


def _release_chunk_memory(mi: Any = None) -> None:
    if mi is not None and callable(getattr(mi, "clear_gpu_cache", None)):
        try:
            mi.clear_gpu_cache()
        except Exception:
            pass
    gc.collect()
    try:
        import torch
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
        elif hasattr(torch, "backends") and hasattr(torch.backends, "mps") and torch.backends.mps.is_available():
            if hasattr(torch, "mps") and hasattr(torch.mps, "empty_cache"):
                torch.mps.empty_cache()
    except Exception:
        pass


def stream_separate_file(
    input_path: str,
    output_path: str,
    model_name: str,
    model_dir: str,
    output_dir: str,
    chunk_sec: float = DEFAULT_CHUNK_SEC,
    fade_sec: float = DEFAULT_FADE_SEC,
    pad_sec: float = DEFAULT_PAD_SEC,
    min_tail_sec: float = DEFAULT_MIN_TAIL_SEC,
    separator_factory: Optional[Callable[..., Any]] = None,
    emit_fn: Optional[Callable[[int], None]] = None,
) -> str:
    """
    Runs full streaming overlapped-window vocal separation on `input_path` and
    writes 16-bit FLAC vocals to `output_path`.
    """
    import numpy as np
    import soundfile as sf

    if not os.path.isfile(input_path):
        raise FileNotFoundError(f"Input audio file not found: {input_path}")

    # Pass 0: bounded-RAM global peak scan
    global_peak, total_frames, in_sr, _in_channels = scan_global_peak(input_path)
    if total_frames <= 0:
        raise RuntimeError(f"Input audio file contains zero frames: {input_path}")
    in_scale, out_scale = compute_scale_factors(global_peak)

    # Load model once
    if separator_factory is None:
        from audio_separator.separator import Separator
        separator_factory = Separator

    sep = separator_factory(
        output_dir=output_dir,
        output_format="FLAC",
        output_single_stem="Vocals",
        model_file_dir=model_dir,
        use_soundfile=True,
        log_level=logging.INFO,
    )
    sep.load_model(model_filename=model_name)
    mi = sep.model_instance
    if mi is None:
        raise RuntimeError(f"Failed to initialize model instance for {model_name}")

    target_sr = int(getattr(mi, "sample_rate", 44100))
    plan = compute_chunk_plan(
        total_frames=total_frames,
        in_sr=in_sr,
        target_sr=target_sr,
        chunk_sec=chunk_sec,
        fade_sec=fade_sec,
        pad_sec=pad_sec,
        min_tail_sec=min_tail_sec,
    )
    if not plan:
        raise RuntimeError(f"Empty chunk plan generated for {input_path}")

    chunk_weights = [float(c["u_end"] - c["u_start"]) for c in plan]
    progress = MonotonicProgressEmitter(chunk_weights, emit_fn=emit_fn)
    progress.emit(0)

    autocast_ctx_factory = get_autocast_context_factory(sep, mi)

    # Patch tqdm on model_instance's module to emit deduplicated EP_PROGRESS lines
    mi_module = sys.modules.get(type(mi).__module__)
    had_tqdm = mi_module is not None and hasattr(mi_module, "tqdm")
    orig_tqdm = getattr(mi_module, "tqdm", None) if had_tqdm else None
    if had_tqdm:
        setattr(mi_module, "tqdm", progress.make_tqdm_replacement())

    out_dir = os.path.dirname(os.path.abspath(output_path))
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)

    prev_tail = None
    try:
        with sf.SoundFile(input_path, mode="r") as in_f, sf.SoundFile(
            output_path,
            mode="w",
            samplerate=target_sr,
            channels=2,
            subtype="PCM_16",
            format="FLAC",
        ) as out_f:
            def _write_block(block_2d) -> None:
                if block_2d.shape[1] == 0:
                    return
                clipped = np.clip(block_2d, -1.0, 1.0)
                out_f.write(np.ascontiguousarray(clipped.T, dtype=np.float32))

            for chunk in plan:
                idx = chunk["index"]
                progress.set_chunk(idx)

                read_start = chunk["read_start"]
                read_len = chunk["read_end"] - read_start
                in_f.seek(read_start)
                raw_frames = in_f.read(read_len, dtype="float32", always_2d=True)
                if raw_frames.shape[0] == 0:
                    break
                stereo_frames = ensure_stereo_frames(raw_frames)
                del raw_frames

                resampled = resample_window(stereo_frames, in_sr, target_sr)
                del stereo_frames

                # Scale uniformly by global peak before model inference
                if in_scale != 1.0:
                    resampled = resampled * np.float32(in_scale)

                mix_2d = np.ascontiguousarray(resampled.T, dtype=np.float32)
                del resampled

                vocals_2d = demix_vocals_chunk(
                    mi=mi,
                    mix_2d=mix_2d,
                    target_sr=target_sr,
                    autocast_ctx_factory=autocast_ctx_factory,
                )
                del mix_2d

                # Trim discarded STFT/resampling context pads
                n_out = int(vocals_2d.shape[1])
                left_pad_out = min(int(chunk["left_pad_out"]), n_out)
                right_pad_out = min(int(chunk["right_pad_out"]), max(0, n_out - left_pad_out))
                end_slice = n_out - right_pad_out if right_pad_out > 0 else n_out
                usable = vocals_2d[:, left_pad_out:end_slice]
                del vocals_2d

                if out_scale != 1.0:
                    usable = usable * np.float32(out_scale)

                fade_out_len = int(chunk["fade_frames_out"])

                if chunk["is_first"] and chunk["is_last"]:
                    _write_block(usable)
                elif chunk["is_first"]:
                    f_len = min(fade_out_len, usable.shape[1])
                    if f_len > 0:
                        _write_block(usable[:, :-f_len])
                        prev_tail = usable[:, -f_len:].copy()
                    else:
                        _write_block(usable)
                        prev_tail = None
                else:
                    start_after_fade = 0
                    if prev_tail is not None and prev_tail.shape[1] > 0:
                        f_len = min(prev_tail.shape[1], usable.shape[1])
                        w_out, w_in = raised_cosine_curves(f_len)
                        blended = prev_tail[:, :f_len] * w_out + usable[:, :f_len] * w_in
                        _write_block(blended)
                        del blended
                        if prev_tail.shape[1] > f_len:
                            _write_block(prev_tail[:, f_len:])
                        start_after_fade = f_len
                        prev_tail = None

                    if chunk["is_last"]:
                        _write_block(usable[:, start_after_fade:])
                    else:
                        rem_len = usable.shape[1] - start_after_fade
                        f_len = min(fade_out_len, max(0, rem_len))
                        if f_len > 0:
                            _write_block(usable[:, start_after_fade:-f_len])
                            prev_tail = usable[:, -f_len:].copy()
                        else:
                            _write_block(usable[:, start_after_fade:])
                            prev_tail = None

                del usable
                progress.update_chunk_fraction(1.0)
                _release_chunk_memory(mi)

            if prev_tail is not None and prev_tail.shape[1] > 0:
                _write_block(prev_tail)
                prev_tail = None
    finally:
        if had_tqdm and mi_module is not None:
            setattr(mi_module, "tqdm", orig_tqdm)

    progress.emit(100)
    return output_path


def _parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="EarPurifier streaming overlapped-window vocal separator")
    parser.add_argument("--input", required=True, help="Path to input audio file (FLAC/WAV)")
    parser.add_argument("--output", required=True, help="Path to output vocals FLAC file")
    parser.add_argument("--model", required=True, help="Model filename (e.g. Kim_Vocal_2.onnx)")
    parser.add_argument("--model_dir", required=True, help="Directory containing model weights")
    parser.add_argument("--output_dir", required=True, help="Working/output directory for Separator")
    parser.add_argument("--chunk_sec", type=float, default=DEFAULT_CHUNK_SEC)
    parser.add_argument("--fade_sec", type=float, default=DEFAULT_FADE_SEC)
    parser.add_argument("--pad_sec", type=float, default=DEFAULT_PAD_SEC)
    parser.add_argument("--min_tail_sec", type=float, default=DEFAULT_MIN_TAIL_SEC)
    return parser.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
    args = _parse_args(argv)
    stream_separate_file(
        input_path=args.input,
        output_path=args.output,
        model_name=args.model,
        model_dir=args.model_dir,
        output_dir=args.output_dir,
        chunk_sec=args.chunk_sec,
        fade_sec=args.fade_sec,
        pad_sec=args.pad_sec,
        min_tail_sec=args.min_tail_sec,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
