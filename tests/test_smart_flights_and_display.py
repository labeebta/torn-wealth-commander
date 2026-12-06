"""Offline unit tests for stock-aware smart flights and daily Display Case collector."""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

import config
import discord_notifier
import display_collector
import local_state
import main
import torn_client
import yata_client


class SmartFlightTests(unittest.TestCase):
    def test_skips_surplus_and_recommends_lowest_owned(self) -> None:
        now = 1_800_000_000
        yata_data = yata_client.YataClient().parse_payload(
            {
                "stocks": {
                    "chi": {
                        "update": now - 60,
                        "stocks": [{"id": 276, "name": "Peony", "quantity": 6000, "cost": 5000}],
                    },
                    "uae": {
                        "update": now - 30,
                        "stocks": [{"id": 385, "name": "Tribulus Omanense", "quantity": 1500, "cost": 6000}],
                    },
                    "arg": {
                        "update": now - 20,
                        "stocks": [{"id": 271, "name": "Ceibo Flower", "quantity": 2500, "cost": 500}],
                    },
                }
            },
            now=now,
        )

        # User owns 55 Peonies (surplus >= 50), 0 Tribulus Omanense, 12 Ceibo Flower
        owned = {276: 55, 385: 0, 271: 12}
        rec = yata_client.recommend_smart_flights(yata_data, owned, surplus_cap=50)

        self.assertTrue(rec["ok"])
        self.assertTrue(rec["inventory_aware"])
        self.assertEqual(rec["top_pick"]["country_code"], "uae")
        self.assertEqual(rec["top_pick"]["name"], "Tribulus Omanense")
        self.assertEqual(rec["top_pick"]["owned"], 0)
        self.assertEqual(len(rec["runner_ups"]), 1)
        self.assertEqual(rec["runner_ups"][0]["country_code"], "arg")
        skipped_ids = [s["id"] for s in rec["skipped_surplus"]]
        self.assertIn(276, skipped_ids)

    def test_profit_aware_flight_ranking_beats_low_value_zero_owned(self) -> None:
        now = 1_800_000_000
        yata_data = yata_client.YataClient().parse_payload(
            {
                "stocks": {
                    "cay": {
                        "update": now - 20,
                        "stocks": [{"id": 618, "name": "Stingray Plushie", "quantity": 1400, "cost": 400}],
                    },
                    "can": {
                        "update": now - 20,
                        "stocks": [{"id": 261, "name": "Wolverine Plushie", "quantity": 2100, "cost": 20}],
                    },
                    "uae": {
                        "update": now - 30,
                        "stocks": [{"id": 384, "name": "Camel Plushie", "quantity": 500, "cost": 14000}],
                    },
                    "uni": {
                        "update": now - 40,
                        "stocks": [{"id": 267, "name": "Heather", "quantity": 3000, "cost": 5000}],
                    },
                }
            },
            now=now,
        )
        owned = {618: 0, 261: 2, 384: 19, 267: 0}
        rec_std = yata_client.recommend_smart_flights(
            yata_data, owned, points_market_price=33_000, travel_method="Standard"
        )
        self.assertTrue(rec_std["profit_aware"])
        self.assertEqual(rec_std["valuation_mode"], "museum_points")
        self.assertEqual(rec_std["travel_method"], "Standard")
        # Lowest-owned (0) comes first: Cayman (cost $400, 66m RT) vs UK (cost $5000, 302m RT) -> Cayman has higher $/min
        self.assertEqual(rec_std["top_pick"]["country_code"], "cay")
        self.assertEqual(rec_std["runner_ups"][0]["country_code"], "uni")
        self.assertGreater(
            rec_std["top_pick"]["est_profit_per_minute"],
            rec_std["runner_ups"][0]["est_profit_per_minute"],
        )

        rec_air = yata_client.recommend_smart_flights(
            yata_data, owned, points_market_price=33_000, travel_method="Airstrip"
        )
        self.assertEqual(rec_air["travel_method"], "Airstrip")
        self.assertGreater(
            rec_air["top_pick"]["est_profit_per_minute"],
            rec_std["top_pick"]["est_profit_per_minute"],
        )

        # Discord alert includes Museum Set Est., /trip, and /min
        sess = MagicMock()
        resp = MagicMock()
        resp.status_code = 204
        sess.post.return_value = resp
        dn = discord_notifier.DiscordNotifier(
            webhook_url="https://example.invalid/hook", user_id="123456", session=sess
        )
        self.assertTrue(dn.send_smart_flight_alert(rec_std))
        desc = sess.post.call_args.kwargs["json"]["embeds"][0]["description"]
        self.assertIn("Museum Set Est.", desc)
        self.assertIn("/trip", desc)
        self.assertIn("/min", desc)

    def test_smart_flight_discord_embed_and_oc_suppression(self) -> None:
        sess = MagicMock()
        resp = MagicMock()
        resp.status_code = 204
        sess.post.return_value = resp
        dn = discord_notifier.DiscordNotifier(
            webhook_url="https://example.invalid/hook", user_id="123456", session=sess
        )

        rec = {
            "ok": True,
            "inventory_aware": True,
            "surplus_cap": 50,
            "top_pick": {
                "country_code": "uae",
                "country_name": "UAE",
                "name": "Tribulus Omanense",
                "owned": 0,
                "quantity": 1500,
                "cost": 6000,
                "age_seconds": 30,
            },
            "runner_ups": [
                {
                    "country_code": "arg",
                    "country_name": "Argentina",
                    "name": "Ceibo Flower",
                    "owned": 12,
                    "quantity": 2500,
                    "cost": 500,
                    "age_seconds": 20,
                }
            ],
            "recommendations": [{"country_code": "uae"}],
            "skipped_surplus": [{"id": 276}],
        }

        profile_ok = {
            "profile": {"status": {"state": "Okay"}},
            "travel": {"destination": "Torn", "is_in_torn": True, "time_left": 0},
            "money": {"wallet": 100_000, "city_bank": {"amount": 100_000_000, "is_matured": False}},
            "cooldowns": {"medical": 10_000, "max_medical": 21_600},
            "bars": {"life": {"current": 500, "maximum": 1000}},
            "organized_crime": {"active": False, "suppress_overseas_alerts": False},
        }
        sent = dn.evaluate_and_notify(
            profile_ok, {"sets": {}, "blood_bags": {}}, {"ok": True}, flight_recommendation=rec
        )
        self.assertIn("overseas_stock", sent)
        payload = sess.post.call_args.kwargs["json"]
        self.assertNotIn("content", payload)
        desc = payload["embeds"][0]["description"]
        self.assertIn("UAE", desc)
        self.assertIn("You own: **0**", desc)
        self.assertIn("Argentina", desc)

        # Suppressed when OC starts within 4 hours
        dn2 = discord_notifier.DiscordNotifier(
            webhook_url="https://example.invalid/hook", user_id="123456", session=MagicMock()
        )
        profile_oc = {
            **profile_ok,
            "organized_crime": {"active": True, "suppress_overseas_alerts": True},
        }
        sent_suppressed = dn2.evaluate_and_notify(
            profile_oc, {"sets": {}, "blood_bags": {}}, {"ok": True}, flight_recommendation=rec
        )
        self.assertNotIn("overseas_stock", sent_suppressed)

    def test_travel_curfew_daytime_before_11pm(self) -> None:
        day_dt = datetime(2026, 11, 30, 14, 0)  # 2:00 PM local
        curfew = yata_client.evaluate_travel_curfew(46, now_dt=day_dt)
        # 46m roundtrip + 5m buffer = 51m -> 2:51 PM
        self.assertEqual(curfew["est_return_time"], "2:51 PM")
        self.assertEqual(curfew["est_return_str"], "Est. back ~2:51 PM")
        self.assertFalse(curfew["misses_curfew"])
        self.assertFalse(curfew["in_sleep_window"])
        self.assertIsNone(curfew["curfew_warning"])

    def test_travel_curfew_evening_misses_11pm_still_ranked_and_warned(self) -> None:
        eve_dt = datetime(2026, 11, 30, 21, 30)  # 9:30 PM local
        curfew_180 = yata_client.evaluate_travel_curfew(180, now_dt=eve_dt)
        # 180m + 5m = 185m -> 12:35 AM -> misses 11:00 PM curfew
        self.assertEqual(curfew_180["est_return_time"], "12:35 AM")
        self.assertTrue(curfew_180["misses_curfew"])
        self.assertFalse(curfew_180["in_sleep_window"])
        self.assertIn("Won't reach Torn by 11:00 PM", curfew_180["curfew_warning"])

        now = 1_800_000_000
        yata_data = yata_client.YataClient().parse_payload(
            {
                "stocks": {
                    "uae": {
                        "update": now - 20,
                        "stocks": [{"id": 384, "name": "Camel Plushie", "quantity": 500, "cost": 14000}],
                    },
                    "cay": {
                        "update": now - 20,
                        "stocks": [{"id": 618, "name": "Stingray Plushie", "quantity": 1000, "cost": 400}],
                    },
                }
            },
            now=now,
        )
        # UAE owned=0 vs Cayman owned=10 -> UAE stays #1 pick despite missing 11 PM curfew (not dropped/reordered)
        owned = {384: 0, 618: 10}
        rec = yata_client.recommend_smart_flights(
            yata_data,
            owned,
            points_market_price=33_000,
            travel_method="Airstrip",
            now_dt=eve_dt,
        )
        self.assertEqual(rec["top_pick"]["country_code"], "uae")
        self.assertTrue(rec["top_pick"]["misses_curfew"])
        self.assertIn("Won't reach Torn by 11:00 PM", rec["top_pick"]["curfew_warning"])
        # Cayman (46m + 5m = 51m -> 10:21 PM) beats 11:00 PM curfew cleanly
        self.assertEqual(rec["runner_ups"][0]["country_code"], "cay")
        self.assertFalse(rec["runner_ups"][0]["misses_curfew"])

        sess = MagicMock()
        resp = MagicMock()
        resp.status_code = 204
        sess.post.return_value = resp
        dn = discord_notifier.DiscordNotifier(
            webhook_url="https://example.invalid/hook", user_id="123456", session=sess
        )
        self.assertTrue(dn.send_smart_flight_alert(rec))
        desc = sess.post.call_args.kwargs["json"]["embeds"][0]["description"]
        self.assertIn("Won't reach Torn by 11:00 PM", desc)
        self.assertIn("Est. back ~", desc)

    def test_travel_curfew_overnight_sleep_window_still_notifies(self) -> None:
        night_dt = datetime(2026, 11, 30, 1, 0)  # 1:00 AM local
        curfew = yata_client.evaluate_travel_curfew(46, now_dt=night_dt)
        self.assertFalse(curfew["misses_curfew"])
        self.assertTrue(curfew["in_sleep_window"])
        self.assertIn("Sleep hours (11 PM–6 AM)", curfew["curfew_warning"])
        self.assertEqual(curfew["est_return_time"], "1:51 AM")

        now = 1_800_000_000
        yata_data = yata_client.YataClient().parse_payload(
            {
                "stocks": {
                    "cay": {
                        "update": now - 15,
                        "stocks": [{"id": 618, "name": "Stingray Plushie", "quantity": 1000, "cost": 400}],
                    }
                }
            },
            now=now,
        )
        rec = yata_client.recommend_smart_flights(
            yata_data,
            {618: 0},
            points_market_price=33_000,
            travel_method="Airstrip",
            now_dt=night_dt,
        )
        self.assertTrue(rec["top_pick"]["in_sleep_window"])

        sess = MagicMock()
        resp = MagicMock()
        resp.status_code = 204
        sess.post.return_value = resp
        dn = discord_notifier.DiscordNotifier(
            webhook_url="https://example.invalid/hook", user_id="123456", session=sess
        )
        profile_ok = {
            "profile": {"status": {"state": "Okay"}},
            "travel": {"destination": "Torn", "is_in_torn": True, "time_left": 0},
            "money": {"wallet": 100_000, "city_bank": {"amount": 100_000_000, "is_matured": False}},
            "cooldowns": {"medical": 10_000, "max_medical": 21_600},
            "bars": {"life": {"current": 500, "maximum": 1000}},
            "organized_crime": {"active": False, "suppress_overseas_alerts": False},
        }
        sent = dn.evaluate_and_notify(
            profile_ok, {"sets": {}, "blood_bags": {}}, {"ok": True}, flight_recommendation=rec
        )
        self.assertIn("overseas_stock", sent)  # Zero quiet-hour suppression
        desc = sess.post.call_args.kwargs["json"]["embeds"][0]["description"]
        self.assertIn("Sleep hours (11 PM–6 AM)", desc)
        self.assertIn("Est. back ~1:51 AM", desc)

    def test_get_next_restock_tick_marks(self) -> None:
        t_12 = yata_client.get_next_restock_tick(datetime(2026, 12, 1, 14, 12, 0))
        self.assertEqual(t_12["next_tick_str"], ":15")
        self.assertEqual(t_12["minutes_until"], 3)

        t_45 = yata_client.get_next_restock_tick(datetime(2026, 12, 1, 14, 45, 0))
        self.assertEqual(t_45["next_tick_str"], ":00")
        self.assertEqual(t_45["minutes_until"], 15)

        t_58 = yata_client.get_next_restock_tick(datetime(2026, 12, 1, 14, 58, 0))
        self.assertEqual(t_58["next_tick_str"], ":00")
        self.assertEqual(t_58["minutes_until"], 2)

        t_14_50 = yata_client.get_next_restock_tick(datetime(2026, 12, 1, 14, 14, 50))
        self.assertEqual(t_14_50["next_tick_str"], ":15")
        self.assertEqual(t_14_50["minutes_until"], 1)

    def test_landed_abroad_embed_restock_tick_behavior(self) -> None:
        now_ts = 1_800_000_000
        tick_now = datetime(2026, 12, 1, 14, 42, 0)  # -> :45 in 3m

        uk_partial_oos = yata_client.YataClient().parse_payload(
            {
                "stocks": {
                    "uni": {
                        "update": now_ts - 20,
                        "stocks": [
                            {"id": 267, "name": "Heather", "quantity": 0, "cost": 5000},
                            {"id": 266, "name": "Nessie Plushie", "quantity": 500, "cost": 200},
                            {"id": 268, "name": "Red Fox Plushie", "quantity": 400, "cost": 1000},
                        ],
                    }
                }
            },
            now=now_ts,
        )
        abroad_uk_profile = {
            "profile": {"status": {"state": "Okay"}},
            "travel": {"destination": "United Kingdom", "is_in_torn": False, "is_abroad": True, "time_left": 0},
            "money": {"wallet": 0, "city_bank": {"amount": 500_000_000, "is_matured": False}},
            "cooldowns": {"medical": 10_000, "max_medical": 21_600},
            "bars": {"life": {"current": 500, "maximum": 1000}},
        }

        rec_partial = yata_client.recommend_abroad_buy(
            "United Kingdom", uk_partial_oos, points_market_price=33_000, now_dt=tick_now
        )
        self.assertTrue(rec_partial["ok"])
        self.assertFalse(rec_partial["all_out_of_stock"])
        self.assertEqual(rec_partial["next_restock_tick"]["next_tick_str"], ":45")
        self.assertEqual(rec_partial["next_restock_tick"]["minutes_until"], 3)

        sess1 = MagicMock()
        resp1 = MagicMock()
        resp1.status_code = 204
        sess1.post.return_value = resp1
        dn1 = discord_notifier.DiscordNotifier(
            webhook_url="https://example.invalid/hook", user_id="123456", session=sess1
        )
        sent1 = dn1.evaluate_and_notify(
            abroad_uk_profile,
            {"sets": {}, "blood_bags": {}, "point_price": 33_000},
            uk_partial_oos,
            abroad_buy_recommendation=rec_partial,
        )
        self.assertIn("landed_abroad", sent1)
        payload1 = sess1.post.call_args.kwargs["json"]
        self.assertEqual(payload1["content"], "<@123456>")
        desc1 = payload1["embeds"][0]["description"]
        self.assertIn("Out of stock: Heather — Next restock tick at :45 (in 3m)", desc1)

        # All UK Museum items at 0 stock -> all_out_of_stock message
        uk_all_oos = yata_client.YataClient().parse_payload(
            {
                "stocks": {
                    "uni": {
                        "update": now_ts - 20,
                        "stocks": [
                            {"id": 267, "name": "Heather", "quantity": 0, "cost": 5000},
                            {"id": 266, "name": "Nessie Plushie", "quantity": 0, "cost": 200},
                            {"id": 268, "name": "Red Fox Plushie", "quantity": 0, "cost": 1000},
                        ],
                    }
                }
            },
            now=now_ts,
        )
        rec_all_oos = yata_client.recommend_abroad_buy(
            "United Kingdom", uk_all_oos, points_market_price=33_000, now_dt=tick_now
        )
        self.assertTrue(rec_all_oos["all_out_of_stock"])
        dn2 = discord_notifier.DiscordNotifier(
            webhook_url="https://example.invalid/hook", user_id="123456", session=sess1
        )
        dn2.evaluate_and_notify(
            abroad_uk_profile,
            {"sets": {}, "blood_bags": {}, "point_price": 33_000},
            uk_all_oos,
            abroad_buy_recommendation=rec_all_oos,
        )
        desc2 = sess1.post.call_args.kwargs["json"]["embeds"][0]["description"]
        self.assertIn(
            "All Museum items out of stock — Next restock tick at :45 (in 3m) (wait for tick or fly home)",
            desc2,
        )

        # All UK Museum items in stock -> omit restock tick line cleanly
        uk_all_in = yata_client.YataClient().parse_payload(
            {
                "stocks": {
                    "uni": {
                        "update": now_ts - 20,
                        "stocks": [
                            {"id": 267, "name": "Heather", "quantity": 1000, "cost": 5000},
                            {"id": 266, "name": "Nessie Plushie", "quantity": 500, "cost": 200},
                            {"id": 268, "name": "Red Fox Plushie", "quantity": 400, "cost": 1000},
                        ],
                    }
                }
            },
            now=now_ts,
        )
        rec_all_in = yata_client.recommend_abroad_buy(
            "United Kingdom", uk_all_in, points_market_price=33_000, now_dt=tick_now
        )
        self.assertIsNone(rec_all_in["next_restock_tick"])
        dn3 = discord_notifier.DiscordNotifier(
            webhook_url="https://example.invalid/hook", user_id="123456", session=sess1
        )
        dn3.evaluate_and_notify(
            abroad_uk_profile,
            {"sets": {}, "blood_bags": {}, "point_price": 33_000},
            uk_all_in,
            abroad_buy_recommendation=rec_all_in,
        )
        desc3 = sess1.post.call_args.kwargs["json"]["embeds"][0]["description"]
        self.assertNotIn("Next restock tick", desc3)
        self.assertNotIn("Out of stock", desc3)

    def test_exact_duration_oc_and_rw_flight_filtering(self) -> None:
        now = 1_800_000_000
        yata_data = yata_client.YataClient().parse_payload(
            {
                "stocks": {
                    # South Africa: 394m RT (+15m = 409m = 24,540s)
                    "sou": {"update": now - 20, "stocks": [{"id": 281, "name": "Lion Plushie", "quantity": 1000, "cost": 400}]},
                    # UK: 212m RT (+15m = 227m = 13,620s)
                    "uni": {"update": now - 20, "stocks": [{"id": 267, "name": "Heather", "quantity": 1000, "cost": 5000}]},
                    # Cayman: 46m RT (+15m = 61m = 3,660s)
                    "cay": {"update": now - 20, "stocks": [{"id": 618, "name": "Stingray Plushie", "quantity": 1000, "cost": 400}]},
                    # Mexico: 34m RT (+15m = 49m = 2,940s)
                    "mex": {"update": now - 20, "stocks": [{"id": 260, "name": "Dahlia", "quantity": 1000, "cost": 300}]},
                }
            },
            now=now,
        )
        owned = {281: 0, 267: 0, 618: 0, 260: 0}

        # OC in 5 hours (18,000s): blocks South Africa (~409m), allows UK/Cayman/Mexico
        rec_5h = yata_client.recommend_smart_flights(
            yata_data, owned, points_market_price=33_000, travel_method="Airstrip", oc_time_left_seconds=18_000
        )
        codes_5h = [r["country_code"] for r in rec_5h["recommendations"]]
        self.assertNotIn("sou", codes_5h)
        self.assertIn("uni", codes_5h)
        self.assertIn("mex", codes_5h)

        # OC in 2 hours (7,200s): blocks South Africa & UK (~227m), keeps Mexico & Cayman
        rec_2h = yata_client.recommend_smart_flights(
            yata_data, owned, points_market_price=33_000, travel_method="Airstrip", oc_time_left_seconds=7_200
        )
        codes_2h = [r["country_code"] for r in rec_2h["recommendations"]]
        self.assertEqual(set(codes_2h), {"mex", "cay"})
        self.assertIsNotNone(rec_2h["suppression_reason"])

        # Filtered short-hop alert STILL sends despite oc.suppress_overseas_alerts=True
        sess = MagicMock()
        resp = MagicMock()
        resp.status_code = 204
        sess.post.return_value = resp
        dn = discord_notifier.DiscordNotifier(
            webhook_url="https://example.invalid/hook", user_id="123456", session=sess
        )
        profile_oc2h = {
            "profile": {"status": {"state": "Okay"}},
            "travel": {"destination": "Torn", "is_in_torn": True, "time_left": 0},
            "money": {"wallet": 100_000, "city_bank": {"amount": 500_000_000, "is_matured": False}},
            "cooldowns": {"medical": 10_000, "max_medical": 21_600},
            "bars": {"life": {"current": 500, "maximum": 1000}},
            "organized_crime": {"active": True, "time_left": 7_200, "suppress_overseas_alerts": True},
        }
        sent_2h = dn.evaluate_and_notify(
            profile_oc2h, {"sets": {}, "blood_bags": {}}, yata_data, flight_recommendation=rec_2h
        )
        self.assertIn("overseas_stock", sent_2h)
        self.assertEqual(sess.post.call_args.kwargs["json"]["embeds"][0]["fields"][0]["name"], "Flight Conflict Filter")

        # OC in 30 minutes (1,800s): all destinations filtered out cleanly without error
        rec_30m = yata_client.recommend_smart_flights(
            yata_data, owned, points_market_price=33_000, travel_method="Airstrip", oc_time_left_seconds=1_800
        )
        self.assertIsNone(rec_30m["top_pick"])
        self.assertEqual(rec_30m["recommendations"], [])
        self.assertFalse(dn.send_smart_flight_alert(rec_30m))

        # Upcoming RW in 3h (10,800s): blocks South Africa & UK, allows Mexico/Cayman
        rec_rw = yata_client.recommend_smart_flights(
            yata_data, owned, points_market_price=33_000, travel_method="Airstrip", rw_time_left_seconds=10_800
        )
        codes_rw = [r["country_code"] for r in rec_rw["recommendations"]]
        self.assertNotIn("sou", codes_rw)
        self.assertNotIn("uni", codes_rw)
        self.assertEqual(set(codes_rw), {"mex", "cay"})

        # Active RW: suppresses LONG_HAUL_COUNTRIES (sou) while allowing UK/Cayman/Mexico
        rec_rw_active = yata_client.recommend_smart_flights(
            yata_data, owned, points_market_price=33_000, travel_method="Airstrip", rw_is_active=True
        )
        self.assertNotIn("sou", [r["country_code"] for r in rec_rw_active["recommendations"]])
        self.assertIn("uni", [r["country_code"] for r in rec_rw_active["recommendations"]])

    def test_instant_landing_yata_refresh_and_60s_throttle(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = local_state.LocalStateStore(Path(tmpdir) / "local_state.json")
            mock_tc = MagicMock()
            mock_tc.rate_limiter.requests_in_window.return_value = 2
            abroad_profile = {
                "fetched_at": 1_800_000_000,
                "profile": {"id": 1, "name": "test", "level": 30, "status": {"state": "Okay"}},
                "bars": {"energy": {"current": 50, "maximum": 100}, "nerve": {"current": 10, "maximum": 70}, "life": {"current": 500, "maximum": 1000}},
                "cooldowns": {"medical": 10_000, "max_medical": 21_600, "drug": 1_000, "booster": 0},
                "money": {"wallet": 0, "city_bank": {"amount": 500_000_000, "is_matured": False}},
                "travel": {"destination": "United Kingdom", "is_in_torn": False, "is_abroad": True, "is_flying": False, "time_left": 0},
                "faction": {"ranked_war": {"suppress_long_haul": False}},
                "organized_crime": {"active": False},
            }
            hosp_abroad_profile = {
                **abroad_profile,
                "profile": {"id": 1, "name": "test", "level": 30, "status": {"state": "Hospital", "until": 1_800_001_000}},
            }
            mock_tc.fetch_account_profile.side_effect = [abroad_profile, abroad_profile, abroad_profile, hosp_abroad_profile]

            stale_yata = {"ok": True, "fresh_countries": {}, "stale_countries": [], "marker": "stale"}
            fresh_yata = {"ok": True, "fresh_countries": {"uni": {"items": []}}, "stale_countries": [], "marker": "fresh"}
            mock_yata = MagicMock()
            mock_yata.fetch_abroad_stocks.return_value = fresh_yata
            mock_notifier = MagicMock()
            mock_notifier.evaluate_and_notify.return_value = ["landed_abroad"]

            main.last_landing_yata_refresh_ts = None
            with patch("main.render_dashboard"), patch("main.time.time", side_effect=[1000.0, 1020.0, 1070.0, 1140.0]):
                # 1. Landed abroad USER-ONLY -> fetches fresh YATA immediately & passes it to evaluate_and_notify
                main.run_cycle(
                    mock_tc,
                    mock_yata,
                    mock_notifier,
                    store,
                    cycle_num=1,
                    run_markets=False,
                    cached_market_data={"items": {}, "points": {"lowest_price": 33_000}, "errors": {}},
                    cached_arbitrage_data={"sets": {}, "blood_bags": {}, "point_price": 33_000},
                    cached_yata_data=stale_yata,
                    last_market_poll_mono=0.0,
                    send_alerts=True,
                )
                mock_yata.fetch_abroad_stocks.assert_called_once()
                self.assertEqual(mock_notifier.evaluate_and_notify.call_args.args[2], fresh_yata)

                # 2. Within 60s (t=1020) -> throttled, does NOT re-fetch
                main.run_cycle(
                    mock_tc,
                    mock_yata,
                    mock_notifier,
                    store,
                    cycle_num=2,
                    run_markets=False,
                    cached_market_data={"items": {}, "points": {"lowest_price": 33_000}, "errors": {}},
                    cached_arbitrage_data={"sets": {}, "blood_bags": {}, "point_price": 33_000},
                    cached_yata_data=stale_yata,
                    last_market_poll_mono=0.0,
                    send_alerts=True,
                )
                mock_yata.fetch_abroad_stocks.assert_called_once()

                # 3. After >=60s (t=1070) -> refreshes again
                main.run_cycle(
                    mock_tc,
                    mock_yata,
                    mock_notifier,
                    store,
                    cycle_num=3,
                    run_markets=False,
                    cached_market_data={"items": {}, "points": {"lowest_price": 33_000}, "errors": {}},
                    cached_arbitrage_data={"sets": {}, "blood_bags": {}, "point_price": 33_000},
                    cached_yata_data=stale_yata,
                    last_market_poll_mono=0.0,
                    send_alerts=True,
                )
                self.assertEqual(mock_yata.fetch_abroad_stocks.call_count, 2)

                # 4. Hospitalized abroad (t=1140) -> skipped cleanly
                main.run_cycle(
                    mock_tc,
                    mock_yata,
                    mock_notifier,
                    store,
                    cycle_num=4,
                    run_markets=False,
                    cached_market_data={"items": {}, "points": {"lowest_price": 33_000}, "errors": {}},
                    cached_arbitrage_data={"sets": {}, "blood_bags": {}, "point_price": 33_000},
                    cached_yata_data=stale_yata,
                    last_market_poll_mono=0.0,
                    send_alerts=True,
                )
                self.assertEqual(mock_yata.fetch_abroad_stocks.call_count, 2)

    def test_prelanding_60s_outbound_yata_briefing_and_inbound_return_prep(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = local_state.LocalStateStore(Path(tmpdir) / "local_state.json")
            now_ts = 1_800_000_000
            fresh_uk_yata = yata_client.YataClient().parse_payload(
                {
                    "stocks": {
                        "uni": {
                            "update": now_ts - 45,
                            "stocks": [
                                {"id": 267, "name": "Heather", "quantity": 0, "cost": 5000},
                                {"id": 266, "name": "Nessie Plushie", "quantity": 550, "cost": 200},
                                {"id": 268, "name": "Red Fox Plushie", "quantity": 250, "cost": 1000},
                            ],
                        }
                    }
                },
                now=now_ts,
            )

            outbound_profile = {
                "fetched_at": now_ts,
                "profile": {"id": 1, "name": "test", "level": 36, "status": {"state": "Traveling"}},
                "bars": {"energy": {"current": 40, "maximum": 100}, "nerve": {"current": 20, "maximum": 70}, "life": {"current": 500, "maximum": 1000}},
                "cooldowns": {"medical": 10_000, "max_medical": 21_600, "drug": 1_000, "booster": 0},
                "money": {"wallet": 0, "city_bank": {"amount": 500_000_000, "is_matured": False}},
                "travel": {
                    "destination": "United Kingdom",
                    "is_in_torn": False,
                    "is_abroad": False,
                    "is_flying": True,
                    "is_landing_soon": True,
                    "time_left": 45,
                },
                "faction": {"ranked_war": {"suppress_long_haul": False}},
                "organized_crime": {"active": False},
            }
            inbound_profile = {
                **outbound_profile,
                "bars": {"energy": {"current": 95, "maximum": 100}, "nerve": {"current": 68, "maximum": 70}, "life": {"current": 500, "maximum": 1000}},
                "money": {"wallet": 1_500_000, "city_bank": {"amount": 500_000_000, "is_matured": False}},
                "travel": {
                    "destination": "Torn",
                    "is_in_torn": False,
                    "is_abroad": False,
                    "is_flying": True,
                    "is_landing_soon": True,
                    "time_left": 45,
                },
            }

            mock_tc = MagicMock()
            mock_tc.rate_limiter.requests_in_window.return_value = 2
            mock_tc.fetch_account_profile.side_effect = [outbound_profile, inbound_profile]

            mock_yata = MagicMock()
            mock_yata.fetch_abroad_stocks.return_value = fresh_uk_yata

            sess = MagicMock()
            resp = MagicMock()
            resp.status_code = 204
            sess.post.return_value = resp
            dn = discord_notifier.DiscordNotifier(
                webhook_url="https://example.invalid/hook", user_id="123456", session=sess
            )

            stale_yata = {"ok": True, "fresh_countries": {}, "stale_countries": []}
            main.last_landing_yata_refresh_ts = None
            with patch("main.render_dashboard"):
                # 1. Outbound <= 60s -> fetches fresh YATA and puts #1 Recommended Buy + restock tick in alert
                main.run_cycle(
                    mock_tc,
                    mock_yata,
                    dn,
                    store,
                    cycle_num=1,
                    run_markets=False,
                    cached_market_data={"items": {}, "points": {"lowest_price": 33_000}, "errors": {}},
                    cached_arbitrage_data={"sets": {}, "blood_bags": {}, "point_price": 33_000},
                    cached_yata_data=stale_yata,
                    last_market_poll_mono=0.0,
                    send_alerts=True,
                )
                mock_yata.fetch_abroad_stocks.assert_called_once()
                desc_out = sess.post.call_args_list[0].kwargs["json"]["embeds"][0]["description"]
                self.assertIn("#1 Recommended Buy", desc_out)
                self.assertIn("Nessie Plushie", desc_out)
                self.assertIn("YATA age:", desc_out)
                self.assertIn("Out of stock: Heather — Next restock tick at", desc_out)

                # 2. Inbound <= 60s -> skips YATA fetch and shows Return Prep instead
                dn._last_sent.clear()
                with patch.object(store, "should_run_daily_display_check", return_value=True):
                    main.run_cycle(
                        mock_tc,
                        mock_yata,
                        dn,
                        store,
                        cycle_num=2,
                        run_markets=False,
                        cached_market_data={"items": {}, "points": {"lowest_price": 33_000}, "errors": {}},
                        cached_arbitrage_data={"sets": {}, "blood_bags": {}, "point_price": 33_000},
                        cached_yata_data=stale_yata,
                        last_market_poll_mono=0.0,
                        last_bazaar_poll_mono=None,
                        send_alerts=True,
                    )
                mock_yata.fetch_abroad_stocks.assert_called_once()
                desc_in = sess.post.call_args.kwargs["json"]["embeds"][0]["description"]
                self.assertNotIn("Nessie Plushie", desc_in)
                self.assertIn("Return Prep (Torn):", desc_in)
                self.assertIn("7 AM Daily Display/Liquidation queued", desc_in)
                self.assertIn("Hourly Bazaar reprice check queued", desc_in)
                self.assertIn("Energy 95/100", desc_in)
                self.assertIn("Nerve 68/70", desc_in)
                self.assertIn("Stash $1,500,000 wallet cash in Faction Vault", desc_in)

    def test_huge_fake_market_value_never_outranks_museum_points_and_owned(self) -> None:
        now = 1_800_000_000
        yata_data = yata_client.YataClient().parse_payload(
            {
                "stocks": {
                    "cay": {
                        "update": now - 20,
                        "stocks": [{"id": 618, "name": "Stingray Plushie", "quantity": 1000, "cost": 400}],
                    },
                    "mex": {
                        "update": now - 20,
                        "stocks": [{"id": 258, "name": "Jaguar Plushie", "quantity": 1000, "cost": 10_000}],
                    },
                    "uae": {
                        "update": now - 20,
                        "stocks": [
                            {"id": 385, "name": "Tribulus Omanense", "quantity": 1000, "cost": 6000},
                            {"id": 384, "name": "Camel Plushie", "quantity": 1000, "cost": 14_000},
                        ],
                    },
                    "sou": {
                        "update": now - 20,
                        "stocks": [{"id": 281, "name": "Lion Plushie", "quantity": 1000, "cost": 400}],
                    },
                }
            },
            now=now,
        )
        # Huge fake individual Item Market prices on UAE & South Africa must NEVER override Museum Sets
        huge_fake_market_items = {
            385: {"lowest_price": 500_000},
            281: {"lowest_price": 400_000},
            618: {"lowest_price": 500},
        }
        owned = {618: 0, 258: 0, 385: 10, 384: 2, 281: 25}
        day_dt = datetime(2026, 12, 1, 14, 0)
        rec = yata_client.recommend_smart_flights(
            yata_data,
            owned,
            points_market_price=33_498,
            travel_method="Standard",
            travel_capacity=19,
            now_dt=day_dt,
            market_items=huge_fake_market_items,
        )
        self.assertTrue(rec["ok"])
        self.assertEqual(rec["valuation_mode"], "museum_points")
        # 0-owned short-haul Cayman (66m RT) & Mexico (48m RT) beat UAE (owned 2/10) and SA (owned 25)
        self.assertEqual(rec["top_pick"]["country_code"], "cay")
        self.assertEqual(rec["runner_ups"][0]["country_code"], "mex")
        self.assertNotIn("market_profit_per_trip", rec["top_pick"])

        # recommend_abroad_buy also ignores huge fake market_items and picks lowest-owned Museum set item
        abroad_uae = yata_client.recommend_abroad_buy(
            "UAE",
            yata_data,
            owned_counts=owned,
            points_market_price=33_498,
            travel_capacity=19,
            market_items=huge_fake_market_items,
        )
        self.assertEqual(abroad_uae["top_buy"]["id"], 384)  # Camel (owned=2) before Tribulus (owned=10)

        sess = MagicMock()
        resp = MagicMock()
        resp.status_code = 204
        sess.post.return_value = resp
        dn = discord_notifier.DiscordNotifier(
            webhook_url="https://example.invalid/hook", user_id="123456", session=sess
        )
        self.assertTrue(dn.send_smart_flight_alert(rec))
        desc = sess.post.call_args.kwargs["json"]["embeds"][0]["description"]
        self.assertIn("Museum Set Est.", desc)
        self.assertIn("RT:", desc)
        self.assertNotIn("Market Net:", desc)
        self.assertNotIn("Bazaar 0%:", desc)
        self.assertNotIn("Buy locally", desc)

    def test_inventory_counts_from_v2_reduce_priority_evenly(self) -> None:
        # Mock /v2/user/inventory responses across Plushie, Flower, Medical categories
        sess = MagicMock()
        resp_plushie = MagicMock()
        resp_plushie.status_code = 200
        resp_plushie.json.return_value = {
            "inventory": {
                "items": [
                    {"id": 258, "name": "Jaguar Plushie", "amount": 15, "equipped": False, "faction_owned": False},
                    {"id": 618, "name": "Stingray Plushie", "amount": 0, "equipped": False, "faction_owned": False},
                    # Faction-owned copies must NOT count toward personal Museum inventory
                    {"id": 266, "name": "Nessie Plushie", "amount": 99, "equipped": False, "faction_owned": True},
                ]
            }
        }
        resp_flower = MagicMock()
        resp_flower.status_code = 200
        resp_flower.json.return_value = {
            "inventory": {
                "items": [
                    {"id": 263, "name": "Crocus", "amount": 3, "equipped": False, "faction_owned": False},
                ]
            }
        }
        resp_med = MagicMock()
        resp_med.status_code = 200
        resp_med.json.return_value = {
            "inventory": {
                "items": [
                    {"id": 731, "name": "Empty Blood Bag", "amount": 20, "equipped": False, "faction_owned": False}
                ]
            }
        }
        sess.get.side_effect = [resp_plushie, resp_flower, resp_med]

        tc = torn_client.TornClient(api_key="dummy_key", session=sess)
        inv = tc.fetch_museum_and_medical_inventory()
        self.assertTrue(inv["ok"])
        owned = inv["counts_by_id"]
        self.assertEqual(owned[258], 15)
        self.assertEqual(owned[263], 3)
        self.assertEqual(owned.get(266, 0), 0)

        now = 1_800_000_000
        yata_data = yata_client.YataClient().parse_payload(
            {
                "stocks": {
                    "mex": {"update": now - 10, "stocks": [{"id": 258, "name": "Jaguar Plushie", "quantity": 500, "cost": 10_000}]},
                    "can": {"update": now - 10, "stocks": [{"id": 263, "name": "Crocus", "quantity": 500, "cost": 600}]},
                    "cay": {"update": now - 10, "stocks": [{"id": 618, "name": "Stingray Plushie", "quantity": 500, "cost": 400}]},
                }
            },
            now=now,
        )
        rec = yata_client.recommend_smart_flights(
            yata_data,
            owned,
            points_market_price=33_498,
            travel_method="Standard",
            travel_capacity=19,
            now_dt=datetime(2026, 12, 1, 14, 0),
        )
        ordered_codes = [r["country_code"] for r in rec["recommendations"]]
        # Stingray (0 owned) -> Crocus (3 owned) -> Jaguar (15 owned)
        self.assertEqual(ordered_codes, ["cay", "can", "mex"])

    def test_owned_count_strictly_outranks_caps_bars_and_high_ppm(self) -> None:
        now = 1_800_000_000
        # Scenario A: Short-haul bar-safe Dahlia (owned=40, high $/min) vs long-haul bar-capping Heather/Peony (owned=0)
        yata_a = yata_client.YataClient().parse_payload(
            {
                "stocks": {
                    "mex": {"update": now - 10, "stocks": [{"id": 260, "name": "Dahlia", "quantity": 600, "cost": 300}]},
                    "uni": {"update": now - 10, "stocks": [{"id": 267, "name": "Heather", "quantity": 600, "cost": 5000}]},
                    "chi": {"update": now - 10, "stocks": [{"id": 276, "name": "Peony", "quantity": 600, "cost": 5000}]},
                }
            },
            now=now,
        )
        energy_bar = {"current": 0, "maximum": 100, "full_time": 10_800}  # 180m until cap
        nerve_bar = {"current": 0, "maximum": 50, "full_time": 12_000}    # 200m until cap
        day_dt = datetime(2026, 12, 1, 14, 0)

        rec_a = yata_client.recommend_smart_flights(
            yata_a,
            {260: 40, 267: 0, 276: 0},
            points_market_price=33_498,
            travel_method="Standard",
            travel_capacity=19,
            now_dt=day_dt,
            energy_bar=energy_bar,
            nerve_bar=nerve_bar,
        )
        ordered_a = [r["country_code"] for r in rec_a["recommendations"]]
        # owned=0 Heather (uni) & Peony (chi) MUST outrank owned=40 Dahlia (mex), despite caps_bars & lower $/min!
        self.assertEqual(ordered_a, ["uni", "chi", "mex"])
        self.assertTrue(rec_a["top_pick"]["caps_bars"])
        self.assertEqual(rec_a["top_pick"]["bar_warning"], "⚠️ Caps Energy/Nerve — drain bars before boarding")
        self.assertFalse(rec_a["runner_ups"][1]["caps_bars"])

        # Scenario B: Tie-breaker at owned=0 -> caps_bars=False (Canada) beats caps_bars=True (UK, China)
        yata_b = yata_client.YataClient().parse_payload(
            {
                "stocks": {
                    "can": {"update": now - 10, "stocks": [{"id": 263, "name": "Crocus", "quantity": 600, "cost": 600}]},
                    "mex": {"update": now - 10, "stocks": [{"id": 260, "name": "Dahlia", "quantity": 600, "cost": 300}]},
                    "uni": {"update": now - 10, "stocks": [{"id": 267, "name": "Heather", "quantity": 600, "cost": 5000}]},
                    "chi": {"update": now - 10, "stocks": [{"id": 276, "name": "Peony", "quantity": 600, "cost": 5000}]},
                }
            },
            now=now,
        )
        rec_b = yata_client.recommend_smart_flights(
            yata_b,
            {263: 0, 260: 40, 267: 0, 276: 0},
            points_market_price=33_498,
            travel_method="Standard",
            travel_capacity=19,
            now_dt=day_dt,
            energy_bar=energy_bar,
            nerve_bar=nerve_bar,
        )
        ordered_b = [r["country_code"] for r in rec_b["recommendations"]]
        self.assertEqual(ordered_b, ["can", "uni", "chi", "mex"])
        self.assertFalse(rec_b["top_pick"]["caps_bars"])

        # Scenario C: Out-of-stock (quantity=0) never recommended; >= travel_capacity preferred over partial stock
        yata_c = yata_client.YataClient().parse_payload(
            {
                "stocks": {
                    "uni": {"update": now - 10, "stocks": [{"id": 267, "name": "Heather", "quantity": 0, "cost": 5000}]},
                    "chi": {"update": now - 10, "stocks": [{"id": 276, "name": "Peony", "quantity": 10, "cost": 5000}]},
                    "mex": {"update": now - 10, "stocks": [{"id": 260, "name": "Dahlia", "quantity": 25, "cost": 300}]},
                }
            },
            now=now,
        )
        rec_c = yata_client.recommend_smart_flights(
            yata_c,
            {267: 0, 276: 0, 260: 5},
            points_market_price=33_498,
            travel_method="Standard",
            travel_capacity=19,
            now_dt=day_dt,
        )
        ordered_c = [r["country_code"] for r in rec_c["recommendations"]]
        # Heather (qty=0) excluded; Dahlia (qty=25 >= 19) beats partial Peony (qty=10 < 19)
        self.assertEqual(ordered_c, ["mex", "chi"])

        # Scenario D: Legacy `fulltime` key & Discord badge verification
        legacy_bar = yata_client.evaluate_bar_overcap(
            514,
            energy_bar={"current": 10, "maximum": 100, "fulltime": 9000},
            nerve_bar={"current": 5, "maximum": 50, "full_time": 40_000},
        )
        self.assertTrue(legacy_bar["caps_energy"])
        self.assertFalse(legacy_bar["caps_nerve"])
        self.assertEqual(legacy_bar["bar_warning"], "⚠️ Caps Energy — drain bars before boarding")

        sess = MagicMock()
        resp = MagicMock()
        resp.status_code = 204
        sess.post.return_value = resp
        dn = discord_notifier.DiscordNotifier(
            webhook_url="https://example.invalid/hook", user_id="123456", session=sess
        )
        self.assertTrue(dn.send_smart_flight_alert(rec_a))
        desc = sess.post.call_args.kwargs["json"]["embeds"][0]["description"]
        self.assertIn("Caps Energy/Nerve — drain bars before boarding", desc)

    def test_extract_travel_capacity_dynamic_war_vs_normal_and_fallbacks(self) -> None:
        # 1. War mode (13 empty slots) -> 13
        war_raw = {
            "travel": {"destination": "Torn", "time_left": 0},
            "travelinventory": {
                "capacity": {"base": 13, "special": 0},
                "inventory": [{"id": i, "item": None} for i in range(13)],
            },
        }
        self.assertEqual(torn_client.extract_travel_capacity(war_raw), 13)

        # 2. Normal faction mode (+6 faction excursion -> 19) -> 19
        normal_raw = {
            "travel": {"destination": "Torn", "time_left": 0},
            "travelinventory": {
                "capacity": {"base": 19, "special": 0},
                "inventory": [{"id": i, "item": None} for i in range(19)],
            },
        }
        self.assertEqual(torn_client.extract_travel_capacity(normal_raw), 19)

        # 3. Occupied slots subtract cleanly when outbound/abroad (15 total - 2 occupied = 13)
        occupied_raw = {
            "travel": {"destination": "Mexico", "time_left": 0},
            "travelinventory": {
                "capacity": {"base": 15, "special": 0},
                "inventory": [{"id": 1, "item": {"id": 258}}, {"id": 2, "item": {"id": 260}}]
                + [{"id": i, "item": None} for i in range(3, 16)],
            },
        }
        self.assertEqual(torn_client.extract_travel_capacity(occupied_raw), 13)

        # 4. Inbound flight home with full souvenirs (13/13 occupied) -> reports full capacity (13), not 0
        inbound_full = {
            "travel": {"destination": "Torn", "time_left": 450},
            "travelinventory": {
                "capacity": {"base": 13, "special": 0},
                "inventory": [{"id": i, "item": {"id": 260}} for i in range(13)],
            },
        }
        self.assertEqual(torn_client.extract_travel_capacity(inbound_full), 13)

        # 5. Fallback to perks (v2 live wording; only add +5 Airstrip bonus when Airstrip perk is present)
        perks_war_no_airstrip = {"perks": {"enhancer": ["+ 3 travel items (Large Suitcase)"], "faction": [], "property": []}}
        self.assertEqual(torn_client.extract_travel_capacity(perks_war_no_airstrip), 8)
        perks_war_airstrip = {
            "perks": {
                "enhancer": ["+ 3 travel items (Large Suitcase)"],
                "faction": [],
                "property": ["+ Access to airstrip"],
            }
        }
        self.assertEqual(torn_client.extract_travel_capacity(perks_war_airstrip), 13)
        perks_normal = {
            "perks": {
                "enhancer": ["+ 3 travel items (Large Suitcase)"],
                "faction": ["+ 6 travel item capacity"],
                "property": ["+ Access to airstrip"],
            }
        }
        self.assertEqual(torn_client.extract_travel_capacity(perks_normal), 19)
        perks_v1 = {
            "faction_perks": ["+ 6 travel items"],
            "item_perks": ["+ 3 travel items (Large Suitcase)"],
            "property_perks": ["- 30% travel time (Airstrip)"],
        }
        self.assertEqual(torn_client.extract_travel_capacity(perks_v1), 19)

        # 6. Final fallback to config.TRAVEL_CAPACITY when empty
        self.assertEqual(torn_client.extract_travel_capacity({}), config.TRAVEL_CAPACITY)

        # 7. fetch_account_profile bundles travelinventory & gracefully retries without it if TornAPIError raised
        sess = MagicMock()
        r_err = MagicMock()
        r_err.status_code = 200
        r_err.json.return_value = {"error": {"code": 2, "error": "Invalid selection travelinventory"}}
        r_ok = MagicMock()
        r_ok.status_code = 200
        r_ok.json.return_value = {
            "profile": {"id": 1, "name": "test", "level": 36, "status": {"state": "Okay"}},
            "travel": {"destination": "Torn", "method": "Standard", "time_left": 0},
            "perks": {"enhancer": ["+ 3 travel items (Large Suitcase)"], "faction": []},
            "bars": {},
            "cooldowns": {},
            "money": {},
        }
        r_oc = MagicMock()
        r_oc.status_code = 200
        r_oc.json.return_value = {"organizedCrime": None}
        sess.get.side_effect = [r_err, r_ok, r_oc]
        tc = torn_client.TornClient(api_key="dummy_key", session=sess)
        prof = tc.fetch_account_profile(include_faction=False)
        self.assertEqual(prof["travel_capacity"], 8)
        self.assertEqual(prof["travel"]["travel_capacity"], 8)
        self.assertEqual(prof["travel_method"], "standard")
        self.assertIn("travelinventory", sess.get.call_args_list[0].kwargs["params"]["selections"])
        self.assertNotIn("travelinventory", sess.get.call_args_list[1].kwargs["params"]["selections"])

    def test_dynamic_capacity_and_10pt_museum_multiplier_in_smart_flights(self) -> None:
        now = 1_800_000_000
        yata_data = yata_client.YataClient().parse_payload(
            {
                "stocks": {
                    # qty=15 satisfies >=13 (full tier) when cap=13, but falls below >=19 (partial tier) when cap=19
                    "uni": {"update": now - 10, "stocks": [{"id": 266, "name": "Nessie Plushie", "quantity": 15, "cost": 200}]},
                    "jap": {"update": now - 10, "stocks": [{"id": 277, "name": "Cherry Blossom", "quantity": 500, "cost": 500}]},
                }
            },
            now=now,
        )
        owned = {266: 0, 277: 0}
        rec_13 = yata_client.recommend_smart_flights(
            yata_data, owned, points_market_price=33_500, travel_method="Airstrip", travel_capacity=13
        )
        rec_19 = yata_client.recommend_smart_flights(
            yata_data, owned, points_market_price=33_500, travel_method="Airstrip", travel_capacity=19
        )

        # Verify 10 Points per set (not 1 Point per set)
        nessie_13 = next(r for r in rec_13["recommendations"] if r["id"] == 266)
        cherry_13 = next(r for r in rec_13["recommendations"] if r["id"] == 277)
        self.assertEqual(nessie_13["effective_unit_value"], round((10 * 33_500) / 13, 2))
        self.assertEqual(cherry_13["effective_unit_value"], round((10 * 33_500) / 11, 2))
        self.assertEqual(nessie_13["est_profit_per_trip"], int(round((nessie_13["effective_unit_value"] - 200) * 13)))
        self.assertEqual(nessie_13["roundtrip_minutes"], 212)  # UK Airstrip RT = 106 * 2
        self.assertEqual(nessie_13["est_profit_per_minute"], round(nessie_13["est_profit_per_trip"] / 212, 1))

        # At cap=13, Nessie qty=15 >= 13 so UK (higher $/min than Japan) ranks #1
        self.assertEqual(rec_13["top_pick"]["country_code"], "uni")
        # At cap=19, Nessie qty=15 < 19 drops to partial tier so Japan (qty=500 >= 19) ranks #1 with 19x trip profit
        self.assertEqual(rec_19["top_pick"]["country_code"], "jap")
        self.assertEqual(rec_19["top_pick"]["est_profit_per_trip"], int(round((cherry_13["effective_unit_value"] - 500) * 19)))

        # Points Market fat-finger outlier ($3,499) is filtered when real market is ~$33,500
        sess = MagicMock()
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {
            "pointsmarket": [
                {"cost": 3499, "quantity": 10},
                {"cost": 33496, "quantity": 100},
                {"cost": 33497, "quantity": 500},
                {"cost": 33499, "quantity": 1000},
            ]
        }
        sess.get.return_value = resp
        tc = torn_client.TornClient(api_key="dummy_key", session=sess)
        pm = tc.fetch_points_market()
        self.assertEqual(pm["lowest_price"], 33496)


class DisplayCollectorAndInventoryTests(unittest.TestCase):
    def test_display_case_diff_excludes_displayed_equipped_and_faction(self) -> None:
        inventory_items = [
            {"id": 10, "name": "Already Displayed", "category": "Tool", "amount": 2, "equipped": False, "faction_owned": False},
            {"id": 20, "name": "Missing Mug", "category": "Other", "amount": 3, "equipped": False, "faction_owned": False},
            {"id": 30, "name": "Equipped Rifle", "category": "Primary", "amount": 1, "equipped": True, "faction_owned": False},
            {"id": 40, "name": "Faction Armor", "category": "Defensive", "amount": 1, "equipped": False, "faction_owned": True},
        ]
        display_items = [
            {"id": 10, "name": "Already Displayed", "quantity": 1},
            {"id": 99, "name": "Only In Display", "quantity": 1},
        ]

        diff = display_collector.find_missing_display_items(inventory_items, display_items)
        self.assertEqual(diff["total_display_unique"], 2)
        self.assertEqual(diff["total_inventory_unique"], 2)
        self.assertEqual(diff["missing_count"], 1)
        self.assertEqual(diff["missing_items"][0]["id"], 20)
        self.assertEqual(diff["missing_items"][0]["name"], "Missing Mug")

    def test_daily_7am_display_liquidation_schedule_and_persistence(self) -> None:
        self.assertEqual(config.DAILY_DISPLAY_LIQUIDATION_HOUR, 7)
        self.assertEqual(config.DAILY_DISPLAY_LIQUIDATION_MINUTE, 0)
        self.assertEqual(config.ALERT_COOLDOWNS["display_case_collector"], 3600)
        self.assertEqual(config.ALERT_COOLDOWNS["liquidation_advisor"], 3600)

        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "local_state.json"
            store1 = local_state.LocalStateStore(state_path)

            # 06:59 local -> waits for 7:00 AM
            self.assertFalse(main.should_run_display_poll(store1, now_dt=datetime(2026, 11, 30, 6, 59)))
            # 07:00 local (not yet run today) -> triggers
            self.assertTrue(main.should_run_display_poll(store1, now_dt=datetime(2026, 11, 30, 7, 0)))

            saved_date = store1.mark_daily_display_ran("2026-11-30", ts=1_800_000_000)
            self.assertEqual(saved_date, "2026-11-30")

            # New instance simulates worker/supervisor restart -> blocked for rest of same day
            store2 = local_state.LocalStateStore(state_path)
            self.assertEqual(store2.get_last_daily_display_date(), "2026-11-30")
            self.assertEqual(store2.get_last_display_check_ts(), 1_800_000_000.0)
            self.assertFalse(main.should_run_display_poll(store2, now_dt=datetime(2026, 11, 30, 7, 5)))
            self.assertFalse(main.should_run_display_poll(store2, now_dt=datetime(2026, 11, 30, 18, 0)))

            # Next day at 06:59 -> waits; at 07:00 -> triggers again
            self.assertFalse(main.should_run_display_poll(store2, now_dt=datetime(2026, 12, 1, 6, 59)))
            self.assertTrue(main.should_run_display_poll(store2, now_dt=datetime(2026, 12, 1, 7, 0)))

            # Defer during fast-poll windows (landing <=180s or hospital exit <=180s)
            landing = {"travel": {"is_flying": True, "time_left": 120}}
            hosp = {"profile": {"status": {"state": "Hospital"}}, "hospital": {"in_hospital": True, "time_left": 90}}
            self.assertFalse(main.should_run_display_poll(store2, profile=landing, now_dt=datetime(2026, 12, 1, 7, 0)))
            self.assertFalse(main.should_run_display_poll(store2, profile=hosp, now_dt=datetime(2026, 12, 1, 7, 0)))

    def test_daily_7am_postponed_while_traveling_and_runs_fresh_on_return(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "local_state.json"
            store = local_state.LocalStateStore(state_path)
            at_7am = datetime(2026, 12, 1, 7, 0)
            flying = {"travel": {"destination": "China", "is_in_torn": False, "is_flying": True, "time_left": 1800}}
            abroad = {"travel": {"destination": "China", "is_in_torn": False, "is_abroad": True, "time_left": 0}}
            home = {"travel": {"destination": "Torn", "is_in_torn": True, "is_flying": False, "time_left": 0}}

            # At 7:00 AM while flying/abroad -> postponed and date remains unmarked
            self.assertFalse(main.should_run_display_poll(store, profile=flying, now_dt=at_7am))
            self.assertFalse(main.should_run_display_poll(store, profile=abroad, now_dt=at_7am))
            self.assertIsNone(store.get_last_daily_display_date())

            # Upon landing back in Torn -> immediately eligible
            self.assertTrue(main.should_run_display_poll(store, profile=home, now_dt=datetime(2026, 12, 1, 8, 15)))

            # End-to-end run_cycle verification: traveling skips checks & keeps date None; return runs fresh & marks date
            mock_tc = MagicMock()
            mock_tc.rate_limiter.requests_in_window.return_value = 3
            mock_tc.fetch_all_tracked_markets.return_value = {"items": {}, "points": {"lowest_price": 33_000}, "errors": {}}
            mock_tc.fetch_museum_and_medical_inventory.return_value = {"ok": False}

            flying_profile = {
                "fetched_at": 1_800_000_000,
                "profile": {"id": 1, "name": "test", "level": 30, "status": {"state": "Traveling"}},
                "bars": {"energy": {"current": 50, "maximum": 100}, "nerve": {"current": 10, "maximum": 70}, "life": {"current": 500, "maximum": 1000}},
                "cooldowns": {"medical": 10_000, "max_medical": 21_600, "drug": 1_000, "booster": 0},
                "money": {"wallet": 0, "city_bank": {"amount": 500_000_000, "is_matured": False}},
                "travel": {"destination": "China", "is_in_torn": False, "is_flying": True, "time_left": 900},
                "faction": {"ranked_war": {"suppress_long_haul": False}},
                "organized_crime": {"active": False},
            }
            home_profile = {
                **flying_profile,
                "profile": {"id": 1, "name": "test", "level": 30, "status": {"state": "Okay"}},
                "travel": {"destination": "Torn", "is_in_torn": True, "is_flying": False, "time_left": 0},
            }
            mock_tc.fetch_account_profile.side_effect = [flying_profile, home_profile]

            mock_yata = MagicMock()
            mock_yata.fetch_overseas_stock.return_value = {"ok": True, "fresh_countries": {}, "stale_countries": []}
            mock_notifier = MagicMock()
            mock_notifier.evaluate_and_notify.return_value = []

            disp_res = {
                "ok": True,
                "total_display_unique": 50,
                "total_inventory_unique": 51,
                "missing_count": 1,
                "missing_items": [],
                "inventory_items": [{"id": 79, "name": "Echo Quadrato", "category": "Car", "amount": 1}],
                "display_items": [{"id": 79, "name": "Echo Quadrato", "quantity": 1}],
                "empty_blood_bags": 20,
            }
            liq_res = {
                "ok": True,
                "candidate_count": 1,
                "batch_mode": "standard",
                "batch_items": [{"name": "Echo Quadrato", "recommended_qty": 1, "recommended_price": 50_000}],
                "batch_total": 50_000,
                "backlog_stacks": 0,
                "backlog_units": 0,
                "backlog_value": 0,
                "total_unlockable_cash": 50_000,
                "cars": [],
                "high_value_items": [],
            }
            baz_res = {"ok": True, "total_listings": 1, "flagged": [], "lower_count": 0, "raise_count": 0}

            with (
                patch("main.display_collector.run_display_case_check", return_value=disp_res) as m_disp,
                patch("main.liquidation_advisor.run_liquidation_check", return_value=liq_res) as m_liq,
                patch("main.bazaar_monitor.run_bazaar_check", return_value=baz_res) as m_baz,
                patch("main.render_dashboard"),
            ):
                # Cycle 1 (flying): even if caller passed run_display=True, run_bazaar=True, skips cleanly!
                res1 = main.run_cycle(
                    mock_tc,
                    mock_yata,
                    mock_notifier,
                    store,
                    cycle_num=1,
                    run_markets=True,
                    run_bazaar=True,
                    run_display=True,
                    send_alerts=True,
                )
                m_disp.assert_not_called()
                m_liq.assert_not_called()
                m_baz.assert_not_called()
                self.assertIsNone(store.get_last_daily_display_date())

                # Cycle 2 (landed back in Torn at >=7 AM): force-runs postponed Bazaar & Display+Liquidation!
                with patch.object(main, "should_run_display_poll", return_value=True):
                    main.run_cycle(
                        mock_tc,
                        mock_yata,
                        mock_notifier,
                        store,
                        cycle_num=2,
                        run_markets=False,
                        run_bazaar=False,
                        run_display=False,
                        cached_market_data=res1[1],
                        cached_arbitrage_data=res1[2],
                        cached_yata_data=res1[3],
                        last_market_poll_mono=res1[12],
                        last_bazaar_poll_mono=res1[13],
                        send_alerts=True,
                    )
                m_disp.assert_called_once()
                m_liq.assert_called_once()
                m_baz.assert_called_once()
                self.assertEqual(store.get_last_daily_display_date(), datetime.now().strftime("%Y-%m-%d"))

    def test_empty_blood_bag_api_sync_and_permission_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = local_state.LocalStateStore(Path(tmpdir) / "local_state.json")
            synced = store.sync_empty_blood_bags_from_api(18)
            self.assertEqual(synced["empty_blood_bags"], 18)
            self.assertFalse(synced["low_stock"])

            synced_low = store.sync_empty_blood_bags_from_api(10)
            self.assertTrue(synced_low["low_stock"])

        # Permission error code 16 returns ok=False, permission_error=True without raising
        sess = MagicMock()
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {"error": {"code": 16, "error": "Access level of this key is not high enough"}}
        sess.get.return_value = resp
        tc = torn_client.TornClient(api_key="dummy_key", session=sess)
        inv = tc.fetch_inventory(config.MUSEUM_AND_MEDICAL_CATEGORIES)
        self.assertFalse(inv["ok"])
        self.assertTrue(inv["permission_error"])
        self.assertEqual(sess.get.call_count, 1)  # Aborts early on permission error


if __name__ == "__main__":
    unittest.main()
