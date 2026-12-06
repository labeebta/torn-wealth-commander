"""Offline unit tests for War/Hospital Survival and Zero-Waste Bars & Cooldowns alerts."""

from __future__ import annotations

import unittest
from unittest.mock import MagicMock

import config
import discord_notifier
import main
import torn_client
import yata_client


def _mock_notifier() -> tuple[discord_notifier.DiscordNotifier, MagicMock]:
    sess = MagicMock()
    resp = MagicMock()
    resp.status_code = 204
    sess.post.return_value = resp
    dn = discord_notifier.DiscordNotifier(
        webhook_url="https://example.invalid/hook", user_id="111222333", session=sess
    )
    return dn, sess


def _survival_profile(
    *,
    status_state: str = "Okay",
    hosp_until: int | None = None,
    hosp_time_left: int = 0,
    destination: str = "Torn",
    is_in_torn: bool = True,
    is_flying: bool = False,
    travel_time_left: int = 0,
    energy_curr: int = 50,
    energy_max: int = 100,
    nerve_curr: int = 10,
    nerve_max: int = 74,
    drug_cd: int = 1000,
    med_cd: int = 21600,
    edu_left: int = 3600,
    edu_finished: bool = False,
    chain_curr: int = 0,
    chain_timeout: int = 0,
    rw_suppress: bool = False,
) -> dict:
    return {
        "fetched_at": 1_800_000_000,
        "profile": {
            "id": 100001,
            "name": "TestPlayer",
            "level": 36,
            "status": {"state": status_state, "until": hosp_until},
        },
        "hospital": {
            "in_hospital": status_state == "Hospital",
            "until": hosp_until,
            "time_left": hosp_time_left,
            "is_fast_poll_window": status_state == "Hospital" and 0 < hosp_time_left <= 180,
        },
        "bars": {
            "energy": {"current": energy_curr, "maximum": energy_max},
            "nerve": {"current": nerve_curr, "maximum": nerve_max},
            "life": {"current": 500, "maximum": 1000},
        },
        "cooldowns": {"drug": drug_cd, "medical": med_cd, "max_medical": 21600, "booster": 0},
        "money": {"wallet": 100_000, "city_bank": {"amount": 800_000_000, "is_matured": False}},
        "travel": {
            "destination": destination,
            "time_left": travel_time_left,
            "is_in_torn": is_in_torn,
            "is_flying": is_flying,
            "is_abroad": not is_in_torn and not is_flying,
            "is_landing_soon": False,
        },
        "organized_crime": {"active": False, "suppress_overseas_alerts": False},
        "faction": {
            "id": 51208,
            "ranked_war": {"ok": True, "state": "upcoming" if rw_suppress else "none", "suppress_long_haul": rw_suppress},
            "chain": {"current": chain_curr, "timeout": chain_timeout},
        },
        "education": {
            "complete": [1, 2],
            "current": None if edu_finished else {"id": 130, "until": 1_800_000_000 + edu_left},
            "education_timeleft": 0 if edu_finished else edu_left,
            "is_finished": edu_finished,
        },
    }


class HospitalSurvivalTests(unittest.TestCase):
    def test_hospital_15s_fast_poll_and_scan_deferral(self) -> None:
        self.assertEqual(config.USER_POLL_HOSP_SECONDS, 15)
        hosp_200 = _survival_profile(status_state="Hospital", hosp_until=1_800_000_200, hosp_time_left=200)
        self.assertEqual(main.compute_next_user_poll_interval(hosp_200), 120)

        hosp_150 = _survival_profile(status_state="Hospital", hosp_until=1_800_000_150, hosp_time_left=150)
        self.assertEqual(main.compute_next_user_poll_interval(hosp_150), 15)
        self.assertFalse(main.should_run_market_poll(None, 100.0, hosp_150))
        self.assertFalse(main.should_run_bazaar_poll(None, 100.0, hosp_150))

    def test_hospital_milestones_fire_once_per_stay_with_location_context(self) -> None:
        dn, sess = _mock_notifier()
        arb = {"sets": {}, "blood_bags": {}}
        yata = {"ok": True, "high_stock_alerts": []}

        stay1 = 1_800_001_000
        # 14m left abroad -> fires 15m milestone with China location
        p_14m = _survival_profile(
            status_state="Hospital", hosp_until=stay1, hosp_time_left=840, destination="China", is_in_torn=False
        )
        sent = dn.evaluate_and_notify(p_14m, arb, yata)
        self.assertIn("hosp_exit_15m", sent)
        payload = sess.post.call_args.kwargs["json"]
        self.assertEqual(payload["content"], "<@111222333>")
        self.assertIn("ABROAD in China", payload["embeds"][0]["description"])

        # Still in 15m window -> does NOT repeat for same stay1
        p_10m = _survival_profile(
            status_state="Hospital", hosp_until=stay1, hosp_time_left=600, destination="China", is_in_torn=False
        )
        self.assertEqual(dn.evaluate_and_notify(p_10m, arb, yata), [])

        # Drops to 2m30s -> fires 3m milestone once
        p_2m = _survival_profile(
            status_state="Hospital", hosp_until=stay1, hosp_time_left=150, destination="China", is_in_torn=False
        )
        self.assertIn("hosp_exit_3m", dn.evaluate_and_notify(p_2m, arb, yata))
        self.assertEqual(dn.evaluate_and_notify(p_2m, arb, yata), [])

        # Drops to 20s -> fires 30s milestone once
        p_20s = _survival_profile(
            status_state="Hospital", hosp_until=stay1, hosp_time_left=20, destination="China", is_in_torn=False
        )
        self.assertIn("hosp_exit_30s", dn.evaluate_and_notify(p_20s, arb, yata))
        self.assertEqual(dn.evaluate_and_notify(p_20s, arb, yata), [])

        # New hospitalization (different status.until) in Torn -> fires fresh 15m milestone with Torn context
        stay2 = 1_800_009_000
        p_new_stay = _survival_profile(status_state="Hospital", hosp_until=stay2, hosp_time_left=800)
        sent_new = dn.evaluate_and_notify(p_new_stay, arb, yata)
        self.assertIn("hosp_exit_15m", sent_new)
        self.assertIn("Torn City", sess.post.call_args.kwargs["json"]["embeds"][0]["description"])


class RankedWarAndChainTests(unittest.TestCase):
    def test_ranked_war_parsing_and_long_haul_suppression(self) -> None:
        now = 1_800_000_000
        upcoming = torn_client.parse_ranked_wars(
            {"rankedwars": [{"id": 1, "start": now + 3600, "end": None, "winner": None, "factions": []}]},
            now=now,
        )
        self.assertEqual(upcoming["state"], "upcoming")
        self.assertTrue(upcoming["suppress_long_haul"])

        far_future = torn_client.parse_ranked_wars(
            {"rankedwars": [{"id": 2, "start": now + 10 * 3600, "end": None, "winner": None, "factions": []}]},
            now=now,
        )
        self.assertEqual(far_future["state"], "scheduled")
        self.assertFalse(far_future["suppress_long_haul"])

        # Long-haul suppression excludes China/UAE but allows UK/Mexico
        yata_data = yata_client.YataClient().parse_payload(
            {
                "stocks": {
                    "chi": {"update": now - 20, "stocks": [{"id": 276, "name": "Peony", "quantity": 5000, "cost": 5000}]},
                    "uae": {"update": now - 20, "stocks": [{"id": 385, "name": "Tribulus Omanense", "quantity": 4000, "cost": 6000}]},
                    "uni": {"update": now - 20, "stocks": [{"id": 266, "name": "Nessie Plushie", "quantity": 2000, "cost": 200}]},
                }
            },
            now=now,
        )
        rec = yata_client.recommend_smart_flights(
            yata_data, {276: 0, 385: 0, 266: 0}, excluded_countries=config.LONG_HAUL_COUNTRIES
        )
        self.assertTrue(rec["rw_long_haul_suppressed"])
        self.assertEqual(rec["top_pick"]["country_code"], "uni")
        self.assertEqual([r["country_code"] for r in rec["recommendations"]], ["uni"])

    def test_chain_timer_urgent_alert_requires_hits_timeout_energy_and_in_torn(self) -> None:
        arb = {"sets": {}, "blood_bags": {}}
        yata = {"ok": True, "high_stock_alerts": []}

        # Fires when current >= 10, timeout < 90, energy >= 25, in Torn & Okay
        dn, sess = _mock_notifier()
        p_ok = _survival_profile(chain_curr=25, chain_timeout=70, energy_curr=25)
        sent = dn.evaluate_and_notify(p_ok, arb, yata)
        self.assertIn("chain_timer_urgent", sent)
        self.assertEqual(sess.post.call_args.kwargs["json"]["content"], "<@111222333>")

        # Does NOT fire when energy < 25 or current < 10 or timeout >= 90 or not in Torn
        for kwargs in (
            {"chain_curr": 25, "chain_timeout": 70, "energy_curr": 20},
            {"chain_curr": 9, "chain_timeout": 70, "energy_curr": 50},
            {"chain_curr": 25, "chain_timeout": 90, "energy_curr": 50},
            {"chain_curr": 25, "chain_timeout": 70, "energy_curr": 50, "is_in_torn": False, "destination": "UK"},
        ):
            dn2, _ = _mock_notifier()
            self.assertNotIn("chain_timer_urgent", dn2.evaluate_and_notify(_survival_profile(**kwargs), arb, yata))

    def test_faction_permission_error_skips_gracefully(self) -> None:
        sess = MagicMock()
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {"error": {"code": 7, "error": "Incorrect ID-entity relation"}}
        sess.get.return_value = resp
        tc = torn_client.TornClient(api_key="dummy_key", session=sess)
        rw = tc.fetch_faction_ranked_wars()
        ch = tc.fetch_faction_chain()
        self.assertFalse(rw["ok"])
        self.assertTrue(rw["permission_error"])
        self.assertFalse(rw["suppress_long_haul"])
        self.assertFalse(ch["ok"])


class ZeroWasteBarsAndCooldownsTests(unittest.TestCase):
    def test_nerve_energy_drug_and_education_alerts(self) -> None:
        dn, sess = _mock_notifier()
        arb = {"sets": {}, "blood_bags": {}}
        yata = {"ok": True, "high_stock_alerts": []}

        # Nerve 67/74 (90.5%), Energy 100/100 (100%), Drug 0, Education finished -> all 4 non-urgent alerts fire
        p_ready = _survival_profile(
            nerve_curr=67, nerve_max=74, energy_curr=100, energy_max=100, drug_cd=0, edu_finished=True
        )
        sent = dn.evaluate_and_notify(p_ready, arb, yata)
        for key in ("nerve_bar_full", "energy_bar_full", "drug_cooldown_ready", "education_finished"):
            self.assertIn(key, sent)
        for call in sess.post.call_args_list:
            self.assertNotIn("content", call.kwargs["json"])  # Standard non-urgent embeds

        # Repeat immediately -> suppressed by cooldowns / transition guard
        self.assertEqual(dn.evaluate_and_notify(p_ready, arb, yata), [])

        # When drug > 0 again, transition resets; when it hits 0 again (if cooldown expired), it can fire
        dn._last_sent.clear()
        p_drugged = _survival_profile(drug_cd=20000)
        dn.evaluate_and_notify(p_drugged, arb, yata)
        self.assertFalse(dn._drug_ready_notified)
        self.assertIn("drug_cooldown_ready", dn.evaluate_and_notify(_survival_profile(drug_cd=0), arb, yata))

        # Abroad / Hospital -> none of the 4 zero-waste Torn alerts fire
        dn_abroad, _ = _mock_notifier()
        p_abroad = _survival_profile(
            destination="China", is_in_torn=False, nerve_curr=74, nerve_max=74, energy_curr=100, drug_cd=0, edu_finished=True
        )
        sent_abroad = dn_abroad.evaluate_and_notify(p_abroad, arb, yata)
        for key in ("nerve_bar_full", "energy_bar_full", "drug_cooldown_ready", "education_finished"):
            self.assertNotIn(key, sent_abroad)

    def test_wallet_mug_guard_1m_threshold_and_guards(self) -> None:
        self.assertEqual(config.WALLET_MUG_GUARD_THRESHOLD, 1_000_000)
        self.assertEqual(config.ALERT_COOLDOWNS["wallet_mug_guard"], 600)
        arb = {"sets": {}, "blood_bags": {}}
        yata = {"ok": True, "high_stock_alerts": []}

        # Fires urgent ping when in Torn, Okay, and wallet >= $1M
        dn, sess = _mock_notifier()
        p_rich = _survival_profile()
        p_rich["money"]["wallet"] = 1_250_000
        sent = dn.evaluate_and_notify(p_rich, arb, yata)
        self.assertIn("wallet_mug_guard", sent)
        payload = sess.post.call_args.kwargs["json"]
        self.assertEqual(payload["content"], "<@111222333>")
        self.assertIn("URGENT: High Wallet Cash — Mug Risk!", payload["embeds"][0]["title"])
        self.assertIn("$1,250,000", payload["embeds"][0]["description"])
        self.assertIn("Faction Vault", payload["embeds"][0]["description"])

        # Cooldown blocks immediate repeat
        self.assertNotIn("wallet_mug_guard", dn.evaluate_and_notify(p_rich, arb, yata))

        # Suppressed when < $1M, traveling/abroad, or hospitalized
        for overrides in (
            {"wallet": 999_999},
            {"wallet": 2_000_000, "is_in_torn": False, "is_flying": True, "destination": "UK"},
            {"wallet": 2_000_000, "is_in_torn": False, "destination": "UK"},
            {"wallet": 6_000_000, "status_state": "Hospital", "hosp_until": 1_800_001_000, "hosp_time_left": 1000},
        ):
            dn2, sess2 = _mock_notifier()
            prof = _survival_profile(
                status_state=overrides.get("status_state", "Okay"),
                hosp_until=overrides.get("hosp_until"),
                hosp_time_left=overrides.get("hosp_time_left", 0),
                destination=overrides.get("destination", "Torn"),
                is_in_torn=overrides.get("is_in_torn", True),
                is_flying=overrides.get("is_flying", False),
            )
            prof["money"]["wallet"] = overrides["wallet"]
            sent_supp = dn2.evaluate_and_notify(prof, arb, yata)
            self.assertNotIn("wallet_mug_guard", sent_supp)
            self.assertNotIn("wallet_mug_risk", sent_supp)
            if overrides.get("status_state") == "Hospital":
                self.assertEqual(sent_supp, [])
                self.assertEqual(sess2.post.call_count, 0)

        # Holding $6,000,000 in Torn while Okay triggers ONLY ONE urgent alert (no legacy $5M duplicate)
        dn3, sess3 = _mock_notifier()
        p_six_m = _survival_profile()
        p_six_m["money"]["wallet"] = 6_000_000
        sent_six = dn3.evaluate_and_notify(p_six_m, arb, yata)
        self.assertEqual(sent_six, ["wallet_mug_guard"])
        self.assertEqual(sess3.post.call_count, 1)


if __name__ == "__main__":
    unittest.main()
