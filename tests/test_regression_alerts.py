"""End-to-end regression suite for War alerts, Blood Extraction, Excess Blood Bags, and Error Logging."""

from __future__ import annotations

import io
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, patch

import requests

import config
import discord_notifier
import liquidation_advisor
import local_state
import main
import torn_client
import yata_client


def _make_notifier(
    *,
    user_id: str = "987654",
    default_url: str = "https://discord.invalid/default",
    with_channels: bool = True,
) -> tuple[discord_notifier.DiscordNotifier, MagicMock]:
    sess = MagicMock()
    resp = MagicMock()
    resp.status_code = 204
    resp.text = ""
    sess.post.return_value = resp
    channels = (
        {
            "urgent": "https://discord.invalid/urgent",
            "travel": "https://discord.invalid/travel",
            "finance": "https://discord.invalid/finance",
            "combat": "https://discord.invalid/combat",
            "status": "https://discord.invalid/status",
        }
        if with_channels
        else {}
    )
    dn = discord_notifier.DiscordNotifier(
        webhook_url=default_url,
        user_id=user_id,
        session=sess,
        channel_webhooks=channels,
    )
    return dn, sess


def _base_profile(
    *,
    status_state: str = "Okay",
    destination: str = "Torn",
    is_in_torn: bool = True,
    is_flying: bool = False,
    is_abroad: bool = False,
    life_curr: int = 1000,
    life_max: int = 1000,
    med_cd: int = 21_600,
    max_med_cd: int = 21_600,
    ranked_war: dict | None = None,
) -> dict:
    return {
        "fetched_at": 1_800_000_000,
        "profile": {
            "id": 100001,
            "name": "TestPlayer",
            "level": 36,
            "status": {"state": status_state},
        },
        "hospital": {"in_hospital": status_state.strip().lower() == "hospital", "time_left": 0},
        "bars": {
            "energy": {"current": 50, "maximum": 100},
            "nerve": {"current": 10, "maximum": 74},
            "life": {"current": life_curr, "maximum": life_max},
        },
        "cooldowns": {
            "drug": 1000,
            "medical": med_cd,
            "max_medical": max_med_cd,
            "booster": 0,
        },
        "money": {
            "wallet": 100_000,
            "faction_vault": 10_000_000,
            "stocks_value": 50_000_000,
            "city_bank": {
                "amount": 800_000_000,
                "until": 1_800_500_000,
                "time_left": 500_000,
                "is_matured": False,
            },
        },
        "travel": {
            "destination": destination,
            "time_left": 900 if is_flying else 0,
            "is_in_torn": is_in_torn,
            "is_flying": is_flying,
            "is_abroad": is_abroad,
            "is_landing_soon": False,
        },
        "organized_crime": {"ok": True, "active": False, "suppress_overseas_alerts": False},
        "faction": {
            "id": 42,
            "name": "Allied Faction",
            "ranked_war": ranked_war or {"ok": True, "state": "none"},
            "chain": {"current": 0, "timeout": 0},
        },
        "education": {"education_timeleft": 3600, "is_finished": False},
        "unlocks": {"museum_unlocked": True, "has_bazaar": True, "has_display_case": True},
    }


class RegressionAlertsTests(unittest.TestCase):
    def test_ranked_war_zero_winner_end_parsing_milestones_and_transient_cache_preservation(self) -> None:
        now_ts = 1_800_000_000
        # 1. winner=0, end=0 must be treated as unfinished
        raw_zero = {
            "rankedwars": [
                {
                    "id": 5501,
                    "start": now_ts + 7200,
                    "end": 0,
                    "winner": 0,
                    "factions": [
                        {"id": 42, "name": "Allied Faction"},
                        {"id": 99, "name": "Zero Corp"},
                    ],
                }
            ]
        }
        parsed = torn_client.parse_ranked_wars(raw_zero, now=now_ts, my_faction_id=42)
        self.assertEqual(parsed["state"], "upcoming")
        self.assertEqual(parsed["rw_id"], 5501)
        self.assertEqual(parsed["rw_opponent_name"], "Zero Corp")
        self.assertTrue(parsed["rw_is_upcoming"])
        self.assertTrue(parsed["suppress_long_haul"])

        # 2. Transient API failure in fetch_account_profile preserves _last_ranked_war
        tc = torn_client.TornClient(api_key="dummy_key", session=MagicMock())
        user_payload = {
            "profile": {"id": 100001, "name": "TestPlayer", "level": 36, "status": {"state": "Okay"}},
            "bars": {"life": {"current": 1000, "maximum": 1000}},
            "cooldowns": {"drug": 1000, "medical": 21600, "booster": 0},
            "money": {"wallet": 1000, "city_bank": {"amount": 0}},
            "travel": {"destination": "Torn", "time_left": 0},
            "faction": {"id": 42, "name": "Allied Faction", "tag": "AF"},
            "networth": {},
            "education": {},
            "perks": {},
            "stocks": [],
        }
        with (
            patch("torn_client.time.time", return_value=now_ts),
            patch.object(tc, "_request", side_effect=[user_payload, {"wars": {}}, user_payload, {"wars": {}}]),
            patch.object(tc, "fetch_organized_crime", return_value={"ok": True, "active": False}),
            patch.object(tc, "fetch_faction_chain", return_value={"ok": True, "current": 0, "timeout": 0}),
            patch.object(
                tc,
                "fetch_faction_ranked_wars",
                side_effect=[
                    parsed,
                    {
                        "ok": False,
                        "permission_error": False,
                        "state": "none",
                        "rw_id": None,
                        "error": "Network error calling faction/rankedwars",
                    },
                ],
            ),
        ):
            prof1 = tc.fetch_account_profile(include_faction=True)
            self.assertEqual(prof1["faction"]["ranked_war"]["rw_id"], 5501)
            prof2 = tc.fetch_account_profile(include_faction=True)
            self.assertEqual(prof2["faction"]["ranked_war"]["rw_id"], 5501)
            self.assertEqual(prof2["faction"]["ranked_war"]["state"], "upcoming")

        # 3. All 4 RW milestones fire cleanly on combat channel with persistence
        with tempfile.TemporaryDirectory() as tmpdir:
            store = local_state.LocalStateStore(Path(tmpdir) / "state.json")
            dn, sess = _make_notifier()
            for rw_state, left, active, expected in (
                ("scheduled", 36 * 3600, False, "rw_matched"),
                ("scheduled", 20 * 3600, False, "rw_24h"),
                ("upcoming", 1800, False, "rw_1h"),
                ("active", 0, True, "rw_started"),
            ):
                prof = _base_profile(
                    ranked_war={
                        "ok": True,
                        "state": rw_state,
                        "rw_id": 5501,
                        "rw_opponent_name": "Zero Corp",
                        "rw_start_ts": now_ts + left,
                        "rw_is_upcoming": not active,
                        "rw_is_active": active,
                        "rw_time_left_seconds": left,
                        "suppress_long_haul": rw_state in ("upcoming", "active"),
                    }
                )
                sent = dn.evaluate_and_notify(prof, {"sets": {}, "blood_bags": {}}, {"ok": False}, state_store=store)
                self.assertIn(expected, sent)
            self.assertEqual(store.get_notified_rw_milestones(5501), ["matched", "24h", "1h", "started"])

    def test_war_time_travel_warning_and_active_rw_stale_cache_filter(self) -> None:
        dn, sess = _make_notifier()
        # (a) Upcoming RW in 1.5h blocks even Mexico/Cayman if flight takes longer -> top_pick is None
        yata_far_only = yata_client.YataClient().parse_payload(
            {
                "stocks": {
                    "chi": {
                        "update": 1_800_000_000 - 30,
                        "stocks": [{"id": 276, "name": "Peony", "quantity": 500, "cost": 5000}],
                    }
                }
            },
            now=1_800_000_000,
        )
        blocked_rec = yata_client.recommend_smart_flights(
            yata_far_only,
            owned_counts={276: 0},
            points_market_price=35_000,
            travel_method="Standard",
            rw_time_left_seconds=5400,
            rw_is_active=False,
            rw_opponent_name="Iron Wolves",
            rw_start_ts=1_800_005_400,
            rw_is_upcoming=True,
        )
        self.assertIsNone(blocked_rec["top_pick"])
        prof_upcoming = _base_profile(
            ranked_war={
                "ok": True,
                "state": "upcoming",
                "rw_id": 888,
                "rw_opponent_name": "Iron Wolves",
                "rw_start_ts": 1_800_005_400,
                "rw_is_upcoming": True,
                "rw_is_active": False,
                "rw_time_left_seconds": 5400,
                "suppress_long_haul": True,
            }
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            store = local_state.LocalStateStore(Path(tmpdir) / "state.json")
            # Mark rw_24h already notified so only travel warning is tested
            store.mark_rw_milestone_notified(888, "matched")
            store.mark_rw_milestone_notified(888, "24h")
            sent = dn.evaluate_and_notify(
                prof_upcoming,
                {"sets": {}, "blood_bags": {}},
                yata_far_only,
                flight_recommendation=blocked_rec,
                state_store=store,
            )
            self.assertEqual(sent, ["rw_no_fly"])
            self.assertEqual(sess.post.call_args.args[0], "https://discord.invalid/travel")
            embed = sess.post.call_args.kwargs["json"]["embeds"][0]
            self.assertIn("All Flights Blocked", embed["title"])
            self.assertIn("Iron Wolves", embed["description"])

            # Repeated cycle within 1h -> throttled
            sent_again = dn.evaluate_and_notify(
                prof_upcoming,
                {"sets": {}, "blood_bags": {}},
                yata_far_only,
                flight_recommendation=blocked_rec,
                state_store=store,
            )
            self.assertEqual(sent_again, [])

            # (b) Active RW with cached exact_duration_filtered=True flight_rec still strips LONG_HAUL_COUNTRIES
            dn2, sess2 = _make_notifier()
            stale_cached_rec = {
                "ok": True,
                "exact_duration_filtered": True,
                "rw_long_haul_suppressed": False,
                "rw_is_active": False,
                "travel_capacity": 19,
                "recommendations": [
                    {
                        "country_code": "chi",
                        "country_name": "China",
                        "name": "Panda Plushie",
                        "quantity": 500,
                        "cost": 400,
                        "age_seconds": 60,
                        "owned": 0,
                        "roundtrip_minutes": 458,
                        "est_unit_profit": 20_000,
                        "est_profit_per_trip": 380_000,
                        "est_profit_per_minute": 829.7,
                    },
                    {
                        "country_code": "mex",
                        "country_name": "Mexico",
                        "name": "Jaguar Plushie",
                        "quantity": 500,
                        "cost": 10_000,
                        "age_seconds": 60,
                        "owned": 0,
                        "roundtrip_minutes": 48,
                        "est_unit_profit": 15_000,
                        "est_profit_per_trip": 285_000,
                        "est_profit_per_minute": 5937.5,
                    },
                ],
                "top_pick": {
                    "country_code": "chi",
                    "country_name": "China",
                    "name": "Panda Plushie",
                    "quantity": 500,
                    "cost": 400,
                    "age_seconds": 60,
                    "owned": 0,
                },
                "runner_ups": [],
            }
            prof_active = _base_profile(
                ranked_war={
                    "ok": True,
                    "state": "active",
                    "rw_id": 888,
                    "rw_opponent_name": "Iron Wolves",
                    "rw_start_ts": 1_800_000_000,
                    "rw_is_upcoming": False,
                    "rw_is_active": True,
                    "rw_time_left_seconds": 0,
                    "suppress_long_haul": True,
                }
            )
            store.mark_rw_milestone_notified(888, "started")
            sent_act = dn2.evaluate_and_notify(
                prof_active,
                {"sets": {}, "blood_bags": {}},
                {"ok": True, "high_stock_alerts": []},
                flight_recommendation=stale_cached_rec,
                state_store=store,
            )
            self.assertIn("overseas_stock", sent_act)
            flight_embed = sess2.post.call_args.kwargs["json"]["embeds"][0]
            self.assertIn("Mexico", flight_embed["title"])
            self.assertNotIn("China", flight_embed["description"])

    def test_blood_extraction_life_pct_empty_bags_and_blood_type_price(self) -> None:
        arb = {
            "sets": {},
            "blood_bags": {
                "empty_bag_price": 17_000,
                "filled_bags": [
                    {"item_id": 735, "name": "Blood Bag : B-", "lowest_price": 32_000, "gross_spread": 15_000},
                    {"item_id": 738, "name": "Blood Bag : O+", "lowest_price": 21_500, "gross_spread": 4_500},
                ],
                "best_bag": {"item_id": 735, "name": "Blood Bag : B-", "lowest_price": 32_000, "gross_spread": 15_000},
            },
        }
        yata_empty = {"ok": True, "high_stock_alerts": []}

        # 1. Fires at 75% life with empty_blood_bags > 0 and lowercase "okay", showing USER_BLOOD_TYPE price
        dn1, sess1 = _make_notifier()
        with patch("config.USER_BLOOD_TYPE", "O+"), patch("config.BLOOD_DRAW_MIN_LIFE_PCT", 50):
            sent = dn1.evaluate_and_notify(
                _base_profile(status_state="okay", life_curr=750, life_max=1000, med_cd=0),
                arb,
                yata_empty,
                bag_state={"empty_blood_bags": 25},
            )
        self.assertIn("med_cooldown_zero", sent)
        self.assertEqual(sess1.post.call_args.args[0], "https://discord.invalid/status")
        desc = sess1.post.call_args.kwargs["json"]["embeds"][0]["description"]
        self.assertIn("75% Life", desc)
        self.assertIn("Blood Bag : O+", desc)
        self.assertIn("$21,500", desc)
        self.assertNotIn("Blood Bag : B-", desc)

        # 2. Falls back to best_bag when USER_BLOOD_TYPE is unset
        dn2, sess2 = _make_notifier()
        with patch("config.USER_BLOOD_TYPE", ""), patch("config.BLOOD_DRAW_MIN_LIFE_PCT", 50):
            sent_unset = dn2.evaluate_and_notify(
                _base_profile(life_curr=750, life_max=1000, med_cd=0),
                arb,
                yata_empty,
                bag_state={"empty_blood_bags": 25},
            )
        self.assertIn("med_cooldown_zero", sent_unset)
        self.assertIn("Blood Bag : B-", sess2.post.call_args.kwargs["json"]["embeds"][0]["description"])

        # 3. Suppressed at 40% life (< 50%)
        dn3, _ = _make_notifier()
        with patch("config.BLOOD_DRAW_MIN_LIFE_PCT", 50):
            self.assertNotIn(
                "med_cooldown_zero",
                dn3.evaluate_and_notify(
                    _base_profile(life_curr=400, life_max=1000, med_cd=0),
                    arb,
                    yata_empty,
                    bag_state={"empty_blood_bags": 25},
                ),
            )

        # 4. Suppressed when empty_blood_bags == 0
        dn4, _ = _make_notifier()
        with patch("config.BLOOD_DRAW_MIN_LIFE_PCT", 50):
            self.assertNotIn(
                "med_cooldown_zero",
                dn4.evaluate_and_notify(
                    _base_profile(life_curr=1000, life_max=1000, med_cd=0),
                    arb,
                    yata_empty,
                    bag_state={"empty_blood_bags": 0},
                ),
            )

    def test_excess_blood_bag_ids_hourly_throttle_thresholds_and_prices(self) -> None:
        # Exact Torn ID mapping check
        self.assertEqual(
            config.STANDARD_BLOOD_BAG_TYPES,
            {
                732: "A+",
                733: "A-",
                734: "B+",
                735: "B-",
                736: "AB+",
                737: "AB-",
                738: "O+",
                739: "O-",
            },
        )
        market = {
            732: {"lowest_price": 20_000},
            734: {"lowest_price": 21_000},
            738: {"lowest_price": 22_000},
            1012: {"lowest_price": 30_000},
        }
        with tempfile.TemporaryDirectory() as tmpdir:
            store = local_state.LocalStateStore(Path(tmpdir) / "state.json")

            # 149 own A+ (49 excess < 50) + Irradiated excess -> NO hourly alert
            rep_149 = liquidation_advisor.analyze_excess_blood_bags(
                owned_counts={732: 149, 1012: 20},
                market_items=market,
                user_blood_type="A+",
                blood_bag_reserve=100,
                irradiated_reserve=5,
            )
            self.assertTrue(rep_149["has_excess"])
            dn1, sess1 = _make_notifier()
            sent_149 = dn1.evaluate_and_notify(
                _base_profile(),
                {"sets": {}, "blood_bags": {}},
                {"ok": False},
                state_store=store,
                excess_blood_report=rep_149,
            )
            self.assertNotIn("excess_blood_bags", sent_149)
            self.assertEqual(sess1.post.call_count, 0)

            # 1 non-matching B+ (734) -> fires hourly alert immediately
            rep_bplus = liquidation_advisor.analyze_excess_blood_bags(
                owned_counts={732: 149, 734: 1, 1012: 20},
                market_items=market,
                user_blood_type="A+",
                blood_bag_reserve=100,
                irradiated_reserve=5,
            )
            sent_bplus = dn1.evaluate_and_notify(
                _base_profile(),
                {"sets": {}, "blood_bags": {}},
                {"ok": False},
                state_store=store,
                excess_blood_report=rep_bplus,
            )
            self.assertEqual(sent_bplus, ["excess_blood_bags"])
            desc_b = sess1.post.call_args.kwargs["json"]["embeds"][0]["description"]
            self.assertIn("Blood Bag : B+", desc_b)
            self.assertNotIn("Blood Bag : A+", desc_b)
            self.assertNotIn("Blood Bag : Irradiated", desc_b)
            self.assertIn("Mkt: $21,000", desc_b)
            self.assertIn("Rec (-2%): $20,580", desc_b)
            self.assertIn("Total: **$20,580**", desc_b)

            # < 60m -> throttled even with 150 own A+
            rep_150 = liquidation_advisor.analyze_excess_blood_bags(
                owned_counts={732: 150, 1012: 20},
                market_items=market,
                user_blood_type="A+",
                blood_bag_reserve=100,
                irradiated_reserve=5,
            )
            sent_throttled = dn1.evaluate_and_notify(
                _base_profile(),
                {"sets": {}, "blood_bags": {}},
                {"ok": False},
                state_store=store,
                excess_blood_report=rep_150,
            )
            self.assertNotIn("excess_blood_bags", sent_throttled)

            # Advance clock past 60m -> 150 own A+ fires, Abroad suppressed
            st = store.load()
            st["excess_blood_bags_alert_state"]["last_alerted_ts"] -= 3601
            store.save(st)
            sent_abroad = dn1.evaluate_and_notify(
                _base_profile(status_state="Abroad", destination="Mexico", is_in_torn=False, is_abroad=True),
                {"sets": {}, "blood_bags": {}},
                {"ok": False},
                state_store=store,
                excess_blood_report=rep_150,
            )
            self.assertNotIn("excess_blood_bags", sent_abroad)

            sent_150 = dn1.evaluate_and_notify(
                _base_profile(),
                {"sets": {}, "blood_bags": {}},
                {"ok": False},
                state_store=store,
                excess_blood_report=rep_150,
            )
            self.assertEqual(sent_150, ["excess_blood_bags"])
            desc_150 = sess1.post.call_args.kwargs["json"]["embeds"][0]["description"]
            self.assertIn("Blood Bag : A+", desc_150)
            self.assertIn("Mkt: $20,000", desc_150)
            self.assertIn("Rec (-2%): $19,600", desc_150)
            self.assertIn("Total: **$980,000**", desc_150)

            # Daily liquidation embed also displays Mkt:, Rec (-2%):, Total: on overflow & legacy blood bag rows
            dn_daily, sess_daily = _make_notifier()
            overflow_liq = {
                "ok": True,
                "candidate_count": 2,
                "batch_mode": "solo",
                "mode_banner": liquidation_advisor.MODE_BANNER_SOLO,
                "batch_items": [
                    {
                        "item_id": 999,
                        "name": "Expensive Car",
                        "category": "Car",
                        "is_car": True,
                        "is_blood_bag": False,
                        "in_display": True,
                        "owned_qty": 1,
                        "sellable_qty": 1,
                        "recommended_qty": 1,
                        "lowest_market_price": 5_000_000,
                        "reference_market_price": 5_000_000,
                        "recommended_price": 4_900_000,
                        "line_total": 4_900_000,
                    }
                ],
                "blood_bags": rep_150["sellable_bags"],
                "batch_total": 4_900_000,
                "backlog_stacks": 1,
                "backlog_units": 65,
                "backlog_value": 1_000_000,
                "total_unlockable_cash": 6_350_000,
            }
            self.assertTrue(dn_daily.send_liquidation_alert(overflow_liq))
            liq_desc = sess_daily.post.call_args.kwargs["json"]["embeds"][0]["description"]
            self.assertIn("Blood Bag : A+", liq_desc)
            self.assertIn("Blood Bag : Irradiated", liq_desc)
            self.assertIn("Mkt: $20,000", liq_desc)
            self.assertIn("Rec (-2%): $19,600", liq_desc)
            self.assertIn("Total: **$980,000**", liq_desc)
            self.assertIn("Mkt: $30,000", liq_desc)
            self.assertIn("Rec (-2%): $29,400", liq_desc)
            self.assertIn("Total: **$441,000**", liq_desc)

    def test_silent_error_logging_on_discord_local_state_and_worker(self) -> None:
        # 1. DiscordNotifier.send_embed logs unconfigured, HTTP error, and RequestException
        dn_unconf, _ = _make_notifier(default_url="", with_channels=False)
        err_buf = io.StringIO()
        with redirect_stderr(err_buf):
            self.assertFalse(dn_unconf.send_embed("t1", "Title", "Desc", 0xFFFFFF, channel="status"))
        self.assertIn("Webhook unconfigured", err_buf.getvalue())

        dn_http, sess_http = _make_notifier()
        bad_resp = MagicMock()
        bad_resp.status_code = 500
        bad_resp.text = "Internal Server Error"
        sess_http.post.return_value = bad_resp
        err_buf = io.StringIO()
        with redirect_stderr(err_buf):
            self.assertFalse(dn_http.send_embed("t2", "Title", "Desc", 0xFFFFFF, channel="status"))
        self.assertIn("HTTP 500", err_buf.getvalue())
        self.assertIn("Internal Server Error", err_buf.getvalue())

        sess_http.post.side_effect = requests.RequestException("conn reset")
        err_buf = io.StringIO()
        with redirect_stderr(err_buf):
            self.assertFalse(dn_http.send_embed("t3", "Title", "Desc", 0xFFFFFF, channel="status"))
        self.assertIn("conn reset", err_buf.getvalue())

        # 2. LocalStateStore.load logs warning on corrupt JSON
        with tempfile.TemporaryDirectory() as tmpdir:
            bad_path = Path(tmpdir) / "corrupt.json"
            bad_path.write_text("{not valid json", encoding="utf-8")
            store = local_state.LocalStateStore(bad_path)
            err_buf = io.StringIO()
            with redirect_stderr(err_buf):
                loaded = store.load()
            self.assertEqual(loaded["empty_blood_bags"], None)
            self.assertIn("[LOCAL_STATE] Failed to load", err_buf.getvalue())

        # 3. main.run_worker prints full traceback on unexpected Exception
        err_buf = io.StringIO()
        out_buf = io.StringIO()
        fake_event = MagicMock()
        fake_event.is_set.side_effect = [False, True]
        with (
            patch("main.config.validate_config", return_value=[]),
            patch("main.threading.Event", return_value=fake_event),
            patch("main.signal.signal"),
            patch("main.TornClient"),
            patch("main.YataClient"),
            patch("main.DiscordNotifier"),
            patch("main.LocalStateStore"),
            patch("main.run_cycle", side_effect=RuntimeError("boom-regression")),
            redirect_stderr(err_buf),
            redirect_stdout(out_buf),
        ):
            rc = main.run_worker(no_discord=True)
        self.assertEqual(rc, 0)
        self.assertIn("Unexpected error: boom-regression", err_buf.getvalue())
        self.assertIn("Traceback (most recent call last):", err_buf.getvalue())

    def test_oc_recruiting_vs_planning_alerts_flights_and_dashboard(self) -> None:
        now_ts = 1_800_000_000

        # 1. Recruiting OC (both ready_at=None and ready_at=now -> time_left=0 in raw API)
        for ready_at in (None, now_ts):
            parsed_rec = torn_client.parse_organized_crime(
                {
                    "organizedCrime": {
                        "id": 9001,
                        "name": "Sneaky Git Grab",
                        "difficulty": 5,
                        "status": " recruiting ",
                        "executed_at": None,
                        "ready_at": ready_at,
                    }
                },
                now=now_ts,
            )
            self.assertTrue(parsed_rec["ok"])
            self.assertFalse(parsed_rec["active"])
            self.assertFalse(parsed_rec["is_planning"])
            self.assertFalse(parsed_rec["is_countdown_active"])
            self.assertTrue(parsed_rec["is_recruiting"])
            self.assertEqual(parsed_rec["name"], "Sneaky Git Grab")
            self.assertEqual(parsed_rec["status"], "recruiting")
            self.assertIsNone(parsed_rec["time_left"])
            self.assertFalse(parsed_rec["is_imminent"])
            self.assertFalse(parsed_rec["is_no_fly_window"])
            self.assertFalse(parsed_rec["suppress_overseas_alerts"])

        # Non-countdown statuses (Completed, Successful, Failed, Expired, blank) must also be inactive
        for non_cd_status in ("Completed", "Successful", "Failed", "Failure", "Expired", "", None):
            parsed_other = torn_client.parse_organized_crime(
                {
                    "organizedCrime": {
                        "id": 9002,
                        "name": "Done Job",
                        "status": non_cd_status,
                        "executed_at": None,
                        "ready_at": now_ts,
                    }
                },
                now=now_ts,
            )
            self.assertFalse(parsed_other["active"])
            self.assertFalse(parsed_other["is_planning"])
            self.assertFalse(parsed_other["is_countdown_active"])
            self.assertFalse(parsed_other["is_imminent"])
            self.assertFalse(parsed_other["is_no_fly_window"])

        # 2. Even if an upstream dict passes status='Recruiting' and time_left=0 (+ legacy flags set),
        #    Discord alerts, Smart Flights, and CLI dashboard must NOT treat it as active/imminent/suppressed
        recruiting_oc_evil = {
            "ok": True,
            "active": True,
            "is_planning": False,
            "is_recruiting": True,
            "name": "Sneaky Git Grab",
            "status": "Recruiting",
            "time_left": 0,
            "is_imminent": True,
            "is_no_fly_window": True,
            "suppress_overseas_alerts": True,
        }
        yata_multi = yata_client.YataClient().parse_payload(
            {
                "stocks": {
                    "mex": {
                        "update": now_ts - 30,
                        "stocks": [{"id": 258, "name": "Jaguar Plushie", "quantity": 500, "cost": 10_000}],
                    },
                    "chi": {
                        "update": now_ts - 30,
                        "stocks": [{"id": 274, "name": "Panda Plushie", "quantity": 500, "cost": 400}],
                    },
                }
            },
            now=now_ts,
        )
        rec_when_recruiting = yata_client.recommend_smart_flights(
            yata_multi,
            owned_counts={258: 0, 274: 0},
            points_market_price=35_000,
            travel_method="Standard",
            oc_time_left_seconds=0,
            oc_is_planning=torn_client.is_oc_countdown_active(recruiting_oc_evil),
        )
        self.assertIsNotNone(rec_when_recruiting["top_pick"])
        self.assertEqual(rec_when_recruiting["oc_filtered_countries"], [])
        self.assertIn("chi", [r["country_code"] for r in rec_when_recruiting["recommendations"]])

        prof_recruiting = _base_profile()
        prof_recruiting["organized_crime"] = recruiting_oc_evil
        dn_rec, sess_rec = _make_notifier()
        sent_rec = dn_rec.evaluate_and_notify(
            prof_recruiting,
            {"sets": {}, "blood_bags": {}},
            yata_multi,
            flight_recommendation=rec_when_recruiting,
        )
        self.assertNotIn("oc_imminent", sent_rec)
        self.assertNotIn("oc_no_fly", sent_rec)
        self.assertIn("overseas_stock", sent_rec)
        self.assertEqual(sess_rec.post.call_args.args[0], "https://discord.invalid/travel")

        dash_buf = io.StringIO()
        with redirect_stdout(dash_buf):
            main.render_dashboard(
                profile=prof_recruiting,
                market_data={"items": {}, "errors": {}},
                arbitrage_data={"sets": {}, "blood_bags": {}},
                yata_data=yata_multi,
                bag_state={"empty_blood_bags": 25, "low_stock": False},
                alerts_sent=sent_rec,
                rate_count=3,
                cycle_num=1,
                cycle_mode="USER+MARKET",
                next_user_poll=120,
                next_market_in=600,
                flight_recommendation=rec_when_recruiting,
            )
        dash_out = dash_buf.getvalue()
        self.assertIn("Sneaky Git Grab (Recruiting) | Waiting for slots — no flight block", dash_out)
        self.assertNotIn("IMMINENT <=30m", dash_out)
        self.assertNotIn("[SUPPRESSED: OC <= 4h]", dash_out)

        # 3. Planning OC with time_left=1200 (20m) STILL triggers oc_imminent and filters conflicting flights
        oc_plan_20m = torn_client.parse_organized_crime(
            {
                "organizedCrime": {
                    "id": 9003,
                    "name": "Plucking the Lotus Petal",
                    "status": "Planning",
                    "executed_at": None,
                    "ready_at": now_ts + 1200,
                }
            },
            now=now_ts,
        )
        self.assertTrue(oc_plan_20m["is_planning"])
        self.assertTrue(oc_plan_20m["is_imminent"])
        rec_20m = yata_client.recommend_smart_flights(
            yata_multi,
            owned_counts={258: 0, 274: 0},
            points_market_price=35_000,
            travel_method="Standard",
            oc_time_left_seconds=oc_plan_20m["time_left"],
            oc_is_planning=torn_client.is_oc_countdown_active(oc_plan_20m),
        )
        self.assertIsNone(rec_20m["top_pick"])
        self.assertEqual({c["country_code"] for c in rec_20m["oc_filtered_countries"]}, {"mex", "chi"})

        prof_20m = _base_profile()
        prof_20m["organized_crime"] = oc_plan_20m
        dn_20m, _ = _make_notifier()
        sent_20m = dn_20m.evaluate_and_notify(
            prof_20m,
            {"sets": {}, "blood_bags": {}},
            yata_multi,
            flight_recommendation=rec_20m,
        )
        self.assertIn("oc_imminent", sent_20m)
        self.assertNotIn("overseas_stock", sent_20m)

        # 4. Planning OC with time_left=7200 (2h) STILL triggers oc_no_fly and filters long conflicting flights
        oc_plan_2h = torn_client.parse_organized_crime(
            {
                "organizedCrime": {
                    "id": 9004,
                    "name": "Plucking the Lotus Petal",
                    "status": "Planning",
                    "executed_at": None,
                    "ready_at": now_ts + 7200,
                }
            },
            now=now_ts,
        )
        self.assertTrue(oc_plan_2h["is_planning"])
        self.assertTrue(oc_plan_2h["is_no_fly_window"])
        self.assertFalse(oc_plan_2h["is_imminent"])
        rec_2h = yata_client.recommend_smart_flights(
            yata_multi,
            owned_counts={258: 0, 274: 0},
            points_market_price=35_000,
            travel_method="Standard",
            oc_time_left_seconds=oc_plan_2h["time_left"],
            oc_is_planning=torn_client.is_oc_countdown_active(oc_plan_2h),
        )
        # Standard Mexico roundtrip is 48m + 15m buffer = 63m < 120m (allowed); China 458m (filtered)
        self.assertEqual([r["country_code"] for r in rec_2h["recommendations"]], ["mex"])
        self.assertEqual([c["country_code"] for c in rec_2h["oc_filtered_countries"]], ["chi"])

        prof_2h = _base_profile()
        prof_2h["organized_crime"] = oc_plan_2h
        dn_2h, _ = _make_notifier()
        sent_2h = dn_2h.evaluate_and_notify(
            prof_2h,
            {"sets": {}, "blood_bags": {}},
            yata_multi,
            flight_recommendation=rec_2h,
        )
        self.assertIn("oc_no_fly", sent_2h)
        self.assertNotIn("oc_imminent", sent_2h)
        self.assertIn("overseas_stock", sent_2h)


if __name__ == "__main__":
    unittest.main()
