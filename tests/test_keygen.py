import os
import re
import unittest
from datetime import datetime, timedelta, timezone

os.environ.setdefault("TOKEN", "unit-test-token")
os.environ.setdefault("OWNER_ID", "1")

from bot import (
    KEY_TIER_PREFIXES,
    calculate_key_expiration,
    generate_sunset_key,
)


class SunsetKeyGenerationTests(unittest.TestCase):
    def test_key_format_for_every_tier(self):
        expected = {
            "Standard": "STD",
            "Plus": "PLUS",
            "Premium": "PREM",
        }
        for tier, prefix in expected.items():
            with self.subTest(tier=tier):
                key = generate_sunset_key(tier)
                self.assertRegex(key, rf"^SUNSET-{prefix}-[A-HJ-NP-Z2-9]{{4}}-[A-HJ-NP-Z2-9]{{4}}$")
                self.assertEqual(len(key.split("-")[-1]), 4)

    def test_unsupported_tier_is_rejected(self):
        with self.assertRaises(ValueError):
            generate_sunset_key("Ultimate")

    def test_expiration_timestamps_are_utc(self):
        now = datetime(2026, 12, 12, 10, 0, tzinfo=timezone.utc)
        for label, days in (("7 Days", 7), ("30 Days", 30), ("90 Days", 90)):
            with self.subTest(label=label):
                actual = calculate_key_expiration(label, now=now)
                expected = (now + timedelta(days=days)).isoformat()
                self.assertEqual(actual, expected)

    def test_lifetime_has_no_expiration(self):
        self.assertIsNone(calculate_key_expiration("Lifetime"))

    def test_unknown_expiration_is_rejected(self):
        with self.assertRaises(ValueError):
            calculate_key_expiration("Never")


if __name__ == "__main__":
    unittest.main()
