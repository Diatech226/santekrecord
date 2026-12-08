import io
import time
from threading import Event
import wave

from fastapi import FastAPI, WebSocket
from fastapi.testclient import TestClient
import numpy as np
import pytest

from backend.app.api import routes
from backend.app.api.websocket import websocket_monitor_endpoint
from backend.app.audio.engine import MainAudioEngine
from backend.app.audio.hackrf import HackRFSource
from backend.app.config.settings import AppConfig
from backend.app.recording.recorder import AudioRecorderEngine


def radio_config():
    return AppConfig(source="hackrf", hackrf_serial="0000aabb", frequency_hz=145_500_000)


def test_fixed_channel_live_and_manual_recording(tmp_path, monkeypatch):
    audio_available = Event()

    class QuietHackRF(HackRFSource):
        def start(self):
            self._is_active = True

        def read_chunk(self, chunk_size):
            time.sleep(0.02)
            return np.zeros(chunk_size, dtype=np.float32) if self.is_active and audio_available.is_set() else None

    engine = MainAudioEngine(radio_config(), recordings_dir=str(tmp_path))
    monkeypatch.setattr("backend.app.audio.engine.HackRFSource", QuietHackRF)
    monkeypatch.setattr(routes, "save_config", lambda config, **kwargs: config)
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[routes.get_engine] = lambda: engine

    @app.websocket("/ws/audio")
    async def audio(websocket: WebSocket):
        await websocket_monitor_endpoint(websocket, engine, audio=True)

    try:
        with TestClient(app) as client:
            started = client.post("/api/monitor/start")
            assert started.status_code == 200
            assert started.json()["applied_frequency_hz"] == 145_500_000
            assert not started.json()["hackrf_record_ready"]
            rejected = client.post("/api/recording/start")
            assert rejected.status_code == 409
            assert "flux audio stable" in rejected.json()["detail"]
            assert list(tmp_path.iterdir()) == []
            audio_available.set()
            with client.websocket_connect("/ws/audio") as socket:
                assert len(socket.receive_bytes()) == 1024 * 4
                assert client.post("/api/recording/start").json()["manual_recording"]
                assert len(socket.receive_bytes()) == 1024 * 4
                assert len(socket.receive_bytes()) == 1024 * 4
            # Closing the only live audio listener leaves capture running.
            changed = radio_config().model_copy(update={"frequency_hz": 145_600_000})
            assert client.post("/api/monitor/start", json=changed.model_dump()).status_code == 409
            stopped = client.post("/api/recording/stop").json()
            assert not stopped["manual_recording"]
            assert stopped["applied_frequency_hz"] == 145_500_000
            [recording] = client.get("/api/recordings").json()
            assert (recording["frequency_hz"], recording["modulation"], recording["trigger_mode"]) == (
                145_500_000, "NFM", "manual",
            )
            with wave.open(io.BytesIO(client.get(recording["audio_url"]).content)) as saved:
                assert saved.getparams()[:3] == (1, 2, 16000)
                assert saved.getnframes() > 0
            retuned = client.post("/api/monitor/start", json=changed.model_dump())
            assert retuned.json()["applied_frequency_hz"] == 145_600_000
    finally:
        engine.stop()


def test_manual_takeover_keeps_voice_preroll_and_quiet_tail(tmp_path):
    saved = []
    recorder = AudioRecorderEngine(radio_config(), str(tmp_path), lambda meta, path: saved.append((meta, path)))
    lead = np.full(1024, 0.125, dtype=np.float32)
    speech = np.full(1024, 0.25, dtype=np.float32)
    quiet = np.zeros(1024, dtype=np.float32)
    recorder.process_frame(lead, -30, 0, speech_confirmed=False)
    recorder.process_frame(speech, -10, 1, speech_confirmed=True)
    recorder.start_manual()
    for _ in range(170):
        recorder.process_frame(quiet, -90, 0, speech_confirmed=False)
    assert recorder.manual_recording and not saved
    recorder.stop_recording()
    [(meta, path)] = saved
    assert meta.trigger_mode == "voice_then_manual"
    assert meta.frequency_hz == 145_500_000 and meta.modulation == "NFM"
    with wave.open(path) as wav:
        assert wav.getnframes() == 172 * 1024
        pcm = np.frombuffer(wav.readframes(wav.getnframes()), dtype="<i2")
    assert np.all(pcm[:1024] == 4095)
    assert np.all(pcm[1024:2048] == 8191)
    assert not pcm[2048:].any()


def test_absent_hackrf_is_reported_before_opening_worker(monkeypatch):
    monkeypatch.setattr("backend.app.audio.hackrf.list_hackrf_devices", lambda: [])
    source = HackRFSource("0000aabb", 145_500_000, 16000)
    with pytest.raises(RuntimeError, match="HackRF One absent"):
        source.start()
    assert not source.is_active


def test_discovery_falls_back_to_native_serial_and_rejects_stale_selection(tmp_path, monkeypatch):
    from backend.app.audio import hackrf
    from backend.app.api.routes import get_hackrf_devices

    # The kernel can see the USB ID without exposing a readable serial attribute.
    device = tmp_path / "1-2"
    device.mkdir()
    (device / "idVendor").write_text("1d50\n")
    (device / "idProduct").write_text("6089\n")
    monkeypatch.setattr(hackrf, "USB_DEVICES", tmp_path)
    monkeypatch.setattr(hackrf, "_probe_hackrf", lambda: "Found HackRF\nSerial number: 00000000aabb1122\n")
    [detected] = get_hackrf_devices()
    assert detected["serial"] == "00000000aabb1122"
    assert hackrf.normalize_serial(detected["serial"]) == hackrf.normalize_serial("aabb1122")
    with pytest.raises(RuntimeError, match="sélectionné n’est plus disponible"):
        HackRFSource("deadbeef", 145_500_000, 16000).start()


@pytest.mark.parametrize(("report", "message"), [
    ("failed: LIBUSB_ERROR_ACCESS", "Permissions USB insuffisantes"),
    ("failed: LIBUSB_ERROR_BUSY", "HackRF occupé"),
])
def test_discovery_reports_specific_driver_errors(tmp_path, monkeypatch, report, message):
    from backend.app.audio import hackrf

    monkeypatch.setattr(hackrf, "USB_DEVICES", tmp_path)
    monkeypatch.setattr(hackrf, "_probe_hackrf", lambda: report)
    with pytest.raises(RuntimeError, match=message):
        HackRFSource("0000aabb", 145_500_000, 16000).start()


def test_worker_dependency_check_uses_external_gnuradio(tmp_path, monkeypatch):
    import os
    from pathlib import Path
    import subprocess
    import sys

    # The checked-in FIFO adapter shadows this fake system package if the
    # standalone worker keeps its script directory on the import path.
    package = tmp_path / "gnuradio"
    package.mkdir()
    (package / "__init__.py").touch()
    for module in ("gr", "analog", "blocks"):
        (package / f"{module}.py").touch()
    (package / "filter.py").write_text("firdes = object()\n")
    osmosdr = tmp_path / "osmosdr.py"
    osmosdr.touch()
    worker = Path(__file__).resolve().parents[1] / "app/audio/hackrf_receiver.py"
    command = [sys.executable, str(worker), "--check-dependencies"]
    env = dict(os.environ, PYTHONPATH=str(tmp_path))
    result = subprocess.run(command, env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert "Dépendances HackRF OK" in result.stdout

    osmosdr.write_text('raise ImportError("libgnuradio-osmosdr.so: undefined symbol: test")\n')
    result = subprocess.run(command, env=env, capture_output=True, text=True)
    assert result.returncode == 1
    assert "Dépendance HackRF osmosdr" in result.stderr
    assert "undefined symbol: test" in result.stderr
    source = HackRFSource("0000aabb", 145_500_000, 16000)
    diagnostic = tmp_path / "worker.log"
    diagnostic.write_text("native log\n" * 800 + result.stderr)
    with diagnostic.open("rb") as report:
        source._diagnostics = report
        assert source._error().startswith("Dépendance HackRF osmosdr")


def test_short_confirmed_hackrf_reply_is_saved(tmp_path):
    saved = []
    recorder = AudioRecorderEngine(radio_config(), str(tmp_path), lambda meta, path: saved.append((meta, path)))
    for _ in range(4):
        recorder.process_frame(np.full(1024, 0.1, dtype=np.float32), -20, 0.9, speech_confirmed=True)
    recorder.stop_recording("scan_end")

    [(meta, path)] = saved
    assert meta.frequency_hz == 145_500_000
    assert meta.total_speech_duration_seconds == 0.256
    with wave.open(path) as wav:
        assert wav.getnframes() == 4096
    assert not recorder.is_recording
    assert recorder.last_error is None
