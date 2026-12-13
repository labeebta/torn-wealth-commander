"""Lightweight local state store for Empty Blood Bag (731) inventory tracking."""

from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import attack_intel
import config
import liquidation_advisor


class LocalStateStore:
    """Persists Empty Blood Bag count and detects blood draws across polling cycles."""

    def __init__(self, path: Path = config.LOCAL_STATE_PATH) -> None:
        self.path = path

    def _default_state(self) -> dict[str, Any]:
        return {
            "empty_blood_bags": None,
            "empty_blood_bags_source": None,
            "empty_blood_bags_updated_at": None,
            "auto_decrements": 0,
            "last_observation": None,
            "last_display_check_ts": None,
            "last_daily_display_liquidation_date": None,
            "last_weekly_report_ts": None,
            "weekly_wealth_history": [],
            "last_seen_incoming_attack_id": None,
            "notified_ranked_wars": {},
            "excess_blood_bags_alert_state": None,
        }

    def load(self) -> dict[str, Any]:
        """Load state from disk, returning defaults if missing or unreadable."""
        if not self.path.exists():
            return self._default_state()
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if not isinstance(data, dict):
                return self._default_state()
        except (OSError, ValueError) as exc:
            print(
                f"[LOCAL_STATE] Failed to load {self.path} ({exc}); resetting to default state.",
                file=sys.stderr,
                flush=True,
            )
            return self._default_state()

        state = self._default_state()
        state.update(data)
        return state

    def save(self, state: dict[str, Any]) -> None:
        """Atomically persist state JSON to disk."""
        tmp_path = self.path.with_suffix(".json.tmp")
        with open(tmp_path, "w", encoding="utf-8") as fh:
            json.dump(state, fh, indent=2)
        os.replace(tmp_path, self.path)

    def set_empty_blood_bags(self, count: int) -> dict[str, Any]:
        """Manually set the tracked Empty Blood Bag (731) count."""
        if count < 0:
            raise ValueError("Empty Blood Bag count cannot be negative.")
        state = self.load()
        state["empty_blood_bags"] = int(count)
        state["empty_blood_bags_source"] = "manual"
        state["empty_blood_bags_updated_at"] = datetime.now(timezone.utc).isoformat()
        self.save(state)
        return state

    def sync_empty_blood_bags_from_api(self, count: int) -> dict[str, Any]:
        """Sync Empty Blood Bag (731) count directly from /v2/user/inventory?cat=Medical."""
        state = self.load()
        clean_count = max(0, int(count))
        state["empty_blood_bags"] = clean_count
        state["empty_blood_bags_source"] = "api"
        state["empty_blood_bags_updated_at"] = datetime.now(timezone.utc).isoformat()
        self.save(state)
        return {
            "empty_blood_bags": clean_count,
            "empty_blood_bags_source": "api",
            "empty_blood_bags_updated_at": state["empty_blood_bags_updated_at"],
            "draw_detected": False,
            "low_stock": clean_count < config.EMPTY_BLOOD_BAG_LOW_THRESHOLD,
            "auto_decrements": int(state.get("auto_decrements") or 0),
        }

    def get_last_display_check_ts(self) -> float | None:
        """Return persisted Unix epoch timestamp of the last Display Case check."""
        val = self.load().get("last_display_check_ts")
        return float(val) if val is not None else None

    def set_last_display_check_ts(self, ts: float | None = None) -> float:
        """Persist Unix epoch timestamp of the latest Display Case check."""
        stamp = float(time.time() if ts is None else ts)
        state = self.load()
        state["last_display_check_ts"] = stamp
        self.save(state)
        return stamp

    def should_run_display_check(
        self,
        now_ts: float | None = None,
        interval_seconds: int = config.DISPLAY_POLL_SECONDS,
    ) -> bool:
        """Return True if 24 hours have elapsed since the last Display Case check."""
        last_ts = self.get_last_display_check_ts()
        if last_ts is None:
            return True
        current = float(time.time() if now_ts is None else now_ts)
        return (current - last_ts) >= interval_seconds

    def get_last_daily_display_date(self) -> str | None:
        """Return persisted local YYYY-MM-DD date string of the last 7:00 AM daily check."""
        val = self.load().get("last_daily_display_liquidation_date")
        if val is None:
            return None
        clean = str(val).strip()
        return clean or None

    def mark_daily_display_ran(self, date_str: str | None = None, ts: float | None = None) -> str:
        """Persist local YYYY-MM-DD run date (and legacy timestamp) atomically to disk."""
        target_date = (
            str(date_str).strip()
            if date_str is not None
            else datetime.now().strftime("%Y-%m-%d")
        )
        stamp = float(time.time() if ts is None else ts)
        state = self.load()
        state["last_daily_display_liquidation_date"] = target_date
        state["last_display_check_ts"] = stamp
        self.save(state)
        return target_date

    def should_run_daily_display_check(
        self,
        now_dt: datetime | None = None,
        target_hour: int = config.DAILY_DISPLAY_LIQUIDATION_HOUR,
        target_minute: int = config.DAILY_DISPLAY_LIQUIDATION_MINUTE,
    ) -> bool:
        """Return True once per local calendar day at or after target_hour:target_minute."""
        current_dt = datetime.now() if now_dt is None else now_dt
        if (current_dt.hour, current_dt.minute) < (target_hour, target_minute):
            return False
        return self.get_last_daily_display_date() != current_dt.strftime("%Y-%m-%d")

    def get_last_weekly_report_ts(self) -> float | None:
        """Return persisted Unix epoch timestamp of the last weekly wealth report."""
        val = self.load().get("last_weekly_report_ts")
        return float(val) if val is not None else None

    def should_run_weekly_report(
        self,
        now_ts: float | None = None,
        interval_seconds: int = config.WEEKLY_REPORT_SECONDS,
    ) -> bool:
        """Return True if 7 days have elapsed since the last Weekly Wealth Report."""
        last_ts = self.get_last_weekly_report_ts()
        if last_ts is None:
            return True
        current = float(time.time() if now_ts is None else now_ts)
        return (current - last_ts) >= interval_seconds

    def build_weekly_wealth_report(
        self,
        profile: dict[str, Any],
        now_ts: float | None = None,
        persist: bool = True,
        stocks_value: int | None = None,
    ) -> dict[str, Any]:
        """Compute weekly delta, weekly velocity, and projected $2B City Bank ETA."""
        current_ts = float(time.time() if now_ts is None else now_ts)
        state = self.load()
        raw_history: list[dict[str, Any]] = list(state.get("weekly_wealth_history") or [])
        # Filter to current schema entries (must include faction_vault & stocks_value) to avoid baseline jumps
        history: list[dict[str, Any]] = [
            entry
            for entry in raw_history
            if isinstance(entry, dict) and "faction_vault" in entry and "stocks_value" in entry
        ]

        money = profile.get("money") or {}
        bank_amt = int((money.get("city_bank") or {}).get("amount") or 0)
        wallet = int(money.get("wallet") or 0)
        raw_fv = money.get("faction_vault")
        if raw_fv is None:
            fac_obj = money.get("faction")
            raw_fv = fac_obj.get("money") if isinstance(fac_obj, dict) else 0
        faction_vault = max(0, int(raw_fv or 0))
        if stocks_value is not None:
            stocks_amt = max(0, int(stocks_value))
        else:
            raw_sv = money.get("stocks_value")
            if raw_sv is None:
                raw_sv = (profile.get("stocks_summary") or {}).get("total_value")
            stocks_amt = max(0, int(raw_sv or 0))
        total_tracked_cash = bank_amt + faction_vault + stocks_amt + wallet
        networth_total = int((profile.get("networth") or {}).get("total") or total_tracked_cash)

        remaining_to_2b = max(0, config.CITY_BANK_GOAL - bank_amt)
        progress_pct = round(min(100.0, (bank_amt / config.CITY_BANK_GOAL) * 100.0), 2)

        if not history:
            has_baseline = False
            weekly_bank_gain = None
            weekly_cash_gain = None
            avg_weekly_velocity = None
            weeks_remaining = None
            eta_date = "Collecting baseline — first ETA next week"
        else:
            has_baseline = True
            prev = history[-1]
            first = history[0]
            weekly_bank_gain = bank_amt - int(prev.get("city_bank") or 0)
            weekly_cash_gain = total_tracked_cash - int(prev.get("total_tracked_cash") or 0)

            weeks_elapsed = max(1.0 / 7.0, (current_ts - float(first.get("timestamp") or current_ts)) / 604_800.0)
            bank_total_gain = bank_amt - int(first.get("city_bank") or 0)
            cash_total_gain = total_tracked_cash - int(first.get("total_tracked_cash") or 0)

            if cash_total_gain > 0:
                avg_weekly_velocity = round(cash_total_gain / weeks_elapsed, 2)
            elif bank_total_gain > 0:
                avg_weekly_velocity = round(bank_total_gain / weeks_elapsed, 2)
            else:
                avg_weekly_velocity = 0.0

            if remaining_to_2b == 0:
                weeks_remaining = 0.0
                eta_date = "GOAL REACHED ($2,000,000,000+)"
            elif avg_weekly_velocity > 0:
                weeks_remaining = round(remaining_to_2b / avg_weekly_velocity, 1)
                eta_ts = current_ts + (weeks_remaining * 604_800.0)
                eta_date = datetime.fromtimestamp(eta_ts, tz=timezone.utc).strftime("%Y-%m-%d")
            else:
                weeks_remaining = None
                eta_date = "No positive weekly gain yet"

        snapshot_entry = {
            "timestamp": int(current_ts),
            "captured_at_utc": datetime.fromtimestamp(current_ts, tz=timezone.utc).isoformat(),
            "wallet": wallet,
            "faction_vault": faction_vault,
            "stocks_value": stocks_amt,
            "city_bank": bank_amt,
            "total_tracked_cash": total_tracked_cash,
            "networth_total": networth_total,
        }

        if persist:
            history.append(snapshot_entry)
            state["weekly_wealth_history"] = history[-52:]
            state["last_weekly_report_ts"] = current_ts
            self.save(state)

        return {
            "ok": True,
            "has_baseline": has_baseline,
            "captured_at_utc": snapshot_entry["captured_at_utc"],
            "wallet": wallet,
            "faction_vault": faction_vault,
            "stocks_value": stocks_amt,
            "city_bank": bank_amt,
            "city_bank_goal": config.CITY_BANK_GOAL,
            "progress_pct": progress_pct,
            "remaining_to_2b": remaining_to_2b,
            "total_tracked_cash": total_tracked_cash,
            "networth_total": networth_total,
            "weekly_bank_gain": weekly_bank_gain,
            "weekly_cash_gain": weekly_cash_gain,
            "avg_weekly_velocity": avg_weekly_velocity,
            "weeks_remaining": weeks_remaining,
            "eta_date": eta_date,
            "history_points": len(history),
        }

    def record_observation_and_detect_draw(self, profile: dict[str, Any]) -> dict[str, Any]:
        """Detect a blood draw (~1h med cooldown jump + ~30% life drop in Torn) and decrement bag count."""
        state = self.load()

        curr_ts = int(profile.get("fetched_at") or time.time())
        curr_in_torn = bool((profile.get("travel") or {}).get("is_in_torn"))
        curr_med = int((profile.get("cooldowns") or {}).get("medical") or 0)
        life_bar = (profile.get("bars") or {}).get("life") or {}
        curr_life_curr = int(life_bar.get("current") or 0)
        curr_life_max = int(life_bar.get("maximum") or 0)

        draw_detected = False
        prev = state.get("last_observation")
        if isinstance(prev, dict) and curr_in_torn and prev.get("is_in_torn"):
            prev_ts = int(prev.get("timestamp") or curr_ts)
            prev_med = int(prev.get("medical") or 0)
            prev_life_curr = int(prev.get("life_current") or 0)

            dt = max(0, curr_ts - prev_ts)
            raw_med_jump = curr_med - prev_med
            if prev_med == 0:
                med_jumped_1h = 3000 <= curr_med <= 3600
            else:
                med_jumped_1h = (3000 <= raw_med_jump <= 3600) or (
                    raw_med_jump >= 2400 and 3000 <= (raw_med_jump + dt) <= 3660
                )

            life_drop_pct = (
                (prev_life_curr - curr_life_curr) / curr_life_max
                if curr_life_max > 0
                else 0.0
            )
            life_dropped_30pct = 0.20 <= life_drop_pct <= 0.40

            if med_jumped_1h and life_dropped_30pct:
                draw_detected = True
                if state.get("empty_blood_bags") is not None and int(state["empty_blood_bags"]) > 0:
                    state["empty_blood_bags"] = int(state["empty_blood_bags"]) - 1
                    state["empty_blood_bags_updated_at"] = datetime.now(timezone.utc).isoformat()
                    state["auto_decrements"] = int(state.get("auto_decrements") or 0) + 1

        state["last_observation"] = {
            "timestamp": curr_ts,
            "is_in_torn": curr_in_torn,
            "medical": curr_med,
            "life_current": curr_life_curr,
            "life_maximum": curr_life_max,
        }
        self.save(state)

        bag_count = state.get("empty_blood_bags")
        return {
            "empty_blood_bags": bag_count,
            "empty_blood_bags_updated_at": state.get("empty_blood_bags_updated_at"),
            "draw_detected": draw_detected,
            "low_stock": bool(bag_count is not None and int(bag_count) < config.EMPTY_BLOOD_BAG_LOW_THRESHOLD),
            "auto_decrements": int(state.get("auto_decrements") or 0),
        }

    def get_last_seen_incoming_attack_id(self) -> int | None:
        """Return persisted numeric ID of the most recently processed incoming attack."""
        val = self.load().get("last_seen_incoming_attack_id")
        return int(val) if val is not None else None

    def set_last_seen_incoming_attack_id(self, attack_id: int) -> int:
        """Atomically persist the latest processed incoming attack ID."""
        clean_id = int(attack_id)
        state = self.load()
        state["last_seen_incoming_attack_id"] = clean_id
        self.save(state)
        return clean_id

    def get_new_incoming_attacks(
        self,
        attacks: list[dict[str, Any]] | None,
        my_user_id: int | None,
        persist_seed: bool = True,
    ) -> dict[str, Any]:
        """Return new incoming attacks (oldest-to-newest), seeding first launch without historical spam."""
        incoming = attack_intel.extract_incoming_attacks(attacks, my_user_id)
        latest_incoming = incoming[-1] if incoming else None
        last_seen = self.get_last_seen_incoming_attack_id()
        if last_seen is None:
            seed_id = int(latest_incoming["id"]) if latest_incoming is not None else 0
            if persist_seed:
                self.set_last_seen_incoming_attack_id(seed_id)
            return {
                "seeded": True,
                "new_attacks": [],
                "latest_incoming": latest_incoming,
                "last_seen_id": seed_id,
            }

        new_attacks = [atk for atk in incoming if int(atk["id"]) > last_seen]
        return {
            "seeded": False,
            "new_attacks": new_attacks,
            "latest_incoming": latest_incoming,
            "last_seen_id": last_seen,
        }

    def get_notified_rw_milestones(self, rw_id: int | str) -> list[str]:
        """Return persisted Ranked War milestones already sent for rw_id."""
        state = self.load()
        raw_map = state.get("notified_ranked_wars")
        if not isinstance(raw_map, dict):
            return []
        entries = raw_map.get(str(rw_id))
        if not isinstance(entries, list):
            return []
        return [str(m) for m in entries]

    def mark_rw_milestone_notified(self, rw_id: int | str, milestone: str) -> list[str]:
        """Persist a notified Ranked War milestone ('matched', '24h', '1h', 'started') per rw_id."""
        state = self.load()
        raw_map = state.get("notified_ranked_wars")
        rw_map: dict[str, list[str]] = dict(raw_map) if isinstance(raw_map, dict) else {}
        key = str(rw_id)
        existing = [str(m) for m in (rw_map.get(key) or []) if m is not None]
        clean_milestone = str(milestone)
        if clean_milestone not in existing:
            existing.append(clean_milestone)
        rw_map[key] = existing
        # Keep only the 50 most recent war IDs to prevent unbounded growth
        if len(rw_map) > 50:
            trimmed_keys = list(rw_map.keys())[-50:]
            rw_map = {k: rw_map[k] for k in trimmed_keys}
        state["notified_ranked_wars"] = rw_map
        self.save(state)
        return existing

    def get_excess_blood_bags_alert_state(self) -> dict[str, Any] | None:
        """Return persisted stateful deduplication record for excess filled blood bag alerts."""
        val = self.load().get("excess_blood_bags_alert_state")
        return dict(val) if isinstance(val, dict) else None

    def mark_excess_blood_bags_alerted(
        self,
        report: dict[str, Any],
        now_ts: float | None = None,
    ) -> dict[str, Any]:
        """Persist the latest notified excess filled blood bag snapshot and timestamp."""
        stamp = float(time.time() if now_ts is None else now_ts)
        record = {
            "total_sellable_qty": int(report.get("total_sellable_qty") or 0),
            "non_matching_item_ids": sorted(
                int(x) for x in (report.get("non_matching_item_ids") or [])
            ),
            "sellable_by_id": {
                str(k): int(v) for k, v in (report.get("sellable_by_id") or {}).items()
            },
            "last_alerted_ts": stamp,
            "alerted_at_utc": datetime.fromtimestamp(stamp, tz=timezone.utc).isoformat(),
        }
        state = self.load()
        state["excess_blood_bags_alert_state"] = record
        self.save(state)
        return record

    def clear_excess_blood_bags_alert_state(self) -> None:
        """Reset excess filled blood bag alert state once stock returns within reserve limits."""
        state = self.load()
        if state.get("excess_blood_bags_alert_state") is not None:
            state["excess_blood_bags_alert_state"] = None
            self.save(state)

    def should_alert_excess_blood_bags(
        self,
        report: dict[str, Any] | None,
        *,
        now_ts: float | None = None,
        cooldown_seconds: int = config.EXCESS_BLOOD_BAG_HOURLY_COOLDOWN_SECONDS,
        min_own_excess: int | None = None,
    ) -> tuple[bool, str]:
        """Decide whether qualifying excess filled blood bags should trigger an hourly Discord alert."""
        if not isinstance(report, dict) or not report.get("has_excess"):
            self.clear_excess_blood_bags_alert_state()
            return False, "no_excess"

        curr_total = int(report.get("total_sellable_qty") or 0)
        if curr_total <= 0:
            self.clear_excess_blood_bags_alert_state()
            return False, "no_excess"

        hourly = liquidation_advisor.filter_hourly_excess_blood_bags(
            report,
            min_own_excess=min_own_excess,
        )
        if not hourly.get("has_excess"):
            return False, "below_hourly_threshold"

        prev = self.get_excess_blood_bags_alert_state()
        if not prev:
            return True, "hourly_excess"

        last_ts_val = prev.get("last_alerted_ts")
        last_ts: float | None = None
        if isinstance(last_ts_val, (int, float)):
            last_ts = float(last_ts_val)
        elif prev.get("alerted_at_utc"):
            try:
                last_ts = datetime.fromisoformat(str(prev["alerted_at_utc"])).timestamp()
            except ValueError:
                last_ts = None

        if last_ts is None:
            return True, "hourly_excess"

        current_ts = float(time.time() if now_ts is None else now_ts)
        if (current_ts - last_ts) >= max(0, int(cooldown_seconds)):
            return True, "hourly_excess"

        return False, "hourly_throttled"
