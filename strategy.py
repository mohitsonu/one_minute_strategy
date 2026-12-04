"""One-minute ATM CE/PE strategy with ten-second profitable-leg additions."""

from __future__ import annotations

import json
import math
import os
import time as time_module
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from pathlib import Path
from typing import Any, Callable, Iterable


IST = timezone(timedelta(hours=5, minutes=30), name="IST")
OPEN_STATUSES = {"OPEN", "TRIGGER_PENDING", "PENDING", "NEW"}
TERMINAL_STATUSES = {"COMPLETE", "REJECTED", "CANCELED", "CANCELLED"}

INSTRUMENTS = {
    "NIFTY": {"spot_exchange": "NSE", "spot_token": "26000", "strike_step": 50},
    "BANKNIFTY": {"spot_exchange": "NSE", "spot_token": "26009", "strike_step": 100},
}


class StrategyError(RuntimeError):
    """Base strategy error."""


class SafetyError(StrategyError):
    """Raised when a safety condition prevents order placement."""


class OpenPositionError(StrategyError):
    """Raised when the strategy could not prove that all positions are flat."""


def _parse_clock(value: str) -> time:
    try:
        parsed = datetime.strptime(value, "%H:%M:%S").time()
    except ValueError as exc:
        raise ValueError(f"Invalid time {value!r}; expected HH:MM:SS") from exc
    return parsed


def _positive_number(name: str, value: Any, *, allow_zero: bool = False) -> float:
    number = float(value)
    if not math.isfinite(number) or (number < 0 if allow_zero else number <= 0):
        comparison = "non-negative" if allow_zero else "positive"
        raise ValueError(f"{name} must be a finite {comparison} number")
    return number


def _percentage(name: str, value: Any, *, allow_zero: bool = False) -> float:
    number = _positive_number(name, value, allow_zero=allow_zero)
    if number > 100:
        raise ValueError(f"{name} must not exceed 100")
    return number


@dataclass(frozen=True)
class StrategyConfig:
    broker_project: Path
    instrument: str
    lots: int
    paper_initial_lots: int
    entry_time: time
    exit_time: time
    add_interval_seconds: int
    max_add_lateness_seconds: float
    product_type: str
    entry_price_buffer_pct: float
    exit_price_buffer_pct: float
    max_entry_lateness_seconds: float
    entry_fill_timeout_seconds: float
    exit_fill_timeout_seconds: float
    max_exit_attempts: int
    poll_interval_seconds: float
    prepare_seconds_before_entry: float
    preload_strikes_each_side: int
    funds_safety_buffer_pct: float
    paper_capital: float
    paper_dynamic_adds: bool
    paper_max_capital_utilization_pct: float
    paper_max_leg_capital_pct: float
    paper_max_add_capital_per_check_pct: float
    paper_profit_step_pct_per_extra_lot: float
    paper_max_add_lots_per_leg_per_check: int
    paper_loss_pause_pct: float
    require_fresh_market_date: bool
    algo_id_env: str
    live_trading_enabled: bool

    @classmethod
    def load(cls, path: Path | str) -> "StrategyConfig":
        config_path = Path(path).resolve()
        with config_path.open(encoding="utf-8") as handle:
            raw = json.load(handle)

        broker_value = os.getenv("SHOONYA_PROJECT_DIR", "").strip() or str(
            raw.get("broker_project", "")
        ).strip()
        if not broker_value:
            raise ValueError(
                "broker_project is required (or set SHOONYA_PROJECT_DIR)"
            )
        broker_project = Path(broker_value).expanduser()
        if not broker_project.is_absolute():
            broker_project = config_path.parent / broker_project
        broker_project = broker_project.resolve()

        instrument = str(raw.get("instrument", "")).upper().strip()
        if instrument not in INSTRUMENTS:
            raise ValueError(f"instrument must be one of: {', '.join(INSTRUMENTS)}")
        lots = int(raw.get("lots", 0))
        if lots != 1:
            raise ValueError("lots must remain 1 for the separate live mode")
        paper_initial_lots = int(raw.get("paper_initial_lots", 1))
        if not 1 <= paper_initial_lots <= 5:
            raise ValueError("paper_initial_lots must be between 1 and 5")
        product_type = str(raw.get("product_type", "")).upper().strip()
        if product_type not in {"I", "M"}:
            raise ValueError("product_type must be I (MIS) or M (NRML) for NFO")
        entry_time = _parse_clock(str(raw.get("entry_time", "")))
        exit_time = _parse_clock(str(raw.get("exit_time", "")))
        if exit_time <= entry_time:
            raise ValueError("exit_time must be later than entry_time on the same day")

        add_interval_seconds = int(raw.get("add_interval_seconds", 10))
        if add_interval_seconds <= 0:
            raise ValueError("add_interval_seconds must be positive")
        holding_seconds = (
            datetime.combine(date.min, exit_time) - datetime.combine(date.min, entry_time)
        ).total_seconds()
        if holding_seconds != 60 or add_interval_seconds != 10:
            raise ValueError("This strategy requires a 60-second hold and 10-second add interval")
        max_add_lateness_seconds = _positive_number(
            "max_add_lateness_seconds", raw.get("max_add_lateness_seconds", 5)
        )
        if max_add_lateness_seconds >= add_interval_seconds:
            raise ValueError("max_add_lateness_seconds must be below the add interval")
        max_exit_attempts = int(raw.get("max_exit_attempts", 0))
        if max_exit_attempts <= 0:
            raise ValueError("max_exit_attempts must be a positive integer")
        preload_strikes_each_side = int(raw.get("preload_strikes_each_side", 2))
        if preload_strikes_each_side < 0 or preload_strikes_each_side > 10:
            raise ValueError("preload_strikes_each_side must be between 0 and 10")
        algo_id_env = str(raw.get("algo_id_env", "SHOONYA_ALGO_ID")).strip()
        if not algo_id_env:
            raise ValueError("algo_id_env cannot be empty")
        max_utilization = _percentage(
            "paper_max_capital_utilization_pct",
            raw.get("paper_max_capital_utilization_pct", 50),
        )
        max_leg_utilization = _percentage(
            "paper_max_leg_capital_pct", raw.get("paper_max_leg_capital_pct", 30)
        )
        if max_leg_utilization > max_utilization:
            raise ValueError(
                "paper_max_leg_capital_pct must not exceed "
                "paper_max_capital_utilization_pct"
            )
        max_add_lots = int(raw.get("paper_max_add_lots_per_leg_per_check", 3))
        if not 1 <= max_add_lots <= 10:
            raise ValueError("paper_max_add_lots_per_leg_per_check must be between 1 and 10")

        return cls(
            broker_project=broker_project,
            instrument=instrument,
            lots=lots,
            paper_initial_lots=paper_initial_lots,
            entry_time=entry_time,
            exit_time=exit_time,
            add_interval_seconds=add_interval_seconds,
            max_add_lateness_seconds=max_add_lateness_seconds,
            product_type=product_type,
            entry_price_buffer_pct=_positive_number(
                "entry_price_buffer_pct", raw.get("entry_price_buffer_pct", 1.0), allow_zero=True
            ),
            exit_price_buffer_pct=_positive_number(
                "exit_price_buffer_pct", raw.get("exit_price_buffer_pct", 1.0), allow_zero=True
            ),
            max_entry_lateness_seconds=_positive_number(
                "max_entry_lateness_seconds", raw.get("max_entry_lateness_seconds", 10)
            ),
            entry_fill_timeout_seconds=_positive_number(
                "entry_fill_timeout_seconds", raw.get("entry_fill_timeout_seconds", 6)
            ),
            exit_fill_timeout_seconds=_positive_number(
                "exit_fill_timeout_seconds", raw.get("exit_fill_timeout_seconds", 4)
            ),
            max_exit_attempts=max_exit_attempts,
            poll_interval_seconds=_positive_number(
                "poll_interval_seconds", raw.get("poll_interval_seconds", 0.5)
            ),
            prepare_seconds_before_entry=_positive_number(
                "prepare_seconds_before_entry", raw.get("prepare_seconds_before_entry", 30), allow_zero=True
            ),
            preload_strikes_each_side=preload_strikes_each_side,
            funds_safety_buffer_pct=_positive_number(
                "funds_safety_buffer_pct", raw.get("funds_safety_buffer_pct", 5), allow_zero=True
            ),
            paper_capital=_positive_number("paper_capital", raw.get("paper_capital", 1000000)),
            paper_dynamic_adds=bool(raw.get("paper_dynamic_adds", False)),
            paper_max_capital_utilization_pct=max_utilization,
            paper_max_leg_capital_pct=max_leg_utilization,
            paper_max_add_capital_per_check_pct=_percentage(
                "paper_max_add_capital_per_check_pct",
                raw.get("paper_max_add_capital_per_check_pct", 10),
            ),
            paper_profit_step_pct_per_extra_lot=_percentage(
                "paper_profit_step_pct_per_extra_lot",
                raw.get("paper_profit_step_pct_per_extra_lot", 2),
            ),
            paper_max_add_lots_per_leg_per_check=max_add_lots,
            paper_loss_pause_pct=_percentage(
                "paper_loss_pause_pct", raw.get("paper_loss_pause_pct", 2)
            ),
            require_fresh_market_date=bool(raw.get("require_fresh_market_date", True)),
            algo_id_env=algo_id_env,
            live_trading_enabled=bool(raw.get("live_trading_enabled", False)),
        )

    def schedule(self, trading_date: date) -> tuple[datetime, datetime]:
        return (
            datetime.combine(trading_date, self.entry_time, tzinfo=IST),
            datetime.combine(trading_date, self.exit_time, tzinfo=IST),
        )

    def add_schedule(self, trading_date: date) -> list[datetime]:
        entry_at, exit_at = self.schedule(trading_date)
        return [
            entry_at + timedelta(seconds=seconds)
            for seconds in range(self.add_interval_seconds, 60, self.add_interval_seconds)
            if entry_at + timedelta(seconds=seconds) < exit_at
        ]


@dataclass(frozen=True)
class OptionContract:
    exchange: str
    token: str
    trading_symbol: str
    option_type: str
    strike: int
    expiry: str
    lot_size: int
    tick_size: float


@dataclass
class OrderSnapshot:
    order_no: str
    status: str
    quantity: int
    filled_quantity: int
    average_price: float
    trading_symbol: str = ""
    side: str = ""
    remarks: str = ""
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def is_open(self) -> bool:
        return self.status in OPEN_STATUSES

    @property
    def is_terminal(self) -> bool:
        return self.status in TERMINAL_STATUSES or self.filled_quantity >= self.quantity


@dataclass
class Leg:
    name: str
    contract: OptionContract
    quantity: int
    entry_order_no: str = ""
    entry_price: float = 0.0
    entry_value: float = 0.0
    entry_filled: int = 0
    entry_time: str = ""
    add_order_nos: list[str] = field(default_factory=list)
    exit_order_nos: list[str] = field(default_factory=list)
    exited_quantity: int = 0
    exit_value: float = 0.0
    exit_time: str = ""
    exit_reasons: list[str] = field(default_factory=list)

    @property
    def remaining(self) -> int:
        return max(0, self.entry_filled - self.exited_quantity)


def nearest_atm(spot: float, step: int) -> int:
    """Round half-up to the nearest valid strike (Python round is bankers' rounding)."""
    if not math.isfinite(spot) or spot <= 0:
        raise ValueError(f"Invalid spot price: {spot}")
    if step <= 0:
        raise ValueError("Strike step must be positive")
    return int(math.floor(spot / step + 0.5) * step)


def quantity_for_budget(budget: float, limit_price: float, lot_size: int) -> int:
    """Largest valid lot multiple whose maximum premium does not exceed budget."""
    if budget <= 0 or limit_price <= 0 or lot_size <= 0:
        raise ValueError("Budget, limit price, and lot size must be positive")
    lot_cost = Decimal(str(limit_price)) * Decimal(lot_size)
    lots = int(Decimal(str(budget)) // lot_cost)
    return lots * lot_size


def profit_scaled_add_lots(
    average_buy_price: float,
    current_bid: float,
    profit_step_pct: float,
    maximum_lots: int,
) -> int:
    """Scale a profitable add from one lot upward as its price gain grows."""
    if average_buy_price <= 0 or current_bid <= average_buy_price:
        return 0
    if profit_step_pct <= 0 or maximum_lots <= 0:
        raise ValueError("Profit step and maximum lots must be positive")
    profit_pct = (current_bid - average_buy_price) / average_buy_price * 100
    return min(maximum_lots, 1 + int(profit_pct // profit_step_pct))


def round_to_tick(value: float, tick: float, direction: str) -> float:
    if value <= 0 or tick <= 0:
        raise ValueError("Price and tick must be positive")
    rounding = ROUND_CEILING if direction == "up" else ROUND_FLOOR
    units = (Decimal(str(value)) / Decimal(str(tick))).to_integral_value(rounding=rounding)
    return float(units * Decimal(str(tick)))


def _number(mapping: dict[str, Any], key: str, default: float = 0.0) -> float:
    try:
        value = float(mapping.get(key, default))
    except (TypeError, ValueError):
        return default
    return value if math.isfinite(value) else default


def buy_limit_price(quote: dict[str, Any], tick: float, buffer_pct: float) -> float:
    reference = _number(quote, "sp1") or _number(quote, "lp")
    if reference <= 0:
        raise SafetyError("No valid ask/LTP is available for the buy order")
    price = round_to_tick(reference * (1 + buffer_pct / 100), tick, "up")
    upper_circuit = _number(quote, "uc")
    if upper_circuit > 0:
        price = min(price, round_to_tick(upper_circuit, tick, "down"))
    if price <= 0:
        raise SafetyError("Calculated buy limit is invalid")
    return price


def sell_limit_price(quote: dict[str, Any], tick: float, buffer_pct: float) -> float:
    reference = _number(quote, "bp1") or _number(quote, "lp")
    if reference <= 0:
        raise SafetyError("No valid bid/LTP is available for the sell order")
    price = round_to_tick(reference * (1 - buffer_pct / 100), tick, "down")
    lower_circuit = _number(quote, "lc")
    if lower_circuit > 0:
        price = max(price, round_to_tick(lower_circuit, tick, "up"))
    if price <= 0:
        raise SafetyError("Calculated sell limit is invalid")
    return price


def stop_prices(entry_price: float, tick: float, stop_pct: float, limit_buffer_pct: float) -> tuple[float, float]:
    # Trigger rounds upward, so tick rounding cannot make the configured loss larger.
    trigger = round_to_tick(entry_price * (1 - stop_pct / 100), tick, "up")
    limit_price = round_to_tick(trigger * (1 - limit_buffer_pct / 100), tick, "down")
    if limit_price <= 0 or limit_price > trigger:
        raise SafetyError("Calculated stop-limit prices are invalid")
    return trigger, limit_price


class StateStore:
    def __init__(
        self,
        root: Path | str,
        trading_date: date,
        session_id: str | None = None,
        *,
        now: Callable[[], datetime] | None = None,
    ):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.now = now or (lambda: datetime.now(IST))
        suffix = f"-{session_id}" if session_id else ""
        self.state_path = self.root / f"session-{trading_date.isoformat()}{suffix}.json"
        self.events_path = self.root / f"events-{trading_date.isoformat()}{suffix}.jsonl"

    def save(self, state: dict[str, Any]) -> None:
        payload = dict(state)
        payload["updated_at"] = self.now().astimezone(IST).isoformat(timespec="seconds")
        temporary = self.state_path.with_suffix(f".json.{os.getpid()}.tmp")
        with temporary.open("w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, ensure_ascii=False)
            handle.write("\n")
        os.replace(temporary, self.state_path)

    def event(self, event: str, **details: Any) -> None:
        record = {
            "at": self.now().astimezone(IST).isoformat(timespec="milliseconds"),
            "event": event,
            **details,
        }
        with self.events_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, separators=(",", ":"), ensure_ascii=False) + "\n")


class OpeningStraddleStrategy:
    """Coordinates initial buys, profitable-leg additions, exits, and recovery."""

    def __init__(
        self,
        broker: Any,
        config: StrategyConfig,
        state_store: StateStore,
        *,
        now: Callable[[], datetime] | None = None,
        sleep: Callable[[float], None] | None = None,
        monotonic: Callable[[], float] | None = None,
        order_prefix: str | None = None,
    ):
        self.broker = broker
        self.config = config
        self.store = state_store
        self.now = now or (lambda: datetime.now(IST))
        self.sleep = sleep or time_module.sleep
        self.monotonic = monotonic or time_module.monotonic
        self.today = self.now().astimezone(IST).date()
        self.prefix = order_prefix or f"O915{self.today.strftime('%y%m%d')}"
        self.state: dict[str, Any] = {
            "date": self.today.isoformat(),
            "instrument": config.instrument,
            "lots": config.lots,
            "paper_capital": config.paper_capital,
            "dynamic_adds": config.paper_dynamic_adds,
            "status": "starting",
            "orders": [],
        }
        if config.paper_dynamic_adds:
            self.state["risk_management"] = {
                "maximum_total_premium": (
                    config.paper_capital * config.paper_max_capital_utilization_pct / 100
                ),
                "maximum_premium_per_leg": (
                    config.paper_capital * config.paper_max_leg_capital_pct / 100
                ),
                "maximum_add_premium_per_check": (
                    config.paper_capital * config.paper_max_add_capital_per_check_pct / 100
                ),
                "maximum_add_lots_per_leg_per_check": (
                    config.paper_max_add_lots_per_leg_per_check
                ),
                "loss_pause_amount": config.paper_capital * config.paper_loss_pause_pct / 100,
            }

    def run(self) -> dict[str, Any]:
        if self.today.weekday() >= 5:
            raise SafetyError("Today is a weekend; no orders were sent")
        entry_at, exit_at = self.config.schedule(self.today)
        self.state["scheduled_entry"] = entry_at.isoformat(timespec="seconds")
        self.state["scheduled_exit"] = exit_at.isoformat(timespec="seconds")
        self.store.save(self.state)
        current = self.now().astimezone(IST)
        if current >= exit_at:
            existing = self.broker.orders_by_remark_prefix(self.prefix)
            if existing:
                self._recover_existing(existing)
                return self.state
            raise SafetyError("The scheduled exit time has already passed; no entry was attempted")

        existing = self.broker.orders_by_remark_prefix(self.prefix)
        if existing:
            self._recover_existing(existing)
            return self.state

        self._set_status("preparing")
        expiry = self.broker.nearest_expiry(self.config.instrument, self.now())
        self.state["expiry"] = expiry
        self.store.save(self.state)
        self.store.event("expiry_resolved", instrument=self.config.instrument, expiry=expiry)

        self._preload_contracts(expiry, entry_at)

        self._wait_until(entry_at)
        self.state["entry_signal_observed_at"] = self.now().astimezone(IST).isoformat(
            timespec="milliseconds"
        )
        self.store.save(self.state)
        entry_deadline = entry_at + timedelta(seconds=self.config.max_entry_lateness_seconds)
        spot_quote = self._fresh_spot_quote(entry_at, entry_deadline)
        spec = INSTRUMENTS[self.config.instrument]
        spot = _number(spot_quote, "lp")
        strike = nearest_atm(spot, spec["strike_step"])
        self.state.update({"spot": spot, "strike": strike})
        self.store.save(self.state)
        self.store.event("atm_selected", spot=spot, strike=strike)

        contracts = {
            option_type: self.broker.resolve_option(self.config.instrument, expiry, strike, option_type)
            for option_type in ("CE", "PE")
        }
        if contracts["CE"].lot_size != contracts["PE"].lot_size:
            raise SafetyError("Call and put lot sizes differ; refusing to size the trade")
        if self.now().astimezone(IST) > entry_deadline:
            raise SafetyError("Contract resolution exceeded the allowed entry window")

        legs = [Leg(name=name, contract=contract, quantity=0) for name, contract in contracts.items()]
        quotes = {leg.name: self.broker.quote(leg.contract) for leg in legs}
        entry_limits = {
            leg.name: buy_limit_price(
                quotes[leg.name], leg.contract.tick_size, self.config.entry_price_buffer_pct
            )
            for leg in legs
        }
        sizing = {}
        for leg in legs:
            leg.quantity = leg.contract.lot_size * self.config.lots
            sizing[leg.name] = {
                "quantity": leg.quantity,
                "lots": leg.quantity // leg.contract.lot_size,
                "limit_price": entry_limits[leg.name],
                "maximum_premium": entry_limits[leg.name] * leg.quantity,
            }
        self.state["sizing"] = sizing
        self.store.save(self.state)
        self.store.event("position_sized", sizing=sizing)
        required = sum(entry_limits[leg.name] * leg.quantity for leg in legs)
        self.broker.ensure_funds(required * (1 + self.config.funds_safety_buffer_pct / 100))
        if self.now().astimezone(IST) > entry_deadline:
            raise SafetyError("Pre-trade checks exceeded the allowed entry window")

        self._set_status("entering")
        for leg in legs:
            remark = f"{self.prefix}{leg.name}E"
            leg.entry_order_no = self.broker.place_order(
                contract=leg.contract,
                side="B",
                quantity=leg.quantity,
                product_type=self.config.product_type,
                price_type="LMT",
                price=entry_limits[leg.name],
                trigger_price=None,
                retention="IOC",
                remark=remark,
            )
            self._record_order(leg.entry_order_no, leg.name, "entry", remark)

        entries = self._wait_orders(
            [leg.entry_order_no for leg in legs], self.config.entry_fill_timeout_seconds
        )
        self._require_visible([leg.entry_order_no for leg in legs], entries, "entry")
        entry_ok = True
        for leg in legs:
            snapshot = entries[leg.entry_order_no]
            leg.entry_filled = snapshot.filled_quantity
            leg.entry_price = snapshot.average_price
            leg.entry_value = snapshot.filled_quantity * snapshot.average_price
            if snapshot.filled_quantity != leg.quantity or snapshot.average_price <= 0:
                entry_ok = False
        if not entry_ok:
            self._cancel_and_settle(entries.values())
            self._refresh_entry_fills(legs)
            self._flatten_legs(legs, reason="entry_failure")
            self._print_final_pnl(legs, "ENTRY FAILURE")
            self._set_status("aborted_flat")
            raise SafetyError("Both entry legs did not fill completely; all strategy fills were squared off")

        for leg in legs:
            snapshot = entries[leg.entry_order_no]
            leg.entry_time = str(
                snapshot.raw.get("fill_time")
                or self.now().astimezone(IST).isoformat(timespec="milliseconds")
            )

        self.state["legs"] = [self._leg_state(leg) for leg in legs]
        self._set_status("entries_filled")
        self._print_open_pnl(legs, quotes, "AFTER ENTRY")
        self._add_profitable_legs_until_exit(legs, exit_at)
        self._timed_exit(legs, exit_at)
        self.state["legs"] = [self._leg_state(leg) for leg in legs]
        if any(leg.remaining for leg in legs):
            self._set_status("attention_open_position")
            raise OpenPositionError("URGENT: at least one strategy position could not be confirmed flat")
        self._set_status("complete")
        return self.state

    def emergency_flatten(self) -> bool:
        """Flatten this strategy's tagged orders after an interruption/error.

        Returns True when tagged orders existed and recovery was attempted.
        """
        existing = self.broker.orders_by_remark_prefix(self.prefix)
        if not existing:
            return False
        self._recover_existing(existing)
        return True

    def _fresh_spot_quote(self, entry_at: datetime, deadline: datetime) -> dict[str, Any]:
        last_reason = "no quote"
        while self.now().astimezone(IST) <= deadline:
            quote = self.broker.spot_quote(self.config.instrument)
            if _number(quote, "lp") > 0:
                if not self.config.require_fresh_market_date:
                    return quote
                quote_at = None
                raw_update_epoch = str(quote.get("lut", "")).strip()
                try:
                    update_epoch = float(raw_update_epoch)
                    if update_epoch > 10_000_000_000:
                        update_epoch /= 1000
                    quote_at = datetime.fromtimestamp(update_epoch, IST)
                except (ValueError, TypeError, OSError, OverflowError):
                    raw_date = str(quote.get("ltd", "")).strip()
                    raw_time = str(quote.get("ltt", "")).strip()
                    try:
                        quote_date = datetime.strptime(raw_date, "%d-%m-%Y").date()
                        quote_time = datetime.strptime(raw_time, "%H:%M:%S").time()
                    except ValueError:
                        last_reason = (
                            "quote has no valid last-update timestamp "
                            f"(lut={raw_update_epoch!r}, ltd={raw_date!r}, ltt={raw_time!r})"
                        )
                    else:
                        quote_at = datetime.combine(quote_date, quote_time, tzinfo=IST)
                if quote_at is not None:
                    if quote_at.date() == self.today and quote_at >= entry_at:
                        return quote
                    last_reason = (
                        f"last quote update is {quote_at.isoformat(timespec='seconds')}, "
                        f"before {entry_at.isoformat(timespec='seconds')}"
                    )
            else:
                last_reason = "spot quote has no valid LTP"
            self.sleep(max(1.0, self.config.poll_interval_seconds))
        raise SafetyError(f"No fresh market quote before the entry deadline: {last_reason}")

    def _preload_contracts(self, expiry: str, entry_at: datetime) -> None:
        if self.config.preload_strikes_each_side <= 0 or not hasattr(self.broker, "preload_options"):
            return
        if self.now().astimezone(IST) >= entry_at:
            return
        try:
            quote = self.broker.spot_quote(self.config.instrument)
            spot = _number(quote, "lp")
            spec = INSTRUMENTS[self.config.instrument]
            reference = nearest_atm(spot, spec["strike_step"])
            width = self.config.preload_strikes_each_side
            strikes = [
                reference + offset * spec["strike_step"]
                for offset in range(-width, width + 1)
            ]
            count = self.broker.preload_options(self.config.instrument, expiry, strikes)
        except Exception as exc:
            # Preloading is a latency optimization. Exact resolution at entry
            # remains the safe fallback if the pre-open lookup is unavailable.
            self.store.event("contract_preload_warning", error=str(exc))
            return
        self.state["preloaded_reference_strike"] = reference
        self.state["preloaded_contracts"] = count
        self.store.save(self.state)
        self.store.event(
            "contracts_preloaded", reference_strike=reference, strikes=strikes, count=count
        )

    def _add_profitable_legs_until_exit(self, legs: list[Leg], exit_at: datetime) -> None:
        self._set_status("monitoring")
        self.state["checks"] = []
        for index, check_at in enumerate(self.config.add_schedule(self.today), start=1):
            self._wait_until(check_at)
            observed_at = self.now().astimezone(IST)
            check: dict[str, Any] = {
                "scheduled_at": check_at.isoformat(timespec="seconds"),
                "observed_at": observed_at.isoformat(timespec="milliseconds"),
                "legs": {},
            }
            self.state["checks"].append(check)
            deadline = min(
                check_at + timedelta(seconds=self.config.max_add_lateness_seconds),
                exit_at,
            )
            if observed_at > deadline:
                print(f"[{check_at.strftime('%H:%M:%S')} IST] P&L unavailable; check window was missed.", flush=True)
                self._finish_check(check, "missed_window")
                continue
            try:
                quotes = {leg.name: self.broker.quote(leg.contract) for leg in legs}
            except SafetyError as exc:
                check["error"] = str(exc)
                print(f"[{check_at.strftime('%H:%M:%S')} IST] P&L unavailable; option quote failed: {exc}", flush=True)
                self._finish_check(check, "quote_unavailable")
                continue
            check["gross_open_pnl"] = self._print_open_pnl(
                legs, quotes, f"{check_at.strftime('%H:%M:%S')} IST"
            )
            if self.now().astimezone(IST) > deadline:
                self._finish_check(check, "quotes_too_late")
                continue

            candidates: list[tuple[Leg, float, int, float]] = []
            for leg in legs:
                quote = quotes[leg.name]
                bid = _number(quote, "bp1")
                ask = _number(quote, "sp1")
                profitable = leg.remaining > 0 and bid > leg.entry_price and bid <= ask
                profit_pct = (
                    (bid - leg.entry_price) / leg.entry_price * 100
                    if profitable and leg.entry_price else 0.0
                )
                decision: dict[str, Any] = {
                    "bid": bid,
                    "average_buy_price": leg.entry_price,
                    "gross_unrealized_pnl": (bid - leg.entry_price) * leg.remaining if bid else None,
                    "profit_pct": profit_pct,
                    "profitable": profitable,
                }
                check["legs"][leg.name] = decision
                if profitable:
                    try:
                        limit = buy_limit_price(
                            quote, leg.contract.tick_size, self.config.entry_price_buffer_pct
                        )
                    except SafetyError as exc:
                        decision["skip_reason"] = str(exc)
                    else:
                        decision["buy_limit"] = limit
                        desired_lots = (
                            profit_scaled_add_lots(
                                leg.entry_price,
                                bid,
                                self.config.paper_profit_step_pct_per_extra_lot,
                                self.config.paper_max_add_lots_per_leg_per_check,
                            )
                            if self.config.paper_dynamic_adds else 1
                        )
                        decision["desired_add_lots"] = desired_lots
                        candidates.append((leg, limit, desired_lots, profit_pct))
            if not candidates:
                self._finish_check(check, "no_profitable_leg")
                continue

            if (
                self.config.paper_dynamic_adds
                and check["gross_open_pnl"] is not None
                and check["gross_open_pnl"]
                <= -(self.config.paper_capital * self.config.paper_loss_pause_pct / 100)
            ):
                for leg, _, _, _ in candidates:
                    check["legs"][leg.name]["skip_reason"] = "combined_loss_limit_reached"
                self._finish_check(check, "risk_loss_pause")
                continue

            planned = (
                self._dynamic_add_plan(legs, candidates, check)
                if self.config.paper_dynamic_adds
                else [(leg, limit, 1) for leg, limit, _, _ in candidates]
            )
            if not planned:
                self._finish_check(check, "risk_cap_reached")
                continue

            required = sum(
                limit * leg.contract.lot_size * add_lots
                for leg, limit, add_lots in planned
            )
            try:
                self.broker.ensure_funds(
                    required * (1 + self.config.funds_safety_buffer_pct / 100)
                )
            except SafetyError as exc:
                check["error"] = str(exc)
                self._finish_check(check, "insufficient_funds")
                continue
            if self.now().astimezone(IST) > deadline:
                self._finish_check(check, "funds_check_too_late")
                continue

            placed: list[tuple[Leg, str]] = []
            for leg, limit, add_lots in planned:
                if self.now().astimezone(IST) > deadline:
                    check["legs"][leg.name]["skip_reason"] = "order_window_passed"
                    continue
                remark = f"{self.prefix}{leg.name}A{index}"
                order_no = self.broker.place_order(
                    contract=leg.contract,
                    side="B",
                    quantity=leg.contract.lot_size * add_lots,
                    product_type=self.config.product_type,
                    price_type="LMT",
                    price=limit,
                    trigger_price=None,
                    retention="IOC",
                    remark=remark,
                )
                leg.add_order_nos.append(order_no)
                self._record_order(order_no, leg.name, f"add_{index}", remark)
                check["legs"][leg.name]["add_order_no"] = order_no
                check["legs"][leg.name]["planned_add_lots"] = add_lots
                check["legs"][leg.name]["planned_add_quantity"] = (
                    leg.contract.lot_size * add_lots
                )
                placed.append((leg, order_no))
            if not placed:
                self._finish_check(check, "order_window_passed")
                continue

            order_nos = [order_no for _, order_no in placed]
            snapshots = self._wait_orders(order_nos, self.config.entry_fill_timeout_seconds)
            self._require_visible(order_nos, snapshots, "addition")
            settled = self._cancel_and_settle(snapshots.values())
            for leg, order_no in placed:
                snapshot = settled[order_no]
                if snapshot.filled_quantity:
                    if snapshot.average_price <= 0:
                        raise OpenPositionError(
                            f"URGENT: addition {order_no} filled without an average price"
                        )
                    leg.entry_filled += snapshot.filled_quantity
                    leg.entry_value += snapshot.filled_quantity * snapshot.average_price
                    leg.entry_price = leg.entry_value / leg.entry_filled
                check["legs"][leg.name]["filled_quantity"] = snapshot.filled_quantity
                check["legs"][leg.name]["fill_price"] = snapshot.average_price
            self.state["legs"] = [self._leg_state(leg) for leg in legs]
            check["gross_open_pnl_after_add"] = self._print_open_pnl(
                legs, quotes, f"{check_at.strftime('%H:%M:%S')} IST AFTER ADD"
            )
            self._finish_check(check, "processed")

    def _dynamic_add_plan(
        self,
        legs: list[Leg],
        candidates: list[tuple[Leg, float, int, float]],
        check: dict[str, Any],
    ) -> list[tuple[Leg, float, int]]:
        """Allocate profitable paper adds without crossing configured premium caps."""
        capital = self.config.paper_capital
        total_cap = capital * self.config.paper_max_capital_utilization_pct / 100
        leg_cap = capital * self.config.paper_max_leg_capital_pct / 100
        per_check_cap = capital * self.config.paper_max_add_capital_per_check_pct / 100
        invested = sum(leg.entry_value for leg in legs)
        available = max(0.0, min(per_check_cap, total_cap - invested))
        check["risk_budget"] = {
            "capital": capital,
            "premium_invested_before_add": invested,
            "total_premium_cap": total_cap,
            "per_leg_premium_cap": leg_cap,
            "per_check_add_cap": per_check_cap,
            "available_for_this_check": available,
        }

        eligible: list[dict[str, Any]] = []
        for leg, limit, desired_lots, profit_pct in candidates:
            lot_cost = limit * leg.contract.lot_size
            leg_available = max(0.0, leg_cap - leg.entry_value)
            affordable_lots = int(leg_available // lot_cost) if lot_cost > 0 else 0
            allowed_lots = min(desired_lots, affordable_lots)
            decision = check["legs"][leg.name]
            decision["estimated_premium_per_lot"] = lot_cost
            decision["leg_premium_before_add"] = leg.entry_value
            decision["maximum_lots_by_leg_cap"] = affordable_lots
            if allowed_lots <= 0:
                decision["skip_reason"] = "per_leg_cap_reached"
                continue
            eligible.append({
                "leg": leg,
                "limit": limit,
                "lot_cost": lot_cost,
                "allowed_lots": allowed_lots,
                "profit_pct": profit_pct,
                "allocated": 0,
            })

        # Treat both profitable legs fairly: reserve one lot for every eligible
        # leg before assigning any extra lots to the stronger winner.
        base_required = sum(item["lot_cost"] for item in eligible)
        if not eligible or base_required > available + 1e-9:
            for item in eligible:
                check["legs"][item["leg"].name]["skip_reason"] = (
                    "per_check_or_total_cap_cannot_fund_all_base_lots"
                )
            return []

        for item in eligible:
            item["allocated"] = 1
            available -= item["lot_cost"]

        strongest_first = sorted(eligible, key=lambda item: item["profit_pct"], reverse=True)
        made_progress = True
        while made_progress:
            made_progress = False
            for item in strongest_first:
                if (
                    item["allocated"] < item["allowed_lots"]
                    and item["lot_cost"] <= available + 1e-9
                ):
                    item["allocated"] += 1
                    available -= item["lot_cost"]
                    made_progress = True

        plan: list[tuple[Leg, float, int]] = []
        for item in eligible:
            leg = item["leg"]
            lots = int(item["allocated"])
            check["legs"][leg.name]["risk_approved_add_lots"] = lots
            plan.append((leg, float(item["limit"]), lots))
        check["risk_budget"]["planned_add_premium"] = sum(
            item["lot_cost"] * item["allocated"] for item in eligible
        )
        return plan

    @staticmethod
    def _print_open_pnl(
        legs: list[Leg], quotes: dict[str, dict[str, Any]], label: str
    ) -> float | None:
        parts = []
        total = 0.0
        complete = True
        for leg in legs:
            bid = _number(quotes.get(leg.name, {}), "bp1")
            if leg.remaining <= 0:
                parts.append(f"{leg.name} flat")
            elif bid > 0:
                pnl = (bid - leg.entry_price) * leg.remaining
                parts.append(f"{leg.name} Rs {pnl:+,.2f}")
                total += pnl
            else:
                parts.append(f"{leg.name} unavailable")
                complete = False
        total_text = f"Rs {total:+,.2f}" if complete else "unavailable"
        print(
            f"[P&L {label}] {' | '.join(parts)} | TOTAL {total_text} "
            "(gross, valued at displayed bid)",
            flush=True,
        )
        return total if complete else None

    @staticmethod
    def _print_final_pnl(legs: list[Leg], label: str) -> None:
        parts = []
        total = 0.0
        for leg in legs:
            pnl = leg.exit_value - leg.entry_price * leg.exited_quantity
            parts.append(f"{leg.name} Rs {pnl:+,.2f}")
            total += pnl
        print(
            f"[P&L {label}] {' | '.join(parts)} | TOTAL Rs {total:+,.2f} "
            "(gross realized, before charges)",
            flush=True,
        )

    def _finish_check(self, check: dict[str, Any], status: str) -> None:
        check["status"] = status
        self.store.save(self.state)
        self.store.event("profit_check", **check)

    def _timed_exit(self, legs: list[Leg], exit_at: datetime) -> None:
        self._wait_until(exit_at)
        if hasattr(self.broker, "begin_timed_exit"):
            self.broker.begin_timed_exit()
        self.state["exit_signal_observed_at"] = self.now().astimezone(IST).isoformat(
            timespec="milliseconds"
        )
        self._set_status("time_exit")
        snapshots = self._snapshots_for_legs(legs)
        self._sync_exits(legs, snapshots)
        self._flatten_legs(legs, reason="time_exit", loss_first=True)
        self._print_final_pnl(legs, "FINAL")

    def _flatten_legs(self, legs: list[Leg], *, reason: str, loss_first: bool = False) -> None:
        active = [leg for leg in legs if leg.remaining]
        attempt = 1
        while active and attempt <= self.config.max_exit_attempts:
            quotes = {leg.name: self.broker.quote(leg.contract) for leg in active}
            if loss_first:
                active.sort(
                    key=lambda leg: (
                        (_number(quotes[leg.name], "lp") - leg.entry_price) / leg.entry_price
                        if leg.entry_price > 0 else 0
                    )
                )
            placed: list[tuple[Leg, str]] = []
            for leg in active:
                if reason not in leg.exit_reasons:
                    leg.exit_reasons.append(reason)
                buffer_pct = self.config.exit_price_buffer_pct * attempt
                price = sell_limit_price(quotes[leg.name], leg.contract.tick_size, buffer_pct)
                suffix = "T" if reason == "time_exit" else "U"
                remark = f"{self.prefix}{leg.name}{suffix}{attempt}"
                order_no = self.broker.place_order(
                    contract=leg.contract,
                    side="S",
                    quantity=leg.remaining,
                    product_type=self.config.product_type,
                    price_type="LMT",
                    price=price,
                    trigger_price=None,
                    retention="IOC",
                    remark=remark,
                )
                leg.exit_order_nos.append(order_no)
                self._record_order(order_no, leg.name, reason, remark)
                placed.append((leg, order_no))

            results = self._wait_orders(
                [order_no for _, order_no in placed], self.config.exit_fill_timeout_seconds
            )
            self._require_visible([order_no for _, order_no in placed], results, "exit")
            self._cancel_and_settle(results.values())
            refreshed = self._snapshots_for_legs(legs)
            self._sync_exits(legs, refreshed)
            active = [leg for leg in legs if leg.remaining]
            attempt += 1
        if active:
            symbols = ", ".join(f"{leg.contract.trading_symbol} qty={leg.remaining}" for leg in active)
            raise OpenPositionError(f"URGENT: unable to flatten {symbols}")

    def _recover_existing(self, existing: list[OrderSnapshot]) -> None:
        self._set_status("recovering_existing_session")
        self.store.event("recovery_started", orders=len(existing))
        self._cancel_and_settle(existing)
        all_orders = self.broker.orders_by_remark_prefix(self.prefix)
        net: dict[str, int] = {}
        for order in all_orders:
            direction = 1 if order.side == "B" else -1
            net[order.trading_symbol] = net.get(order.trading_symbol, 0) + direction * order.filled_quantity

        recovery_orders: list[str] = []
        for index, (symbol, quantity) in enumerate(net.items(), start=1):
            if quantity == 0:
                continue
            contract = self.broker.resolve_trading_symbol(symbol)
            quote = self.broker.quote(contract)
            side = "S" if quantity > 0 else "B"
            absolute = abs(quantity)
            if side == "S":
                price = sell_limit_price(quote, contract.tick_size, self.config.exit_price_buffer_pct * 2)
            else:
                price = buy_limit_price(quote, contract.tick_size, self.config.entry_price_buffer_pct * 2)
            remark = f"{self.prefix}RC{index}"
            order_no = self.broker.place_order(
                contract=contract,
                side=side,
                quantity=absolute,
                product_type=self.config.product_type,
                price_type="LMT",
                price=price,
                trigger_price=None,
                retention="IOC",
                remark=remark,
            )
            recovery_orders.append(order_no)
            self._record_order(order_no, contract.option_type, "recovery", remark)
        if recovery_orders:
            results = self._wait_orders(recovery_orders, self.config.exit_fill_timeout_seconds)
            self._require_visible(recovery_orders, results, "recovery exit")
            self._cancel_and_settle(results.values())

        final_orders = self.broker.orders_by_remark_prefix(self.prefix)
        final_net: dict[str, int] = {}
        for order in final_orders:
            direction = 1 if order.side == "B" else -1
            final_net[order.trading_symbol] = final_net.get(order.trading_symbol, 0) + direction * order.filled_quantity
        open_net = {symbol: qty for symbol, qty in final_net.items() if qty}
        if open_net:
            self.state["open_net"] = open_net
            self._set_status("attention_open_position")
            raise OpenPositionError(f"URGENT: recovery could not flatten strategy orders: {open_net}")
        realized = sum(
            (1 if order.side == "S" else -1) * order.filled_quantity * order.average_price
            for order in final_orders
        )
        print(
            f"[P&L RECOVERY] TOTAL Rs {realized:+,.2f} "
            "(gross realized, before charges)",
            flush=True,
        )
        self._set_status("recovered_flat_no_reentry")

    def _snapshots_for_legs(self, legs: Iterable[Leg]) -> dict[str, OrderSnapshot]:
        wanted = {
            order_no
            for leg in legs
            for order_no in [leg.entry_order_no, *leg.add_order_nos, *leg.exit_order_nos]
            if order_no
        }
        return self.broker.order_snapshots(wanted)

    def _sync_exits(self, legs: Iterable[Leg], snapshots: dict[str, OrderSnapshot]) -> None:
        for leg in legs:
            was_remaining = leg.remaining
            exit_orders = leg.exit_order_nos
            filled = 0
            value = 0.0
            for order_no in exit_orders:
                snapshot = snapshots.get(order_no)
                if snapshot and snapshot.filled_quantity:
                    filled += snapshot.filled_quantity
                    value += snapshot.filled_quantity * snapshot.average_price
            leg.exited_quantity = filled
            leg.exit_value = value
            if was_remaining and not leg.remaining and not leg.exit_time:
                fill_times = [
                    str(snapshot.raw.get("fill_time"))
                    for order_no in exit_orders
                    if (snapshot := snapshots.get(order_no))
                    and snapshot.filled_quantity
                    and snapshot.raw.get("fill_time")
                ]
                leg.exit_time = (
                    max(fill_times)
                    if fill_times
                    else self.now().astimezone(IST).isoformat(timespec="milliseconds")
                )
        self.state["legs"] = [self._leg_state(leg) for leg in legs]
        self.store.save(self.state)

    def _refresh_entry_fills(self, legs: Iterable[Leg]) -> None:
        snapshots = self._snapshots_for_legs(legs)
        for leg in legs:
            snapshot = snapshots.get(leg.entry_order_no)
            if snapshot:
                leg.entry_filled = snapshot.filled_quantity
                leg.entry_price = snapshot.average_price
                leg.entry_value = snapshot.filled_quantity * snapshot.average_price

    def _wait_orders(self, order_nos: list[str], timeout: float) -> dict[str, OrderSnapshot]:
        deadline = self.monotonic() + timeout
        last: dict[str, OrderSnapshot] = {}
        while True:
            last = self.broker.order_snapshots(set(order_nos))
            if all(order_no in last and last[order_no].is_terminal for order_no in order_nos):
                return last
            if self.monotonic() >= deadline:
                return last
            self.sleep(self.config.poll_interval_seconds)

    def _wait_visible(self, order_nos: list[str], timeout: float) -> dict[str, OrderSnapshot]:
        if not order_nos:
            return {}
        deadline = self.monotonic() + timeout
        last: dict[str, OrderSnapshot] = {}
        while True:
            last = self.broker.order_snapshots(set(order_nos))
            if all(order_no in last for order_no in order_nos):
                return last
            if self.monotonic() >= deadline:
                return last
            self.sleep(self.config.poll_interval_seconds)

    @staticmethod
    def _require_visible(
        order_nos: Iterable[str], snapshots: dict[str, OrderSnapshot], purpose: str
    ) -> None:
        missing = [order_no for order_no in order_nos if order_no not in snapshots]
        if missing:
            raise OpenPositionError(
                f"URGENT: acknowledged {purpose} order(s) are missing from Order Book: {missing}; "
                "no replacement was sent"
            )

    def _cancel_and_settle(
        self, snapshots: Iterable[OrderSnapshot]
    ) -> dict[str, OrderSnapshot]:
        items = list(snapshots)
        if not items:
            return {}
        order_nos = [snapshot.order_no for snapshot in items]
        self._cancel_open_orders(items)
        settled = self._wait_orders(order_nos, self.config.exit_fill_timeout_seconds)
        self._require_visible(order_nos, settled, "cancelled/reconciled")
        unresolved = [
            snapshot.order_no for snapshot in settled.values() if not snapshot.is_terminal
        ]
        if unresolved:
            raise OpenPositionError(
                f"URGENT: order cancellation is not terminal for {unresolved}; no replacement was sent"
            )
        return settled

    def _cancel_open_orders(self, snapshots: Iterable[OrderSnapshot]) -> None:
        for snapshot in snapshots:
            if snapshot.is_open:
                self.broker.cancel_order(snapshot.order_no)
                self.store.event("cancel_requested", order_no=snapshot.order_no)

    def _wait_until(self, target: datetime) -> None:
        while True:
            remaining = (target - self.now().astimezone(IST)).total_seconds()
            if remaining <= 0:
                return
            self.sleep(min(remaining, 1.0))

    def _record_order(self, order_no: str, leg: str, purpose: str, remark: str) -> None:
        record = {"order_no": order_no, "leg": leg, "purpose": purpose, "remark": remark}
        self.state.setdefault("orders", []).append(record)
        self.store.save(self.state)
        self.store.event("order_acknowledged", **record)

    def _set_status(self, status: str) -> None:
        self.state["status"] = status
        self.store.save(self.state)
        self.store.event("status", status=status)

    @staticmethod
    def _leg_state(leg: Leg) -> dict[str, Any]:
        data = asdict(leg)
        if leg.exited_quantity:
            data["average_exit_price"] = leg.exit_value / leg.exited_quantity
        if leg.entry_price and leg.exited_quantity:
            data["realized_pnl"] = leg.exit_value - leg.entry_price * leg.exited_quantity
        return data

