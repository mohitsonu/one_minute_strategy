#!/usr/bin/env python3
"""Keep the paper strategy ready for its daily network-timed entry."""

from __future__ import annotations

import json
import subprocess
import sys
import time
from datetime import datetime, timedelta

from run_strategy import DEFAULT_CONFIG, ROOT, ProcessLock
from strategy import IST, StrategyConfig
from trusted_clock import ClockSyncError, TrustedClock


LOG_PATH = ROOT / "runtime" / "auto.log"
ATTEMPTS_DIR = ROOT / "runtime" / "auto-attempts"


def _log(message: str, clock: TrustedClock | None = None) -> None:
    try:
        timestamp = clock.now().isoformat(timespec="seconds") if clock else "clock unavailable"
    except ClockSyncError:
        timestamp = "clock unavailable"
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with LOG_PATH.open("a", encoding="utf-8") as handle:
        handle.write(f"[{timestamp}] {message}\n")


def _launch_window(now: datetime, config: StrategyConfig) -> tuple[bool, float]:
    """Return whether a new session can start, plus seconds until the next check."""
    now = now.astimezone(IST)
    entry_at, _ = config.schedule(now.date())
    prepare_at = entry_at - timedelta(seconds=config.prepare_seconds_before_entry)
    if now.weekday() < 5 and prepare_at <= now < entry_at:
        return True, 0.0
    if now < prepare_at and now.weekday() < 5:
        return False, max(1.0, (prepare_at - now).total_seconds())
    next_date = now.date() + timedelta(days=1)
    while next_date.weekday() >= 5:
        next_date += timedelta(days=1)
    next_entry, _ = config.schedule(next_date)
    return False, max(1.0, (next_entry - timedelta(seconds=config.prepare_seconds_before_entry) - now).total_seconds())


def _mark_attempt(day: str, clock: TrustedClock) -> Path:
    ATTEMPTS_DIR.mkdir(parents=True, exist_ok=True)
    path = ATTEMPTS_DIR / f"{day}.json"
    payload = {
        "date": day,
        "mode": "paper",
        "started_at": clock.now().isoformat(timespec="seconds"),
        "clock": clock.description,
    }
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)
    return path


def main() -> int:
    config = StrategyConfig.load(DEFAULT_CONFIG)
    clock = TrustedClock(config.broker_project)
    with ProcessLock(ROOT / "runtime" / "auto.lock"):
        _log("Automatic paper launcher started; waiting for network time.")
        last_failure = ""
        clock_ready = False
        while True:
            try:
                clock.sync()
            except ClockSyncError as exc:
                clock_ready = False
                failure = str(exc)
                if failure != last_failure:
                    _log(failure)
                    last_failure = failure
                time.sleep(30)
                continue
            last_failure = ""
            if not clock_ready:
                entry_at, _ = config.schedule(clock.now().date())
                prepare_at = entry_at - timedelta(seconds=config.prepare_seconds_before_entry)
                _log(
                    f"Network clock ready ({clock.description}); daily paper preparation starts "
                    f"at {prepare_at.strftime('%H:%M:%S')} IST.",
                    clock,
                )
                clock_ready = True
            now = clock.now()
            launch, seconds = _launch_window(now, config)
            day = now.date().isoformat()
            attempt_path = ATTEMPTS_DIR / f"{day}.json"
            if launch and not attempt_path.exists():
                _mark_attempt(day, clock)
                _log(f"Launching the {day} paper session using {clock.description}.", clock)
                with LOG_PATH.open("a", encoding="utf-8") as log:
                    completed = subprocess.run(
                        [sys.executable, "-u", str(ROOT / "run_strategy.py"), "--paper", "--headless"],
                        cwd=ROOT,
                        stdout=log,
                        stderr=subprocess.STDOUT,
                        check=False,
                    )
                _log(f"Paper session exited with code {completed.returncode}.", clock)
                continue
            if launch:
                entry_at, _ = config.schedule(now.date())
                seconds = max(1.0, (entry_at - now).total_seconds())
            time.sleep(min(max(seconds, 1.0), 300.0))


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        _log(f"Automatic launcher stopped: {type(exc).__name__}: {exc}")
        raise
