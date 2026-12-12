import os
import re
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

os.environ.setdefault("TOKEN", "unit-test-token")
os.environ.setdefault("OWNER_ID", "1")

from bot import (
    KEY_TIER_PREFIXES,
    calculate_key_expiration,
    generate_sunset_key,
    insert_sunset_key,
)
import bot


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


class FakeSupabaseResponse:
    def __init__(self, status, body=None):
        self.status = status
        self.body = body

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return False

    async def json(self, content_type=None):
        return self.body

    async def text(self):
        return ""


class FakeSupabaseSession:
    def __init__(self, get_responses, post_responses):
        self.get_responses = list(get_responses)
        self.post_responses = list(post_responses)
        self.posts = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return False

    def get(self, url, *, params, headers):
        return self.get_responses.pop(0)

    def post(self, url, *, json, headers):
        self.posts.append(json)
        return self.post_responses.pop(0)


class IdempotentKeyInsertionTests(unittest.IsolatedAsyncioTestCase):
    async def test_existing_payment_reference_returns_same_key_without_insert(self):
        session = FakeSupabaseSession(
            [FakeSupabaseResponse(200, [{
                "key_code": "SUNSET-STD-ABCD-EFGH",
                "tier": "Standard",
                "expires_at": "2026-12-19T00:00:00+00:00",
            }])],
            [],
        )
        with (
            patch.object(bot, "SUPABASE_URL", "https://project.supabase.co"),
            patch.object(bot, "SUPABASE_SERVICE_KEY", "test-service-key"),
            patch("bot.aiohttp.ClientSession", return_value=session),
        ):
            result = await insert_sunset_key("Standard", "7 Days", "electrum:123:request-1")
        self.assertEqual(result, ("SUNSET-STD-ABCD-EFGH", "2026-12-19T00:00:00+00:00", None))
        self.assertEqual(session.posts, [])

    async def test_new_payment_key_includes_payment_reference(self):
        session = FakeSupabaseSession(
            [FakeSupabaseResponse(200, [])],
            [FakeSupabaseResponse(201)],
        )
        with (
            patch.object(bot, "SUPABASE_URL", "https://project.supabase.co"),
            patch.object(bot, "SUPABASE_SERVICE_KEY", "test-service-key"),
            patch("bot.aiohttp.ClientSession", return_value=session),
            patch("bot.generate_sunset_key", return_value="SUNSET-STD-ABCD-EFGH"),
        ):
            key, expires, error = await insert_sunset_key("Standard", "7 Days", "electrum:123:request-1")
        self.assertEqual(key, "SUNSET-STD-ABCD-EFGH")
        self.assertIsNotNone(expires)
        self.assertIsNone(error)
        self.assertEqual(session.posts[0]["payment_ref"], "electrum:123:request-1")


if __name__ == "__main__":
    unittest.main()
