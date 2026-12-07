import os
import sys
import subprocess
import unittest
from unittest.mock import patch, MagicMock

root_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if root_dir not in sys.path:
    sys.path.insert(0, root_dir)

from media_engine import (
    extract_audio,
    pad_or_trim_audio,
    remux_media,
    get_duration,
    probe_container,
    _extract_ffmpeg_error_summary,
    _format_media_engine_error,
    MediaEngineError,
    JobAbortedError,
)


class TestMediaExtraction(unittest.TestCase):
    def setUp(self):
        self.temp_dir = os.path.join(root_dir, ".test_temp_extraction")
        os.makedirs(self.temp_dir, exist_ok=True)
        self.dummy_media = os.path.join(self.temp_dir, "input.mp4")
        with open(self.dummy_media, "wb") as f:
            f.write(b"dummy media content")
        self.output_flac = os.path.join(self.temp_dir, "output.flac")

    def tearDown(self):
        for f in [self.dummy_media, self.output_flac]:
            if os.path.exists(f):
                try:
                    os.remove(f)
                except OSError:
                    pass
        if os.path.exists(self.temp_dir):
            try:
                os.rmdir(self.temp_dir)
            except OSError:
                pass

    @patch("media_engine.DependencyManager.get_executable", return_value="ffmpeg.exe")
    @patch("media_engine._run_ffmpeg_abortable")
    def test_extract_audio_enforces_16bit_stereo_48khz_invariants(self, mock_run, mock_dep):
        """Verify extract_audio strictly enforces -sample_fmt s16, -c:a flac, -ar 48000, -ac 2."""
        result = extract_audio(self.dummy_media, self.output_flac, stream_index=1)
        self.assertEqual(result, self.output_flac)
        mock_run.assert_called_once()
        cmd = mock_run.call_args[0][0]

        # Verify exact invariant tokens
        self.assertIn("-c:a", cmd)
        flac_idx = cmd.index("-c:a")
        self.assertEqual(cmd[flac_idx + 1], "flac")

        self.assertIn("-sample_fmt", cmd)
        s16_idx = cmd.index("-sample_fmt")
        self.assertEqual(cmd[s16_idx + 1], "s16")

        self.assertIn("-ar", cmd)
        ar_idx = cmd.index("-ar")
        self.assertEqual(cmd[ar_idx + 1], "48000")

        self.assertIn("-ac", cmd)
        ac_idx = cmd.index("-ac")
        self.assertEqual(cmd[ac_idx + 1], "2")

        # Verify correct stream mapping
        self.assertIn("-map", cmd)
        map_idx = cmd.index("-map")
        self.assertEqual(cmd[map_idx + 1], "0:a:1")

    def test_extract_audio_nonexistent_file_raises(self):
        """Verify extract_audio raises FileNotFoundError for missing media."""
        with self.assertRaises(FileNotFoundError):
            extract_audio("nonexistent_file.mkv", self.output_flac)

    @patch("media_engine.DependencyManager.get_executable", return_value="ffmpeg.exe")
    @patch("media_engine._run_ffmpeg_abortable", side_effect=JobAbortedError("Aborted"))
    def test_extract_audio_aborted_cleans_partial_file(self, mock_run, mock_dep):
        """Verify aborted extraction removes any partially created output file."""
        with open(self.output_flac, "wb") as f:
            f.write(b"partial flac")
        self.assertTrue(os.path.exists(self.output_flac))

        with self.assertRaises(JobAbortedError):
            extract_audio(self.dummy_media, self.output_flac)

        self.assertFalse(os.path.exists(self.output_flac))

    def test_extract_ffmpeg_error_summary_filters_banner_progress_and_deprioritizes_conversion_failed(self):
        """Summary skips banner/progress/stats lines, surfaces real error, and deprioritizes bare Conversion failed!."""
        stderr_progress_and_disk = (
            "ffmpeg version 8.1.2-full_build Copyright (c) 2000-2026 the FFmpeg developers\n"
            "  built with gcc 16.1.0\n"
            "  configuration: --enable-gpl\n"
            "  libavutil      60. 26.102 / 60. 26.102\n"
            "  libavcodec     62. 28.102 / 62. 28.102\n"
            "  libavformat    62. 12.102 / 62. 12.102\n"
            "Press [q] to stop, [?] for help\n"
            "frame=  120 fps=60 q=-1.0 size= 1024KiB time=00:00:05.00 bitrate=1677.7kbits/s speed=10.0x\r"
            "size= 2048KiB time=00:00:10.00 bitrate=1677.7kbits/s speed=10.0x\r"
            "[matroska @ 0x1234] No space left on device\n"
            "Error writing trailer of out.mkv: No space left on device\n"
            "video:1024KiB audio:256KiB subtitle:0KiB other streams:0KiB global headers:0KiB muxing overhead: 1.0%\n"
            "Conversion failed!\n"
            "Exiting with exit code 1\n"
        )
        self.assertEqual(
            _extract_ffmpeg_error_summary(stderr_progress_and_disk),
            "Error writing trailer of out.mkv: No space left on device",
        )

        # Bare Conversion failed! used only when no other meaningful error exists
        only_conv_failed = (
            "ffmpeg version 8.1.2\n"
            "  libavformat 62. 12.102 / 62. 12.102\n"
            "Conversion failed!\n"
        )
        self.assertEqual(_extract_ffmpeg_error_summary(only_conv_failed), "Conversion failed!")

        # Unrecognized option prioritized over generic 'Error splitting the argument list'
        old_ffmpeg_stderr = (
            "ffmpeg version N-55702-g920046a\n"
            "  built on Aug 21 2013 18:10:00 with gcc 4.7.3 (GCC)\n"
            "  libavformat 55. 14.101 / 55. 14.101\n"
            "Unrecognized option 'disposition:a:0'.\n"
            "Error splitting the argument list: Option not found\n"
        )
        self.assertEqual(
            _extract_ffmpeg_error_summary(old_ffmpeg_stderr),
            "Unrecognized option 'disposition:a:0'.",
        )

        # Audio-only Lsize= final progress line must be filtered from summary and Details
        audio_only_lsize_stderr = (
            "ffmpeg version 8.1.2\n"
            "  libavformat 62. 12.102 / 62. 12.102\n"
            "[flac @ 0x1234] Error writing trailer: No space left on device\n"
            "Lsize=    1024KiB time=00:00:05.00 bitrate=1677.7kbits/s speed=10.0x\n"
            "Conversion failed!\n"
        )
        self.assertEqual(
            _extract_ffmpeg_error_summary(audio_only_lsize_stderr),
            "[flac @ 0x1234] Error writing trailer: No space left on device",
        )
        lsize_formatted = _format_media_engine_error("Failed to extract audio", audio_only_lsize_stderr)
        self.assertNotIn("Lsize=", lsize_formatted)

        # Bytes stderr decoded safely + small boundary truncation guards
        self.assertEqual(
            _extract_ffmpeg_error_summary(b"Unrecognized option 'rf64'.\n"),
            "Unrecognized option 'rf64'.",
        )
        self.assertEqual(_extract_ffmpeg_error_summary("abcdef", max_len=2), "ab")
        self.assertEqual(_extract_ffmpeg_error_summary("abcdef", max_len=0), "")
        self.assertEqual(
            _format_media_engine_error("Failed", "real error line\n", max_details_chars=0),
            "Failed: real error line",
        )

        # Empty/None stderr -> empty summary
        self.assertEqual(_extract_ffmpeg_error_summary(""), "")
        self.assertEqual(_extract_ffmpeg_error_summary(None), "")

    def test_format_media_engine_error_strips_progress_and_bounds_details(self):
        """_format_media_engine_error emits --- Details --- marker, strips progress spam, and caps details <= 4000 chars."""
        progress_spam = "\r".join(
            f"frame={i:6d} fps=120 q=-1.0 size= {i}KiB time=00:01:00.00 bitrate=1000kbits/s speed=4.0x"
            for i in range(200)
        )
        long_warnings = "\n".join(f"[matroska @ 0x1] warning packet #{i}: " + ("w" * 80) for i in range(100))
        stderr = f"{progress_spam}\n{long_warnings}\n[matroska @ 0x1] Fatal write failure\nConversion failed!\n"

        formatted = _format_media_engine_error("Failed to remux movie.mkv", stderr)
        self.assertIn("Failed to remux movie.mkv: [matroska @ 0x1] Fatal write failure", formatted)
        self.assertIn("\n\n--- Details ---\n", formatted)
        _, details = formatted.split("\n\n--- Details ---\n", 1)
        self.assertNotIn("frame=     0", details)
        self.assertLessEqual(len(details), 4000)
        self.assertIn("Fatal write failure", details)

    @patch("media_engine.DependencyManager.get_executable", return_value="ffmpeg.exe")
    def test_extract_audio_called_process_error_formats_and_cleans_partial_output(self, mock_dep):
        """extract_audio includes stderr diagnostics and deletes partial output (but protects source file)."""
        with open(self.output_flac, "wb") as f:
            f.write(b"partial flac")
        err = subprocess.CalledProcessError(
            1, ["ffmpeg"], stderr="ffmpeg version 8.1.2\nStream map '0:a:9' matches no streams.\n"
        )
        with patch("media_engine._run_ffmpeg_abortable", side_effect=err):
            with self.assertRaises(MediaEngineError) as ctx:
                extract_audio(self.dummy_media, self.output_flac, stream_index=9)
        self.assertIn("Stream map '0:a:9' matches no streams.", str(ctx.exception))
        self.assertIn("--- Details ---", str(ctx.exception))
        self.assertFalse(os.path.exists(self.output_flac))

        # Guard: never delete source file if output aliases source
        with patch("media_engine._run_ffmpeg_abortable", side_effect=err):
            with self.assertRaises(MediaEngineError):
                extract_audio(self.dummy_media, self.dummy_media)
        self.assertTrue(os.path.exists(self.dummy_media))

    @patch("media_engine.DependencyManager.get_executable", return_value="ffmpeg.exe")
    @patch("media_engine.get_duration", return_value=10.0)
    def test_pad_or_trim_audio_called_process_error_formats_and_cleans_partial_output(self, mock_dur, mock_dep):
        """pad_or_trim_audio includes stderr diagnostics and removes partial output while protecting source."""
        out_wav = os.path.join(self.temp_dir, "padded.wav")
        with open(out_wav, "wb") as f:
            f.write(b"partial wav")
        err = subprocess.CalledProcessError(
            1, ["ffmpeg"], stderr="Unrecognized option 'rf64'.\nError splitting the argument list: Option not found\n"
        )
        try:
            with patch("media_engine._run_ffmpeg_abortable", side_effect=err):
                with self.assertRaises(MediaEngineError) as ctx:
                    pad_or_trim_audio(self.dummy_media, 12.0, out_wav)
            self.assertIn("Unrecognized option 'rf64'.", str(ctx.exception))
            self.assertIn("--- Details ---", str(ctx.exception))
            self.assertFalse(os.path.exists(out_wav))

            # Guard: source preserved when output == source
            with patch("media_engine._run_ffmpeg_abortable", side_effect=err):
                with self.assertRaises(MediaEngineError):
                    pad_or_trim_audio(self.dummy_media, 12.0, self.dummy_media)
            self.assertTrue(os.path.exists(self.dummy_media))
        finally:
            if os.path.exists(out_wav):
                os.remove(out_wav)

    @patch("media_engine.DependencyManager.get_executable", return_value="ffmpeg.exe")
    def test_remux_media_fallback_logging_error_formatting_and_partial_cleanup(self, mock_dep):
        """remux_media cleans partial output, formats stderr, and logs 'Trying fallback...' only when another encoder remains."""
        out_mkv = os.path.join(self.temp_dir, "out.mkv")
        out_mp4 = os.path.join(self.temp_dir, "out.mp4")
        clean_wav = os.path.join(self.temp_dir, "clean.wav")
        with open(clean_wav, "wb") as f:
            f.write(b"clean audio")

        probe = {"audio_streams": [{"tags": {}, "disposition": {"default": 1}}]}
        err = subprocess.CalledProcessError(
            1,
            ["ffmpeg"],
            stderr="Unrecognized option 'disposition:a:0'.\nError splitting the argument list: Option not found\n",
        )
        try:
            # Single-encoder container (.mkv -> ['flac']) must NOT log 'Trying fallback...'
            with open(out_mkv, "wb") as f:
                f.write(b"partial mkv")
            with patch("media_engine._run_ffmpeg_abortable", side_effect=err), \
                 self.assertLogs("media_engine", level="WARNING") as cm_mkv:
                with self.assertRaises(MediaEngineError) as ctx_mkv:
                    remux_media(self.dummy_media, clean_wav, out_mkv, probe)
            self.assertIn("Unrecognized option 'disposition:a:0'.", str(ctx_mkv.exception))
            self.assertIn("--- Details ---", str(ctx_mkv.exception))
            self.assertFalse(os.path.exists(out_mkv))
            self.assertFalse(any("Trying fallback..." in msg for msg in cm_mkv.output))

            # Two-encoder container (.mp4 on win32 -> ['aac_mf', 'aac']): logs fallback ONLY on first encoder
            with patch("sys.platform", "win32"), \
                 patch("media_engine._run_ffmpeg_abortable", side_effect=err), \
                 self.assertLogs("media_engine", level="WARNING") as cm_mp4:
                with self.assertRaises(MediaEngineError):
                    remux_media(self.dummy_media, clean_wav, out_mp4, probe)
            fallback_logs = [m for m in cm_mp4.output if "Trying fallback..." in m]
            self.assertEqual(len(fallback_logs), 1)
            self.assertIn("aac_mf", fallback_logs[0])

            # Guard: output aliasing original_media must NOT delete original_media
            with patch("media_engine._run_ffmpeg_abortable", side_effect=err):
                with self.assertRaises(MediaEngineError):
                    remux_media(self.dummy_media, clean_wav, self.dummy_media, probe)
            self.assertTrue(os.path.exists(self.dummy_media))
        finally:
            for p in (out_mkv, out_mp4, clean_wav):
                if os.path.exists(p):
                    os.remove(p)

    @patch("media_engine.DependencyManager.get_executable", return_value="ffprobe.exe")
    def test_get_duration_and_probe_container_include_stderr_summary(self, mock_dep):
        """get_duration and probe_container include extracted ffprobe stderr summary on CalledProcessError."""
        err = subprocess.CalledProcessError(
            1, ["ffprobe"], stderr="ffprobe version 8.1.2\nInvalid data found when processing input\n"
        )
        with patch("media_engine.subprocess.run", side_effect=err):
            with self.assertRaises(MediaEngineError) as ctx_dur:
                get_duration(self.dummy_media)
            self.assertIn("Invalid data found when processing input", str(ctx_dur.exception))

            with self.assertRaises(MediaEngineError) as ctx_probe:
                probe_container(self.dummy_media)
            self.assertIn("Invalid data found when processing input", str(ctx_probe.exception))


if __name__ == "__main__":
    unittest.main()
