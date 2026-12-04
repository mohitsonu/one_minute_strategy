#!/usr/bin/env python3
"""Command-line runner for the one-minute profitable-leg strategy."""

from __future__ import annotations

import argparse
import contextlib
import csv
from dataclasses import replace
import os
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Callable

from dotenv import load_dotenv

from live_trade_log import refresh_live_trade_csv
from paper_broker import PaperBroker
from paper_trade_log import reconcile_saved_paper_csvs
from shoonya_broker import ShoonyaBroker
from strategy import IST, OpenPositionError, OpeningStraddleStrategy, SafetyError, StateStore, StrategyConfig
from trusted_clock import ClockSyncError, TrustedClock


ROOT = Path(__file__).resolve().parent
DEFAULT_CONFIG = ROOT / "strategy_config.json"


class ProcessLock:
    """OS-backed lock; it is released automatically even if Python crashes."""

    def __init__(self, path: Path):
        self.path = path
        self.handle = None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.handle = self.path.open("a+b")
        self.handle.seek(0)
        if self.handle.read(1) == b"":
            self.handle.seek(0)
            self.handle.write(b"0")
            self.handle.flush()
        self.handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(self.handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(self.handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            self.handle.close()
            self.handle = None
            raise SafetyError("Another strategy process is already running") from exc
        self.handle.seek(0)
        self.handle.write(str(os.getpid()).encode("ascii"))
        self.handle.truncate()
        self.handle.flush()
        return self

    def __exit__(self, exc_type, exc, traceback):
        if self.handle is None:
            return
        with contextlib.suppress(OSError):
            self.handle.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(self.handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self.handle.fileno(), fcntl.LOCK_UN)
        self.handle.close()


def _validate_setup(config: StrategyConfig, require_live: bool) -> list[str]:
    errors: list[str] = []
    if not (config.broker_project / "shoonya_auth.py").is_file():
        errors.append(f"missing {config.broker_project / 'shoonya_auth.py'}")
    if not (config.broker_project / ".env").is_file():
        errors.append(f"missing {config.broker_project / '.env'}")
    if require_live and not config.live_trading_enabled:
        errors.append("live_trading_enabled is false in strategy_config.json")
    load_dotenv(config.broker_project / ".env", override=False)
    if require_live and not os.getenv(config.algo_id_env, "").strip():
        errors.append(f"{config.algo_id_env} is not configured")
    return errors


def _wait_for_prepare_window(
    config: StrategyConfig,
    clock: TrustedClock,
    *,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
) -> None:
    last_sync = monotonic()
    announced = False
    while True:
        now = clock.now()
        entry_at, exit_at = config.schedule(now.date())
        if now >= exit_at:
            return
        prepare_at = entry_at - timedelta(seconds=config.prepare_seconds_before_entry)
        remaining = (prepare_at - now).total_seconds()
        if remaining <= 0:
            return
        if not announced:
            print(f"Waiting until {prepare_at.strftime('%Y-%m-%d %H:%M:%S IST')} to connect ({remaining:.0f}s).")
            announced = True
        sleep(min(remaining, 30))
        if monotonic() - last_sync >= 300:
            clock.sync()
            last_sync = monotonic()


def main() -> int:
    parser = argparse.ArgumentParser(description="09:15:10 ATM CE+PE one-minute strategy")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--paper", action="store_true", help="use live quotes but simulate all orders locally")
    mode.add_argument("--live", action="store_true", help="allow real Shoonya order placement")
    mode.add_argument("--export-live-csv", action="store_true", help="export Shoonya strategy fills without placing orders")
    mode.add_argument("--export-account-csv", action="store_true", help="export all Shoonya account fills without placing orders")
    mode.add_argument("--rebuild-csv", action="store_true", help="repair paper trade CSVs from saved orders without broker login")
    mode.add_argument("--check", action="store_true", help="validate configuration only (default)")
    parser.add_argument(
        "--test-now",
        action="store_true",
        help="paper only: enter after login and exit one minute later",
    )
    parser.add_argument("--manual-login", action="store_true", help="do not auto-fill the OAuth browser")
    parser.add_argument("--headless", action="store_true", help="run configured OAuth browser headlessly")
    args = parser.parse_args()

    if args.test_now and not args.paper:
        parser.error("--test-now can only be used together with --paper")

    if args.rebuild_csv:
        try:
            with ProcessLock(ROOT / "runtime" / "strategy.lock"):
                repaired, csv_errors = reconcile_saved_paper_csvs(
                    ROOT / "runtime" / "paper", datetime.now(IST).date()
                )
        except SafetyError as exc:
            print(f"CSV REBUILD STOPPED: {exc}", file=sys.stderr)
            return 2
        for path, count in repaired:
            print(f"Checked {count} filled order(s) in {path}")
        if not repaired and not csv_errors:
            print("No filled paper orders found to add to a trade CSV.")
        for csv_error in csv_errors:
            print(f"PAPER CSV ERROR: {csv_error}", file=sys.stderr)
        return 4 if csv_errors else 0

    try:
        config = StrategyConfig.load(args.config)
    except Exception as exc:
        print(f"CONFIG ERROR: {exc}", file=sys.stderr)
        return 2

    errors = _validate_setup(config, require_live=args.live)
    if errors:
        print("SETUP NOT READY:", file=sys.stderr)
        for error in errors:
            print(f"  - {error}", file=sys.stderr)
        return 2

    if args.export_live_csv or args.export_account_csv:
        return _export_live_csv_now(
            config, headless=args.headless, manual_login=args.manual_login,
            include_account=args.export_account_csv,
        )

    initial_lots = config.paper_initial_lots if not args.live else config.lots
    initial_lots_text = f"{initial_lots} lot{'s' if initial_lots != 1 else ''}"
    add_text = (
        f"dynamically add 1-{config.paper_max_add_lots_per_leg_per_check} lots to each "
        "profitable leg within the paper risk limits"
        if not args.live and config.paper_dynamic_adds
        else "add 1 lot to each profitable leg"
    )
    if args.test_now:
        print(
            f"Test-now strategy: buy {initial_lots_text} each of nearest-expiry {config.instrument} "
            f"ATM CE + PE; {add_text} every 10 seconds; exit one minute later."
        )
    else:
        print(
            f"Strategy: buy {initial_lots_text} each of nearest-expiry {config.instrument} ATM CE + PE "
            f"at {config.entry_time.strftime('%H:%M:%S')} IST; {add_text} every 10 seconds; "
            f"exit {config.exit_time.strftime('%H:%M:%S')} IST."
        )
    if not args.live and not args.paper:
        print("Configuration check passed. No broker login and no orders were sent.")
        return 0

    if args.paper:
        print("PAPER MODE ENABLED. Shoonya supplies quotes only; all orders and fills are simulated locally.")
    else:
        print("LIVE MODE ENABLED. Real orders may be sent to Shoonya.")
    strategy = None
    mode_root = None
    session_id = None
    startup_csv_errors: list[str] = []
    live_broker: ShoonyaBroker | None = None
    live_csv_day: date | None = None
    live_prefix: str | None = None
    try:
        with ProcessLock(ROOT / "runtime" / "strategy.lock"):
            clock = TrustedClock(config.broker_project)
            print(f"Timing clock: {clock.sync()}")
            if args.paper:
                repaired, startup_csv_errors = reconcile_saved_paper_csvs(
                    ROOT / "runtime" / "paper", clock.now().date()
                )
                if repaired:
                    print(
                        f"Paper CSV checked from saved orders for {len(repaired)} day(s).",
                        flush=True,
                    )
                for csv_error in startup_csv_errors:
                    print(f"PAPER CSV WARNING: {csv_error}", file=sys.stderr, flush=True)
            if not args.test_now:
                _wait_for_prepare_window(config, clock)
            algo_id = os.environ[config.algo_id_env].strip() if args.live else ""
            market_data = ShoonyaBroker.connect(
                config.broker_project,
                algo_id=algo_id,
                headless=args.headless,
                manual_login=args.manual_login,
            )
            print(f"Timing clock after login: {clock.sync()}")
            now_function = clock.now
            now = now_function()
            if args.live:
                live_broker = market_data
                live_csv_day = now.date()
                live_prefix = f"O915{now.strftime('%y%m%d')}"
            effective_config = (
                replace(config, lots=config.paper_initial_lots)
                if args.paper else replace(config, paper_dynamic_adds=False)
            )
            order_prefix = None
            if args.test_now:
                entry_at = (now + timedelta(seconds=3)).replace(microsecond=0)
                exit_at = entry_at + timedelta(minutes=1)
                if exit_at.date() != entry_at.date():
                    raise SafetyError("Test-now cannot cross midnight; try again earlier")
                effective_config = replace(
                    effective_config,
                    entry_time=entry_at.time(),
                    exit_time=exit_at.time(),
                    max_entry_lateness_seconds=max(config.max_entry_lateness_seconds, 15),
                )
                session_id = now.strftime("test-%H%M%S")
                order_prefix = f"PT{now.strftime('%y%m%d%H%M%S')}"
                print(
                    f"Test schedule: entry {entry_at.strftime('%H:%M:%S')} IST; "
                    f"exit {exit_at.strftime('%H:%M:%S')} IST."
                )
            mode_root = ROOT / "runtime" / ("paper" if args.paper else "live")
            broker = (
                PaperBroker(
                    market_data,
                    mode_root / f"paper-orders-{now.date().isoformat()}.json",
                    effective_config.paper_capital,
                    now=now_function,
                )
                if args.paper else market_data
            )
            if args.test_now:
                broker.require_flat_before_test()
            store = StateStore(mode_root, now.date(), session_id=session_id, now=now_function)
            strategy = OpeningStraddleStrategy(
                broker,
                effective_config,
                store,
                now=now_function,
                order_prefix=order_prefix,
            )
            result = strategy.run()
            print(f"Session finished with status: {result['status']}")
            trade_csv_ok = not startup_csv_errors
            if args.paper:
                try:
                    paper_csv, filled_orders = broker.refresh_trade_csv()
                except (OSError, ValueError) as exc:
                    trade_csv_ok = False
                    print(
                        f"PAPER CSV ERROR: {exc}. Filled orders remain in the paper order JSON.",
                        file=sys.stderr,
                        flush=True,
                    )
                else:
                    print(
                        f"Today's paper trade CSV: {paper_csv} "
                        f"({filled_orders} filled order(s), sorted by fill time)",
                        flush=True,
                    )
                if startup_csv_errors:
                    print(
                        "PAPER CSV INCOMPLETE: earlier CSV repair failed. "
                        "Close any program holding the CSV and run --rebuild-csv.",
                        file=sys.stderr,
                        flush=True,
                    )
            else:
                try:
                    live_csv, fill_count, unverified_times = refresh_live_trade_csv(
                        market_data, mode_root, live_csv_day, live_prefix
                    )
                    if fill_count == 0 and any(
                        int(leg.get("entry_filled", 0)) > 0 for leg in result.get("legs", [])
                    ):
                        raise ValueError("Strategy state has fills but Shoonya Trade Book returned none")
                except (OSError, ValueError, SafetyError) as exc:
                    trade_csv_ok = False
                    print(f"LIVE CSV ERROR: {exc}", file=sys.stderr, flush=True)
                else:
                    if fill_count:
                        print(f"Today's live fill CSV: {live_csv} ({fill_count} broker fill(s))", flush=True)
                    else:
                        print("No live strategy fills were reported; no live trade CSV was created.", flush=True)
                    if unverified_times:
                        print(
                            f"LIVE CSV WARNING: {unverified_times} broker fill time(s) were invalid; "
                            "those rows are marked unverified.",
                            file=sys.stderr,
                            flush=True,
                        )
                try:
                    account_csv, account_count, account_unknown_times = refresh_live_trade_csv(
                        market_data, mode_root, live_csv_day, None
                    )
                    if account_count == 0 and any(
                        int(leg.get("entry_filled", 0)) > 0 for leg in result.get("legs", [])
                    ):
                        raise ValueError("Strategy state has fills but the account Trade Book returned none")
                except (OSError, ValueError, SafetyError) as exc:
                    trade_csv_ok = False
                    print(f"ACCOUNT CSV ERROR: {exc}", file=sys.stderr, flush=True)
                else:
                    if account_count:
                        print(
                            f"Today's all-account fill CSV: {account_csv} "
                            f"({account_count} broker fill(s), including manual trades)",
                            flush=True,
                        )
                    if account_unknown_times:
                        print(
                            f"ACCOUNT CSV WARNING: {account_unknown_times} broker fill time(s) "
                            "were invalid and are marked unverified.",
                            file=sys.stderr,
                            flush=True,
                        )
            csv_path, rows_written = _append_trade_csv(
                result, mode_root, "paper" if args.paper else "live", session_id
            )
            if rows_written:
                print(f"Saved {rows_written} leg summary row(s) to {csv_path}")
            return 0 if trade_csv_ok else 4
    except OpenPositionError as exc:
        print(str(exc), file=sys.stderr)
        _attempt_emergency_flatten(strategy)
        _save_exception_live_csv(live_broker, live_csv_day, live_prefix)
        _save_exception_csv(strategy, mode_root, args.paper, session_id)
        _print_position_warning(args.paper)
        return 3
    except (SafetyError, ClockSyncError, ValueError) as exc:
        print(f"SAFE STOP: {exc}", file=sys.stderr)
        _attempt_emergency_flatten(strategy)
        _save_exception_live_csv(live_broker, live_csv_day, live_prefix)
        _save_exception_csv(strategy, mode_root, args.paper, session_id)
        return 2
    except KeyboardInterrupt:
        print("Interrupted; attempting to flatten acknowledged strategy orders.", file=sys.stderr)
        _attempt_emergency_flatten(strategy)
        _save_exception_live_csv(live_broker, live_csv_day, live_prefix)
        _save_exception_csv(strategy, mode_root, args.paper, session_id)
        _print_position_warning(args.paper)
        return 130
    except Exception as exc:
        print(f"UNEXPECTED ERROR: {exc}", file=sys.stderr)
        _attempt_emergency_flatten(strategy)
        _save_exception_live_csv(live_broker, live_csv_day, live_prefix)
        _save_exception_csv(strategy, mode_root, args.paper, session_id)
        _print_position_warning(args.paper)
        return 3


def _export_live_csv_now(
    config: StrategyConfig, *, headless: bool, manual_login: bool,
    include_account: bool = False,
) -> int:
    """Read current Shoonya fills only; works while live trading is disabled."""
    print("READ-ONLY LIVE CSV EXPORT. No orders will be sent to Shoonya.")
    try:
        with ProcessLock(ROOT / "runtime" / "strategy.lock"):
            clock = TrustedClock(config.broker_project)
            print(f"Timing clock: {clock.sync()}")
            broker = ShoonyaBroker.connect(
                config.broker_project, algo_id="", headless=headless,
                manual_login=manual_login,
            )
            print(f"Timing clock after login: {clock.sync()}")
            day = clock.now().date()
            prefix = None if include_account else f"O915{day.strftime('%y%m%d')}"
            path, count, unknown_times = refresh_live_trade_csv(
                broker, ROOT / "runtime" / "live", day, prefix
            )
    except (SafetyError, ClockSyncError, OSError, ValueError) as exc:
        print(f"LIVE CSV EXPORT ERROR: {exc}", file=sys.stderr)
        return 4
    scope = "account" if include_account else "strategy"
    if count:
        print(f"Live fill CSV: {path} ({count} {scope} fill(s))")
    else:
        print(f"No {scope} fills were reported today; no live trade CSV was created.")
    if unknown_times:
        print(
            f"LIVE CSV WARNING: {unknown_times} broker fill time(s) could not be verified; "
            "their CSV rows are marked unverified.",
            file=sys.stderr,
        )
    return 0


def _save_exception_live_csv(
    broker: ShoonyaBroker | None, trading_date: date | None, prefix: str | None
) -> None:
    if broker is None or trading_date is None or prefix is None:
        return
    for scope, selected_prefix in (("strategy", prefix), ("account", None)):
        try:
            path, count, unknown_times = refresh_live_trade_csv(
                broker, ROOT / "runtime" / "live", trading_date, selected_prefix
            )
        except Exception as exc:
            print(f"{scope.upper()} CSV EXPORT ERROR: {exc}", file=sys.stderr)
        else:
            if count:
                print(
                    f"{scope.capitalize()} fill CSV after recovery: {path} "
                    f"({count} broker fill(s))",
                    file=sys.stderr,
                )
            if unknown_times:
                print(
                    f"{scope.upper()} CSV WARNING: {unknown_times} broker fill time(s) are unverified.",
                    file=sys.stderr,
                )


def _attempt_emergency_flatten(strategy: OpeningStraddleStrategy | None) -> None:
    if strategy is None:
        return
    try:
        attempted = strategy.emergency_flatten()
    except Exception as recovery_error:
        print(f"EMERGENCY FLATTEN FAILED: {recovery_error}", file=sys.stderr)
    else:
        if attempted:
            print("Emergency recovery reports the strategy-tagged quantity is flat.", file=sys.stderr)


def _print_position_warning(paper_mode: bool) -> None:
    if paper_mode:
        print(
            f"Review the paper state and event journal under {ROOT / 'runtime' / 'paper'}.",
            file=sys.stderr,
        )
    else:
        print("Check Shoonya Order Book and Positions immediately.", file=sys.stderr)


def _save_exception_csv(
    strategy: OpeningStraddleStrategy | None,
    mode_root: Path | None,
    paper_mode: bool,
    session_id: str | None,
) -> None:
    if strategy is None or mode_root is None:
        return
    try:
        csv_path, rows = _append_trade_csv(
            strategy.state,
            mode_root,
            "paper" if paper_mode else "live",
            session_id,
        )
    except Exception as csv_error:
        print(f"TRADE CSV WRITE FAILED: {csv_error}", file=sys.stderr)
    else:
        if rows:
            print(f"Saved {rows} flattened/partial leg summary row(s) to {csv_path}")


def _append_trade_csv(
    result: dict, directory: Path, mode: str, session_id: str | None
) -> tuple[Path, int]:
    # The strategy records its IST session date at startup. Use that date even
    # if recovery or CSV export happens later.
    trade_date = date.fromisoformat(result["date"]).isoformat()
    path = directory / f"leg-summary-{trade_date}.csv"
    fieldnames = [
        "session_id", "mode", "trade_date", "instrument", "strike", "expiry",
        "paper_capital", "leg_budget", "leg", "trading_symbol", "lots", "quantity",
        "initial_lots", "add_filled_lots", "add_order_count",
        "scheduled_entry", "entry_time", "entry_delay_seconds", "entry_price", "buy_price", "entry_value",
        "capital_utilization_pct", "paper_capital_utilization_pct", "scheduled_exit",
        "exit_time", "exit_price", "sell_price", "exit_reason", "gross_pnl", "gross_pnl_pct",
        "status",
    ]
    rows = []
    for leg in result.get("legs", []):
        filled = int(leg.get("entry_filled", 0))
        if filled <= 0:
            continue
        contract = leg.get("contract", {})
        entry_price = float(leg.get("entry_price", 0))
        exit_price = float(leg.get("average_exit_price", 0))
        pnl = float(leg.get("realized_pnl", 0))
        entry_value = float(leg.get("entry_value", entry_price * filled))
        lot_size = int(contract.get("lot_size") or 0)
        total_lots = filled // lot_size if lot_size else ""
        planned_initial = int(leg.get("quantity") or lot_size) // lot_size if lot_size else 0
        initial_lots = min(total_lots, planned_initial) if lot_size else ""
        leg_budget = float(result.get("per_leg_budget") or 0)
        paper_capital = float(result.get("paper_capital") or 0)
        scheduled_entry = str(result.get("scheduled_entry", ""))
        scheduled_exit = str(result.get("scheduled_exit", ""))
        entry_time = str(leg.get("entry_time", ""))
        rows.append({
            "session_id": session_id or trade_date,
            "mode": mode,
            "trade_date": trade_date,
            "instrument": result.get("instrument", ""),
            "strike": result.get("strike", ""),
            "expiry": result.get("expiry", ""),
            "paper_capital": f"{paper_capital:.2f}",
            "leg_budget": f"{leg_budget:.2f}" if leg_budget else "",
            "leg": leg.get("name", ""),
            "trading_symbol": contract.get("trading_symbol", ""),
            "lots": total_lots,
            "quantity": filled,
            "initial_lots": initial_lots,
            "add_filled_lots": max(0, total_lots - initial_lots) if lot_size else "",
            "add_order_count": len(leg.get("add_order_nos", [])),
            "scheduled_entry": scheduled_entry,
            "entry_time": entry_time,
            "entry_delay_seconds": _iso_delta_seconds(entry_time, scheduled_entry),
            "entry_price": f"{entry_price:.2f}",
            "buy_price": f"{entry_price:.2f}",
            "entry_value": f"{entry_value:.2f}",
            "capital_utilization_pct": "",
            "paper_capital_utilization_pct": (
                f"{entry_value / paper_capital * 100:.4f}" if paper_capital else ""
            ),
            "scheduled_exit": scheduled_exit,
            "exit_time": leg.get("exit_time", ""),
            "exit_price": f"{exit_price:.2f}",
            "sell_price": f"{exit_price:.2f}",
            "exit_reason": "+".join(leg.get("exit_reasons", [])),
            "gross_pnl": f"{pnl:.2f}",
            "gross_pnl_pct": f"{(pnl / entry_value * 100) if entry_value else 0:.4f}",
            "status": result.get("status", ""),
        })
    if not rows:
        return path, 0
    path.parent.mkdir(parents=True, exist_ok=True)
    _upgrade_csv_schema(path, fieldnames)
    write_header = not path.exists() or path.stat().st_size == 0
    with path.open("a", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        if write_header:
            writer.writeheader()
        writer.writerows(rows)
    return path, len(rows)


def _iso_delta_seconds(later: str, earlier: str) -> str:
    try:
        delta = datetime.fromisoformat(later) - datetime.fromisoformat(earlier)
    except (TypeError, ValueError):
        return ""
    return f"{delta.total_seconds():.3f}"


def _upgrade_csv_schema(path: Path, fieldnames: list[str]) -> None:
    if not path.exists() or path.stat().st_size == 0:
        return
    with path.open(newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        current = list(reader.fieldnames or [])
        if current == fieldnames:
            return
        rows = list(reader)
    for row in rows:
        # Preserve the meaning of historical summary rows when clearer aliases
        # are added to the schema.
        if "buy_price" in fieldnames and not row.get("buy_price"):
            row["buy_price"] = row.get("entry_price", "")
        if "sell_price" in fieldnames and not row.get("sell_price"):
            row["sell_price"] = row.get("exit_price", "")
    temporary = path.with_suffix(f".csv.{os.getpid()}.tmp")
    with temporary.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    os.replace(temporary, path)


if __name__ == "__main__":
    raise SystemExit(main())

