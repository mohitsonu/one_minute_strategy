#!/usr/bin/env python3
"""Isolated, read-only Shoonya WebSocket probe for NIFTY and BANKNIFTY."""

from __future__ import annotations

import argparse
import importlib
import json
import math
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import websocket

from shoonya_broker import ShoonyaBroker
from strategy import StrategyConfig


ROOT = Path(__file__).resolve().parent
IST = timezone(timedelta(hours=5, minutes=30), name="IST")
INSTRUMENTS = {
    "26000": "NIFTY",
    "26009": "BANKNIFTY",
}


class ProbeLog:
    def __init__(self, directory: Path):
        directory.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(IST).strftime("%Y-%m-%d-%H%M%S")
        self.events_path = directory / f"websocket-events-{stamp}.jsonl"
        self.summary_path = directory / f"websocket-summary-{stamp}.json"
        self._lock = threading.Lock()

    def event(self, event: str, **details: Any) -> None:
        record = {
            "received_at_ist": datetime.now(IST).isoformat(timespec="milliseconds"),
            "event": event,
            **details,
        }
        with self._lock, self.events_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, separators=(",", ":"), ensure_ascii=False) + "\n")

    def summary(self, payload: dict[str, Any]) -> None:
        temporary = self.summary_path.with_suffix(".json.tmp")
        temporary.write_text(
            json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        temporary.replace(self.summary_path)


class FeedProbe:
    def __init__(self, client: Any, url: str, log: ProbeLog):
        self.client = client
        self.url = url
        self.log = log
        self.socket_opened = threading.Event()
        self.authenticated = threading.Event()
        self.subscribed = threading.Event()
        self.finished = threading.Event()
        self.errors: list[str] = []
        self.snapshots: set[str] = set()
        self.updates = 0
        self.message_count = 0
        self.latest: dict[str, dict[str, Any]] = {}
        self.feed_ages_ms: dict[str, list[float]] = {token: [] for token in INSTRUMENTS}
        self.connected_monotonic = 0.0
        self.authenticated_monotonic = 0.0
        self.ws: websocket.WebSocketApp | None = None

    def connect_frame(self) -> dict[str, str]:
        return {
            "t": "a",
            "uid": str(self.client.user_id),
            "actid": str(self.client.account_id),
            "source": "API",
            "accesstoken": str(self.client.access_token),
        }

    @staticmethod
    def subscription_frame() -> dict[str, str]:
        keys = "#".join(f"NSE|{token}" for token in INSTRUMENTS)
        return {"t": "t", "k": keys}

    def on_open(self, ws: websocket.WebSocketApp) -> None:
        self.connected_monotonic = time.monotonic()
        self.socket_opened.set()
        self.log.event("socket_open")
        ws.send(json.dumps(self.connect_frame(), separators=(",", ":")))

    def on_message(self, ws: websocket.WebSocketApp, raw: str) -> None:
        self.message_count += 1
        received = datetime.now(IST)
        try:
            message = json.loads(raw)
        except (TypeError, ValueError):
            self.errors.append("Shoonya sent invalid JSON")
            self.log.event("invalid_json")
            return
        if not isinstance(message, dict):
            self.errors.append("Shoonya sent a non-object WebSocket message")
            self.log.event("invalid_message_type")
            return
        message_type = str(message.get("t") or "")
        if message_type == "ak":
            if str(message.get("s") or "").lower() != "ok":
                detail = str(message.get("emsg") or message.get("s") or "authentication rejected")
                self.errors.append(detail)
                self.log.event("authentication_failed", detail=detail)
                self.finished.set()
                ws.close()
                return
            self.authenticated_monotonic = time.monotonic()
            self.authenticated.set()
            self.log.event(
                "authenticated",
                handshake_ms=round(
                    (self.authenticated_monotonic - self.connected_monotonic) * 1000, 3
                ),
            )
            ws.send(json.dumps(self.subscription_frame(), separators=(",", ":")))
            self.subscribed.set()
            self.log.event("subscription_sent", instruments=list(INSTRUMENTS.values()))
            return
        if message_type not in {"tk", "tf"}:
            self.log.event("control_message", message_type=message_type)
            return
        token = str(message.get("tk") or "")
        if token not in INSTRUMENTS:
            self.log.event("unexpected_token", token=token, message_type=message_type)
            return
        cached = self.latest.setdefault(token, {})
        cached.update(message)
        if message_type == "tk":
            self.snapshots.add(token)
        else:
            self.updates += 1
        age_ms = self._feed_age_ms(cached.get("ft"), received)
        if age_ms is not None:
            self.feed_ages_ms[token].append(age_ms)
        self.log.event(
            "market_data",
            instrument=INSTRUMENTS[token],
            token=token,
            message_type=message_type,
            ltp=cached.get("lp"),
            feed_time=cached.get("ft"),
            feed_age_ms=round(age_ms, 3) if age_ms is not None else None,
        )

    def on_error(self, ws: websocket.WebSocketApp, error: Any) -> None:
        detail = str(error) or type(error).__name__
        self.errors.append(detail)
        self.log.event("socket_error", detail=detail)
        self.finished.set()

    def on_close(
        self, ws: websocket.WebSocketApp, status_code: int | None, message: str | None
    ) -> None:
        self.log.event("socket_close", status_code=status_code, detail=message or "")
        self.finished.set()

    @staticmethod
    def _feed_age_ms(value: Any, received: datetime) -> float | None:
        try:
            epoch = float(value)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(epoch) or epoch <= 0:
            return None
        if epoch > 10_000_000_000:
            epoch /= 1000
        try:
            feed_time = datetime.fromtimestamp(epoch, IST)
        except (OSError, OverflowError, ValueError):
            return None
        age_ms = (received - feed_time).total_seconds() * 1000
        return age_ms if abs(age_ms) < 86_400_000 else None

    def run(self, duration_seconds: float) -> dict[str, Any]:
        self.ws = websocket.WebSocketApp(
            self.url,
            on_open=self.on_open,
            on_message=self.on_message,
            on_error=self.on_error,
            on_close=self.on_close,
        )
        thread = threading.Thread(
            target=self.ws.run_forever,
            kwargs={"ping_interval": 20, "ping_timeout": 10},
            daemon=True,
            name="shoonya-websocket-probe",
        )
        started = time.monotonic()
        thread.start()
        deadline = started + duration_seconds
        while time.monotonic() < deadline and not self.finished.is_set():
            time.sleep(0.05)
        self.ws.close()
        thread.join(timeout=5)
        summary = self.build_summary((time.monotonic() - started) * 1000)
        self.log.summary(summary)
        return summary

    def build_summary(self, elapsed_ms: float) -> dict[str, Any]:
        instruments: dict[str, Any] = {}
        for token, name in INSTRUMENTS.items():
            ages = self.feed_ages_ms[token]
            instruments[name] = {
                "token": token,
                "snapshot_received": token in self.snapshots,
                "last_ltp": self.latest.get(token, {}).get("lp"),
                "last_feed_time": self.latest.get(token, {}).get("ft"),
                "feed_age_ms_min": round(min(ages), 3) if ages else None,
                "feed_age_ms_max": round(max(ages), 3) if ages else None,
                "feed_age_ms_samples": len(ages),
            }
        return {
            "tested_at_ist": datetime.now(IST).isoformat(timespec="seconds"),
            "read_only": True,
            "orders_sent": 0,
            "socket_opened": self.socket_opened.is_set(),
            "authenticated": self.authenticated.is_set(),
            "subscription_sent": self.subscribed.is_set(),
            "both_snapshots_received": self.snapshots == set(INSTRUMENTS),
            "incremental_updates": self.updates,
            "messages_received": self.message_count,
            "elapsed_ms": round(elapsed_ms, 3),
            "errors": self.errors,
            "instruments": instruments,
            "events_file": str(self.log.events_path),
        }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Read-only Shoonya WebSocket test for NIFTY and BANKNIFTY"
    )
    parser.add_argument(
        "--config", type=Path, default=ROOT / "strategy_config.json",
        help="strategy configuration used to locate the companion broker project",
    )
    parser.add_argument(
        "--broker-project", type=Path,
        help="override the companion broker project path from the configuration",
    )
    parser.add_argument("--duration", type=float, default=20.0)
    parser.add_argument("--headless", action="store_true")
    parser.add_argument("--manual-login", action="store_true")
    args = parser.parse_args()
    if args.duration < 5 or args.duration > 300:
        parser.error("--duration must be between 5 and 300 seconds")
    if args.headless and args.manual_login:
        parser.error("--manual-login cannot be combined with --headless")

    try:
        broker_project = (
            args.broker_project.resolve()
            if args.broker_project else StrategyConfig.load(args.config).broker_project
        )
    except (OSError, ValueError) as exc:
        parser.error(str(exc))

    print("READ-ONLY WEBSOCKET TEST. No order endpoint is called.")
    log = ProbeLog(ROOT / "runtime" / "websocket_probe")
    try:
        broker = ShoonyaBroker.connect(
            broker_project,
            algo_id="",
            headless=args.headless,
            manual_login=args.manual_login,
        )
        auth_module = importlib.import_module("shoonya_auth")
        websocket_url = str(auth_module.WEBSOCKET_URL)
        summary = FeedProbe(broker.client, websocket_url, log).run(args.duration)
    except Exception as exc:
        log.event("setup_error", detail=str(exc))
        log.summary({
            "tested_at_ist": datetime.now(IST).isoformat(timespec="seconds"),
            "read_only": True,
            "orders_sent": 0,
            "socket_opened": False,
            "authenticated": False,
            "both_snapshots_received": False,
            "errors": [str(exc)],
            "events_file": str(log.events_path),
        })
        print(f"WEBSOCKET TEST ERROR: {exc}", file=sys.stderr)
        print(f"Summary: {log.summary_path}")
        return 4

    for name, result in summary["instruments"].items():
        print(
            f"{name}: snapshot={result['snapshot_received']}, "
            f"LTP={result['last_ltp'] or 'unavailable'}, "
            f"timing samples={result['feed_age_ms_samples']}"
        )
    print(f"Incremental updates: {summary['incremental_updates']}")
    print(f"Summary: {log.summary_path}")
    if summary["errors"]:
        print("WebSocket errors: " + "; ".join(summary["errors"]), file=sys.stderr)
        return 4
    if not summary["authenticated"]:
        print("WebSocket authentication was not confirmed.", file=sys.stderr)
        return 3
    if not summary["both_snapshots_received"]:
        print(
            "Connection succeeded, but both index snapshots were not received. "
            "Retry during NSE market hours.",
            file=sys.stderr,
        )
        return 3
    if summary["incremental_updates"] == 0:
        print("No changing ticks arrived; this is expected when the market is closed.")
    print("WebSocket connection and both subscriptions passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
