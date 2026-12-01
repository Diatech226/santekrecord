"""Fixed-step scan state, advanced by received audio frames."""
from typing import Literal

from pydantic import BaseModel, Field, model_validator


class ScanPlan(BaseModel):
    start_hz: int = Field(ge=1_000_000, le=6_000_000_000)
    end_hz: int = Field(ge=1_000_000, le=6_000_000_000)
    step_hz: int = Field(ge=1000, le=5_999_000_000)
    hang_ms: int = Field(default=900, ge=100, le=10_000)
    signal_dbfs: float = Field(default=-48, ge=-100, le=0)

    @model_validator(mode="after")
    def validate_range(self):
        span = self.end_hz - self.start_hz
        if span < self.step_hz:
            raise ValueError("La fin doit suivre le début et le pas doit tenir dans la plage.")
        return self


RecordingMode = Literal["auto", "confirm", "manual"]

ScanAction = Literal["pause", "resume", "stop", "next"]


class HackRFScan:
    def __init__(self, plan: ScanPlan):
        self.plan = plan
        self.readings = {}
        self.paused = False
        self.pending_hz = plan.start_hz
        self.heard_signal = False
        self.quiet_samples = 0

    def tuned(self):
        self.pending_hz = None
        self.heard_signal = False
        self.quiet_samples = 0

    def contains(self, frequency_hz):
        offset = frequency_hz - self.plan.start_hz
        return 0 <= offset <= self.plan.end_hz - self.plan.start_hz and offset % self.plan.step_hz == 0

    def next_channel(self, frequency_hz):
        if not self.contains(frequency_hz):
            self.pending_hz = self.plan.start_hz
            return
        next_hz = frequency_hz + self.plan.step_hz
        self.pending_hz = next_hz if next_hz <= self.plan.end_hz else self.plan.start_hz

    def observe(self, level, voice, samples, sample_rate, frequency_hz):
        # Retain the latest measurement per channel, bounded for wide scans.
        self.readings.pop(frequency_hz, None)
        self.readings[frequency_hz] = round(float(level), 1)
        if len(self.readings) > 512:
            del self.readings[next(iter(self.readings))]
        if level >= self.plan.signal_dbfs or voice:
            self.heard_signal = True
            self.quiet_samples = 0
        else:
            self.quiet_samples += samples
        wait_ms = self.plan.hang_ms if self.heard_signal else 192
        return self.quiet_samples * 1000 >= wait_ms * sample_rate
