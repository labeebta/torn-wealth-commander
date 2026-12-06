"""Offline unit tests for Incoming Attack Alert & Attacker Battle Stat Intel."""

from __future__ import annotations

import math
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import requests

import attack_intel
import discord_notifier
import local_state
import main
import torn_client


class AttackIntelMathAndLookupTests(unittest.TestCase):
    def _sample_self_battlestats(self) -> dict[str, object]:
        # Nested v2 schema matching live /v2/user/battlestats
        return {
            "strength": {"value": 10_000, "modifier": 0},
            "defense": {"value": 40_000, "modifier": 0},
            "speed": {"value": 10_000, "modifier": 0},
            "dexterity": {"value": 40_000, "modifier": 0},
            "total": 100_000,
        }

    def test_fair_fight_math_and_stealthed_attack(self) -> None:
        self_stats = attack_intel.compute_self_battle_stats(self._sample_self_battlestats())
        # bs_self = 100 + 200 + 100 + 200 = 600
        self.assertEqual(self_stats["my_total_stats"], 100_000)
        self.assertAlmostEqual(self_stats["bs_self"], 600.0, places=3)

        # 1.00 < ff < 3.00 -> bs_attacker = (8/3) * 600 / (2.00 - 1.00) = 1600 -> total = 1600^2 / 4 = 640,000
        atk_mid = {
            "id": 101,
            "attacker": {"id": 999, "name": "Rival", "level": 50, "faction": {"id": 10, "name": "Rivals"}},
            "defender": {"id": 100001, "name": "TestPlayer", "level": 36},
            "result": "Attacked",
            "respect_gain": 4.5,
            "respect_loss": 1.1,
            "is_stealthed": False,
            "is_ranked_war": False,
            "modifiers": {"fair_fight": 2.00},
        }
        intel_mid = attack_intel.analyze_incoming_attack(
            atk_mid, self._sample_self_battlestats(), tornstats_api_key="", ffscouter_api_key=""
        )
        self.assertEqual(intel_mid["fair_fight"]["status"], "estimated")
        self.assertAlmostEqual(intel_mid["fair_fight"]["bs_attacker"], 1600.0, places=1)
        self.assertEqual(intel_mid["fair_fight"]["est_total_stats"], 640_000)
        self.assertEqual(intel_mid["verdict"], "Stronger — Avoid Solo")
        self.assertEqual(intel_mid["best_source"], "Fair Fight Math")
        self.assertEqual(intel_mid["attack_url"], "https://www.torn.com/loader.php?sid=attack&user2ID=999")

        # ff == 3.00 cap -> bs_upper_bound = (4/3) * 600 = 800
        atk_cap = {**atk_mid, "id": 102, "modifiers": {"fair_fight": 3.00}}
        intel_cap = attack_intel.analyze_incoming_attack(
            atk_cap, self._sample_self_battlestats(), tornstats_api_key="", ffscouter_api_key=""
        )
        self.assertEqual(intel_cap["fair_fight"]["status"], "capped")
        self.assertAlmostEqual(intel_cap["fair_fight"]["bs_upper_bound"], 800.0, places=1)
        self.assertIn("FF 3.00 cap", intel_cap["fair_fight"]["label"])
        self.assertEqual(intel_cap["verdict"], "Unknown (Stealthed / Capped)")

        # ff == 1.00 floor -> stronger if attacker won, Unknown if attacker lost
        atk_floor_win = {**atk_mid, "id": 103, "result": "Hospitalized", "modifiers": {"fair_fight": 1.00}}
        intel_floor_win = attack_intel.analyze_incoming_attack(
            atk_floor_win, self._sample_self_battlestats(), tornstats_api_key="", ffscouter_api_key=""
        )
        self.assertEqual(intel_floor_win["fair_fight"]["status"], "floor")
        self.assertIn("FF 1.00 floor", intel_floor_win["fair_fight"]["label"])
        self.assertEqual(intel_floor_win["verdict"], "Stronger — Avoid Solo")

        atk_floor_loss = {**atk_mid, "id": 104, "result": "Lost", "modifiers": {"fair_fight": 1.00}}
        intel_floor_loss = attack_intel.analyze_incoming_attack(
            atk_floor_loss, self._sample_self_battlestats(), tornstats_api_key="", ffscouter_api_key=""
        )
        self.assertEqual(intel_floor_loss["verdict"], "Unknown (Stealthed / Capped)")

        # Stealthed attack skips external lookups & omits attack URL
        sess = MagicMock()
        atk_stealth = {
            **atk_mid,
            "id": 105,
            "attacker": None,
            "is_stealthed": True,
            "modifiers": {"fair_fight": 2.15},
        }
        intel_stealth = attack_intel.analyze_incoming_attack(
            atk_stealth,
            self._sample_self_battlestats(),
            tornstats_api_key="ts_key",
            ffscouter_api_key="ff_key",
            session=sess,
        )
        sess.get.assert_not_called()
        self.assertTrue(intel_stealth["is_stealthed"])
        self.assertIsNone(intel_stealth["attack_url"])
        self.assertEqual(intel_stealth["verdict"], "Unknown (Stealthed / Capped)")

    def test_optional_tornstats_and_ffscouter_priority_and_graceful_fallback(self) -> None:
        atk = {
            "id": 201,
            "attacker": {"id": 888, "name": "ScoutTarget", "level": 40, "faction": {"id": 5, "name": "Alpha"}},
            "defender": {"id": 100001, "name": "TestPlayer", "level": 36},
            "result": "Attacked",
            "respect_gain": 3.0,
            "respect_loss": 1.0,
            "is_stealthed": False,
            "is_ranked_war": False,
            "modifiers": {"fair_fight": 1.50},  # FF math alone would look stronger
        }

        sess = MagicMock()
        ts_resp = MagicMock()
        ts_resp.status_code = 200
        ts_resp.json.return_value = {
            "status": True,
            "spy": {
                "status": True,
                "strength": 15_000,
                "defense": 15_000,
                "speed": 15_000,
                "dexterity": 15_000,
                "total": 60_000,  # 60k vs my 100k = 0.60 -> Weaker — Safe Retal
                "difference": "2 days ago",
                "timestamp": 1_800_000_000,
            },
        }
        ff_resp = MagicMock()
        ff_resp.status_code = 200
        ff_resp.json.return_value = [
            {"player_id": 888, "bs_estimate": 120_000, "bs_estimate_human": "120k", "fair_fight": 2.4, "last_updated": 1_800_000_000}
        ]
        sess.get.side_effect = [ts_resp, ff_resp]

        intel = attack_intel.analyze_incoming_attack(
            atk,
            self._sample_self_battlestats(),
            tornstats_api_key="ts_dummy",
            ffscouter_api_key="ff_dummy",
            session=sess,
        )
        self.assertTrue(intel["tornstats"]["available"])
        self.assertTrue(intel["ffscouter"]["available"])
        # TornStats Spy (60k total) takes priority over FFScouter (120k) and Fair Fight Math
        self.assertEqual(intel["best_source"], "TornStats Spy")
        self.assertEqual(intel["verdict"], "Weaker — Safe Retal")

        # Graceful fallback when TornStats raises RequestException -> falls back cleanly to FFScouter (120k / 100k = 1.2 -> Comparable)
        sess_err = MagicMock()
        sess_err.get.side_effect = [requests.Timeout("timed out"), ff_resp]
        intel_fb = attack_intel.analyze_incoming_attack(
            atk,
            self._sample_self_battlestats(),
            tornstats_api_key="ts_dummy",
            ffscouter_api_key="ff_dummy",
            session=sess_err,
        )
        self.assertFalse(intel_fb["tornstats"]["available"])
        self.assertTrue(intel_fb["ffscouter"]["available"])
        self.assertEqual(intel_fb["best_source"], "FFScouter")
        self.assertEqual(intel_fb["verdict"], "Comparable — Fair Fight")

        # Graceful fallback when both keys are unset
        intel_none = attack_intel.analyze_incoming_attack(
            atk, self._sample_self_battlestats(), tornstats_api_key="", ffscouter_api_key=""
        )
        self.assertFalse(intel_none["tornstats"]["available"])
        self.assertFalse(intel_none["ffscouter"]["available"])
        self.assertEqual(intel_none["best_source"], "Fair Fight Math")

    def test_first_run_seeding_deduplication_and_discord_embed_urgency(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store1 = local_state.LocalStateStore(Path(tmpdir) / "local_state.json")

            atk_old_in = {
                "id": 5001,
                "attacker": {"id": 111, "name": "OldAttacker", "level": 35},
                "defender": {"id": 100001, "name": "TestPlayer", "level": 36},
                "result": "Mugged",
                "is_stealthed": False,
                "is_ranked_war": False,
                "modifiers": {"fair_fight": 2.1},
                "respect_gain": 2.0,
                "respect_loss": 0.5,
            }
            atk_outgoing = {
                "id": 5002,
                "attacker": {"id": 100001, "name": "TestPlayer", "level": 36},
                "defender": {"id": 222, "name": "MyTarget", "level": 30},
                "result": "Attacked",
                "modifiers": {"fair_fight": 3.0},
            }

            # First launch seeds last_seen_incoming_attack_id to 5001 without alerting old hits (ignores outgoing 5002)
            seed_res = store1.get_new_incoming_attacks([atk_old_in, atk_outgoing], my_user_id=100001)
            self.assertTrue(seed_res["seeded"])
            self.assertEqual(seed_res["new_attacks"], [])
            self.assertEqual(store1.get_last_seen_incoming_attack_id(), 5001)

            # Subsequent poll across disk reload detects 5003 (Lost) and 5004 (Hospitalized + RW) oldest-to-newest
            store2 = local_state.LocalStateStore(Path(tmpdir) / "local_state.json")
            atk_new_loss = {
                "id": 5003,
                "attacker": {"id": 333, "name": "Bouncer", "level": 30, "faction": {"id": 8, "name": "Foe"}},
                "defender": {"id": 100001, "name": "TestPlayer", "level": 36},
                "result": "Lost",
                "is_stealthed": False,
                "is_ranked_war": False,
                "modifiers": {"fair_fight": 1.00},
                "respect_gain": 0.0,
                "respect_loss": 0.0,
            }
            atk_new_rw_hosp = {
                "id": 5004,
                "attacker": {"id": 444, "name": "WarHitter", "level": 48, "faction": {"id": 9, "name": "EnemyFac"}},
                "defender": {"id": 100001, "name": "TestPlayer", "level": 36},
                "result": "Hospitalized",
                "is_stealthed": False,
                "is_ranked_war": True,
                "modifiers": {"fair_fight": 2.05},
                "respect_gain": 9.8,
                "respect_loss": 2.4,
            }
            new_res = store2.get_new_incoming_attacks(
                [atk_new_rw_hosp, atk_old_in, atk_new_loss], my_user_id=100001
            )
            self.assertFalse(new_res["seeded"])
            self.assertEqual([a["id"] for a in new_res["new_attacks"]], [5003, 5004])

            # Wire through DiscordNotifier & check urgency + attack URL rendering
            sess = MagicMock()
            resp = MagicMock()
            resp.status_code = 204
            sess.post.return_value = resp
            dn = discord_notifier.DiscordNotifier(
                webhook_url="https://example.invalid/hook", user_id="123456", session=sess
            )

            with (
                patch("attack_intel.config.TORNSTATS_API_KEY", ""),
                patch("attack_intel.config.FFSCOUTER_API_KEY", ""),
            ):
                intel_loss = attack_intel.analyze_incoming_attack(atk_new_loss, self._sample_self_battlestats())
                intel_rw = attack_intel.analyze_incoming_attack(atk_new_rw_hosp, self._sample_self_battlestats())

            self.assertTrue(dn.send_incoming_attack_alert(atk_new_loss, intel_loss))
            payload_loss = sess.post.call_args_list[0].kwargs["json"]
            self.assertNotIn("content", payload_loss)  # Non-urgent for Lost
            self.assertIn("https://www.torn.com/loader.php?sid=attack&user2ID=333", payload_loss["embeds"][0]["description"])

            self.assertTrue(dn.send_incoming_attack_alert(atk_new_rw_hosp, intel_rw))
            payload_rw = sess.post.call_args_list[1].kwargs["json"]
            self.assertEqual(payload_rw["content"], "<@123456>")  # Urgent ping for Hospitalized / RW
            rw_desc = payload_rw["embeds"][0]["description"]
            self.assertIn("[RANKED WAR]", rw_desc)
            self.assertIn("Fair Fight Math:", rw_desc)
            self.assertIn("Retaliation Verdict:", rw_desc)
            self.assertIn("https://www.torn.com/loader.php?sid=attack&user2ID=444", rw_desc)

            # Persist 5004 -> next cycle sees zero new attacks
            store2.set_last_seen_incoming_attack_id(5004)
            store3 = local_state.LocalStateStore(Path(tmpdir) / "local_state.json")
            again = store3.get_new_incoming_attacks([atk_new_rw_hosp, atk_new_loss], my_user_id=100001)
            self.assertEqual(again["new_attacks"], [])

    def test_torn_client_bundles_attacks_with_fallback(self) -> None:
        sess = MagicMock()
        r_ok = MagicMock()
        r_ok.status_code = 200
        r_ok.json.return_value = {
            "profile": {"id": 100001, "name": "TestPlayer", "level": 36, "status": {"state": "Okay"}},
            "travel": {"destination": "Torn", "time_left": 0},
            "travelinventory": {"capacity": {"base": 13, "special": 0}, "inventory": [{"id": i, "item": None} for i in range(13)]},
            "attacks": [{"id": 999, "defender": {"id": 100001}}],
            "battlestats": self._sample_self_battlestats(),
            "bars": {},
            "cooldowns": {},
            "money": {},
        }
        r_oc = MagicMock()
        r_oc.status_code = 200
        r_oc.json.return_value = {"organizedCrime": None}
        sess.get.side_effect = [r_ok, r_oc]
        tc = torn_client.TornClient(api_key="dummy_key", session=sess)
        prof = tc.fetch_account_profile(include_faction=False)
        self.assertIn("attacks", sess.get.call_args_list[0].kwargs["params"]["selections"])
        self.assertEqual(len(prof["attacks"]), 1)
        self.assertEqual(prof["attacks"][0]["id"], 999)

        # Decoupled retry: error mentioning 'attacks' drops ONLY 'attacks' and keeps 'travelinventory'
        sess_fb = MagicMock()
        r_err_atk = MagicMock()
        r_err_atk.status_code = 200
        r_err_atk.json.return_value = {"error": {"code": 2, "error": "Invalid selection attacks"}}
        r_ok_ti = MagicMock()
        r_ok_ti.status_code = 200
        r_ok_ti.json.return_value = {
            "profile": {"id": 100001, "name": "TestPlayer", "level": 36, "status": {"state": "Okay"}},
            "travel": {"destination": "Torn", "time_left": 0},
            "travelinventory": {"capacity": {"base": 19, "special": 0}, "inventory": [{"id": i, "item": None} for i in range(19)]},
            "battlestats": self._sample_self_battlestats(),
            "bars": {},
            "cooldowns": {},
            "money": {},
        }
        r_oc2 = MagicMock()
        r_oc2.status_code = 200
        r_oc2.json.return_value = {"organizedCrime": None}
        sess_fb.get.side_effect = [r_err_atk, r_ok_ti, r_oc2]
        tc_fb = torn_client.TornClient(api_key="dummy_key", session=sess_fb)
        prof_fb = tc_fb.fetch_account_profile(include_faction=False)
        retry_sel = sess_fb.get.call_args_list[1].kwargs["params"]["selections"]
        self.assertNotIn("attacks", retry_sel)
        self.assertIn("travelinventory", retry_sel)
        self.assertEqual(prof_fb["travel_capacity"], 19)


if __name__ == "__main__":
    unittest.main()
