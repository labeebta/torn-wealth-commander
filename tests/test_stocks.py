"""Offline unit tests for Stock Portfolio tracking, Benefit Block dividends, Bank rollover & Weekly ETA."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock

import config
import discord_notifier
import local_state
import main
import roi_advisor
import torn_client


class StocksPortfolioAndAlertsTests(unittest.TestCase):
    def test_stocks_portfolio_valuation_and_ready_dividends_v2_and_v1(self) -> None:
        # Empty portfolio -> 0 value, skips /v2/torn/stocks call
        sess_empty = MagicMock()
        resp_empty = MagicMock()
        resp_empty.status_code = 200
        resp_empty.json.return_value = {"stocks": []}
        sess_empty.get.return_value = resp_empty
        tc_empty = torn_client.TornClient(api_key="dummy_key", session=sess_empty)
        empty_summary = tc_empty.fetch_stocks_portfolio()
        self.assertTrue(empty_summary["ok"])
        self.assertEqual(empty_summary["total_value"], 0)
        self.assertEqual(empty_summary["holdings"], [])
        self.assertEqual(empty_summary["ready_dividends"], [])
        self.assertEqual(sess_empty.get.call_count, 1)

        # Live Torn API v2 schema: one block ready (TSB) and one not ready (SYM)
        user_v2 = {
            "stocks": [
                {
                    "id": 1,
                    "shares": 3_000_000,
                    "bonus": {"available": True, "increment": 1, "progress": 31, "frequency": 31},
                },
                {
                    "id": 25,
                    "shares": 1_000_000,
                    "bonus": {"available": False, "increment": 1, "progress": 2, "frequency": 7},
                },
            ]
        }
        global_v2 = {
            "stocks": [
                {
                    "id": 1,
                    "name": "Torn & Shanghai Banking",
                    "acronym": "TSB",
                    "market": {"price": 1100.0},
                    "bonus": {"passive": False, "frequency": 31, "requirement": 3_000_000, "description": "$50,000,000"},
                },
                {
                    "id": 25,
                    "name": "Symbiotic Ltd.",
                    "acronym": "SYM",
                    "market": {"price": 750.5},
                    "bonus": {"passive": False, "frequency": 7, "requirement": 500_000, "description": "a Drug Pack"},
                },
            ]
        }
        res_v2 = torn_client.normalize_stocks_portfolio(user_v2, global_v2)
        self.assertTrue(res_v2["ok"])
        self.assertEqual(res_v2["holdings_count"], 2)
        self.assertEqual(res_v2["total_value"], 3_300_000_000 + 750_500_000)
        self.assertEqual(res_v2["ready_count"], 1)
        self.assertEqual(res_v2["ready_dividends"][0]["acronym"], "TSB")
        self.assertEqual(res_v2["ready_dividends"][0]["benefit_description"], "$50,000,000")

        # Legacy v1 dict schema with benefit.ready == 1 also normalizes cleanly
        user_v1 = {
            "stocks": {
                "25": {
                    "stock_id": 25,
                    "total_shares": 1_000_000,
                    "benefit": {"ready": 1, "increment": 1, "progress": 7, "frequency": 7},
                }
            }
        }
        global_v1 = {
            "stocks": {
                "25": {
                    "stock_id": 25,
                    "name": "Symbiotic Ltd.",
                    "acronym": "SYM",
                    "current_price": 760.0,
                    "benefit": {"type": "active", "frequency": 7, "description": "a Drug Pack"},
                }
            }
        }
        res_v1 = torn_client.normalize_stocks_portfolio(user_v1, global_v1)
        self.assertEqual(res_v1["total_value"], 760_000_000)
        self.assertEqual(res_v1["ready_count"], 1)
        self.assertTrue(res_v1["ready_dividends"][0]["benefit_ready"])

    def test_stock_dividend_ready_alert_and_6h_cooldown(self) -> None:
        self.assertEqual(config.ALERT_COOLDOWNS["stock_dividend_ready"], 21_600)
        sess = MagicMock()
        resp = MagicMock()
        resp.status_code = 204
        sess.post.return_value = resp
        dn = discord_notifier.DiscordNotifier(
            webhook_url="https://example.invalid/hook", user_id="123456", session=sess
        )

        stocks_summary = {
            "ok": True,
            "total_value": 750_000_000,
            "holdings_count": 1,
            "ready_count": 1,
            "holdings": [],
            "ready_dividends": [
                {
                    "stock_id": 25,
                    "acronym": "SYM",
                    "name": "Symbiotic Ltd.",
                    "shares": 1_000_000,
                    "total_value": 750_000_000,
                    "benefit_ready": True,
                    "benefit_description": "a Drug Pack",
                }
            ],
        }
        # Fires regardless of location (even while flying/abroad)
        abroad_profile = {
            "fetched_at": 1_800_000_000,
            "profile": {"id": 1, "name": "test", "level": 36, "status": {"state": "Traveling"}},
            "travel": {"destination": "China", "is_in_torn": False, "is_flying": True, "time_left": 1800},
            "money": {"wallet": 0, "city_bank": {"amount": 500_000_000, "is_matured": False}},
            "cooldowns": {"medical": 10_000, "max_medical": 21_600},
            "bars": {"life": {"current": 500, "maximum": 1000}},
        }
        sent1 = dn.evaluate_and_notify(
            abroad_profile, {"sets": {}, "blood_bags": {}}, {"ok": True, "high_stock_alerts": []}, stocks_summary=stocks_summary
        )
        self.assertIn("stock_dividend_ready", sent1)
        payload = sess.post.call_args.kwargs["json"]
        self.assertNotIn("content", payload)  # Non-urgent standard embed
        embed = payload["embeds"][0]
        self.assertIn("Stock Dividend Ready to Collect!", embed["title"])
        self.assertIn("SYM", embed["description"])
        self.assertIn("Symbiotic Ltd.", embed["description"])
        self.assertIn("a Drug Pack", embed["description"])

        # Immediate repeat suppressed by 6h (21,600s) cooldown
        sent2 = dn.evaluate_and_notify(
            abroad_profile, {"sets": {}, "blood_bags": {}}, {"ok": True, "high_stock_alerts": []}, stocks_summary=stocks_summary
        )
        self.assertNotIn("stock_dividend_ready", sent2)

    def test_bank_headsup_and_weekly_eta_include_stocks_value(self) -> None:
        sess = MagicMock()
        resp = MagicMock()
        resp.status_code = 204
        sess.post.return_value = resp
        dn = discord_notifier.DiscordNotifier(
            webhook_url="https://example.invalid/hook", user_id="123456", session=sess
        )

        term_until = 1_800_100_000
        profile = {
            "fetched_at": 1_800_000_000,
            "profile": {"id": 1, "name": "test", "level": 36, "status": {"state": "Okay"}},
            "travel": {"destination": "Torn", "is_in_torn": True, "time_left": 0},
            "money": {
                "wallet": 400_000,
                "faction_vault": 25_000_000,
                "stocks_value": 150_000_000,
                "city_bank": {"amount": 850_000_000, "until": term_until, "time_left": 72_000, "is_matured": False},
            },
            "cooldowns": {"medical": 10_000, "max_medical": 21_600},
            "bars": {"life": {"current": 500, "maximum": 1000}},
        }
        stocks_summary = {"ok": True, "total_value": 150_000_000, "ready_dividends": []}
        sent_24 = dn.evaluate_and_notify(profile, {"sets": {}, "blood_bags": {}}, {"ok": True}, stocks_summary=stocks_summary)
        self.assertIn("bank_headsup_24h", sent_24)
        desc_24 = sess.post.call_args.kwargs["json"]["embeds"][0]["description"]
        self.assertIn("Stocks Value:** $150,000,000", desc_24)
        self.assertIn("$25,000,000", desc_24)
        self.assertIn("$400,000", desc_24)

        # 1h urgent heads-up also includes Stocks Value
        profile["money"]["city_bank"]["time_left"] = 2_000
        sent_1 = dn.evaluate_and_notify(profile, {"sets": {}, "blood_bags": {}}, {"ok": True}, stocks_summary=stocks_summary)
        self.assertIn("bank_headsup_1h", sent_1)
        desc_1 = sess.post.call_args.kwargs["json"]["embeds"][0]["description"]
        self.assertIn("Stocks Value:** $150,000,000", desc_1)

        # Weekly wealth report includes stocks_value in total_tracked_cash & history
        with tempfile.TemporaryDirectory() as tmpdir:
            store = local_state.LocalStateStore(Path(tmpdir) / "local_state.json")
            t0 = 1_800_000_000
            rep0 = store.build_weekly_wealth_report(profile, now_ts=t0, persist=True, stocks_value=150_000_000)
            self.assertEqual(rep0["stocks_value"], 150_000_000)
            self.assertEqual(rep0["total_tracked_cash"], 850_000_000 + 25_000_000 + 150_000_000 + 400_000)

            profile_w2 = {
                **profile,
                "money": {
                    "wallet": 400_000,
                    "faction_vault": 25_000_000,
                    "city_bank": {"amount": 900_000_000, "until": term_until + 600_000, "time_left": 500_000},
                },
            }
            rep1 = store.build_weekly_wealth_report(
                profile_w2, now_ts=t0 + 7 * 86_400, persist=True, stocks_value=200_000_000
            )
            self.assertEqual(rep1["stocks_value"], 200_000_000)
            self.assertEqual(rep1["total_tracked_cash"], 1_125_400_000)
            self.assertEqual(rep1["weekly_cash_gain"], 100_000_000)
            self.assertEqual(store.load()["weekly_wealth_history"][-1]["stocks_value"], 200_000_000)

            self.assertTrue(dn.send_weekly_wealth_report(rep1))
            desc_w = sess.post.call_args.kwargs["json"]["embeds"][0]["description"]
            self.assertIn("**Stocks:** $200,000,000", desc_w)

    def test_bank_rates_multiplier_math_stock_doubling_and_roi_ranking(self) -> None:
        self.assertEqual(config.BANK_INTEREST_MERITS, 10)
        parsed_rates = torn_client.normalize_bank_rates(
            {
                "bank": [
                    {"days": 7, "rate": 36.73},
                    {"days": 14, "rate": 40.91},
                    {"days": 30, "rate": 42.64},
                    {"days": 60, "rate": 44.02},
                    {"days": 90, "rate": 47.33},
                ]
            }
        )
        self.assertTrue(parsed_rates["ok"])
        self.assertEqual(parsed_rates["rates"]["2w"], 40.91)
        self.assertEqual(parsed_rates["rates"]["3m"], 47.33)

        # Auto-extract 10 merits from '+ 50% bank interest rate'
        merits = torn_client._extract_bank_interest_merits(
            {"merit": ["+ 3 maximum nerve", "+ 50% bank interest rate"]}
        )
        self.assertEqual(merits, 10)
        self.assertEqual(roi_advisor.calculate_effective_bank_apr(40.91, merits, owns_tci=False), round(40.91 * 1.5, 2))
        self.assertEqual(roi_advisor.calculate_effective_bank_apr(40.91, merits, owns_tci=True), 65.46)

        # Evaluate doubling: user already owns k=1 increment of SYM -> next requires 500k * 2^1 = 1,000,000 shares
        # FHG unowned (k=0 -> 2,000,000 shares), TCT unowned (k=0 -> 100,000 shares)
        global_stocks = {
            "stocks": [
                {"id": 16, "name": "Symbiotic Ltd.", "acronym": "SYM", "market": {"price": 750.0}, "bonus": {"frequency": 7, "requirement": 500_000}},
                {"id": 15, "name": "Feathery Hotel Group", "acronym": "FHG", "market": {"price": 900.0}, "bonus": {"frequency": 7, "requirement": 2_000_000}},
                {"id": 9, "name": "Torn City Times", "acronym": "TCT", "market": {"price": 320.0}, "bonus": {"frequency": 31, "requirement": 100_000}},
                {"id": 2, "name": "Torn City Investments", "acronym": "TCI", "market": {"price": 1160.0}, "bonus": {"passive": True, "frequency": 7, "requirement": 1_500_000}},
            ]
        }
        stocks_summary = {
            "ok": True,
            "total_value": 375_000_000,
            "holdings": [{"acronym": "SYM", "shares": 500_000, "benefit_increment": 1}],
        }
        items_catalog = {
            370: {"name": "Drug Pack", "market_value": 4_300_000},
            367: {"name": "Feathery Hotel Coupon", "market_value": 14_000_000},
        }
        profile_under_2b = {
            "money": {
                "wallet": 1_000_000,
                "faction_vault": 35_000_000,
                "bank_interest_merits": 10,
                "city_bank": {"amount": 850_000_000},
            }
        }
        roi = roi_advisor.analyze_bank_vs_stocks_roi(
            profile_under_2b,
            parsed_rates,
            stocks_summary=stocks_summary,
            global_stocks_raw=global_stocks,
            items_catalog=items_catalog,
            points_market_price=33_500,
        )
        self.assertTrue(roi["ok"])
        self.assertTrue(roi["bank_under_cap"])
        self.assertEqual(roi["winner"], "bank")  # 61.37% Bank beats FHG/SYM/TCT
        by_acr = {b["acronym"]: b for b in roi["all_blocks"]}
        self.assertEqual(by_acr["SYM"]["next_increment"], 2)
        self.assertEqual(by_acr["SYM"]["next_shares"], 1_000_000)
        self.assertEqual(by_acr["SYM"]["next_block_cost"], 750_000_000)
        self.assertEqual(by_acr["TCT"]["next_increment"], 1)
        self.assertTrue(by_acr["TCT"]["affordable"])  # $36M liquid >= $32M TCT
        self.assertGreater(by_acr["TCI"]["roi_apr_at_2b"], by_acr["TCI"]["roi_apr"])

    def test_roi_advisor_field_in_24h_bank_headsup_and_weekly_embeds(self) -> None:
        sess = MagicMock()
        resp = MagicMock()
        resp.status_code = 204
        sess.post.return_value = resp
        dn = discord_notifier.DiscordNotifier(
            webhook_url="https://example.invalid/hook", user_id="123456", session=sess
        )
        roi_report = {
            "ok": True,
            "bank_under_cap": True,
            "bank_merits": 10,
            "owns_tci": False,
            "winner": "bank",
            "top_recommendation": "City Bank (2w @ 61.37% APR) vs FHG#1 (40.56%) — Keep compounding to $2B",
            "bank_benchmark": {
                "active_term": "2w",
                "active_base_apr": 40.91,
                "active_effective_apr": 61.37,
            },
            "top_stocks": [
                {"acronym": "FHG", "next_increment": 1, "roi_apr": 40.56, "next_block_cost": 1_800_000_000, "payback_days": 899.9, "affordable": False},
                {"acronym": "TCT", "next_increment": 1, "roi_apr": 36.80, "next_block_cost": 32_000_000, "payback_days": 991.8, "affordable": True},
            ],
        }
        profile = {
            "fetched_at": 1_800_000_000,
            "profile": {"id": 1, "name": "test", "level": 36, "status": {"state": "Okay"}},
            "travel": {"destination": "Torn", "is_in_torn": True, "time_left": 0},
            "money": {
                "wallet": 400_000,
                "faction_vault": 35_000_000,
                "stocks_value": 100_000_000,
                "city_bank": {"amount": 850_000_000, "until": 1_800_100_000, "time_left": 72_000, "is_matured": False},
            },
            "cooldowns": {"medical": 10_000, "max_medical": 21_600},
            "bars": {"life": {"current": 500, "maximum": 1000}},
        }
        sent = dn.evaluate_and_notify(
            profile, {"sets": {}, "blood_bags": {}}, {"ok": True}, roi_report=roi_report
        )
        self.assertIn("bank_headsup_24h", sent)
        fields_24 = sess.post.call_args.kwargs["json"]["embeds"][0]["fields"]
        self.assertEqual(fields_24[0]["name"], "Bank vs. Stock Benefit Block ROI")
        self.assertIn("61.37%", fields_24[0]["value"])
        self.assertIn("[AFFORDABLE]", fields_24[0]["value"])

        weekly_report = {
            "ok": True,
            "city_bank": 850_000_000,
            "city_bank_goal": 2_000_000_000,
            "progress_pct": 42.5,
            "faction_vault": 35_000_000,
            "stocks_value": 100_000_000,
            "wallet": 400_000,
            "total_tracked_cash": 985_400_000,
            "remaining_to_2b": 1_150_000_000,
            "eta_date": "2027-01-01",
        }
        self.assertTrue(dn.send_weekly_wealth_report(weekly_report, roi_report=roi_report))
        fields_w = sess.post.call_args.kwargs["json"]["embeds"][0]["fields"]
        self.assertTrue(any(f["name"] == "Bank vs. Stock Benefit Block ROI" for f in fields_w))

    def test_weekly_baseline_prunes_legacy_entries_bundled_stocks_and_accurate_rpm(self) -> None:
        # 1. Legacy weekly_wealth_history entry without faction_vault/stocks_value must be ignored (no fake spike)
        with tempfile.TemporaryDirectory() as tmpdir:
            store = local_state.LocalStateStore(Path(tmpdir) / "local_state.json")
            t0 = 1_800_000_000
            store.save(
                {
                    "weekly_wealth_history": [
                        {
                            "timestamp": t0 - 604_800,
                            "captured_at_utc": "2026-11-30T00:00:00+00:00",
                            "wallet": 250_000,
                            "city_bank": 825_000_000,
                            "total_tracked_cash": 825_250_000,
                        }
                    ]
                }
            )
            prof = {
                "money": {
                    "wallet": 500_000,
                    "faction_vault": 48_000_000,
                    "city_bank": {"amount": 825_000_000},
                },
                "networth": {"total": 1_000_000_000},
            }
            rep = store.build_weekly_wealth_report(prof, now_ts=t0, persist=True, stocks_value=108_000_000)
            self.assertFalse(rep["has_baseline"])
            self.assertIsNone(rep["weekly_cash_gain"])
            self.assertEqual(rep["history_points"], 1)
            saved_hist = store.load()["weekly_wealth_history"]
            self.assertEqual(len(saved_hist), 1)
            self.assertEqual(saved_hist[0]["faction_vault"], 48_000_000)
            self.assertEqual(saved_hist[0]["stocks_value"], 108_000_000)

        # 2. fetch_stocks_portfolio reuses bundled user_stocks (0 user/stocks API calls)
        sess_empty = MagicMock()
        tc_empty = torn_client.TornClient(api_key="dummy_key", session=sess_empty)
        res_empty = tc_empty.fetch_stocks_portfolio(user_stocks=[])
        self.assertTrue(res_empty["ok"])
        self.assertEqual(res_empty["total_value"], 0)
        self.assertEqual(sess_empty.get.call_count, 0)

        sess_one = MagicMock()
        r_global = MagicMock()
        r_global.status_code = 200
        r_global.json.return_value = {
            "stocks": [{"id": 25, "acronym": "WSU", "name": "West Side University", "market": {"price": 100.0}, "bonus": {"passive": True}}]
        }
        sess_one.get.return_value = r_global
        tc_one = torn_client.TornClient(api_key="dummy_key", session=sess_one)
        res_one = tc_one.fetch_stocks_portfolio(
            user_stocks=[{"id": 25, "shares": 1_000_000, "bonus": {"available": True}}]
        )
        self.assertTrue(res_one["ok"])
        self.assertEqual(res_one["total_value"], 100_000_000)
        self.assertEqual(sess_one.get.call_count, 1)  # Only /v2/torn/stocks

        # 3. estimate_average_rpm accurately accounts for 10m inventory calls (+3) and drops Xanax + user/stocks (-2)
        rpm = main.estimate_average_rpm()
        # User: 3/2m = 1.50; Market: (2+1+1+1+3+13+11+10) = 42 / 10m = 4.20 -> 5.70/min
        self.assertEqual(rpm["user_rpm"], 1.50)
        self.assertEqual(rpm["market_rpm"], 4.20)
        self.assertEqual(rpm["total_rpm"], 5.70)


if __name__ == "__main__":
    unittest.main()
