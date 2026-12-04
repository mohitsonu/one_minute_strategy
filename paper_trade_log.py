"""Chronological, replayable CSV of simulated paper order fills."""

from __future__ import annotations

import csv
import json
import os
import re
import shutil
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Iterable

from strategy import IST, OrderSnapshot


PREVIOUS_TRADE_FIELDS = [
    "fill_no", "trade_date", "fill_time_ist", "session_id", "order_no",
    "action", "purpose", "leg", "trading_symbol", "lots", "quantity",
    "fill_price", "gross_value", "open_quantity_after",
    "gross_realized_pnl_this_fill", "gross_realized_pnl_session", "remark",
]
TRADE_FIELDS = [
    "fill_no", "trade_date", "fill_time_ist", "session_id", "order_no",
    "action", "purpose", "leg", "trading_symbol", "lots", "quantity",
    "fill_price", "buy_price", "sell_price", "average_buy_price_for_sell",
    "gross_value", "open_quantity_after", "gross_realized_pnl_this_fill",
    "gross_realized_pnl_session", "remark",
]
_SESSION_RE = re.compile(r"^(PT\d{12}|O915\d{6})")
_CENTS = Decimal("0.01")


def _money(value: Decimal) -> str:
    return str(value.quantize(_CENTS))


def _fill_price(value: Decimal) -> str:
    result = format(value.quantize(Decimal("0.000001")), "f").rstrip("0").rstrip(".")
    if "." not in result:
        return result + ".00"
    return result + "0" if len(result.rsplit(".", 1)[1]) == 1 else result


def _purpose(remark: str, session_id: str, side: str) -> str:
    suffix = remark[len(session_id):] if remark.startswith(session_id) else remark
    if re.fullmatch(r"(?:CE|PE)E", suffix) and side == "B":
        return "initial_buy"
    if re.fullmatch(r"(?:CE|PE)A\d+", suffix) and side == "B":
        return "addition"
    if re.fullmatch(r"RC\d+", suffix):
        return "recovery"
    if re.fullmatch(r"(?:CE|PE)T\d+", suffix) and side == "S":
        return "time_exit"
    if re.fullmatch(r"(?:CE|PE)S", suffix) and side == "S":
        return "protective_stop"
    return "buy" if side == "B" else "sell"


def paper_trade_rows(orders: Iterable[OrderSnapshot], trade_date: date) -> list[dict[str, str]]:
    """Return every fill, ordered by IST time or old order number if time is absent."""
    fills: list[tuple[datetime | None, int, OrderSnapshot]] = []
    for order in orders:
        if order.filled_quantity <= 0 or order.average_price <= 0:
            continue
        raw_time = str(order.raw.get("fill_time", ""))
        try:
            filled_at = datetime.fromisoformat(raw_time)
        except ValueError:
            filled_at = None
        if filled_at is not None:
            if filled_at.tzinfo is None:
                filled_at = filled_at.replace(tzinfo=IST)
            filled_at = filled_at.astimezone(IST)
            if filled_at.date() != trade_date:
                continue
        order_match = re.search(r"\d+$", order.order_no)
        numeric_order = int(order_match.group()) if order_match else 0
        fills.append((filled_at, numeric_order, order))
    if any(filled_at is None for filled_at, _, _ in fills):
        # Old paper records may lack a fill timestamp. Keep every fill and use
        # order creation order as the best available sequence for that day.
        fills.sort(key=lambda item: item[1])
    else:
        fills.sort(key=lambda item: (item[0], item[1]))

    positions: dict[tuple[str, str], tuple[int, Decimal]] = {}
    session_pnl: dict[str, Decimal] = {}
    rows: list[dict[str, str]] = []
    for fill_no, (filled_at, _, order) in enumerate(fills, start=1):
        remark = order.remarks
        match = _SESSION_RE.match(remark)
        session_id = match.group(1) if match else trade_date.isoformat()
        contract = order.raw.get("contract") or {}
        leg = str(contract.get("option_type") or "")
        if not leg:
            option_match = re.search(r"([CP])\d+$", order.trading_symbol)
            leg = ("CE" if option_match.group(1) == "C" else "PE") if option_match else ""
        lot_size = int(contract.get("lot_size") or 0)
        quantity = int(order.filled_quantity)
        try:
            exact_value = order.raw.get("paper_fill_value")
            value = (
                Decimal(str(exact_value)) if exact_value is not None
                else Decimal(str(order.average_price)) * quantity
            )
        except InvalidOperation as exc:
            raise ValueError(f"Invalid saved fill value on {order.order_no}") from exc
        price = value / quantity
        key = (session_id, order.trading_symbol)
        open_qty, open_cost = positions.get(key, (0, Decimal("0")))
        realized = Decimal("0")
        average_buy_price_for_sell: Decimal | None = None
        if order.side == "B":
            open_qty += quantity
            open_cost += value
        elif order.side == "S":
            matched = min(quantity, max(open_qty, 0))
            average_cost = open_cost / open_qty if open_qty > 0 else Decimal("0")
            if matched:
                average_buy_price_for_sell = average_cost
            realized = (price - average_cost) * matched
            open_qty -= quantity
            open_cost -= average_cost * matched
            if open_qty <= 0:
                open_cost = Decimal("0")
        else:
            raise ValueError(f"Unknown side on paper fill {order.order_no}: {order.side}")
        positions[key] = (open_qty, open_cost)
        session_pnl[session_id] = session_pnl.get(session_id, Decimal("0")) + realized
        rows.append({
            "fill_no": str(fill_no),
            "trade_date": trade_date.isoformat(),
            "fill_time_ist": filled_at.isoformat(timespec="milliseconds") if filled_at else "",
            "session_id": session_id,
            "order_no": order.order_no,
            "action": "BUY" if order.side == "B" else "SELL",
            "purpose": _purpose(remark, session_id, order.side),
            "leg": leg,
            "trading_symbol": order.trading_symbol,
            "lots": str(quantity // lot_size) if lot_size and quantity % lot_size == 0 else "",
            "quantity": str(quantity),
            "fill_price": _fill_price(price),
            "buy_price": _fill_price(price) if order.side == "B" else "",
            "sell_price": _fill_price(price) if order.side == "S" else "",
            "average_buy_price_for_sell": (
                _fill_price(average_buy_price_for_sell)
                if average_buy_price_for_sell is not None else ""
            ),
            "gross_value": _money(value),
            "open_quantity_after": str(open_qty),
            "gross_realized_pnl_this_fill": _money(realized),
            "gross_realized_pnl_session": _money(session_pnl[session_id]),
            "remark": remark,
        })
    return rows


def write_paper_trade_csv(
    orders: Iterable[OrderSnapshot], directory: Path, trade_date: date
) -> tuple[Path, int]:
    """Rebuild today's CSV from the saved orders so restarts cannot duplicate rows."""
    rows = paper_trade_rows(orders, trade_date)
    path = directory / f"trades-{trade_date.isoformat()}.csv"
    if not rows:
        return path, 0
    directory.mkdir(parents=True, exist_ok=True)
    if path.exists() and path.stat().st_size:
        with path.open(newline="", encoding="utf-8-sig") as handle:
            first_header = next(csv.reader(handle), [])
        if first_header != TRADE_FIELDS:
            if first_header == PREVIOUS_TRADE_FIELDS:
                # This is our previous fill-ledger schema. The durable paper
                # order JSON is authoritative, so it is safe to rebuild it.
                pass
            elif first_header[:3] != ["session_id", "mode", "trade_date"]:
                raise ValueError(f"Refusing to overwrite an unrecognized trade CSV: {path}")
            else:
                old_summary = directory / f"leg-summary-{trade_date.isoformat()}.csv"
                if not old_summary.exists():
                    shutil.copy2(path, old_summary)
    temporary = path.with_suffix(f".csv.{os.getpid()}.tmp")
    try:
        with temporary.open("w", newline="", encoding="utf-8-sig") as handle:
            writer = csv.DictWriter(handle, fieldnames=TRADE_FIELDS)
            writer.writeheader()
            writer.writerows(rows)
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()
    return path, len(rows)


def reconcile_saved_paper_csvs(
    directory: Path, through_date: date
) -> tuple[list[tuple[Path, int]], list[str]]:
    """Repair current and later-schema prior days without changing old summaries."""
    repaired: list[tuple[Path, int]] = []
    errors: list[str] = []
    for state_path in sorted(directory.glob("paper-orders-*.json")):
        match = re.fullmatch(r"paper-orders-(\d{4}-\d{2}-\d{2})\.json", state_path.name)
        if not match:
            continue
        try:
            day = date.fromisoformat(match.group(1))
        except ValueError as exc:
            errors.append(f"{state_path.name}: {exc}")
            continue
        if day > through_date:
            continue
        csv_path = directory / f"trades-{day.isoformat()}.csv"
        try:
            old_csv_has_data = csv_path.exists() and csv_path.stat().st_size > 0
        except OSError as exc:
            errors.append(f"{csv_path.name}: {exc}")
            continue
        if day < through_date and old_csv_has_data:
            try:
                with csv_path.open(newline="", encoding="utf-8-sig") as handle:
                    header = next(csv.reader(handle), [])
            except OSError as exc:
                errors.append(f"{csv_path.name}: {exc}")
                continue
            if header[:3] == ["session_id", "mode", "trade_date"]:
                # Historical files in the former per-leg format remain intact.
                continue
        try:
            with state_path.open(encoding="utf-8") as handle:
                payload = json.load(handle)
            orders = [OrderSnapshot(**row) for row in payload.get("orders", [])]
            path, count = write_paper_trade_csv(orders, directory, day)
        except (OSError, ValueError, TypeError, KeyError) as exc:
            errors.append(f"{state_path.name}: {exc}")
            continue
        if count:
            repaired.append((path, count))
    return repaired, errors
