import os
import sys
import time
import subprocess
import logging
import re
import shutil
from collections import deque
from typing import Optional
from PySide6.QtCore import QThread, Signal
try:
    from .queue_manager import QueueManager
    from .media_engine import extract_audio, pad_or_trim_audio, remux_media, get_duration, probe_container
    from .config_manager import ConfigManager
    from .dependency_manager import DependencyManager, classify_local_error
except ImportError:
    from queue_manager import QueueManager
    from media_engine import extract_audio, pad_or_trim_audio, remux_media, get_duration, probe_container
    from config_manager import ConfigManager
    from dependency_manager import DependencyManager, classify_local_error

logger = logging.getLogger(__name__)

class LocalJobProcessor(QThread):
    progress_update = Signal(str, str) # job_id, message
    status_update = Signal(str, str) # job_id, new_status
    finished_job = Signal(str) # job_id
    error_job = Signal(str, str) # job_id, error_message

    def __init__(self, queue_manager: QueueManager, config: ConfigManager, parent=None):
        super().__init__(parent)
        self.queue_manager = queue_manager
        self.config = config
        self.running = True
        self.current_process = None
        self.current_job_id: Optional[str] = None

    def abort_current_job(self, job_id: str) -> bool:
        """
        Immediately terminates the active subprocess for `job_id` so blocking
        stdout.readline() unblocks instantaneously on user abort.
        """
        if not job_id or self.current_job_id != job_id:
            return False
        proc = self.current_process
        if proc is None:
            return False
        try:
            try:
                from .process_tracker import kill_process_tree
            except ImportError:
                from process_tracker import kill_process_tree
            kill_process_tree(proc.pid)
            proc.kill()
            return True
        except Exception as e:
            logger.debug(f"abort_current_job failed to terminate process for {job_id}: {e}")
            return False

    def run(self):
        while self.running:
            job_id = self.queue_manager.get_next_pending_job(mode="Local (GPU)")
            if job_id:
                job = self.queue_manager.get_job(job_id)
                if self.queue_manager.is_job_aborted(job_id):
                    continue
                try:
                    self.process_local_job(job_id, job)
                except Exception as e:
                    if self.queue_manager.is_job_aborted(job_id):
                        logger.info(f"Local job {job_id} was aborted, skipping error dispatch.")
                    else:
                        logger.exception(f"Error processing local job {job_id}")
                        self._update_status(job_id, "ERROR")
                        self.error_job.emit(job_id, str(e))
                    temp_dir = os.path.join(self.config.appdata_dir, "temp", job_id)
                    if os.path.exists(temp_dir):
                        try:
                            import shutil
                            shutil.rmtree(temp_dir, ignore_errors=True)
                        except Exception:
                            pass
                finally:
                    self.current_process = None
            else:
                for _ in range(20):
                    if not self.running:
                        break
                    time.sleep(0.1)

    def _update_status(self, job_id, status):
        self.queue_manager.update_job(job_id, {"status": status})
        self.status_update.emit(job_id, status)

    def _log(self, job_id, message):
        logger.info(f"[{job_id}] {message}")
        self.progress_update.emit(job_id, message)

    def _handle_local_abort(self, job_id: str, temp_dir: str):
        self._log(job_id, "Aborting: Terminating local AI engine and cleaning up...")
        if self.current_process is not None:
            proc = self.current_process
            try:
                from process_tracker import kill_process_tree, unregister_process
                kill_process_tree(proc.pid)
                proc.kill()
                try:
                    proc.wait(timeout=3)
                except Exception:
                    pass
                unregister_process(proc)
            except Exception:
                pass
            self.current_process = None

        try:
            if os.path.exists(temp_dir):
                shutil.rmtree(temp_dir, ignore_errors=True)
        except Exception as e:
            logger.warning(f"Failed to remove temp dir on abort: {e}")

        self.queue_manager.finalize_job_abort(job_id)
        if job_id in self.queue_manager.get_all_jobs():
            self._update_status(job_id, "ABORTED")
            self.queue_manager.update_job(job_id, {"message": "Job aborted and cleaned up."})
        self._log(job_id, "Job aborted and cleaned up.")

    STREAM_DURATION_THRESHOLD_SEC = 600.0
    STREAM_SIZE_THRESHOLD_BYTES = 64 * 1024 * 1024

    @staticmethod
    def get_cmd_prefix(engine_exe: str, engine_python: Optional[str] = None) -> list:
        if sys.platform == "win32":
            return [engine_exe]
        if engine_python and os.path.exists(engine_python):
            return [engine_python, engine_exe]
        return [engine_exe]

    @staticmethod
    def _read_flac_duration(flac_path: str) -> float:
        """
        Zero-subprocess exact duration read from a FLAC STREAMINFO header (RFC 9639).
        Returns 0.0 if the file is not a valid FLAC or has total_samples == 0.
        """
        if not flac_path or not os.path.isfile(flac_path):
            return 0.0
        try:
            with open(flac_path, "rb") as f:
                header = f.read(42)
            if len(header) < 26 or header[:4] != b"fLaC":
                return 0.0
            if (header[4] & 0x7F) != 0:
                return 0.0
            packed = int.from_bytes(header[18:26], "big")
            sample_rate = (packed >> 44) & 0xFFFFF
            total_samples = packed & 0xFFFFFFFFF
            if sample_rate > 0 and total_samples > 0:
                return float(total_samples) / float(sample_rate)
        except OSError:
            pass
        return 0.0

    @classmethod
    def _should_use_streaming(cls, orig_duration: float, flac_path: str) -> bool:
        if orig_duration > cls.STREAM_DURATION_THRESHOLD_SEC:
            return True
        if orig_duration <= 0.0 and flac_path and os.path.isfile(flac_path):
            flac_duration = cls._read_flac_duration(flac_path)
            if flac_duration > cls.STREAM_DURATION_THRESHOLD_SEC:
                return True
            try:
                return os.path.getsize(flac_path) > cls.STREAM_SIZE_THRESHOLD_BYTES
            except OSError:
                return False
        return False

    @staticmethod
    def _resolve_stream_runner_path() -> str:
        base_dir = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
        candidate = os.path.join(base_dir, "local_stream_runner.py")
        if os.path.isfile(candidate):
            return candidate
        fallback = os.path.join(os.path.dirname(os.path.abspath(__file__)), "local_stream_runner.py")
        if os.path.isfile(fallback):
            return fallback
        raise FileNotFoundError(f"local_stream_runner.py not found at {candidate}")

    def process_local_job(self, job_id, job):
        if not DependencyManager.has_local_engine():
            raise RuntimeError("Local Engine is not installed.")
        if not DependencyManager.has_ffmpeg():
            raise RuntimeError("FFmpeg is not installed. Please restart or download FFmpeg to process audio locally.")

        temp_dir = os.path.join(self.config.appdata_dir, "temp", job_id)
        os.makedirs(temp_dir, exist_ok=True)
        self.current_job_id = job_id
        is_aborted = lambda: not self.running or self.queue_manager.is_job_aborted(job_id)

        if is_aborted():
            self._handle_local_abort(job_id, temp_dir)
            return

        try:
            media_path = job.get("original_media") or job.get("original_video")
            selected_audio_idx = job.get("selected_audio_stream", 0)
            probe_result = job.get("probe_result")
            if not probe_result:
                try:
                    probe_result = probe_container(media_path)
                except Exception:
                    probe_result = {}
            
            if job.get("duration", 0.0) == 0.0:
                try:
                    duration = get_duration(media_path)
                    if duration > 0.0:
                        self.queue_manager.update_job(job_id, {"duration": duration})
                        job["duration"] = duration
                except Exception as e:
                    logger.warning(f"Could not determine media duration: {e}")
            
            if is_aborted():
                self._handle_local_abort(job_id, temp_dir)
                return

            self._update_status(job_id, "EXTRACTING")
            self._log(job_id, "Extracting lossless FLAC...")
            
            flac_path = os.path.join(temp_dir, "audio.flac")
            try:
                extract_audio(media_path, flac_path, stream_index=selected_audio_idx, abort_check=is_aborted)
            except Exception:
                if is_aborted():
                    self._handle_local_abort(job_id, temp_dir)
                    return
                raise

            if is_aborted():
                self._handle_local_abort(job_id, temp_dir)
                return

            orig_duration = job.get("duration", 0.0)
            self.queue_manager.update_job(job_id, {"flac_audio": flac_path})
            
            # Local AI Processing
            self._update_status(job_id, "PROCESSING_LOCAL")
            self._log(job_id, "Running Local AI Engine...")
            
            # Map selected model from the specific job
            model_selection = job.get("model", "")
            if "MDX23C" in model_selection:
                model_name = "MDX23C-8KFFT-InstVoc_HQ.ckpt"
                subfolder = "MDX23C"
            elif "Kim" in model_selection:
                model_name = "Kim_Vocal_2.onnx"
                subfolder = "Kim_Vocal_2"
            else:
                model_name = "model_bs_roformer_ep_317_sdr_12.9755.ckpt"
                subfolder = "RoFormer"
                
            models_dir = os.path.join(self.config.appdata_dir, "models", subfolder)
            os.makedirs(models_dir, exist_ok=True)
            
            engine_exe = DependencyManager.get_engine_separator_exe()
            engine_python = DependencyManager.get_engine_python()
            use_streaming = self._should_use_streaming(orig_duration, flac_path)
            streamed_flac_path = os.path.join(temp_dir, "vocals_isolated.flac")

            if use_streaming:
                runner_src = self._resolve_stream_runner_path()
                staged_runner = os.path.join(temp_dir, "local_stream_runner.py")
                shutil.copyfile(runner_src, staged_runner)
                cmd = [
                    engine_python,
                    "-u",
                    staged_runner,
                    "--input", flac_path,
                    "--output", streamed_flac_path,
                    "--model", model_name,
                    "--model_dir", models_dir,
                    "--output_dir", temp_dir,
                ]
            else:
                cmd_prefix = self.get_cmd_prefix(engine_exe, engine_python)
                cmd = cmd_prefix + [
                    flac_path,
                    "-m", model_name,
                    "--model_file_dir", models_dir,
                    "--output_dir", temp_dir,
                    "--output_format", "WAV",
                    "--single_stem", "Vocals",
                    "--use_soundfile",
                    "--log_level", "INFO",
                ]
            
            self._log(job_id, f"Model {model_name} initialized. Processing audio...")
            
            # Direct stderr into stdout to form a single stream and avoid pipe buffer deadlocks
            kwargs = {
                "stdout": subprocess.PIPE,
                "stderr": subprocess.STDOUT,
                "text": True,
                "encoding": "utf-8",
                "errors": "replace",
                "bufsize": 1,
            }
            try:
                from system_utils import get_subprocess_spawn_kwargs
            except ImportError:
                from .system_utils import get_subprocess_spawn_kwargs
            kwargs.update(get_subprocess_spawn_kwargs())

            env = DependencyManager.get_engine_subprocess_env()

            self.current_process = subprocess.Popen(cmd, env=env, **kwargs)
            try:
                from .process_tracker import register_process, unregister_process
            except ImportError:
                from process_tracker import register_process, unregister_process
            register_process(self.current_process)
            process = self.current_process
            
            percent_pattern = re.compile(r'EP_PROGRESS:\s*(\d{1,3})%') if use_streaming else re.compile(r'(\d{1,3})%')
            tqdm_prefix_pattern = re.compile(r'^\s*\d{1,3}%\|[^|\r\n]*\|(?:[^\]\r\n]*\]|\s*)')
            last_pct = -1
            captured_output = deque(maxlen=400)
            is_two_pass = (not use_streaming) and ("kim" in model_name.lower())
            current_pass = 1
            
            while True:
                if is_aborted():
                    self._handle_local_abort(job_id, temp_dir)
                    return
                line = process.stdout.readline()
                if not line and process.poll() is not None:
                    break
                if line:
                    cleaned_line = tqdm_prefix_pattern.sub("", line)
                    if cleaned_line.strip():
                        captured_output.append(cleaned_line)
                    match = percent_pattern.search(line)
                    if match:
                        try:
                            pct = int(match.group(1))
                            if is_two_pass and current_pass == 1 and last_pct >= 80 and pct < 30:
                                current_pass = 2
                            if pct != last_pct:
                                if is_two_pass:
                                    self._log(job_id, f"Processing audio (Pass {current_pass}/2)... {pct}%")
                                else:
                                    self._log(job_id, f"Processing audio... {pct}%")
                                last_pct = pct
                        except Exception:
                            pass
                            
            process.wait()
            self.current_process = None
            if is_aborted():
                self._handle_local_abort(job_id, temp_dir)
                return

            full_output = "".join(captured_output)

            if process.returncode != 0:
                summary, raw_details = classify_local_error(full_output)
                if raw_details and raw_details != summary:
                    raise RuntimeError(f"{summary}\n\n--- Details (exit code {process.returncode}) ---\n{raw_details}")
                raise RuntimeError(f"{summary} (exit code {process.returncode})")
            
            # Identify vocal file
            if use_streaming:
                clean_wav = streamed_flac_path if os.path.isfile(streamed_flac_path) else None
            else:
                clean_wav = None
                for f in os.listdir(temp_dir):
                    f_low = f.lower()
                    if f_low.endswith(".wav") and ("(vocals)" in f_low or "vocals" in f_low or "vocal" in f_low):
                        clean_wav = os.path.join(temp_dir, f)
                        break
                    
            if not clean_wav or not os.path.exists(clean_wav):
                files_found = os.listdir(temp_dir)
                raise RuntimeError(f"Expected vocal track not found in output directory.\nFiles present: {files_found}\nProcess logs:\n{full_output.strip()}")
                
            if is_aborted():
                self._handle_local_abort(job_id, temp_dir)
                return

            self._update_status(job_id, "REMUXING")
            self._log(job_id, "Padding/Trimming audio and Remuxing media...")
            
            padded_wav = os.path.join(temp_dir, "clean_padded.wav")
            try:
                padded_wav = pad_or_trim_audio(clean_wav, orig_duration, padded_wav, abort_check=is_aborted)
            except Exception:
                if is_aborted():
                    self._handle_local_abort(job_id, temp_dir)
                    return
                raise
            
            # Setup output
            output_folder = self.config.get_output_folder(os.path.dirname(os.path.dirname(os.path.dirname(__file__))))
            
            try:
                os.makedirs(output_folder, exist_ok=True)
            except Exception:
                pass
                
            base_name, ext = os.path.splitext(os.path.basename(media_path))
            out_media = os.path.join(output_folder, f"{base_name}_purified{ext}")
            
            try:
                remux_media(media_path, padded_wav, out_media, probe_result, chosen_stream_idx=selected_audio_idx, abort_check=is_aborted)
            except Exception:
                if is_aborted():
                    self._handle_local_abort(job_id, temp_dir)
                    return
                raise

            if is_aborted():
                self._handle_local_abort(job_id, temp_dir)
                return

            self.queue_manager.update_job(job_id, {"output_media": out_media, "output_video": out_media})
            
            self._update_status(job_id, "COMPLETED")
            self._log(job_id, "Job finished successfully!")
            self.finished_job.emit(job_id)

        finally:
            if self.current_process is not None:
                try:
                    from process_tracker import unregister_process
                    unregister_process(self.current_process)
                except Exception:
                    pass
            self.current_process = None
            self.current_job_id = None
            # Always cleanup the temp directory for this job to prevent disk bloat
            try:
                if os.path.exists(temp_dir):
                    shutil.rmtree(temp_dir)
                    logger.info(f"[{job_id}] Cleaned up temporary files.")
            except Exception as e:
                logger.warning(f"Failed to cleanup temp dir: {e}")

    def stop(self):
        self.running = False
        if self.current_process is not None:
            try:
                from process_tracker import kill_process_tree
                kill_process_tree(self.current_process.pid)
                self.current_process.kill()
            except Exception:
                pass
        self.requestInterruption()
        if self.isRunning():
            self.wait(500)
