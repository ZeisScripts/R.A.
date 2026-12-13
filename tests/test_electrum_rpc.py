import os
import unittest
from unittest.mock import patch

from electrum_rpc import ElectrumError, ElectrumRPC, _bech32_encode, _bech32_polymod


BIP84_ACCOUNT_ZPUB = (
    "zpub6rFR7y4Q2AijBEqTUquhVz398htDFrtymD9xYYfG1m4wAcvPhXNfE3EfH1r1ADqtfSdVCToUG868RvUUkgDKf31mGDtKsAYz2oz2AGutZYs"
)
# A depth-0 zpub fixture with zero parent fingerprint and child number.
ELECTRUM_MASTER_ZPUB = (
    "zpub6jftahH18ngZwsjjDXmxbdidN8sd1AYhCUKk1U1quBfQ9BBD2mC7KxTYcoz2RYcLWZo5N9uQRmhn81Jj5yQUsyrySVf3HFzcNoeaCcjcoPD"
)
# m/84'/0'/1' account public key derived from the first BIP32 test vector seed.
SECONDARY_ACCOUNT_ZPUB = (
    "zpub6qfp6hKyMTw1n2j5CUSow5mVyY7tfhzrv3hFF4BEHrW3iiqAG1SacHEU5BbnS54TyMnS26G5aV6cL2cvehXJBwzhfvPtbVPWhAvZ4bJPhTC"
)
FIRST_RECEIVE_ADDRESS = "bc1qcr8te4kr609gcawutmrza0j4xv80jy8z306fyu"
SECOND_RECEIVE_ADDRESS = "bc1qnjg0jd8228aq7egyzacy8cys3knf9xvrerkf9g"
SECONDARY_FIRST_RECEIVE_ADDRESS = "bc1qcdzpkq07pnnxttu57td3nng6dhsd8kwm9qtlt5"
SECONDARY_SECOND_RECEIVE_ADDRESS = "bc1qmnl5sanfmdnt5wrpd88kul7cg96qz42rvywydg"


class FakeResponse:
    def __init__(self, status=200, *, text="", body=None):
        self.status = status
        self.body = body
        self.body_text = text

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return False

    async def text(self):
        return self.body_text

    async def json(self, content_type=None):
        return self.body


class FakeSession:
    responses = {}
    urls = []

    def __init__(self, timeout=None):
        self.timeout = timeout

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return False

    def get(self, url):
        self.urls.append(url)
        response = self.responses.get(url)
        if response is None:
            return FakeResponse(status=503, text="unavailable")
        return response


class BIP84DerivationTests(unittest.TestCase):
    def test_derives_official_bip84_receiving_address_vectors(self):
        watcher = ElectrumRPC(BIP84_ACCOUNT_ZPUB)
        self.assertEqual(watcher.derive_address(0), FIRST_RECEIVE_ADDRESS)
        self.assertEqual(watcher.derive_address(1), SECOND_RECEIVE_ADDRESS)

    def test_depth_zero_electrum_master_zpub_derives_receiving_addresses(self):
        watcher = ElectrumRPC(ELECTRUM_MASTER_ZPUB)
        self.assertEqual(watcher.derive_address(0), FIRST_RECEIVE_ADDRESS)
        self.assertEqual(watcher.derive_address(1), SECOND_RECEIVE_ADDRESS)

    def test_secondary_account_zpub_derives_receiving_addresses(self):
        watcher = ElectrumRPC(SECONDARY_ACCOUNT_ZPUB)
        self.assertEqual(watcher.derive_address(0), SECONDARY_FIRST_RECEIVE_ADDRESS)
        self.assertEqual(watcher.derive_address(1), SECONDARY_SECOND_RECEIVE_ADDRESS)

    def test_requires_a_valid_mainnet_bip84_account_zpub(self):
        for invalid in ("", "xpub-not-a-zpub", BIP84_ACCOUNT_ZPUB[:-1] + "x"):
            with self.subTest(value=invalid), self.assertRaises(ValueError):
                ElectrumRPC(invalid)

    def test_zpub_is_optional_but_validated_at_startup_when_configured(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(ElectrumRPC.from_env())
        with patch.dict(os.environ, {"ELECTRUM_ZPUB": BIP84_ACCOUNT_ZPUB}, clear=True):
            self.assertEqual(ElectrumRPC.from_env().derive_address(0), FIRST_RECEIVE_ADDRESS)

    def test_bech32_encoder_matches_bip84_address_and_checksum(self):
        watcher = ElectrumRPC(BIP84_ACCOUNT_ZPUB)
        self.assertEqual(_bech32_encode("bc", [0] + [0] * 32), "bc1qqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqq9e75rs")
        self.assertGreater(_bech32_polymod([3, 3, 0, 2, 3]), 0)
        self.assertTrue(watcher.derive_address(0).startswith("bc1q"))


class MempoolPaymentMonitoringTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        FakeSession.responses = {}
        FakeSession.urls = []
        self.watcher = ElectrumRPC(BIP84_ACCOUNT_ZPUB)

    @staticmethod
    def order(amount_sat=5241):
        return {
            "order_id": "order-1",
            "address_index": 0,
            "address": FIRST_RECEIVE_ADDRESS,
            "amount_sat": amount_sat,
        }

    @staticmethod
    def tx(value, *, confirmed, block_height=100, txid="tx-1", address=FIRST_RECEIVE_ADDRESS):
        return {
            "txid": txid,
            "status": {"confirmed": confirmed, "block_height": block_height if confirmed else None},
            "vout": [{"scriptpubkey_address": address, "value": value}],
        }

    async def test_confirms_only_satoshis_for_the_matching_address(self):
        tip_url = "https://mempool.space/api/blocks/tip/height"
        txs_url = f"https://mempool.space/api/address/{FIRST_RECEIVE_ADDRESS}/txs"
        FakeSession.responses = {
            tip_url: FakeResponse(text="101"),
            txs_url: FakeResponse(body=[
                self.tx(5200, confirmed=True, block_height=100),
                self.tx(41, confirmed=True, block_height=101, txid="tx-2"),
                self.tx(100000, confirmed=True, block_height=100, txid="other", address="bc1qwrong"),
            ]),
        }
        with patch("electrum_rpc.aiohttp.ClientSession", FakeSession):
            result = await self.watcher.check_orders([self.order()])
        self.assertTrue(result["order-1"]["paid"])
        self.assertEqual(result["order-1"]["received_sat"], 5241)
        self.assertEqual(result["order-1"]["eligible_sat"], 5241)
        self.assertEqual(result["order-1"]["confirmations"], 2)

    async def test_unconfirmed_or_underpaid_transaction_does_not_pass(self):
        tip_url = "https://mempool.space/api/blocks/tip/height"
        txs_url = f"https://mempool.space/api/address/{FIRST_RECEIVE_ADDRESS}/txs"
        FakeSession.responses = {
            tip_url: FakeResponse(text="101"),
            txs_url: FakeResponse(body=[self.tx(5241, confirmed=False)]),
        }
        with patch("electrum_rpc.aiohttp.ClientSession", FakeSession):
            result = await self.watcher.check_orders([self.order()])
        self.assertFalse(result["order-1"]["paid"])
        self.assertEqual(result["order-1"]["received_sat"], 5241)
        self.assertEqual(result["order-1"]["confirmed_sat"], 0)

    async def test_uses_blockstream_when_mempool_endpoint_fails(self):
        mempool_tip = "https://mempool.space/api/blocks/tip/height"
        mempool_txs = f"https://mempool.space/api/address/{FIRST_RECEIVE_ADDRESS}/txs"
        blockstream_tip = "https://blockstream.info/api/blocks/tip/height"
        blockstream_txs = f"https://blockstream.info/api/address/{FIRST_RECEIVE_ADDRESS}/txs"
        FakeSession.responses = {
            mempool_tip: FakeResponse(text="101"),
            mempool_txs: FakeResponse(status=502, text="failed"),
            blockstream_tip: FakeResponse(text="101"),
            blockstream_txs: FakeResponse(body=[self.tx(5241, confirmed=True, block_height=101)]),
        }
        with patch("electrum_rpc.aiohttp.ClientSession", FakeSession):
            result = await self.watcher.check_orders([self.order()])
        self.assertTrue(result["order-1"]["paid"])
        self.assertIn(blockstream_txs, FakeSession.urls)

    async def test_rejects_order_address_not_derived_from_saved_index(self):
        order = self.order()
        order["address"] = SECOND_RECEIVE_ADDRESS
        with patch("electrum_rpc.aiohttp.ClientSession", FakeSession):
            result = await self.watcher.check_orders([order])
        self.assertTrue(result["order-1"]["invalid_order"])
        self.assertFalse(FakeSession.urls)

    async def test_configured_confirmation_threshold_is_enforced(self):
        tip_url = "https://mempool.space/api/blocks/tip/height"
        txs_url = f"https://mempool.space/api/address/{FIRST_RECEIVE_ADDRESS}/txs"
        FakeSession.responses = {
            tip_url: FakeResponse(text="101"),
            txs_url: FakeResponse(body=[self.tx(5241, confirmed=True, block_height=101)]),
        }
        with (
            patch.dict(os.environ, {"RA_AFK_REQUIRED_CONFIRMATIONS": "2"}),
            patch("electrum_rpc.aiohttp.ClientSession", FakeSession),
        ):
            result = await self.watcher.check_orders([self.order()])
        self.assertFalse(result["order-1"]["paid"])
        self.assertEqual(result["order-1"]["required_confirmations"], 2)


if __name__ == "__main__":
    unittest.main()
