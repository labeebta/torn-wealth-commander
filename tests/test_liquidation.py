"""Offline unit tests for the Daily Inventory Liquidation Advisor."""

from __future__ import annotations

import unittest
from unittest.mock import MagicMock

import config
import discord_notifier
import liquidation_advisor
import torn_client


class LiquidationAdvisorTests(unittest.TestCase):
    def test_cars_flagged_with_display_reserve_and_high_value_sorted(self) -> None:
        inventory_items = [
            # Car NOT in display, qty 1 -> reserve 1 -> sellable 0 -> skipped
            {"id": 77, "name": "Tabata RM2", "category": "Car", "amount": 1, "equipped": False, "faction_owned": False},
            # Car NOT in display, qty 2 -> reserve 1 -> sellable 1 @ $40,000
            {"id": 78, "name": "Edomondo NSX", "category": "Car", "amount": 2, "equipped": False, "faction_owned": False},
            # Car IN display, qty 1 -> sellable 1 @ $54,725
            {"id": 79, "name": "Echo Quadrato", "category": "Car", "amount": 1, "equipped": False, "faction_owned": False},
            # High-value Collectible in display (>= $100,000)
            {"id": 500, "name": "Rare Trophy", "category": "Collectible", "amount": 2, "equipped": False, "faction_owned": False},
            # Low-value Collectible (< $100,000) -> skipped
            {"id": 501, "name": "Cheap Trinket", "category": "Collectible", "amount": 1, "equipped": False, "faction_owned": False},
            # Non-tradeable item -> skipped
            {"id": 502, "name": "Bound Medal", "category": "Collectible", "amount": 5, "equipped": False, "faction_owned": False},
            # Equipped item -> skipped
            {"id": 503, "name": "Equipped Watch", "category": "Jewelry", "amount": 1, "equipped": True, "faction_owned": False},
        ]
        display_items = [
            {"id": 79, "name": "Echo Quadrato", "quantity": 1},
            {"id": 500, "name": "Rare Trophy", "quantity": 1},
            {"id": 501, "name": "Cheap Trinket", "quantity": 1},
        ]
        catalog = {
            77: {"name": "Tabata RM2", "type": "Car", "market_value": 29_402, "tradeable": True},
            78: {"name": "Edomondo NSX", "type": "Car", "market_value": 40_000, "tradeable": True},
            79: {"name": "Echo Quadrato", "type": "Car", "market_value": 54_725, "tradeable": True},
            500: {"name": "Rare Trophy", "type": "Collectible", "market_value": 120_000, "tradeable": True},
            501: {"name": "Cheap Trinket", "type": "Collectible", "market_value": 15_000, "tradeable": True},
            502: {"name": "Bound Medal", "type": "Collectible", "market_value": 500_000, "tradeable": False},
            503: {"name": "Equipped Watch", "type": "Jewelry", "market_value": 300_000, "tradeable": True},
        }

        res = liquidation_advisor.analyze_liquidation(inventory_items, display_items, catalog)
        self.assertEqual(len(res["cars"]), 2)
        self.assertEqual(len(res["high_value_items"]), 1)
        self.assertEqual(res["candidate_count"], 3)

        # Cars sorted first, then high-value items
        self.assertEqual(res["candidates"][0]["item_id"], 79)
        self.assertEqual(res["candidates"][1]["item_id"], 78)
        self.assertEqual(res["candidates"][1]["sellable_qty"], 1)  # 2 owned - 1 reserved for Display
        self.assertEqual(res["candidates"][2]["item_id"], 500)
        self.assertEqual(res["total_unlockable_cash"], 54_725 + 40_000 + 240_000)

    def test_protected_categories_and_names_never_flagged(self) -> None:
        protected_inv = [
            {"id": 1, "name": "Blood Bag : A+", "category": "Medical", "amount": 50, "equipped": False, "faction_owned": False},
            {"id": 2, "name": "Xanax", "category": "Drug", "amount": 20, "equipped": False, "faction_owned": False},
            {"id": 3, "name": "Peony", "category": "Flower", "amount": 30, "equipped": False, "faction_owned": False},
            {"id": 4, "name": "Panda Plushie", "category": "Plushie", "amount": 30, "equipped": False, "faction_owned": False},
            {"id": 5, "name": "Large Suitcase", "category": "Special", "amount": 2, "equipped": False, "faction_owned": False},
            {"id": 6, "name": "gold laptop", "category": "Other", "amount": 2, "equipped": False, "faction_owned": False},
            {"id": 7, "name": "Lockpicks", "category": "Other", "amount": 5, "equipped": False, "faction_owned": False},
            {"id": 8, "name": "Bolt Cutters", "category": "Other", "amount": 3, "equipped": False, "faction_owned": False},
            {"id": 9, "name": "C4 Explosive", "category": "Other", "amount": 2, "equipped": False, "faction_owned": False},
            {"id": 10, "name": "Ipecac Syrup", "category": "Other", "amount": 4, "equipped": False, "faction_owned": False},
            {"id": 11, "name": "Supply Crate", "category": "Supply Pack", "amount": 3, "equipped": False, "faction_owned": False},
        ]
        catalog = {
            item["id"]: {"name": item["name"], "type": item["category"], "market_value": 1_000_000, "tradeable": True}
            for item in protected_inv
        }

        res = liquidation_advisor.analyze_liquidation(protected_inv, [], catalog)
        self.assertEqual(res["candidate_count"], 0)
        self.assertEqual(res["total_unlockable_cash"], 0)

    def test_items_catalog_caching_and_discord_embed(self) -> None:
        sess = MagicMock()
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {
            "items": [
                {"id": 79, "name": "Echo Quadrato", "type": "Car", "is_tradable": True, "value": {"market_price": 54725}},
            ]
        }
        sess.get.return_value = resp
        tc = torn_client.TornClient(api_key="dummy_key", session=sess)

        cat1 = tc.fetch_torn_items_catalog()
        cat2 = tc.fetch_torn_items_catalog()
        self.assertTrue(cat1["ok"] and cat2["ok"])
        self.assertEqual(cat1["catalog"][79]["market_value"], 54725)
        self.assertEqual(sess.get.call_count, 1)  # 24h cache prevented duplicate fetch

        hook_sess = MagicMock()
        hook_resp = MagicMock()
        hook_resp.status_code = 204
        hook_sess.post.return_value = hook_resp
        dn = discord_notifier.DiscordNotifier(
            webhook_url="https://example.invalid/hook", user_id="123456", session=hook_sess
        )
        report = {
            "ok": True,
            "cars": [{"name": "Echo Quadrato", "sellable_qty": 1, "total_value": 54725, "in_display": True}],
            "high_value_items": [{"name": "Rare Trophy", "category": "Collectible", "sellable_qty": 2, "total_value": 240000, "in_display": True}],
            "candidate_count": 2,
            "cars_value": 54725,
            "high_value_total": 240000,
            "total_unlockable_cash": 294725,
        }
        self.assertTrue(dn.send_liquidation_alert(report))
        payload = hook_sess.post.call_args.kwargs["json"]
        self.assertNotIn("content", payload)  # Non-urgent: no user ping
        desc = payload["embeds"][0]["description"]
        self.assertIn("$294,725", desc)
        self.assertIn("Echo Quadrato", desc)
        self.assertIn("Rare Trophy", desc)

    def test_high_value_solo_mode_picks_one_item_qty_one(self) -> None:
        inventory_items = [
            {"id": 901, "name": "Vita Bravo", "category": "Car", "amount": 3, "equipped": False, "faction_owned": False},
            {"id": 902, "name": "Edomondo IR", "category": "Car", "amount": 10, "equipped": False, "faction_owned": False},
            {"id": 903, "name": "Proda Sunglasses", "category": "Clothing", "amount": 3, "equipped": False, "faction_owned": False},
        ]
        display_items = [
            {"id": 901, "name": "Vita Bravo", "quantity": 1},
            {"id": 902, "name": "Edomondo IR", "quantity": 1},
        ]
        catalog = {
            901: {"name": "Vita Bravo", "type": "Car", "market_value": 7_000_000, "tradeable": True},
            902: {"name": "Edomondo IR", "type": "Car", "market_value": 50_000, "tradeable": True},
            903: {"name": "Proda Sunglasses", "type": "Clothing", "market_value": 100_000, "tradeable": True},
        }
        mock_tc = MagicMock()
        mock_tc.fetch_torn_items_catalog.return_value = {"ok": True, "catalog": catalog, "count": 3, "error": None}
        mock_tc.fetch_item_market_lowest.return_value = {"item_id": 901, "lowest_price": 7_100_000}

        res = liquidation_advisor.run_liquidation_check(mock_tc, inventory_items, display_items)
        self.assertTrue(res["ok"])
        self.assertEqual(res["batch_mode"], "solo")
        self.assertEqual(res["mode_banner"], liquidation_advisor.MODE_BANNER_SOLO)
        self.assertEqual(mock_tc.fetch_item_market_lowest.call_count, 1)
        mock_tc.fetch_item_market_lowest.assert_called_once_with(901)

        self.assertEqual(len(res["batch_items"]), 1)
        item = res["batch_items"][0]
        self.assertEqual(item["item_id"], 901)
        self.assertEqual(item["sellable_qty"], 3)
        self.assertEqual(item["recommended_qty"], 1)
        self.assertEqual(item["lowest_market_price"], 7_100_000)
        self.assertEqual(item["recommended_price"], int(7_100_000 * 0.98))
        self.assertEqual(res["batch_total"], item["recommended_price"])

        # Backlog includes remaining 2 Vita Bravo + 10 Edomondo IR + 2 Proda Sunglasses (1 kept for Display)
        self.assertEqual(res["backlog_stacks"], 3)
        self.assertEqual(res["backlog_units"], 2 + 10 + 2)

    def test_standard_batch_under_2m_and_partial_stack_split(self) -> None:
        inventory_items = [
            {"id": 801, "name": "Fast Car", "category": "Car", "amount": 3, "equipped": False, "faction_owned": False},
            {"id": 802, "name": "Medium Car", "category": "Car", "amount": 5, "equipped": False, "faction_owned": False},
            {"id": 803, "name": "Tiny Watch", "category": "Jewelry", "amount": 4, "equipped": False, "faction_owned": False},
        ]
        display_items = [
            {"id": 801, "name": "Fast Car", "quantity": 1},
            {"id": 802, "name": "Medium Car", "quantity": 1},
            {"id": 803, "name": "Tiny Watch", "quantity": 1},
        ]
        catalog = {
            801: {"name": "Fast Car", "type": "Car", "market_value": 500_000, "tradeable": True},
            802: {"name": "Medium Car", "type": "Car", "market_value": 300_000, "tradeable": True},
            803: {"name": "Tiny Watch", "type": "Jewelry", "market_value": 60_000, "tradeable": True},
        }
        # Live prices give clean -2% prices:
        # 801: 500,000 * 0.98 = 490,000 -> x3 = 1,470,000 (remaining: 529,999)
        # 802: 300,000 * 0.98 = 294,000 -> x5 = 1,470,000 exceeds remaining 529,999 -> split to 1 = 294,000 (remaining: 235,999)
        # 803: 60,000 * 0.98 = 58,800 -> x4 = 235,200 <= 235,999 -> x4 fits! Total = 1,999,200 (< 2,000,000)
        live_by_id = {801: 500_000, 802: 300_000, 803: 60_000}
        mock_tc = MagicMock()
        mock_tc.fetch_torn_items_catalog.return_value = {"ok": True, "catalog": catalog, "count": 3, "error": None}
        mock_tc.fetch_item_market_lowest.side_effect = lambda iid: {"item_id": iid, "lowest_price": live_by_id[iid]}

        res = liquidation_advisor.run_liquidation_check(mock_tc, inventory_items, display_items)
        self.assertTrue(res["ok"])
        self.assertEqual(res["batch_mode"], "standard")
        self.assertEqual(res["mode_banner"], liquidation_advisor.MODE_BANNER_STANDARD)
        self.assertLess(res["batch_total"], config.LIQUIDATION_BATCH_MAX_VALUE)
        self.assertEqual(res["batch_total"], 1_999_200)

        qty_by_id = {it["item_id"]: it["recommended_qty"] for it in res["batch_items"]}
        self.assertEqual(qty_by_id, {801: 3, 802: 1, 803: 4})
        self.assertEqual(res["backlog_stacks"], 1)
        self.assertEqual(res["backlog_units"], 4)  # 4 remaining Medium Car
        self.assertEqual(res["backlog_value"], 4 * 294_000)

    def test_live_undercut_fallback_and_live_solo_promotion(self) -> None:
        inventory_items = [
            {"id": 701, "name": "Surging Car", "category": "Car", "amount": 2, "equipped": False, "faction_owned": False},
            {"id": 702, "name": "Unlisted Vase", "category": "Collectible", "amount": 3, "equipped": False, "faction_owned": False},
        ]
        display_items = [
            {"id": 701, "name": "Surging Car", "quantity": 1},
            {"id": 702, "name": "Unlisted Vase", "quantity": 1},
        ]
        catalog = {
            # Catalog says <= 2M, but live Item Market price surged > 2M -> promotes to Solo Mode!
            701: {"name": "Surging Car", "type": "Car", "market_value": 1_900_000, "tradeable": True},
            702: {"name": "Unlisted Vase", "type": "Collectible", "market_value": 200_000, "tradeable": True},
        }
        mock_tc = MagicMock()
        mock_tc.fetch_torn_items_catalog.return_value = {"ok": True, "catalog": catalog, "count": 2, "error": None}
        mock_tc.fetch_item_market_lowest.return_value = {"item_id": 701, "lowest_price": 2_200_000}

        res = liquidation_advisor.run_liquidation_check(mock_tc, inventory_items, display_items)
        self.assertEqual(res["batch_mode"], "solo")
        self.assertEqual(res["batch_items"][0]["item_id"], 701)
        self.assertEqual(res["batch_items"][0]["recommended_qty"], 1)
        self.assertEqual(res["batch_items"][0]["recommended_price"], int(2_200_000 * 0.98))

        # Now verify 0-listing / TornAPIError falls back cleanly to catalog market_value * 0.98
        mock_tc_err = MagicMock()
        mock_tc_err.fetch_torn_items_catalog.return_value = {"ok": True, "catalog": {702: catalog[702]}, "count": 1, "error": None}
        mock_tc_err.fetch_item_market_lowest.side_effect = torn_client.TornAPIError("empty or error")

        res_fb = liquidation_advisor.run_liquidation_check(mock_tc_err, [inventory_items[1]], display_items)
        self.assertTrue(res_fb["ok"])
        self.assertEqual(res_fb["batch_mode"], "standard")
        self.assertIsNone(res_fb["batch_items"][0]["lowest_market_price"])
        self.assertEqual(res_fb["batch_items"][0]["price_source"], "catalog_fallback")
        self.assertEqual(res_fb["batch_items"][0]["recommended_price"], int(200_000 * 0.98))

    def test_discord_liquidation_batch_embed_solo_and_standard(self) -> None:
        hook_sess = MagicMock()
        hook_resp = MagicMock()
        hook_resp.status_code = 204
        hook_sess.post.return_value = hook_resp
        dn = discord_notifier.DiscordNotifier(
            webhook_url="https://example.invalid/hook", user_id="123456", session=hook_sess
        )

        solo_report = {
            "ok": True,
            "batch_mode": "solo",
            "mode_banner": liquidation_advisor.MODE_BANNER_SOLO,
            "batch_items": [
                {
                    "item_id": 901,
                    "name": "Vita Bravo",
                    "category": "Car",
                    "is_car": True,
                    "in_display": True,
                    "sellable_qty": 3,
                    "recommended_qty": 1,
                    "lowest_market_price": 7_100_000,
                    "reference_market_price": 7_100_000,
                    "recommended_price": 6_958_000,
                    "line_total": 6_958_000,
                }
            ],
            "batch_total": 6_958_000,
            "backlog_stacks": 2,
            "backlog_units": 12,
            "backlog_value": 14_500_000,
            "total_unlockable_cash": 21_458_000,
            "candidate_count": 2,
        }
        self.assertTrue(dn.send_liquidation_alert(solo_report))
        payload = hook_sess.post.call_args.kwargs["json"]
        self.assertNotIn("content", payload)
        desc = payload["embeds"][0]["description"]
        self.assertIn("High-Value Solo Listing (> $2M", desc)
        self.assertIn("Vita Bravo", desc)
        self.assertIn("1 of 3 excess", desc)
        self.assertIn("$7,100,000", desc)
        self.assertIn("$6,958,000", desc)
        self.assertIn("2 stack(s)", desc)


if __name__ == "__main__":
    unittest.main()
