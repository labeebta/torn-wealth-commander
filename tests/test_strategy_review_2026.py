"""Offline unit tests for Museum Points-only travel strategy, Museum Day, Xanax, capacity, and rate limits."""

from __future__ import annotations

import unittest
from datetime import datetime
from unittest.mock import MagicMock

import arbitrage
import config
import discord_notifier
import main
import torn_client
import yata_client


class StrategyReview2026Tests(unittest.TestCase):
    def test_museum_points_only_flight_ranking_ignores_market_items(self) -> None:
        now = 1_800_000_000
        yata_data = yata_client.YataClient().parse_payload(
            {
                "stocks": {
                    "cay": {
                        "update": now - 20,
                        "stocks": [{"id": 618, "name": "Stingray Plushie", "quantity": 1200, "cost": 400}],
                    },
                    "chi": {
                        "update": now - 20,
                        "stocks": [{"id": 274, "name": "Panda Plushie", "quantity": 800, "cost": 400}],
                    },
                    "uae": {
                        "update": now - 20,
                        "stocks": [
                            {"id": 384, "name": "Camel Plushie", "quantity": 500, "cost": 14000},
                            {"id": 385, "name": "Tribulus Omanense", "quantity": 1000, "cost": 6000},
                        ],
                    },
                    "sou": {
                        "update": now - 20,
                        "stocks": [{"id": 206, "name": "Xanax", "quantity": 300, "cost": 742500}],
                    },
                }
            },
            now=now,
        )
        # Non-Museum items (such as Xanax 206) are ignored cleanly
        self.assertNotIn("xanax_stocks", yata_data)
        self.assertEqual(yata_data["fresh_countries"]["sou"]["items"], [])

        market_items = {
            618: {"lowest_price": 5495},
            274: {"lowest_price": 58900},
            384: {"lowest_price": 73499},
            385: {"lowest_price": 66395},
        }
        owned = {618: 0, 274: 10, 384: 5, 385: 6}

        rec = yata_client.recommend_smart_flights(
            yata_data,
            owned,
            points_market_price=33_623,
            travel_method="Standard",
            travel_capacity=19,
            now_dt=datetime(2026, 12, 1, 14, 0),
            market_items=market_items,
        )
        self.assertEqual(rec["valuation_mode"], "museum_points")
        # Lowest owned (0) Stingray Plushie (Cayman) ranks #1; Camel (5) beats Panda (10)
        self.assertEqual(rec["top_pick"]["country_code"], "cay")
        self.assertEqual(rec["top_pick"]["name"], "Stingray Plushie")
        self.assertEqual(rec["runner_ups"][0]["country_code"], "uae")
        self.assertEqual(rec["runner_ups"][0]["name"], "Camel Plushie")
        self.assertEqual(rec["runner_ups"][1]["country_code"], "chi")

        # Abroad buy recommendation also ranks strictly by lowest-owned Museum set need (ignores market_items)
        abroad = yata_client.recommend_abroad_buy(
            "UAE",
            yata_data,
            owned_counts=owned,
            points_market_price=33_623,
            market_items=market_items,
        )
        self.assertEqual(abroad["top_buy"]["id"], 384)  # Camel (owned=5) beats Tribulus (owned=6)

        # Discord embed displays Museum Set Est. & RT without single-item resale clutter
        sess = MagicMock()
        resp = MagicMock()
        resp.status_code = 204
        sess.post.return_value = resp
        dn = discord_notifier.DiscordNotifier(
            webhook_url="https://example.invalid/hook", user_id="123", session=sess
        )
        self.assertTrue(dn.send_smart_flight_alert(rec))
        desc = sess.post.call_args.kwargs["json"]["embeds"][0]["description"]
        self.assertIn("Museum Set Est.:", desc)
        self.assertIn("RT:", desc)
        self.assertNotIn("Market Net:", desc)
        self.assertNotIn("Bazaar 0%:", desc)
        self.assertNotIn("Buy locally", desc)

    def test_museum_day_break_even_and_ready_sets(self) -> None:
        plushie_prices = {
            186: 530,
            187: 510,
            215: 550,
            258: 15100,
            261: 5000,
            266: 31999,
            268: 32700,
            269: 34000,
            273: 17390,
            274: 58900,
            281: 62500,
            384: 73499,
            618: 5495,
        }
        items = {pid: {"name": config.PLUSHIES[pid]["name"], "lowest_price": p, "lowest_amount": 5} for pid, p in plushie_prices.items()}
        items[config.EMPTY_BLOOD_BAG_ID] = {"name": "Empty Blood Bag", "lowest_price": 16_925, "lowest_amount": 5}
        items[735] = {"name": "Blood Bag : B-", "lowest_price": 27_699, "lowest_amount": 5}
        items[1012] = {"name": "Blood Bag : Irradiated", "lowest_price": 28_400, "lowest_amount": 5}

        mkt = {"points": {"lowest_price": 33_623}, "items": items}
        p_arb = arbitrage.calculate_museum_set_arbitrage("plushie_set", mkt)
        self.assertEqual(p_arb["total_buy_cost"], 338_173)
        self.assertEqual(p_arb["net_profit"], -1_943)
        self.assertEqual(p_arb["museum_day_payout_value"], 369_853)
        self.assertEqual(p_arb["museum_day_net_profit"], 31_680)
        self.assertEqual(p_arb["break_even_point_price"], 33_818)

        bb = arbitrage.calculate_blood_bag_summary(mkt)
        self.assertEqual(bb["best_bag"]["item_id"], 1012)
        self.assertEqual(bb["best_standard_bag"]["item_id"], 735)
        self.assertEqual(bb["profitable_im_count"], 2)

        owned = {pid: 1 for pid in config.PLUSHIES.keys()}
        ready = arbitrage.calculate_ready_museum_sets(owned, point_price=33_623)
        self.assertEqual(ready["complete_plushie_sets"], 1)
        self.assertEqual(ready["total_points"], 10)
        self.assertEqual(ready["points_market_value"], 336_230)
        self.assertEqual(ready["museum_day_value"], 369_853)
        self.assertNotIn("recommended_action", ready)

        sess = MagicMock()
        resp = MagicMock()
        resp.status_code = 204
        sess.post.return_value = resp
        dn = discord_notifier.DiscordNotifier(
            webhook_url="https://example.invalid/hook", user_id="123", session=sess
        )
        self.assertTrue(dn.send_museum_sets_ready_alert(ready))
        desc = sess.post.call_args.kwargs["json"]["embeds"][0]["description"]
        self.assertIn("Museum Day", desc)
        self.assertNotIn("Sell on Bazaar", desc)

    def test_travel_capacity_and_rate_limit_invariants(self) -> None:
        perks_std = {"faction": ["+ 10 travel item capacity"], "enhancer": ["+ 4 travel item capacity"]}
        self.assertEqual(torn_client._compute_travel_capacity(perks_std), 19)
        perks_pi = {**perks_std, "property": ["+ 10 travel item capacity"]}
        self.assertEqual(torn_client._compute_travel_capacity(perks_pi), 29)

        self.assertEqual(config.TRAVEL_METHOD, "auto")
        self.assertEqual(config.TRAVEL_CAPACITY, 13)
        self.assertEqual(main._detect_travel_method({"travel": {"method": "Standard"}}), "Standard")
        self.assertEqual(main._detect_travel_method({"travel_method": "airstrip", "travel": {}}), "Airstrip")
        self.assertEqual(main._detect_travel_capacity({"travel": {}}, "Airstrip"), config.TRAVEL_CAPACITY)
        self.assertEqual(main._detect_travel_capacity({"travel_capacity": 19, "travel": {}}, "Airstrip"), 19)
        self.assertFalse(config.ENABLE_RACING)
        self.assertEqual(config.TORN_MAX_REQ_PER_MIN, 20)
        self.assertEqual(config.MARKET_CACHE_TTL_SECONDS, 30)
        self.assertLessEqual(main.estimate_average_rpm()["total_rpm"], 6.0)

    def test_passive_stock_excluded_from_ready_dividends(self) -> None:
        # Passive stock blocks (e.g. WSU) must not trigger "Stock Dividend Ready to Collect!"
        user_v2 = {
            "stocks": [
                {
                    "id": 25,
                    "shares": 1_000_000,
                    "bonus": {"available": True, "increment": 1, "progress": 7, "frequency": 7},
                }
            ]
        }
        global_v2 = {
            "stocks": [
                {
                    "id": 25,
                    "name": "West Side University",
                    "acronym": "WSU",
                    "market": {"price": 108.4},
                    "bonus": {
                        "passive": True,
                        "frequency": 7,
                        "requirement": 1_000_000,
                        "description": "a 10% education course time reduction",
                    },
                }
            ]
        }
        norm = torn_client.normalize_stocks_portfolio(user_v2, global_v2)
        self.assertEqual(norm["holdings_count"], 1)
        self.assertEqual(norm["ready_count"], 0)
        self.assertEqual(norm["ready_dividends"], [])

        sess = MagicMock()
        resp = MagicMock()
        resp.status_code = 204
        sess.post.return_value = resp
        dn = discord_notifier.DiscordNotifier(
            webhook_url="https://example.invalid/hook", user_id="123", session=sess
        )
        self.assertFalse(
            dn.send_stock_dividend_ready_alert(
                {"ok": True, "total_value": 108_400_000, "ready_dividends": [{"acronym": "WSU", "benefit_passive": True}]}
            )
        )


if __name__ == "__main__":
    unittest.main()
