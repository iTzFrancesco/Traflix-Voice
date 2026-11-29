import sys
import json
import queue
import threading
import time
import concurrent.futures
from functools import partial
from pathlib import Path
import numpy as np
import sounddevice as sd

from whisper_engine.constants import (
    SAMPLE_RATE,
    BLOCK_SIZE,
    CLOUD_TAIL_DRAIN_SECONDS,
    DEFAULT_LOCAL_MODEL,
)
from whisper_engine import model as model_module
from whisper_engine import audio as audio_module
from whisper_engine import transcriber, ipc
from whisper_engine.ready_microphone import ReadyMicrophone


_NO_SPEECH_MESSAGES = {
    "Nessun audio riconosciuto.",
    "Nessuna voce rilevata.",
    "Nessun audio catturato.",
}


class _RecordingSession:
    """Own the queue and stop signal for exactly one audio stream."""

    def __init__(
        self,
        capture_queue=None,
        provider=None,
        cloud_options=None,
    ):
        self.queue = capture_queue if capture_queue is not None else queue.SimpleQueue()
        self.provider = provider
        self.cloud_options = cloud_options
        self.active = threading.Event()
        self.active.set()
        # The callback runs under the CPython GIL. Reading this per-session
        # flag avoids an Event syscall on every PortAudio block while the
        # Event remains available for lifecycle checks outside the callback.
        self.is_active = True
        # Split UI signal from capture finalization: stop_recording() sets
        # processing_notified and emits `processing` immediately so the widget
        # reacts in <50ms, while the 220ms tail drain still runs in background.
        # listening_notified gates the early emit so a stop racing startup
        # cannot leave the UI stuck in `processing` with no result to follow.
        self.listening_notified = False
        self.processing_notified = False
        # Onset diagnostics: created_at marks the transcribe command, while
        # first_block_at marks the first microphone block. Their gap is the
        # window in which speech before the `listening` signal is lost.
        self.created_at = time.monotonic()
        self.first_block_at = None
        self._stop_lock = threading.Lock()
        self._stop_sent = False
        self._drain_timer = None
        self._cloud_keepwarm_timer = None
        self._cloud_keepwarm_cancelled = False

    def maintain_groq_connection(self, prepare_connection):
        """Refresh idle transport while this cloud capture remains active."""
        def renew():
            with self._stop_lock:
                self._cloud_keepwarm_timer = None
                if self._cloud_keepwarm_cancelled or not self.active.is_set():
                    return
                try:
                    if prepare_connection() is False:
                        return
                except Exception:
                    pass
                schedule()

        def schedule():
            timer = threading.Timer(60.0, renew)
            timer.daemon = True
            self._cloud_keepwarm_timer = timer
            timer.start()

        with self._stop_lock:
            if (
                self.provider != "cloud"
                or self._cloud_keepwarm_cancelled
                or not self.active.is_set()
                or self._cloud_keepwarm_timer is not None
            ):
                return
            schedule()

    def cancel_groq_keepwarm(self):
        with self._stop_lock:
            self._cloud_keepwarm_cancelled = True
            timer, self._cloud_keepwarm_timer = self._cloud_keepwarm_timer, None
            if timer is not None:
                timer.cancel()

    def stop(self, drain_seconds=CLOUD_TAIL_DRAIN_SECONDS):
        with self._stop_lock:
            self._cloud_keepwarm_cancelled = True
            timer, self._cloud_keepwarm_timer = self._cloud_keepwarm_timer, None
            if timer is not None:
                timer.cancel()
            if self._stop_sent:
                return
            self._stop_sent = True
            # Keep callback enqueuing for a short tail window to capture
            # weak fricative ends / reverb. The sentinel is delayed so the
            # capture loop drains the last 200ms instead of discarding it.
            if drain_seconds and drain_seconds > 0:
                # Do not clear is_active yet; let callback continue to queue
                self.active.clear()
                def _delayed_stop():
                    # Now actually stop enqueue and wake loop
                    self.is_active = False
                    try:
                        self.queue.put(None)
                    except Exception:
                        pass
                self._drain_timer = threading.Timer(drain_seconds, _delayed_stop)
                self._drain_timer.daemon = True
                self._drain_timer.start()
                return
            self.is_active = False
            self.active.clear()
            self.queue.put(None)


class WhisperEngine:
    def __init__(self):
        self.model = None
        self.current_model_size = None
        # Audio blocks are only transferred between the callback and the
        # capture worker. SimpleQueue avoids the task-tracking and condition
        # bookkeeping that Queue adds to this hot path.
        self.audio_queue = queue.SimpleQueue()
        self.is_recording = False
        self.keep_ready = False
        self.capture_device = None
        self._microphone = ReadyMicrophone(lambda **options: sd.InputStream(**options))
        self._microphone_executor = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="microphone")
        self._recording_lock = threading.Lock()
        self._file_lock = threading.Lock()
        self._file_transcription_busy = False
        self._active_session = None
        self.models_dir = None
        self._shutting_down = False
        self._model_lock = threading.Lock()
        self.current_device = "cpu"
        self.compute_device = "cpu"
        self.groq_api_key = None
        self.provider = "local"
        self.cloud_correct_uncertain = False
        self.cloud_vocabulary = ""
        self.cloud_speech_filter = False
        self._speech_gate = None
        self._speech_gate_lock = threading.Lock()
        self._speech_gate_prepared = False
        self._loading_in_progress = False
        # Capture must be independent from cloud/local processing. A request
        # can still be waiting on Groq when the user starts the next clip.
        self._capture_executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=1,
            thread_name_prefix="capture",
        )
        self._transcription_executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=1,
            thread_name_prefix="transcription",
        )

    def log(self, data):
        ipc.log(data)

    def verify_model(self, size):
        return model_module.verify_model(self.models_dir, size)

    def load_model(self, size):
        size = model_module.normalize_model_id(size)
        with self._model_lock:
            if self.model is not None and self.current_model_size == size:
                return model_module.retain_model(self.model)

            self._loading_in_progress = True
            try:
                # Release engine ownership before allocating the next backend.
                # Active captures retain their handle until processing ends.
                if self.model is not None:
                    model_module.release_model(self.model)
                    self.model = None
                    self.current_model_size = None
                    try:
                        import gc
                        gc.collect()
                    except Exception:
                        pass
                self.model = model_module.load_model(self.models_dir, size, self.log)
                self.current_model_size = size
                self._loading_in_progress = False
                return model_module.retain_model(self.model)
            except:
                self._loading_in_progress = False
                raise

    def unload_model(self, notify=True):
        """Drop the native recognizer and force a collection so RAM is freed now.

        Returns True when a model was actually resident. Emits `unloaded` when
        notify is True; file transcriptions release the model quietly.
        """
        with self._model_lock:
            if self.model is None:
                return False
            model, self.model = self.model, None
            self.current_model_size = None
        model_module.release_model(model)
        try:
            del model
        except Exception:
            pass
        try:
            import gc
            gc.collect()
        except Exception:
            pass
        if notify:
            self.log({"status": "unloaded", "message": "Modello locale rimosso dalla memoria."})
        return True

    def _preload_default_model(self, model_size=DEFAULT_LOCAL_MODEL):
        with self._model_lock:
            if self.model is not None:
                return
            # Keep the lock for the complete preload. A first transcription
            # can arrive while the background preload is constructing the
            # recognizer; serializing both paths avoids allocating two native
            # backends before either one is visible on the engine.
            loaded_model, size = model_module.preload_default_model(
                self.models_dir, model_size, self.log
            )
            if loaded_model is None:
                return
            if self._shutting_down or self.provider != "local":
                model_module.release_model(loaded_model)
                return
            if self.model is not None:
                # Retain the defensive cleanup for mocked/legacy backends
                # that publish a model while the preload call is running.
                model_module.release_model(loaded_model)
                try:
                    import gc
                    gc.collect()
                except Exception:
                    pass
                return
            self.model = loaded_model
            self.current_model_size = size

    def download_model(self, size):
        model_module.download_model(self.models_dir, size, self.log)

    def close_groq_client(self):
        transcriber.close_groq_client()

    def prepare_groq_client(self, api_key=None):
        # Capture the key that triggered prewarming. A delayed thread for an
        # older key must not replace the client selected by a newer setting or
        # resurrect a client while the sidecar is shutting down.
        key = self.groq_api_key if api_key is None else api_key
        if self._shutting_down or not key or key != self.groq_api_key:
            return
        if key:
            try:
                transcriber.get_groq_client(key)
            except Exception:
                # The normal transcription path reports configuration/import
                # errors to the UI; prewarming must never block startup.
                pass

    def stop_recording(self):
        with self._recording_lock:
            self.is_recording = False
            session = self._active_session
        # Wake only the current capture loop. A later recording owns a
        # different queue, so an old stop cannot poison the next session.
        if session is not None:
            # Optimistic UI: notify `processing` now so the widget leaves the
            # recording state in milliseconds. The session drain timer still
            # captures the 220ms tail in background; transcribe() skips its
            # duplicate post-loop emit via processing_notified. Gate on
            # listening_notified so a stop racing startup leaves UI idle.
            should_notify = (
                not self._shutting_down
                and getattr(session, "listening_notified", False)
                and not getattr(session, "processing_notified", False)
            )
            if should_notify:
                session.processing_notified = True
                self.log({"status": "processing", "message": "Trascrizione in corso..."})
            session.stop()
        else:
            self.audio_queue.put(None)

    def prepare_transcription_worker(self):
        """Start capture and processing workers before the first hotkey press."""
        self._capture_executor.submit(lambda: None).result()
        self._transcription_executor.submit(lambda: None).result()

    def start_transcription(
        self,
        device_id,
        model_size,
        language="it",
    ):
        """Dispatch recording without paying per-session thread startup."""
        audio_module.reset_volume_state()
        cloud_options = self._capture_cloud_options()
        session = _RecordingSession(provider=self.provider, cloud_options=cloud_options)
        with self._recording_lock:
            if self._file_transcription_busy:
                self.log({"status": "warning", "message": "Trascrizione da file in corso. Riprova tra poco."})
                return None
            previous = self._active_session
            self._active_session = session
            self.audio_queue = session.queue
            self.is_recording = True
        if previous is not None:
            previous.stop()
        capture = self._capture_executor.submit(
            self.transcribe,
            device_id,
            model_size,
            language,
            session.queue,
            session,
            True,
        )
        if session.provider == "cloud":
            if self.cloud_speech_filter:
                threading.Thread(target=self.prepare_speech_gate, daemon=True).start()

            def prepare_connection():
                if self._shutting_down or not session.active.is_set():
                    return False
                key = self.groq_api_key
                transcriber.prewarm_groq_connection(
                    key,
                    lambda: self._shutting_down or key != self.groq_api_key
                    or not session.active.is_set(),
                )
                return True

            prepare_connection()
            session.maintain_groq_connection(prepare_connection)
        return capture

    def _capture_cloud_options(self):
        if self.provider == "cloud":
            return self.cloud_correct_uncertain, self.cloud_vocabulary, self.cloud_speech_filter
        return None

    def configure_microphone(self, enabled, device=None):
        self.keep_ready = enabled is True
        self.capture_device = None if device in (None, "default", "") else device
        self._microphone_executor.submit(self._prepare_microphone)

    def _prepare_microphone(self):
        try:
            self._microphone.prepare(self.keep_ready and not self._shutting_down, self.capture_device)
        except Exception:
            if not self._shutting_down:
                self.log({"status": "warning", "message": "Microfono non pronto. Verrà riconnesso al prossimo dettato."})

    def close_transcription_worker(self):
        self._shutting_down = True
        # Let the capture worker consume the stop sentinel before closing the
        # processing executor; otherwise a final capture could race its
        # deferred submit during sidecar shutdown.
        self.stop_recording()
        self._capture_executor.shutdown(wait=True, cancel_futures=True)
        self._microphone_executor.shutdown(wait=True, cancel_futures=True)
        self._microphone.close()
        self._transcription_executor.shutdown(wait=False, cancel_futures=True)
        gate = self._speech_gate
        if gate is not None:
            gate.close()

    def prepare_speech_gate(self):
        with self._speech_gate_lock:
            if self._speech_gate_prepared or self._shutting_down:
                return
            self._speech_gate_prepared = True
        try:
            from whisper_engine.speech_gate import SpeechGate
            bundle_root = getattr(sys, "_MEIPASS", None)
            path = (Path(bundle_root) / "speech-vad" / "silero_vad.onnx" if bundle_root
                    else Path(__file__).resolve().parents[1] / "target" / "speech-vad" / "silero_vad.onnx")
            gate = SpeechGate(path)
            with self._speech_gate_lock:
                if self._shutting_down:
                    gate.close()
                    return
                self._speech_gate = gate
            if not gate.available:
                self.log({"status": "warning", "message": "Filtro del silenzio non disponibile. Verifica il pacchetto desktop."})
        except Exception:
            self.log({"status": "warning", "message": "Filtro del silenzio non disponibile. Verifica il pacchetto desktop."})

    def _detect_cloud_speech(self, recording):
        gate = self._speech_gate
        return gate.detect(recording) if gate is not None else None

    def audio_callback(
        self,
        indata,
        frames,
        time,
        status,
        capture_queue=None,
        recording_event=None,
        recording_active=None,
    ):
        if capture_queue is None:
            capture_queue = self.audio_queue
        if recording_active is not None:
            is_recording = recording_active
        elif recording_event is not None:
            is_recording = recording_event.is_set()
        else:
            is_recording = self.is_recording
        audio_module.audio_callback(
            indata, frames, time, status, capture_queue, is_recording, self.log
        )

    def _transcribe_cloud(
        self,
        recording,
        language,
        recording_duration,
        log_func=None,
        cloud_options=None,
    ):
        log = log_func or self.log
        correct_uncertain, vocabulary, speech_filter = cloud_options or (
            self.cloud_correct_uncertain, self.cloud_vocabulary, self.cloud_speech_filter)
        transcriber.transcribe_cloud(recording, language, recording_duration, self.groq_api_key,
                                     lambda: self._shutting_down, log, self.models_dir,
                                     correct_uncertain=correct_uncertain, vocabulary=vocabulary,
                                     speech_filter=speech_filter, speech_detector=self._detect_cloud_speech)

    def _transcribe_local(self, recording, model_size, language, recording_duration, log_func=None,
                          local_model=None, quality=False):
        log = log_func or self.log
        model = local_model
        if model is None:
            with self._model_lock:
                model = model_module.retain_model(self.model)
        if model is None:
            log({"status": "error", "message": "Modello scaricato durante la trascrizione."})
            if not self._shutting_down:
                log({"status": "ready", "message": "Motore Whisper pronto."})
            return
        transcriber.transcribe_local(model, recording, language, recording_duration,
                                     lambda: self._shutting_down, log, quality=quality)

    def _process_recording(
        self,
        recording,
        model_size,
        language,
        recording_duration,
        provider,
        cloud_options=None,
        capture_latency_ms=None,
        local_model=None,
    ):
        def tagged_log(data):
            # Tag every result with the backend that produced it so a dictation
            # is always attributable (local vs cloud) from the UI console and
            # any future history consumers. Other statuses stay untouched.
            if data.get("status") == "result" and "provider" not in data:
                data = {**data, "provider": provider}
            if (
                data.get("status") == "result"
                and capture_latency_ms is not None
                and "capture_latency_ms" not in data
            ):
                data = {**data, "capture_latency_ms": capture_latency_ms}
            self.log(data)

        try:
            if provider == "cloud":
                if cloud_options is None:
                    self._transcribe_cloud(recording, language, recording_duration, tagged_log)
                else:
                    self._transcribe_cloud(recording, language, recording_duration, tagged_log,
                                           cloud_options=cloud_options)
            else:
                if local_model is None:
                    self._transcribe_local(recording, model_size, language, recording_duration, tagged_log)
                else:
                    self._transcribe_local(recording, model_size, language, recording_duration, tagged_log,
                                           local_model=local_model)
        except Exception as e:
            self.log({"status": "error", "message": str(e)})
            if not self._shutting_down:
                self.log({"status": "ready", "message": "Motore Whisper pronto."})

    def transcribe(
        self,
        device_id,
        model_size,
        language="it",
        capture_queue=None,
        capture_session=None,
        defer_processing=False,
    ):
        session = capture_session

        def notify_cancelled_start():
            with self._recording_lock:
                if self._active_session is session and not self._shutting_down:
                    self.log({"status": "ready", "message": "Dettatura annullata."})

        try:
            if session is None:
                session = _RecordingSession(capture_queue, provider=self.provider,
                                            cloud_options=self._capture_cloud_options())
                with self._recording_lock:
                    self._active_session = session
                    self.audio_queue = session.queue
                    self.is_recording = True

            if not session.active.is_set() or self._shutting_down:
                notify_cancelled_start()
                return

            # Keep provider and model choices from the session start so a
            # settings change during capture cannot reroute this recording.
            provider = session.provider if session.provider is not None else self.provider
            local_model = None
            keep_ready = self.keep_ready
            if provider == "local" and not keep_ready:
                local_model = self.load_model(model_size)

            if not session.active.is_set():
                notify_cancelled_start()
                return
            # The capture context fences callbacks before draining final blocks.
            audio_data = []

            def session_log(data):
                # Keep enqueuing tail audio during drain, but drop the meter:
                # the UI already left `recording` on the early `processing`
                # and volume events would relight the pill after hide.
                if data.get("status") == "volume" and getattr(
                    session, "processing_notified", False
                ):
                    return
                self.log(data)

            def session_audio_callback(indata, frames, callback_time, status):
                audio_module.audio_callback(
                    indata,
                    frames,
                    callback_time,
                    status,
                    session.queue,
                    session.is_active,
                    session_log,
                )

            capture = (
                self._microphone.capture(device_id, session, session_audio_callback)
                if keep_ready else sd.InputStream(
                    device=device_id, channels=1, callback=session_audio_callback,
                    samplerate=SAMPLE_RATE, blocksize=BLOCK_SIZE, dtype="float32",
                )
            )
            with capture:
                if keep_ready and not session.active.is_set():
                    notify_cancelled_start()
                    return
                if session.active.is_set():
                    session.listening_notified = True
                    self.log({"status": "listening", "message": "In ascolto... parla ora."})
                # Capture already owns pre-roll and incoming audio while a cold
                # model loads, so speaking immediately never loses its onset.
                if provider == "local" and keep_ready:
                    local_model = self.load_model(model_size)
                while True:
                    data = session.queue.get()
                    if data is None:
                        break
                    if session.first_block_at is None:
                        session.first_block_at = time.monotonic()
                    audio_data.append(data)

            # Stream closure waits for callbacks already copying a block. The
            # stop sentinel can precede that block, so drain only after close.
            while True:
                try:
                    data = session.queue.get_nowait()
                except queue.Empty:
                    break
                if data is not None:
                    if session.first_block_at is None:
                        session.first_block_at = time.monotonic()
                    audio_data.append(data)

            # Early `processing` from stop_recording() already notified the UI;
            # skip the duplicate so sounds/logs fire once. The captured
            # samples remain untouched until the transcription buffer below.
            if not getattr(session, "processing_notified", False):
                self.log({"status": "processing", "message": "Trascrizione in corso..."})
                session.processing_notified = True

            if not audio_data:
                self.log({"status": "ready", "message": "Nessun audio catturato."})
                return

            # A very short cloud dictation can fit in one callback block. Keep
            # that already-owned mono array instead of allocating/copying it
            # through concatenate; multi-block recordings retain the existing
            # contiguous representation.
            recording = (
                audio_data[0]
                if len(audio_data) == 1
                else np.concatenate(audio_data, axis=0)
            )
            if recording.dtype != np.float32:
                recording = recording.astype(np.float32, copy=False)
            recording_duration = recording.size / SAMPLE_RATE

            # Meter events use raw capture samples. Adjust only this private
            # transcription buffer so the widget continues to show the mic's
            # unprocessed level.
            audio_module.apply_automatic_gain(recording)

            process_options = {}
            if session.cloud_options is not None:
                process_options["cloud_options"] = session.cloud_options
            if local_model is not None:
                process_options["local_model"] = local_model
            process = (partial(self._process_recording, **process_options)
                       if process_options else self._process_recording)
            if session.first_block_at is not None:
                capture_latency_ms = int((session.first_block_at - session.created_at) * 1000)
            else:
                capture_latency_ms = None
            if defer_processing:
                self._transcription_executor.submit(
                    process,
                    recording,
                    model_size,
                    language,
                    recording_duration,
                    provider,
                    capture_latency_ms=capture_latency_ms,
                )
            else:
                process(
                    recording,
                    model_size,
                    language,
                    recording_duration,
                    provider,
                    capture_latency_ms=capture_latency_ms,
                )

        except Exception as e:
            self.log({"status": "error", "message": str(e)})
            if not self._shutting_down:
                self.log({"status": "ready", "message": "Motore Whisper pronto."})
        finally:
            if session is not None:
                session.cancel_groq_keepwarm()
                if self.keep_ready or self._microphone.stream is not None:
                    self._microphone_executor.submit(self._prepare_microphone)
                with self._recording_lock:
                    if self._active_session is session:
                        self._active_session = None
                        self.is_recording = False

    def transcribe_audio_file(self, data):
        """Transcribe PCM samples decoded by the WebView from a local audio file.

        File transcriptions always run on the local recognizer in its accuracy
        profile: a manual transcription can wait, so the helper decodes without
        speculative drafts and returns punctuation, number formatting and the
        hinted language. They report through `file_*` events: the normal
        `result` event would trigger clipboard auto-paste and dictation stats,
        which make no sense here.
        """
        import base64

        request_id = data.get("request_id") or ""
        provider = data.get("provider", "local")
        if not request_id:
            self.log({"status": "file_error", "request_id": request_id,
                      "message": "Richiesta senza identificativo."})
            return
        # The recording gate and the file gate share _recording_lock so a hotkey
        # press cannot race the guard. Both jobs also share _transcription_executor
        # (single worker), which serializes inference with a dictation still in
        # its post-processing phase after is_recording has already been cleared.
        with self._recording_lock:
            with self._file_lock:
                if self._shutting_down:
                    self.log({"status": "file_error", "request_id": request_id,
                              "message": "Motore in chiusura."})
                    return
                if self._file_transcription_busy:
                    self.log({"status": "file_error", "request_id": request_id,
                              "message": "È già in corso una trascrizione da file."})
                    return
                if self.is_recording or self._active_session is not None:
                    self.log({"status": "file_error", "request_id": request_id,
                              "message": "Termina prima la dettatura in corso."})
                    return
                self._file_transcription_busy = True

        try:
            samples = data.get("samples") or ""
            # 10 minutes at 16 kHz int16 is ~19.2 MB PCM, ~25.6 MB base64.
            # Reject oversized IPC before paying for base64 and numpy copies.
            if not isinstance(samples, str) or len(samples) > 27_000_000:
                raise ValueError("Payload audio non valido.")
            raw = base64.b64decode(samples, validate=True)
            recording = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
            if not 0 < recording.size <= SAMPLE_RATE * 600:
                raise ValueError("Durata audio non valida (massimo 10 minuti).")
            audio_module.apply_automatic_gain(recording)
            duration = recording.size / SAMPLE_RATE
            language = data.get("language", "it")
            model_size = data.get("model", DEFAULT_LOCAL_MODEL)
            self.log({"status": "file_processing", "request_id": request_id,
                      "duration": duration, "provider": provider})

            finished = False

            def file_log(event):
                nonlocal finished
                if finished:
                    return
                status = event.get("status")
                message = event.get("message", "")
                if status == "result":
                    finished = True
                    self.log({
                        "status": "file_result",
                        "request_id": request_id,
                        "text": event.get("text", ""),
                        "message": message,
                        "duration": event.get("duration", duration),
                        "provider": provider,
                        "language": language,
                    })
                elif status == "rate_limit":
                    finished = True
                    self.log({"status": "file_error", "request_id": request_id,
                              "message": message or "Limite API Groq raggiunto."})
                elif status == "ready":
                    # `ready` is also emitted after errors; only the two
                    # recognizer messages below mean "no speech detected".
                    if message in _NO_SPEECH_MESSAGES:
                        finished = True
                        self.log({
                            "status": "file_result",
                            "request_id": request_id,
                            "text": "",
                            "message": message,
                            "duration": duration,
                            "provider": provider,
                            "language": language,
                        })
                    elif message:
                        finished = True
                        self.log({"status": "file_error", "request_id": request_id,
                                  "message": message})
                elif status == "error":
                    finished = True
                    self.log({"status": "file_error", "request_id": request_id,
                              "message": message or "Errore durante la trascrizione."})

            if provider == "cloud":
                from whisper_engine.cloud_quality import normalize_vocabulary
                cloud_options = (
                    data.get("cloud_correct_uncertain") is True,
                    normalize_vocabulary(data.get("cloud_vocabulary")),
                    data.get("cloud_speech_filter") is True,
                )
                self._transcribe_cloud(recording, language, duration, file_log,
                                       cloud_options=cloud_options)
            else:
                is_valid, _ = model_module.verify_model(self.models_dir, model_size)
                if not is_valid:
                    file_log({"status": "error",
                              "message": "Scarica prima il modello dalla tab Motore IA."})
                    return
                model = self.load_model(model_size)
                if model is None:
                    file_log({"status": "error", "message": "Modello locale non disponibile."})
                    return
                self._transcribe_local(recording, model_size, language, duration,
                                       file_log, local_model=model, quality=True)
            if not finished and not self._shutting_down:
                raise RuntimeError("Trascrizione terminata senza risultato.")
        except Exception as e:
            self.log({"status": "file_error", "request_id": request_id,
                      "message": str(e)})
        finally:
            # A file transcription is a one-off: release the ~740 MB recognizer
            # as soon as it finishes so desktop RAM is not held hostage.
            if provider == "local":
                self.unload_model(notify=False)
            with self._file_lock:
                self._file_transcription_busy = False

    def run(self):
        self.prepare_transcription_worker()
        self.log({"status": "starting", "message": "Avvio motore vocale..."})
        try:
            for line in sys.stdin:
                try:
                    data = json.loads(line)
                    cmd = data.get("command")
                    should_quit = ipc.handle_command(cmd, data, self)
                    if should_quit:
                        break
                except Exception as e:
                    self.log({"status": "error", "message": str(e)})
        finally:
            self.close_transcription_worker()
