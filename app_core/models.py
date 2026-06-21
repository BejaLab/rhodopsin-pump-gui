from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Optional


@dataclass(frozen=True)
class ScheduleBlock:
    state: str
    duration_s: float


@dataclass
class Sample:
    timestamp: datetime
    ph: float
    temperature: float
    light_on: bool
    intensity: Optional[float] = None
