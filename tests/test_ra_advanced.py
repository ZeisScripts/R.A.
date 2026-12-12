import json
import tempfile
import unittest
from io import BytesIO
from pathlib import Path

import discord
from PIL import Image
from ra_advanced import (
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

    def test_missing_panel_key_defaults_without_changing_legacy_ticket_shape(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "ra_advanced.json"
            path.write_text(json.dumps({"tickets": {"123:456": 789}}), encoding="utf-8")
            store = AdvancedStore(path)
            self.assertEqual(store.data["tickets"], {"123:456": 789})
            self.assertEqual(store.data["bitcoin_panels"], {})
            self.assertEqual(store.data["verification"], {})


if __name__ == "__main__":
    unittest.main()
