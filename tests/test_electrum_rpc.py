import unittest
from unittest.mock import patch

from electrum_rpc import ElectrumError, ElectrumRPC


class FakeResponse:
    status = 200

    def __init__(self, body):
        self.body = body

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return False

    async def json(self, content_type=None):
        return self.body


class FakeSession:
    def __init__(self, response):
        self.response = response
        self.payload = None

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return False

    def post(self, url, *, json, headers=None):
        self.payload = json
        return self.response


class ElectrumRPCTests(unittest.IsolatedAsyncioTestCase):
    def test_refuses_unencrypted_remote_rpc_by_default(self):
        with self.assertRaisesRegex(ValueError, "localhost"):
            ElectrumRPC("http://electrum.internal:7777", "rpc", "secret")

    def test_accepts_localhost_rpc_without_tunnel_flag(self):
        client = ElectrumRPC("http://127.0.0.1:7777", "rpc", "secret")
        self.assertEqual(client.url, "http://127.0.0.1:7777")

    def test_private_network_http_requires_explicit_opt_in(self):
        client = ElectrumRPC(
            "http://electrum.internal:7777",
            "rpc",
            "secret",
            allow_insecure_private_network=True,
        )
        self.assertEqual(client.url, "http://electrum.internal:7777")

    async def test_add_request_uses_exact_bitcoin_amount_and_checks_server_result(self):
        client = ElectrumRPC("https://electrum.example/rpc", "rpc", "secret")
        session = FakeSession(FakeResponse({
            "jsonrpc": "2.0",
            "id": 1,
            "result": {
                "id": "request-123",
                "address": "bc1qexampleaddress",
                "amount": 5241,
            },
        }))
        with patch("electrum_rpc.aiohttp.ClientSession", return_value=session):
            result = await client.add_request("0.00005241", "R.A. AFK test", 86400)
        self.assertEqual(result["request_id"], "request-123")
        self.assertEqual(result["amount_sat"], 5241)
        self.assertEqual(session.payload["method"], "add_request")
        self.assertEqual(session.payload["params"]["amount"], "0.00005241")

    async def test_add_request_rejects_amount_mismatch(self):
        client = ElectrumRPC("https://electrum.example/rpc", "rpc", "secret")
        session = FakeSession(FakeResponse({
            "id": 1,
            "result": {"id": "request-123", "address": "bc1qexampleaddress", "amount": 1},
        }))
        with patch("electrum_rpc.aiohttp.ClientSession", return_value=session):
            with self.assertRaisesRegex(ElectrumError, "does not match"):
                await client.add_request("0.00005241", "R.A. AFK test", 86400)

    async def test_rpc_error_does_not_expose_remote_message(self):
        client = ElectrumRPC("https://electrum.example/rpc", "rpc", "secret")
        session = FakeSession(FakeResponse({"id": 1, "error": {"message": "private wallet detail"}}))
        with patch("electrum_rpc.aiohttp.ClientSession", return_value=session):
            with self.assertRaisesRegex(ElectrumError, "rejected add_request") as caught:
                await client.call("add_request", {})
        self.assertNotIn("private wallet detail", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
