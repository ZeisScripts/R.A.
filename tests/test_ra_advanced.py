import json
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock, patch

import discord
from PIL import Image
from ra_advanced import (
    AFK_PAYMENT_URIS,
    AFKPanelView,
    AFKSelectionView,
    RAAdvanced,
    TICKET_PANEL_CHANNEL_ID,
    afk_amount_satoshis,
    AdvancedStore,
    BitcoinAddressBuyView,
    BitcoinLinkBuyView,
    BitcoinPanelModal,
    BitcoinSetupView,
    deserialize_role_overwrite,
    VerificationCaptchaModal,
    VerificationPanelView,
    TicketCloseView,
    TicketPanelView,
    bitcoin_panel_slug,
    afk_payment_details,
    build_afk_panel_embed,
    generate_captcha_code,
    generate_captcha_image,
    normalize_bitcoin_uri,
    validate_bitcoin_address,
    validate_payment_target,
)


BASE58_ADDRESS = "1BoatSLRHtKNngkdXEeobR76b53LETtpyT"
BECH32_ADDRESS = "bc1qw508d6qejxtdg4y5r3zarvary0c5xw7kv8f3t4"
BECH32_UPPERCASE = "BC1QW508D6QEJXTDG4Y5R3ZARVARY0C5XW7KV8F3T4"
TAPROOT_ADDRESS = "bc1p0xlxvlhemja6c4dqv22uapctqupfhlxm9h8z3k2e72q4k9hcz7vqzk5jj0"
BIP84_SECOND_ADDRESS = "bc1qnjg0jd8228aq7egyzacy8cys3knf9xvrerkf9g"


class BitcoinTargetTests(unittest.TestCase):
    def test_valid_mainnet_address_formats(self):
        self.assertEqual(validate_bitcoin_address(BASE58_ADDRESS), BASE58_ADDRESS)
        self.assertEqual(validate_bitcoin_address(BECH32_ADDRESS), BECH32_ADDRESS)
        self.assertEqual(validate_bitcoin_address(BECH32_UPPERCASE), BECH32_ADDRESS)
        self.assertEqual(validate_bitcoin_address(TAPROOT_ADDRESS), TAPROOT_ADDRESS)

    def test_plain_address_becomes_bitcoin_uri(self):
        self.assertEqual(validate_payment_target(BASE58_ADDRESS), (f"bitcoin:{BASE58_ADDRESS}", "bitcoin_uri"))

    def test_safe_bip21_uri_is_normalized(self):
        uri = f"bitcoin:{BASE58_ADDRESS}?amount=0.001&label=Monthly%20support"
        self.assertEqual(
            normalize_bitcoin_uri(uri),
            f"bitcoin:{BASE58_ADDRESS}?amount=0.001&label=Monthly%20support",
        )

    def test_https_payment_url_is_accepted(self):
        target = "https://pay.example.test/invoice/123"
        self.assertEqual(validate_payment_target(target), (target, "https_url"))

    def test_bad_addresses_and_unsafe_schemes_are_rejected(self):
        for value in (
            "1BoatSLRHtKNngkdXEeobR76b53LETtpyU",  # invalid checksum
            "tb1qw508d6qejxtdg4y5r3zarvary0c5xw7kxpjzsx",  # testnet
            "bc1p0xlxvlhemja6c4dqv22uapctqupfhlxm9h8z3k2e72q4k9hcz7vqh2y7hd",  # wrong checksum variant
            "javascript:alert(1)",
            "data:text/html,hi",
            "http://pay.example.test/invoice",
            f"bitcoin://{BASE58_ADDRESS}",
            f"bitcoin:{BASE58_ADDRESS}?r=https%3A%2F%2Fexample.test%2Frequest",
        ):
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate_payment_target(value)

    def test_panel_slug_is_safe_and_stable(self):
        self.assertEqual(bitcoin_panel_slug(" Monthly Support!! "), "monthly-support")
        with self.assertRaises(ValueError):
            bitcoin_panel_slug("!!!")

    def test_discord_workflow_components_construct_with_valid_shapes(self):
        modal = BitcoinPanelModal(None)
        self.assertEqual(len(modal.children), 5)
        self.assertTrue(BitcoinSetupView(None).is_persistent())
        self.assertTrue(TicketPanelView(None).is_persistent())
        self.assertTrue(TicketCloseView(None).is_persistent())
        self.assertTrue(BitcoinAddressBuyView(None).is_persistent())
        self.assertTrue(VerificationPanelView(None).is_persistent())
        setup_payload = json.dumps(BitcoinSetupView(None).to_components(), ensure_ascii=True)
        buy_payload = json.dumps(BitcoinAddressBuyView(None).to_components(), ensure_ascii=True)
        verify_payload = json.dumps(VerificationPanelView(None).to_components(), ensure_ascii=True)
        self.assertNotIn("emoji", setup_payload)
        self.assertNotIn("emoji", buy_payload)
        self.assertIn("ra:verification:begin", verify_payload)
        self.assertEqual(VerificationPanelView(None).children[0].label, "Verify")
        self.assertEqual(VerificationPanelView(None).children[0].style.value, 3)
        link_view = BitcoinLinkBuyView("https://pay.example.test/")
        self.assertEqual(link_view.children[0].url, "https://pay.example.test/")
        self.assertEqual(len(VerificationCaptchaModal(None, 1, 2).children), 1)

    def test_captcha_code_charset_and_png_render(self):
        code = generate_captcha_code()
        self.assertEqual(len(code), 6)
        self.assertNotIn("I", code)
        self.assertNotIn("O", code)
        image_bytes = generate_captcha_image(code)
        self.assertTrue(image_bytes.startswith(b"\x89PNG\r\n\x1a\n"))
        image = Image.open(BytesIO(image_bytes))
        self.assertEqual(image.size, (380, 150))
        self.assertEqual(image.format, "PNG")

    def test_permission_overwrite_backup_round_trips(self):
        original = discord.PermissionOverwrite(view_channel=True, send_messages=False, read_message_history=True)
        allow, deny = original.pair()
        restored = deserialize_role_overwrite({"allow": allow.value, "deny": deny.value})
        self.assertIsNotNone(restored)
        self.assertIs(restored.view_channel, True)
        self.assertIs(restored.send_messages, False)
        self.assertIs(restored.read_message_history, True)
        self.assertIsNone(deserialize_role_overwrite(None))

    def test_afk_plan_matrix_contains_twelve_valid_payment_uris(self):
        self.assertEqual(len(AFK_PAYMENT_URIS), 12)
        for (duration, tier), uri in AFK_PAYMENT_URIS.items():
            with self.subTest(duration=duration, tier=tier):
                normalized, address, amount = afk_payment_details(duration, tier)
                self.assertEqual(normalized, uri)
                self.assertTrue(address.startswith("bc1q"))
                self.assertGreater(float(amount), 0)
        self.assertEqual(afk_payment_details("30-day", "premium")[2], "0.00031452")
        self.assertEqual(afk_payment_details("lifetime", "premium")[2], "0.00062899")
        self.assertEqual(afk_amount_satoshis("7-day", "standard"), 5241)
        self.assertEqual(afk_amount_satoshis("30-day", "premium"), 31452)
        self.assertEqual(afk_amount_satoshis("lifetime", "premium"), 62899)

    def test_afk_panel_persists_and_plan_selector_has_two_menus(self):
        panel = AFKPanelView(None)
        self.assertTrue(panel.is_persistent())
        self.assertEqual(panel.children[0].custom_id, "ra:afk:choose")
        self.assertEqual(build_afk_panel_embed().title, "Bitcoin Access")
        self.assertEqual(RAAdvanced.bitcoin_panel.name, "bitcoin_panel")
        self.assertIn("afk", RAAdvanced.bitcoin_panel.aliases)
        selector = AFKSelectionView(None, 1, 2)
        self.assertEqual(len(selector.children), 2)
        self.assertEqual(len(selector.duration_select.options), 4)
        self.assertEqual(len(selector.tier_select.options), 3)

    def test_ticket_panel_default_channel(self):
        self.assertEqual(TICKET_PANEL_CHANNEL_ID, 1581544292860690632)


class AdvancedStoreCompatibilityTests(unittest.TestCase):
    def test_old_ticket_state_loads_and_new_panel_state_is_additive(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "ra_advanced.json"
            original = {
                "tickets": {"123:456": 789},
                "staff_notes": {"123:456": ["legacy note"]},
                "bitcoin_panels": {"123:monthly-support": {"name": "Monthly Support"}},
            }
            path.write_text(json.dumps(original), encoding="utf-8")
            store = AdvancedStore(path)

            self.assertEqual(store.data["tickets"], original["tickets"])
            self.assertEqual(store.data["staff_notes"], original["staff_notes"])
            self.assertEqual(store.data["bitcoin_panels"], original["bitcoin_panels"])
            self.assertEqual(store.data["verification"], {})
            self.assertEqual(store.data["afk_panels"], {})
            self.assertEqual(store.data["afk_orders"], {})
            self.assertEqual(store.data["afk_next_index"], 0)

    def test_missing_panel_key_defaults_without_changing_legacy_ticket_shape(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "ra_advanced.json"
            path.write_text(json.dumps({"tickets": {"123:456": 789}}), encoding="utf-8")
            store = AdvancedStore(path)
            self.assertEqual(store.data["tickets"], {"123:456": 789})
            self.assertEqual(store.data["bitcoin_panels"], {})
            self.assertEqual(store.data["verification"], {})
            self.assertEqual(store.data["afk_panels"], {})
            self.assertEqual(store.data["afk_orders"], {})
            self.assertEqual(store.data["afk_next_index"], 0)

    def test_afk_next_index_advances_past_saved_orders(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "ra_advanced.json"
            path.write_text(json.dumps({
                "afk_orders": {
                    "old-order": {"address_index": 14},
                },
                "afk_next_index": 2,
            }), encoding="utf-8")
            store = AdvancedStore(path)
            self.assertEqual(store.data["afk_next_index"], 15)


class AFKPaymentMonitoringTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.path = Path(self.folder.name) / "ra_advanced.json"
        self.store = AdvancedStore(self.path)
        self.user = type("FakeUser", (), {"send": AsyncMock()})()
        self.bot = type("FakeBot", (), {})()
        self.bot.insert_sunset_key = AsyncMock(return_value=("SUNSET-STD-ABCD-EFGH", None, None))
        self.bot.get_user = lambda user_id: self.user
        self.bot.fetch_user = AsyncMock(return_value=self.user)
        with patch("ra_advanced.ElectrumRPC.from_env", return_value=None):
            self.cog = RAAdvanced(self.bot)
        self.cog.store = self.store

    async def asyncTearDown(self):
        self.folder.cleanup()

    def add_order(self):
        order = {
            "order_id": "order-1",
            "guild_id": 123,
            "user_id": 456,
            "duration": "7-day",
            "tier": "standard",
            "amount_sat": 5241,
            "address_index": 0,
            "address": BECH32_ADDRESS,
            "payment_ref": "zpub:123:0",
            "status": "awaiting_payment",
        }
        self.store.data["afk_orders"]["order-1"] = order
        return order

    async def test_checkout_creates_and_persists_unique_zpub_address(self):
        self.cog.electrum = type("FakeElectrum", (), {
            "derive_address": lambda _self, index: BECH32_ADDRESS if index == 0 else BIP84_SECOND_ADDRESS,
        })()

        order = await self.cog.create_afk_payment_order(123, 456, "7-day", "standard")
        next_order = await self.cog.create_afk_payment_order(123, 456, "30-day", "premium")

        self.assertEqual(order["status"], "awaiting_payment")
        self.assertEqual(order["address_index"], 0)
        self.assertEqual(order["amount_sat"], 5241)
        self.assertEqual(order["payment_uri"], f"bitcoin:{BECH32_ADDRESS}?amount=0.00005241")
        self.assertEqual(order["payment_ref"], "zpub:123:0")
        self.assertEqual(next_order["address_index"], 1)
        self.assertEqual(next_order["address"], BIP84_SECOND_ADDRESS)
        self.assertEqual(self.store.data["afk_next_index"], 2)
        self.assertTrue(self.path.exists())

    async def test_confirmed_matching_request_issues_and_dms_one_key(self):
        order = self.add_order()
        self.cog.electrum = type("FakeElectrum", (), {
            "check_orders": AsyncMock(return_value={"order-1": {
                "paid": True,
                "received_sat": 5241,
                "confirmed_sat": 5241,
                "confirmations": 1,
                "txids": ["tx-1"],
            }}),
        })()

        await self.cog.monitor_afk_payments()

        self.assertEqual(order["status"], "issued")
        self.assertEqual(order["delivery_status"], "sent")
        self.bot.insert_sunset_key.assert_awaited_once_with(
            "Standard", "7 Days", "zpub:123:0",
        )
        self.user.send.assert_awaited_once()

    async def test_unconfirmed_request_does_not_issue_key(self):
        order = self.add_order()
        self.cog.electrum = type("FakeElectrum", (), {
            "check_orders": AsyncMock(return_value={"order-1": {
                "paid": False,
                "received_sat": 5241,
                "confirmed_sat": 0,
                "confirmations": 0,
            }}),
        })()

        await self.cog.monitor_afk_payments()

        self.assertEqual(order["status"], "awaiting_payment")
        self.bot.insert_sunset_key.assert_not_awaited()

    async def test_mismatched_address_or_amount_requires_manual_review(self):
        order = self.add_order()
        self.cog.electrum = type("FakeElectrum", (), {
            "check_orders": AsyncMock(return_value={"order-1": {
                "error": "Saved payment address or amount does not match the derived payment request.",
                "invalid_order": True,
            }}),
        })()

        await self.cog.monitor_afk_payments()

        self.assertEqual(order["status"], "manual_review")
        self.bot.insert_sunset_key.assert_not_awaited()

if __name__ == "__main__":
    unittest.main()
