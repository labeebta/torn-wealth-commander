"""Offline unit tests for Low Blood Bag travel suppression and multi-channel Discord routing."""

from __future__ import annotations

import threading
import unittest
from unittest.mock import MagicMock, patch

import config
import discord_notifier
import main


def _make_notifier(
    *,
    default_url: str = "https://discord.invalid/default",
    user_id: str = "123456",
    channel_webhooks: dict[str, str] | None = None,
) -> tuple[discord_notifier.DiscordNotifier, MagicMock]:
    sess = MagicMock()
    resp = MagicMock()
    resp.status_code = 204
    sess.post.return_value = resp
    dn = discord_notifier.DiscordNotifier(
        webhook_url=default_url,
        user_id=user_id,
        session=sess,
        channel_webhooks=channel_webhooks,
    )
    return dn, sess


def _sample_profile(
    *,
    is_in_torn: bool = True,
    is_flying: bool = False,
    is_abroad: bool = False,
    destination: str = "Torn",
    status_state: str = "Okay",
    wallet: int = 100_000,
    bank_time_left: int = 100_000,
) -> dict:
    return {
        "profile": {"id": 100001, "name": "TestPlayer", "level": 36, "status": {"state": status_state}},
        "travel": {
            "destination": destination,
            "is_in_torn": is_in_torn,
            "is_flying": is_flying,
            "is_abroad": is_abroad,
            "is_landing_soon": False,
            "time_left": 900 if is_flying else 0,
        },
        "money": {
            "wallet": wallet,
            "faction_vault": 40_000_000,
            "stocks_value": 100_000_000,
            "city_bank": {"amount": 850_000_000, "until": 1_800_200_000, "time_left": bank_time_left, "is_matured": False},
        },
        "cooldowns": {"medical": 10_000, "max_medical": 21_600, "drug": 1000, "booster": 0},
        "bars": {"life": {"current": 500, "maximum": 1000}, "energy": {"current": 50, "maximum": 100}, "nerve": {"current": 10, "maximum": 70}},
        "faction": {"ranked_war": {"suppress_long_haul": False}, "chain": {}},
        "organized_crime": {"active": False, "suppress_overseas_alerts": False},
    }


class MultiChannelRoutingAndBloodBagGuardTests(unittest.TestCase):
    def test_low_empty_blood_bags_suppressed_while_traveling_or_abroad(self) -> None:
        bag_low = {"empty_blood_bags": 11, "low_stock": True}
        arb = {"sets": {}, "blood_bags": {"empty_bag_price": 17_000}}
        yata = {"ok": True, "high_stock_alerts": []}

        # Flying outbound -> suppressed
        dn_fly, sess_fly = _make_notifier(channel_webhooks={"status": "https://discord.invalid/status"})
        sent_fly = dn_fly.evaluate_and_notify(
            _sample_profile(is_in_torn=False, is_flying=True, destination="Argentina", status_state="Traveling"),
            arb,
            yata,
            bag_state=bag_low,
        )
        self.assertNotIn("low_empty_blood_bags", sent_fly)
        self.assertEqual(sess_fly.post.call_count, 0)

        # Abroad (hospitalized or waiting) -> suppressed
        dn_abroad, sess_abroad = _make_notifier(channel_webhooks={"status": "https://discord.invalid/status"})
        sent_abroad = dn_abroad.evaluate_and_notify(
            _sample_profile(is_in_torn=False, is_abroad=True, destination="Argentina", status_state="Abroad"),
            arb,
            yata,
            bag_state=bag_low,
        )
        self.assertNotIn("low_empty_blood_bags", sent_abroad)

        # In Torn -> fires on 'status' channel
        dn_home, sess_home = _make_notifier(channel_webhooks={"status": "https://discord.invalid/status"})
        sent_home = dn_home.evaluate_and_notify(
            _sample_profile(is_in_torn=True, destination="Torn", status_state="Okay"),
            arb,
            yata,
            bag_state=bag_low,
        )
        self.assertIn("low_empty_blood_bags", sent_home)
        self.assertEqual(sess_home.post.call_args.args[0], "https://discord.invalid/status")

    def test_resolve_webhook_url_dedicated_and_fallback_chain(self) -> None:
        # 1. All 5 dedicated channels configured
        dn_full, _ = _make_notifier(
            default_url="https://discord.invalid/default",
            channel_webhooks={
                "urgent": "https://discord.invalid/urgent",
                "travel": "https://discord.invalid/travel",
                "finance": "https://discord.invalid/finance",
                "combat": "https://discord.invalid/combat",
                "status": "https://discord.invalid/status",
            },
        )
        self.assertEqual(dn_full.resolve_webhook_url("urgent"), "https://discord.invalid/urgent")
        self.assertEqual(dn_full.resolve_webhook_url("travel"), "https://discord.invalid/travel")
        self.assertEqual(dn_full.resolve_webhook_url("finance"), "https://discord.invalid/finance")
        self.assertEqual(dn_full.resolve_webhook_url("combat"), "https://discord.invalid/combat")
        self.assertEqual(dn_full.resolve_webhook_url("status"), "https://discord.invalid/status")
        self.assertEqual(dn_full.resolve_webhook_url("default"), "https://discord.invalid/default")
        self.assertEqual(dn_full.resolve_webhook_url("general"), "https://discord.invalid/default")
        self.assertEqual(
            dn_full.get_channel_routing_summary(),
            {"urgent": "dedicated", "travel": "dedicated", "finance": "dedicated", "combat": "dedicated", "status": "dedicated"},
        )

        # 1b. 'default' / 'general' falls back to any configured webhook if DISCORD_WEBHOOK_URL is blank
        dn_no_def, _ = _make_notifier(
            default_url="",
            channel_webhooks={"urgent": "https://discord.invalid/urgent", "status": ""},
        )
        self.assertEqual(dn_no_def.resolve_webhook_url("default"), "https://discord.invalid/urgent")

        # 2. Combat falls back to urgent -> default when combat is blank
        dn_combat_fb, _ = _make_notifier(
            default_url="https://discord.invalid/default",
            channel_webhooks={"urgent": "https://discord.invalid/urgent", "combat": "", "travel": "", "finance": "", "status": ""},
        )
        self.assertEqual(dn_combat_fb.resolve_webhook_url("combat"), "https://discord.invalid/urgent")
        self.assertEqual(dn_combat_fb.resolve_webhook_url("travel"), "https://discord.invalid/default")
        self.assertEqual(dn_combat_fb.resolve_webhook_url("finance"), "https://discord.invalid/default")
        self.assertEqual(dn_combat_fb.resolve_webhook_url("status"), "https://discord.invalid/default")
        self.assertEqual(dn_combat_fb.get_channel_routing_summary()["combat"], "fallback:urgent")

        # 3. Everything falls back to default when all 5 dedicated webhooks are blank
        dn_def, _ = _make_notifier(default_url="https://discord.invalid/default", channel_webhooks={})
        for ch in ("urgent", "travel", "finance", "combat", "status"):
            self.assertEqual(dn_def.resolve_webhook_url(ch), "https://discord.invalid/default")
            self.assertEqual(dn_def.get_channel_routing_summary()[ch], "default")

    def test_alert_methods_route_to_correct_channel_and_optional_user_id(self) -> None:
        channels = {
            "urgent": "https://discord.invalid/urgent",
            "travel": "https://discord.invalid/travel",
            "finance": "https://discord.invalid/finance",
            "combat": "https://discord.invalid/combat",
            "status": "https://discord.invalid/status",
        }
        dn, sess = _make_notifier(user_id="", channel_webhooks=channels)

        # Urgent alert with blank DISCORD_USER_ID omits 'content' completely (never '<@>') and routes to 'urgent'
        sent_u = dn.evaluate_and_notify(
            _sample_profile(wallet=1_500_000),
            {"sets": {}, "blood_bags": {}},
            {"ok": True, "high_stock_alerts": []},
        )
        self.assertIn("wallet_mug_guard", sent_u)
        self.assertEqual(sess.post.call_args.args[0], channels["urgent"])
        self.assertNotIn("content", sess.post.call_args.kwargs["json"])

        # Travel alert -> 'travel'
        sess.post.reset_mock()
        dn.send_smart_flight_alert(
            {
                "ok": True,
                "top_pick": {
                    "country_code": "arg",
                    "country_name": "Argentina",
                    "name": "Ceibo Flower",
                    "owned": 0,
                    "quantity": 1000,
                    "cost": 500,
                    "age_seconds": 20,
                    "roundtrip_minutes": 222,
                    "est_unit_profit": 29950,
                    "est_profit_per_trip": 569050,
                    "est_profit_per_minute": 2563.3,
                },
                "runner_ups": [],
            }
        )
        self.assertEqual(sess.post.call_args.args[0], channels["travel"])

        # Finance alert -> 'finance'
        sess.post.reset_mock()
        dn.send_bazaar_reprice_alert(
            {
                "ok": True,
                "total_listings": 1,
                "lower_count": 1,
                "raise_count": 0,
                "flagged": [
                    {
                        "action": "LOWER",
                        "name": "Edomondo IR",
                        "quantity": 1,
                        "current_price": 35_000,
                        "lowest_market_price": 30_000,
                        "recommended_price": 29_400,
                    }
                ],
            }
        )
        self.assertEqual(sess.post.call_args.args[0], channels["finance"])

        # Combat alert -> 'combat'
        sess.post.reset_mock()
        dn.send_incoming_attack_alert(
            {"id": 9999, "result": "Mugged", "is_ranked_war": False},
            {
                "attack_id": 9999,
                "result": "Mugged",
                "is_stealthed": False,
                "is_ranked_war": False,
                "respect_loss": 1.2,
                "respect_gain": 3.4,
                "attacker": {"id": 42, "name": "Mugger", "level": 40, "faction_name": "Foes"},
                "fair_fight": {"ff": 2.0, "label": "~100k"},
                "tornstats": {"available": False},
                "ffscouter": {"available": False},
                "verdict": "Comparable — Fair Fight",
                "best_source": "Fair Fight Math",
                "attack_url": "https://www.torn.com/loader.php?sid=attack&user2ID=42",
            },
        )
        self.assertEqual(sess.post.call_args.args[0], channels["combat"])

        # Default startup embed -> 'default' (both live startup default and dry-run), with distinct titles & museum gating
        sess.post.reset_mock()
        dn.send_startup_test(
            profile={**_sample_profile(), "unlocks": {"museum_unlocked": False}},
            arbitrage_data={"point_price": 33_000, "sets": {"plushie_set": {}, "flower_set": {}}},
        )
        self.assertEqual(sess.post.call_args.args[0], "https://discord.invalid/default")
        live_emb = sess.post.call_args.kwargs["json"]["embeds"][0]
        self.assertEqual(live_emb["title"], "Wealth Commander Online — Live Worker Started")
        self.assertNotIn("Museum Net Profit (10 pts)", [f["name"] for f in live_emb["fields"]])

        sess.post.reset_mock()
        dn.send_startup_test(
            profile={**_sample_profile(), "unlocks": {"museum_unlocked": True}},
            arbitrage_data={"point_price": 33_000, "sets": {"plushie_set": {"net_profit": 1000}, "flower_set": {"net_profit": 2000}}},
            channel="default",
            is_dry_run=True,
        )
        self.assertEqual(sess.post.call_args.args[0], "https://discord.invalid/default")
        dry_emb = sess.post.call_args.kwargs["json"]["embeds"][0]
        self.assertEqual(dry_emb["title"], "Wealth Commander Online — Dry-Run Verified")
        self.assertIn("Museum Net Profit (10 pts)", [f["name"] for f in dry_emb["fields"]])

    def test_dry_run_routes_test_embed_to_default_webhook(self) -> None:
        prof = _sample_profile()
        prof["organized_crime"] = {"ok": True, "active": False, "suppress_overseas_alerts": False}
        mock_tc = MagicMock()
        mock_tc.rate_limiter.requests_in_window.return_value = 3
        mock_dn = MagicMock()
        mock_dn.get_channel_routing_summary.return_value = {
            ch: "dedicated" for ch in ("urgent", "travel", "finance", "combat", "status")
        }
        mock_dn.send_startup_test.return_value = True

        with (
            patch("main.config.validate_config", return_value=[]),
            patch("main.config.SNAPSHOT_PATH", new=MagicMock(exists=lambda: True, stat=lambda: MagicMock(st_size=10))),
            patch("main.TornClient", return_value=mock_tc),
            patch("main.YataClient", return_value=MagicMock()),
            patch("main.DiscordNotifier", return_value=mock_dn),
            patch("main.LocalStateStore", return_value=MagicMock()),
            patch(
                "main.run_cycle",
                return_value=(
                    prof,
                    {"stocks_summary": {"ok": True, "holdings_count": 0, "total_value": 0, "ready_count": 0, "holdings": []}, "bank_rates": {"ok": True}},
                    {"sets": {}, "blood_bags": {}, "point_price": 33_000},
                    {"ok": True, "fresh_countries": {}},
                    {"empty_blood_bags": 50},
                    {"ok": True, "flagged": [], "total_listings": 0, "api_lookups": 0},
                    {"ok": True, "recommendations": [], "skipped_surplus": []},
                    {"ok": True, "missing_items": [], "total_display_unique": 0, "total_inventory_unique": 0},
                    {"ok": True, "batch_items": [], "candidate_count": 0, "total_unlockable_cash": 0},
                    {"available": False},
                    {"ok": False},
                    [],
                    0.0,
                    None,
                ),
            ),
        ):
            rc = main.run_dry_run(no_discord=False)

        self.assertEqual(rc, 0)
        self.assertEqual(mock_dn.send_startup_test.call_args.kwargs.get("channel"), "default")
        self.assertIs(mock_dn.send_startup_test.call_args.kwargs.get("is_dry_run"), True)

        # validate_config() succeeds with blank DISCORD_USER_ID when TORN_API_KEY and one webhook exist
        with (
            patch("config.TORN_API_KEY", "torn_key"),
            patch("config.DISCORD_USER_ID", ""),
            patch("config.DISCORD_WEBHOOK_URL", ""),
            patch("config.DISCORD_WEBHOOK_URGENT", "https://discord.invalid/urgent"),
        ):
            self.assertEqual(config.validate_config(), [])

    def test_live_worker_startup_routes_to_default_webhook(self) -> None:
        prof = _sample_profile()
        mock_dn = MagicMock()
        mock_dn.send_startup_test.return_value = True

        class _SingleCycleEvent(threading.Event):
            def wait(self, timeout: float | None = None) -> bool:
                self.set()
                return True

        with (
            patch("main.config.validate_config", return_value=[]),
            patch("main.signal.signal"),
            patch("main.threading.Event", side_effect=_SingleCycleEvent),
            patch("main.TornClient", return_value=MagicMock()),
            patch("main.YataClient", return_value=MagicMock()),
            patch("main.DiscordNotifier", return_value=mock_dn),
            patch("main.LocalStateStore", return_value=MagicMock()),
            patch("main.should_run_display_poll", return_value=False),
            patch("main.should_run_daily_liquidation_poll", return_value=False),
            patch("main.should_run_weekly_poll", return_value=False),
            patch(
                "main.run_cycle",
                return_value=(
                    prof,
                    {"stocks_summary": {"ok": True}, "bank_rates": {"ok": True}},
                    {"sets": {}, "blood_bags": {}, "point_price": 33_000},
                    {"ok": True, "fresh_countries": {}},
                    {"empty_blood_bags": 50},
                    {"ok": True},
                    {"ok": True},
                    {"ok": True},
                    {"ok": True},
                    {"available": False},
                    {"ok": False},
                    [],
                    1.0,
                    1.0,
                ),
            ),
        ):
            rc = main.run_worker(no_discord=False)

        self.assertEqual(rc, 0)
        self.assertEqual(mock_dn.send_startup_test.call_count, 1)
        self.assertEqual(mock_dn.send_startup_test.call_args.kwargs.get("channel"), "default")
        self.assertFalse(bool(mock_dn.send_startup_test.call_args.kwargs.get("is_dry_run", False)))


if __name__ == "__main__":
    unittest.main()
