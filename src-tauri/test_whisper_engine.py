"""
Unit tests for WhisperEngine (refactored package).

Run with:
    python -m pytest test_whisper_engine.py -v
    or
    python -m unittest test_whisper_engine.py -v
"""

import base64
import json
import io
import os
import sys
import queue
import threading
import concurrent.futures
import tempfile
import time
import unittest
from unittest.mock import patch, MagicMock, PropertyMock
import numpy as np

# Mock heavy external dependencies before importing the module under test.
# This avoids ImportError when faster_whisper / sounddevice are not installed
# in the test environment and also keeps tests fast.
sys.modules["faster_whisper"] = MagicMock()
sys.modules.setdefault("sounddevice", MagicMock())
sys.modules["huggingface_hub"] = MagicMock()

from whisper_engine.engine import WhisperEngine, _RecordingSession
from whisper_engine.constants import SAMPLE_RATE, BLOCK_SIZE, CLOUD_EDGE_PAD_SECONDS
from whisper_engine.audio import (
    VOLUME_UPDATE_SAMPLES,
    audio_callback as _ac,
    calculate_volume,
    reset_volume_state,
)
from whisper_engine.transcriber import (
    encode_cloud_multipart,
    encode_cloud_multipart_from_recording,
    encode_wav,
)
from whisper_engine import groq_tracker, ipc as ipc_module, transcriber as transcriber_module


# Legacy fixtures must not select a real native helper built on the host.
def setUpModule():
    global _native_helper_patch
    _native_helper_patch = patch("whisper_engine.native_parakeet.helper_path", return_value=None)
    _native_helper_patch.start()


def tearDownModule():
    _native_helper_patch.stop()


class TestIpcSerialization(unittest.TestCase):
    def test_non_volume_events_use_compact_json(self):
        output = io.StringIO()
        with patch.object(sys, "stdout", output):
            ipc_module.log({"status": "ready", "message": "Pronto"})

        self.assertEqual(output.getvalue(), '{"status":"ready","message":"Pronto"}\n')

    def test_recording_status_lines_use_fixed_fast_path(self):
        output = io.StringIO()
        with patch.object(sys, "stdout", output):
            ipc_module.log({"status": "processing", "message": "Trascrizione in corso..."})

        self.assertEqual(
            output.getvalue(),
            '{"status":"processing","message":"Trascrizione in corso..."}\n',
        )


class TestWhisperEngineInit(unittest.TestCase):
    """Basic construction checks."""

    def test_initial_state(self):
        engine = WhisperEngine()
        self.assertIsNone(engine.model)
        self.assertIsNone(engine.current_model_size)
        self.assertIsNone(engine.models_dir)
        self.assertFalse(engine.is_recording)
        self.assertIsInstance(engine.audio_queue, queue.SimpleQueue)
        self.assertEqual(engine.current_device, "cpu")
        self.assertEqual(engine.compute_device, "cpu")

    def test_transcription_worker_reuses_one_warm_thread(self):
        engine = WhisperEngine()
        worker_ids = []
        engine.prepare_transcription_worker()
        try:
            with patch.object(
                engine,
                "transcribe",
                side_effect=lambda *_args: worker_ids.append(threading.get_ident()),
            ):
                first = engine.start_transcription(None, "parakeet-ultra")
                second = engine.start_transcription(None, "parakeet-ultra")
                first.result(timeout=1)
                second.result(timeout=1)
        finally:
            engine.close_transcription_worker()

        self.assertEqual(len(worker_ids), 2)
        self.assertEqual(worker_ids[0], worker_ids[1])


# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
class TestLog(unittest.TestCase):
    """Verify that log() emits well-formed JSON to stdout."""

    def setUp(self):
        self.engine = WhisperEngine()

    @patch("sys.stdout", new_callable=io.StringIO)
    def test_log_outputs_valid_json(self, mock_stdout):
        payload = {"status": "info", "message": "hello"}
        self.engine.log(payload)
        raw = mock_stdout.getvalue().strip()
        parsed = json.loads(raw)
        self.assertEqual(parsed, payload)

    @patch("sys.stdout", new_callable=io.StringIO)
    def test_log_preserves_all_keys(self, mock_stdout):
        payload = {"status": "result", "text": "ciao", "extra": 42}
        self.engine.log(payload)
        parsed = json.loads(mock_stdout.getvalue().strip())
        self.assertIn("status", parsed)
        self.assertIn("text", parsed)
        self.assertIn("extra", parsed)

    @patch("sys.stdout", new_callable=io.StringIO)
    def test_log_uses_fast_path_for_integer_volume(self, mock_stdout):
        self.engine.log({"status": "volume", "value": 42})
        self.assertEqual(
            mock_stdout.getvalue(),
            '{"status":"volume","value":42}\n',
        )

    @patch("sys.stdout", new_callable=io.StringIO)
    def test_log_keeps_generic_serializer_for_non_integer_volume(self, mock_stdout):
        payload = {"status": "volume", "value": 42.5}
        self.engine.log(payload)
        self.assertEqual(json.loads(mock_stdout.getvalue()), payload)

    @patch("sys.stdout", new_callable=io.StringIO)
    def test_log_keeps_complete_lines_from_concurrent_volume_callbacks(self, mock_stdout):
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as executor:
            futures = [
                executor.submit(self.engine.log, {"status": "volume", "value": value})
                for value in range(200)
            ]
            for future in futures:
                future.result()

        lines = [line for line in mock_stdout.getvalue().splitlines() if line]
        self.assertEqual(len(lines), 200)
        self.assertTrue(all(json.loads(line)["status"] == "volume" for line in lines))

    @patch("sys.stdout", new_callable=io.StringIO)
    def test_log_flushes_stdout(self, mock_stdout):
        """log() must call sys.stdout.flush() so Tauri reads output immediately."""
        with patch.object(mock_stdout, "flush") as flush_spy:
            self.engine.log({"status": "ready"})
            flush_spy.assert_called_once()


# ---------------------------------------------------------------------------
# JSON command parsing  (the run() loop)
# ---------------------------------------------------------------------------
class TestRunCommandParsing(unittest.TestCase):
    """Feed JSON lines to run() and verify each command is handled."""

    def _make_engine(self):
        engine = WhisperEngine()
        engine.models_dir = "/tmp/models"
        return engine

    # -- init ---------------------------------------------------------------
    @patch("sys.stdout", new_callable=io.StringIO)
    def test_cmd_init_sets_models_dir(self, _):
        engine = self._make_engine()
        lines = [
            json.dumps({"command": "init", "models_dir": "/some/path"}) + "\n",
            json.dumps({"command": "quit"}) + "\n",
        ]
        with patch("sys.stdin", io.StringIO("".join(lines))):
            engine.run()
        self.assertEqual(engine.models_dir, "/some/path")

    # -- download -----------------------------------------------------------
    @patch("whisper_engine.ipc.threading.Thread")
    @patch("sys.stdout", new_callable=io.StringIO)
    def test_cmd_download_starts_thread(self, _, mock_thread_cls):
        engine = self._make_engine()
        mock_thread = MagicMock()
        mock_thread_cls.return_value = mock_thread

        lines = [
            json.dumps({"command": "download", "model": "parakeet-ultra"}) + "\n",
            json.dumps({"command": "quit"}) + "\n",
        ]
        with (
            patch("sys.stdin", io.StringIO("".join(lines))),
            patch.object(engine, "prepare_transcription_worker"),
        ):
            engine.run()

        mock_thread_cls.assert_called_once()
        mock_thread.start.assert_called_once()

    # -- transcribe ---------------------------------------------------------
    @patch("sys.stdout", new_callable=io.StringIO)
    def test_cmd_transcribe_dispatches_to_warm_worker(self, _):
        engine = self._make_engine()

        lines = [
            json.dumps({"command": "transcribe", "device": 1, "model": "parakeet-ultra"}) + "\n",
            json.dumps({"command": "quit"}) + "\n",
        ]
        with (
            patch("sys.stdin", io.StringIO("".join(lines))),
            patch.object(engine, "start_transcription") as start_transcription,
        ):
            engine.run()

        start_transcription.assert_called_once_with(1, "parakeet-ultra", "it")

    @patch("sys.stdout", new_callable=io.StringIO)
    def test_cmd_transcribe_defaults_model_to_parakeet(self, _):
        engine = self._make_engine()

        lines = [
            json.dumps({"command": "transcribe", "device": 0}) + "\n",
            json.dumps({"command": "quit"}) + "\n",
        ]
        with (
            patch("sys.stdin", io.StringIO("".join(lines))),
            patch.object(engine, "start_transcription") as start_transcription,
        ):
            engine.run()

        start_transcription.assert_called_once_with(0, "parakeet-ultra", "it")

    # -- stop ---------------------------------------------------------------
    @patch("sys.stdout", new_callable=io.StringIO)
    def test_cmd_stop_sets_is_recording_false(self, _):
        engine = self._make_engine()
        engine.is_recording = True
        lines = [
            json.dumps({"command": "stop"}) + "\n",
            json.dumps({"command": "quit"}) + "\n",
        ]
        with patch("sys.stdin", io.StringIO("".join(lines))):
            engine.run()
        self.assertFalse(engine.is_recording)
        self.assertIsNone(engine.audio_queue.get_nowait())

    # -- quit ---------------------------------------------------------------
    @patch("sys.stdout", new_callable=io.StringIO)
    def test_cmd_quit_exits_loop(self, mock_stdout):
        engine = self._make_engine()
        lines = [
            json.dumps({"command": "quit"}) + "\n",
            json.dumps({"command": "init", "models_dir": "/should/not/happen"}) + "\n",
        ]
        with patch("sys.stdin", io.StringIO("".join(lines))):
            engine.run()
        self.assertEqual(engine.models_dir, "/tmp/models")

    # -- unknown command (silently ignored) ---------------------------------
    @patch("sys.stdout", new_callable=io.StringIO)
    def test_unknown_command_does_not_crash(self, mock_stdout):
        engine = self._make_engine()
        lines = [
            json.dumps({"command": "nonexistent"}) + "\n",
            json.dumps({"command": "quit"}) + "\n",
        ]
        with patch("sys.stdin", io.StringIO("".join(lines))):
            engine.run()


# ---------------------------------------------------------------------------
# Invalid / malformed JSON
# ---------------------------------------------------------------------------
class TestInvalidJsonHandling(unittest.TestCase):
    """run() must survive bad input without crashing."""

    @patch("sys.stdout", new_callable=io.StringIO)
    def test_malformed_json_logs_error(self, mock_stdout):
        engine = WhisperEngine()
        lines = [
            "this is not json\n",
            json.dumps({"command": "quit"}) + "\n",
        ]
        with patch("sys.stdin", io.StringIO("".join(lines))):
            engine.run()

        output_lines = mock_stdout.getvalue().strip().split("\n")
        error_found = False
        for line in output_lines:
            parsed = json.loads(line)
            if parsed.get("status") == "error":
                error_found = True
                break
        self.assertTrue(error_found, "Expected an error log for malformed JSON")

    @patch("sys.stdout", new_callable=io.StringIO)
    def test_empty_json_object_does_not_crash(self, mock_stdout):
        engine = WhisperEngine()
        lines = [
            json.dumps({}) + "\n",
            json.dumps({"command": "quit"}) + "\n",
        ]
        with patch("sys.stdin", io.StringIO("".join(lines))):
            engine.run()

    @patch("sys.stdout", new_callable=io.StringIO)
    def test_partial_json_logs_error(self, mock_stdout):
        engine = WhisperEngine()
        lines = [
            '{"command": "init"\n',
            json.dumps({"command": "quit"}) + "\n",
        ]
        with patch("sys.stdin", io.StringIO("".join(lines))):
            engine.run()

        output_lines = mock_stdout.getvalue().strip().split("\n")
        statuses = [json.loads(l).get("status") for l in output_lines]
        self.assertIn("error", statuses)


# ---------------------------------------------------------------------------
# audio_callback  --  volume calculation
# ---------------------------------------------------------------------------
class TestAudioCallback(unittest.TestCase):
    """Verify audio_callback enqueues data and computes volume."""

    def setUp(self):
        self.engine = WhisperEngine()
        self.engine.is_recording = True
        reset_volume_state()

    def test_data_enqueued(self):
        """audio_callback must put a copy of indata into audio_queue."""
        indata = np.zeros((BLOCK_SIZE, 1), dtype=np.float32)
        self.engine.audio_callback(indata, BLOCK_SIZE, None, None)
        self.assertFalse(self.engine.audio_queue.empty())
        self.assertEqual(self.engine.audio_queue.get_nowait().ndim, 1)

    def test_enqueued_data_is_copy(self):
        """Enqueued array must be independent of the original buffer."""
        indata = np.ones((BLOCK_SIZE, 1), dtype=np.float32)
        self.engine.audio_callback(indata, BLOCK_SIZE, None, None)
        queued = self.engine.audio_queue.get_nowait()
        indata[:] = 999
        self.assertTrue(np.all(queued == 1.0))

    @patch("sys.stdout", new_callable=io.StringIO)
    def test_volume_level_for_silence(self, mock_stdout):
        """Silence (all zeros) should yield volume 0."""
        indata = np.zeros((BLOCK_SIZE, 1), dtype=np.float32)
        self.engine.audio_callback(indata, BLOCK_SIZE, None, None)
        raw = mock_stdout.getvalue().strip()
        if raw:
            parsed = json.loads(raw)
            self.assertEqual(parsed["value"], 0)

    @patch("sys.stdout", new_callable=io.StringIO)
    def test_volume_level_capped_at_100(self, mock_stdout):
        """Extremely loud input should not produce a level above 100."""
        indata = np.full((BLOCK_SIZE, 1), 100.0, dtype=np.float32)
        self.engine.audio_callback(indata, BLOCK_SIZE, None, None)
        raw = mock_stdout.getvalue().strip()
        if raw:
            parsed = json.loads(raw)
            self.assertLessEqual(parsed["value"], 100)

    @patch("sys.stdout", new_callable=io.StringIO)
    def test_duplicate_volume_levels_are_not_emitted(self, mock_stdout):
        indata = np.zeros((BLOCK_SIZE, 1), dtype=np.float32)
        self.engine.audio_callback(indata, BLOCK_SIZE, None, None)
        _ac._volume_sample_count = VOLUME_UPDATE_SAMPLES
        self.engine.audio_callback(indata, BLOCK_SIZE, None, None)

        lines = [line for line in mock_stdout.getvalue().splitlines() if line]
        self.assertEqual(len(lines), 1)

    @patch("sys.stdout", new_callable=io.StringIO)
    def test_volume_not_logged_when_not_recording(self, mock_stdout):
        """When is_recording is False, no volume log should appear."""
        self.engine.is_recording = False
        indata = np.ones((BLOCK_SIZE, 1), dtype=np.float32)
        self.engine.audio_callback(indata, BLOCK_SIZE, None, None)
        self.assertTrue(self.engine.audio_queue.empty())
        raw = mock_stdout.getvalue().strip()
        if raw:
            for line in raw.split("\n"):
                parsed = json.loads(line)
                self.assertNotEqual(parsed.get("status"), "volume")

    @patch("sys.stdout", new_callable=io.StringIO)
    def test_status_warning_on_sd_status(self, mock_stdout):
        """If sounddevice reports a status, it should be logged as a warning."""
        indata = np.zeros((BLOCK_SIZE, 1), dtype=np.float32)
        self.engine.audio_callback(indata, BLOCK_SIZE, None, "input overflow")
        output_lines = mock_stdout.getvalue().strip().split("\n")
        warning_found = any(
            json.loads(l).get("status") == "warning" for l in output_lines if l
        )
        self.assertTrue(warning_found)

    @patch("sys.stdout", new_callable=io.StringIO)
    @patch("whisper_engine.audio.calculate_volume", return_value=42)
    def test_volume_reuses_queued_mono_copy(self, mock_volume, _mock_stdout):
        indata = np.ones((BLOCK_SIZE, 1), dtype=np.float32)
        self.engine.audio_callback(indata, BLOCK_SIZE, None, None)

        volume_input = mock_volume.call_args.args[0]
        self.assertEqual(volume_input.ndim, 1)
        self.assertIsNot(volume_input, indata)

    def test_volume_work_buffer_preserves_calibrated_level(self):
        samples = np.array([0.01, -0.03, 0.05, -0.02], dtype=np.float32)
        rms = float(np.sqrt(np.mean(np.square(samples))))
        peak = float(np.max(np.abs(samples)))
        effective_level = max(rms, peak * 0.08)
        level_db = 20.0 * np.log10(max(effective_level, 1e-6))
        expected = int(
            np.clip(
                (level_db + 58.0) / 46.0 * 100.0,
                0.0,
                100.0,
            )
        )

        self.assertEqual(calculate_volume(samples), expected)

    def test_volume_sanitizes_nonfinite_samples(self):
        samples = np.array([np.nan, np.inf, -np.inf, 0.0], dtype=np.float32)
        self.assertEqual(calculate_volume(samples), 0)


class TestCloudWavEncoding(unittest.TestCase):
    def test_normalized_fast_path_matches_safe_path(self):
        recording = np.linspace(
            -0.75,
            0.75,
            SAMPLE_RATE * 2,
            dtype=np.float32,
        )

        safe_payload = encode_wav(recording).getvalue()
        fast_payload = encode_wav(recording, assume_normalized=True).getvalue()

        self.assertEqual(fast_payload, safe_payload)

    def test_direct_cloud_multipart_matches_legacy_buffer_path(self):
        recording = np.linspace(
            -0.5,
            0.5,
            SAMPLE_RATE * 2,
            dtype=np.float32,
        )

        legacy_payload = encode_cloud_multipart(encode_wav(recording), "it")
        direct_payload = encode_cloud_multipart_from_recording(
            recording,
            "it",
            assume_normalized=True,
        )

        self.assertEqual(direct_payload, legacy_payload)


class TestGroqUsageTracker(unittest.TestCase):
    def test_hourly_usage_resets_when_sidecar_crosses_hour(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            models_dir = os.path.join(temp_dir, "models")
            usage_path = groq_tracker.get_groq_usage_path(models_dir)
            # Keep both samples on the same local calendar day while still
            # crossing an hourly bucket; wall-clock time may be close to
            # midnight when the suite runs.
            first_now = (int(time.time()) // 86400) * 86400 + 12 * 3600

            with patch.object(groq_tracker.pytime, "time", return_value=first_now):
                groq_tracker.record_groq_usage(models_dir, duration_seconds=12.0)

            with open(usage_path, "r") as usage_file:
                first_usage = json.load(usage_file)
            self.assertEqual(first_usage["audio_seconds_hourly"], 12.0)

            with patch.object(
                groq_tracker.pytime,
                "time",
                return_value=first_now + 3600,
            ):
                groq_tracker.record_groq_usage(models_dir, duration_seconds=3.0)

            with open(usage_path, "r") as usage_file:
                second_usage = json.load(usage_file)
            self.assertEqual(second_usage["audio_seconds"], 15.0)
            self.assertEqual(second_usage["audio_seconds_hourly"], 3.0)

    def test_tracker_cache_skips_reloading_same_usage_file(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            models_dir = os.path.join(temp_dir, "models")
            groq_tracker.record_groq_usage(models_dir, duration_seconds=1.0)

            with patch.object(
                groq_tracker.os.path,
                "exists",
                side_effect=AssertionError("warm cache should skip disk read"),
            ):
                groq_tracker.record_groq_usage(models_dir, duration_seconds=2.0)

            usage_path = groq_tracker.get_groq_usage_path(models_dir)
            with open(usage_path, "r") as usage_file:
                usage = json.load(usage_file)
            self.assertEqual(usage["audio_seconds"], 3.0)

    def test_tracker_noop_does_not_create_usage_file(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            models_dir = os.path.join(temp_dir, "models")
            groq_tracker.record_groq_usage(models_dir)
            self.assertFalse(os.path.exists(groq_tracker.get_groq_usage_path(models_dir)))

    def test_tracker_error_before_temp_file_creation_is_swallowed(self):
        with patch.object(
            groq_tracker.os.path,
            "exists",
            side_effect=OSError("unavailable"),
        ):
            groq_tracker.record_groq_usage("C:\\unavailable\\models")


class TestCloudTranscription(unittest.TestCase):
    def _recording(self):
        return np.full(SAMPLE_RATE, 0.03, dtype=np.float32)

    def test_success_closes_http_response_after_logging_result(self):
        response = MagicMock(status_code=200, content=b"ciao mondo\n")
        client = MagicMock(headers={"Authorization": "Bearer test"})
        client.send.return_value = response
        events = []

        with patch.object(
            transcriber_module,
            "acquire_groq_client",
            return_value=client,
        ):
            transcriber_module.transcribe_cloud(
                self._recording(), "it", 1.0, "test-key", False,
                events.append, None,
            )

        self.assertEqual([event["status"] for event in events], ["result"])
        response.close.assert_called_once()

    def test_single_channel_matrix_is_normalized_for_cloud(self):
        response = MagicMock(status_code=200, content=b"ok")
        client = MagicMock(headers={"Authorization": "Bearer test"})
        client.send.return_value = response
        events = []

        with patch.object(transcriber_module, "acquire_groq_client", return_value=client):
            transcriber_module.transcribe_cloud(
                self._recording().reshape(-1, 1), "it", 1.0,
                "test-key", False, events.append, None,
            )

        self.assertEqual([event["status"] for event in events], ["result"])

    def test_float32_cloud_array_reuses_existing_storage(self):
        recording = self._recording()
        self.assertIs(transcriber_module._prepare_cloud_recording(recording), recording)

    def test_canonical_language_fast_path_keeps_same_string(self):
        language = "it"
        self.assertIs(transcriber_module._normalize_cloud_language(language), language)

    def test_finite_float_duration_fast_path_keeps_same_value(self):
        duration = 1.25
        self.assertIs(transcriber_module._normalize_recording_duration(duration), duration)

    def test_multi_channel_matrix_is_rejected_without_http(self):
        client = MagicMock(headers={"Authorization": "Bearer test"})
        events = []

        with patch.object(transcriber_module, "acquire_groq_client", return_value=client):
            transcriber_module.transcribe_cloud(
                np.zeros((SAMPLE_RATE, 2), dtype=np.float32), "it", 1.0,
                "test-key", False, events.append, None,
            )

        self.assertEqual([event["status"] for event in events], ["error", "ready"])
        client.send.assert_not_called()

    def test_auto_language_omits_language_multipart_field(self):
        response = MagicMock(status_code=200, content=b"ok")
        client = MagicMock(headers={"Authorization": "Bearer test"})
        client.send.return_value = response
        events = []

        with patch.object(transcriber_module, "acquire_groq_client", return_value=client):
            transcriber_module.transcribe_cloud(
                self._recording(), " AUTO ", 1.0,
                "test-key", False, events.append, None,
            )

        request = client.send.call_args.args[0]
        self.assertNotIn(b'name="language"', request.content)
        self.assertEqual([event["status"] for event in events], ["result"])

    def test_long_cloud_trim_preserves_speech_and_padding(self):
        # With CLOUD_SILENCE_PADDING_SECONDS=0.32 (5120), the same synthetic
        # recording is now fully preserved (start=0, end=160000) instead of
        # trimmed by 16 samples. The test validates speech+padding preservation
        # without hardcoding the old 0.16 padding.
        from whisper_engine.constants import CLOUD_SILENCE_PADDING_SECONDS
        padding = int(SAMPLE_RATE * CLOUD_SILENCE_PADDING_SECONDS)
        # Use old 0.16 padding to place speech near edges, verify new padding keeps it
        old_pad = int(SAMPLE_RATE * 0.16)
        recording = np.zeros(SAMPLE_RATE * 10, dtype=np.float32)
        recording[old_pad + 7 : -old_pad - 9] = 0.03

        trimmed = transcriber_module.trim_cloud_silence(recording)

        # With larger padding the whole file is kept (0..160000)
        self.assertEqual(trimmed.size, recording.size)
        self.assertTrue(np.all(trimmed[padding:-padding] == 0.03) or np.all(trimmed[old_pad:-old_pad] == 0.03))

    def test_http_429_becomes_rate_limit_and_ready(self):
        response = MagicMock(status_code=429, content=b"")
        response.raise_for_status.side_effect = RuntimeError("request failed")
        client = MagicMock(headers={"Authorization": "Bearer test"})
        client.send.return_value = response
        events = []

        with patch.object(transcriber_module, "acquire_groq_client", return_value=client):
            transcriber_module.transcribe_cloud(
                self._recording(), "it", 1.0, "test-key", False,
                events.append, None,
            )

        self.assertEqual([event["status"] for event in events], ["rate_limit", "ready"])
        response.close.assert_called_once()

    def test_transport_error_always_restores_ready_status(self):
        client = MagicMock(headers={"Authorization": "Bearer test"})
        client.send.side_effect = OSError("connection reset")
        events = []

        with patch.object(transcriber_module, "acquire_groq_client", return_value=client):
            transcriber_module.transcribe_cloud(
                self._recording(), "it", 1.0, "test-key", False,
                events.append, None,
            )

        self.assertEqual([event["status"] for event in events], ["error", "ready"])
        client.send.assert_called_once()

    def test_invalid_response_bytes_still_produce_a_result(self):
        response = MagicMock(status_code=200, content=b"ok\xff")
        client = MagicMock(headers={"Authorization": "Bearer test"})
        client.send.return_value = response
        events = []

        with patch.object(transcriber_module, "acquire_groq_client", return_value=client):
            transcriber_module.transcribe_cloud(
                self._recording(), "it", 1.0, "test-key", False,
                events.append, None,
            )

        self.assertEqual(events[0]["status"], "result")
        self.assertIn("ok", events[0]["text"])

    def test_invalid_recording_duration_is_normalized_for_cloud_result(self):
        response = MagicMock(status_code=200, content=b"ok")
        client = MagicMock(headers={"Authorization": "Bearer test"})
        client.send.return_value = response
        events = []

        with patch.object(transcriber_module, "acquire_groq_client", return_value=client):
            transcriber_module.transcribe_cloud(
                self._recording(), "it", float("nan"), "test-key",
                False, events.append, None,
            )

        self.assertEqual(events[0]["duration"], 0.0)

    def test_empty_cloud_recording_skips_client_and_reports_ready(self):
        client = MagicMock(headers={"Authorization": "Bearer test"})
        events = []

        with patch.object(transcriber_module, "acquire_groq_client", return_value=client):
            transcriber_module.transcribe_cloud(
                np.zeros(0, dtype=np.float32), "it", 0.0,
                "test-key", False, events.append, None,
            )

        self.assertEqual([event["status"] for event in events], ["ready"])
        client.send.assert_not_called()

    def test_shutdown_skips_cloud_request(self):
        client = MagicMock(headers={"Authorization": "Bearer test"})
        events = []

        with patch.object(
            transcriber_module,
            "acquire_groq_client",
            return_value=client,
        ) as acquire:
            transcriber_module.transcribe_cloud(
                self._recording(), "it", 1.0, "test-key", True,
                events.append, None,
            )

        acquire.assert_not_called()
        client.send.assert_not_called()
        self.assertEqual(events, [])

    def test_http_timeout_restores_ready_status(self):
        client = MagicMock(headers={"Authorization": "Bearer test"})
        client.send.side_effect = transcriber_module.httpx.ReadTimeout("slow")
        events = []

        with patch.object(transcriber_module, "acquire_groq_client", return_value=client):
            transcriber_module.transcribe_cloud(
                self._recording(), "it", 1.0, "test-key", False,
                events.append, None,
            )

        self.assertEqual([event["status"] for event in events], ["error", "ready"])
        self.assertIn("Timeout", events[0]["message"])

    def test_shutdown_during_response_suppresses_late_result(self):
        response = MagicMock(status_code=200, content=b"late result")
        client = MagicMock(headers={"Authorization": "Bearer test"})
        shutdown = [False]

        def send(_request, stream=False):
            shutdown[0] = True
            return response

        client.send.side_effect = send
        events = []

        with patch.object(transcriber_module, "acquire_groq_client", return_value=client):
            transcriber_module.transcribe_cloud(
                self._recording(), "it", 1.0, "test-key",
                lambda: shutdown[0], events.append, None,
            )

        self.assertEqual(events, [])
        response.close.assert_called_once()


class TestGroqClientLifecycle(unittest.TestCase):
    def test_two_leases_keep_a_rotated_client_open_until_both_finish(self):
        old_client = MagicMock()
        new_client = MagicMock()
        transcriber_module.close_groq_client()
        try:
            with patch.object(transcriber_module, "create_groq_client", side_effect=[old_client, new_client]):
                first = transcriber_module.acquire_groq_client("old-key")
                second = transcriber_module.acquire_groq_client("old-key")
                transcriber_module.get_groq_client("new-key")
                transcriber_module.release_groq_client(first)
                old_client.close.assert_not_called()
                transcriber_module.release_groq_client(second)
                old_client.close.assert_called_once()
        finally:
            transcriber_module.close_groq_client()

    def test_prewarm_rejects_stale_key_and_shutdown(self):
        engine = WhisperEngine()
        engine.groq_api_key = "new-key"
        with patch.object(transcriber_module, "get_groq_client") as get_client:
            engine.prepare_groq_client("old-key")
            engine._shutting_down = True
            engine.prepare_groq_client("new-key")
        get_client.assert_not_called()

    def test_client_close_errors_are_ignored_during_cleanup(self):
        class BrokenClient:
            def close(self):
                raise RuntimeError("already closed")

        transcriber_module._close_client(BrokenClient())

    def test_rotated_client_closes_outside_cache_lock(self):
        class FakeClient:
            def __init__(self):
                self.closed = False
                self.on_close = None

            def close(self):
                self.closed = True
                if self.on_close is not None:
                    self.on_close()

        old_client = FakeClient()
        new_client = FakeClient()
        transcriber_module.close_groq_client()
        old_client.on_close = lambda: transcriber_module.get_groq_client("new-key")

        with patch.object(
            transcriber_module,
            "create_groq_client",
            side_effect=[old_client, new_client],
        ):
            transcriber_module.get_groq_client("old-key")
            current = transcriber_module.get_groq_client("new-key")

        self.assertIs(current, new_client)
        self.assertTrue(old_client.closed)
        transcriber_module.close_groq_client()

    def test_rotated_client_waits_for_active_request_lease(self):
        class FakeClient:
            def __init__(self):
                self.closed = False

            def close(self):
                self.closed = True

        old_client = FakeClient()
        new_client = FakeClient()
        transcriber_module.close_groq_client()

        with patch.object(
            transcriber_module,
            "create_groq_client",
            side_effect=[old_client, new_client],
        ):
            leased = transcriber_module.acquire_groq_client("old-key")
            transcriber_module.get_groq_client("new-key")
            self.assertFalse(old_client.closed)
            transcriber_module.release_groq_client(leased)

        self.assertTrue(old_client.closed)
        transcriber_module.close_groq_client()


# ---------------------------------------------------------------------------
# Model path construction
# ---------------------------------------------------------------------------
class TestGroqCaptureKeepwarm(unittest.TestCase):
    class ManualTimer:
        created = []

        def __init__(self, interval, function):
            self.interval = interval
            self.function = function
            self.daemon = False
            self.cancelled = False
            self.started = False
            self.created.append(self)

        def start(self):
            self.started = True

        def cancel(self):
            self.cancelled = True

        def fire(self):
            self.function()

    def setUp(self):
        self.ManualTimer.created = []
        self.engine = WhisperEngine()
        self.engine.provider = "cloud"
        self.engine.groq_api_key = "synthetic-key"
        self.engine.log = MagicMock()

    def tearDown(self):
        session = self.engine._active_session
        if session is not None:
            session.stop(drain_seconds=0)
        self.engine.close_transcription_worker()
        transcriber_module.close_groq_client()

    def start_cloud_capture(self):
        with patch.object(self.engine, "transcribe", return_value=None):
            self.engine.start_transcription(None, "parakeet").result(timeout=1)
        return self.engine._active_session

    def recurring_timer(self):
        timers = [timer for timer in self.ManualTimer.created if timer.interval == 60.0]
        self.assertTrue(timers, "A long cloud capture must renew idle connections")
        return timers[-1]

    def test_long_capture_renews_connection_before_idle_expiry(self):
        clock = [180.0]
        requests = []

        def send(request):
            requests.append((clock[0], request.method, request.url.path))
            return transcriber_module.httpx.Response(200, json={"data": []}, request=request)

        client = transcriber_module.httpx.Client(
            headers={"Authorization": "Bearer synthetic-key"},
            transport=transcriber_module.httpx.MockTransport(send),
        )
        transcriber_module.close_groq_client()
        real_prewarm = transcriber_module.prewarm_groq_connection

        def prewarm(key, shutting_down):
            worker = real_prewarm(key, shutting_down)
            if worker is not None:
                worker.join(timeout=1)
                self.assertFalse(worker.is_alive())
            return worker

        with patch("whisper_engine.engine.threading.Timer", self.ManualTimer), \
             patch.object(transcriber_module.time, "monotonic", side_effect=lambda: clock[0]), \
             patch.object(transcriber_module, "create_groq_client", return_value=client), \
             patch.object(transcriber_module, "prewarm_groq_connection", side_effect=prewarm):
            transcriber_module.get_groq_client("synthetic-key")
            transcriber_module._GROQ_CONNECTION_ACTIVITY[id(client)] = 0.0
            session = self.start_cloud_capture()
            self.assertEqual(requests, [])
            for timestamp in (240.0, 300.0, 360.0, 420.0, 480.0):
                clock[0] = timestamp
                self.recurring_timer().fire()
            self.assertEqual(requests, [
                (240.0, "GET", "/openai/v1/models"),
                (480.0, "GET", "/openai/v1/models"),
            ])
            timer = self.recurring_timer()
            session.stop(drain_seconds=0)
            self.assertTrue(timer.cancelled)
            clock[0] = 720.0
            timer.fire()
            self.assertEqual(len(requests), 2)

    def test_local_capture_does_not_start_cloud_timer(self):
        self.engine.provider = "local"
        with patch("whisper_engine.engine.threading.Timer", self.ManualTimer), \
             patch.object(transcriber_module, "prewarm_groq_connection") as prewarm:
            self.start_cloud_capture()
            self.assertEqual(self.ManualTimer.created, [])
            prewarm.assert_not_called()

    def test_renewal_uses_current_key_and_stopped_session_guard(self):
        with patch("whisper_engine.engine.threading.Timer", self.ManualTimer), \
             patch.object(transcriber_module, "prewarm_groq_connection") as prewarm:
            session = self.start_cloud_capture()
            initial_guard = prewarm.call_args.args[1]
            self.assertFalse(initial_guard())
            self.engine.groq_api_key = "rotated-synthetic-key"
            self.assertTrue(initial_guard())
            self.recurring_timer().fire()
            self.assertEqual(prewarm.call_args.args[0], "rotated-synthetic-key")
            renewal_guard = prewarm.call_args.args[1]
            self.assertFalse(renewal_guard())
            timer = self.recurring_timer()
            session.stop(drain_seconds=0)
            self.assertTrue(renewal_guard())
            timer.fire()
            self.assertEqual(prewarm.call_count, 2)

    def test_shutdown_during_capture_does_not_probe(self):
        with patch("whisper_engine.engine.threading.Timer", self.ManualTimer), \
             patch.object(transcriber_module, "prewarm_groq_connection") as prewarm:
            self.start_cloud_capture()
            self.engine._shutting_down = True
            self.recurring_timer().fire()
            self.assertEqual(prewarm.call_count, 1)

    def test_old_timer_cannot_probe_after_next_capture_starts(self):
        with patch("whisper_engine.engine.threading.Timer", self.ManualTimer), \
             patch.object(transcriber_module, "prewarm_groq_connection") as prewarm:
            first = self.start_cloud_capture()
            first_timer = self.recurring_timer()
            first_guard = prewarm.call_args.args[1]
            second = self.start_cloud_capture()
            self.assertIsNot(first, second)
            self.assertTrue(first_timer.cancelled)
            self.assertTrue(first_guard())
            first_timer.fire()
            self.assertEqual(prewarm.call_count, 2)
            self.recurring_timer().fire()
            self.assertEqual(prewarm.call_count, 3)
            self.assertFalse(prewarm.call_args.args[1]())

    def test_capture_failure_cancels_timer_even_if_startup_races(self):
        import sounddevice as sd

        class BrokenInputStream:
            def __init__(self, **_kwargs):
                raise RuntimeError("Synthetic capture failure")

        with patch("whisper_engine.engine.threading.Timer", self.ManualTimer), \
             patch.object(sd, "InputStream", BrokenInputStream), \
             patch.object(transcriber_module, "prewarm_groq_connection") as prewarm:
            self.engine.start_transcription(None, "parakeet").result(timeout=1)
            for timer in list(self.ManualTimer.created):
                timer.fire()
            self.assertLessEqual(prewarm.call_count, 1)
            self.assertTrue(all(timer.cancelled for timer in self.ManualTimer.created))


class TestModelPath(unittest.TestCase):
    """The only local model is Ultra; old Parakeet settings normalize to it."""

    def test_download_model_path(self):
        """download_model fetches and warms the pinned Ultra GGUF."""
        engine = WhisperEngine()
        with tempfile.TemporaryDirectory() as temp_dir:
            engine.models_dir = temp_dir
            with patch("whisper_engine.native_parakeet.helper_path", return_value="helper"), \
                 patch("whisper_engine.native_parakeet.download") as mock_dl, \
                 patch("whisper_engine.parakeet._load_native", return_value=MagicMock()), \
                 patch("sys.stdout", new_callable=io.StringIO):
                engine.download_model("parakeet-ultra")

            mock_dl.assert_called_once()
            self.assertTrue(mock_dl.call_args.args[0].endswith("parakeet-ultra"))

    def test_legacy_model_id_migrates_to_ultra(self):
        """The previous Parakeet setting ID resolves to Ultra."""
        engine = WhisperEngine()

        with tempfile.TemporaryDirectory() as temp_dir:
            engine.models_dir = temp_dir

            with patch("whisper_engine.native_parakeet.helper_path", return_value="helper"), \
                 patch("whisper_engine.native_parakeet.download") as mock_dl, \
                 patch("whisper_engine.parakeet._load_native", return_value=MagicMock()), \
                 patch("sys.stdout", new_callable=io.StringIO) as mock_stdout:
                engine.download_model("parakeet-tdt-0.6b-v3-int8")

            mock_dl.assert_called_once()
            statuses = [
                json.loads(line).get("status")
                for line in mock_stdout.getvalue().splitlines()
                if line
            ]
            self.assertIn("download_complete", statuses)

    def test_load_model_returns_parakeet_adapter(self):
        """load_model should build the backend through parakeet.load."""
        engine = WhisperEngine()
        engine.models_dir = "/models"
        adapter = MagicMock()

        with patch("whisper_engine.model.parakeet_backend.load", return_value=adapter) as mock_load, \
             patch("sys.stdout", new_callable=io.StringIO):
            engine.load_model("parakeet-ultra")

        mock_load.assert_called_once()
        self.assertIs(engine.model, adapter)

    def test_load_model_caches(self):
        """Calling load_model twice with the same size must NOT reload."""
        engine = WhisperEngine()
        engine.models_dir = "/models"

        with patch("whisper_engine.model.parakeet_backend.load", return_value=MagicMock()) as mock_load, \
             patch("sys.stdout", new_callable=io.StringIO):
            engine.load_model("parakeet-ultra")
            engine.load_model("parakeet-ultra")

        mock_load.assert_called_once()

    def test_load_model_reuses_ultra_for_legacy_id(self):
        """A legacy model ID maps to the cached Ultra model."""
        engine = WhisperEngine()
        engine.models_dir = "/models"

        with patch("whisper_engine.model.parakeet_backend.load", return_value=MagicMock()) as mock_load, \
             patch("sys.stdout", new_callable=io.StringIO):
            engine.load_model("parakeet-tdt-0.6b-v3-int8")
            engine.load_model("parakeet-ultra")

        self.assertEqual(mock_load.call_count, 1)


# ---------------------------------------------------------------------------
# Transcription flow (mocked model)
# ---------------------------------------------------------------------------
class TestTranscriptionFlow(unittest.TestCase):
    """Test the transcribe() method with a mocked Whisper model and InputStream."""

    def _setup_engine(self):
        engine = WhisperEngine()
        engine.models_dir = "/models"
        engine.model = MagicMock()
        engine.current_model_size = "parakeet-ultra"
        return engine

    def test_listening_is_emitted_only_after_the_microphone_opens(self):
        engine = self._setup_engine()
        engine.provider = "cloud"
        opened = False
        events = []

        def log(event):
            events.append(event)
            if event.get("status") == "listening":
                self.assertTrue(opened, "listening must mean the microphone is open")
                engine.stop_recording()

        class FakeInputStream:
            def __init__(self, **_kwargs):
                pass

            def __enter__(self):
                nonlocal opened
                opened = True
                engine.audio_queue.put(np.full(BLOCK_SIZE, 0.1, dtype=np.float32))
                return self

            def __exit__(self, *_args):
                return False

        engine.log = log
        with patch("whisper_engine.engine.sd.InputStream", FakeInputStream), \
             patch.object(engine, "_process_recording"):
            engine.transcribe(None, "parakeet-ultra")
        self.assertEqual([e["status"] for e in events], ["listening", "processing"])

    def test_microphone_open_failure_never_emits_listening(self):
        engine = self._setup_engine()
        engine.provider = "cloud"
        events = []
        engine.log = events.append
        with patch("whisper_engine.engine.sd.InputStream", side_effect=RuntimeError("no mic")):
            engine.transcribe(None, "parakeet-ultra")
        self.assertEqual([e["status"] for e in events], ["error", "ready"])

    def test_stop_during_model_loading_returns_to_ready(self):
        engine = self._setup_engine()
        events = []
        engine.log = events.append
        with patch.object(engine, "load_model", side_effect=lambda *_: engine.stop_recording()), \
             patch("whisper_engine.engine.sd.InputStream") as stream:
            engine.transcribe(None, "parakeet-ultra")
        stream.assert_not_called()
        self.assertEqual([e["status"] for e in events], ["ready"])

    def test_inactive_callback_audio_is_not_prepended_to_the_next_session(self):
        engine = self._setup_engine()
        engine.provider = "cloud"
        engine.log = lambda *_: None
        engine.audio_callback(
            np.full((BLOCK_SIZE, 1), 0.2, dtype=np.float32),
            BLOCK_SIZE, None, None, recording_active=False,
        )
        block = np.full((BLOCK_SIZE, 1), 0.1, dtype=np.float32)
        self._mock_input_stream(engine, [block])
        with patch.object(engine, "_process_recording") as process:
            engine.transcribe(None, "parakeet-ultra")
        np.testing.assert_array_equal(process.call_args.args[0], block[:, 0])
        self.assertEqual(process.call_args.args[3], BLOCK_SIZE / SAMPLE_RATE)

    def _mock_input_stream(self, engine, audio_blocks=None):
        """Helper to mock sd.InputStream context manager."""
        import sounddevice as sd
        import threading

        def fake_enter(self_inner):
            if audio_blocks:
                for block in audio_blocks:
                    mono = block[:, 0] if block.ndim > 1 else block
                    engine.audio_queue.put(mono.copy())
                def stop_later():
                    import time; time.sleep(0.15)
                    engine.stop_recording()
                threading.Thread(target=stop_later, daemon=True).start()
            else:
                engine.stop_recording()
            return MagicMock()
        sd.InputStream.return_value.__enter__ = fake_enter
        sd.InputStream.return_value.__exit__ = MagicMock(return_value=False)

    @patch("sys.stdout", new_callable=io.StringIO)
    def test_transcribe_returns_result(self, mock_stdout):
        engine = self._setup_engine()
        fake_audio = np.random.randn(BLOCK_SIZE, 1).astype(np.float32)

        mock_segment = MagicMock()
        mock_segment.text = "ciao mondo"
        engine.model.transcribe.return_value = [mock_segment]

        self._mock_input_stream(engine, [fake_audio])

        with patch.object(engine, "load_model", return_value=engine.model):
            engine.transcribe(0, "parakeet-ultra")

        output_lines = mock_stdout.getvalue().strip().split("\n")
        parsed_lines = [json.loads(l) for l in output_lines if l]
        result_logs = [p for p in parsed_lines if p.get("status") == "result"]
        self.assertEqual(len(result_logs), 1)
        self.assertEqual(result_logs[0]["text"], "ciao mondo")
        self.assertIn("duration", result_logs[0])

    @patch("sys.stdout", new_callable=io.StringIO)
    def test_transcribe_no_audio_logs_ready(self, mock_stdout):
        """If no audio is captured the engine should log a message, not crash."""
        engine = self._setup_engine()
        self._mock_input_stream(engine, [])

        with patch.object(engine, "load_model", return_value=engine.model):
            engine.transcribe(0, "parakeet-ultra")

        output_lines = mock_stdout.getvalue().strip().split("\n")
        parsed_lines = [json.loads(l) for l in output_lines if l]
        ready_or_info = [p for p in parsed_lines if p.get("status") == "ready"]
        self.assertTrue(len(ready_or_info) >= 1, "Expected a 'ready' log when no audio captured")

    @patch("sys.stdout", new_callable=io.StringIO)
    def test_transcribe_concatenates_multiple_blocks(self, mock_stdout):
        """Multiple audio blocks should be concatenated before transcription."""
        engine = self._setup_engine()

        block1 = np.ones((BLOCK_SIZE, 1), dtype=np.float32)
        block2 = np.ones((BLOCK_SIZE, 1), dtype=np.float32) * 0.5

        mock_segment = MagicMock()
        mock_segment.text = "test"
        engine.model.transcribe.return_value = [mock_segment]

        self._mock_input_stream(engine, [block1, block2])

        with patch.object(engine, "load_model", return_value=engine.model):
            engine.transcribe(0, "parakeet-ultra")

        call_args = engine.model.transcribe.call_args
        self.assertIsNotNone(call_args, "model.transcribe should have been called")
        recording = call_args[0][0]
        # Both clip edges carry speech, so abrupt-edge padding is added on
        # each side while the concatenated blocks stay in the middle.
        edge_pad = int(SAMPLE_RATE * CLOUD_EDGE_PAD_SECONDS)
        expected_len = BLOCK_SIZE * 2 + edge_pad * 2
        self.assertEqual(len(recording), expected_len)
        np.testing.assert_array_equal(recording[:edge_pad], np.zeros(edge_pad, dtype=np.float32))
        np.testing.assert_array_equal(
            recording[edge_pad : edge_pad + BLOCK_SIZE * 2],
            np.concatenate((block1[:, 0], block2[:, 0])),
        )
        np.testing.assert_array_equal(recording[-edge_pad:], np.zeros(edge_pad, dtype=np.float32))

    def test_result_carries_capture_latency_ms(self):
        """The hotkey-to-first-block gap is reported on every result."""
        engine = self._setup_engine()
        events = []
        engine.log = events.append

        mock_segment = MagicMock()
        mock_segment.text = "ciao mondo"
        engine.model.transcribe.return_value = [mock_segment]

        self._mock_input_stream(engine, [np.full((BLOCK_SIZE, 1), 0.1, dtype=np.float32)])
        with patch.object(engine, "load_model", return_value=engine.model):
            engine.transcribe(0, "parakeet-ultra")

        results = [e for e in events if e.get("status") == "result"]
        self.assertEqual(len(results), 1)
        latency = results[0].get("capture_latency_ms")
        self.assertIsInstance(latency, int)
        self.assertGreaterEqual(latency, 0)

    @patch("sys.stdout", new_callable=io.StringIO)
    def test_transcribe_error_logged(self, mock_stdout):
        """If the model raises, the error should be logged as JSON."""
        engine = self._setup_engine()
        engine.model.transcribe.side_effect = RuntimeError("model exploded")

        # Non-silent audio so the silence gate lets the clip reach inference.
        fake_audio = np.full((BLOCK_SIZE, 1), 0.5, dtype=np.float32)
        self._mock_input_stream(engine, [fake_audio])

        with patch.object(engine, "load_model", return_value=engine.model):
            engine.transcribe(0, "parakeet-ultra")

        output_lines = mock_stdout.getvalue().strip().split("\n")
        parsed_lines = [json.loads(l) for l in output_lines if l]
        error_logs = [p for p in parsed_lines if p.get("status") == "error"]
        self.assertTrue(len(error_logs) >= 1)
        self.assertIn("model exploded", error_logs[0]["message"])
        self.assertTrue(any(p.get("status") == "ready" for p in parsed_lines))

    @patch("sys.stdout", new_callable=io.StringIO)
    def test_provider_is_snapshotted_for_the_active_recording(self, mock_stdout):
        engine = self._setup_engine()
        engine.provider = "cloud"
        fake_audio = np.ones((BLOCK_SIZE, 1), dtype=np.float32)
        import sounddevice as sd

        def fake_enter(_stream):
            engine.audio_queue.put(fake_audio[:, 0].copy())
            engine.provider = "local"
            engine.stop_recording()
            return MagicMock()

        sd.InputStream.return_value.__enter__ = fake_enter
        sd.InputStream.return_value.__exit__ = MagicMock(return_value=False)

        def dispatch_cloud(*_args, **_kwargs):
            engine.provider = "local"

        with patch.object(engine, "_transcribe_cloud", side_effect=dispatch_cloud) as cloud, \
             patch.object(engine, "_transcribe_local") as local:
            engine.transcribe(0, "parakeet-ultra")

        cloud.assert_called_once()
        local.assert_not_called()

    def test_rapid_cloud_restart_is_not_queued_behind_previous_request(self):
        engine = self._setup_engine()
        engine.provider = "cloud"
        events = []
        first_listening = threading.Event()
        second_listening = threading.Event()
        cloud_request_started = threading.Event()
        release_cloud_request = threading.Event()
        listening_count = 0

        class FakeInputStream:
            def __init__(self, **kwargs):
                self.callback = kwargs["callback"]

            def __enter__(self):
                self.callback(
                    np.zeros((BLOCK_SIZE, 1), dtype=np.float32),
                    BLOCK_SIZE,
                    None,
                    None,
                )
                return self

            def __exit__(self, *_args):
                return False

        def log(event):
            nonlocal listening_count
            events.append(event)
            if event.get("status") == "listening":
                listening_count += 1
                if listening_count == 1:
                    first_listening.set()
                elif listening_count == 2:
                    second_listening.set()

        def fake_cloud(*_args, **_kwargs):
            cloud_request_started.set()
            release_cloud_request.wait(timeout=2)

        engine.log = log
        engine._transcribe_cloud = fake_cloud
        engine.audio_callback = (
            lambda _indata, _frames, _time, _status, capture_queue, **_kwargs:
            capture_queue.put(np.zeros((BLOCK_SIZE,), dtype=np.float32))
        )

        import sounddevice as sd

        engine.prepare_transcription_worker()
        first = None
        second = None
        try:
            with patch.object(sd, "InputStream", FakeInputStream):
                first = engine.start_transcription(None, "parakeet-ultra")
                self.assertTrue(first_listening.wait(timeout=1))
                engine.stop_recording()
                self.assertTrue(cloud_request_started.wait(timeout=1))

                second = engine.start_transcription(None, "parakeet-ultra")
                self.assertTrue(
                    second_listening.wait(timeout=1),
                    "the second recording must start while the first cloud request is pending",
                )
                engine.stop_recording()
                release_cloud_request.set()

            first.result(timeout=2)
            second.result(timeout=2)
        finally:
            release_cloud_request.set()
            if engine._active_session is not None:
                engine.stop_recording()
            if first is not None:
                first.result(timeout=2)
            if second is not None:
                second.result(timeout=2)
            engine.close_transcription_worker()

        self.assertEqual(
            [event.get("status") for event in events].count("listening"),
            2,
        )


class TestCloudProductionRoundTrips(unittest.TestCase):
    def test_repeated_ipc_sessions_preserve_tail_and_reuse_the_http_client(self):
        from whisper_engine import audio as audio_module

        engine = WhisperEngine()
        engine.groq_api_key = "synthetic-test-key"
        engine.provider = "cloud"
        listening = threading.Event()
        results = queue.Queue()
        callbacks = []
        captured = []
        events = []
        silence = np.zeros((BLOCK_SIZE, 1), dtype=np.float32)
        speech = np.full((BLOCK_SIZE, 1), 0.01, dtype=np.float32)
        tail = np.full((BLOCK_SIZE, 1), -0.0002, dtype=np.float32)

        def log(event):
            events.append(event)
            if event.get("status") == "listening":
                listening.set()
            elif event.get("status") == "result":
                results.put(event)

        engine.log = log

        class FakeInputStream:
            def __init__(self, **kwargs):
                self.callback = kwargs["callback"]

            def __enter__(self):
                callbacks.append(self.callback)
                self.callback(silence, BLOCK_SIZE, None, None)
                self.callback(speech, BLOCK_SIZE, None, None)
                return self

            def __exit__(self, *_args):
                return False

        def respond(request):
            if request.method == "GET" and request.url.path == "/openai/v1/models":
                return transcriber_module.httpx.Response(200, json={"data": []}, request=request)
            captured.append((request.content, time.monotonic()))
            return transcriber_module.httpx.Response(200, text="synthetic transcript", request=request)

        client = transcriber_module.httpx.Client(
            transport=transcriber_module.httpx.MockTransport(respond),
            headers={"Authorization": "Bearer synthetic-test-key"},
        )
        transcriber_module.close_groq_client()
        try:
            with patch("whisper_engine.engine.sd.InputStream", FakeInputStream), \
                 patch.object(transcriber_module, "create_groq_client", return_value=client) as create:
                engine.prepare_transcription_worker()
                engine.prepare_groq_client()
                for index in range(5):
                    listening.clear()
                    ipc_module.handle_command("transcribe", {"provider": "cloud", "language": "it"}, engine)
                    self.assertTrue(listening.wait(2), "capture did not start")
                    stopped_at = time.monotonic()
                    ipc_module.handle_command("stop", {}, engine)
                    callbacks[-1](tail, BLOCK_SIZE, None, None)
                    result = results.get(timeout=3)
                    self.assertEqual(result["provider"], "cloud")
                    self.assertEqual(result["duration"], BLOCK_SIZE * 3 / SAMPLE_RATE)
                    self.assertEqual(len(captured), index + 1)
                    self.assertGreaterEqual(captured[-1][1] - stopped_at, 0.21)
                create.assert_called_once_with("synthetic-test-key")
            expected = np.concatenate((silence[:, 0], speech[:, 0], tail[:, 0]))
            audio_module.apply_automatic_gain(expected)
            # The clip ends mid-signal, so abrupt-edge padding is appended
            # after trimming before the upload (duration still reports the
            # original three blocks).
            expected = transcriber_module.pad_abrupt_clip_edges(expected)
            expected_payload = encode_cloud_multipart_from_recording(expected, "it", True)
            for payload, _timestamp in captured:
                self.assertEqual(payload, expected_payload)
            self.assertEqual([event["status"] for event in events].count("processing"), 5)
            self.assertEqual([event["status"] for event in events].count("listening"), 5)
        finally:
            engine._shutting_down = True
            engine.close_transcription_worker()
            transcriber_module.close_groq_client()
            client.close()


class TestRecordingSession(unittest.TestCase):
    def test_stop_is_idempotent_and_wakes_only_its_queue(self):
        session = _RecordingSession()
        # Immediate stop (drain 0) preserves old test semantics
        session.stop(drain_seconds=0)
        session.stop(drain_seconds=0)

        self.assertFalse(session.active.is_set())
        self.assertFalse(session.is_active)
        self.assertIsNone(session.queue.get_nowait())
        self.assertTrue(session.queue.empty())

    def test_stop_with_drain_keeps_tail_window(self):
        session = _RecordingSession()
        session.stop(drain_seconds=0.22)
        # During drain, is_active stays True and queue not yet poisoned
        self.assertFalse(session.active.is_set())
        self.assertTrue(session.is_active)
        self.assertTrue(session.queue.empty())
        # After drain, sentinel appears and is_active flips
        import time
        time.sleep(0.26)
        self.assertFalse(session.is_active)
        self.assertIsNone(session.queue.get_nowait())

    def test_stopped_session_callback_does_not_enqueue_audio(self):
        engine = WhisperEngine()
        session = _RecordingSession()
        session.stop(drain_seconds=0)
        block = np.ones((BLOCK_SIZE, 1), dtype=np.float32)

        engine.audio_callback(
            block,
            BLOCK_SIZE,
            None,
            None,
            session.queue,
            recording_active=session.is_active,
        )

        self.assertIsNone(session.queue.get_nowait())
        self.assertTrue(session.queue.empty())

    def test_draining_callback_still_enqueues_tail(self):
        engine = WhisperEngine()
        session = _RecordingSession()
        session.stop(drain_seconds=0.22)
        block = np.ones((BLOCK_SIZE, 1), dtype=np.float32)
        engine.audio_callback(
            block,
            BLOCK_SIZE,
            None,
            None,
            session.queue,
            recording_active=session.is_active,
        )
        # During drain, audio must still be enqueued (tail capture)
        self.assertFalse(session.queue.empty())
        # Cleanup drain timer
        import time
        time.sleep(0.26)
        # Drain remaining
        while not session.queue.empty():
            try:
                session.queue.get_nowait()
            except Exception:
                break


# ---------------------------------------------------------------------------
# Download model error handling
# ---------------------------------------------------------------------------
class TestDownloadModel(unittest.TestCase):

    @patch("sys.stdout", new_callable=io.StringIO)
    def test_download_error_logged(self, mock_stdout):
        """If hf_hub_download raises, the error is logged as JSON."""
        engine = WhisperEngine()

        with tempfile.TemporaryDirectory() as temp_dir:
            engine.models_dir = temp_dir

            with patch("whisper_engine.native_parakeet.helper_path", return_value="helper"), \
                 patch("whisper_engine.native_parakeet.download", side_effect=OSError("disk full")):
                engine.download_model("parakeet-ultra")

        output_lines = mock_stdout.getvalue().strip().split("\n")
        parsed = [json.loads(l) for l in output_lines if l]
        error_logs = [p for p in parsed if p.get("status") == "download_error"]
        self.assertTrue(len(error_logs) >= 1)
        self.assertIn("disk full", error_logs[0]["message"])

    @patch("sys.stdout", new_callable=io.StringIO)
    def test_download_success_logs_complete(self, mock_stdout):
        engine = WhisperEngine()

        with tempfile.TemporaryDirectory() as temp_dir:
            engine.models_dir = temp_dir

            with patch("whisper_engine.native_parakeet.helper_path", return_value="helper"), \
                 patch("whisper_engine.native_parakeet.download"), \
                 patch("whisper_engine.parakeet._load_native", return_value=MagicMock()):
                engine.download_model("parakeet-ultra")

        output_lines = mock_stdout.getvalue().strip().split("\n")
        parsed = [json.loads(l) for l in output_lines if l]
        statuses = [p["status"] for p in parsed]
        self.assertIn("downloading", statuses)
        self.assertIn("download_complete", statuses)


# ---------------------------------------------------------------------------
# Instant stop: optimistic `processing` with background tail drain
# ---------------------------------------------------------------------------
class TestInstantStop(unittest.TestCase):
    """Stop must notify the UI immediately while keeping tail audio."""

    def test_stop_emits_processing_immediately_and_drains_in_background(self):
        engine = WhisperEngine()
        session = _RecordingSession(provider="cloud")
        session.listening_notified = True  # simulate transcribe past `listening`
        with engine._recording_lock:
            engine._active_session = session
            engine.is_recording = True
        events = []
        engine.log = events.append

        started = time.monotonic()
        engine.stop_recording()
        elapsed = time.monotonic() - started

        # UI signal is synchronous: no 220ms wait on the stop path.
        self.assertLess(elapsed, 0.05)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["status"], "processing")
        # Capture still open: tail blocks must be accepted, no sentinel yet.
        self.assertTrue(session.is_active)
        self.assertTrue(session.queue.empty())

        time.sleep(0.26)
        self.assertFalse(session.is_active)
        self.assertIsNone(session.queue.get_nowait())
        # Duplicate stop stays silent (overlay/frontend already dedup too).
        engine.stop_recording()
        self.assertEqual(len(events), 1)

    def test_stop_before_listening_leaves_ui_idle(self):
        engine = WhisperEngine()
        session = _RecordingSession(provider="cloud")
        # listening_notified False: stop raced startup, nothing shown yet.
        with engine._recording_lock:
            engine._active_session = session
            engine.is_recording = True
        events = []
        engine.log = events.append

        engine.stop_recording()

        self.assertEqual(events, [])
        time.sleep(0.26)
        self.assertFalse(session.is_active)

    def test_transcribe_emits_single_processing_with_early_stop(self):
        import sounddevice as sd

        engine = WhisperEngine()
        engine.models_dir = "/models"
        engine.provider = "cloud"
        block = np.ones((BLOCK_SIZE,), dtype=np.float32)
        events = []
        def log(event):
            events.append(event)
            if event.get("status") == "listening":
                engine.stop_recording()
        engine.log = log
        captured = {}

        class FakeInputStream:
            def __init__(self, **kwargs):
                pass

            def __enter__(self):
                engine.audio_queue.put(block.copy())
                return self

            def __exit__(self, *_args):
                return False

        def fake_process(recording, *_args, **_kwargs):
            captured["recording"] = recording.copy()

        with patch.object(sd, "InputStream", FakeInputStream):
            with patch.object(engine, "_process_recording", side_effect=fake_process):
                session = _RecordingSession(provider="cloud")
                with engine._recording_lock:
                    engine._active_session = session
                    engine.audio_queue = session.queue
                    engine.is_recording = True
                engine.transcribe(None, "parakeet-ultra", capture_session=session)

        kinds = [e.get("status") for e in events]
        self.assertIn("listening", kinds)
        # Exactly one processing: early emit wins, post-loop skips duplicate.
        self.assertEqual(kinds.count("processing"), 1)
        self.assertLess(kinds.index("processing") - kinds.index("listening"), 2)
        # Payload keeps the block queued before stop (no cut from early flag).
        self.assertIn("recording", captured)
        self.assertGreaterEqual(captured["recording"].size, BLOCK_SIZE)
        self.assertTrue(np.all(captured["recording"][-BLOCK_SIZE:] == 1.0))

    def test_volume_suppressed_during_drain_but_tail_kept(self):
        from whisper_engine import audio as audio_module

        engine = WhisperEngine()
        session = _RecordingSession(provider="cloud")
        session.listening_notified = True
        with engine._recording_lock:
            engine._active_session = session
            engine.audio_queue = session.queue
            engine.is_recording = True
        events = []
        engine.log = events.append
        engine.stop_recording()  # early processing + drain starts
        self.assertEqual(events[0]["status"], "processing")

        # Simulate one callback block arriving during the drain window.
        import sounddevice as sd  # noqa: F401 (keeps test env parity)

        block = np.ones((BLOCK_SIZE, 1), dtype=np.float32)
        # Reproduce transcribe's filtered session_log path.
        def session_log(data):
            if data.get("status") == "volume" and getattr(
                session, "processing_notified", False
            ):
                return
            engine.log(data)

        audio_module.audio_callback(
            block, BLOCK_SIZE, None, None, session.queue, session.is_active, session_log
        )
        # Tail audio kept, meter dropped.
        self.assertFalse(session.queue.empty())
        self.assertEqual(
            [e.get("status") for e in events].count("volume"), 0
        )
        time.sleep(0.26)
        while not session.queue.empty():
            try:
                session.queue.get_nowait()
            except Exception:
                break


# ---------------------------------------------------------------------------
# Constants sanity check
# ---------------------------------------------------------------------------
class TestConstants(unittest.TestCase):

    def test_sample_rate(self):
        self.assertEqual(SAMPLE_RATE, 16000)

    def test_block_size(self):
        self.assertEqual(BLOCK_SIZE, 512)


# ---------------------------------------------------------------------------
# Parakeet Ultra local backend -- cloud paths untouched
# ---------------------------------------------------------------------------
class TestParakeetBackend(unittest.TestCase):
    def setUp(self):
        from whisper_engine import parakeet as parakeet_module
        from whisper_engine.constants import DEFAULT_LOCAL_MODEL, PARAKEET_MODEL_ID
        self.parakeet = parakeet_module
        self.PARAKEET_MODEL_ID = PARAKEET_MODEL_ID
        self.assertEqual(DEFAULT_LOCAL_MODEL, "parakeet-ultra")

    def test_model_routing(self):
        self.assertTrue(self.parakeet.is_parakeet_model(self.PARAKEET_MODEL_ID))
        self.assertFalse(self.parakeet.is_parakeet_model("large-v3-turbo-q5_0"))
        self.assertFalse(self.parakeet.is_parakeet_model("medium"))

    def test_verify_reports_missing_files(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            is_valid, msg = self.parakeet.verify(temp_dir)
            self.assertFalse(is_valid)
            self.assertIn("File modello mancante", msg)

    def test_verify_accepts_complete_model_dir(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            with patch("whisper_engine.native_parakeet.verify", return_value=True):
                self.assertEqual(self.parakeet.verify(temp_dir), (True, "OK"))

    @patch("sys.stdout", new_callable=io.StringIO)
    def test_legacy_id_load_uses_ultra_without_fallback(self, _mock_stdout):
        engine = WhisperEngine()
        engine.models_dir = "/models"
        adapter = MagicMock()
        events = []
        with patch("whisper_engine.model.parakeet_backend.load", return_value=adapter) as mock_load:
            engine.log = events.append
            engine.load_model("parakeet-tdt-0.6b-v3-int8")
        mock_load.assert_called_once()
        self.assertIs(engine.model, adapter)
        self.assertEqual(engine.current_model_size, "parakeet-ultra")

    @patch("sys.stdout", new_callable=io.StringIO)
    def test_parakeet_download_fetches_and_warms_ultra_gguf(self, mock_stdout):
        engine = WhisperEngine()
        with tempfile.TemporaryDirectory() as temp_dir:
            engine.models_dir = temp_dir
            with patch("whisper_engine.native_parakeet.helper_path", return_value="helper"), \
                 patch("whisper_engine.native_parakeet.download") as mock_dl, \
                 patch("whisper_engine.parakeet._load_native", return_value=MagicMock()):
                engine.download_model(self.PARAKEET_MODEL_ID)
            mock_dl.assert_called_once()
        statuses = [
            json.loads(line).get("status")
            for line in mock_stdout.getvalue().splitlines()
            if line
        ]
        self.assertIn("downloading", statuses)
        self.assertIn("download_complete", statuses)

    @patch("sys.stdout", new_callable=io.StringIO)
    def test_parakeet_load_without_native_helper_fails_clearly(self, mock_stdout):
        with tempfile.TemporaryDirectory() as temp_dir:
            with patch("whisper_engine.native_parakeet.helper_path", return_value=None):
                with self.assertRaisesRegex(RuntimeError, "Motore nativo Parakeet Ultra"):
                    self.parakeet.load(temp_dir, ipc_module.log)

    def test_parakeet_adapter_matches_whisper_transcribe_shape(self):
        stream = MagicMock()
        stream.result.text = "  ciao mondo  "
        recognizer = MagicMock()
        recognizer.create_stream.return_value = stream
        adapter = self.parakeet.ParakeetRecognizer(recognizer)

        recording = np.linspace(-0.5, 0.5, SAMPLE_RATE, dtype=np.float32)
        segments = adapter.transcribe(recording, language="it")

        self.assertEqual(len(segments), 1)
        self.assertEqual(segments[0].text, "ciao mondo")
        stream.accept_waveform.assert_called_once()
        waveform = stream.accept_waveform.call_args.kwargs["waveform"]
        self.assertEqual(waveform.dtype, np.float32)
        self.assertEqual(waveform.ndim, 1)
        np.testing.assert_array_equal(waveform, recording)
        recognizer.decode_stream.assert_called_once_with(stream)

    @patch("sys.stdout", new_callable=io.StringIO)
    def test_local_transcription_accepts_parakeet_adapter(self, mock_stdout):
        engine = WhisperEngine()
        engine.models_dir = "/models"
        adapter = MagicMock()
        segment = MagicMock()
        segment.text = "prova parakeet"
        adapter.transcribe.return_value = [segment]
        with patch.object(engine, "load_model"):
            engine.model = adapter
            engine._transcribe_local(
                np.full(SAMPLE_RATE, 0.05, dtype=np.float32),
                self.PARAKEET_MODEL_ID,
                "it",
                1.0,
            )
        results = [
            json.loads(line)
            for line in mock_stdout.getvalue().splitlines()
            if line
        ]
        result_logs = [p for p in results if p.get("status") == "result"]
        self.assertEqual(len(result_logs), 1)
        self.assertEqual(result_logs[0]["text"], "prova parakeet")


# ---------------------------------------------------------------------------
# Local speed rounds: trim, silence gate, inference threads (cloud untouched)
# ---------------------------------------------------------------------------
class TestLocalSpeedRounds(unittest.TestCase):
    def _long_recording(self, amplitude=0.1):
        recording = np.full(SAMPLE_RATE * 70 + 37, amplitude, dtype=np.float32)
        for second in (20, 40, 60):
            recording[second * SAMPLE_RATE:second * SAMPLE_RATE + 4800] = 0
        return recording

    def test_parakeet_splits_at_pauses_without_losing_samples(self):
        from whisper_engine.parakeet import _split_at_pauses
        recording = self._long_recording()
        chunks = _split_at_pauses(recording)
        self.assertGreaterEqual(len(chunks), 3)
        np.testing.assert_array_equal(np.concatenate(chunks), recording)
        for chunk in chunks:
            self.assertTrue(np.shares_memory(chunk, recording))
            self.assertLessEqual(chunk.size, 28 * SAMPLE_RATE)
        for left, right in zip(chunks, chunks[1:]):
            self.assertEqual(left[-1], 0)
            self.assertEqual(right[0], 0)

    def test_parakeet_keeps_short_recording_in_one_stream(self):
        from whisper_engine.parakeet import _split_at_pauses
        recording = self._long_recording()[:SAMPLE_RATE * 25]
        chunks = _split_at_pauses(recording)
        self.assertEqual(len(chunks), 1)
        self.assertIs(chunks[0], recording)

    def test_parakeet_bounds_continuous_speech_with_low_energy_cuts(self):
        from whisper_engine.parakeet import _split_at_pauses
        recording = np.full(SAMPLE_RATE * 70, 0.1, dtype=np.float32)
        recording[20 * SAMPLE_RATE:20 * SAMPLE_RATE + 1280] = 0
        chunks = _split_at_pauses(recording)
        self.assertGreater(len(chunks), 1)
        self.assertLessEqual(max(chunk.size for chunk in chunks), 28 * SAMPLE_RATE)
        np.testing.assert_array_equal(np.concatenate(chunks), recording)

    def test_parakeet_pause_detection_scales_to_weak_speech_and_ignores_click(self):
        from whisper_engine.parakeet import _split_at_pauses
        recording = self._long_recording(amplitude=0.0002)
        recording[0] = 1
        chunks = _split_at_pauses(recording)
        self.assertGreaterEqual(len(chunks), 3)
        np.testing.assert_array_equal(np.concatenate(chunks), recording)
        for left, right in zip(chunks, chunks[1:]):
            self.assertEqual(left[-1], 0)
            self.assertEqual(right[0], 0)

    def test_parakeet_preserves_uncertain_noisy_pauses(self):
        from whisper_engine.parakeet import _split_at_pauses
        recording = self._long_recording(amplitude=0.05)
        recording[recording == 0] = 0.003
        chunks = _split_at_pauses(recording)
        self.assertEqual(len(chunks), 3)
        self.assertLessEqual(max(chunk.size for chunk in chunks), 28 * SAMPLE_RATE)
        np.testing.assert_array_equal(np.concatenate(chunks), recording)

    def test_parakeet_retains_speech_before_a_late_first_pause(self):
        from whisper_engine.parakeet import _split_at_pauses
        recording = np.full(SAMPLE_RATE * 100, 0.1, dtype=np.float32)
        recording[65 * SAMPLE_RATE:65 * SAMPLE_RATE + 4800] = 0
        chunks = _split_at_pauses(recording)
        self.assertGreaterEqual(len(chunks), 2)
        np.testing.assert_array_equal(np.concatenate(chunks), recording)
        self.assertLessEqual(max(chunk.size for chunk in chunks), 28 * SAMPLE_RATE)

    def test_parakeet_long_adapter_keeps_order_repetitions_and_last_word(self):
        from whisper_engine.parakeet import ParakeetRecognizer
        streams = [MagicMock() for _ in range(4)]
        for stream, text in zip(
            streams,
            ("prima parola", "parola ripetuta", "terza parte", "ultima parola"),
        ):
            stream.result.text = text
        recognizer = MagicMock()
        recognizer.create_stream.side_effect = streams
        events = []
        recording = self._long_recording()
        transcriber_module.transcribe_local(
            ParakeetRecognizer(recognizer), recording, "it", 70.0, False, events.append,
        )
        self.assertEqual(recognizer.decode_stream.call_count, 4)
        self.assertEqual(events, [{
            "status": "result", "text": "prima parola parola ripetuta terza parte ultima parola",
            "duration": 70.0,
        }])
        padding = int(CLOUD_EDGE_PAD_SECONDS * SAMPLE_RATE)
        originals = []
        for index, stream in enumerate(streams):
            waveform = stream.accept_waveform.call_args.kwargs["waveform"]
            leading = padding if index else 0
            end = -padding if index < len(streams) - 1 else None
            if leading:
                self.assertTrue(np.all(waveform[:leading] == 0))
            if end:
                self.assertTrue(np.all(waveform[end:] == 0))
            originals.append(waveform[leading:end])
        heard = np.concatenate(originals)
        np.testing.assert_array_equal(heard[padding:-padding], recording)

    def test_parakeet_active_chunks_keep_native_handle_when_model_is_unloaded(self):
        from whisper_engine.parakeet import ParakeetRecognizer
        recognizer = MagicMock()
        recognizer.create_stream.side_effect = [MagicMock() for _ in range(4)]
        adapter = ParakeetRecognizer(recognizer)
        recognizer.decode_stream.side_effect = lambda stream: adapter.close()
        segments = adapter.transcribe(self._long_recording())
        self.assertEqual(len(segments), 4)
        self.assertEqual(recognizer.decode_stream.call_count, 4)
        self.assertIsNone(adapter._recognizer)

    def test_parakeet_compacts_only_long_digital_silence(self):
        from whisper_engine.parakeet import _compact_digital_pauses
        recording = self._long_recording(amplitude=0.0002)
        recording[25 * SAMPLE_RATE:37 * SAMPLE_RATE] = 0
        before = recording.copy()
        compacted = _compact_digital_pauses(recording)
        self.assertLess(compacted.size, recording.size)
        np.testing.assert_array_equal(compacted[compacted != 0], recording[recording != 0])
        np.testing.assert_array_equal(recording, before)
        self.assertEqual(recording.size - compacted.size, 12 * SAMPLE_RATE - int(0.64 * SAMPLE_RATE))

    def test_parakeet_preserves_very_weak_sound_inside_a_long_pause(self):
        from whisper_engine.parakeet import _compact_digital_pauses
        recording = self._long_recording()
        recording[25 * SAMPLE_RATE:37 * SAMPLE_RATE] = np.float32(1e-8)
        compacted = _compact_digital_pauses(recording)
        self.assertIs(compacted, recording)

    def test_parakeet_compacted_inference_keeps_original_result_duration_and_weak_samples(self):
        from whisper_engine.parakeet import ParakeetRecognizer
        recording = self._long_recording(amplitude=0.0002)
        recording[25 * SAMPLE_RATE:37 * SAMPLE_RATE] = 0
        recognizer = MagicMock()
        recognizer.create_stream.return_value.result.text = "voce"
        events = []
        duration = recording.size / SAMPLE_RATE
        transcriber_module.transcribe_local(
            ParakeetRecognizer(recognizer), recording, "it", duration, False, events.append,
        )
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["status"], "result")
        self.assertEqual(events[0]["duration"], duration)
        accepted = recognizer.create_stream.return_value.accept_waveform.call_args_list
        heard = np.concatenate([call.kwargs["waveform"] for call in accepted])
        np.testing.assert_array_equal(heard[heard != 0], recording[recording != 0])
        self.assertLess(heard.size, recording.size)

    def _engine(self):
        engine = WhisperEngine()
        engine.models_dir = "/models"
        return engine

    def test_parakeet_loads_the_same_native_model_on_cpu(self):
        from whisper_engine import parakeet as parakeet_module
        from whisper_engine import native_parakeet
        log = lambda _event: None
        with tempfile.TemporaryDirectory() as temp_dir:
            with patch.object(native_parakeet, "helper_path", return_value="helper"), \
                 patch.object(native_parakeet, "verify", return_value=True), \
                 patch.object(native_parakeet, "gpu_available", return_value=False), \
                 patch.object(native_parakeet, "load", return_value=MagicMock()) as load:
                parakeet_module.load(temp_dir, log)
        load.assert_called_once_with(parakeet_module.model_dir(temp_dir), log, cpu_only=True)

    def test_prepare_local_recording_is_zero_copy_for_engine_input(self):
        recording = np.ones(SAMPLE_RATE, dtype=np.float32)
        prepared = transcriber_module._prepare_local_recording(recording)
        self.assertTrue(np.shares_memory(prepared, recording))

    def test_prepare_local_recording_normalizes_foreign_input(self):
        prepared = transcriber_module._prepare_local_recording(
            np.ones((16, 1), dtype=np.float64)
        )
        self.assertEqual(prepared.dtype, np.float32)
        self.assertEqual(prepared.ndim, 1)

    def test_local_transcribe_trims_edge_silence_before_inference(self):
        engine = self._engine()
        adapter = MagicMock()
        segment = MagicMock()
        segment.text = "ok"
        adapter.transcribe.return_value = [segment]
        engine.model = adapter
        events = []
        engine.log = events.append

        speech = np.full(SAMPLE_RATE, 0.05, dtype=np.float32)
        padded = np.concatenate([np.zeros(SAMPLE_RATE), speech, np.zeros(SAMPLE_RATE)])
        with patch.object(engine, "load_model"):
            engine._transcribe_local(padded, "parakeet-ultra", "it", 3.0)

        heard = adapter.transcribe.call_args.args[0]
        self.assertLess(heard.size, padded.size)
        self.assertGreaterEqual(heard.size, speech.size)
        self.assertEqual(events[-1]["status"], "result")
        self.assertEqual(events[-1]["text"], "ok")

    def test_local_transcribe_skips_inference_on_pure_silence(self):
        engine = self._engine()
        adapter = MagicMock()
        engine.model = adapter
        events = []
        engine.log = events.append

        with patch.object(engine, "load_model"):
            engine._transcribe_local(
                np.zeros(SAMPLE_RATE, dtype=np.float32),
                "parakeet-ultra",
                "it",
                1.0,
            )

        adapter.transcribe.assert_not_called()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["status"], "result")
        self.assertEqual(events[0]["text"], "")
        self.assertEqual(events[0]["duration"], 1.0)

    def test_local_transcribe_keeps_weak_words_and_consonants(self):
        model = MagicMock()
        segment = MagicMock(text="test transcript")
        model.transcribe.return_value = [segment]
        recording = np.zeros(SAMPLE_RATE * 5, dtype=np.float32)
        recording[SAMPLE_RATE : SAMPLE_RATE * 4] = 0.0002
        recording[SAMPLE_RATE * 2 : SAMPLE_RATE * 3] = 0.1
        events = []
        transcriber_module.transcribe_local(
            model, recording, "it", 5.0, False, events.append,
        )
        heard = model.transcribe.call_args.args[0]
        self.assertEqual(np.count_nonzero(heard), SAMPLE_RATE * 3)
        self.assertEqual(events[-1]["text"], "test transcript")


# ---------------------------------------------------------------------------
# Local quality profile: manual file transcriptions trade decode time for text
# ---------------------------------------------------------------------------
class TestLocalQualityProfile(unittest.TestCase):
    def _native_session(self, captured):
        from whisper_engine import native_parakeet

        session = native_parakeet.NativeSession.__new__(native_parakeet.NativeSession)
        session.lock = threading.Lock()
        session.process = MagicMock()
        session.process.poll.return_value = None

        def exchange(command, audio=None, timeout=60):
            captured["command"] = command
            return {"status": "result", "text": "ciao"}

        session._exchange = exchange
        return session

    def test_quality_request_carries_the_accuracy_profile(self):
        captured = {}
        session = self._native_session(captured)
        text = session.transcribe(np.zeros(1600, dtype=np.float32), quality=True, language="it")
        self.assertEqual(text, "ciao")
        self.assertEqual(captured["command"]["samples"], 1600)
        self.assertIs(captured["command"]["quality"], True)
        self.assertEqual(captured["command"]["language"], "it")

    def test_dictation_request_keeps_the_fast_profile(self):
        captured = {}
        session = self._native_session(captured)
        session.transcribe(np.zeros(1600, dtype=np.float32))
        self.assertEqual(captured["command"], {"command": "transcribe", "samples": 1600})

    def test_recognizer_forwards_quality_and_language_to_every_chunk(self):
        from whisper_engine import native_parakeet

        session = MagicMock()
        session.transcribe.return_value = "ciao"
        recognizer = native_parakeet.NativeRecognizer(session)
        recording = np.zeros(SAMPLE_RATE * 5, dtype=np.float32)
        recording[SAMPLE_RATE:SAMPLE_RATE * 4] = 0.1

        segments = recognizer.transcribe(recording, language="it", quality=True)

        self.assertEqual(segments[0].text, "ciao")
        kwargs = session.transcribe.call_args.kwargs
        self.assertIs(kwargs["quality"], True)
        self.assertEqual(kwargs["language"], "it")

    def test_recognizer_keeps_autodetect_for_dictation(self):
        from whisper_engine import native_parakeet

        session = MagicMock()
        session.transcribe.return_value = "ciao"
        recognizer = native_parakeet.NativeRecognizer(session)

        recognizer.transcribe(np.full(SAMPLE_RATE, 0.1, dtype=np.float32), language="it")

        kwargs = session.transcribe.call_args.kwargs
        self.assertIs(kwargs["quality"], False)
        self.assertIsNone(kwargs["language"])

    def test_transcribe_local_forwards_the_quality_request(self):
        model = MagicMock()
        model.transcribe.return_value = [MagicMock(text="testo")]
        recording = np.full(SAMPLE_RATE, 0.1, dtype=np.float32)
        events = []

        transcriber_module.transcribe_local(
            model, recording, "it", 1.0, False, events.append, quality=True,
        )

        self.assertIs(model.transcribe.call_args.kwargs["quality"], True)
        self.assertEqual(events[-1]["text"], "testo")

    def test_quality_file_gets_a_length_scaled_inference_budget(self):
        # Quality decoding is slower on purpose: a long file must not hit the
        # dictation timeout that exists to unblock a waiting user.
        self.assertEqual(transcriber_module.transcription_timeout(3.0), 60)
        self.assertEqual(transcriber_module.transcription_timeout(600.0, quality=True), 3600)
        self.assertEqual(transcriber_module.transcription_timeout(2.0, quality=True), 60)


# ---------------------------------------------------------------------------
# RAM release + backend probe (unload_model / check_backend IPC)
# ---------------------------------------------------------------------------
class TestRamReleaseAndBackendProbe(unittest.TestCase):
    def test_recognizer_close_drops_native_handle(self):
        from whisper_engine.parakeet import ParakeetRecognizer
        adapter = ParakeetRecognizer(MagicMock())
        self.assertIsNotNone(adapter._recognizer)
        adapter.close()
        self.assertIsNone(adapter._recognizer)

    def test_backend_status_reports_missing_native_helper_actionably(self):
        from whisper_engine import parakeet as parakeet_module
        with patch("whisper_engine.native_parakeet.helper_path", return_value=None):
            self.assertFalse(parakeet_module.is_backend_available())
            status = parakeet_module.backend_status()
        self.assertFalse(status["available"])
        self.assertIn("Motore nativo Parakeet Ultra", status["message"])

    def test_unload_model_frees_and_emits_unloaded(self):
        engine = WhisperEngine()
        adapter = MagicMock()
        engine.model = adapter
        engine.current_model_size = "parakeet-ultra"
        events = []
        engine.log = events.append
        with patch("whisper_engine.model.release_model") as mock_release, \
             patch("gc.collect") as mock_gc:
            freed = engine.unload_model()
        self.assertTrue(freed)
        mock_release.assert_called_once_with(adapter)
        mock_gc.assert_called_once()
        self.assertIsNone(engine.model)
        self.assertIsNone(engine.current_model_size)
        self.assertEqual(events[-1]["status"], "unloaded")

    def test_unload_model_without_resident_model_is_noop(self):
        engine = WhisperEngine()
        events = []
        engine.log = events.append
        self.assertFalse(engine.unload_model())
        self.assertEqual(events, [])

    def test_load_model_releases_previous_before_reload(self):
        engine = WhisperEngine()
        engine.models_dir = "/models"
        old_adapter = MagicMock()
        new_adapter = MagicMock()
        engine.model = old_adapter
        engine.current_model_size = "old-id"
        with patch("whisper_engine.model.parakeet_backend.load", return_value=new_adapter), \
             patch("whisper_engine.model.release_model") as mock_release, \
             patch("sys.stdout", new_callable=io.StringIO):
            engine.load_model("parakeet-ultra")
        mock_release.assert_called_once_with(old_adapter)
        self.assertIs(engine.model, new_adapter)

    def test_ipc_unload_model_emits_info_when_nothing_loaded(self):
        engine = WhisperEngine()
        engine.models_dir = "/models"
        events = []
        engine.log = events.append
        ipc_module.handle_command("unload_model", {}, engine)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["status"], "info")

    def test_ipc_unload_model_releases_resident_model(self):
        engine = WhisperEngine()
        engine.models_dir = "/models"
        engine.model = MagicMock()
        engine.current_model_size = "parakeet-ultra"
        events = []
        engine.log = events.append
        ipc_module.handle_command("unload_model", {}, engine)
        self.assertIsNone(engine.model)
        self.assertEqual(events[-1]["status"], "unloaded")

    def test_ipc_check_backend_reports_availability(self):
        engine = WhisperEngine()
        events = []
        engine.log = events.append
        with patch(
            "whisper_engine.model.backend_status",
            return_value={"available": False, "message": "manca l'helper nativo"},
        ):
            ipc_module.handle_command("check_backend", {}, engine)
        self.assertEqual(events[-1]["status"], "backend_status")
        self.assertFalse(events[-1]["available"])

    def test_ipc_get_status_reports_model_loaded_flag(self):
        engine = WhisperEngine()
        engine.provider = "local"
        engine.model = MagicMock()
        events = []
        engine.log = events.append
        ipc_module.handle_command("get_status", {}, engine)
        self.assertEqual(events[-1]["status"], "ready")
        self.assertTrue(events[-1].get("model_loaded"))

    def test_set_provider_to_cloud_unloads_ram(self):
        engine = WhisperEngine()
        engine.provider = "local"
        engine.model = MagicMock()
        engine.current_model_size = "parakeet-ultra"
        events = []
        engine.log = events.append
        with patch.object(engine, "prepare_groq_client"):
            ipc_module.handle_command("set_provider", {"provider": "cloud"}, engine)
        self.assertEqual(engine.provider, "cloud")
        self.assertIsNone(engine.model)
        self.assertTrue(any(e.get("status") == "unloaded" for e in events))

    def test_preload_skips_when_model_already_resident(self):
        engine = WhisperEngine()
        engine.models_dir = "/models"
        engine.model = MagicMock()
        engine.current_model_size = "parakeet-ultra"
        with patch("whisper_engine.model.preload_default_model") as mock_preload:
            engine._preload_default_model("parakeet-ultra")
        mock_preload.assert_not_called()

    def test_preload_serializes_first_transcription_model_load(self):
        engine = WhisperEngine()
        engine.models_dir = "/models"
        preload_started = threading.Event()
        release_preload = threading.Event()
        load_finished = threading.Event()
        preloaded_adapter = MagicMock()

        def blocking_preload(*_args, **_kwargs):
            preload_started.set()
            self.assertTrue(release_preload.wait(timeout=1))
            return preloaded_adapter, "parakeet-ultra"

        with patch(
            "whisper_engine.model.preload_default_model",
            side_effect=blocking_preload,
        ), patch("whisper_engine.model.load_model") as mock_load:
            preload_thread = threading.Thread(
                target=engine._preload_default_model,
                args=("parakeet-ultra",),
            )
            preload_thread.start()
            self.assertTrue(preload_started.wait(timeout=1))

            def load_model():
                engine.load_model("parakeet-ultra")
                load_finished.set()

            load_thread = threading.Thread(target=load_model)
            load_thread.start()
            self.assertFalse(load_finished.wait(timeout=0.05))

            release_preload.set()
            preload_thread.join(timeout=1)
            load_thread.join(timeout=1)

        self.assertFalse(preload_thread.is_alive())
        self.assertFalse(load_thread.is_alive())
        self.assertTrue(load_finished.is_set())
        mock_load.assert_not_called()
        self.assertIs(engine.model, preloaded_adapter)

    def test_preload_releases_duplicate_when_transcribe_wins_race(self):
        engine = WhisperEngine()
        engine.models_dir = "/models"
        raced_adapter = MagicMock()
        preloaded_adapter = MagicMock()

        def _win_race(*_args, **_kwargs):
            # Simulate a transcribe completing while preload was loading.
            engine.model = raced_adapter
            engine.current_model_size = "parakeet-ultra"
            return preloaded_adapter, "parakeet-ultra"

        with patch(
            "whisper_engine.model.preload_default_model", side_effect=_win_race
        ), patch("whisper_engine.model.release_model") as mock_release:
            engine._preload_default_model("parakeet-ultra")
        mock_release.assert_called_once_with(preloaded_adapter)
        self.assertIs(engine.model, raced_adapter)

    def test_process_recording_tags_local_result_with_provider(self):
        engine = WhisperEngine()
        adapter = MagicMock()
        segment = MagicMock()
        segment.text = "ciao locale"
        adapter.transcribe.return_value = [segment]
        engine.model = adapter
        events = []
        engine.log = events.append
        engine._process_recording(
            np.full(SAMPLE_RATE, 0.05, dtype=np.float32),
            "parakeet-ultra",
            "it",
            2.0,
            "local",
        )
        results = [e for e in events if e.get("status") == "result"]
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["provider"], "local")
        self.assertEqual(results[0]["text"], "ciao locale")

    def test_process_recording_tags_cloud_result_with_provider(self):
        engine = WhisperEngine()
        engine.groq_api_key = "test-key"
        events = []
        engine.log = events.append
        fake_response = MagicMock()
        fake_response.status_code = 200
        fake_response.content = "ciao cloud".encode("utf-8")
        fake_client = MagicMock()
        fake_client.send.return_value = fake_response
        with patch.object(
            transcriber_module, "acquire_groq_client", return_value=fake_client
        ), patch.object(transcriber_module, "release_groq_client"):
            engine._process_recording(
                np.full(SAMPLE_RATE * 2, 0.05, dtype=np.float32),
                "parakeet-ultra",
                "it",
                2.0,
                "cloud",
            )
        results = [e for e in events if e.get("status") == "result"]
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["provider"], "cloud")


class TestAudioFileTranscription(unittest.TestCase):
    """Local audio files use file_* events so dictation paste/stats stay untouched."""

    def _make_engine(self):
        engine = WhisperEngine()
        engine.models_dir = "/tmp/models"
        return engine

    def _payload(self, request_id="r", **overrides):
        pcm = np.zeros(SAMPLE_RATE, dtype=np.int16).tobytes()
        data = {
            "request_id": request_id,
            "samples": base64.b64encode(pcm).decode("ascii"),
            "provider": "local",
            "language": "it",
            "model": "parakeet-ultra",
        }
        data.update(overrides)
        return data

    @patch("sys.stdout", new_callable=io.StringIO)
    def test_cmd_transcribe_audio_file_uses_single_worker_executor(self, _):
        engine = self._make_engine()
        command = {"command": "transcribe_audio_file", "request_id": "r1", "samples": "AQ=="}
        lines = [json.dumps(command) + "\n", json.dumps({"command": "quit"}) + "\n"]
        with (
            patch("sys.stdin", io.StringIO("".join(lines))),
            patch.object(engine, "prepare_transcription_worker"),
            patch.object(engine, "_transcription_executor") as executor,
        ):
            engine.run()

        executor.submit.assert_called_once()
        target, payload = executor.submit.call_args.args
        self.assertEqual(target.__func__, WhisperEngine.transcribe_audio_file)
        self.assertIs(target.__self__, engine)
        self.assertEqual(payload["request_id"], "r1")

    @patch("sys.stdout", new_callable=io.StringIO)
    def test_local_file_result_uses_file_event(self, _):
        engine = self._make_engine()
        events = []
        engine.log = events.append
        captured = {}

        def emit_result(_recording, _model_size, _language, duration, log_func, **kwargs):
            captured.update(kwargs)
            log_func({"status": "result", "text": "ciao mondo", "duration": duration})

        with (
            patch("whisper_engine.engine.model_module.verify_model", return_value=(True, "")),
            patch.object(engine, "load_model", return_value=MagicMock()),
            patch.object(engine, "_transcribe_local", side_effect=emit_result),
            patch.object(engine, "unload_model") as unload,
        ):
            engine.transcribe_audio_file(self._payload("r2"))

        unload.assert_called_once_with(notify=False)

        results = [event for event in events if event.get("status") == "file_result"]
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["text"], "ciao mondo")
        self.assertEqual(results[0]["request_id"], "r2")
        self.assertEqual(results[0]["provider"], "local")
        # A manual file transcription must not reuse the dictation decode profile.
        self.assertIs(captured["quality"], True)
        self.assertFalse(any(event.get("status") == "result" for event in events))
        self.assertTrue(any(event.get("status") == "file_processing" for event in events))
        self.assertFalse(engine._file_transcription_busy)

    @patch("sys.stdout", new_callable=io.StringIO)
    def test_cloud_result_keeps_cloud_options(self, _):
        engine = self._make_engine()
        events = []
        engine.log = events.append
        captured = {}

        def emit_result(_recording, _language, _duration, _log, **kwargs):
            captured["options"] = kwargs["cloud_options"]
            _log({"status": "result", "text": "ciao cloud", "duration": 1.0})

        data = self._payload(
            "r3", provider="cloud", cloud_correct_uncertain=True,
            cloud_vocabulary="Traflix Voice", cloud_speech_filter=False,
        )
        with patch.object(engine, "_transcribe_cloud", side_effect=emit_result):
            engine.transcribe_audio_file(data)

        results = [event for event in events if event.get("status") == "file_result"]
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["provider"], "cloud")
        self.assertEqual(results[0]["text"], "ciao cloud")
        self.assertTrue(captured["options"][0])
        self.assertIn("Traflix Voice", captured["options"][1])
        self.assertFalse(captured["options"][2])

    @patch("sys.stdout", new_callable=io.StringIO)
    def test_rate_limit_becomes_file_error_not_empty_result(self, _):
        engine = self._make_engine()
        events = []
        engine.log = events.append

        def emit_rate_limit(_recording, _language, _duration, log_func, **_kwargs):
            log_func({"status": "rate_limit", "message": "Limite API Groq raggiunto."})
            log_func({"status": "ready", "message": "Motore Whisper pronto."})

        data = self._payload("r6", provider="cloud")
        with patch.object(engine, "_transcribe_cloud", side_effect=emit_rate_limit):
            engine.transcribe_audio_file(data)

        self.assertFalse(any(event.get("status") == "file_result" for event in events))
        errors = [event for event in events if event.get("status") == "file_error"]
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0]["message"], "Limite API Groq raggiunto.")

    @patch("sys.stdout", new_callable=io.StringIO)
    def test_no_speech_ready_becomes_empty_file_result(self, _):
        engine = self._make_engine()
        events = []
        engine.log = events.append

        def emit_no_speech(_recording, _language, _duration, log_func, **_kwargs):
            log_func({"status": "ready", "message": "Nessuna voce rilevata."})

        with patch.object(engine, "_transcribe_cloud", side_effect=emit_no_speech):
            engine.transcribe_audio_file(self._payload("r7", provider="cloud"))

        results = [event for event in events if event.get("status") == "file_result"]
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["text"], "")
        self.assertEqual(results[0]["message"], "Nessuna voce rilevata.")

    @patch("sys.stdout", new_callable=io.StringIO)
    def test_file_transcription_rejected_while_busy(self, _):
        engine = self._make_engine()
        engine._file_transcription_busy = True
        events = []
        engine.log = events.append
        engine.transcribe_audio_file({"request_id": "r8", "samples": ""})
        errors = [event for event in events if event.get("status") == "file_error"]
        self.assertEqual(len(errors), 1)
        self.assertIn("già in corso", errors[0]["message"])

    @patch("sys.stdout", new_callable=io.StringIO)
    def test_file_transcription_rejected_while_recording(self, _):
        engine = self._make_engine()
        engine.is_recording = True
        events = []
        engine.log = events.append
        engine.transcribe_audio_file({"request_id": "r4", "samples": ""})
        errors = [event for event in events if event.get("status") == "file_error"]
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0]["request_id"], "r4")

    @patch("sys.stdout", new_callable=io.StringIO)
    def test_missing_model_reports_download_hint(self, _):
        engine = self._make_engine()
        events = []
        engine.log = events.append
        with patch("whisper_engine.engine.model_module.verify_model", return_value=(False, "")):
            engine.transcribe_audio_file(self._payload("r9"))
        errors = [event for event in events if event.get("status") == "file_error"]
        self.assertEqual(len(errors), 1)
        self.assertIn("Scarica prima il modello", errors[0]["message"])

    @patch("sys.stdout", new_callable=io.StringIO)
    def test_invalid_or_oversized_payload_report_file_error(self, _):
        engine = self._make_engine()
        events = []
        engine.log = events.append
        engine.transcribe_audio_file({"request_id": "r5", "samples": "not-base64!!!"})
        engine.transcribe_audio_file({"request_id": "r10", "samples": "A" * 27_000_001})
        engine.transcribe_audio_file({"samples": "AQ=="})
        errors = [event for event in events if event.get("status") == "file_error"]
        self.assertEqual([event["request_id"] for event in errors], ["r5", "r10", ""])

    @patch("sys.stdout", new_callable=io.StringIO)
    def test_shutdown_guard_rejects_file_job(self, _):
        engine = self._make_engine()
        engine._shutting_down = True
        events = []
        engine.log = events.append
        engine.transcribe_audio_file(self._payload("r11"))
        errors = [event for event in events if event.get("status") == "file_error"]
        self.assertEqual(len(errors), 1)
        self.assertIn("chiusura", errors[0]["message"])


if __name__ == "__main__":
    unittest.main()
