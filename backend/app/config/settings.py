import json
import os
import tempfile
from contextlib import suppress
from typing import Optional, Literal
from pydantic import BaseModel, Field

CONFIG_PATH = os.environ.get("RECORDER_CONFIG_PATH", "data/config.json")
DEFAULT_CONFIG_PATH = "config.default.json"
LEGACY_CONFIG_PATH = "config.json"
CURRENT_CONFIG_VERSION = 2
RecordingMode = Literal["auto", "confirm", "manual"]


class AppConfig(BaseModel):
    config_version: int = Field(
        default=CURRENT_CONFIG_VERSION, ge=1, description="Persisted configuration schema version"
    )
    source: Literal["microphone", "usb", "gnuradio", "hackrf"] = Field(
        default="microphone", description="Active audio input source"
    )
    device_id: Optional[int] = Field(
        default=None, description="Exact PortAudio device index; null until selected"
    )
    device_name: Optional[str] = Field(
        default=None, description="Friendly device label used to recover a stale index"
    )
    device_hostapi: Optional[str] = None
    device_max_input_channels: Optional[int] = None
    device_default_samplerate: Optional[int] = None
    device_alsa_card_id: Optional[str] = None
    device_alsa_device: Optional[int] = None
    audio_backend: Literal["auto", "portaudio", "alsa"] = Field(default="auto")
    sample_rate: int = Field(
        default=16000, description="Sampling rate in Hz (standard 16000 for VAD and Whisper)"
    )
    preroll_seconds: float = Field(
        default=1.5, description="Circular buffer duration saved before trigger event"
    )
    silence_seconds: float = Field(
        default=2.0, description="Silence hang time in seconds before stopping recording"
    )
    intra_phrase_pause_seconds: float = Field(default=1.2, ge=0.0, le=10.0)
    transmission_end_timeout_seconds: float = Field(default=3.0, ge=0.1, le=30.0)
    communication_end_timeout_seconds: float = Field(default=10.0, ge=0.5, le=120.0)
    ambient_confirm_ms: int = Field(default=300, ge=20, le=5000)
    ambient_return_spectral_threshold: float = Field(default=0.12, ge=0.0, le=2.0)
    max_communication_seconds: float = Field(default=300.0, ge=1.0, le=3600.0)
    auto_trim_silence: bool = Field(default=True, description="Trim dead air after recording")
    trim_margin_seconds: float = Field(default=0.2, ge=0.0, le=2.0)
    input_gain: float = Field(default=1.0, ge=0.1, le=8.0)
    input_channel: Literal["auto", "channel_1", "channel_2"] = Field(default="auto")
    auto_gain_control: bool = Field(default=False)
    detection_profile: Literal["voice_any_source", "radio_room"] = "voice_any_source"
    adaptive_noise: bool = True
    adaptive_threshold: bool = True
    ambient_learning_seconds: float = Field(default=3.0, ge=1.0, le=30.0)
    ambient_learning_vad_max: float = Field(default=0.15, ge=0.0, le=0.5)
    ambient_window_seconds: float = Field(default=20.0, ge=5.0, le=120.0)
    noise_margin_db: float = Field(default=8.0, ge=1.0, le=30.0)
    minimum_snr_db: float = Field(default=6.0, ge=0.0, le=30.0)
    speech_band_low_hz: float = Field(default=250.0, ge=50.0)
    speech_band_high_hz: float = Field(default=4000.0, ge=500.0)
    vad_start_threshold: float = Field(default=0.50, ge=0.0, le=1.0)
    vad_stop_threshold: float = Field(default=0.30, ge=0.0, le=1.0)
    minimum_speech_ms: int = Field(default=128, ge=128, le=2000)
    minimum_total_speech_ms: int = Field(default=300, ge=50, le=5000)
    transmission_hangover_seconds: float = Field(default=2.0, ge=.3, le=15.0)
    keep_internal_pause_ms: int = Field(default=1200, ge=0, le=5000)
    trim_long_silence_ms: int = Field(default=1400, ge=100, le=10000)
    
    # HackRF / GNU Radio configuration
    fifo_path: str = Field(
        default="/tmp/hackrf_audio.f32", description="FIFO named pipe path from GNU Radio"
    )
    hackrf_record_mode: RecordingMode = "auto"
    hackrf_serial: Optional[str] = Field(default=None, pattern=r"^[0-9a-f]{8,32}$")
    frequency_hz: Optional[int] = Field(
        default=145000000, description="Tuned SDR RF center frequency in Hz"
    )
    modulation: Optional[str] = Field(
        default="NFM", description="SDR demodulation mode (NFM, WFM, AM, USB, LSB)"
    )
    station_id: Optional[str] = Field(
        default="ST001", description="Identifier station or channel tag"
    )


class UnsupportedConfigVersionError(ValueError):
    """Raised when a configuration requires a newer SantekRecord schema."""


def _read_config(path: str, *, legacy: bool = False) -> AppConfig:
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    version = data.get("config_version", CURRENT_CONFIG_VERSION)
    if version > CURRENT_CONFIG_VERSION:
        raise UnsupportedConfigVersionError(
            f"Configuration version {version} is newer than supported version "
            f"{CURRENT_CONFIG_VERSION}. Please update SantekRecord."
        )
    # Version 2 shipped with 120 ms although 1024 samples at 16 kHz can only
    # enforce 128 ms. Upgrade that historical product value during the one-time
    # file relocation; every other user setting remains untouched.
    if legacy and data.get("minimum_speech_ms") == 120:
        data["minimum_speech_ms"] = 128
    return AppConfig(**data)


def load_config() -> AppConfig:
    """Load the runtime config, seeding it once from legacy or product defaults."""
    if os.path.exists(CONFIG_PATH):
        try:
            return _read_config(CONFIG_PATH)
        except UnsupportedConfigVersionError:
            # Never replace or downgrade a file written by a newer application.
            raise
        except Exception as e:
            print(f"[Config] Error loading {CONFIG_PATH}: {e}. Using defaults.")
            # An existing user file is never replaced by product defaults.
            return AppConfig()
    
    seed_path = LEGACY_CONFIG_PATH if os.path.exists(LEGACY_CONFIG_PATH) else DEFAULT_CONFIG_PATH
    try:
        config = (_read_config(seed_path, legacy=seed_path == LEGACY_CONFIG_PATH)
                  if os.path.exists(seed_path) else AppConfig())
    except UnsupportedConfigVersionError:
        raise
    except Exception as e:
        print(f"[Config] Error loading {seed_path}: {e}. Using defaults.")
        config = AppConfig()
    save_config(config)
    return config


def save_config(config: AppConfig, *, strict=False) -> AppConfig:
    temporary_path = None
    try:
        parent = os.path.dirname(os.path.abspath(CONFIG_PATH))
        os.makedirs(parent, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=parent, delete=False) as handle:
            temporary_path = handle.name
            handle.write(config.model_dump_json(indent=2))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_path, CONFIG_PATH)
        temporary_path = None
    except OSError as exc:
        if strict:
            raise
        print(f"[Config] Error saving config: {exc}")
    finally:
        if temporary_path is not None:
            with suppress(OSError):
                os.unlink(temporary_path)
    return config
