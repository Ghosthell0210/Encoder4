"""Runtime tests for fail-closed callback ownership checks."""

from __future__ import annotations

import asyncio
import unittest
from types import SimpleNamespace

from handlers.callback_auth import authorize_callback_owner, callback_owner_matches


class FakeQuery:
    def __init__(self, user_id):
        self.from_user = SimpleNamespace(id=user_id) if user_id is not None else None
        self.answers = []

    async def answer(self, text="", show_alert=False):
        self.answers.append((text, show_alert))


class TestCallbackAuth(unittest.TestCase):
    def test_owner_or_bot_owner_only(self):
        self.assertTrue(callback_owner_matches(101, 101, 900))
        self.assertTrue(callback_owner_matches(900, 101, 900))
        self.assertFalse(callback_owner_matches(202, 101, 900))
        self.assertFalse(callback_owner_matches(None, 101, 900))
        self.assertFalse(callback_owner_matches(101, None, 900))
        self.assertFalse(callback_owner_matches(101, "invalid", 900))
        self.assertFalse(callback_owner_matches(0, 101, 900))
        self.assertFalse(callback_owner_matches(True, 1, 900))
        self.assertFalse(callback_owner_matches(1, True, 900))
        self.assertFalse(callback_owner_matches(1, 1, True))
        self.assertFalse(callback_owner_matches(False, 101, 900))
        self.assertFalse(callback_owner_matches(101, False, 900))

    def test_runtime_guard_allows_owner_and_bot_owner(self):
        for user_id in (101, 900):
            query = FakeQuery(user_id)
            allowed = asyncio.run(authorize_callback_owner(
                query, resource_owner_id=101, bot_owner_id=900
            ))
            self.assertTrue(allowed)
            self.assertEqual(query.answers, [])

    def test_runtime_guard_denies_foreign_user_and_missing_owner(self):
        for user_id, owner_id in (
            (202, 101),
            (101, None),
            (101, "invalid"),
            (None, 101),
            (True, 1),
            (1, True),
            (False, 101),
        ):
            query = FakeQuery(user_id)
            allowed = asyncio.run(authorize_callback_owner(
                query, resource_owner_id=owner_id, bot_owner_id=900
            ))
            self.assertFalse(allowed)
            self.assertEqual(len(query.answers), 1)
            self.assertTrue(query.answers[0][1])

    def test_runtime_guard_denies_missing_or_expired_resource(self):
        query = FakeQuery(900)
        allowed = asyncio.run(authorize_callback_owner(
            query,
            resource_owner_id=101,
            bot_owner_id=900,
            resource_exists=False,
            expired_message="Expirado",
        ))
        self.assertFalse(allowed)
        self.assertEqual(query.answers, [("Expirado", True)])


if __name__ == "__main__":
    unittest.main()
