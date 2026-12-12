"""Small authenticated client for Electrum's JSON-RPC interface."""

from __future__ import annotations

import asyncio
import itertools
import ipaddress
import os
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import urlsplit

import aiohttp


class ElectrumError(RuntimeError):
    """An Electrum RPC failure with a safe, user-independent message."""


class ElectrumRPC:
    def __init__(
        self,
        url: str,
        username: str,
        password: str,
        *,
        timeout_seconds: float = 10,
        allow_insecure_private_network: bool = False,
    ) -> None:
        candidate = url.strip()
        parsed = urlsplit(candidate)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("ELECTRUM_RPC_URL must be an HTTP(S) URL without embedded credentials or query values.")
        if not username.strip() or not password:
            raise ValueError("ELECTRUM_RPC_USERNAME and ELECTRUM_RPC_PASSWORD are required when Electrum RPC is enabled.")
        try:
            parsed.port
        except ValueError as exc:
            raise ValueError("ELECTRUM_RPC_URL has an invalid port.") from exc
        if not 1 <= timeout_seconds <= 60:
            raise ValueError("Electrum RPC timeout must be between 1 and 60 seconds.")
        if parsed.scheme == "http" and not (allow_insecure_private_network or _is_loopback(parsed.hostname)):
            raise ValueError(
                "Electrum RPC over HTTP is allowed only on localhost. For a private Render network, explicitly set "
                "ELECTRUM_RPC_ALLOW_INSECURE=true; never expose this endpoint publicly."
            )

        self.url = candidate.rstrip("/")
        self.username = username.strip()
        self.password = password
        self.timeout = aiohttp.ClientTimeout(total=timeout_seconds)
        self._request_ids = itertools.count(1)

    @classmethod
    def from_env(cls) -> "ElectrumRPC | None":
        url = os.getenv("ELECTRUM_RPC_URL", "").strip()
        username = os.getenv("ELECTRUM_RPC_USERNAME", "").strip()
        password = os.getenv("ELECTRUM_RPC_PASSWORD", "")
        if not url and not username and not password:
            return None
        return cls(
            url,
            username,
            password,
            timeout_seconds=float(os.getenv("ELECTRUM_RPC_TIMEOUT_SECONDS", "10")),
            allow_insecure_private_network=os.getenv("ELECTRUM_RPC_ALLOW_INSECURE", "false").strip().lower()
            in {"1", "true", "yes"},
        )

    async def call(self, method: str, params: list[Any] | dict[str, Any] | None = None) -> Any:
        request_id = next(self._request_ids)
        payload = {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": method,
            "params": [] if params is None else params,
        }
        auth_header = aiohttp.encode_basic_auth(self.username, self.password)
        headers = {"Authorization": auth_header, "Content-Type": "application/json"}
        try:
            async with aiohttp.ClientSession(timeout=self.timeout) as session:
                async with session.post(self.url, json=payload, headers=headers) as response:
                    if response.status != 200:
                        raise ElectrumError(f"Electrum RPC returned HTTP {response.status} for {method}.")
                    try:
                        body = await response.json(content_type=None)
                    except (aiohttp.ContentTypeError, ValueError) as exc:
                        raise ElectrumError(f"Electrum RPC returned invalid JSON for {method}.") from exc
        except ElectrumError:
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            raise ElectrumError(f"Could not reach the configured Electrum RPC endpoint for {method}.") from exc

        if not isinstance(body, dict):
            raise ElectrumError(f"Electrum RPC returned an invalid response for {method}.")
        if body.get("error"):
            # Do not log or surface arbitrary remote error strings, which may contain
            # wallet labels or server details.
            raise ElectrumError(f"Electrum RPC rejected {method}.")
        if body.get("id") not in (None, request_id):
            raise ElectrumError(f"Electrum RPC returned a mismatched response for {method}.")
        if "result" not in body:
            raise ElectrumError(f"Electrum RPC omitted the result for {method}.")
        return body["result"]

    async def add_request(self, amount_btc: str, memo: str, expiration_seconds: int) -> dict[str, Any]:
        if not 0 <= expiration_seconds <= 365 * 24 * 60 * 60:
            raise ValueError("Electrum request expiration must be between 0 and 365 days.")
        try:
            amount = Decimal(amount_btc)
        except InvalidOperation as exc:
            raise ValueError("Payment amount is not a valid Bitcoin decimal.") from exc
        if not amount.is_finite() or amount <= 0 or amount > Decimal("21000000") or amount.as_tuple().exponent < -8:
            raise ValueError("Payment amount must be between 0 and 21,000,000 BTC with at most 8 decimal places.")
        expected_sats = int(amount * Decimal(100_000_000))
        result = await self.call(
            "add_request",
            {"amount": format(amount, "f"), "memo": memo[:120], "expiration": expiration_seconds},
        )
        if not isinstance(result, dict):
            raise ElectrumError("Electrum did not return a payment request.")
        request_id = result.get("request_id") or result.get("id")
        address = result.get("address")
        if not isinstance(request_id, str) or not request_id or len(request_id) > 160:
            raise ElectrumError("Electrum returned an invalid payment request ID.")
        if not isinstance(address, str):
            raise ElectrumError("Electrum returned an invalid payment address.")
        returned_amount = result.get("amount_sat", result.get("amount"))
        if returned_amount is not None:
            try:
                if int(returned_amount) != expected_sats:
                    raise ElectrumError("Electrum returned a payment amount that does not match the selected plan.")
            except (TypeError, ValueError) as exc:
                raise ElectrumError("Electrum returned an invalid payment amount.") from exc
        return {"request_id": request_id, "address": address, "amount_sat": expected_sats}

    async def list_requests(self) -> list[dict[str, Any]]:
        result = await self.call("list_requests", [])
        if not isinstance(result, list) or any(not isinstance(item, dict) for item in result):
            raise ElectrumError("Electrum returned an invalid payment request list.")
        return result


def _is_loopback(hostname: str) -> bool:
    host = hostname.strip("[]").lower()
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False
