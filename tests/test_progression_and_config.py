"""Offline unit tests for configurable curfew, progression unlocks, Direct Resale mode, and feature gating."""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

import config
import discord_notifier
import local_state
import main
import torn_client
import yata_client


def _base_profile(
    museum_unlocked: bool = True,
    has_bazaar: bool = True,
    has_display_case: bool = True,
    is_in_torn: bool = True,
) -> dict:
    return {
        "fetched_at": 1_800_000_000,
        "profile": {"id": 100001, "name": "TestPlayer", "level": 36, "status": {"state": "Okay"}},
        "travel": {
            "destination": "Torn" if is_in_torn else "Mexico",
            "is_in_torn": is_in_torn,
            "is_flying": not is_in_torn,
            "is_abroad": False,
            "is_landing_soon": False,
            "time_left": 0 if is_in_torn else 900,
        },
        "money": {
            "wallet": 100_000,
            "faction_vault": 0,
            "stocks_value": 0,
            "city_bank": {"amount": 500_000_000, "until": 1_800_500_000, "time_left": 500_000, "is_matured": False},
        },
        "cooldowns": {"drug": 1000, "medical": 21600, "max_medical": 21600, "booster": 1000},
        "bars": {
            "energy": {"current": 50, "maximum": 100},
            "nerve": {"current": 10, "maximum": 74},
            "life": {"current": 500, "maximum": 1000},
        },
        "organized_crime": {"active": False, "suppress_overseas_alerts": False},
        "faction": {"id": 42, "name": "Test Faction", "ranked_war": {"ok": True, "state": "none"}, "chain": {}},
        "education": {"education_timeleft": 3600, "is_finished": False},
        "hospital": {"in_hospital": False, "time_left": 0},
        "unlocks": {
            "museum_unlocked": museum_unlocked,
            "has_bazaar": has_bazaar,
            "has_display_case": has_display_case,
        },
    }


def _sample_yata_for_modes() -> dict:
    return {
        "ok": True,
        "fetched_at": 1_800_000_000,
        "fresh_countries": {
            "cay": {
                "country_code": "cay",
                "country_name": "Cayman Islands",
                "age_seconds": 30,
                "items": [
                    {
                        "id": 618,
                        "name": "Stingray Plushie",
                        "category": "Plushie",
                        "quantity": 500,
                        "cost": 400,
                        "country_code": "cay",
                        "country_name": "Cayman Islands",
                        "age_seconds": 30,
                    },
                ],
            },
            "can": {
                "country_code": "can",
                "country_name": "Canada",
                "age_seconds": 40,
                "items": [
                    {
                        "id": 261,
                        "name": "Wolverine Plushie",
                        "category": "Plushie",
                        "quantity": 500,
                        "cost": 30,
                        "country_code": "can",
                        "country_name": "Canada",
                        "age_seconds": 40,
                    },
                ],
            },
        },
        "stale_countries": [],
    }


class TestProgressionAndConfig(unittest.TestCase):
    def test_custom_sleep_curfew_and_disabled_when_equal(self) -> None:
        # Custom 22:00 - 05:00 window via config patch
        eve_dt = datetime(2026, 12, 1, 21, 0)  # 9:00 PM
        with (
            patch("yata_client.config.SLEEP_START_HOUR", 22),
            patch("yata_client.config.SLEEP_END_HOUR", 5),
        ):
            # 180m + 5m = 185m -> 12:05 AM -> misses 10:00 PM curfew
            miss = yata_client.evaluate_travel_curfew(180, now_dt=eve_dt)
            self.assertTrue(miss["misses_curfew"])
            self.assertFalse(miss["in_sleep_window"])
            self.assertIn("Won't reach Torn by 10:00 PM", miss["curfew_warning"])

            # 23:30 is inside 10 PM - 5 AM sleep window
            sleep_dt = datetime(2026, 12, 1, 23, 30)
            sleeping = yata_client.evaluate_travel_curfew(46, now_dt=sleep_dt)
            self.assertTrue(sleeping["in_sleep_window"])
            self.assertIn("Sleep hours (10 PM–5 AM)", sleeping["curfew_warning"])

        # Disabled cleanly when SLEEP_START_HOUR == SLEEP_END_HOUR
        with (
            patch("yata_client.config.SLEEP_START_HOUR", 0),
            patch("yata_client.config.SLEEP_END_HOUR", 0),
        ):
            disabled = yata_client.evaluate_travel_curfew(180, now_dt=eve_dt)
            self.assertFalse(disabled["misses_curfew"])
            self.assertFalse(disabled["in_sleep_window"])
            self.assertIsNone(disabled["curfew_warning"])
            self.assertEqual(disabled["est_return_time"], "12:05 AM")

    def test_detect_account_unlocks_auto_and_overrides(self) -> None:
        # Full veteran account: course 21 + "+ Museum unlocked", bazaar.exists=True, display.items non-empty
        raw_full = {
            "education": {"complete": [1, 14, 21]},
            "perks": {"education": ["+ Museum unlocked"]},
            "bazaar": {"exists": True, "is_open": True, "items": []},
            "display": {"items": [{"id": 258, "quantity": 1}]},
        }
        self.assertEqual(
            torn_client.detect_account_unlocks(raw_full, "auto", "auto", "auto"),
            {"museum_unlocked": True, "has_bazaar": True, "has_display_case": True},
        )

        # Newer player: no course 21, no museum perk, bazaar.exists=False, empty display.items
        raw_new = {
            "education": {"complete": [1, 14]},
            "perks": {"education": []},
            "bazaar": {"exists": False, "is_open": False, "items": []},
            "display": {"items": []},
        }
        self.assertEqual(
            torn_client.detect_account_unlocks(raw_new, "auto", "auto", "auto"),
            {"museum_unlocked": False, "has_bazaar": False, "has_display_case": False},
        )

        # Explicit .env overrides win over API auto-detection
        self.assertEqual(
            torn_client.detect_account_unlocks(raw_new, "true", "true", "true"),
            {"museum_unlocked": True, "has_bazaar": True, "has_display_case": True},
        )
        self.assertEqual(
            torn_client.detect_account_unlocks(raw_full, "false", "false", "false"),
            {"museum_unlocked": False, "has_bazaar": False, "has_display_case": False},
        )

    def test_museum_unlocked_vs_direct_resale_mode_and_fee(self) -> None:
        yata_data = _sample_yata_for_modes()
        # Own 100 of Wolverine (above surplus cap 50 in Museum mode), 0 of Stingray
        owned = {618: 0, 261: 100}
        market_items = {
            618: {"lowest_price": 5_000},   # Cayman: 46m RT; resale 5000 vs cost 400
            261: {"lowest_price": 10_000},  # Canada: 54m RT; resale 10000 vs cost 30 -> huge $/min
        }

        # 1) museum_unlocked=True -> strict owned-first + 10-pt valuation; Wolverine filtered by surplus cap 50
        rec_museum = yata_client.recommend_smart_flights(
            yata_data,
            owned_counts=owned,
            points_market_price=35_000,
            travel_method="Airstrip",
            travel_capacity=13,
            market_items=market_items,
            museum_unlocked=True,
            has_bazaar=True,
        )
        self.assertEqual(rec_museum["valuation_mode"], "museum_points")
        self.assertEqual(rec_museum["mode_label"], "Museum Set Mode")
        self.assertEqual(rec_museum["top_pick"]["id"], 618)
        self.assertEqual(len(rec_museum["skipped_surplus"]), 1)

        # 2) museum_unlocked=False, has_bazaar=False -> Direct Resale Mode, -5% Item Market fee, no surplus filter
        rec_no_baz = yata_client.recommend_smart_flights(
            yata_data,
            owned_counts=owned,
            points_market_price=35_000,
            travel_method="Airstrip",
            travel_capacity=13,
            market_items=market_items,
            museum_unlocked=False,
            has_bazaar=False,
        )
        self.assertEqual(rec_no_baz["valuation_mode"], "direct_resale")
        self.assertEqual(rec_no_baz["mode_label"], "Direct Resale Mode — Museum Locked")
        self.assertEqual(rec_no_baz["skipped_surplus"], [])
        self.assertEqual(rec_no_baz["top_pick"]["id"], 261)  # Canada Wolverine wins $/min
        # 10,000 * 0.95 - 30 = 9,470 unit profit -> * 13 = 123,110
        self.assertEqual(rec_no_baz["top_pick"]["est_unit_profit"], 9_470.0)
        self.assertEqual(rec_no_baz["top_pick"]["est_profit_per_trip"], 123_110)

        # 3) museum_unlocked=False, has_bazaar=True -> 0% fee (10,000 - 30 = 9,970)
        rec_with_baz = yata_client.recommend_smart_flights(
            yata_data,
            owned_counts=owned,
            points_market_price=35_000,
            travel_method="Airstrip",
            travel_capacity=13,
            market_items=market_items,
            museum_unlocked=False,
            has_bazaar=True,
        )
        self.assertEqual(rec_with_baz["top_pick"]["est_unit_profit"], 9_970.0)

        # 4) recommend_abroad_buy respects museum_unlocked=False as well
        abroad_resale = yata_client.recommend_abroad_buy(
            "Canada",
            yata_data,
            owned_counts=owned,
            travel_capacity=13,
            market_items=market_items,
            museum_unlocked=False,
            has_bazaar=False,
        )
        self.assertEqual(abroad_resale["valuation_mode"], "direct_resale")
        self.assertEqual(abroad_resale["top_buy"]["est_unit_profit"], 9_470.0)

        # 5) Discord Smart Flight embed renders Direct Resale Mode label & profit label cleanly
        sess = MagicMock()
        resp = MagicMock()
        resp.status_code = 204
        sess.post.return_value = resp
        dn = discord_notifier.DiscordNotifier(
            webhook_url="https://example.invalid/default",
            session=sess,
            channel_webhooks={"travel": "https://example.invalid/travel"},
        )
        self.assertTrue(dn.send_smart_flight_alert(rec_no_baz))
        desc = sess.post.call_args.kwargs["json"]["embeds"][0]["description"]
        self.assertIn("Direct Resale Mode — Museum Locked", desc)
        self.assertIn("-5% Item Market fee", desc)
        self.assertIn("Direct Resale Est.:", desc)
        self.assertNotIn("You own:", desc)

        # 6) Direct Resale Mode also omits You own on outbound/abroad landing alerts (even fallback when rec=None)
        sess.post.reset_mock()
        prof_outbound_locked = _base_profile(museum_unlocked=False, has_bazaar=False, is_in_torn=False)
        prof_outbound_locked["travel"] = {
            "destination": "Canada",
            "is_in_torn": False,
            "is_flying": True,
            "is_abroad": False,
            "is_landing_soon": True,
            "time_left": 45,
        }
        prof_outbound_locked["travel_capacity"] = 13
        prof_outbound_locked["money"]["wallet"] = 450_000
        sent_out = dn.evaluate_and_notify(
            prof_outbound_locked,
            {"sets": {}, "blood_bags": {}},
            yata_data,
            abroad_buy_recommendation=None,
            market_items=market_items,
            owned_counts=owned,
        )
        self.assertIn("flight_landing", sent_out)
        desc_out = sess.post.call_args.kwargs["json"]["embeds"][0]["description"]
        self.assertIn("**Wallet at Risk:** $450,000", desc_out)
        self.assertIn("Carry: $390", desc_out)
        self.assertIn("Direct Resale Est.:", desc_out)
        self.assertNotIn("You own:", desc_out)

    def test_travel_method_wlt_and_business_tables(self) -> None:
        yata_data = _sample_yata_for_modes()
        rec_wlt = yata_client.recommend_smart_flights(
            yata_data,
            owned_counts={618: 0},
            points_market_price=35_000,
            travel_method="wlt",
            travel_capacity=13,
        )
        self.assertEqual(rec_wlt["travel_method"], "WLT")
        self.assertEqual(rec_wlt["top_pick"]["roundtrip_minutes"], config.TRAVEL_ROUNDTRIP_MINUTES_WLT["cay"])

        rec_biz = yata_client.recommend_smart_flights(
            yata_data,
            owned_counts={618: 0},
            points_market_price=35_000,
            travel_method="business",
            travel_capacity=13,
        )
        self.assertEqual(rec_biz["travel_method"], "Business")
        self.assertEqual(rec_biz["top_pick"]["roundtrip_minutes"], config.TRAVEL_ROUNDTRIP_MINUTES_BUSINESS["cay"])

    def test_feature_gating_for_museum_bazaar_and_display_case(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = local_state.LocalStateStore(Path(tmpdir) / "local_state.json")
            session = MagicMock()
            resp = MagicMock()
            resp.status_code = 204
            session.post.return_value = resp
            dn = discord_notifier.DiscordNotifier(
                webhook_url="https://example.invalid/default",
                session=session,
                cooldowns={},
            )

            # Gated profile: museum=False, bazaar=False, display=False
            prof_locked = _base_profile(museum_unlocked=False, has_bazaar=False, has_display_case=False)
            self.assertFalse(main.should_run_bazaar_poll(None, 1000.0, prof_locked))
            self.assertFalse(main.should_run_display_poll(store, prof_locked, now_dt=datetime(2026, 12, 6, 8, 0)))

            # Even if all reports have actionable items, evaluate_and_notify suppresses Museum, Bazaar, Liquidation & Display alerts
            arb_profitable = {
                "sets": {
                    "plushie_set": {"label": "Plushie Set", "is_profitable": True, "net_profit": 25_000},
                    "flower_set": {"label": "Flower Set", "is_profitable": True, "net_profit": 25_000},
                },
                "blood_bags": {},
            }
            sent = dn.evaluate_and_notify(
                prof_locked,
                arb_profitable,
                {"ok": False},
                bazaar_report={"ok": True, "flagged": [{"name": "Test", "action": "LOWER", "quantity": 1, "current_price": 100, "lowest_market_price": 80, "recommended_price": 78}], "lower_count": 1, "raise_count": 0, "total_listings": 1},
                display_report={"ok": True, "missing_count": 1, "missing_items": [{"id": 1, "name": "Car", "category": "Car", "amount": 1}]},
                liquidation_report={"ok": True, "candidate_count": 1, "batch_items": [{"name": "Car", "recommended_qty": 1, "sellable_qty": 1, "recommended_price": 100_000, "line_total": 100_000}], "total_unlockable_cash": 100_000},
                ready_museum_sets={"available": True, "has_ready_sets": True, "complete_plushie_sets": 1, "complete_flower_sets": 0, "total_points": 10},
            )
            self.assertNotIn("arbitrage_plushie_set", sent)
            self.assertNotIn("arbitrage_flower_set", sent)
            self.assertNotIn("museum_sets_ready", sent)
            self.assertNotIn("bazaar_reprice", sent)
            self.assertNotIn("display_case_collector", sent)
            self.assertNotIn("liquidation_advisor", sent)

            # Display alerts toggle false also disables Display scan & alert even when has_display_case=True
            prof_disp = _base_profile(museum_unlocked=True, has_bazaar=True, has_display_case=True)
            with (
                patch("main.config.ENABLE_DISPLAY_CASE_ALERTS", False),
                patch("discord_notifier.config.ENABLE_DISPLAY_CASE_ALERTS", False),
            ):
                self.assertFalse(main.should_run_display_poll(store, prof_disp, now_dt=datetime(2026, 12, 6, 8, 0)))
                sent_disp_off = dn.evaluate_and_notify(
                    prof_disp,
                    {"sets": {}, "blood_bags": {}},
                    {"ok": False},
                    display_report={"ok": True, "missing_count": 1, "missing_items": [{"id": 1, "name": "Car", "category": "Car", "amount": 1}]},
                )
                self.assertNotIn("display_case_collector", sent_disp_off)

            # run_cycle skips bazaar & display API calls when has_bazaar=False & has_display_case=False
            mock_tc = MagicMock()
            mock_tc.fetch_account_profile.return_value = prof_locked
            mock_tc.fetch_all_tracked_markets.return_value = {"items": {}, "points": {"lowest_price": 35_000}, "errors": {}}
            mock_tc.fetch_stocks_portfolio.return_value = {"ok": True, "holdings": [], "total_value": 0, "ready_dividends": [], "ready_count": 0, "global_stocks": {}}
            mock_tc.fetch_bank_rates.return_value = {"ok": False}
            mock_tc.fetch_torn_items_catalog.return_value = {"ok": True, "catalog": {}}
            mock_tc.fetch_museum_and_medical_inventory.return_value = {"ok": True, "counts_by_id": {}, "empty_blood_bags": 20}
            mock_tc.rate_limiter.requests_in_window.return_value = 3

            mock_yata = MagicMock()
            mock_yata.fetch_overseas_stock.return_value = _sample_yata_for_modes()

            with patch("main.config.SNAPSHOT_PATH", Path(tmpdir) / "snapshot.json"):
                res = main.run_cycle(
                    torn_client=mock_tc,
                    yata_client=mock_yata,
                    notifier=dn,
                    state_store=store,
                    cycle_num=1,
                    run_markets=True,
                    run_bazaar=True,
                    run_display=True,
                    run_weekly=False,
                    send_alerts=False,
                )
            mock_tc.fetch_user_bazaar.assert_not_called()
            mock_tc.fetch_user_display_case.assert_not_called()
            self.assertIsNone(res[5])  # bazaar_report
            self.assertEqual(res[6]["valuation_mode"], "direct_resale")  # flight_recommendation
            self.assertIsNone(res[7])  # display_report
            self.assertIsNone(res[8])  # liquidation_report
            self.assertIsNone(res[9])  # ready_museum_sets

            # Display Case & Liquidation are also suppressed in evaluate_and_notify when abroad
            prof_abroad = _base_profile(museum_unlocked=True, has_bazaar=True, has_display_case=True, is_in_torn=False)
            sent_abroad = dn.evaluate_and_notify(
                prof_abroad,
                {"sets": {}, "blood_bags": {}},
                {"ok": False},
                display_report={"ok": True, "missing_count": 1, "missing_items": [{"id": 1, "name": "Car", "category": "Car", "amount": 1}]},
                liquidation_report={"ok": True, "candidate_count": 1, "batch_items": [{"name": "Car", "recommended_qty": 1, "sellable_qty": 1, "recommended_price": 100_000, "line_total": 100_000}], "total_unlockable_cash": 100_000},
            )
            self.assertNotIn("display_case_collector", sent_abroad)
            self.assertNotIn("liquidation_advisor", sent_abroad)

    def test_liquidation_decoupled_from_display_case_alerts(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = local_state.LocalStateStore(Path(tmpdir) / "local_state.json")
            dn = discord_notifier.DiscordNotifier(webhook_url="https://example.invalid/default", session=MagicMock())
            prof_no_disp = _base_profile(museum_unlocked=True, has_bazaar=True, has_display_case=False)
            prof_disp_muted = _base_profile(museum_unlocked=True, has_bazaar=True, has_display_case=True)
            prof_disp_muted["items"] = {"display": [{"id": 10, "quantity": 1}]}

            with patch("main.config.ENABLE_DISPLAY_CASE_ALERTS", False):
                self.assertFalse(main.should_run_display_poll(store, prof_disp_muted, now_dt=datetime(2026, 12, 6, 8, 0)))
                self.assertTrue(main.should_run_daily_liquidation_poll(store, prof_disp_muted, now_dt=datetime(2026, 12, 6, 8, 0)))

            mock_tc = MagicMock()
            mock_tc.fetch_account_profile.return_value = prof_no_disp
            mock_tc.fetch_all_tracked_markets.return_value = {"items": {}, "points": {"lowest_price": 35_000}, "errors": {}}
            mock_tc.fetch_stocks_portfolio.return_value = {"ok": True, "holdings": [], "total_value": 0, "ready_dividends": [], "ready_count": 0, "global_stocks": {}}
            mock_tc.fetch_bank_rates.return_value = {"ok": False}
            mock_tc.fetch_torn_items_catalog.return_value = {"ok": True, "catalog": {}}
            mock_tc.fetch_museum_and_medical_inventory.return_value = {"ok": True, "counts_by_id": {}, "empty_blood_bags": 25}
            mock_tc.fetch_inventory.return_value = {"ok": True, "items": [{"id": 87, "name": "Echo S4", "category": "Car", "amount": 2}], "empty_blood_bags": 25}
            mock_tc.rate_limiter.requests_in_window.return_value = 3
            mock_yata = MagicMock()
            mock_yata.fetch_overseas_stock.return_value = _sample_yata_for_modes()

            liq_ok = {"ok": True, "candidate_count": 1, "batch_items": [], "cars": [], "total_unlockable_cash": 50_000}
            with (
                patch("main.config.SNAPSHOT_PATH", Path(tmpdir) / "snapshot.json"),
                patch("main.config.ENABLE_DISPLAY_CASE_ALERTS", False),
                patch("main.display_collector.run_display_case_check") as m_disp,
                patch("main.liquidation_advisor.run_liquidation_check", return_value=liq_ok) as m_liq,
            ):
                res = main.run_cycle(
                    torn_client=mock_tc,
                    yata_client=mock_yata,
                    notifier=dn,
                    state_store=store,
                    cycle_num=1,
                    run_markets=True,
                    run_bazaar=False,
                    run_display=True,
                    run_weekly=False,
                    send_alerts=False,
                )
            m_disp.assert_not_called()
            mock_tc.fetch_user_display.assert_not_called()
            mock_tc.fetch_inventory.assert_called_once()
            m_liq.assert_called_once()
            self.assertIsNone(res[7])  # display_report skipped
            self.assertEqual(res[8], liq_ok)  # liquidation_report ran cleanly!

    def test_fmt_curfew_suffix_uses_dynamic_sleep_hours(self) -> None:
        with (
            patch("discord_notifier.config.SLEEP_START_HOUR", 22),
            patch("discord_notifier.config.SLEEP_END_HOUR", 5),
        ):
            s_miss = discord_notifier._fmt_curfew_suffix({"misses_curfew": True, "est_return_time": "12:05 AM"})
            self.assertIn("Won't reach Torn by 10:00 PM", s_miss)
            s_sleep = discord_notifier._fmt_curfew_suffix({"in_sleep_window": True, "est_return_time": "1:00 AM"})
            self.assertIn("Sleep hours (10 PM–5 AM)", s_sleep)
        with (
            patch("discord_notifier.config.SLEEP_START_HOUR", 0),
            patch("discord_notifier.config.SLEEP_END_HOUR", 0),
        ):
            s_off = discord_notifier._fmt_curfew_suffix({"misses_curfew": True, "est_return_time": "12:05 AM"})
            self.assertEqual(s_off, " | Est. back ~12:05 AM")

    def test_auto_travel_method_detection_and_capacity_airstrip_guard(self) -> None:
        yata_data = _sample_yata_for_modes()

        # 1. TRAVEL_METHOD=auto with no WLT or Airstrip perks -> 'standard' & uses Standard RT minutes
        raw_std = {
            "perks": {
                "property": [],
                "stock": ["+ 10% course time reduction (WSU)"],
                "faction": ["+ 6 travel item capacity"],
                "enhancer": ["+ 3 travel items (Large Suitcase)"],
            }
        }
        self.assertEqual(torn_client.detect_travel_method(raw_std, mode="auto"), "standard")
        self.assertEqual(torn_client.extract_travel_capacity(raw_std), 14)  # 5 base + 6 fac + 3 bag (NO +5 Airstrip!)
        with patch("main.config.TRAVEL_METHOD", "auto"):
            prof_std = {"travel_method": torn_client.detect_travel_method(raw_std, mode="auto"), "travel": {}}
            m_std = main._detect_travel_method(prof_std)
            self.assertEqual(m_std, "Standard")
            rec_std = yata_client.recommend_smart_flights(
                yata_data, owned_counts={618: 0}, points_market_price=35_000, travel_method=m_std, travel_capacity=14
            )
            self.assertEqual(rec_std["travel_method"], "Standard")
            self.assertEqual(rec_std["top_pick"]["roundtrip_minutes"], config.TRAVEL_ROUNDTRIP_MINUTES_STANDARD["cay"])

        # 2. TRAVEL_METHOD=auto with Airstrip property perk -> 'airstrip' & adds +5 fallback capacity when not listed
        raw_air = {
            "perks": {
                "property": ["+ Access to airstrip"],
                "stock": [],
                "faction": ["+ 6 travel item capacity"],
                "enhancer": ["+ 3 travel items (Large Suitcase)"],
            }
        }
        self.assertEqual(torn_client.detect_travel_method(raw_air, mode="auto"), "airstrip")
        self.assertEqual(torn_client.extract_travel_capacity(raw_air), 19)

        # 3. TRAVEL_METHOD=auto with Private Jet (WLT) stock perk -> 'wlt' (takes priority over Airstrip)
        raw_wlt = {
            "perks": {
                "property": ["+ Access to airstrip"],
                "stock": ["+ 50% travel time reduction (Private Jet)"],
            }
        }
        self.assertEqual(torn_client.detect_travel_method(raw_wlt, mode="auto"), "wlt")

        # 4. Explicit override (e.g., TRAVEL_METHOD=business) overrides auto-detection
        self.assertEqual(torn_client.detect_travel_method(raw_wlt, mode="business"), "business")
        with patch("main.config.TRAVEL_METHOD", "business"):
            self.assertEqual(
                main._detect_travel_method({"travel_method": "wlt", "travel": {}}),
                "Business",
            )


if __name__ == "__main__":
    unittest.main()
