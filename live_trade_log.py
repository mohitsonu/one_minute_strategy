"""Replayable daily CSVs of Shoonya strategy and account fills."""

from __future__ import annotations

import csv
import os
import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Iterable

from strategy import IST, OrderSnapshot


PREVIOUS_LIVE_TRADE_FIELDS = [
    "fill_no", "trade_date", "fill_time_ist", "time_status", "broker_fill_time_raw",
    "order_no", "fill_id", "fill_key", "action", "purpose", "order_source", "exchange", "leg",
    "trading_symbol", "lots", "quantity", "fill_price", "gross_value", "remark",
]
LIVE_TRADE_FIELDS = [
    "fill_no", "trade_date", "fill_time_ist", "time_status", "broker_fill_time_raw",
    "order_no", "fill_id", "fill_key", "action", "purpose", "order_source", "exchange", "leg",
    "trading_symbol", "lots", "quantity", "fill_price", "buy_price", "sell_price",
    "gross_value", "remark",
]


def _positive_decimal(value: Any, field: str) -> Decimal:
    try:
        number = Decimal(str(value))
    except (ValueError, TypeError, InvalidOperation) as exc:
        raise ValueError(f"Trade Book has an invalid {field}: {value!r}") from exc
    if not number.is_finite() or number <= 0:
        raise ValueError(f"Trade Book has an invalid {field}: {value!r}")
    return number


def _positive_int(value: Any, field: str) -> int:
    number = _positive_decimal(value, field)
    if number != int(number):
        raise ValueError(f"Trade Book has an invalid {field}: {value!r}")
    return int(number)


def _price_text(value: Decimal) -> str:
    result = format(value, "f")
    if "." not in result:
        return result + ".00"
    return result + "0" if len(result.rsplit(".", 1)[1]) == 1 else result


def _fill_time(raw: str, trading_date: date) -> datetime | None:
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        parsed = None
    if parsed is None:
        for pattern in ("%H:%M:%S %d-%m-%Y", "%d-%m-%Y %H:%M:%S"):
            try:
                parsed = datetime.strptime(raw, pattern)
                break
            except ValueError:
                continue
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=IST)
    parsed = parsed.astimezone(IST)
    return parsed if parsed.date() == trading_date and parsed.year >= 2000 else None


def _purpose(remark: str, prefix: str, side: str) -> str:
    suffix = remark[len(prefix):]
    if side == "B" and re.fullmatch(r"(?:CE|PE)E", suffix):
        return "initial_buy"
    if side == "B" and re.fullmatch(r"(?:CE|PE)A\d+", suffix):
        return "addition"
    if re.fullmatch(r"RC\d+", suffix):
        return "recovery"
    if side == "S" and re.fullmatch(r"(?:CE|PE)T\d+", suffix):
        return "time_exit"
    return "buy" if side == "B" else "sell"


def live_trade_rows(
    trades: Iterable[dict[str, Any]],
    orders: Iterable[OrderSnapshot],
    trading_date: date,
    prefix: str | None,
) -> list[dict[str, str]]:
    """Sort broker fills; a prefix selects only this strategy's orders."""
    order_map = {order.order_no: order for order in orders}
    selected: list[tuple[datetime | None, int, dict[str, str]]] = []
    seen_keys: set[str] = set()
    missing_id_counts: dict[str, int] = {}
    for index, trade in enumerate(trades):
        order_no = str(trade.get("norenordno") or "").strip()
        order = order_map.get(order_no)
        remark = str(trade.get("remarks") or (order.remarks if order else "")).strip()
        if prefix is not None and not remark.startswith(prefix):
            continue
        if not order_no:
            raise ValueError("A Trade Book fill has no order number")
        fill_id = str(trade.get("flid") or "").strip()
        symbol = str(trade.get("tsym") or (order.trading_symbol if order else "")).strip()
        side = str(trade.get("trantype") or (order.side if order else "")).upper().strip()
        if not symbol or side not in {"B", "S"}:
            raise ValueError(f"Trade Book fill {order_no} has no valid symbol or side")
        quantity = _positive_int(trade.get("flqty"), "fill quantity")
        price = _positive_decimal(trade.get("flprc"), "fill price")
        raw_time = str(trade.get("fltm") or "").strip()
        filled_at = _fill_time(raw_time, trading_date)
        lot_size = trade.get("ls") or (order.raw.get("ls") if order else None)
        try:
            lots = _positive_int(lot_size, "lot size")
        except ValueError:
            lots = 0
        key_time = filled_at.isoformat() if filled_at else raw_time
        fill_key_base = (
            f"{order_no}:{fill_id}" if fill_id else
            f"{order_no}:{key_time}:{quantity}:{_price_text(price)}"
        )
        if fill_id:
            fill_key = fill_key_base
        else:
            occurrence = missing_id_counts.get(fill_key_base, 0) + 1
            missing_id_counts[fill_key_base] = occurrence
            fill_key = f"{fill_key_base}:{occurrence}"
        if fill_key in seen_keys:
            raise ValueError(f"Trade Book repeated fill identifier {fill_key}")
        seen_keys.add(fill_key)
        option_match = re.search(r"([CP])\d+$", symbol.upper())
        leg = ("CE" if option_match.group(1) == "C" else "PE") if option_match else ""
        selected.append((filled_at, index, {
            "fill_no": "",
            "trade_date": trading_date.isoformat(),
            "fill_time_ist": filled_at.isoformat(timespec="milliseconds") if filled_at else "",
            "time_status": "broker_time" if filled_at else "unverified",
            "broker_fill_time_raw": raw_time,
            "order_no": order_no,
            "fill_id": fill_id,
            "fill_key": fill_key,
            "action": "BUY" if side == "B" else "SELL",
            "purpose": _purpose(remark, prefix, side) if prefix is not None else "account_fill",
            "order_source": str(trade.get("ordersource") or (order.raw.get("ordersource") if order else "") or ""),
            "exchange": str(trade.get("exch") or (order.raw.get("exch") if order else "") or ""),
            "leg": leg,
            "trading_symbol": symbol,
            "lots": str(quantity // lots) if lots and quantity % lots == 0 else "",
            "quantity": str(quantity),
            "fill_price": _price_text(price),
            "buy_price": _price_text(price) if side == "B" else "",
            "sell_price": _price_text(price) if side == "S" else "",
            "gross_value": str((price * quantity).quantize(Decimal("0.01"))),
            "remark": remark,
        }))
    selected.sort(key=lambda item: (
        item[0] is None,
        item[0] or datetime.max.replace(tzinfo=IST),
        item[1],
    ))
    rows = [row for _, _, row in selected]
    for fill_no, row in enumerate(rows, start=1):
        row["fill_no"] = str(fill_no)
    return rows


def write_live_trade_csv(
    trades: Iterable[dict[str, Any]],
    orders: Iterable[OrderSnapshot],
    directory: Path,
    trading_date: date,
    prefix: str | None,
) -> tuple[Path, int, int]:
    """Atomically rebuild from the broker's full day Trade Book."""
    order_list = list(orders)
    rows = live_trade_rows(trades, order_list, trading_date, prefix)
    recorded_by_order: dict[str, int] = {}
    for row in rows:
        order_no = row["order_no"]
        recorded_by_order[order_no] = recorded_by_order.get(order_no, 0) + int(row["quantity"])
    for order in order_list:
        included = prefix is None or order.remarks.startswith(prefix)
        if included and order.filled_quantity > recorded_by_order.get(order.order_no, 0):
            raise ValueError(
                f"Shoonya Trade Book is missing fills for order {order.order_no}: "
                f"Order Book reports {order.filled_quantity} units, "
                f"Trade Book reports {recorded_by_order.get(order.order_no, 0)}"
            )
    filename = "trades" if prefix is not None else "account-trades"
    path = directory / f"{filename}-{trading_date.isoformat()}.csv"
    if path.exists() and path.stat().st_size:
        with path.open(newline="", encoding="utf-8-sig") as handle:
            reader = csv.DictReader(handle)
            existing_fields = list(reader.fieldnames or [])
            if existing_fields not in (LIVE_TRADE_FIELDS, PREVIOUS_LIVE_TRADE_FIELDS):
                raise ValueError(f"Refusing to overwrite an unrecognized live CSV: {path}")
            old_keys = {row["fill_key"] for row in reader}
        new_keys = {row["fill_key"] for row in rows}
        if old_keys - new_keys:
            raise ValueError(
                f"Shoonya Trade Book omitted {len(old_keys - new_keys)} previously saved fill(s); "
                f"keeping {path} unchanged"
            )
    if not rows:
        return path, 0, 0
    directory.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(f".csv.{os.getpid()}.tmp")
    try:
        with temporary.open("w", newline="", encoding="utf-8-sig") as handle:
            writer = csv.DictWriter(handle, fieldnames=LIVE_TRADE_FIELDS)
            writer.writeheader()
            writer.writerows(rows)
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()
    unknown_times = sum(row["time_status"] == "unverified" for row in rows)
    return path, len(rows), unknown_times


def refresh_live_trade_csv(
    broker: Any, directory: Path, trading_date: date, prefix: str | None
) -> tuple[Path, int, int]:
    """Read Shoonya's Order Book and Trade Book; never place an order."""
    orders = broker.order_book()
    trades = broker.trade_book()
    return write_live_trade_csv(trades, orders, directory, trading_date, prefix)
