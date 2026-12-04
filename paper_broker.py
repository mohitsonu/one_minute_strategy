"""Local paper execution using Shoonya only as a market-data source."""

from __future__ import annotations

import json
import math
import os
import re
import sys
import time
from dataclasses import asdict
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable, Iterable

from strategy import IST, OptionContract, OrderSnapshot, SafetyError
from paper_trade_log import write_paper_trade_csv


def _price(mapping: dict[str, Any], key: str) -> float:
    try:
        value = float(mapping.get(key, 0))
    except (TypeError, ValueError):
        return 0.0
    return value if math.isfinite(value) and value > 0 else 0.0


def _quantity(mapping: dict[str, Any], key: str) -> int:
    try:
        value = Decimal(str(mapping.get(key, "")))
    except (ValueError, TypeError, InvalidOperation):
        return 0
    return int(value) if value.is_finite() and value > 0 and value == int(value) else 0


class PaperBroker:
    """Simulates order fills while delegating all quote/symbol calls to Shoonya."""

    def __init__(
        self,
        market_data: Any,
        state_path: Path | str,
        capital: float,
        *,
        now: Callable[[], datetime] | None = None,
    ):
        self.market_data = market_data
        self.state_path = Path(state_path)
        self.capital = float(capital)
        self.now = now or (lambda: datetime.now(IST))
        self.orders: dict[str, OrderSnapshot] = {}
        self.next_order_number = 1
        self._quote_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._quote_cache_seconds = 3.0
        self._stops_frozen = False
        # Used by the strategy to stop REST monitoring early enough that the
        # fixed 09:16 time signal is not delayed by an in-flight quote cycle.
        self.monitor_cycle_seconds = 1.5
        match = re.search(r"paper-orders-(\d{4}-\d{2}-\d{2})\.json$", self.state_path.name)
        self.trade_date = date.fromisoformat(match.group(1)) if match else self.now().astimezone(IST).date()
        self._reported_fills: dict[str, int] = {}
        self._csv_error = ""
        self._announced_csv = False
        self._load()
        self._reported_fills = {
            order_no: order.filled_quantity for order_no, order in self.orders.items()
        }
        self._try_refresh_trade_csv()

    def spot_quote(self, instrument: str) -> dict[str, Any]:
        return self.market_data.spot_quote(instrument)

    def nearest_expiry(self, instrument: str, now) -> str:
        return self.market_data.nearest_expiry(instrument, now)

    def resolve_option(self, instrument: str, expiry: str, strike: int, option_type: str) -> OptionContract:
        return self.market_data.resolve_option(instrument, expiry, strike, option_type)

    def resolve_trading_symbol(self, symbol: str) -> OptionContract:
        return self.market_data.resolve_trading_symbol(symbol)

    def preload_options(self, instrument: str, expiry: str, strikes: Iterable[int]) -> int:
        return self.market_data.preload_options(instrument, expiry, strikes)

    def quote(self, contract: OptionContract) -> dict[str, Any]:
        quote = self.market_data.quote(contract)
        self._quote_cache[contract.token] = (time.monotonic(), quote)
        return quote

    def begin_timed_exit(self) -> None:
        self._stops_frozen = True

    def ensure_funds(self, required: float) -> None:
        spent = sum(
            (1 if order.side == "B" else -1)
            * order.filled_quantity
            * order.average_price
            for order in self.orders.values()
        )
        if spent + required > self.capital:
            raise SafetyError(
                f"Paper capital is insufficient: spent about Rs {spent:,.2f}, "
                f"new order(s) need about Rs {required:,.2f}, configured Rs {self.capital:,.2f}"
            )

    def require_flat_before_test(self) -> None:
        """Do not mix a new practice session with unsettled paper orders."""
        open_orders = [order.order_no for order in self.orders.values() if order.is_open]
        net: dict[str, int] = {}
        for order in self.orders.values():
            direction = 1 if order.side == "B" else -1
            net[order.trading_symbol] = net.get(order.trading_symbol, 0) + direction * order.filled_quantity
        open_net = {symbol: quantity for symbol, quantity in net.items() if quantity}
        if open_orders or open_net:
            raise SafetyError(
                "Cannot start TEST_NOW while earlier paper orders are unsettled: "
                f"open orders={open_orders}, open quantity={open_net}. "
                "Inspect runtime\\paper before starting another session."
            )

    def refresh_trade_csv(self) -> tuple[Path, int]:
        """Rebuild the paper fill ledger from durable order state."""
        return write_paper_trade_csv(self.orders.values(), self.state_path.parent, self.trade_date)

    def _try_refresh_trade_csv(self) -> None:
        try:
            path, count = self.refresh_trade_csv()
        except (OSError, ValueError) as exc:
            error = f"PAPER CSV ERROR: {exc}. Order history remains in {self.state_path}"
            if error != self._csv_error:
                print(error, file=sys.stderr, flush=True)
            self._csv_error = error
            return
        if self._csv_error:
            print(f"PAPER CSV restored: {path}", flush=True)
            self._csv_error = ""
        if count and not self._announced_csv:
            print(f"PAPER CSV: {path} ({count} filled order(s) in time order)", flush=True)
            self._announced_csv = True

    def place_order(
        self,
        *,
        contract: OptionContract,
        side: str,
        quantity: int,
        product_type: str,
        price_type: str,
        price: float,
        trigger_price: float | None,
        retention: str,
        remark: str,
    ) -> str:
        # Deterministic remarks make a retry idempotent in paper mode too.
        existing = [order for order in self.orders.values() if order.remarks == remark]
        if len(existing) == 1:
            return existing[0].order_no
        if existing:
            raise SafetyError(f"Duplicate paper-order remark: {remark}")

        order_no = f"P{self.next_order_number:06d}"
        self.next_order_number += 1
        snapshot = OrderSnapshot(
            order_no=order_no,
            status="TRIGGER_PENDING" if price_type == "SL-LMT" else "PENDING",
            quantity=int(quantity),
            filled_quantity=0,
            average_price=0.0,
            trading_symbol=contract.trading_symbol,
            side=side,
            remarks=remark,
            raw={
                "contract": asdict(contract),
                "product_type": product_type,
                "price_type": price_type,
                "limit_price": float(price),
                "trigger_price": float(trigger_price) if trigger_price is not None else None,
                "retention": retention,
            },
        )
        self.orders[order_no] = snapshot
        if price_type == "LMT":
            self._fill_limit(
                snapshot,
                self._execution_quote(contract),
                cancel_if_unfilled=retention == "IOC",
            )
        self._save()
        if snapshot.status == "CANCELED" and snapshot.raw.get("paper_fill_note"):
            print(
                f"[PAPER ORDER] {order_no}: {snapshot.filled_quantity}/{snapshot.quantity} "
                f"units filled; {snapshot.raw['paper_fill_note']}",
                flush=True,
            )
        return order_no

    def cancel_order(self, order_no: str) -> None:
        order = self.orders.get(order_no)
        if order is None:
            raise SafetyError(f"Unknown paper order: {order_no}")
        if order.status in {"OPEN", "TRIGGER_PENDING", "PENDING", "NEW"}:
            order.status = "CANCELED"
            self._save()

    def order_snapshots(self, order_nos: Iterable[str]) -> dict[str, OrderSnapshot]:
        self._update_stops()
        wanted = set(order_nos)
        return {order_no: order for order_no, order in self.orders.items() if order_no in wanted}

    def orders_by_remark_prefix(self, prefix: str) -> list[OrderSnapshot]:
        self._update_stops()
        return [order for order in self.orders.values() if order.remarks.startswith(prefix)]

    def _update_stops(self) -> None:
        if self._stops_frozen:
            return
        changed = False
        for order in self.orders.values():
            if order.raw.get("price_type") != "SL-LMT" or order.status not in {"TRIGGER_PENDING", "OPEN"}:
                continue
            contract = OptionContract(**order.raw["contract"])
            quote = self.quote(contract)
            last_price = _price(quote, "lp")
            trigger = float(order.raw["trigger_price"])
            if order.status == "TRIGGER_PENDING" and last_price <= trigger:
                order.status = "OPEN"
                changed = True
            if order.status == "OPEN":
                before = (order.status, order.filled_quantity, order.average_price)
                self._fill_limit(order, quote, cancel_if_unfilled=False)
                changed = changed or (
                    order.status, order.filled_quantity, order.average_price
                ) != before
        if changed:
            self._save()

    def _execution_quote(self, contract: OptionContract) -> dict[str, Any]:
        cached = self._quote_cache.get(contract.token)
        if cached and time.monotonic() - cached[0] <= self._quote_cache_seconds:
            return cached[1]
        return self.quote(contract)

    def _fill_limit(self, order: OrderSnapshot, quote: dict[str, Any], *, cancel_if_unfilled: bool) -> None:
        limit_price = float(order.raw["limit_price"])
        if order.side not in {"B", "S"}:
            raise SafetyError(f"Invalid side for paper order {order.order_no}")
        last_price = _price(quote, "lp")
        bid = _price(quote, "bp1")
        ask = _price(quote, "sp1")
        invalid_book = bid > 0 and ask > 0 and bid > ask
        if last_price > 0:
            gross_upper = max(last_price * 10, last_price + 1000)
            invalid_book = invalid_book or bid > gross_upper or ask > gross_upper
        best_price = 0.0 if invalid_book else (ask if order.side == "B" else bid)
        lot_size = int(order.raw["contract"]["lot_size"])
        if lot_size <= 0:
            raise SafetyError(f"Invalid lot size for paper order {order.order_no}")
        remaining = order.quantity - order.filled_quantity
        price_key, quantity_key = ("sp", "sq") if order.side == "B" else ("bp", "bq")
        depth_available = any(f"{quantity_key}{level}" in quote for level in range(1, 6))
        fill_value = Decimal("0")
        filled = 0
        levels: list[dict[str, int | float]] = []
        note = ""

        if best_price <= 0:
            note = "invalid or missing best price"
        elif depth_available:
            for level in range(1, 6):
                price = _price(quote, f"{price_key}{level}")
                available = (_quantity(quote, f"{quantity_key}{level}") // lot_size) * lot_size
                if not price or not available:
                    continue
                if order.side == "B" and (price < ask or price > limit_price):
                    continue
                if order.side == "S" and (price > bid or price < limit_price):
                    continue
                if last_price > 0 and price > max(last_price * 10, last_price + 1000):
                    continue
                take = min(remaining - filled, available)
                if take <= 0:
                    break
                fill_value += Decimal(str(price)) * take
                filled += take
                levels.append({"level": level, "price": price, "quantity": take})
                if filled == remaining:
                    break
            if filled < remaining:
                note = "visible depth or order limit covered only part of the order"
        elif remaining <= lot_size:
            crosses = limit_price >= best_price if order.side == "B" else limit_price <= best_price
            if crosses:
                filled = remaining
                fill_value = Decimal(str(best_price)) * filled
                levels.append({"level": 1, "price": best_price, "quantity": filled})
                order.raw["paper_liquidity_source"] = "best_price_without_depth"
            else:
                note = "order limit did not cross the best price"
        else:
            note = "visible market depth is unavailable for this multi-lot order"

        if filled:
            previous_value = Decimal(str(order.raw.get("paper_fill_value", "0")))
            if order.filled_quantity and previous_value == 0:
                previous_value = Decimal(str(order.average_price)) * order.filled_quantity
            total_value = previous_value + fill_value
            order.filled_quantity += filled
            order.average_price = float(total_value / order.filled_quantity)
            order.raw["paper_fill_value"] = str(total_value)
            order.raw.setdefault("paper_fill_levels", []).extend(levels)
            order.raw["fill_time"] = self.now().astimezone(IST).isoformat(timespec="milliseconds")
        if note:
            order.raw["paper_fill_note"] = note
        else:
            order.raw.pop("paper_fill_note", None)
        if order.filled_quantity >= order.quantity:
            order.status = "COMPLETE"
        elif cancel_if_unfilled:
            order.status = "CANCELED"
        else:
            order.status = "OPEN"

    def _load(self) -> None:
        if not self.state_path.exists():
            return
        try:
            with self.state_path.open(encoding="utf-8") as handle:
                payload = json.load(handle)
            for row in payload.get("orders", []):
                order = OrderSnapshot(**row)
                self.orders[order.order_no] = order
            self.next_order_number = int(payload.get("next_order_number", len(self.orders) + 1))
        except (OSError, ValueError, TypeError) as exc:
            raise SafetyError(f"Cannot load paper-order state {self.state_path}: {exc}") from exc

    def _save(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "next_order_number": self.next_order_number,
            "capital": self.capital,
            "orders": [asdict(order) for order in self.orders.values()],
        }
        temporary = self.state_path.with_suffix(f".json.{os.getpid()}.tmp")
        with temporary.open("w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, ensure_ascii=False)
            handle.write("\n")
        os.replace(temporary, self.state_path)
        new_fills = [
            order for order in self.orders.values()
            if order.filled_quantity > self._reported_fills.get(order.order_no, 0)
        ]
        for order in sorted(new_fills, key=lambda item: str(item.raw.get("fill_time", ""))):
            contract = order.raw.get("contract") or {}
            lot_size = int(contract.get("lot_size") or 0)
            count = order.filled_quantity // lot_size if lot_size else 0
            lots = f"{count} lot{'s' if count != 1 else ''}, " if count else ""
            leg = str(contract.get("option_type") or "option")
            filled_at = str(order.raw.get("fill_time", ""))
            clock = filled_at[11:23] if len(filled_at) >= 23 else "time unknown"
            action = "BUY" if order.side == "B" else "SELL"
            price_text = f"{order.average_price:,.6f}".rstrip("0").rstrip(".")
            print(
                f"[PAPER TRADE {clock} IST] {action} {leg} {lots}"
                f"{order.filled_quantity} units {order.trading_symbol} "
                f"@ Rs {price_text} | order {order.order_no}",
                flush=True,
            )
            self._reported_fills[order.order_no] = order.filled_quantity
        self._try_refresh_trade_csv()

