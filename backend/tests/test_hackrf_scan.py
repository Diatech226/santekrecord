import io
from pathlib import Path
import time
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


START = 145_500_000
CARRIER = 145_512_500
FINAL = 145_525_000
SERIAL = "0000aabb"


class SimulatedHackRF(HackRFSource):
    def start(self):
        self._is_active = True
        self.tuned = [self.frequency_hz]
        self.transition_frames = 0
        self.frames = 0
        self.voice = False
        self.carrier = True
        self.unplugged = False

    def retune(self, frequency_hz):
        self.frequency_hz = frequency_hz
        self.tuned.append(frequency_hz)
        self.transition_frames = 3

    def read_chunk(self, chunk_size):
        time.sleep(0.005)
        if self.unplugged:
            raise OSError("périphérique USB débranché")
        self.frames += 1
        self.signal_dbfs = -95
        sample = -0.6
        if self.frequency_hz == CARRIER:
            self.signal_dbfs = -25 if self.carrier else -95
            sample = 0.25 if self.voice else 0.03125
        elif self.frequency_hz == FINAL:
            self.signal_dbfs = -22
            sample = 0.0625
        if self.transition_frames:
            self.transition_frames -= 1
            sample = -0.75
        return np.full(chunk_size, sample, dtype=np.float32)


def eventually(predicate):
    end = time.monotonic() + 3
    while time.monotonic() < end:
        if predicate():
            return
        time.sleep(0.005)
    pytest.fail("État attendu non atteint par le scanner")


@pytest.fixture
def station(tmp_path, monkeypatch):
    engine = MainAudioEngine(AppConfig(adaptive_noise=False), recordings_dir=str(tmp_path),
                             ambient_profiles_dir=str(tmp_path / "profiles"))
    monkeypatch.setattr(engine.vad_detector, "get_speech_probability",
                        lambda samples: 0.98 if samples[0] == 0.25 else 0.0)
    monkeypatch.setattr("backend.app.audio.engine.HackRFSource", SimulatedHackRF)
    monkeypatch.setattr(routes, "save_config", lambda config, **kwargs: config)
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[routes.get_engine] = lambda: engine

    @app.websocket("/ws/audio")
    async def audio(websocket: WebSocket):
        await websocket_monitor_endpoint(websocket, engine, audio=True)

    @app.websocket("/ws/monitor")
    async def monitor(websocket: WebSocket):
        await websocket_monitor_endpoint(websocket, engine)

    try:
        with TestClient(app) as client:
            yield engine, client
    finally:
        engine.stop()


def start_scan(client, **updates):
    return client.post("/api/audio/hackrf/scan", json={
        "serial": SERIAL, "start_hz": START, "end_hz": FINAL,
        "step_hz": 12500, "hang_ms": 100, **updates,
    })


def action(client, command):
    response = client.post("/api/audio/hackrf/scan/control", json={"action": command})
    assert response.status_code == 200, response.text
    return response.json()


def test_scan_carrier_voice_takeover_and_resume(station):
    engine, client = station
    assert start_scan(client, step_hz=0).status_code == 422
    assert start_scan(client, end_hz=START - 1).status_code == 422
    assert client.put("/api/audio/hackrf/auto-recording", json={"enabled": False}).status_code == 200
    assert start_scan(client).status_code == 200
    source = engine.source
    eventually(lambda: engine.get_telemetry()["hackrf_scan"]["signal"])
    assert source.tuned == [START, CARRIER]
    assert not engine.recorder.is_recording
    with client.websocket_connect("/ws/audio") as socket:
        audio = np.frombuffer(socket.receive_bytes(), dtype="<f4")
        assert len(audio) == 1024 and np.all(audio == 0.03125)
    # A new UI connection reports the backend's hold and the real frequency.
    with client.websocket_connect("/ws/monitor") as socket:
        state = socket.receive_json()
        assert state["hackrf_scan"]["signal"]
        assert state["applied_frequency_hz"] == CARRIER
        assert state["hackrf_configured_frequency_hz"] == START
        assert not state["hackrf_auto_record"]

    source.voice = True
    eventually(lambda: engine.current_voice_detected)
    assert not engine.recorder.is_recording
    assert client.get("/api/recordings").json() == []
    assert client.put("/api/audio/hackrf/auto-recording", json={"enabled": True}).status_code == 200
    eventually(lambda: engine.recorder.is_recording)
    recording_id = engine.recorder.session_manager.session.communication_id
    assert client.post("/api/recording/start").json()["manual_recording"]
    source.voice = False
    source.carrier = False
    start_frame = source.frames
    eventually(lambda: source.frames >= start_frame + 7)
    assert source.frequency_hz == CARRIER and engine.recorder.manual_recording
    assert client.post("/api/audio/hackrf/scan/control", json={"action": "next"}).status_code == 409

    assert not client.post("/api/recording/stop").json()["manual_recording"]
    eventually(lambda: source.frequency_hz == FINAL)
    [recording] = client.get("/api/recordings").json()
    assert recording["recording_id"] == recording_id
    assert recording["frequency_hz"] == CARRIER
    assert recording["modulation"] == "NFM" and recording["trigger_mode"] == "voice_then_manual"
    with wave.open(io.BytesIO(client.get(recording["audio_url"]).content)) as wav:
        pcm = np.frombuffer(wav.readframes(wav.getnframes()), dtype="<i2")
    assert set(pcm) == {1023, 8191}
    assert pcm[0] == 1023 and pcm[-1] == 1023
    action(client, "next")
    eventually(lambda: START in source.tuned[3:] and source.frequency_hz == FINAL)
    assert client.get("/api/recordings").json() == [recording]


def test_pause_and_unplug_preserve_scan_intent_and_wav(station):
    engine, client = station
    assert start_scan(client).status_code == 200
    source = engine.source
    eventually(lambda: source.frequency_hz == CARRIER and engine.scan.heard_signal)
    assert action(client, "pause")["hackrf_scan"]["paused"]
    assert client.post("/api/recording/start").json()["manual_recording"]
    start_frame = source.frames
    eventually(lambda: source.frames >= start_frame + 4)
    assert client.post("/api/recording/stop").json()["hackrf_scan"]["paused"]
    assert source.frequency_hz == CARRIER
    action(client, "resume")
    action(client, "next")
    eventually(lambda: source.frequency_hz == FINAL and engine.scan.heard_signal)
    assert client.post("/api/recording/start").json()["manual_recording"]
    start_frame = source.frames
    eventually(lambda: source.frames >= start_frame + 4)
    source.unplugged = True
    eventually(lambda: len(client.get("/api/recordings").json()) == 2)
    state = engine.get_telemetry()
    assert not state["monitor_requested"] and state["hackrf_scan"] is None
    assert "débranché" in state["error_message"]
    assert {item["frequency_hz"] for item in client.get("/api/recordings").json()} == {CARRIER, FINAL}


def test_automatic_capture_finishes_after_carrier_hold(station):
    engine, client = station
    assert start_scan(client, hang_ms=320).status_code == 200
    source = engine.source
    eventually(lambda: engine.scan.heard_signal)
    source.voice = True
    eventually(lambda: engine.recorder.is_recording)
    start_frame = source.frames
    eventually(lambda: source.frames >= start_frame + 7)
    source.voice = False
    source.carrier = False
    fall_frame = source.frames
    eventually(lambda: source.frames >= fall_frame + 3)
    assert source.frequency_hz == CARRIER and engine.recorder.is_recording
    eventually(lambda: source.frequency_hz == FINAL)
    [recording] = client.get("/api/recordings").json()
    assert recording["frequency_hz"] == CARRIER
    assert recording["trigger_mode"] == "confirmed_voice"
    assert recording["communication_end_reason"] == "scan_end"
    assert action(client, "stop")["hackrf_scan"] is None
    assert source.frequency_hz == FINAL and source.is_active


def test_retune_discards_pcm_until_worker_boundary(monkeypatch):
    import subprocess
    import sys

    from backend.app.audio.hackrf_protocol import TUNE_MARKER

    worker = """
import os
import struct
import sys
import time

def samples(value):
    return struct.pack("<ff", value, 0.01) * 1024

os.write(1, samples(-0.5) * 2)
for _ in sys.stdin:
    os.write(1, samples(-0.5))
    marker = bytes.fromhex(sys.argv[1])
    os.write(1, marker[:3])
    time.sleep(0.015)
    os.write(1, marker[3:] + samples(0.25))
"""
    popen = subprocess.Popen
    monkeypatch.setattr("backend.app.audio.hackrf.list_hackrf_devices", lambda: [{"serial": SERIAL}])
    monkeypatch.setattr(subprocess, "Popen", lambda _, **kwargs: popen(
        [sys.executable, "-u", "-c", worker, TUNE_MARKER.hex()], **kwargs))
    source = HackRFSource(SERIAL, START, 16000)
    try:
        source.start()
        assert np.all(source.read_chunk() == -0.5)
        source.retune(CARRIER)
        assert source.frequency_hz == CARRIER
        samples = source.read_chunk()
        assert samples is not None and np.all(samples == 0.25)
        assert source.signal_dbfs == pytest.approx(-20)
    finally:
        source.stop()


def recording_mode(client, mode):
    response = client.put("/api/audio/hackrf/recording-mode", json={"mode": mode})
    assert response.status_code == 200
    assert response.json()["hackrf_record_mode"] == mode


def test_confirmation_preserves_voice_without_writing_until_accepted(station):
    engine, client = station
    recording_mode(client, "confirm")
    assert start_scan(client).status_code == 200
    source = engine.source
    eventually(lambda: engine.scan.heard_signal)
    source.voice = True
    eventually(lambda: engine.voice_confirmation is not None)
    state = engine.get_telemetry()
    assert state["hackrf_scan"]["readings"][CARRIER] == -25
    assert state["hackrf_rf_dbfs"] == -25
    assert not list(Path(engine.recordings_dir).glob("*.part"))
    assert client.get("/api/recordings").json() == []
    source.carrier = False
    source.voice = False
    start_frame = source.frames
    eventually(lambda: source.frames >= start_frame + 8)
    assert source.frequency_hz == CARRIER
    response = client.post("/api/audio/hackrf/confirmation", json={
        "request_id": state["hackrf_confirmation"], "accept": True,
    })
    assert response.status_code == 200
    assert response.json()["manual_recording"]
    assert response.json()["hackrf_confirmation"] is None
    assert client.post("/api/recording/stop").status_code == 200
    eventually(lambda: source.frequency_hz == FINAL)
    [recording] = client.get("/api/recordings").json()
    assert recording["frequency_hz"] == CARRIER
    assert recording["trigger_mode"] == "voice_confirmed_manually"
    with wave.open(io.BytesIO(client.get(recording["audio_url"]).content)) as wav:
        pcm = np.frombuffer(wav.readframes(wav.getnframes()), dtype="<i2")
    assert set(pcm) == {1023, 8191}


@pytest.mark.parametrize("ignore", [True, False])
def test_unaccepted_confirmation_resumes_without_wav(station, monkeypatch, ignore):
    monkeypatch.setattr("backend.app.audio.engine.CONFIRMATION_SECONDS", 1)
    engine, client = station
    recording_mode(client, "confirm")
    assert start_scan(client).status_code == 200
    source = engine.source
    eventually(lambda: engine.scan.heard_signal)
    source.voice = True
    eventually(lambda: engine.voice_confirmation is not None)
    request_id = engine.get_telemetry()["hackrf_confirmation"]
    if ignore:
        assert client.post("/api/audio/hackrf/confirmation", json={
            "request_id": request_id, "accept": False,
        }).status_code == 200
    eventually(lambda: source.frequency_hz == FINAL)
    assert engine.get_telemetry()["hackrf_confirmation"] is None
    assert client.post("/api/audio/hackrf/confirmation", json={
        "request_id": request_id, "accept": True,
    }).status_code == 409
    assert client.get("/api/recordings").json() == []


def test_manual_mode_does_not_create_voice_offer(station):
    engine, client = station
    recording_mode(client, "manual")
    assert start_scan(client).status_code == 200
    source = engine.source
    eventually(lambda: engine.scan.heard_signal)
    source.voice = True
    eventually(lambda: engine.current_voice_detected)
    assert engine.voice_confirmation is None
    assert not engine.recorder.is_recording
    source.voice = False
    assert client.post("/api/recording/start").json()["manual_recording"]
    start_frame = source.frames
    eventually(lambda: source.frames >= start_frame + 3)
    assert client.post("/api/recording/stop").status_code == 200
    [recording] = client.get("/api/recordings").json()
    assert recording["frequency_hz"] == CARRIER
    assert recording["trigger_mode"] == "manual"


def test_recording_storage_failure_cleans_start_and_can_retry(station, monkeypatch):
    engine, client = station
    assert client.post("/api/recording/start").status_code == 409
    assert not list(Path(engine.recordings_dir).glob("*.part"))
    assert start_scan(client).status_code == 200
    eventually(lambda: engine.scan.heard_signal)

    def disk_full(_chunks):
        raise OSError("disque plein")

    with monkeypatch.context() as fault:
        fault.setattr(engine.recorder, "_append_spool", disk_full)
        failure = client.post("/api/recording/start")
        assert failure.status_code == 507
        assert "disque plein" in failure.json()["detail"]
        assert not engine.get_telemetry()["recording"]
        assert not list(Path(engine.recordings_dir).glob("*.part"))
        assert client.get("/api/recordings").json() == []

    assert client.post("/api/recording/start").json()["manual_recording"]
    assert engine.get_telemetry()["recording_error"] is None
    source = engine.source
    start_frame = source.frames
    eventually(lambda: source.frames >= start_frame + 3)
    with monkeypatch.context() as fault:
        fault.setattr(engine.recorder, "_append_spool", disk_full)
        eventually(lambda: not engine.recorder.is_recording)
        assert "Écriture" in engine.get_telemetry()["recording_error"]
        assert len(list(Path(engine.recordings_dir).glob("*.pcm.part"))) == 1
    assert client.post("/api/recording/start").json()["manual_recording"]
    start_frame = source.frames
    eventually(lambda: source.frames >= start_frame + 3)
    def wav_unavailable(*args, **kwargs):
        raise RuntimeError("WAV inaccessible")

    with monkeypatch.context() as fault:
        fault.setattr(engine.recorder, "_write_wav_atomic", wav_unavailable)
        response = client.post("/api/recording/stop").json()
        assert not response["recording"]
        assert "WAV inaccessible" in response["recording_error"]
    assert not client.get("/api/recordings").json()
    assert len(list(Path(engine.recordings_dir).glob("*.pcm.part"))) == 2


@pytest.mark.parametrize("paused", [False, True])
def test_scan_capture_follows_carrier_across_audio_pause(station, paused):
    engine, client = station
    engine.update_config(engine.config.model_copy(update={"communication_end_timeout_seconds": 0.5}))
    assert start_scan(client, hang_ms=320).status_code == 200
    source = engine.source
    eventually(lambda: engine.scan.heard_signal)
    if paused:
        action(client, "pause")
    source.voice = True
    eventually(lambda: engine.recorder.is_recording)
    start_frame = source.frames
    eventually(lambda: source.frames >= start_frame + 8)
    session_id = engine.recorder.session_telemetry()["communication_id"]

    source.voice = False
    pause_frame = source.frames
    eventually(lambda: source.frames >= pause_frame + 70)
    assert engine.recorder.session_telemetry()["communication_id"] == session_id
    assert client.get("/api/recordings").json() == []

    source.voice = True
    second_phrase = source.frames
    eventually(lambda: source.frames >= second_phrase + 8)
    source.voice = False
    source.carrier = False
    eventually(lambda: len(client.get("/api/recordings").json()) == 1)
    [recording] = client.get("/api/recordings").json()
    assert recording["recording_id"] == session_id
    assert recording["frequency_hz"] == CARRIER
    assert recording["communication_end_reason"] == "scan_end"
    if paused:
        assert source.frequency_hz == CARRIER
        assert engine.get_telemetry()["hackrf_scan"]["paused"]
    else:
        eventually(lambda: source.frequency_hz == FINAL)


def test_next_channel_from_outside_scan_grid_uses_first_channel():
    from backend.app.audio.scan import HackRFScan, ScanPlan

    scan = HackRFScan(ScanPlan(start_hz=START, end_hz=FINAL, step_hz=12500))
    for outside in (START - 100_000, START + 1, FINAL + 1):
        scan.next_channel(outside)
        assert scan.pending_hz == START
    scan.next_channel(START)
    assert scan.pending_hz == CARRIER
    scan.next_channel(FINAL)
    assert scan.pending_hz == START


def test_keep_scanned_channel_continues_audio_and_manual_capture(station, monkeypatch):
    engine, client = station
    saved_frequencies = []
    monkeypatch.setattr(routes, "save_config", lambda config, **kwargs: saved_frequencies.append(config.frequency_hz))
    recording_mode(client, "manual")
    assert start_scan(client).status_code == 200
    source = engine.source
    eventually(lambda: engine.scan.heard_signal)
    tuned = list(source.tuned)
    assert client.post("/api/recording/start").json()["manual_recording"]
    with client.websocket_connect("/ws/audio") as socket:
        assert len(socket.receive_bytes()) == 4096
        state = action(client, "stop")
        assert state["hackrf_scan"] is None
        assert state["applied_frequency_hz"] == CARRIER
        assert state["manual_recording"]
        assert len(socket.receive_bytes()) == 4096
    assert saved_frequencies[-1] == CARRIER
    assert client.get("/api/settings").json()["frequency_hz"] == CARRIER

    assert client.post("/api/recording/stop").status_code == 200
    [recording] = client.get("/api/recordings").json()
    assert recording["frequency_hz"] == CARRIER
    assert engine.source is source and source.tuned == tuned


def test_keep_scanned_channel_preserves_pending_confirmation(station):
    engine, client = station
    recording_mode(client, "confirm")
    assert start_scan(client).status_code == 200
    source = engine.source
    eventually(lambda: engine.scan.heard_signal)
    source.voice = True
    eventually(lambda: engine.voice_confirmation is not None)
    request_id = engine.get_telemetry()["hackrf_confirmation"]
    assert action(client, "stop")["hackrf_confirmation"] == request_id
    response = client.post("/api/audio/hackrf/confirmation", json={"request_id": request_id, "accept": True})
    assert response.status_code == 200
    assert client.post("/api/recording/stop").status_code == 200
    [recording] = client.get("/api/recordings").json()
    assert recording["frequency_hz"] == CARRIER
    assert recording["trigger_mode"] == "voice_confirmed_manually"


def test_fixed_frequency_auto_then_manual_without_retuning(station):
    engine, client = station
    config = engine.config.model_copy(update={
        "source": "hackrf", "hackrf_serial": SERIAL, "frequency_hz": CARRIER,
    })
    assert client.post("/api/monitor/start", json=config.model_dump()).status_code == 200
    source = engine.source
    eventually(lambda: engine.get_telemetry()["hackrf_record_ready"])
    assert not engine.recorder.is_recording

    source.voice = True
    eventually(lambda: engine.recorder.is_recording)
    start_frame = source.frames
    eventually(lambda: source.frames >= start_frame + 8)
    source.voice = False
    source.carrier = False
    eventually(lambda: len(client.get("/api/recordings").json()) == 1)

    recording_mode(client, "manual")
    assert client.post("/api/recording/start").json()["manual_recording"]
    start_frame = source.frames
    eventually(lambda: source.frames >= start_frame + 3)
    assert client.post("/api/recording/stop").status_code == 200
    recordings = client.get("/api/recordings").json()
    assert {recording["trigger_mode"] for recording in recordings} == {"manual", "confirmed_voice"}
    assert {recording["frequency_hz"] for recording in recordings} == {CARRIER}
    assert source.tuned == [CARRIER]


def test_keep_frequency_reports_config_failure_and_can_retry(station, monkeypatch):
    from backend.app.config import settings

    engine, client = station
    assert start_scan(client).status_code == 200
    eventually(lambda: engine.scan.heard_signal)
    action(client, "pause")
    config_path = Path(engine.recordings_dir) / "config.json"
    monkeypatch.setattr(settings, "CONFIG_PATH", str(config_path))
    monkeypatch.setattr(routes, "save_config", settings.save_config)
    settings.save_config(engine.config, strict=True)
    original = config_path.read_bytes()
    def fail_config_write(*args):
        raise PermissionError("config.json non accessible")

    with monkeypatch.context() as fault:
        fault.setattr(settings.os, "replace", fail_config_write)
        response = client.post("/api/audio/hackrf/scan/control", json={"action": "stop"})
    assert response.status_code == 507
    assert "Impossible de mémoriser la fréquence" in response.json()["detail"]
    assert engine.scan.paused and engine.source.frequency_hz == CARRIER
    assert config_path.read_bytes() == original
    assert list(config_path.parent.iterdir()) == [config_path]
    assert action(client, "stop")["hackrf_scan"] is None
    assert settings.load_config().frequency_hz == CARRIER
    with client.websocket_connect("/ws/monitor") as second_tab:
        snapshot = second_tab.receive_json()
        assert snapshot["hackrf_scan"] is None
        assert snapshot["hackrf_configured_frequency_hz"] == CARRIER


@pytest.mark.parametrize("mode", ["manual", "confirm"])
def test_recording_mode_survives_restart_and_stale_settings(station, monkeypatch, mode):
    from backend.app.config import settings

    engine, client = station
    monkeypatch.setattr(settings, "CONFIG_PATH", str(Path(engine.recordings_dir) / "config.json"))
    monkeypatch.setattr(routes, "save_config", settings.save_config)
    stale = engine.config.model_dump()
    recording_mode(client, mode)
    assert settings.load_config().hackrf_record_mode == mode
    assert client.put("/api/settings", json=stale).json()["hackrf_record_mode"] == mode
    restarted = MainAudioEngine(settings.load_config(), recordings_dir=engine.recordings_dir)
    assert restarted.get_telemetry()["hackrf_record_mode"] == mode


def test_failed_settings_write_leaves_receiver_and_preferences_unchanged(station, monkeypatch):
    engine, client = station
    current = engine.config.model_dump()

    def deny_save(config, *, strict=False):
        assert strict
        raise PermissionError("disque en lecture seule")

    monkeypatch.setattr(routes, "save_config", deny_save)
    fixed = {**current, "source": "hackrf", "hackrf_serial": SERIAL, "frequency_hz": CARRIER}
    replies = [
        client.put("/api/audio/hackrf/recording-mode", json={"mode": "manual"}),
        client.put("/api/audio/hackrf/auto-recording", json={"enabled": False}),
        client.put("/api/settings", json=fixed),
        client.post("/api/monitor/start", json=fixed),
        start_scan(client),
    ]
    for response in replies:
        assert response.status_code == 507
        assert "disque en lecture seule" in response.json()["detail"]
    assert engine.config.model_dump() == current
    assert engine.scan is None and engine.source is None
    assert not engine._is_running


def test_failed_retune_does_not_interrupt_running_scan(station, monkeypatch):
    engine, client = station
    assert start_scan(client).status_code == 200
    source = engine.source
    eventually(lambda: engine.scan.heard_signal)

    def deny_save(config, *, strict=False):
        raise OSError("écriture refusée")

    monkeypatch.setattr(routes, "save_config", deny_save)
    fixed = engine.config.model_dump()
    fixed["frequency_hz"] = FINAL
    assert client.post("/api/monitor/start", json=fixed).status_code == 507
    assert engine.source is source and source.frequency_hz == CARRIER
    assert engine.scan is not None
    assert engine._is_running
    assert client.post("/api/recording/start").json()["manual_recording"]
