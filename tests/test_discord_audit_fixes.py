"""Offline unit tests for Discord notification audit bug fixes & polish."""

from __future__ import annotations

import io
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

import discord_notifier
import local_state
import main
import yata_client


def _make_notifier(user_id: str = "987654") -> tuple[discord_notifier.DiscordNotifier, MagicMock]:
    session = MagicMock()
    resp = MagicMock()
    resp.status_code = 204
    session.post.return_value = resp
    webhooks = {
        "urgent": "https://discord.invalid/urgent",
        "travel": "https://discord.invalid/travel",
        "finance": "https://discord.invalid/finance",
        "combat": "https://discord.invalid/combat",
        "status": "https://discord.invalid/status",
    }
    dn = discord_notifier.DiscordNotifier(
        webhook_url="https://discord.invalid/default",
        user_id=user_id,
        session=session,
        channel_webhooks=webhooks,
        cooldowns={},
    )
    return dn, session


def _base_profile(
    *,
    dest: str = "Torn",
    time_left: int = 0,
    is_in_torn: bool = True,
    is_flying: bool = False,
    is_abroad: bool = False,
    is_landing_soon: bool = False,
    wallet: int = 2_450_000,
    travel_capacity: int = 19,
    museum_unlocked: bool = True,
    has_bazaar: bool = True,
    has_display_case: bool = True,
    ranked_war: dict | None = None,
) -> dict:
    return {
        "fetched_at": 1_800_000_000,
        "profile": {"id": 100001, "name": "TestPlayer", "level": 36, "status": {"state": "Okay"}},
        "travel_capacity": travel_capacity,
        "travel": {
            "destination": dest,
            "is_in_torn": is_in_torn,
            "is_flying": is_flying,
            "is_abroad": is_abroad,
            "is_landing_soon": is_landing_soon,
            "time_left": time_left,
            "travel_capacity": travel_capacity,
        },
        "money": {
            "wallet": wallet,
            "faction_vault": 10_000_000,
            "stocks_value": 50_000_000,
            "city_bank": {"amount": 800_000_000, "until": 1_800_500_000, "time_left": 500_000, "is_matured": False},
        },
        "cooldowns": {"drug": 1000, "medical": 21600, "max_medical": 21600, "booster": 1000},
        "bars": {
            "energy": {"current": 95, "maximum": 100},
            "nerve": {"current": 70, "maximum": 74},
            "life": {"current": 500, "maximum": 1000},
        },
        "organized_crime": {"ok": True, "active": False, "suppress_overseas_alerts": False},
        "faction": {
            "id": 42,
            "name": "Test Faction",
            "ranked_war": ranked_war or {"ok": True, "state": "none"},
            "chain": {"current": 0, "timeout": 0},
        },
        "items": {"display": [{"id": 999, "name": "Keep", "quantity": 1}]},
        "education": {"education_timeleft": 3600, "is_finished": False},
        "hospital": {"in_hospital": False, "time_left": 0},
        "unlocks": {
            "museum_unlocked": museum_unlocked,
            "has_bazaar": has_bazaar,
            "has_display_case": has_display_case,
        },
    }


def _uk_yata(age_seconds: int = 120) -> dict:
    return yata_client.YataClient().parse_payload(
        {
            "stocks": {
                "uni": {
                    "update": 1_800_000_000 - age_seconds,
                    "stocks": [
                        {"id": 267, "name": "Heather", "quantity": 800, "cost": 5000},
                        {"id": 266, "name": "Nessie Plushie", "quantity": 500, "cost": 200},
                    ],
                }
            }
        },
        now=1_800_000_000,
    )


class TestDiscordAuditFixes(unittest.TestCase):
    def test_inbound_flight_landing_uses_home_wording(self) -> None:
        dn, sess = _make_notifier()
        prof = _base_profile(
            dest="Torn",
            time_left=42,
            is_in_torn=False,
            is_flying=True,
            is_landing_soon=True,
            wallet=1_500_000,
        )
        sent = dn.evaluate_and_notify(
            prof,
            {"sets": {}, "blood_bags": {}},
            {"ok": False},
            return_prep_context={"pending_daily_display": True, "pending_bazaar": False},
        )
        self.assertIn("flight_landing", sent)
        desc = sess.post.call_args.kwargs["json"]["embeds"][0]["description"]
        self.assertIn("Arriving home in **Torn** in **42s**. Prepare to bank cash and spend bars!", desc)
        self.assertNotIn("Buy stock and fly back immediately!", desc)
        self.assertIn("Return Prep (Torn):", desc)
        self.assertIn("Stash $1,500,000 wallet cash in Faction Vault", desc)

    def test_outbound_landing_and_landed_abroad_include_wallet_carry_and_yata_age(self) -> None:
        yata_data = _uk_yata(age_seconds=95)
        rec = yata_client.recommend_abroad_buy(
            "United Kingdom", yata_data, owned_counts={267: 0, 266: 10}, points_market_price=33_500, travel_capacity=19
        )

        # Outbound <= 60s
        dn1, sess1 = _make_notifier()
        prof_out = _base_profile(
            dest="United Kingdom",
            time_left=35,
            is_in_torn=False,
            is_flying=True,
            is_landing_soon=True,
            wallet=425_000,
            travel_capacity=19,
        )
        dn1.evaluate_and_notify(
            prof_out,
            {"sets": {}, "blood_bags": {}, "point_price": 33_500},
            yata_data,
            abroad_buy_recommendation=rec,
        )
        desc_out = sess1.post.call_args.kwargs["json"]["embeds"][0]["description"]
        self.assertIn("Arriving at **United Kingdom** in **35s**. Buy stock and fly back immediately!", desc_out)
        self.assertIn("**Wallet at Risk:** $425,000", desc_out)
        self.assertIn("Carry: $95,000", desc_out)  # 5000 * 19
        self.assertIn("YATA age:", desc_out)

        # Landed abroad (also checks YATA age & Wallet at Risk)
        dn2, sess2 = _make_notifier()
        prof_abroad = _base_profile(
            dest="United Kingdom",
            time_left=0,
            is_in_torn=False,
            is_abroad=True,
            wallet=880_000,
            travel_capacity=19,
        )
        dn2.evaluate_and_notify(
            prof_abroad,
            {"sets": {}, "blood_bags": {}, "point_price": 33_500},
            yata_data,
            abroad_buy_recommendation=rec,
        )
        desc_abroad = sess2.post.call_args.kwargs["json"]["embeds"][0]["description"]
        self.assertIn("**Wallet at Risk:** $880,000", desc_abroad)
        self.assertIn("Carry: $95,000", desc_abroad)
        self.assertIn("YATA age:", desc_abroad)

    def test_decoupled_liquidation_runs_when_display_alerts_disabled_or_unowned(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = local_state.LocalStateStore(Path(tmpdir) / "local_state.json")
            dn, _ = _make_notifier()

            # has_bazaar=True, has_display_case=False -> should_run_display_poll is False, should_run_daily_liquidation_poll is True
            prof_no_dc = _base_profile(has_bazaar=True, has_display_case=False)
            morning = datetime(2026, 12, 8, 7, 15)
            self.assertFalse(main.should_run_display_poll(store, prof_no_dc, now_dt=morning))
            self.assertTrue(main.should_run_daily_liquidation_poll(store, prof_no_dc, now_dt=morning))

            mock_tc = MagicMock()
            mock_tc.fetch_account_profile.return_value = prof_no_dc
            mock_tc.fetch_all_tracked_markets.return_value = {"items": {}, "points": {"lowest_price": 33_500}, "errors": {}}
            mock_tc.fetch_stocks_portfolio.return_value = {
                "ok": True,
                "holdings": [],
                "total_value": 0,
                "ready_dividends": [],
                "ready_count": 0,
                "global_stocks": {},
            }
            mock_tc.fetch_bank_rates.return_value = {
                "ok": True,
                "rates": {"1w": 10.0, "2w": 20.0, "1m": 25.0, "2m": 30.0, "3m": 35.0},
            }
            mock_tc.fetch_torn_items_catalog.return_value = {"ok": True, "catalog": {}}
            mock_tc.fetch_museum_and_medical_inventory.return_value = {
                "ok": True,
                "counts_by_id": {},
                "empty_blood_bags": 25,
            }
            mock_tc.fetch_inventory.return_value = {"ok": True, "items": [], "empty_blood_bags": 25}
            mock_tc.fetch_user_bazaar.return_value = {"ok": True, "items": []}
            mock_tc.rate_limiter.requests_in_window.return_value = 4

            mock_yata = MagicMock()
            mock_yata.fetch_overseas_stock.return_value = _uk_yata()

            liq_ok = {"ok": True, "candidate_count": 0, "batch_items": [], "total_unlockable_cash": 0}
            with (
                patch("main.config.ENABLE_DISPLAY_CASE_ALERTS", False),
                patch("main.config.SNAPSHOT_PATH", Path(tmpdir) / "snapshot.json"),
                patch("main.display_collector.run_display_case_check") as m_disp,
                patch("main.liquidation_advisor.run_liquidation_check", return_value=liq_ok) as m_liq,
                patch("main.bazaar_monitor.run_bazaar_check", return_value={"ok": True, "flagged": [], "total_listings": 0, "api_lookups": 0}),
            ):
                # 1) run_cycle runs liquidation without running display_collector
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
                m_disp.assert_not_called()
                m_liq.assert_called_once()
                self.assertIsNone(res[7])  # display_report skipped
                self.assertTrue(res[8]["ok"])  # liquidation_report ran cleanly

                # 2) run_dry_run exits 0 showing display_check=SKIPPED and liquidation=PASS
                snap_file = Path(tmpdir) / "snapshot.json"
                snap_file.write_text("{}", encoding="utf-8")
                buf = io.StringIO()
                with (
                    patch("main.config.validate_config", return_value=[]),
                    patch("main.TornClient", return_value=mock_tc),
                    patch("main.YataClient", return_value=mock_yata),
                    patch("main.DiscordNotifier", return_value=dn),
                    patch("main.LocalStateStore", return_value=store),
                    redirect_stdout(buf),
                ):
                    rc = main.run_dry_run(no_discord=True)
                out = buf.getvalue()
                self.assertEqual(rc, 0, msg=out)
                self.assertIn("display_check=SKIPPED | liquidation=PASS", out)

    def test_ranked_war_mid_countdown_sends_single_most_urgent_embed(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "local_state.json"
            store = local_state.LocalStateStore(state_path)
            dn, sess = _make_notifier()

            # Bot starts when war is already <= 1h away (2400s): must send ONLY 1 embed ('rw_1h'), not 3!
            prof_rw_1h = _base_profile(
                wallet=100_000,
                ranked_war={
                    "ok": True,
                    "state": "upcoming",
                    "rw_id": 9101,
                    "rw_opponent_name": "Storm Legion",
                    "rw_start_ts": 1_800_002_400,
                    "rw_is_upcoming": True,
                    "rw_is_active": False,
                    "rw_time_left_seconds": 2400,
                },
            )
            prof_rw_1h["bars"] = {
                "energy": {"current": 50, "maximum": 100},
                "nerve": {"current": 10, "maximum": 74},
                "life": {"current": 500, "maximum": 1000},
            }
            sent1 = dn.evaluate_and_notify(prof_rw_1h, {"sets": {}, "blood_bags": {}}, {"ok": False}, state_store=store)
            self.assertEqual(sent1, ["rw_1h", "rw_no_fly"])
            self.assertEqual(sess.post.call_count, 2)
            self.assertEqual(sess.post.call_args_list[0].args[0], "https://discord.invalid/combat")
            self.assertEqual(sess.post.call_args_list[1].args[0], "https://discord.invalid/travel")
            self.assertEqual(store.get_notified_rw_milestones(9101), ["matched", "24h", "1h"])

            # Subsequent cycle with same state must send 0 RW alerts (no back-firing of matched/24h or rw_no_fly)
            sent2 = dn.evaluate_and_notify(prof_rw_1h, {"sets": {}, "blood_bags": {}}, {"ok": False}, state_store=store)
            self.assertEqual(sent2, [])
            self.assertEqual(sess.post.call_count, 2)

    def test_direct_resale_omits_you_own_and_forwards_fallback_context(self) -> None:
        yata_data = _uk_yata(age_seconds=45)
        market_items = {267: {"lowest_price": 45_000}, 266: {"lowest_price": 32_000}}
        owned = {267: 12, 266: 3}

        # 1. Smart Flights embed in Direct Resale Mode hides 'You own:'
        flight_rec = yata_client.recommend_smart_flights(
            yata_data,
            owned_counts=owned,
            market_items=market_items,
            travel_method="Standard",
            travel_capacity=14,
            museum_unlocked=False,
            has_bazaar=False,
        )
        dn, sess = _make_notifier()
        self.assertTrue(dn.send_smart_flight_alert(flight_rec))
        sf_desc = sess.post.call_args.kwargs["json"]["embeds"][0]["description"]
        self.assertIn("Direct Resale Mode — Museum Locked", sf_desc)
        self.assertIn("-5% Item Market fee", sf_desc)
        self.assertNotIn("You own", sf_desc)

        # 2. Outbound landing fallback (abroad_buy_recommendation=None) forwards museum_unlocked/has_bazaar/market_items/capacity
        dn2, sess2 = _make_notifier()
        prof_direct = _base_profile(
            dest="United Kingdom",
            time_left=30,
            is_in_torn=False,
            is_flying=True,
            is_landing_soon=True,
            wallet=200_000,
            travel_capacity=14,
            museum_unlocked=False,
            has_bazaar=False,
        )
        dn2.evaluate_and_notify(
            prof_direct,
            {"sets": {}, "blood_bags": {}},
            yata_data,
            abroad_buy_recommendation=None,
            market_items=market_items,
            owned_counts=owned,
        )
        out_desc = sess2.post.call_args.kwargs["json"]["embeds"][0]["description"]
        self.assertIn("Direct Resale Est.:", out_desc)
        self.assertIn("Carry: $70,000", out_desc)  # Heather $5,000 * cap 14
        self.assertNotIn("You own", out_desc)

    def test_fmt_curfew_suffix_uses_dynamic_sleep_hours(self) -> None:
        with (
            patch("discord_notifier.config.SLEEP_START_HOUR", 22),
            patch("discord_notifier.config.SLEEP_END_HOUR", 5),
        ):
            miss_txt = discord_notifier._fmt_curfew_suffix({"misses_curfew": True, "est_return_time": "10:45 PM"})
            self.assertIn("10:00 PM", miss_txt)
            self.assertNotIn("11:00 PM", miss_txt)

            sleep_txt = discord_notifier._fmt_curfew_suffix({"in_sleep_window": True, "est_return_time": "1:15 AM"})
            self.assertIn("10 PM–5 AM", sleep_txt)
            self.assertNotIn("11 PM–6 AM", sleep_txt)

    def test_startup_test_titles_and_museum_field_gating(self) -> None:
        dn, sess = _make_notifier()
        prof_locked = _base_profile(museum_unlocked=False)
        arb = {
            "point_price": 33_500,
            "sets": {"plushie_set": {"net_profit": 1000}, "flower_set": {"net_profit": 2000}},
        }

        dn.send_startup_test(profile=prof_locked, arbitrage_data=arb, channel="default", is_dry_run=True)
        dry_embed = sess.post.call_args.kwargs["json"]["embeds"][0]
        self.assertEqual(dry_embed["title"], "Wealth Commander Online — Dry-Run Verified")
        self.assertNotIn("Museum Net Profit (10 pts)", [f["name"] for f in dry_embed["fields"]])

        dn.send_startup_test(profile=_base_profile(museum_unlocked=True), arbitrage_data=arb, channel="status", is_dry_run=False)
        live_embed = sess.post.call_args.kwargs["json"]["embeds"][0]
        self.assertEqual(live_embed["title"], "Wealth Commander Online — Live Worker Started")
        self.assertIn("Museum Net Profit (10 pts)", [f["name"] for f in live_embed["fields"]])

    def test_display_and_liquidation_alerts_require_is_in_torn(self) -> None:
        dn, _ = _make_notifier()
        prof_flying = _base_profile(dest="Mexico", time_left=600, is_in_torn=False, is_flying=True)
        sent = dn.evaluate_and_notify(
            prof_flying,
            {"sets": {}, "blood_bags": {}},
            {"ok": False},
            display_report={"ok": True, "missing_count": 1, "missing_items": [{"id": 1, "name": "Car", "category": "Car", "amount": 1}]},
            liquidation_report={"ok": True, "candidate_count": 1, "batch_items": [{"name": "Car", "recommended_qty": 1, "sellable_qty": 1, "recommended_price": 100_000, "line_total": 100_000}], "total_unlockable_cash": 100_000},
        )
        self.assertNotIn("display_case_collector", sent)
        self.assertNotIn("liquidation_advisor", sent)


if __name__ == "__main__":
    unittest.main()
