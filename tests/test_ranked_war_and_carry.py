"""Offline unit tests for Ranked War milestone alerts, RW Smart Flight banner, and Cash-to-Carry."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock

import discord_notifier
import local_state
import torn_client
import yata_client


def _rw_profile(
    rw_id: int | None,
    rw_opponent_name: str,
    rw_start_ts: int,
    rw_time_left_seconds: int,
    rw_is_upcoming: bool,
    rw_is_active: bool,
    state_label: str,
) -> dict:
    return {
        "fetched_at": 1_800_000_000,
        "profile": {"id": 100001, "name": "TestPlayer", "level": 36, "status": {"state": "Okay"}},
        "travel": {
            "destination": "Torn",
            "is_in_torn": True,
            "is_flying": False,
            "is_abroad": False,
            "is_landing_soon": False,
            "time_left": 0,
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
        "faction": {
            "id": 42,
            "name": "Allied Faction",
            "ranked_war": {
                "ok": True,
                "state": state_label,
                "war_id": rw_id,
                "rw_id": rw_id,
                "rw_opponent_name": rw_opponent_name,
                "rw_start_ts": rw_start_ts,
                "rw_is_upcoming": rw_is_upcoming,
                "rw_is_active": rw_is_active,
                "rw_time_left_seconds": rw_time_left_seconds,
                "start": rw_start_ts,
                "starts_in": rw_time_left_seconds,
                "suppress_long_haul": state_label in ("upcoming", "active"),
            },
            "chain": {"current": 0, "timeout": 0},
        },
        "education": {"education_timeleft": 3600, "is_finished": False},
        "hospital": {"in_hospital": False, "time_left": 0},
    }


def _sample_yata_short_and_long() -> dict:
    return {
        "ok": True,
        "fetched_at": 1_800_000_000,
        "fresh_countries": {
            "mex": {
                "country_code": "mex",
                "country_name": "Mexico",
                "age_seconds": 60,
                "items": [
                    {
                        "id": 258,
                        "name": "Jaguar Plushie",
                        "category": "Plushie",
                        "quantity": 500,
                        "cost": 10_000,
                        "country_code": "mex",
                        "country_name": "Mexico",
                        "age_seconds": 60,
                    },
                ],
            },
            "cay": {
                "country_code": "cay",
                "country_name": "Cayman Islands",
                "age_seconds": 90,
                "items": [
                    {
                        "id": 618,
                        "name": "Stingray Plushie",
                        "category": "Plushie",
                        "quantity": 300,
                        "cost": 400,
                        "country_code": "cay",
                        "country_name": "Cayman Islands",
                        "age_seconds": 90,
                    },
                ],
            },
            "jap": {
                "country_code": "jap",
                "country_name": "Japan",
                "age_seconds": 120,
                "items": [
                    {
                        "id": 277,
                        "name": "Cherry Blossom",
                        "category": "Flower",
                        "quantity": 250,
                        "cost": 500,
                        "country_code": "jap",
                        "country_name": "Japan",
                        "age_seconds": 120,
                    },
                ],
            },
        },
        "stale_countries": [],
    }


class TestRankedWarAndCarry(unittest.TestCase):
    def test_parse_ranked_wars_normalized_fields_list_and_dict_factions(self) -> None:
        now_ts = 1_800_000_000
        # Scheduled war (> 6h away) still sets rw_is_upcoming=True
        raw_list = {
            "rankedwars": [
                {
                    "id": 7711,
                    "start": now_ts + 48 * 3600,
                    "end": None,
                    "winner": None,
                    "target": 1500,
                    "factions": [
                        {"id": 42, "name": "Allied Faction"},
                        {"id": 999, "name": "Rival Syndicate"},
                    ],
                }
            ]
        }
        parsed_sched = torn_client.parse_ranked_wars(raw_list, now=now_ts, my_faction_id=42)
        self.assertEqual(parsed_sched["state"], "scheduled")
        self.assertEqual(parsed_sched["rw_id"], 7711)
        self.assertEqual(parsed_sched["rw_opponent_name"], "Rival Syndicate")
        self.assertEqual(parsed_sched["rw_start_ts"], now_ts + 48 * 3600)
        self.assertTrue(parsed_sched["rw_is_upcoming"])
        self.assertFalse(parsed_sched["rw_is_active"])
        self.assertEqual(parsed_sched["rw_time_left_seconds"], 48 * 3600)
        self.assertFalse(parsed_sched["suppress_long_haul"])

        # Dict-keyed factions (legacy style) + active war
        raw_dict = {
            "rankedwars": [
                {
                    "id": 7712,
                    "start": now_ts - 600,
                    "end": None,
                    "winner": None,
                    "factions": {
                        "999": {"name": "Crimson Wolves"},
                        "42": {"name": "Allied Faction"},
                    },
                }
            ]
        }
        parsed_act = torn_client.parse_ranked_wars(raw_dict, now=now_ts, my_faction_id=42)
        self.assertEqual(parsed_act["state"], "active")
        self.assertEqual(parsed_act["rw_id"], 7712)
        self.assertEqual(parsed_act["rw_opponent_name"], "Crimson Wolves")
        self.assertFalse(parsed_act["rw_is_upcoming"])
        self.assertTrue(parsed_act["rw_is_active"])
        self.assertEqual(parsed_act["rw_time_left_seconds"], 0)
        self.assertTrue(parsed_act["suppress_long_haul"])

    def test_ranked_war_milestones_routed_to_combat_and_persisted_across_reloads(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "local_state.json"
            store1 = local_state.LocalStateStore(state_path)

            session = MagicMock()
            resp = MagicMock()
            resp.status_code = 204
            session.post.return_value = resp

            webhooks = {
                "urgent": "https://example.invalid/urgent",
                "travel": "https://example.invalid/travel",
                "finance": "https://example.invalid/finance",
                "combat": "https://example.invalid/combat",
                "status": "https://example.invalid/status",
            }
            dn1 = discord_notifier.DiscordNotifier(
                webhook_url="https://example.invalid/default",
                user_id="987654",
                session=session,
                channel_webhooks=webhooks,
            )

            rw_start = 1_800_200_000
            # 1) Matched (> 24h away) -> 'matched' standard embed on combat channel
            prof_matched = _rw_profile(
                rw_id=8801,
                rw_opponent_name="Enemy Faction",
                rw_start_ts=rw_start,
                rw_time_left_seconds=36 * 3600,
                rw_is_upcoming=True,
                rw_is_active=False,
                state_label="scheduled",
            )
            sent1 = dn1.evaluate_and_notify(prof_matched, {}, {"ok": False}, state_store=store1)
            self.assertEqual(sent1, ["rw_matched"])
            self.assertEqual(session.post.call_args.args[0], webhooks["combat"])
            payload1 = session.post.call_args.kwargs["json"]
            self.assertNotIn("content", payload1)  # Standard embed
            self.assertIn("Enemy Faction", payload1["embeds"][0]["title"])

            # Repeat cycle at >24h -> must NOT re-send 'matched' even with fresh DiscordNotifier & reloaded store
            store2 = local_state.LocalStateStore(state_path)
            dn2 = discord_notifier.DiscordNotifier(
                webhook_url="https://example.invalid/default",
                user_id="987654",
                session=session,
                channel_webhooks=webhooks,
            )
            sent_dup = dn2.evaluate_and_notify(prof_matched, {}, {"ok": False}, state_store=store2)
            self.assertEqual(sent_dup, [])

            # 2) <= 24h -> '24h' standard embed on combat channel
            prof_24h = _rw_profile(
                rw_id=8801,
                rw_opponent_name="Enemy Faction",
                rw_start_ts=rw_start,
                rw_time_left_seconds=20 * 3600,
                rw_is_upcoming=True,
                rw_is_active=False,
                state_label="scheduled",
            )
            sent2 = dn2.evaluate_and_notify(prof_24h, {}, {"ok": False}, state_store=store2)
            self.assertEqual(sent2, ["rw_24h"])
            self.assertEqual(session.post.call_args.args[0], webhooks["combat"])
            self.assertNotIn("content", session.post.call_args.kwargs["json"])

            # 3) <= 1h -> '1h' URGENT embed with <@ID> mention on combat channel
            prof_1h = _rw_profile(
                rw_id=8801,
                rw_opponent_name="Enemy Faction",
                rw_start_ts=rw_start,
                rw_time_left_seconds=2700,
                rw_is_upcoming=True,
                rw_is_active=False,
                state_label="upcoming",
            )
            sent3 = dn2.evaluate_and_notify(prof_1h, {}, {"ok": False}, state_store=store2)
            self.assertEqual(sent3, ["rw_1h", "rw_no_fly"])
            combat_call = session.post.call_args_list[-2]
            travel_call = session.post.call_args_list[-1]
            self.assertEqual(combat_call.args[0], webhooks["combat"])
            self.assertEqual(combat_call.kwargs["json"]["content"], "<@987654>")
            self.assertEqual(travel_call.args[0], webhooks["travel"])
            self.assertNotIn("content", travel_call.kwargs["json"])

            # 4) War started -> 'started' URGENT embed with <@ID> mention on combat channel
            prof_live = _rw_profile(
                rw_id=8801,
                rw_opponent_name="Enemy Faction",
                rw_start_ts=rw_start,
                rw_time_left_seconds=0,
                rw_is_upcoming=False,
                rw_is_active=True,
                state_label="active",
            )
            sent4 = dn2.evaluate_and_notify(prof_live, {}, {"ok": False}, state_store=store2)
            self.assertEqual(sent4, ["rw_started"])
            self.assertEqual(session.post.call_args.args[0], webhooks["combat"])
            self.assertEqual(session.post.call_args.kwargs["json"]["content"], "<@987654>")

            # Reload again -> all 4 persisted under war 8801, zero duplicate alerts; new war 8802 alerts cleanly
            store3 = local_state.LocalStateStore(state_path)
            self.assertEqual(store3.get_notified_rw_milestones(8801), ["matched", "24h", "1h", "started"])
            dn3 = discord_notifier.DiscordNotifier(
                webhook_url="https://example.invalid/default",
                user_id="987654",
                session=session,
                channel_webhooks=webhooks,
            )
            self.assertEqual(dn3.evaluate_and_notify(prof_live, {}, {"ok": False}, state_store=store3), [])

            prof_new_war = _rw_profile(
                rw_id=8802,
                rw_opponent_name="Next Rival",
                rw_start_ts=rw_start + 500_000,
                rw_time_left_seconds=48 * 3600,
                rw_is_upcoming=True,
                rw_is_active=False,
                state_label="scheduled",
            )
            self.assertEqual(dn3.evaluate_and_notify(prof_new_war, {}, {"ok": False}, state_store=store3), ["rw_matched"])

    def test_mid_countdown_ranked_war_sends_single_most_urgent_embed_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "local_state.json"
            store = local_state.LocalStateStore(state_path)
            session = MagicMock()
            resp = MagicMock()
            resp.status_code = 204
            session.post.return_value = resp
            dn = discord_notifier.DiscordNotifier(
                webhook_url="https://example.invalid/default",
                user_id="987654",
                session=session,
                channel_webhooks={"combat": "https://example.invalid/combat"},
            )
            prof_1h_cold_start = _rw_profile(
                rw_id=9901,
                rw_opponent_name="Blitzkrieg",
                rw_start_ts=1_800_001_800,
                rw_time_left_seconds=1800,
                rw_is_upcoming=True,
                rw_is_active=False,
                state_label="upcoming",
            )
            sent = dn.evaluate_and_notify(prof_1h_cold_start, {}, {"ok": False}, state_store=store)
            self.assertEqual(sent, ["rw_1h", "rw_no_fly"])
            self.assertEqual(session.post.call_count, 2)
            self.assertEqual(store.get_notified_rw_milestones(9901), ["matched", "24h", "1h"])
            # Next cycle must not back-fire matched/24h or repeat rw_no_fly within 1h cooldown
            self.assertEqual(dn.evaluate_and_notify(prof_1h_cold_start, {}, {"ok": False}, state_store=store), [])

    def test_smart_flight_rw_banner_and_dynamic_cash_to_carry(self) -> None:
        yata_data = _sample_yata_short_and_long()
        owned = {258: 0, 618: 0, 277: 0}

        # Capacity 13 with upcoming RW (3h left -> 180m - 15m buffer = 165m safe window; Japan filtered, Mex/Cay remain)
        rec_13 = yata_client.recommend_smart_flights(
            yata_data,
            owned_counts=owned,
            points_market_price=36_000,
            travel_method="Airstrip",
            travel_capacity=13,
            rw_time_left_seconds=3 * 3600,
            rw_is_active=False,
            rw_opponent_name="Iron Legion",
            rw_start_ts=1_800_010_800,
            rw_is_upcoming=True,
        )
        self.assertTrue(rec_13["ok"])
        self.assertIsNotNone(rec_13["top_pick"])
        # Mexico Jaguar Plushie costs $10,000 * 13 = $130,000
        by_country_13 = {r["country_code"]: r for r in rec_13["recommendations"]}
        self.assertEqual(by_country_13["mex"]["cash_to_carry"], 130_000)
        self.assertEqual(by_country_13["cay"]["cash_to_carry"], 5_200)
        self.assertIn("⚔️ Ranked War vs. Iron Legion starts in 3h 0m", rec_13["rw_banner"])
        self.assertIn("flights needing >= 165m blocked", rec_13["rw_banner"])

        # Capacity 19 (peacetime Excursion perks) -> cash_to_carry scales dynamically ($190,000 for Mexico)
        rec_19 = yata_client.recommend_smart_flights(
            yata_data,
            owned_counts=owned,
            points_market_price=36_000,
            travel_method="Airstrip",
            travel_capacity=19,
            rw_time_left_seconds=None,
            rw_is_active=True,
            rw_opponent_name="Iron Legion",
            rw_start_ts=1_800_000_000,
            rw_is_upcoming=False,
        )
        by_country_19 = {r["country_code"]: r for r in rec_19["recommendations"]}
        self.assertEqual(by_country_19["mex"]["cash_to_carry"], 190_000)
        self.assertIn("⚔️ Ranked War ACTIVE vs. Iron Legion", rec_19["rw_banner"])

        # Send Smart Flight embed for upcoming RW (short hops still available) -> verify banner + Carry: $...
        session = MagicMock()
        resp = MagicMock()
        resp.status_code = 204
        session.post.return_value = resp
        dn = discord_notifier.DiscordNotifier(
            webhook_url="https://example.invalid/default",
            session=session,
            channel_webhooks={"travel": "https://example.invalid/travel"},
        )
        self.assertTrue(dn.send_smart_flight_alert(rec_13))
        embed = session.post.call_args.kwargs["json"]["embeds"][0]
        field_names = [f["name"] for f in embed.get("fields", [])]
        self.assertIn("⚔️ Ranked War", field_names)
        rw_field = next(f for f in embed["fields"] if f["name"] == "⚔️ Ranked War")
        self.assertIn("Iron Legion", rw_field["value"])
        self.assertIn("Carry: $130,000", embed["description"])
        self.assertIn("Carry: $5,200", embed["description"])


if __name__ == "__main__":
    unittest.main()
