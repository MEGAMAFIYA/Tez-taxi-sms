"""Obunachi akkauntlari admin/group akkauntlaridan alohida ekanini tekshiradi."""
import os
import unittest
from unittest.mock import patch

from tests._stub_telegram import install_stubs
install_stubs()

import config
import storage
import telegram_mtproto
from handlers import ads


class SubscriberConfigTests(unittest.TestCase):
    def test_subscriber_env_requires_all_credentials_and_maps_owner(self):
        env = {
            "OBUNA1": "8265468282",
            "TELEGRAM_API_ID1": "111",
            "TELEGRAM_API_HASH1": "hash-one",
            "TELEGRAM_SESSION1": "session-one",
            "OBUNA2": "9002",
            "TELEGRAM_API_ID2": "222",
            "TELEGRAM_API_HASH2": "hash-two",
            # SESSION2 ataylab yo'q — qisman akkaunt ulanmasligi kerak.
        }
        with patch.dict(os.environ, env, clear=False):
            loaded = config._load_subscriber_accounts()
        self.assertEqual(set(loaded), {8265468282})
        self.assertEqual(loaded[8265468282]["client_idx"], 1001)
        self.assertEqual(loaded[8265468282]["session"], "session-one")

    def test_subscriber_sessions_are_not_in_group_account_list(self):
        old = config.SUBSCRIBER_ACCOUNTS
        try:
            config.SUBSCRIBER_ACCOUNTS = {
                8265468282: {"number": 1, "api_id": "111", "api_hash": "h", "session": "s", "client_idx": 1001}
            }
            self.assertNotIn(1001, telegram_mtproto.account_indices())
            self.assertEqual(telegram_mtproto._get_account(1001)["session"], "s")
        finally:
            config.SUBSCRIBER_ACCOUNTS = old


class AdOwnershipTests(unittest.TestCase):
    def test_subscriber_only_sees_and_owns_their_ads(self):
        original = storage._data["ads"]
        try:
            storage._data["ads"] = {
                "a": {"id": "a", "created_by": 8265468282, "account_idx": 1001},
                "b": {"id": "b", "created_by": 9002, "account_idx": 1002},
            }
            self.assertEqual([a["id"] for a in ads._visible_ads(8265468282)], ["a"])
            self.assertTrue(ads._owns_ad(8265468282, storage.get_ad("a")))
            self.assertFalse(ads._owns_ad(8265468282, storage.get_ad("b")))
            with patch.object(config, "ADMIN_IDS", {777}):
                self.assertEqual(len(ads._visible_ads(777)), 2)
                self.assertTrue(ads._owns_ad(777, storage.get_ad("b")))
        finally:
            storage._data["ads"] = original


if __name__ == "__main__":
    unittest.main()
