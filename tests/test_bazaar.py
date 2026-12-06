"""Offline unit tests for the hourly Bazaar Price Monitor."""

from __future__ import annotations

import unittest
from unittest.mock import MagicMock

import bazaar_monitor
import config
import discord_notifier
import main


class BazaarMonitorTests(unittest.TestCase):
    def test_undercut_and_deadband_logic(self) -> None:
        # Item 1: market 10,000 -> recommended 9,800 (-2%). Deadband 1% = [9,702, 9,898]
        # Item 2: market 10,000 -> recommended 9,800. Bazaar 9,850 is within 1% -> OK (not flagged)
        # Item 3: market 10,000 -> recommended 9,800. Bazaar 9,500 is below 9,702 -> RAISE
        bazaar_items = [
            {"id": 101, "name": "Overpriced Item", "quantity": 10, "price": 10_200},
            {"id": 102, "name": "Deadband Item", "quantity": 5, "price": 9_850},
            {"id": 103, "name": "Underpriced Item", "quantity": 20, "price": 9_500},
        ]
        market_prices = {101: 10_000, 102: 10_000, 103: 10_000}

        report = bazaar_monitor.evaluate_bazaar_listings(bazaar_items, market_prices)
        self.assertEqual(report["total_listings"], 3)
        self.assertEqual(report["lower_count"], 1)
        self.assertEqual(report["raise_count"], 1)
        self.assertEqual(report["ok_count"], 1)
        self.assertEqual(len(report["flagged"]), 2)

        by_id = {row["item_id"]: row for row in report["flagged"]}
        self.assertEqual(by_id[101]["action"], "LOWER")
        self.assertEqual(by_id[101]["recommended_price"], 9_800)
        self.assertEqual(by_id[103]["action"], "RAISE")
        self.assertEqual(by_id[103]["recommended_price"], 9_800)
        self.assertNotIn(102, by_id)

    def test_empty_bazaar_skips_market_lookups_and_alerts(self) -> None:
        mock_client = MagicMock()
        mock_client.fetch_user_bazaar.return_value = {
            "ok": True,
            "exists": True,
            "is_open": True,
            "items": [],
            "error": None,
        }

        report = bazaar_monitor.run_bazaar_check(mock_client)
        self.assertTrue(report["ok"])
        self.assertEqual(report["total_listings"], 0)
        self.assertEqual(report["flagged"], [])
        self.assertEqual(report["api_lookups"], 0)
        mock_client.fetch_item_market_lowest.assert_not_called()

        sess = MagicMock()
        dn = discord_notifier.DiscordNotifier(
            webhook_url="https://example.invalid/hook", user_id="12345", session=sess
        )
        self.assertFalse(dn.send_bazaar_reprice_alert(report))
        sess.post.assert_not_called()

    def test_prefetched_cache_reuse_and_deduplication(self) -> None:
        mock_client = MagicMock()
        mock_client.fetch_user_bazaar.return_value = {
            "ok": True,
            "exists": True,
            "is_open": True,
            "items": [
                {"id": 282, "name": "African Violet", "quantity": 10, "price": 62_000},
                {"id": 999, "name": "Custom Item", "quantity": 2, "price": 50_000},
                {"id": 999, "name": "Custom Item", "quantity": 3, "price": 51_000},
            ],
            "error": None,
        }
        mock_client.fetch_item_market_lowest.return_value = {"item_id": 999, "lowest_price": 40_000}

        prefetched = {282: {"item_id": 282, "lowest_price": 59_000}}
        report = bazaar_monitor.run_bazaar_check(mock_client, prefetched_items=prefetched)

        self.assertTrue(report["ok"])
        # Item 282 reused from prefetched; Item 999 fetched only ONCE despite 2 rows
        self.assertEqual(report["api_lookups"], 1)
        mock_client.fetch_item_market_lowest.assert_called_once_with(999)
        self.assertEqual(report["lower_count"], 3)

    def test_consolidated_discord_embed_standard_and_cooldown(self) -> None:
        sess = MagicMock()
        resp = MagicMock()
        resp.status_code = 204
        sess.post.return_value = resp
        dn = discord_notifier.DiscordNotifier(
            webhook_url="https://example.invalid/hook", user_id="999888777", session=sess
        )
        self.assertEqual(config.ALERT_COOLDOWNS["bazaar_reprice"], 3300)

        report = {
            "ok": True,
            "total_listings": 2,
            "lower_count": 1,
            "raise_count": 1,
            "flagged": [
                {
                    "item_id": 282,
                    "name": "African Violet",
                    "quantity": 68,
                    "current_price": 62_200,
                    "lowest_market_price": 59_000,
                    "recommended_price": 57_820,
                    "action": "LOWER",
                },
                {
                    "item_id": 617,
                    "name": "Banana Orchid",
                    "quantity": 42,
                    "current_price": 8_000,
                    "lowest_market_price": 9_000,
                    "recommended_price": 8_820,
                    "action": "RAISE",
                },
            ],
        }

        sent1 = dn.send_bazaar_reprice_alert(report)
        sent2 = dn.send_bazaar_reprice_alert(report)
        self.assertTrue(sent1)
        self.assertFalse(sent2)  # Suppressed by 55m cooldown

        payload = sess.post.call_args.kwargs["json"]
        self.assertNotIn("content", payload)  # Non-urgent: no user ping
        desc = payload["embeds"][0]["description"]
        self.assertIn("African Violet", desc)
        self.assertIn("LOWER", desc)
        self.assertIn("RAISE", desc)
        self.assertIn("$57,820", desc)

    def test_hourly_interval_gating_and_landing_deferral(self) -> None:
        self.assertEqual(config.BAZAAR_POLL_SECONDS, 3600)
        in_torn = {"travel": {"is_flying": False, "time_left": 0}}
        landing_soon = {"travel": {"is_flying": True, "time_left": 120}}

        self.assertTrue(main.should_run_bazaar_poll(None, 100.0, in_torn))
        self.assertFalse(main.should_run_bazaar_poll(100.0, 1900.0, in_torn))
        self.assertTrue(main.should_run_bazaar_poll(100.0, 3700.0, in_torn))
        # Defer during final 180s landing approach
        self.assertFalse(main.should_run_bazaar_poll(None, 100.0, landing_soon))
        self.assertFalse(main.should_run_bazaar_poll(100.0, 5000.0, landing_soon))

    def test_bazaar_deferred_while_traveling_or_abroad_and_alert_guarded(self) -> None:
        flying = {"travel": {"destination": "UAE", "is_in_torn": False, "is_flying": True, "time_left": 1800}}
        abroad = {"travel": {"destination": "UAE", "is_in_torn": False, "is_abroad": True, "time_left": 0}}
        in_torn = {"travel": {"destination": "Torn", "is_in_torn": True, "is_flying": False, "time_left": 0}}

        # Even if 1 hour elapsed, defer while traveling or abroad
        self.assertFalse(main.should_run_bazaar_poll(None, 100.0, flying))
        self.assertFalse(main.should_run_bazaar_poll(100.0, 5000.0, flying))
        self.assertFalse(main.should_run_bazaar_poll(100.0, 5000.0, abroad))
        # Immediately runs when back in Torn
        self.assertTrue(main.should_run_bazaar_poll(100.0, 5000.0, in_torn))

        # Alert guard inside evaluate_and_notify()
        sess = MagicMock()
        resp = MagicMock()
        resp.status_code = 204
        sess.post.return_value = resp
        dn = discord_notifier.DiscordNotifier(
            webhook_url="https://example.invalid/hook", user_id="999888777", session=sess
        )
        flagged_report = {
            "ok": True,
            "total_listings": 1,
            "lower_count": 1,
            "raise_count": 0,
            "flagged": [
                {
                    "item_id": 282,
                    "name": "African Violet",
                    "quantity": 10,
                    "current_price": 62_000,
                    "lowest_market_price": 59_000,
                    "recommended_price": 57_820,
                    "action": "LOWER",
                }
            ],
        }
        profile_away = {
            "profile": {"status": {"state": "Okay"}},
            "travel": {"destination": "UAE", "is_in_torn": False, "is_flying": True, "time_left": 1800},
            "money": {"wallet": 0, "city_bank": {"amount": 500_000_000, "is_matured": False}},
            "cooldowns": {"medical": 10_000, "max_medical": 21_600},
            "bars": {"life": {"current": 500, "maximum": 1000}},
        }
        self.assertNotIn(
            "bazaar_reprice",
            dn.evaluate_and_notify(profile_away, {"sets": {}, "blood_bags": {}}, {"ok": True}, bazaar_report=flagged_report),
        )
        profile_home = {
            **profile_away,
            "travel": {"destination": "Torn", "is_in_torn": True, "is_flying": False, "time_left": 0},
        }
        self.assertIn(
            "bazaar_reprice",
            dn.evaluate_and_notify(profile_home, {"sets": {}, "blood_bags": {}}, {"ok": True}, bazaar_report=flagged_report),
        )


if __name__ == "__main__":
    unittest.main()
