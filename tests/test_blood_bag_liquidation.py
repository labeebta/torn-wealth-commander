"""Offline unit tests for blood-type-aware excess filled blood bag tracking and Liquidation integration."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import config
import discord_notifier
import liquidation_advisor
import local_state


def _make_notifier() -> tuple[discord_notifier.DiscordNotifier, MagicMock]:
    sess = MagicMock()
    resp = MagicMock()
    resp.status_code = 204
    sess.post.return_value = resp
    dn = discord_notifier.DiscordNotifier(
        webhook_url="https://discord.invalid/default",
        user_id="123456",
        session=sess,
        channel_webhooks={
            "urgent": "https://discord.invalid/urgent",
            "travel": "https://discord.invalid/travel",
            "finance": "https://discord.invalid/finance",
            "combat": "https://discord.invalid/combat",
            "status": "https://discord.invalid/status",
        },
    )
    return dn, sess


def _sample_profile(*, is_in_torn: bool = True, has_bazaar: bool = True) -> dict:
    return {
        "profile": {"id": 100001, "name": "TestPlayer", "level": 36, "status": {"state": "Okay" if is_in_torn else "Traveling"}},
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
            "faction_vault": 40_000_000,
            "stocks_value": 100_000_000,
            "city_bank": {"amount": 850_000_000, "until": 1_800_200_000, "time_left": 100_000, "is_matured": False},
        },
        "cooldowns": {"medical": 10_000, "max_medical": 21_600, "drug": 1000, "booster": 0},
        "bars": {"life": {"current": 500, "maximum": 1000}, "energy": {"current": 50, "maximum": 100}, "nerve": {"current": 10, "maximum": 70}},
        "faction": {"ranked_war": {"suppress_long_haul": False}, "chain": {}},
        "organized_crime": {"active": False, "suppress_overseas_alerts": False},
        "unlocks": {"museum_unlocked": True, "has_bazaar": has_bazaar, "has_display_case": True},
    }


class BloodBagLiquidationTests(unittest.TestCase):
    def test_exact_reserves_and_empty_bags_excluded_triggers_no_alert(self) -> None:
        owned = {
            731: 50,   # Empty Blood Bag — must be excluded
            732: 100,  # Blood Bag : A+ == BLOOD_BAG_RESERVE
            1012: 5,   # Blood Bag : Irradiated == IRRADIATED_BLOOD_RESERVE
        }
        market = {
            731: {"lowest_price": 17_000},
            732: {"lowest_price": 29_000},
            1012: {"lowest_price": 42_000},
        }
        report = liquidation_advisor.analyze_excess_blood_bags(
            owned_counts=owned,
            market_items=market,
            user_blood_type="A+",
            blood_bag_reserve=100,
            irradiated_reserve=5,
        )
        self.assertTrue(report["ok"])
        self.assertEqual(report["user_blood_type"], "A+")
        self.assertFalse(report["has_excess"])
        self.assertEqual(report["sellable_bags"], [])
        self.assertEqual(report["total_sellable_qty"], 0)
        self.assertNotIn(731, report["sellable_by_id"])

        with tempfile.TemporaryDirectory() as tmpdir:
            store = local_state.LocalStateStore(Path(tmpdir) / "state.json")
            dn, sess = _make_notifier()
            sent = dn.evaluate_and_notify(
                _sample_profile(is_in_torn=True),
                {"sets": {}, "blood_bags": {}},
                {"ok": True, "high_stock_alerts": []},
                bag_state={"empty_blood_bags": 50, "low_stock": False},
                state_store=store,
                excess_blood_report=report,
            )
            self.assertNotIn("excess_blood_bags", sent)
            self.assertEqual(sess.post.call_count, 0)

    def test_excess_own_other_standard_and_irradiated_calculation(self) -> None:
        owned = {
            731: 50,   # Empty Blood Bag -> excluded
            732: 118,  # Blood Bag : A+ -> keep 100, sell 18
            734: 12,   # Blood Bag : B+ -> keep 0, sell 12
            1012: 8,   # Blood Bag : Irradiated -> keep 5, sell 3
        }
        market = {
            732: {"lowest_price": 30_000},
            734: {"lowest_price": 28_000},
            1012: {"lowest_price": 45_000},
        }
        report = liquidation_advisor.analyze_excess_blood_bags(
            owned_counts=owned,
            market_items=market,
            user_blood_type=" a+ ",
            blood_bag_reserve=100,
            irradiated_reserve=5,
        )
        self.assertTrue(report["ok"])
        self.assertTrue(report["has_excess"])
        self.assertEqual(report["user_blood_type"], "A+")
        self.assertEqual(report["total_sellable_qty"], 18 + 12 + 3)
        self.assertEqual(report["total_estimated_value"], 18 * 30_000 + 12 * 28_000 + 3 * 45_000)

        by_id = {r["item_id"]: r for r in report["sellable_bags"]}
        self.assertNotIn(731, by_id)
        self.assertEqual(by_id[732]["sellable_qty"], 18)
        self.assertEqual(by_id[732]["reserve_kept"], 100)
        self.assertEqual(by_id[734]["sellable_qty"], 12)
        self.assertEqual(by_id[734]["reserve_kept"], 0)
        self.assertEqual(by_id[1012]["sellable_qty"], 3)
        self.assertEqual(by_id[1012]["reserve_kept"], 5)

    def test_unset_user_blood_type_combined_fallback(self) -> None:
        # Combined standard <= 100 and Irradiated <= 5 -> keeps all without selling
        under_res = liquidation_advisor.analyze_excess_blood_bags(
            owned_counts={732: 60, 738: 40, 1012: 4},
            user_blood_type="",
            blood_bag_reserve=100,
            irradiated_reserve=5,
        )
        self.assertTrue(under_res["ok"])
        self.assertEqual(under_res["mode"], "combined_fallback")
        self.assertFalse(under_res["has_excess"])
        self.assertEqual(under_res["total_sellable_qty"], 0)

        # Combined standard > 100 -> keeps 100 across standard (90 A+ + 10 B+), sells 25 B+; keeps 5 Irradiated, sells 3
        over_res = liquidation_advisor.analyze_excess_blood_bags(
            owned_counts={732: 90, 734: 35, 1012: 8},
            market_items={734: {"lowest_price": 25_000}, 1012: {"lowest_price": 40_000}},
            user_blood_type="",
            blood_bag_reserve=100,
            irradiated_reserve=5,
        )
        self.assertTrue(over_res["has_excess"])
        by_id = {r["item_id"]: r for r in over_res["sellable_bags"]}
        self.assertEqual(set(by_id.keys()), {734, 1012})
        self.assertEqual(by_id[734]["sellable_qty"], 25)
        self.assertEqual(by_id[734]["reserve_kept"], 10)
        self.assertEqual(by_id[1012]["sellable_qty"], 3)
        self.assertEqual(by_id[1012]["reserve_kept"], 5)

    def test_stateful_dedup_across_reloads_and_finance_channel_routing(self) -> None:
        market = {
            732: {"lowest_price": 30_000},
            734: {"lowest_price": 28_000},
            738: {"lowest_price": 27_000},
            1012: {"lowest_price": 45_000},
        }
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "state.json"

            # Suppressed while flying/abroad
            store1 = local_state.LocalStateStore(state_path)
            dn1, sess1 = _make_notifier()
            rep_initial = liquidation_advisor.analyze_excess_blood_bags(
                owned_counts={732: 118, 734: 12, 1012: 5},
                market_items=market,
                user_blood_type="A+",
            )
            sent_fly = dn1.evaluate_and_notify(
                _sample_profile(is_in_torn=False),
                {"sets": {}, "blood_bags": {}},
                {"ok": True, "high_stock_alerts": []},
                bag_state={"empty_blood_bags": 50, "low_stock": False},
                state_store=store1,
                excess_blood_report=rep_initial,
            )
            self.assertNotIn("excess_blood_bags", sent_fly)
            self.assertEqual(sess1.post.call_count, 0)

            # Cycle 1 in Torn -> fires once on 'finance' channel (never 'status')
            sent_c1 = dn1.evaluate_and_notify(
                _sample_profile(is_in_torn=True),
                {"sets": {}, "blood_bags": {}},
                {"ok": True, "high_stock_alerts": []},
                bag_state={"empty_blood_bags": 50, "low_stock": False},
                state_store=store1,
                excess_blood_report=rep_initial,
            )
            self.assertIn("excess_blood_bags", sent_c1)
            self.assertEqual(sess1.post.call_count, 1)
            self.assertEqual(sess1.post.call_args.args[0], "https://discord.invalid/finance")
            embed = sess1.post.call_args.kwargs["json"]["embeds"][0]
            self.assertIn("Blood Bag : A+", embed["description"])
            self.assertIn("Blood Bag : B+", embed["description"])

            # Cycle 2 unchanged after store reload + fresh notifier -> deduped (0 posts)
            store2 = local_state.LocalStateStore(state_path)
            dn2, sess2 = _make_notifier()
            sent_c2 = dn2.evaluate_and_notify(
                _sample_profile(is_in_torn=True),
                {"sets": {}, "blood_bags": {}},
                {"ok": True, "high_stock_alerts": []},
                bag_state={"empty_blood_bags": 50, "low_stock": False},
                state_store=store2,
                excess_blood_report=rep_initial,
            )
            self.assertNotIn("excess_blood_bags", sent_c2)
            self.assertEqual(sess2.post.call_count, 0)

            # Cycle 3: +5 more A+ (total +5 < +10) -> still deduped
            rep_plus5 = liquidation_advisor.analyze_excess_blood_bags(
                owned_counts={732: 123, 734: 12, 1012: 5},
                market_items=market,
                user_blood_type="A+",
            )
            sent_c3 = dn2.evaluate_and_notify(
                _sample_profile(is_in_torn=True),
                {"sets": {}, "blood_bags": {}},
                {"ok": True, "high_stock_alerts": []},
                bag_state={"empty_blood_bags": 50, "low_stock": False},
                state_store=store2,
                excess_blood_report=rep_plus5,
            )
            self.assertNotIn("excess_blood_bags", sent_c3)

            # Cycle 4: +5 more A+ (total +10 >= threshold) -> re-alerts
            rep_plus10 = liquidation_advisor.analyze_excess_blood_bags(
                owned_counts={732: 128, 734: 12, 1012: 5},
                market_items=market,
                user_blood_type="A+",
            )
            sent_c4 = dn2.evaluate_and_notify(
                _sample_profile(is_in_torn=True),
                {"sets": {}, "blood_bags": {}},
                {"ok": True, "high_stock_alerts": []},
                bag_state={"empty_blood_bags": 50, "low_stock": False},
                state_store=store2,
                excess_blood_report=rep_plus10,
            )
            self.assertIn("excess_blood_bags", sent_c4)

            # Cycle 5: new non-matching O+ (738) appears (delta +1 < 10) -> re-alerts immediately
            rep_new_type = liquidation_advisor.analyze_excess_blood_bags(
                owned_counts={732: 128, 734: 12, 738: 1, 1012: 5},
                market_items=market,
                user_blood_type="A+",
            )
            sent_c5 = dn2.evaluate_and_notify(
                _sample_profile(is_in_torn=True),
                {"sets": {}, "blood_bags": {}},
                {"ok": True, "high_stock_alerts": []},
                bag_state={"empty_blood_bags": 50, "low_stock": False},
                state_store=store2,
                excess_blood_report=rep_new_type,
            )
            self.assertIn("excess_blood_bags", sent_c5)

            # Cycle 6: user sells down to exact reserves -> clears state
            rep_clear = liquidation_advisor.analyze_excess_blood_bags(
                owned_counts={732: 100, 1012: 5},
                market_items=market,
                user_blood_type="A+",
            )
            dn2.evaluate_and_notify(
                _sample_profile(is_in_torn=True),
                {"sets": {}, "blood_bags": {}},
                {"ok": True, "high_stock_alerts": []},
                bag_state={"empty_blood_bags": 50, "low_stock": False},
                state_store=store2,
                excess_blood_report=rep_clear,
            )
            self.assertIsNone(store2.get_excess_blood_bags_alert_state())

    def test_daily_liquidation_includes_blood_bags_and_avoids_duplicate_cycle_alert(self) -> None:
        inventory_items = [
            {"id": 731, "name": "Empty Blood Bag", "category": "Medical", "amount": 50, "equipped": False, "faction_owned": False},
            {"id": 732, "name": "Blood Bag : A+", "category": "Medical", "amount": 118, "equipped": False, "faction_owned": False},
            {"id": 734, "name": "Blood Bag : B+", "category": "Medical", "amount": 2, "equipped": False, "faction_owned": False},
            {"id": 1012, "name": "Blood Bag : Irradiated", "category": "Medical", "amount": 8, "equipped": False, "faction_owned": False},
            {"id": 206, "name": "Xanax", "category": "Drug", "amount": 20, "equipped": False, "faction_owned": False},
        ]
        catalog = {
            731: {"name": "Empty Blood Bag", "type": "Medical", "market_value": 17_000, "tradeable": True},
            732: {"name": "Blood Bag : A+", "type": "Medical", "market_value": 30_000, "tradeable": True},
            734: {"name": "Blood Bag : B+", "type": "Medical", "market_value": 25_000, "tradeable": True},
            1012: {"name": "Blood Bag : Irradiated", "type": "Medical", "market_value": 40_000, "tradeable": True},
            206: {"name": "Xanax", "type": "Drug", "market_value": 840_000, "tradeable": True},
        }
        prefetched_market = {
            732: {"lowest_price": 30_000},
            734: {"lowest_price": 25_000},
            1012: {"lowest_price": 40_000},
        }
        mock_tc = MagicMock()
        mock_tc.fetch_torn_items_catalog.return_value = {"ok": True, "catalog": catalog, "count": len(catalog), "error": None}

        with (
            patch("config.USER_BLOOD_TYPE", "A+"),
            patch("config.BLOOD_BAG_RESERVE", 100),
            patch("config.IRRADIATED_BLOOD_RESERVE", 5),
        ):
            liq_res = liquidation_advisor.run_liquidation_check(
                mock_tc,
                inventory_items,
                display_items=[],
                prefetched_market_items=prefetched_market,
            )

        self.assertTrue(liq_res["ok"])
        self.assertEqual(liq_res["market_lookups"], 0)
        self.assertEqual(mock_tc.fetch_item_market_lowest.call_count, 0)

        qty_by_id = {it["item_id"]: it for it in liq_res["batch_items"]}
        self.assertNotIn(731, qty_by_id)
        self.assertNotIn(206, qty_by_id)
        self.assertEqual(qty_by_id[732]["recommended_qty"], 18)
        self.assertEqual(qty_by_id[732]["reserve_kept"], 100)
        # Stack value $50,000 (< $100k min_stack_value) is still included for blood bags
        self.assertEqual(qty_by_id[734]["recommended_qty"], 2)
        self.assertEqual(qty_by_id[734]["reserve_kept"], 0)
        self.assertEqual(qty_by_id[1012]["recommended_qty"], 3)
        self.assertEqual(qty_by_id[1012]["reserve_kept"], 5)

        with tempfile.TemporaryDirectory() as tmpdir:
            store = local_state.LocalStateStore(Path(tmpdir) / "state.json")
            dn, sess = _make_notifier()
            sent = dn.evaluate_and_notify(
                _sample_profile(is_in_torn=True, has_bazaar=True),
                {"sets": {}, "blood_bags": {}},
                {"ok": True, "high_stock_alerts": []},
                bag_state={"empty_blood_bags": 50, "low_stock": False},
                liquidation_report=liq_res,
                state_store=store,
                excess_blood_report=liq_res["excess_blood_bags"],
            )
            self.assertEqual(sent, ["liquidation_advisor"])
            self.assertEqual(sess.post.call_count, 1)
            self.assertEqual(sess.post.call_args.args[0], "https://discord.invalid/finance")
            desc = sess.post.call_args.kwargs["json"]["embeds"][0]["description"]
            self.assertIn("[BLOOD]", desc)
            self.assertIn("kept 100 reserve", desc)
            self.assertIn("Blood Bag : B+", desc)
            self.assertIsNotNone(store.get_excess_blood_bags_alert_state())


if __name__ == "__main__":
    unittest.main()
