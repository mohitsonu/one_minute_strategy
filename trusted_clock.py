"""IST clock anchored to network time and a monotonic timer."""

from __future__ import annotations

import math
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Callable

from strategy import IST


class ClockSyncError(RuntimeError):
    """No usable external time reading is available."""


def _read_network_time(broker_project: Path):
    module_path = broker_project / "totp_time.py"
    if not module_path.is_file():
        raise ClockSyncError(f"Network time module is missing: {module_path}")
    project_text = str(broker_project)
    if project_text not in sys.path:
        sys.path.insert(0, project_text)
    from totp_time import network_clock

    return network_clock(force=True)


class TrustedClock:
    def __init__(
        self,
        broker_project: Path | str,
        *,
        source: Callable[[], object] | None = None,
        monotonic: Callable[[], float] = time.monotonic,
    ):
        self.broker_project = Path(broker_project).resolve()
        self._source = source or (lambda: _read_network_time(self.broker_project))
        self._monotonic = monotonic
        self._timestamp: float | None = None
        self._anchored_at = 0.0
        self.description = "not synchronized"

    def sync(self) -> str:
        try:
            reading = self._source()
            timestamp = float(reading.timestamp)
            offset = float(reading.offset_seconds)
            source = str(reading.source)
            if not math.isfinite(timestamp) or not math.isfinite(offset) or not source:
                raise ValueError("network time reading is invalid")
        except Exception as exc:
            raise ClockSyncError(f"Trusted clock synchronization failed: {exc}") from exc
        self._timestamp = timestamp
        self._anchored_at = self._monotonic()
        self.description = f"{source}, local correction {offset:+.3f}s"
        return self.description

    def now(self) -> datetime:
        if self._timestamp is None:
            raise ClockSyncError("Trusted clock has not synchronized")
        elapsed = self._monotonic() - self._anchored_at
        return datetime.fromtimestamp(self._timestamp + elapsed, IST)
