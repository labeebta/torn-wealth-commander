"""Offline unit tests for Bank 24h/1h heads-ups, Museum Flight $/min, Ready Sets, Faction Vault, and Weekly ETA."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock

import arbitrage
import config
import discord_notifier
import local_state
import main
import torn_client
import yata_client


def _mock_notifier() -> tuple[discord_notifier.DiscordNotifier, MagicMock]:
    sess = MagicMock()
    resp = MagicMock()
    resp.status_code = 204
    sess.post.return_value = resp
    dn = discord_notifier.DiscordNotifier(
        webhook_url="https://example.invalid/hook", user_id="555666777", session=sess
    )
    return dn, sess


def _bank_profile(
    bank_amount: int,
    bank_until: int,
    bank_time_left: int,
    is_matured: bool = False,
    faction_vault: int = 12_000_000,
    wallet: int = 500_000,
) -> dict:
    return {
        "fetched_at": 1_800_000_000,
        "profile": {"id": 100001, "name": "TestPlayer", "level": 36, "status": {"state": "Okay"}},
        "bars": {"energy": {"current": 50, "maximum": 100}, "nerve": {"current": 10, "maximum": 74}, "life": {"current": 500, "maximum": 1000}},
        "cooldowns": {"drug": 1000, "medical": 21600, "max_medical": 21600},
        "money": {
            "wallet": wallet,
            "faction_vault": faction_vault,
            "vault": 0,
            "cayman_bank": 0,
            "faction": {"money": faction_vault},
            "city_bank": {
                "amount": bank_amount,
                "until": bank_until,
                "time_left": bank_time_left,
                "is_matured": is_matured,
            },
        },
        "networth": {"total": 1_200_000_000},
        "travel": {"destination": "Torn", "is_in_torn": True, "time_left": 0},
        "organized_crime": {"active": False, "suppress_overseas_alerts": False},
    }


class BankHeadsUpAndFactionVaultTests(unittest.TestCase):
    def test_extract_faction_vault_handles_dict_and_nulls(self) -> None:
        self.assertEqual(torn_client.extract_faction_vault({"faction": {"money": 12_000_000}}), 12_000_000)
        self.assertEqual(torn_client.extract_faction_vault({"faction": None}), 0)
        self.assertEqual(torn_client.extract_faction_vault({"faction": {"money": None}}), 0)
        self.assertEqual(torn_client.extract_faction_vault(None), 0)

    def test_24h_and_1h_headsup_fire_once_per_term_with_faction_vault(self) -> None:
        dn, sess = _mock_notifier()
        arb = {"sets": {}, "blood_bags": {}}
        yata = {"ok": True, "high_stock_alerts": []}

        term1 = 1_800_100_000
        # 25 hours left -> no bank alert
        self.assertEqual(dn.evaluate_and_notify(_bank_profile(900_000_000, term1, 90_000), arb, yata), [])

        # 20 hours left -> 24h standard heads-up (no user ping), includes Faction Vault
        sent_24 = dn.evaluate_and_notify(_bank_profile(900_000_000, term1, 72_000, faction_vault=12_000_000), arb, yata)
        self.assertIn("bank_headsup_24h", sent_24)
        payload_24 = sess.post.call_args.kwargs["json"]
        self.assertNotIn("content", payload_24)
        self.assertIn("$12,000,000", payload_24["embeds"][0]["description"])

        # Repeat inside 24h window -> suppressed for same term1
        self.assertEqual(dn.evaluate_and_notify(_bank_profile(900_000_000, term1, 40_000), arb, yata), [])

        # 45 minutes left -> 1h urgent ping, includes Faction Vault
        sent_1 = dn.evaluate_and_notify(_bank_profile(900_000_000, term1, 2_700, faction_vault=15_500_000), arb, yata)
        self.assertIn("bank_headsup_1h", sent_1)
        payload_1 = sess.post.call_args.kwargs["json"]
        self.assertEqual(payload_1["content"], "<@555666777>")
        self.assertIn("$15,500,000", payload_1["embeds"][0]["description"])
        # Repeat inside 1h window -> suppressed for same term1
        self.assertEqual(dn.evaluate_and_notify(_bank_profile(900_000_000, term1, 1_200), arb, yata), [])

        # New 2-week term2 -> 24h heads-up fires again cleanly
        term2 = 1_801_300_000
        self.assertIn("bank_headsup_24h", dn.evaluate_and_notify(_bank_profile(950_000_000, term2, 50_000), arb, yata))

        # Matured -> urgent ping still works
        self.assertIn("bank_matured", dn.evaluate_and_notify(_bank_profile(950_000_000, term2, 0, is_matured=True), arb, yata))


class SmartFlightMuseumPointsPPMTests(unittest.TestCase):
    def test_museum_points_ppm_math_and_lowest_owned_priority(self) -> None:
        now = 1_800_000_000
        yata_data = yata_client.YataClient().parse_payload(
            {
                "stocks": {
                    "uae": {"update": now - 20, "stocks": [{"id": 385, "name": "Tribulus Omanense", "quantity": 5000, "cost": 6000}]},
                    "mex": {"update": now - 20, "stocks": [{"id": 260, "name": "Dahlia", "quantity": 5000, "cost": 300}]},
                    "can": {"update": now - 20, "stocks": [{"id": 261, "name": "Wolverine Plushie", "quantity": 5000, "cost": 20}]},
                }
            },
            now=now,
        )
        # points = $33,000:
        # Flower effective value = (10 * 33000) / 11 = $30,000
        #   Mexico Dahlia: (30000 - 300) * 29 = 861,300 / 34m (Airstrip RT) = 25,332.4 $/min
        # Plushie effective value = (10 * 33000) / 13 = $25,384.62
        #   Canada Wolverine: (25384.62 - 20) * 29 = 735,574 / 54m = 13,621.7 $/min
        #   UAE Tribulus (owned 10): after owned 0 items
        owned = {260: 0, 261: 0, 385: 10}
        rec = yata_client.recommend_smart_flights(
            yata_data, owned, points_market_price=33_000, travel_method="Airstrip", travel_capacity=29
        )
        self.assertEqual(rec["valuation_mode"], "museum_points")
        self.assertEqual(rec["top_pick"]["country_code"], "mex")
        self.assertAlmostEqual(rec["top_pick"]["effective_unit_value"], 30_000.0, places=2)
        self.assertEqual(rec["top_pick"]["est_profit_per_trip"], 861_300)
        self.assertEqual(rec["top_pick"]["est_profit_per_minute"], 25332.4)

        self.assertEqual(rec["runner_ups"][0]["country_code"], "can")
        self.assertAlmostEqual(rec["runner_ups"][0]["effective_unit_value"], round((10 * 33_000) / 13, 2), places=2)
        self.assertEqual(rec["runner_ups"][1]["country_code"], "uae")


class MuseumReadySetsTests(unittest.TestCase):
    def test_complete_plushie_and_flower_sets_detection_and_alert(self) -> None:
        owned = {pid: 2 for pid in config.PLUSHIES.keys()}
        owned[186] = 1  # bottleneck = 1 complete plushie set
        for fid in config.FLOWERS.keys():
            owned[fid] = 3
        owned[260] = 0  # missing 1 flower -> 0 complete flower sets

        ready = arbitrage.calculate_ready_museum_sets(owned, point_price=33_000)
        self.assertTrue(ready["has_ready_sets"])
        self.assertEqual(ready["complete_plushie_sets"], 1)
        self.assertEqual(ready["complete_flower_sets"], 0)
        self.assertEqual(ready["total_points"], 10)
        self.assertEqual(ready["points_market_value"], 330_000)

        dn, sess = _mock_notifier()
        self.assertEqual(config.ALERT_COOLDOWNS["museum_sets_ready"], 43_200)
        self.assertTrue(dn.send_museum_sets_ready_alert(ready))
        self.assertFalse(dn.send_museum_sets_ready_alert(ready))  # 12h cooldown
        self.assertNotIn("content", sess.post.call_args.kwargs["json"])

    def test_museum_arbitrage_and_ready_sets_suppressed_when_not_in_torn(self) -> None:
        arb_profit = {
            "sets": {
                "plushie_set": {
                    "label": "Plushie Set (13 items)",
                    "total_buy_cost": 300_000,
                    "points_payout_value": 330_000,
                    "net_profit": 30_000,
                    "roi_pct": 10.0,
                    "max_sets_at_lowest": 2,
                    "is_profitable": True,
                }
            },
            "blood_bags": {},
        }
        ready_sets = {
            "has_ready_sets": True,
            "complete_plushie_sets": 1,
            "complete_flower_sets": 0,
            "total_points": 10,
            "points_market_value": 330_000,
        }
        yata_empty = {"ok": True, "high_stock_alerts": []}

        # Traveling -> both arbitrage and ready_sets suppressed
        flying_profile = {
            "profile": {"status": {"state": "Traveling"}},
            "travel": {"destination": "China", "time_left": 1800, "is_in_torn": False, "is_flying": True},
            "money": {"wallet": 0, "city_bank": {"amount": 500_000_000, "is_matured": False}},
            "cooldowns": {"medical": 10_000, "max_medical": 21_600},
            "bars": {"life": {"current": 500, "maximum": 1000}},
        }
        dn_fly, _ = _mock_notifier()
        sent_fly = dn_fly.evaluate_and_notify(
            flying_profile, arb_profit, yata_empty, ready_museum_sets=ready_sets
        )
        self.assertNotIn("arbitrage_plushie_set", sent_fly)
        self.assertNotIn("museum_sets_ready", sent_fly)

        # Abroad -> also suppressed
        abroad_profile = {
            **flying_profile,
            "profile": {"status": {"state": "Okay"}},
            "travel": {"destination": "China", "time_left": 0, "is_in_torn": False, "is_abroad": True},
        }
        sent_abroad = dn_fly.evaluate_and_notify(
            abroad_profile, arb_profit, yata_empty, ready_museum_sets=ready_sets
        )
        self.assertNotIn("arbitrage_plushie_set", sent_abroad)
        self.assertNotIn("museum_sets_ready", sent_abroad)

        # Back in Torn -> fires both normally
        torn_profile = {
            **flying_profile,
            "profile": {"status": {"state": "Okay"}},
            "travel": {"destination": "Torn", "time_left": 0, "is_in_torn": True},
        }
        sent_torn = dn_fly.evaluate_and_notify(
            torn_profile, arb_profit, yata_empty, ready_museum_sets=ready_sets
        )
        self.assertIn("arbitrage_plushie_set", sent_torn)
        self.assertIn("museum_sets_ready", sent_torn)


class WeeklyWealthReportTests(unittest.TestCase):
    def test_weekly_eta_includes_faction_vault_and_7day_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "local_state.json"
            store1 = local_state.LocalStateStore(state_path)
            t0 = 1_800_000_000

            self.assertTrue(main.should_run_weekly_poll(store1, now_ts=t0))
            p0 = _bank_profile(800_000_000, t0 + 500_000, 500_000, faction_vault=10_000_000, wallet=1_000_000)
            rep0 = store1.build_weekly_wealth_report(p0, now_ts=t0, persist=True)
            self.assertFalse(rep0["has_baseline"])
            self.assertEqual(rep0["faction_vault"], 10_000_000)
            self.assertEqual(rep0["total_tracked_cash"], 811_000_000)
            self.assertEqual(rep0["eta_date"], "Collecting baseline — first ETA next week")

            # Restart simulation: new LocalStateStore instance blocks run before 7 days
            store2 = local_state.LocalStateStore(state_path)
            self.assertFalse(main.should_run_weekly_poll(store2, now_ts=t0 + 3 * 86_400))
            self.assertTrue(main.should_run_weekly_poll(store2, now_ts=t0 + 7 * 86_400))

            # Bank +80M, Faction Vault +20M -> +100M total liquid cash gained over 1 week
            t1 = t0 + 7 * 86_400
            p1 = _bank_profile(880_000_000, t1 + 500_000, 500_000, faction_vault=30_000_000, wallet=1_000_000)
            rep1 = store2.build_weekly_wealth_report(p1, now_ts=t1, persist=True)
            self.assertTrue(rep1["has_baseline"])
            self.assertEqual(rep1["faction_vault"], 30_000_000)
            self.assertEqual(rep1["total_tracked_cash"], 911_000_000)
            self.assertEqual(rep1["weekly_bank_gain"], 80_000_000)
            self.assertEqual(rep1["weekly_cash_gain"], 100_000_000)
            self.assertEqual(rep1["avg_weekly_velocity"], 100_000_000.0)
            self.assertEqual(rep1["weeks_remaining"], 11.2)
            self.assertRegex(rep1["eta_date"], r"^\d{4}-\d{2}-\d{2}$")

            dn, sess = _mock_notifier()
            self.assertTrue(dn.send_weekly_wealth_report(rep1))
            self.assertNotIn("content", sess.post.call_args.kwargs["json"])
            desc = sess.post.call_args.kwargs["json"]["embeds"][0]["description"]
            self.assertIn("Faction Vault", desc)
            self.assertIn("$30,000,000", desc)
            self.assertIn("+$100,000,000", desc)


if __name__ == "__main__":
    unittest.main()
