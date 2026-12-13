"""Watch-only BIP84 address derivation and Bitcoin payment monitoring."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import os
from typing import Any, Iterable
from urllib.parse import quote

import aiohttp

_BASE58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_BECH32_ALPHABET = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"
_BECH32_GENERATORS = (0x3B6A57B2, 0x26508E6D, 0x1EA119FA, 0x3D4233DD, 0x2A1462B3)
_ZPUB_VERSION = bytes.fromhex("04b24746")
_SECP256K1_P = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEFFFFFC2F
_SECP256K1_N = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141
_SECP256K1_G = (
    0x79BE667EF9DCBBAC55A06295CE870B07029BFCDB2DCE28D959F2815B16F81798,
    0x483ADA7726A3C4655DA4FBFC0E1108A8FD17B448A68554199C47D08FFB10D4B8,
)
_API_BASES = (
    "https://mempool.space/api",
    "https://blockstream.info/api",
)


class ElectrumError(RuntimeError):
    """A safe error message from address derivation or payment monitoring."""


def _base58check_decode(value: str) -> bytes:
    if not value or any(char not in _BASE58_ALPHABET for char in value):
        raise ValueError("ELECTRUM_ZPUB is not a valid Base58 extended public key.")
    number = 0
    for char in value:
        number = number * 58 + _BASE58_ALPHABET.index(char)
    raw = number.to_bytes((number.bit_length() + 7) // 8, "big") if number else b""
    raw = b"\x00" * (len(value) - len(value.lstrip("1"))) + raw
    if len(raw) != 82:
        raise ValueError("ELECTRUM_ZPUB must be a 78-byte extended key with a 4-byte checksum.")
    payload, checksum = raw[:-4], raw[-4:]
    expected = hashlib.sha256(hashlib.sha256(payload).digest()).digest()[:4]
    if not hmac.compare_digest(checksum, expected):
        raise ValueError("ELECTRUM_ZPUB has an invalid Base58Check checksum.")
    return payload


def _decode_compressed_point(data: bytes) -> tuple[int, int]:
    if len(data) != 33 or data[0] not in (2, 3):
        raise ValueError("ELECTRUM_ZPUB does not contain a compressed secp256k1 public key.")
    x = int.from_bytes(data[1:], "big")
    if x >= _SECP256K1_P:
        raise ValueError("ELECTRUM_ZPUB contains an invalid secp256k1 public key.")
    y_squared = (pow(x, 3, _SECP256K1_P) + 7) % _SECP256K1_P
    y = pow(y_squared, (_SECP256K1_P + 1) // 4, _SECP256K1_P)
    if pow(y, 2, _SECP256K1_P) != y_squared:
        raise ValueError("ELECTRUM_ZPUB contains an invalid secp256k1 public key.")
    if (y & 1) != (data[0] & 1):
        y = _SECP256K1_P - y
    return x, y


def _encode_compressed_point(point: tuple[int, int]) -> bytes:
    x, y = point
    return bytes((2 | (y & 1),)) + x.to_bytes(32, "big")


def _point_add(
    left: tuple[int, int] | None,
    right: tuple[int, int] | None,
) -> tuple[int, int] | None:
    if left is None:
        return right
    if right is None:
        return left
    x1, y1 = left
    x2, y2 = right
    if x1 == x2 and (y1 + y2) % _SECP256K1_P == 0:
        return None
    if left == right:
        slope = (3 * x1 * x1) * pow(2 * y1, -1, _SECP256K1_P)
    else:
        slope = (y2 - y1) * pow((x2 - x1) % _SECP256K1_P, -1, _SECP256K1_P)
    slope %= _SECP256K1_P
    x3 = (slope * slope - x1 - x2) % _SECP256K1_P
    y3 = (slope * (x1 - x3) - y1) % _SECP256K1_P
    return x3, y3


def _point_multiply(scalar: int, point: tuple[int, int]) -> tuple[int, int] | None:
    if scalar < 0 or scalar >= _SECP256K1_N:
        raise ValueError("BIP32 child derivation produced an invalid scalar.")
    result: tuple[int, int] | None = None
    addend: tuple[int, int] | None = point
    while scalar:
        if scalar & 1:
            result = _point_add(result, addend)
        addend = _point_add(addend, addend)
        scalar >>= 1
    return result


def _derive_public_child(
    public_key: bytes,
    chain_code: bytes,
    child_index: int,
) -> tuple[bytes, bytes]:
    if not 0 <= child_index < 0x80000000:
        raise ValueError("BIP84 receiving address indexes must be non-hardened.")
    digest = hmac.new(chain_code, public_key + child_index.to_bytes(4, "big"), hashlib.sha512).digest()
    tweak = int.from_bytes(digest[:32], "big")
    if tweak >= _SECP256K1_N:
        raise ValueError("BIP32 public child derivation failed; try the next address index.")
    child_point = _point_add(_point_multiply(tweak, _SECP256K1_G), _decode_compressed_point(public_key))
    if child_point is None:
        raise ValueError("BIP32 public child derivation failed; try the next address index.")
    return _encode_compressed_point(child_point), digest[32:]


def _convert_bits(data: Iterable[int], from_bits: int, to_bits: int, *, pad: bool) -> list[int]:
    accumulator = 0
    bit_count = 0
    result: list[int] = []
    max_value = (1 << to_bits) - 1
    for value in data:
        if value < 0 or value >> from_bits:
            raise ValueError("Invalid witness program while encoding a Bitcoin address.")
        accumulator = (accumulator << from_bits) | value
        bit_count += from_bits
        while bit_count >= to_bits:
            bit_count -= to_bits
            result.append((accumulator >> bit_count) & max_value)
    if pad:
        if bit_count:
            result.append((accumulator << (to_bits - bit_count)) & max_value)
    elif bit_count >= from_bits or ((accumulator << (to_bits - bit_count)) & max_value):
        raise ValueError("Invalid bit conversion while encoding a Bitcoin address.")
    return result


def _bech32_polymod(values: Iterable[int]) -> int:
    checksum = 1
    for value in values:
        top = checksum >> 25
        checksum = ((checksum & 0x1FFFFFF) << 5) ^ value
        for index, generator in enumerate(_BECH32_GENERATORS):
            if (top >> index) & 1:
                checksum ^= generator
    return checksum


def _bech32_encode(hrp: str, data: list[int]) -> str:
    if not hrp or any(ord(char) < 33 or ord(char) > 126 for char in hrp):
        raise ValueError("Invalid Bech32 human-readable prefix.")
    if hrp.lower() != hrp and hrp.upper() != hrp:
        raise ValueError("Bech32 human-readable prefix cannot mix letter case.")
    if any(value < 0 or value > 31 for value in data):
        raise ValueError("Invalid Bech32 data value.")
    hrp = hrp.lower()
    hrp_exp = [ord(char) >> 5 for char in hrp] + [0] + [ord(char) & 31 for char in hrp]
    ret = list(data)
    polymod = _bech32_polymod(hrp_exp + ret + [0] * 6) ^ 1
    checksum = [(polymod >> (5 * (5 - index))) & 31 for index in range(6)]
    return hrp + "1" + "".join(_BECH32_ALPHABET[value] for value in ret + checksum)


def _p2wpkh_address(compressed_public_key: bytes) -> str:
    witness_program = hashlib.new("ripemd160", hashlib.sha256(compressed_public_key).digest()).digest()
    data = [0] + _convert_bits(witness_program, 8, 5, pad=True)
    return _bech32_encode("bc", data)


class ElectrumRPC:
    """Derive BIP84 receiving addresses from a zpub and verify them via public APIs."""

    def __init__(self, zpub: str, *, timeout_seconds: float = 12) -> None:
        self.zpub = zpub.strip()
        self.public_key, self.chain_code = self._parse_zpub(self.zpub)
        if not 1 <= timeout_seconds <= 60:
            raise ValueError("Electrum monitor timeout must be between 1 and 60 seconds.")
        self.timeout = aiohttp.ClientTimeout(total=timeout_seconds)

    @staticmethod
    def _parse_zpub(zpub: str) -> tuple[bytes, bytes]:
        payload = _base58check_decode(zpub)
        if payload[:4] != _ZPUB_VERSION:
            raise ValueError("ELECTRUM_ZPUB must be a mainnet BIP84 zpub (version 0x04b24746).")
        depth = payload[4]
        child_number = int.from_bytes(payload[9:13], "big")
        if depth not in (0, 3) or (depth == 3 and child_number != 0x80000000):
            raise ValueError(
                "ELECTRUM_ZPUB must be a depth-0 Electrum master key or the BIP84 account key at m/84'/0'/0'."
            )
        public_key = payload[45:78]
        _decode_compressed_point(public_key)
        return public_key, payload[13:45]

    @classmethod
    def from_env(cls) -> "ElectrumRPC | None":
        zpub = os.getenv("ELECTRUM_ZPUB", "").strip()
        if not zpub:
            return None
        watcher = cls(zpub, timeout_seconds=float(os.getenv("RA_AFK_API_TIMEOUT_SECONDS", "12")))
        # Fail at startup for a malformed key or a non-derivable account key.
        watcher.derive_address(0)
        return watcher

    def derive_address(self, address_index: int) -> str:
        if not 0 <= address_index < 0x80000000:
            raise ValueError("AFK address index is out of range.")
        branch_key, branch_chain = _derive_public_child(self.public_key, self.chain_code, 0)
        receiving_key, _ = _derive_public_child(branch_key, branch_chain, address_index)
        return _p2wpkh_address(receiving_key)

    async def _get_json(self, session: aiohttp.ClientSession, url: str) -> Any:
        try:
            async with session.get(url) as response:
                if response.status != 200:
                    raise ElectrumError(f"Bitcoin API returned HTTP {response.status}.")
                if url.endswith("/blocks/tip/height"):
                    try:
                        return int((await response.text()).strip())
                    except (TypeError, ValueError) as exc:
                        raise ElectrumError("Bitcoin API returned an invalid tip height.") from exc
                try:
                    return await response.json(content_type=None)
                except (aiohttp.ContentTypeError, ValueError) as exc:
                    raise ElectrumError("Bitcoin API returned invalid JSON.") from exc
        except ElectrumError:
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            raise ElectrumError("Could not reach the Bitcoin payment API.") from exc

    async def check_orders(self, active_orders: Iterable[dict[str, Any]]) -> dict[str, dict[str, Any]]:
        """Return verified payment totals and confirmation counts, keyed by order ID."""
        orders = list(active_orders)
        if not orders:
            return {}
        semaphore = asyncio.Semaphore(5)
        async with aiohttp.ClientSession(timeout=self.timeout) as session:
            async def check_one(order: dict[str, Any]) -> tuple[str, dict[str, Any]]:
                order_id = str(order.get("order_id", ""))
                address_index = order.get("address_index")
                try:
                    expected_index = int(address_index)
                    expected_address = self.derive_address(expected_index)
                    address = str(order.get("address", ""))
                    expected_satoshis = int(order.get("amount_sat", 0))
                    if address != expected_address or expected_satoshis <= 0:
                        raise ValueError("Order address or amount does not match the derived payment request.")
                except (TypeError, ValueError) as exc:
                    return order_id, {
                        "error": str(exc),
                        "invalid_order": True,
                        "received_sat": 0,
                        "confirmed_sat": 0,
                        "confirmations": 0,
                    }

                async with semaphore:
                    for api_base in _API_BASES:
                        try:
                            tip = await self._get_json(session, f"{api_base}/blocks/tip/height")
                            transactions = await self._get_json(
                                session,
                                f"{api_base}/address/{quote(address, safe='')}/txs",
                            )
                            if not isinstance(tip, int) or tip < 0 or not isinstance(transactions, list):
                                raise ElectrumError("Bitcoin API returned invalid address or tip data.")
                            all_transactions = list(transactions)
                            result = _summarize_address_transactions(
                                address, expected_satoshis, tip, all_transactions, _required_confirmations(),
                            )
                            page = transactions
                            # The endpoints return a bounded recent history. Walk
                            # older confirmed pages when needed so later dust or
                            # activity cannot hide a valid checkout payment.
                            for _ in range(20):
                                if result["paid"] or len(page) < 25:
                                    break
                                last_txid = page[-1].get("txid") if isinstance(page[-1], dict) else None
                                if not isinstance(last_txid, str) or not last_txid:
                                    break
                                page = await self._get_json(
                                    session,
                                    f"{api_base}/address/{quote(address, safe='')}/txs/chain/{quote(last_txid, safe='')}",
                                )
                                if not isinstance(page, list):
                                    raise ElectrumError("Bitcoin API returned an invalid transaction page.")
                                known_txids = {
                                    item.get("txid") for item in all_transactions if isinstance(item, dict)
                                }
                                all_transactions.extend(
                                    item for item in page
                                    if isinstance(item, dict) and item.get("txid") not in known_txids
                                )
                                result = _summarize_address_transactions(
                                    address, expected_satoshis, tip, all_transactions, _required_confirmations(),
                                )
                            return order_id, result
                        except ElectrumError:
                            # Continue to the alternate public API, and keep the
                            # provider's response out of user-visible messages.
                            continue
                    return order_id, {
                        "error": "Both public Bitcoin payment APIs failed.",
                        "received_sat": 0,
                        "confirmed_sat": 0,
                        "confirmations": 0,
                    }

            results = await asyncio.gather(*(check_one(order) for order in orders))
        return dict(results)


def _required_confirmations() -> int:
    raw = os.getenv("RA_AFK_REQUIRED_CONFIRMATIONS", "1")
    try:
        confirmations = int(raw)
    except ValueError as exc:
        raise ElectrumError("RA_AFK_REQUIRED_CONFIRMATIONS must be an integer from 1 to 12.") from exc
    if not 1 <= confirmations <= 12:
        raise ElectrumError("RA_AFK_REQUIRED_CONFIRMATIONS must be an integer from 1 to 12.")
    return confirmations


def _summarize_address_transactions(
    address: str,
    expected_satoshis: int,
    tip_height: int,
    transactions: list[Any],
    required_confirmations: int,
) -> dict[str, Any]:
    received_sat = 0
    confirmed_sat = 0
    eligible_sat = 0
    highest_confirmations = 0
    transaction_ids: list[str] = []
    for transaction in transactions:
        if not isinstance(transaction, dict):
            continue
        outputs = transaction.get("vout", [])
        if not isinstance(outputs, list):
            continue
        received_in_transaction = 0
        for output in outputs:
            if not isinstance(output, dict) or output.get("scriptpubkey_address") != address:
                continue
            try:
                value = int(output.get("value", 0))
            except (TypeError, ValueError):
                continue
            if value > 0:
                received_in_transaction += value
        if received_in_transaction <= 0:
            continue
        received_sat += received_in_transaction
        status = transaction.get("status")
        if not isinstance(status, dict) or not status.get("confirmed"):
            continue
        try:
            block_height = int(status.get("block_height", 0))
        except (TypeError, ValueError):
            continue
        if block_height <= 0 or block_height > tip_height:
            continue
        confirmations = tip_height - block_height + 1
        confirmed_sat += received_in_transaction
        highest_confirmations = max(highest_confirmations, confirmations)
        if confirmations >= required_confirmations:
            eligible_sat += received_in_transaction
        txid = transaction.get("txid")
        if isinstance(txid, str) and txid and txid not in transaction_ids:
            transaction_ids.append(txid)

    return {
        "received_sat": received_sat,
        "confirmed_sat": confirmed_sat,
        "eligible_sat": eligible_sat,
        "confirmations": highest_confirmations,
        "required_confirmations": required_confirmations,
        "txids": transaction_ids,
        "paid": eligible_sat >= expected_satoshis,
    }
