"""Adapter around the companion Shoonya OAuth project."""

from __future__ import annotations

import importlib
import math
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

from dotenv import load_dotenv

from strategy import IST, INSTRUMENTS, OptionContract, OrderSnapshot, SafetyError


EXPIRY_FORMAT = "%d%b%y"


def _normalise_status(value: Any) -> str:
    return str(value or "UNKNOWN").strip().upper().replace(" ", "_")


def _int(value: Any, default: int = 0) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _float(value: Any, default: float = 0.0) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if math.isfinite(number) else default


class ShoonyaBroker:
    def __init__(self, client: Any, algo_id: str):
        self.client = client
        self.algo_id = algo_id
        self._last_quote_request = 0.0
        self._quote_interval_seconds = 0.6
        self._contract_cache: dict[tuple[str, str, int, str], OptionContract] = {}

    @classmethod
    def connect(
        cls,
        broker_project: Path | str,
        *,
        algo_id: str,
        headless: bool = False,
        manual_login: bool = False,
    ) -> "ShoonyaBroker":
        project = Path(broker_project).resolve()
        auth_file = project / "shoonya_auth.py"
        if not auth_file.is_file():
            raise SafetyError(f"Broker auth module not found: {auth_file}")
        load_dotenv(project / ".env", override=False)
        project_text = str(project)
        if project_text not in sys.path:
            sys.path.insert(0, project_text)
        auth_module = importlib.import_module("shoonya_auth")
        auth = auth_module.ShoonyaAuth(token_file=project / "shoonya_token.json")
        client = auth.login(headless=headless, manual_login=manual_login)
        if client is None:
            raise SafetyError("Shoonya login failed; no orders were sent")
        return cls(client, algo_id)

    def spot_quote(self, instrument: str) -> dict[str, Any]:
        spec = INSTRUMENTS[instrument]
        expected = OptionContract(
            exchange=spec["spot_exchange"],
            token=spec["spot_token"],
            trading_symbol="",
            option_type="",
            strike=0,
            expiry="",
            lot_size=1,
            tick_size=0.05,
        )
        return self._validated_quote(expected, f"{instrument} spot quote")

    def nearest_expiry(self, instrument: str, now: datetime) -> str:
        expiry_module = importlib.import_module("expiry_resolver")
        naive_ist = now.astimezone(IST).replace(tzinfo=None)
        expiries = expiry_module.discover_listed_expiries(
            self.client, instrument, now=naive_ist
        )
        if not expiries:
            raise SafetyError(f"No listed {instrument} option expiry was found")
        return expiries[0].strftime(EXPIRY_FORMAT).upper()

    def resolve_option(self, instrument: str, expiry: str, strike: int, option_type: str) -> OptionContract:
        cache_key = (instrument, expiry, int(strike), option_type)
        cached = self._contract_cache.get(cache_key)
        if cached is not None:
            return cached
        side_letter = "C" if option_type == "CE" else "P"
        expected = f"{instrument}{expiry}{side_letter}{strike}".upper()
        response = self.client.searchscrip(exchange="NFO", searchtext=expected)
        values = self._search_values(response, expected)
        exact = [value for value in values if str(value.get("tsym", "")).upper() == expected]
        if len(exact) != 1:
            exact = [
                value for value in values
                if str(value.get("optt", "")).upper() == option_type
                and abs(_float(value.get("strprc")) - strike) < 0.001
                and expiry in str(value.get("tsym", "")).upper()
            ]
        if len(exact) != 1:
            raise SafetyError(f"Could not resolve one exact contract for {expected}")
        contract = self._contract_from_search(exact[0], instrument, expiry, strike, option_type)
        self._contract_cache[cache_key] = contract
        return contract

    def preload_options(self, instrument: str, expiry: str, strikes: Iterable[int]) -> int:
        loaded = 0
        for strike in strikes:
            for option_type in ("CE", "PE"):
                try:
                    self.resolve_option(instrument, expiry, int(strike), option_type)
                except SafetyError:
                    continue
                loaded += 1
        return loaded

    def resolve_trading_symbol(self, symbol: str) -> OptionContract:
        response = self.client.searchscrip(exchange="NFO", searchtext=symbol)
        values = self._search_values(response, symbol)
        exact = [value for value in values if str(value.get("tsym", "")).upper() == symbol.upper()]
        if len(exact) != 1:
            raise SafetyError(f"Could not resolve exact trading symbol {symbol}")
        value = exact[0]
        option_type = str(value.get("optt", "")).upper()
        strike = _int(value.get("strprc"))
        match = re.match(r"^(NIFTY|BANKNIFTY)(\d{2}[A-Z]{3}\d{2})[CP]", symbol.upper())
        if not match:
            raise SafetyError(f"Unsupported recovery symbol: {symbol}")
        return self._contract_from_search(value, match.group(1), match.group(2), strike, option_type)

    def quote(self, contract: OptionContract) -> dict[str, Any]:
        return self._validated_quote(contract, f"quote for {contract.trading_symbol}")

    def _validated_quote(self, contract: OptionContract, description: str) -> dict[str, Any]:
        last_problem = "no response"
        for attempt in range(4):
            quote = self._raw_quote(contract.exchange, contract.token, description)
            problems = self._quote_problems(quote, contract)
            if not problems:
                return quote
            last_problem = "; ".join(problems)
            if attempt < 3:
                # Shoonya's OAuth GetQuotes endpoint can return the previous
                # NSE response on the first NFO request after a segment switch.
                # A deliberately slower repeat of the exact token resolves it.
                time.sleep(1.1)
        raise SafetyError(
            f"Shoonya returned a mismatched/invalid {description}: {last_problem}"
        )

    def _raw_quote(self, exchange: str, token: str, description: str) -> dict[str, Any]:
        elapsed = time.monotonic() - self._last_quote_request
        if elapsed < self._quote_interval_seconds:
            time.sleep(self._quote_interval_seconds - elapsed)
        response = self.client._post(
            f"GetQuotes?nonce={time.time_ns()}",
            {"uid": self.client.user_id, "exch": exchange, "token": str(token)},
        )
        self._last_quote_request = time.monotonic()
        return self._expect_mapping(response, description)

    def ensure_funds(self, required: float) -> None:
        response = self.client._post(
            "Limits", {"uid": self.client.user_id, "actid": self.client.account_id}
        )
        result = self._expect_mapping(response, "funds check")
        available = _float(result.get("cash")) - _float(result.get("marginused"))
        if available < required:
            raise SafetyError(
                f"Insufficient available funds: required about Rs {required:,.2f}, "
                f"available Rs {available:,.2f}"
            )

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
        if side not in {"B", "S"} or quantity <= 0:
            raise ValueError("Invalid order side or quantity")
        payload = {
            "uid": self.client.user_id,
            "actid": self.client.account_id,
            "exch": contract.exchange,
            "tsym": contract.trading_symbol,
            "qty": str(quantity),
            "dscqty": "0",
            "prc": self._price_text(price, contract.tick_size),
            "prd": product_type,
            "trantype": side,
            "prctyp": price_type,
            "ret": retention,
            "remarks": remark,
            "ordersource": "API",
            "algo_id": self.algo_id,
        }
        if trigger_price is not None:
            payload["trgprc"] = self._price_text(trigger_price, contract.tick_size)
        response = self.client._post("PlaceOrder", payload)
        if isinstance(response, dict) and response.get("stat") == "Ok" and response.get("norenordno"):
            return str(response["norenordno"])

        # A timeout is ambiguous. Reconcile by deterministic remark before ever
        # considering another send, preventing an accidental duplicate order.
        for _ in range(3):
            matches = [
                order for order in self.order_book()
                if order.remarks == remark
                and order.trading_symbol == contract.trading_symbol
                and order.side == side
                and order.quantity == quantity
            ]
            if len(matches) == 1:
                return matches[0].order_no
            time.sleep(0.4)
        detail = response.get("emsg", "unknown broker error") if isinstance(response, dict) else str(response)
        raise SafetyError(f"Order {remark} was not accepted: {detail}")

    def cancel_order(self, order_no: str) -> None:
        response = self.client._post(
            "CancelOrder",
            {"uid": self.client.user_id, "norenordno": order_no, "ordersource": "API"},
        )
        if isinstance(response, dict) and response.get("stat") == "Ok":
            return
        # Cancel can race a fill. The caller always reconciles OrderBook after this.
        detail = str((response or {}).get("emsg", "")) if isinstance(response, dict) else str(response)
        if any(word in detail.lower() for word in ("complete", "cancel", "not found")):
            return
        raise SafetyError(f"Cancel failed for {order_no}: {detail or 'unknown broker error'}")

    def order_book(self) -> list[OrderSnapshot]:
        response = self.client._post("OrderBook", {"uid": self.client.user_id})
        if isinstance(response, dict):
            message = str(response.get("emsg", ""))
            if "no data" in message.lower():
                return []
            raise SafetyError(f"Order book failed: {message or response}")
        if not isinstance(response, list):
            raise SafetyError("Order book returned an unexpected response")
        return [self._snapshot(row) for row in response if isinstance(row, dict)]

    def trade_book(self) -> list[dict[str, Any]]:
        """Return today's individual exchange fills without placing an order."""
        response = self.client._post(
            "TradeBook", {"uid": self.client.user_id, "actid": self.client.account_id}
        )
        if isinstance(response, dict):
            message = str(response.get("emsg", ""))
            if "no data" in message.lower() or "no trade" in message.lower():
                return []
            raise SafetyError(f"Trade Book failed: {message or response}")
        if not isinstance(response, list):
            raise SafetyError("Trade Book returned an unexpected response")
        if any(not isinstance(row, dict) or row.get("stat") == "Not_Ok" for row in response):
            raise SafetyError("Trade Book contains an invalid response row")
        return response

    def order_snapshots(self, order_nos: Iterable[str]) -> dict[str, OrderSnapshot]:
        wanted = set(order_nos)
        return {order.order_no: order for order in self.order_book() if order.order_no in wanted}

    def orders_by_remark_prefix(self, prefix: str) -> list[OrderSnapshot]:
        return [order for order in self.order_book() if order.remarks.startswith(prefix)]

    @staticmethod
    def _snapshot(row: dict[str, Any]) -> OrderSnapshot:
        return OrderSnapshot(
            order_no=str(row.get("norenordno", "")),
            status=_normalise_status(row.get("status")),
            quantity=_int(row.get("qty")),
            filled_quantity=_int(row.get("fillshares")),
            average_price=_float(row.get("avgprc")),
            trading_symbol=str(row.get("tsym", "")),
            side=str(row.get("trantype", "")).upper(),
            remarks=str(row.get("remarks", "")),
            raw=row,
        )

    @staticmethod
    def _contract_from_search(
        value: dict[str, Any], instrument: str, expiry: str, strike: int, option_type: str
    ) -> OptionContract:
        token = str(value.get("token", "")).strip()
        symbol = str(value.get("tsym", "")).strip()
        lot_size = _int(value.get("ls"))
        tick_size = _float(value.get("ti"))
        if not token or not symbol or lot_size <= 0 or tick_size <= 0:
            raise SafetyError(f"Contract metadata is incomplete for {symbol or instrument}")
        return OptionContract(
            exchange="NFO",
            token=token,
            trading_symbol=symbol,
            option_type=option_type,
            strike=strike,
            expiry=expiry,
            lot_size=lot_size,
            tick_size=tick_size,
        )

    @staticmethod
    def _search_values(response: Any, description: str) -> list[dict[str, Any]]:
        if not isinstance(response, dict) or response.get("stat") != "Ok":
            detail = response.get("emsg", "no response") if isinstance(response, dict) else str(response)
            raise SafetyError(f"Symbol search failed for {description}: {detail}")
        values = [value for value in response.get("values", []) if isinstance(value, dict)]
        if not values:
            raise SafetyError(f"Symbol search returned no contracts for {description}")
        return values

    @staticmethod
    def _expect_mapping(response: Any, description: str) -> dict[str, Any]:
        if not isinstance(response, dict) or response.get("stat") != "Ok":
            detail = response.get("emsg", "unexpected response") if isinstance(response, dict) else str(response)
            raise SafetyError(f"Shoonya {description} failed: {detail}")
        return response

    @staticmethod
    def _quote_problems(quote: dict[str, Any], contract: OptionContract) -> list[str]:
        problems = []
        received_exchange = str(quote.get("exch", "")).upper()
        received_token = str(quote.get("token", "")).strip()
        received_symbol = str(quote.get("tsym", "")).upper()
        if received_exchange and received_exchange != contract.exchange.upper():
            problems.append(f"exchange={received_exchange}")
        if received_token and received_token != contract.token:
            problems.append(f"token={received_token}")
        if contract.trading_symbol and received_symbol and received_symbol != contract.trading_symbol.upper():
            problems.append(f"symbol={received_symbol}")

        last_price = _float(quote.get("lp"))
        bid = _float(quote.get("bp1"))
        ask = _float(quote.get("sp1"))
        if bid > 0 and ask > 0 and bid > ask:
            problems.append(f"crossed book bid={bid} ask={ask}")
        if last_price > 0:
            gross_upper = max(last_price * 10, last_price + 1000)
            if bid > gross_upper:
                problems.append(f"bid={bid} is inconsistent with ltp={last_price}")
            if ask > gross_upper:
                problems.append(f"ask={ask} is inconsistent with ltp={last_price}")
        return problems

    @staticmethod
    def _price_text(price: float, tick_size: float) -> str:
        decimals = max(0, -int(math.floor(math.log10(tick_size)))) if tick_size < 1 else 0
        return f"{price:.{decimals}f}"

