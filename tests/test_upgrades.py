"""Offline unit tests for split polling, OC monitoring, strict blood draw, and bag tracking."""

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


def _base_profile(
    *,
    destination: str = "Torn",
    is_in_torn: bool = True,
    is_flying: bool = False,
    is_abroad: bool = False,
    travel_time_left: int = 0,
    status_state: str = "Okay",
    life_curr: int = 1842,
    life_max: int = 1842,
    med_cd: int = 0,
    max_med_cd: int = 21600,
    wallet: int = 500_000,
    bank_amount: int = 800_000_000,
    bank_matured: bool = False,
    oc: dict | None = None,
) -> dict:
    return {
        "fetched_at": 1_800_000_000,
        "profile": {
            "id": 100001,
            "name": "TestPlayer",
            "level": 36,
            "status": {"state": status_state, "description": status_state},
        },
        "bars": {
            "energy": {"current": 50, "maximum": 100},
            "nerve": {"current": 20, "maximum": 74},
            "life": {"current": life_curr, "maximum": life_max},
        },
        "cooldowns": {
            "drug": 0,
            "medical": med_cd,
            "booster": 0,
            "max_medical": max_med_cd,
            "medical_allows_blood_draw": (med_cd == 0 or med_cd + 3600 <= max_med_cd),
        },
        "money": {
            "wallet": wallet,
            "city_bank": {
                "amount": bank_amount,
                "time_left": 0 if bank_matured else 100_000,
                "is_matured": bank_matured,
            },
        },
        "travel": {
            "destination": destination,
            "time_left": travel_time_left,
            "is_in_torn": is_in_torn,
            "is_flying": is_flying,
            "is_abroad": is_abroad,
            "is_landing_soon": 0 < travel_time_left <= 60,
        },
        "organized_crime": oc or {"ok": True, "active": False, "suppress_overseas_alerts": False},
    }


def _mock_notifier() -> tuple[discord_notifier.DiscordNotifier, MagicMock]:
    sess = MagicMock()
    resp = MagicMock()
    resp.status_code = 204
    sess.post.return_value = resp
    dn = discord_notifier.DiscordNotifier(
        webhook_url="https://example.invalid/webhook",
        user_id="999888777",
        session=sess,
    )
    return dn, sess


class SplitIntervalTests(unittest.TestCase):
    def test_rate_limit_and_avg_rpm(self) -> None:
        self.assertEqual(config.TORN_MAX_REQ_PER_MIN, 20)
        self.assertEqual(config.USER_POLL_SECONDS, 120)
        self.assertEqual(config.MARKET_POLL_SECONDS, 600)
        rpm = main.estimate_average_rpm()
        self.assertLessEqual(rpm["total_rpm"], 6.0)

    def test_landing_window_shortens_poll_and_defers_markets(self) -> None:
        in_torn = _base_profile()
        self.assertEqual(main.compute_next_user_poll_interval(in_torn), 120)

        flying_far = _base_profile(
            destination="China", is_in_torn=False, is_flying=True, travel_time_left=1000
        )
        self.assertEqual(main.compute_next_user_poll_interval(flying_far), 120)
        self.assertTrue(main.should_run_market_poll(100.0, 700.0, flying_far))

        flying_close = _base_profile(
            destination="China", is_in_torn=False, is_flying=True, travel_time_left=150
        )
        self.assertEqual(main.compute_next_user_poll_interval(flying_close), 30)
        # Defer heavy market scan during final 180s approach
        self.assertFalse(main.should_run_market_poll(100.0, 750.0, flying_close))


class OrganizedCrimeTests(unittest.TestCase):
    def test_parse_organized_crime_windows(self) -> None:
        now = 1_800_000_000
        payload = {
            "organizedCrime": {
                "id": 100,
                "name": "Plucking the Lotus Petal",
                "difficulty": 4,
                "status": "Planning",
                "executed_at": None,
                "ready_at": now + 1500,  # 25 minutes away
            }
        }
        oc = torn_client.parse_organized_crime(payload, now=now)
        self.assertTrue(oc["active"])
        self.assertTrue(oc["is_imminent"])
        self.assertTrue(oc["is_no_fly_window"])
        self.assertTrue(oc["suppress_overseas_alerts"])

        payload_3h30m = {"organizedCrime": {**payload["organizedCrime"], "ready_at": now + 12600}}
        oc_3h30 = torn_client.parse_organized_crime(payload_3h30m, now=now)
        self.assertFalse(oc_3h30["is_imminent"])
        self.assertFalse(oc_3h30["is_no_fly_window"])
        self.assertTrue(oc_3h30["suppress_overseas_alerts"])  # <= 4h suppresses flights

    def test_oc_alerts_and_overseas_suppression(self) -> None:
        dn, sess = _mock_notifier()
        yata_high = {
            "ok": True,
            "high_stock_alerts": [
                {
                    "country_name": "China",
                    "name": "Peony",
                    "quantity": 500,
                    "cost": 5000,
                    "age_seconds": 30,
                }
            ],
        }
        arb = {"sets": {}, "blood_bags": {}}

        # 2.5h to OC -> No-Fly urgent ping AND overseas stock alert suppressed
        oc_nofly = {
            "ok": True,
            "active": True,
            "name": "Lotus",
            "status": "Planning",
            "time_left": 9000,
            "is_no_fly_window": True,
            "is_imminent": False,
            "suppress_overseas_alerts": True,
        }
        sent = dn.evaluate_and_notify(_base_profile(med_cd=21600, oc=oc_nofly), arb, yata_high)
        self.assertIn("oc_no_fly", sent)
        self.assertNotIn("overseas_stock", sent)
        self.assertEqual(sess.post.call_args_list[0].kwargs["json"]["content"], "<@999888777>")

        # > 4h to OC -> overseas stock alert fires normally
        dn2, _ = _mock_notifier()
        oc_far = {
            "ok": True,
            "active": True,
            "name": "Lotus",
            "status": "Planning",
            "time_left": 20000,
            "is_no_fly_window": False,
            "is_imminent": False,
            "suppress_overseas_alerts": False,
        }
        sent2 = dn2.evaluate_and_notify(_base_profile(med_cd=21600, oc=oc_far), arb, yata_high)
        self.assertIn("overseas_stock", sent2)
        self.assertNotIn("oc_no_fly", sent2)

        # <= 30m to OC -> OC Imminent urgent ping
        dn3, _ = _mock_notifier()
        oc_imm = {
            "ok": True,
            "active": True,
            "name": "Lotus",
            "status": "Planning",
            "time_left": 1200,
            "is_no_fly_window": True,
            "is_imminent": True,
            "suppress_overseas_alerts": True,
        }
        sent3 = dn3.evaluate_and_notify(_base_profile(med_cd=21600, oc=oc_imm), arb, yata_high)
        self.assertIn("oc_imminent", sent3)


class StrictBloodAndBagTests(unittest.TestCase):
    def test_max_med_cd_perk_parsing(self) -> None:
        perks = {"faction": ["+ 3 hours maximum medical cooldown", "+ 6 travel item capacity"]}
        self.assertEqual(torn_client._compute_max_medical_cooldown(perks), 21600 + 10800)

    def test_strict_blood_extraction_all_three_conditions(self) -> None:
        arb = {"sets": {}, "blood_bags": {}}
        yata_empty = {"ok": True, "high_stock_alerts": []}

        # Fail 1: Life below safe threshold (< 50%)
        dn, _ = _mock_notifier()
        self.assertNotIn(
            "med_cooldown_zero",
            dn.evaluate_and_notify(_base_profile(life_curr=700, life_max=1842, med_cd=0), arb, yata_empty),
        )
        # Fail 2: Not in Torn or Hospital
        self.assertNotIn(
            "med_cooldown_zero",
            dn.evaluate_and_notify(_base_profile(destination="China", is_in_torn=False, med_cd=0), arb, yata_empty),
        )
        self.assertNotIn(
            "med_cooldown_zero",
            dn.evaluate_and_notify(_base_profile(status_state="Hospital", med_cd=0), arb, yata_empty),
        )
        # Fail 3: Med cooldown too high to fit +3600s
        self.assertNotIn(
            "med_cooldown_zero",
            dn.evaluate_and_notify(_base_profile(med_cd=18500, max_med_cd=21600), arb, yata_empty),
        )
        # Pass: In Torn & Okay + 100% Life + med_cd + 3600 <= max_med_cd
        self.assertIn(
            "med_cooldown_zero",
            dn.evaluate_and_notify(_base_profile(med_cd=18000, max_med_cd=21600), arb, yata_empty),
        )

    def test_local_state_auto_decrement_and_low_bag_alert(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = local_state.LocalStateStore(Path(tmpdir) / "local_state.json")
            store.set_empty_blood_bags(15)

            # First observation: full life, 0 med cd
            p1 = _base_profile(life_curr=1842, life_max=1842, med_cd=0)
            p1["fetched_at"] = 1_800_000_000
            res1 = store.record_observation_and_detect_draw(p1)
            self.assertFalse(res1["draw_detected"])
            self.assertEqual(res1["empty_blood_bags"], 15)

            # Second observation 120s later: med jumped to ~3480s, life dropped ~30% (1842 -> 1290)
            p2 = _base_profile(life_curr=1290, life_max=1842, med_cd=3480)
            p2["fetched_at"] = 1_800_000_120
            res2 = store.record_observation_and_detect_draw(p2)
            self.assertTrue(res2["draw_detected"])
            self.assertEqual(res2["empty_blood_bags"], 14)
            self.assertTrue(res2["low_stock"])

            # Alert fires for < 15 bags
            dn, _ = _mock_notifier()
            sent = dn.evaluate_and_notify(
                p2,
                {"sets": {}, "blood_bags": {"empty_bag_price": 17900}},
                {"ok": True, "high_stock_alerts": []},
                bag_state=res2,
            )
            self.assertIn("low_empty_blood_bags", sent)


class RegressionTests(unittest.TestCase):
    def test_existing_features_preserved(self) -> None:
        self.assertFalse(config.ENABLE_RACING)
        self.assertEqual(config.TORN_MAX_REQ_PER_MIN, 20)
        self.assertEqual(config.MARKET_CACHE_TTL_SECONDS, 30)
        gi = Path(config.BASE_DIR / ".gitignore").read_text(encoding="utf-8").splitlines()
        self.assertIn(".env", [x.strip() for x in gi])
        self.assertIn("local_state.json", [x.strip() for x in gi])

        # Bank matured + single wallet mug guard still fire
        dn, _ = _mock_notifier()
        sent = dn.evaluate_and_notify(
            _base_profile(wallet=6_000_000, bank_matured=True, med_cd=21600),
            {"sets": {}, "blood_bags": {}},
            {"ok": True, "high_stock_alerts": []},
        )
        self.assertIn("wallet_mug_guard", sent)
        self.assertNotIn("wallet_mug_risk", sent)
        self.assertIn("bank_matured", sent)

        # YATA 15m filter & Arbitrage > $15k still intact
        now = 1_800_000_000
        parsed = yata_client.YataClient().parse_payload(
            {"stocks": {"chi": {"update": now - 901, "stocks": [{"id": 274, "name": "Panda Plushie", "quantity": 400, "cost": 400}]}}},
            now=now,
        )
        self.assertEqual(len(parsed["fresh_countries"]), 0)
        self.assertEqual(len(parsed["stale_countries"]), 1)

        flower_ids = list(config.FLOWERS.keys())
        mkt = {
            "points": {"lowest_price": 12_600},
            "items": {fid: {"name": config.FLOWERS[fid]["name"], "lowest_price": 10_000, "lowest_amount": 3} for fid in flower_ids},
        }
        flower_arb = arbitrage.calculate_museum_set_arbitrage("flower_set", mkt)
        self.assertTrue(flower_arb["is_profitable"])
        self.assertEqual(flower_arb["item_market_net_sell_value"], 104_500)
        self.assertEqual(flower_arb["museum_vs_market_premium"], 21_500)

        bb = arbitrage.calculate_blood_bag_summary(
            {
                "items": {
                    config.EMPTY_BLOOD_BAG_ID: {"lowest_price": 18_000},
                    735: {"lowest_price": 30_000},
                }
            }
        )
        self.assertEqual(bb["best_bag"]["gross_spread"], 12_000)
        self.assertEqual(bb["best_bag"]["market_net_spread"], 10_500)

    def test_landed_abroad_suppressed_in_hospital_and_cooldown_600s(self) -> None:
        self.assertEqual(config.ALERT_COOLDOWNS["landed_abroad"], 600)
        dn, _ = _mock_notifier()
        arb = {"sets": {}, "blood_bags": {}}
        yata_empty = {"ok": True, "high_stock_alerts": []}

        abroad_hosp = _base_profile(
            destination="China", is_in_torn=False, is_abroad=True, status_state="Hospital", med_cd=21600
        )
        self.assertNotIn("landed_abroad", dn.evaluate_and_notify(abroad_hosp, arb, yata_empty))

        abroad_jail = _base_profile(
            destination="China", is_in_torn=False, is_abroad=True, status_state="jail", med_cd=21600
        )
        self.assertNotIn("landed_abroad", dn.evaluate_and_notify(abroad_jail, arb, yata_empty))

        abroad_ok = _base_profile(
            destination="China", is_in_torn=False, is_abroad=True, status_state="Okay", med_cd=21600
        )
        self.assertIn("landed_abroad", dn.evaluate_and_notify(abroad_ok, arb, yata_empty))
        # Repeat immediately should be suppressed by the 600s cooldown
        self.assertNotIn("landed_abroad", dn.evaluate_and_notify(abroad_ok, arb, yata_empty))


if __name__ == "__main__":
    unittest.main()
