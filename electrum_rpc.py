"""Watch-only BIP84 (zpub) address derivation and Mempool.space payment monitor."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import os
from decimal import Decimal, InvalidOperation
from typing import Any

import aiohttp

_BASE58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_BECH32_CHARSET = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"

# secp256k1 curve parameters
_P = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEFFFFFC2F
_N = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141
_GX = 0x79BE667EF9DCBBAC55A06295CE870B07029BFCDB2DCE28D959F2815B16F81798
_GY = 0x483ADA7726A3C4655DA4FBFC0E1108A8FD17B448A68554199C47D08FFB10D4B8


class ElectrumError(RuntimeError):
    """A watch-only wallet or blockchain API failure."""


def _b58decode_check(value: str) -> bytes:
    num = 0
    for ch in value:
        idx = _BASE58_ALPHABET.find(ch)
        if idx < 0:
            raise ValueError("Invalid Base58 character in zpub.")
        num = num * 58 + idx
    raw = num.to_bytes((num.bit_length() + 7) // 8, "big") if num else b""
    pad = len(value) - len(value.lstrip("1"))
    full = b"\x00" * pad + raw
    if len(full) < 5:
        raise ValueError("zpub is too short.")
    body, checksum = full[:-4], full[-4:]
    if hashlib.sha256(hashlib.sha256(body).digest()).digest()[:4] != checksum:
        raise ValueError("Invalid zpub checksum.")
    return body


def _point_add(p1: tuple[int, int] | None, p2: tuple[int, int] | None) -> tuple[int, int] | None:
    if p1 is None:
        return p2
    if p2 is None:
        return p1
    x1, y1 = p1
    x2, y2 = p2
    if x1 == x2 and (y1 + y2) % _P == 0:
        return None
    if p1 == p2:
        lam = (3 * x1 * x1 * pow(2 * y1, _P - 2, _P)) % _P
    else:
        lam = ((y2 - y1) * pow(x2 - x1, _P - 2, _P)) % _P
    x3 = (lam * lam - x1 - x2) % _P
    y3 = (lam * (x1 - x3) - y1) % _P
    return (x3, y3)


def _point_mul(k: int, point: tuple[int, int]) -> tuple[int, int]:
    res: tuple[int, int] | None = None
    addend: tuple[int, int] | None = point
    while k:
        if k & 1:
            res = _point_add(res, addend)
        addend = _point_add(addend, addend)
        k >>= 1
    if res is None:
        raise ValueError("Point at infinity.")
    return res


def _decompress_pubkey(comp: bytes) -> tuple[int, int]:
    if len(comp) != 33 or comp[0] not in (2, 3):
        raise ValueError("Invalid compressed public key in zpub.")
    x = int.from_bytes(comp[1:], "big")
    y_sq = (pow(x, 3, _P) + 7) % _P
    y = pow(y_sq, (_P + 1) // 4, _P)
    if (y % 2) != (comp[0] % 2):
        y = _P - y
    return (x, y)


def _compress_pubkey(pt: tuple[int, int]) -> bytes:
    prefix = b"\x02" if pt[1] % 2 == 0 else b"\x03"
    return prefix + pt[0].to_bytes(32, "big")


def _ckd_pub(parent_pub: bytes, parent_chain: bytes, index: int) -> tuple[bytes, bytes]:
    if index >= 0x80000000:
        raise ValueError("Cannot derive hardened child from public key.")
    data = parent_pub + index.to_bytes(4, "big")
    i = hmac.new(parent_chain, data, hashlib.sha512).digest()
    il, ir = int.from_bytes(i[:32], "big"), i[32:]
    if il >= _N:
        raise ValueError("Derived key out of curve order.")
    child_pt = _point_add(_point_mul(il, (_GX, _GY)), _decompress_pubkey(parent_pub))
    if child_pt is None:
        raise ValueError("Invalid derived public key.")
    return _compress_pubkey(child_pt), ir


def _bech32_polymod(values: list[int]) -> int:
    gen = (0x3B6A57B2, 0x26508E6D, 0x1EA119FA, 0x3D4233DD, 0x2A1462B3)
    chk = 1
    for v in values:
        b = chk >> 25
        chk = ((chk & 0x1FFFFFF) << 5) ^ v
        for i in range(5):
            chk ^= gen[i] if ((b >> i) & 1) else 0
    return chk


def _bech32_encode(hrp: str, witver: int, witprog: bytes) -> str:
    acc = 0
    bits = 0
    ret: list[int] = [witver]
    for b in witprog:
        acc = (acc << 8) | b
        bits += 8
        while bits >= 5:
            bits -= 5
            ret.append((acc >> bits) & 31)
    if bits:
        ret.append((acc << (5 - bits)) & 31)
    hrp_exp = [ord(x) >> 5 for x in hrp] + [0] + [ord(x) & 31 for x in hrp]
    polymod = _bech32_polymod(hrp_exp + ret +) ^ 1
    checksum = [(polymod >> 5 * (5 - i)) & 31 for i in range(6)]
    return hrp + "1" + "".join(_BECH32_CHARSET[d] for d in (ret + checksum))


def derive_bip84_address(zpub: str, index: int, change: int = 0) -> str:
    """Derive a mainnet native SegWit bc1q... address from an Electrum zpub."""
    raw = _b58decode_check(zpub.strip())
    if len(raw) != 78 or raw[:4] != bytes.fromhex("04b24746"):
        raise ValueError("ELECTRUM_ZPUB must be a valid mainnet BIP84 zpub key.")
    chain_code = raw[13:45]
    pub_key = raw[45:78]
    c_pub, c_chain = _ckd_pub(pub_key, chain_code, change)
    addr_pub, _ = _ckd_pub(c_pub, c_chain, index)
    h160 = hashlib.new("ripemd160", hashlib.sha256(addr_pub).digest()).digest()
    return _bech32_encode("bc", 0, h160)


class ElectrumRPC:
    """Drop-in replacement for ElectrumRPC backed by a watch-only zpub + Mempool.space."""

    def __init__(self, zpub: str, *, timeout_seconds: float = 12) -> None:
        # Validate zpub immediately at startup by deriving index 0
        derive_bip84_address(zpub, 0)
        self.zpub = zpub.strip()
        self.timeout = aiohttp.ClientTimeout(total=timeout_seconds)

    @classmethod
    def from_env(cls) -> "ElectrumRPC | None":
        zpub = os.getenv("ELECTRUM_ZPUB", "").strip()
        if not zpub:
            return None
        return cls(
            zpub,
            timeout_seconds=float(os.getenv("ELECTRUM_RPC_TIMEOUT_SECONDS", "12")),
        )

    def derive_address(self, index: int) -> str:
        return derive_bip84_address(self.zpub, index, change=0)

    async def _fetch_address_stats(
        self, session: aiohttp.ClientSession, address: str
    ) -> dict[str, Any]:
        endpoints = (
            f"https://mempool.space{address}",
            f"https://blockstream.info{address}",
        )
        last_err: Exception | None = None
        for url in endpoints:
            try:
                async with session.get(url) as resp:
                    if resp.status == 200:
                        data = await resp.json(content_type=None)
                        if isinstance(data, dict):
                            return data
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
                last_err = exc
        raise ElectrumError(f"Could not query blockchain status for {address}") from last_err

    async def _fetch_tip_height(self, session: aiohttp.ClientSession) -> int:
        endpoints = (
            "https://mempool.space",
            "https://blockstream.info",
        )
        for url in endpoints:
            try:
                async with session.get(url) as resp:
                    if resp.status == 200:
                        text = (await resp.text()).strip()
                        if text.isdigit():
                            return int(text)
            except (aiohttp.ClientError, asyncio.TimeoutError):
                continue
        raise ElectrumError("Could not fetch current Bitcoin block height.")

    async def _fetch_address_txs(
        self, session: aiohttp.ClientSession, address: str
    ) -> list[dict[str, Any]]:
        endpoints = (
            f"https://mempool.space{address}/txs",
            f"https://blockstream.info{address}/txs",
        )
        for url in endpoints:
            try:
                async with session.get(url) as resp:
                    if resp.status == 200:
                        data = await resp.json(content_type=None)
                        if isinstance(data, list):
                            return data
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
                continue
        return []

    async def check_orders(self, active_orders: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Check incoming satoshis & confirmations for all awaiting orders via Mempool.space."""
        if not active_orders:
            return []
        results: list[dict[str, Any]] = []
        async with aiohttp.ClientSession(timeout=self.timeout) as session:
            tip_height: int | None = None
            for order in active_orders:
                address = str(order.get("address", "")).strip()
                expected_sat = int(order.get("amount_sat", 0) or 0)
                request_id = str(order.get("request_id", ""))
                if not address or expected_sat <= 0:
                    continue

                stats = await self._fetch_address_stats(session, address)
                chain_stats = stats.get("chain_stats") or {}
                mempool_stats = stats.get("mempool_stats") or {}
                confirmed_funded = int(chain_stats.get("funded_txo_sum", 0) or 0)
                unconfirmed_funded = int(mempool_stats.get("funded_txo_sum", 0) or 0)
                total_received = confirmed_funded + unconfirmed_funded

                confirmations = 0
                if confirmed_funded >= expected_sat:
                    if tip_height is None:
                        tip_height = await self._fetch_tip_height(session)
                    txs = await self._fetch_address_txs(session, address)
                    for tx in txs:
                        status = tx.get("status") or {}
                        if status.get("confirmed") and isinstance(status.get("block_height"), int):
                            tx_confs = max(1, tip_height - int(status["block_height"]) + 1)
                            confirmations = max(confirmations, tx_confs)
                    if confirmations == 0:
                        confirmations = 1

                results.append(
		{
"request_id": request_id,
"address": address,
"amount_sat": expected_sat,
"received_sat": total_received,
"confirmations": confirmations,
"status": "paid" if total_received >= expected_sat else "pending",
}
)
return results
