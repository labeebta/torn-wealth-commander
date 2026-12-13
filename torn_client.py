"""Torn API v2 client with sliding-window rate limiting, 30s market cache, OC parsing, and snapshot export."""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests

import config


class TornAPIError(RuntimeError):
    """Raised when the Torn API returns an error payload or fails after retries."""


class RateLimiter:
    """Sliding-window rate limiter staying safely under Torn's API rate cap."""

    def __init__(
        self,
        max_requests: int = config.TORN_MAX_REQ_PER_MIN,
        window_seconds: float = 60.0,
        stop_event: threading.Event | None = None,
    ) -> None:
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self.stop_event = stop_event
        self._timestamps: deque[float] = deque()

    def _prune(self, now: float) -> None:
        cutoff = now - self.window_seconds
        while self._timestamps and self._timestamps[0] <= cutoff:
            self._timestamps.popleft()

    def acquire(self, stop_event: threading.Event | None = None) -> None:
        """Block only when the sliding window is full, then record a request slot."""
        ev = stop_event or self.stop_event
        while True:
            if ev is not None and ev.is_set():
                raise KeyboardInterrupt("Shutdown requested while waiting for API rate limit.")
            now = time.monotonic()
            self._prune(now)
            if len(self._timestamps) < self.max_requests:
                self._timestamps.append(now)
                return
            sleep_for = (self._timestamps[0] + self.window_seconds) - now + 0.05
            if sleep_for > 0:
                if ev is not None:
                    if ev.wait(timeout=sleep_for):
                        raise KeyboardInterrupt("Shutdown requested while waiting for API rate limit.")
                else:
                    time.sleep(sleep_for)

    def requests_in_window(self) -> int:
        """Return the number of active requests inside the current sliding window."""
        self._prune(time.monotonic())
        return len(self._timestamps)


def _compute_max_medical_cooldown(perks: dict[str, Any] | None) -> int:
    """Compute maximum medical cooldown seconds from base 6h plus faction/perk bonuses."""
    total_seconds = config.BASE_MAX_MEDICAL_COOLDOWN_SECONDS
    if not isinstance(perks, dict):
        return total_seconds
    pattern = re.compile(r"\+\s*(\d+)\s*hours?\s+maximum\s+medical\s+cooldown", re.IGNORECASE)
    for category_perks in perks.values():
        if not isinstance(category_perks, list):
            continue
        for entry in category_perks:
            match = pattern.search(str(entry))
            if match:
                total_seconds += int(match.group(1)) * 3600
    return total_seconds


_TRAVEL_PERK_PATTERN = re.compile(
    r"\+\s*(\d+)\s*travel\s+(?:item(?:\s+capacity|s)?|capacity)", re.IGNORECASE
)


def _compute_travel_capacity(perks: dict[str, Any] | None) -> int | None:
    """Compute travel item capacity from base 5 plus any parsed '+ N travel item(s)/capacity' perks."""
    if not isinstance(perks, dict) or not perks:
        return None
    bonus = 0
    matched = False
    for category_perks in perks.values():
        if not isinstance(category_perks, list):
            continue
        for entry in category_perks:
            match = _TRAVEL_PERK_PATTERN.search(str(entry))
            if match:
                bonus += int(match.group(1))
                matched = True
    return (5 + bonus) if matched else None


def _merged_perk_list(raw: dict[str, Any], v2_key: str, *v1_keys: str) -> list[Any]:
    """Merge v2 perks.<cat> and optional v1 *_perks lists safely without duplicates."""
    merged: list[Any] = []
    perks_v2 = raw.get("perks")
    if isinstance(perks_v2, dict) and isinstance(perks_v2.get(v2_key), list):
        merged.extend(perks_v2[v2_key])
    for k in v1_keys:
        v1_list = raw.get(k)
        if isinstance(v1_list, list):
            for entry in v1_list:
                if entry not in merged:
                    merged.append(entry)
    return merged


def _has_wlt_stock_perk(stock_perks: Any) -> bool:
    """Return True if stock perks include Wind Lines Travel / Private Jet (-50% travel time)."""
    if not isinstance(stock_perks, list):
        return False
    for entry in stock_perks:
        text = str(entry).lower()
        if "private jet" in text or "50% travel time" in text or "(wlt)" in text:
            return True
    return False


def _has_airstrip_property_perk(property_perks: Any) -> bool:
    """Return True if property perks include an active Airstrip (-30% travel time with pilot)."""
    if not isinstance(property_perks, list):
        return False
    for entry in property_perks:
        text = str(entry).lower()
        if "airstrip" in text or "30% travel time" in text:
            return True
    return False


def detect_travel_method(
    raw_user_data: dict[str, Any] | None,
    mode: str | None = None,
) -> str:
    """Resolve 'standard', 'airstrip', 'wlt', or 'business' from explicit override or Torn perks."""
    effective_mode = str(config.TRAVEL_METHOD if mode is None else mode).strip().lower() or "auto"
    if effective_mode in ("standard", "airstrip", "wlt", "business"):
        return effective_mode
    if effective_mode in ("business class", "bct"):
        return "business"

    raw = raw_user_data if isinstance(raw_user_data, dict) else {}
    stock_perks = _merged_perk_list(raw, "stock", "stock_perks")
    if _has_wlt_stock_perk(stock_perks):
        return "wlt"

    prop_perks = _merged_perk_list(raw, "property", "property_perks")
    if _has_airstrip_property_perk(prop_perks):
        return "airstrip"

    return "standard"


def extract_travel_capacity(raw_user_data: dict[str, Any] | None) -> int:
    """Resolve live available travel carry capacity from travelinventory (primary) or perks (fallback)."""
    if not isinstance(raw_user_data, dict):
        return config.TRAVEL_CAPACITY

    ti = raw_user_data.get("travelinventory")
    if isinstance(ti, dict):
        avail = ti.get("available")
        if isinstance(avail, (int, float)) and int(avail) > 0:
            return int(avail)

        cap_obj = ti.get("capacity")
        total_cap = 0
        if isinstance(cap_obj, dict):
            if cap_obj.get("total") is not None:
                total_cap = int(cap_obj["total"])
            else:
                total_cap = int(cap_obj.get("base") or 0) + int(cap_obj.get("special") or 0)
        elif isinstance(cap_obj, (int, float)):
            total_cap = int(cap_obj)

        inv_slots = ti.get("inventory")
        if isinstance(inv_slots, list):
            if total_cap <= 0:
                total_cap = len(inv_slots)
            occupied = sum(
                1 for slot in inv_slots if isinstance(slot, dict) and slot.get("item") is not None
            )
        else:
            occupied = int(ti.get("used") or 0)

        if total_cap > 0:
            travel_obj = raw_user_data.get("travel") or {}
            dest_lower = str(travel_obj.get("destination") or "").strip().lower()
            time_left = int(travel_obj.get("time_left") or 0)
            is_inbound = dest_lower == "torn" and time_left > 0
            if is_inbound or occupied >= total_cap:
                return total_cap
            return max(1, total_cap - occupied)

    # Fallback: merge perks (v2 dict + optional v1 *_perks lists)
    merged_perks: dict[str, list[Any]] = {}
    perks_v2 = raw_user_data.get("perks")
    if isinstance(perks_v2, dict):
        for k, v in perks_v2.items():
            if isinstance(v, list):
                merged_perks[str(k)] = list(v)
    for v1_key, cat_key in (
        ("faction_perks", "faction"),
        ("property_perks", "property"),
        ("item_perks", "item"),
        ("enhancer_perks", "enhancer"),
        ("job_perks", "job"),
        ("book_perks", "book"),
    ):
        v1_list = raw_user_data.get(v1_key)
        if isinstance(v1_list, list) and v1_list:
            existing = merged_perks.setdefault(cat_key, [])
            for item in v1_list:
                if item not in existing:
                    existing.append(item)

    perk_cap = _compute_travel_capacity(merged_perks)
    if perk_cap is not None:
        prop_perks = merged_perks.get("property") or []
        has_prop_bonus = any(_TRAVEL_PERK_PATTERN.search(str(p)) for p in prop_perks)
        if not has_prop_bonus and _has_airstrip_property_perk(prop_perks):
            perk_cap += 5  # Airstrip adds +5 carry slots when not already reported under property perks
        return max(1, perk_cap)

    return config.TRAVEL_CAPACITY


def _extract_bank_interest_merits(perks: dict[str, Any] | None) -> int:
    """Parse bank interest merit count (5% per merit, max 10) from profile.perks.merit."""
    if not isinstance(perks, dict):
        return config.BANK_INTEREST_MERITS
    merit_perks = perks.get("merit")
    if isinstance(merit_perks, list):
        pattern = re.compile(r"\+\s*(\d+)%\s*bank\s*interest", re.IGNORECASE)
        for entry in merit_perks:
            match = pattern.search(str(entry))
            if match:
                return min(10, max(0, int(match.group(1)) // 5))
    return config.BANK_INTEREST_MERITS


OC_COUNTDOWN_STATUSES: frozenset[str] = frozenset({"planning", "in progress", "ready"})
OC_NON_COUNTDOWN_STATUSES: frozenset[str] = frozenset(
    {"", "none", "recruiting", "completed", "successful", "failed", "failure", "expired"}
)


def is_oc_countdown_active(oc: dict[str, Any] | None) -> bool:
    """Return True only when OC is actively counting down to execution (Planning/In Progress/Ready)."""
    if not isinstance(oc, dict) or not oc:
        return False
    if oc.get("executed_at") is not None:
        return False

    raw_status = oc.get("status")
    if raw_status is not None:
        status_norm = str(raw_status).strip().lower()
        if status_norm in OC_NON_COUNTDOWN_STATUSES:
            return False
        if status_norm in OC_COUNTDOWN_STATUSES:
            if "is_countdown_active" in oc:
                return bool(oc.get("is_countdown_active"))
            if "is_planning" in oc:
                return bool(oc.get("is_planning"))
            return bool(oc.get("active", True))
        return False

    if "is_countdown_active" in oc:
        return bool(oc.get("is_countdown_active"))
    if "is_planning" in oc:
        return bool(oc.get("is_planning"))
    return bool(oc.get("active"))


def parse_organized_crime(raw: dict[str, Any], now: float | None = None) -> dict[str, Any]:
    """Parse Torn API v2 /v2/user/organizedcrime response into normalized countdown & alert flags."""
    current_ts = time.time() if now is None else now
    oc = raw.get("organizedCrime") if isinstance(raw, dict) else None
    if oc is None and isinstance(raw, dict):
        oc = raw.get("organizedcrime")

    if not isinstance(oc, dict) or not oc:
        return {
            "ok": True,
            "active": False,
            "is_planning": False,
            "is_countdown_active": False,
            "is_recruiting": False,
            "id": None,
            "name": None,
            "difficulty": None,
            "status": None,
            "ready_at": None,
            "executed_at": None,
            "expired_at": None,
            "time_left": None,
            "is_no_fly_window": False,
            "is_imminent": False,
            "suppress_overseas_alerts": False,
            "error": None,
        }

    executed_at = oc.get("executed_at")
    status_clean = str(oc.get("status") or "").strip()
    status_norm = status_clean.lower()
    is_recruiting = executed_at is None and status_norm == "recruiting"
    is_planning = executed_at is None and status_norm in OC_COUNTDOWN_STATUSES
    is_countdown_active = is_planning
    active = is_countdown_active
    ready_at = oc.get("ready_at")
    time_left = (
        max(0, int(int(ready_at) - current_ts))
        if (is_countdown_active and ready_at is not None)
        else None
    )

    return {
        "ok": True,
        "active": active,
        "is_planning": is_planning,
        "is_countdown_active": is_countdown_active,
        "is_recruiting": is_recruiting,
        "id": oc.get("id"),
        "name": oc.get("name"),
        "difficulty": oc.get("difficulty"),
        "status": status_clean or None,
        "ready_at": ready_at,
        "executed_at": executed_at,
        "expired_at": oc.get("expired_at"),
        "time_left": time_left,
        "is_no_fly_window": bool(
            is_countdown_active and time_left is not None and time_left <= config.OC_NO_FLY_WARNING_SECONDS
        ),
        "is_imminent": bool(
            is_countdown_active and time_left is not None and time_left <= config.OC_IMMINENT_WARNING_SECONDS
        ),
        "suppress_overseas_alerts": bool(
            is_countdown_active and time_left is not None and time_left <= config.OC_SUPPRESS_OVERSEAS_SECONDS
        ),
        "error": None,
    }


def _extract_rw_opponent_name(factions: Any, my_faction_id: int | None = None) -> str:
    """Extract the opposing faction's name from a /v2/faction/rankedwars factions list or dict."""
    entries: list[dict[str, Any]] = []
    if isinstance(factions, list):
        entries = [f for f in factions if isinstance(f, dict)]
    elif isinstance(factions, dict):
        for fid, fobj in factions.items():
            if isinstance(fobj, dict):
                entry = dict(fobj)
                if "id" not in entry:
                    try:
                        entry["id"] = int(fid)
                    except (TypeError, ValueError):
                        pass
                entries.append(entry)

    if my_faction_id is not None:
        try:
            my_fid = int(my_faction_id)
        except (TypeError, ValueError):
            my_fid = None
        if my_fid is not None:
            for entry in entries:
                try:
                    eid = int(entry.get("id")) if entry.get("id") is not None else None
                except (TypeError, ValueError):
                    eid = None
                if eid is not None and eid != my_fid and entry.get("name"):
                    return str(entry["name"])

    named = [str(e["name"]) for e in entries if e.get("name")]
    if len(named) >= 2:
        return named[1]
    if named:
        return named[0]
    return "Opponent"


def parse_ranked_wars(
    raw: dict[str, Any],
    now: float | None = None,
    no_fly_hours: int = config.RW_NO_FLY_HOURS,
    my_faction_id: int | None = None,
) -> dict[str, Any]:
    """Parse /v2/faction/rankedwars into active/upcoming state and 6h long-haul flight suppression."""
    current_ts = time.time() if now is None else now
    wars = raw.get("rankedwars") if isinstance(raw, dict) else None
    if not isinstance(wars, list):
        wars = []

    unfinished: list[dict[str, Any]] = []
    for war in wars:
        if not isinstance(war, dict):
            continue
        winner = war.get("winner")
        end_ts = war.get("end")
        if winner in (None, 0, "") and (end_ts in (None, 0, "") or int(end_ts) > current_ts):
            unfinished.append(war)

    if not unfinished:
        return {
            "ok": True,
            "state": "none",
            "war_id": None,
            "rw_id": None,
            "rw_opponent_name": None,
            "rw_start_ts": None,
            "rw_is_upcoming": False,
            "rw_is_active": False,
            "rw_time_left_seconds": None,
            "start": None,
            "end": None,
            "starts_in": None,
            "target": None,
            "factions": [],
            "suppress_long_haul": False,
            "error": None,
        }

    unfinished.sort(key=lambda w: int(w.get("start") or 0))
    war = unfinished[0]
    start_ts = int(war.get("start") or 0)
    end_ts = war.get("end")
    factions_raw = war.get("factions") or []
    rw_id = war.get("id")
    rw_opponent_name = _extract_rw_opponent_name(factions_raw, my_faction_id=my_faction_id)

    if start_ts <= current_ts:
        state = "active"
        starts_in = 0
        suppress_long_haul = True
        rw_is_active = True
        rw_is_upcoming = False
    else:
        starts_in = max(0, int(start_ts - current_ts))
        rw_is_active = False
        rw_is_upcoming = True
        if starts_in <= no_fly_hours * 3600:
            state = "upcoming"
            suppress_long_haul = True
        else:
            state = "scheduled"
            suppress_long_haul = False

    return {
        "ok": True,
        "state": state,
        "war_id": rw_id,
        "rw_id": rw_id,
        "rw_opponent_name": rw_opponent_name,
        "rw_start_ts": start_ts,
        "rw_is_upcoming": rw_is_upcoming,
        "rw_is_active": rw_is_active,
        "rw_time_left_seconds": starts_in,
        "start": start_ts,
        "end": end_ts,
        "starts_in": starts_in,
        "target": war.get("target"),
        "factions": factions_raw,
        "suppress_long_haul": suppress_long_haul,
        "error": None,
    }


def _refresh_cached_ranked_war(cached: dict[str, Any], now: float) -> dict[str, Any]:
    """Return a copy of cached ranked war state with countdown/active flags updated to `now`."""
    rw_cached = dict(cached)
    if rw_cached.get("start") and rw_cached.get("state") in ("upcoming", "scheduled"):
        start_ts = int(rw_cached["start"])
        if start_ts <= now:
            rw_cached["state"] = "active"
            rw_cached["starts_in"] = 0
            rw_cached["rw_time_left_seconds"] = 0
            rw_cached["rw_is_active"] = True
            rw_cached["rw_is_upcoming"] = False
            rw_cached["suppress_long_haul"] = True
        else:
            starts_in = max(0, int(start_ts - now))
            rw_cached["starts_in"] = starts_in
            rw_cached["rw_time_left_seconds"] = starts_in
            rw_cached["rw_is_active"] = False
            rw_cached["rw_is_upcoming"] = True
            rw_cached["state"] = (
                "upcoming" if starts_in <= config.RW_NO_FLY_HOURS * 3600 else "scheduled"
            )
            rw_cached["suppress_long_haul"] = rw_cached["state"] == "upcoming"
    return rw_cached


def _parse_override_mode(raw_mode: str | None) -> bool | None:
    """Return True/False when explicitly forced, or None when set to 'auto'."""
    if raw_mode is None:
        return None
    norm = str(raw_mode).strip().lower()
    if norm in ("true", "1", "yes", "on"):
        return True
    if norm in ("false", "0", "no", "off"):
        return False
    return None


def detect_account_unlocks(
    raw_user_data: dict[str, Any] | None,
    museum_mode: str | None = None,
    bazaar_mode: str | None = None,
    display_case_mode: str | None = None,
) -> dict[str, bool]:
    """Detect Museum, Bazaar, and Display Case unlocks from Torn API v2 user data + .env overrides."""
    raw = raw_user_data if isinstance(raw_user_data, dict) else {}

    m_override = _parse_override_mode(config.MUSEUM_MODE if museum_mode is None else museum_mode)
    if m_override is not None:
        museum_unlocked = m_override
    else:
        edu_raw = raw.get("education") or {}
        perks_raw = raw.get("perks") or {}
        complete_list = edu_raw.get("complete") if isinstance(edu_raw, dict) else None
        edu_perks = perks_raw.get("education") if isinstance(perks_raw, dict) else None

        has_course_21 = isinstance(complete_list, list) and any(
            str(cid) == str(config.BACHELOR_OF_HISTORY_COURSE_ID) for cid in complete_list
        )
        has_museum_perk = isinstance(edu_perks, list) and any(
            "museum unlocked" in str(perk).lower() for perk in edu_perks
        )
        if has_course_21 or has_museum_perk:
            museum_unlocked = True
        elif isinstance(complete_list, list) or isinstance(edu_perks, list):
            museum_unlocked = False
        else:
            museum_unlocked = True  # Minimal mock payloads lacking education/perks keep default

    b_override = _parse_override_mode(config.BAZAAR_MODE if bazaar_mode is None else bazaar_mode)
    if b_override is not None:
        has_bazaar = b_override
    else:
        bazaar_raw = raw.get("bazaar")
        if bazaar_raw is None and isinstance(raw.get("items"), dict):
            bazaar_raw = raw["items"].get("bazaar")
        if isinstance(bazaar_raw, dict):
            if bazaar_raw.get("exists") is not None:
                has_bazaar = bool(bazaar_raw["exists"])
            elif isinstance(bazaar_raw.get("items"), list):
                has_bazaar = len(bazaar_raw["items"]) > 0
            else:
                has_bazaar = True
        elif isinstance(bazaar_raw, list):
            has_bazaar = len(bazaar_raw) > 0
        else:
            has_bazaar = True

    d_override = _parse_override_mode(config.DISPLAY_CASE_MODE if display_case_mode is None else display_case_mode)
    if d_override is not None:
        has_display_case = d_override
    else:
        display_raw = raw.get("display")
        if display_raw is None and isinstance(raw.get("items"), dict):
            display_raw = raw["items"].get("display")
        if isinstance(display_raw, dict):
            if display_raw.get("exists") is not None:
                has_display_case = bool(display_raw["exists"])
            elif isinstance(display_raw.get("items"), list):
                has_display_case = len(display_raw["items"]) > 0
            else:
                has_display_case = True
        elif isinstance(display_raw, list):
            has_display_case = len(display_raw) > 0
        else:
            has_display_case = True

    return {
        "museum_unlocked": museum_unlocked,
        "has_bazaar": has_bazaar,
        "has_display_case": has_display_case,
    }


def extract_faction_vault(money_raw: dict[str, Any] | None) -> int:
    """Safely extract personal Faction Vault cash balance from /v2/user/money."""
    if not isinstance(money_raw, dict):
        return 0
    fac = money_raw.get("faction")
    if not isinstance(fac, dict):
        return 0
    raw_val = fac.get("money")
    if raw_val is None:
        return 0
    return max(0, int(raw_val))


def normalize_stocks_portfolio(
    user_stocks_raw: dict[str, Any] | None,
    global_stocks_raw: dict[str, Any] | None,
) -> dict[str, Any]:
    """Normalize /v2/user/stocks + /v2/torn/stocks (and v1 dicts) into a unified stocks_summary."""
    raw_user = (user_stocks_raw or {}).get("stocks")
    if isinstance(raw_user, dict):
        user_entries = list(raw_user.values())
    elif isinstance(raw_user, list):
        user_entries = [e for e in raw_user if isinstance(e, dict)]
    else:
        user_entries = []

    raw_global = (global_stocks_raw or {}).get("stocks")
    global_by_id: dict[int, dict[str, Any]] = {}
    if isinstance(raw_global, dict):
        for k, entry in raw_global.items():
            if not isinstance(entry, dict):
                continue
            sid = entry.get("id") or entry.get("stock_id") or k
            if sid is not None:
                global_by_id[int(sid)] = entry
    elif isinstance(raw_global, list):
        for entry in raw_global:
            if not isinstance(entry, dict):
                continue
            sid = entry.get("id") or entry.get("stock_id")
            if sid is not None:
                global_by_id[int(sid)] = entry

    holdings: list[dict[str, Any]] = []
    ready_dividends: list[dict[str, Any]] = []
    total_portfolio_value = 0

    for u in user_entries:
        raw_sid = u.get("id") if u.get("id") is not None else u.get("stock_id")
        if raw_sid is None:
            continue
        stock_id = int(raw_sid)
        shares = int(u.get("shares") if u.get("shares") is not None else (u.get("total_shares") or 0))
        if shares <= 0:
            continue

        meta = global_by_id.get(stock_id) or {}
        acronym = str(meta.get("acronym") or f"S{stock_id}")
        name = str(meta.get("name") or f"Stock {stock_id}")
        market_obj = meta.get("market") or {}
        raw_price = market_obj.get("price") if market_obj.get("price") is not None else meta.get("current_price")
        current_price = float(raw_price or 0.0)
        holding_value = int(round(shares * current_price))

        if isinstance(u.get("bonus"), dict):
            u_bonus = u["bonus"]
            benefit_ready = bool(u_bonus.get("available"))
        else:
            u_bonus = u.get("benefit") or {}
            benefit_ready = int(u_bonus.get("ready") or 0) >= 1

        benefit_increment = int(u_bonus.get("increment") or 0)
        benefit_progress = u_bonus.get("progress")
        benefit_frequency = u_bonus.get("frequency")

        g_bonus = meta.get("bonus") or meta.get("benefit") or {}
        benefit_description = str(g_bonus.get("description") or "")
        if "passive" in g_bonus:
            benefit_passive = bool(g_bonus.get("passive"))
        else:
            benefit_passive = str(g_bonus.get("type") or "").strip().lower() == "passive"
        if benefit_frequency is None:
            benefit_frequency = g_bonus.get("frequency")

        row = {
            "stock_id": stock_id,
            "acronym": acronym,
            "name": name,
            "shares": shares,
            "current_price": current_price,
            "total_value": holding_value,
            "benefit_ready": benefit_ready,
            "benefit_description": benefit_description,
            "benefit_increment": benefit_increment,
            "benefit_progress": benefit_progress,
            "benefit_frequency": benefit_frequency,
            "benefit_passive": benefit_passive,
        }
        holdings.append(row)
        total_portfolio_value += holding_value
        if benefit_ready and not benefit_passive:
            ready_dividends.append(row)

    holdings.sort(key=lambda x: (-x["total_value"], x["acronym"]))
    ready_dividends.sort(key=lambda x: (-x["total_value"], x["acronym"]))

    global_stocks_map: dict[str, dict[str, Any]] = {}
    for entry in global_by_id.values():
        g_acr = str(entry.get("acronym") or "").strip().upper()
        if not g_acr:
            continue
        g_sid = int(entry.get("id") or entry.get("stock_id") or 0)
        g_mkt = entry.get("market") or {}
        g_raw_price = g_mkt.get("price") if g_mkt.get("price") is not None else entry.get("current_price")
        g_bonus_obj = entry.get("bonus") or entry.get("benefit") or {}
        if "passive" in g_bonus_obj:
            g_passive = bool(g_bonus_obj.get("passive"))
        else:
            g_passive = str(g_bonus_obj.get("type") or "").strip().lower() == "passive"
        global_stocks_map[g_acr] = {
            "stock_id": g_sid,
            "acronym": g_acr,
            "name": str(entry.get("name") or g_acr),
            "current_price": float(g_raw_price or 0.0),
            "requirement": int(g_bonus_obj.get("requirement") or 0),
            "frequency": int(g_bonus_obj.get("frequency") or 0),
            "passive": g_passive,
            "description": str(g_bonus_obj.get("description") or ""),
        }

    return {
        "ok": True,
        "total_value": total_portfolio_value,
        "holdings": holdings,
        "holdings_count": len(holdings),
        "ready_dividends": ready_dividends,
        "ready_count": len(ready_dividends),
        "global_stocks": global_stocks_map,
        "error": None,
    }


_BANK_DAYS_TO_KEY: dict[int, str] = {
    7: "1w",
    14: "2w",
    30: "1m",
    60: "2m",
    90: "3m",
}


def normalize_bank_rates(raw: dict[str, Any] | None) -> dict[str, Any]:
    """Normalize Torn /v2/torn/bank (list or v1 dict) into base APR floats by term ('1w','2w','1m','2m','3m')."""
    raw_bank = (raw or {}).get("bank") if isinstance(raw, dict) else None
    rates: dict[str, float] = {}
    if isinstance(raw_bank, list):
        for entry in raw_bank:
            if not isinstance(entry, dict) or entry.get("days") is None or entry.get("rate") is None:
                continue
            key = _BANK_DAYS_TO_KEY.get(int(entry["days"]))
            if key:
                rates[key] = float(entry["rate"])
    elif isinstance(raw_bank, dict):
        for key, val in raw_bank.items():
            clean_key = str(key).strip().lower()
            if clean_key in _BANK_DAYS_TO_KEY.values() and val is not None:
                rates[clean_key] = float(val)

    if not rates:
        return {"ok": False, "rates": {}, "error": "No valid bank rates returned"}
    return {"ok": True, "rates": rates, "error": None}


class TornClient:
    """HTTP client for Torn API v2 using Authorization: ApiKey header."""

    def __init__(
        self,
        api_key: str = config.TORN_API_KEY,
        base_url: str = config.TORN_API_BASE_URL,
        rate_limiter: RateLimiter | None = None,
        session: requests.Session | None = None,
        stop_event: threading.Event | None = None,
    ) -> None:
        if not api_key:
            raise ValueError("TORN_API_KEY is required.")
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.stop_event = stop_event
        self.rate_limiter = rate_limiter or RateLimiter(stop_event=stop_event)
        self.session = session or requests.Session()
        self.session.headers.update(
            {
                "Authorization": f"ApiKey {self.api_key}",
                "Accept": "application/json",
                "User-Agent": "TornWealthCommander/1.0",
            }
        )
        self._cache: dict[tuple[str, tuple[tuple[str, str], ...]], tuple[float, dict[str, Any]]] = {}
        self._last_faction_details: dict[str, Any] | None = None
        self._last_ranked_war: dict[str, Any] | None = None
        self._faction_perm_logged: bool = False

    def _request(
        self,
        path: str,
        params: dict[str, Any] | None = None,
        cache_ttl: float = 0.0,
        max_retries: int = 2,
    ) -> dict[str, Any]:
        """Execute a Torn API v2 GET request with TTL caching and transient retry."""
        clean_path = path.lstrip("/")
        norm_params = tuple(sorted((str(k), str(v)) for k, v in (params or {}).items()))
        cache_key = (clean_path, norm_params)

        if cache_ttl > 0:
            cached = self._cache.get(cache_key)
            if cached is not None:
                cached_at, payload = cached
                if (time.monotonic() - cached_at) < cache_ttl:
                    return payload

        url = f"{self.base_url}/{clean_path}"
        last_exc: Exception | None = None

        for attempt in range(max_retries + 1):
            self.rate_limiter.acquire(stop_event=self.stop_event)
            try:
                resp = self.session.get(url, params=params, timeout=15)
            except requests.RequestException as exc:
                last_exc = exc
                if attempt < max_retries:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                raise TornAPIError(f"Network error calling {clean_path}: {exc}") from exc

            if resp.status_code >= 500:
                last_exc = TornAPIError(f"HTTP {resp.status_code} from {clean_path}")
                if attempt < max_retries:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                raise last_exc

            try:
                data = resp.json()
            except ValueError as exc:
                raise TornAPIError(f"Invalid JSON from {clean_path} (HTTP {resp.status_code})") from exc

            if isinstance(data, dict) and "error" in data:
                err = data["error"]
                code = err.get("code")
                msg = err.get("error", str(err))
                if code == 5 and attempt < max_retries:
                    time.sleep(3.0 * (attempt + 1))
                    continue
                raise TornAPIError(f"Torn API error {code} on {clean_path}: {msg}")

            if resp.status_code >= 400:
                raise TornAPIError(f"HTTP {resp.status_code} on {clean_path}: {data}")

            if cache_ttl > 0:
                self._cache[cache_key] = (time.monotonic(), data)
            return data

        raise TornAPIError(f"Failed request to {clean_path}: {last_exc}")

    def fetch_organized_crime(self, now: float | None = None) -> dict[str, Any]:
        """Fetch current ongoing Organized Crime via GET /v2/user/organizedcrime."""
        current_ts = time.time() if now is None else now
        try:
            raw = self._request("user/organizedcrime")
            return parse_organized_crime(raw, now=current_ts)
        except TornAPIError as exc:
            return {
                "ok": False,
                "active": False,
                "is_planning": False,
                "is_countdown_active": False,
                "is_recruiting": False,
                "id": None,
                "name": None,
                "difficulty": None,
                "status": None,
                "ready_at": None,
                "executed_at": None,
                "expired_at": None,
                "time_left": None,
                "is_no_fly_window": False,
                "is_imminent": False,
                "suppress_overseas_alerts": False,
                "error": str(exc),
            }

    def fetch_faction_ranked_wars(
        self,
        now: float | None = None,
        my_faction_id: int | None = None,
    ) -> dict[str, Any]:
        """Fetch faction Ranked Wars via GET /v2/faction/rankedwars with graceful permission handling."""
        current_ts = time.time() if now is None else now
        try:
            raw = self._request("faction/rankedwars", params={"limit": 5})
            return parse_ranked_wars(raw, now=current_ts, my_faction_id=my_faction_id)
        except TornAPIError as exc:
            msg = str(exc)
            perm_err = any(tok in msg.lower() for tok in ("error 7", "error 16", "access level", "permission"))
            if perm_err and not self._faction_perm_logged:
                self._faction_perm_logged = True
                print(
                    f"[FACTION] API key lacks faction permission ({msg}). "
                    "Ranked War & Chain alerts will be skipped cleanly.",
                    file=sys.stderr,
                    flush=True,
                )
            return {
                "ok": False,
                "permission_error": perm_err,
                "state": "none",
                "war_id": None,
                "rw_id": None,
                "rw_opponent_name": None,
                "rw_start_ts": None,
                "rw_is_upcoming": False,
                "rw_is_active": False,
                "rw_time_left_seconds": None,
                "start": None,
                "end": None,
                "starts_in": None,
                "target": None,
                "factions": [],
                "suppress_long_haul": False,
                "error": msg,
            }

    def fetch_faction_chain(self) -> dict[str, Any]:
        """Fetch live faction chain status via GET /v2/faction/chain with graceful permission handling."""
        try:
            raw = self._request("faction/chain")
            chain = raw.get("chain") or {}
            return {
                "ok": True,
                "permission_error": False,
                "id": chain.get("id"),
                "current": int(chain.get("current") or 0),
                "max": int(chain.get("max") or 0),
                "timeout": int(chain.get("timeout") or 0),
                "modifier": chain.get("modifier"),
                "cooldown": int(chain.get("cooldown") or 0),
                "start": chain.get("start"),
                "end": chain.get("end"),
                "error": None,
            }
        except TornAPIError as exc:
            msg = str(exc)
            perm_err = any(tok in msg.lower() for tok in ("error 7", "error 16", "access level", "permission"))
            if perm_err and not self._faction_perm_logged:
                self._faction_perm_logged = True
                print(
                    f"[FACTION] API key lacks faction permission ({msg}). "
                    "Ranked War & Chain alerts will be skipped cleanly.",
                    file=sys.stderr,
                    flush=True,
                )
            return {
                "ok": False,
                "permission_error": perm_err,
                "current": 0,
                "timeout": 0,
                "cooldown": 0,
                "error": msg,
            }

    def fetch_account_profile(self, include_faction: bool = True) -> dict[str, Any]:
        """Fetch user profile, bars, cooldowns, money, travel, OC, education, items, and faction status."""
        now = time.time()
        base_selections = (
            "profile,battlestats,bars,cooldowns,money,travel,faction,"
            "networth,display,bazaar,itemmarket,education,properties,stocks,perks"
        )
        full_selections = (
            "profile,battlestats,bars,cooldowns,money,travel,travelinventory,attacks,faction,"
            "networth,display,bazaar,itemmarket,education,properties,stocks,perks"
        )
        without_travelinv = (
            "profile,battlestats,bars,cooldowns,money,travel,attacks,faction,"
            "networth,display,bazaar,itemmarket,education,properties,stocks,perks"
        )
        without_attacks = (
            "profile,battlestats,bars,cooldowns,money,travel,travelinventory,faction,"
            "networth,display,bazaar,itemmarket,education,properties,stocks,perks"
        )
        try:
            raw = self._request("user", params={"selections": full_selections})
        except TornAPIError as first_exc:
            err_msg = str(first_exc).lower()
            if "attacks" in err_msg and "travelinventory" not in err_msg:
                retry_order = (without_attacks, without_travelinv, base_selections)
            else:
                retry_order = (without_travelinv, without_attacks, base_selections)
            raw = None
            last_exc: TornAPIError = first_exc
            for sel in retry_order:
                try:
                    raw = self._request("user", params={"selections": sel})
                    break
                except TornAPIError as retry_exc:
                    last_exc = retry_exc
            if raw is None:
                raise last_exc
        oc_data = self.fetch_organized_crime(now=now)

        profile_raw = raw.get("profile") or {}
        status_raw = profile_raw.get("status") or {}
        money_raw = raw.get("money") or {}
        bank_raw = money_raw.get("city_bank") or {}
        travel_raw = raw.get("travel") or {}
        faction_raw = raw.get("faction") or {}
        networth_raw = raw.get("networth") or {}
        cooldowns_raw = raw.get("cooldowns") or {}
        perks_raw = raw.get("perks") or {}
        bars_raw = raw.get("bars") or {}
        edu_raw = raw.get("education") or {}

        status_state_str = str(status_raw.get("state") or "")
        status_until = status_raw.get("until")
        in_hospital = status_state_str.strip().lower() == "hospital"
        hosp_time_left = max(0, int(int(status_until) - now)) if (in_hospital and status_until is not None) else 0
        hosp_fast_poll = bool(in_hospital and 0 < hosp_time_left <= config.HOSP_FAST_POLL_THRESHOLD_SECONDS)

        edu_current = edu_raw.get("current")
        edu_until = edu_current.get("until") if isinstance(edu_current, dict) else None
        edu_timeleft = max(0, int(int(edu_until) - now)) if edu_until is not None else 0
        edu_active = isinstance(edu_current, dict) and edu_current.get("id") is not None and edu_timeleft > 0
        edu_is_finished = bool(edu_raw) and (not edu_active) and (edu_timeleft == 0)

        med_cd = int(cooldowns_raw.get("medical") or 0)
        max_med_cd = _compute_max_medical_cooldown(perks_raw)
        med_allows_draw = med_cd == 0 or (med_cd + config.BLOOD_DRAW_COOLDOWN_SECONDS <= max_med_cd)
        detected_travel_capacity = extract_travel_capacity(raw)
        bank_interest_merits = _extract_bank_interest_merits(perks_raw)

        bank_amount = int(bank_raw.get("amount") or 0)
        bank_until = bank_raw.get("until")
        bank_time_left = max(0, int(bank_until - now)) if bank_until else 0
        bank_matured = bank_amount > 0 and bank_time_left == 0

        destination = str(travel_raw.get("destination") or "Torn")
        travel_time_left = int(travel_raw.get("time_left") or 0)
        is_in_torn = destination == "Torn" and travel_time_left == 0
        is_flying = travel_time_left > 0
        is_abroad = destination != "Torn" and travel_time_left == 0
        is_landing_soon = 0 < travel_time_left <= config.FLIGHT_LANDING_THRESHOLD_SECONDS

        faction_id = faction_raw.get("id")
        faction_details: dict[str, Any] = {
            "id": faction_id,
            "name": faction_raw.get("name"),
            "tag": faction_raw.get("tag"),
            "position": faction_raw.get("position"),
            "days_in_faction": faction_raw.get("days_in_faction"),
            "wars": {},
            "in_active_war": False,
            "ranked_war": {
                "ok": True,
                "state": "none",
                "rw_id": None,
                "rw_opponent_name": None,
                "rw_start_ts": None,
                "rw_is_upcoming": False,
                "rw_is_active": False,
                "rw_time_left_seconds": None,
                "suppress_long_haul": False,
            },
            "chain": {},
        }
        if faction_id:
            chain_res = self.fetch_faction_chain()
            if chain_res.get("ok"):
                faction_details["chain"] = chain_res
            elif bars_raw.get("chain"):
                faction_details["chain"] = bars_raw.get("chain")

            if include_faction:
                rw_res = self.fetch_faction_ranked_wars(now=now, my_faction_id=faction_id)
                if rw_res.get("ok"):
                    faction_details["ranked_war"] = rw_res
                    self._last_ranked_war = dict(rw_res)
                elif self._last_ranked_war and not rw_res.get("permission_error"):
                    rw_cached = _refresh_cached_ranked_war(self._last_ranked_war, now)
                    self._last_ranked_war = dict(rw_cached)
                    faction_details["ranked_war"] = rw_cached
                    rw_res = rw_cached
                else:
                    faction_details["ranked_war"] = rw_res
                    if rw_res.get("permission_error"):
                        self._last_ranked_war = None
                try:
                    fac_data = self._request("faction", params={"selections": "basic,wars"})
                    wars_data = fac_data.get("wars") or {}
                    active_raids = wars_data.get("raids") or []
                    active_territory = wars_data.get("territory") or []
                    faction_details["wars"] = {
                        "ranked_active": [rw_res] if rw_res.get("state") == "active" else [],
                        "raids": active_raids,
                        "territory": active_territory,
                    }
                    faction_details["in_active_war"] = bool(
                        rw_res.get("state") == "active" or active_raids or active_territory
                    )
                    self._last_faction_details = dict(faction_details)
                except TornAPIError as exc:
                    faction_details["error"] = str(exc)
                    faction_details["in_active_war"] = bool(rw_res.get("state") == "active")
            else:
                if self._last_ranked_war:
                    faction_details["ranked_war"] = _refresh_cached_ranked_war(self._last_ranked_war, now)
                if self._last_faction_details and self._last_faction_details.get("id") == faction_id:
                    faction_details["wars"] = self._last_faction_details.get("wars", {})
                    faction_details["in_active_war"] = bool(
                        faction_details["ranked_war"].get("state") == "active"
                        or self._last_faction_details.get("in_active_war", False)
                    )

        display_items = (raw.get("display") or {}).get("items") or []
        bazaar_data = raw.get("bazaar") or {}
        bazaar_items = bazaar_data.get("items") or []
        itemmarket_items = raw.get("itemmarket") or []
        raw_attacks = raw.get("attacks")
        if isinstance(raw_attacks, list):
            attacks_list = [a for a in raw_attacks if isinstance(a, dict)]
        elif isinstance(raw_attacks, dict):
            attacks_list = [a for a in raw_attacks.values() if isinstance(a, dict)]
        else:
            attacks_list = []

        return {
            "fetched_at": int(now),
            "profile": {
                "id": profile_raw.get("id"),
                "name": profile_raw.get("name"),
                "level": profile_raw.get("level"),
                "gender": profile_raw.get("gender"),
                "status": {
                    "state": status_raw.get("state"),
                    "description": status_raw.get("description"),
                    "details": status_raw.get("details"),
                    "color": status_raw.get("color"),
                    "until": status_until,
                },
            },
            "hospital": {
                "in_hospital": in_hospital,
                "until": status_until if in_hospital else None,
                "time_left": hosp_time_left,
                "is_fast_poll_window": hosp_fast_poll,
            },
            "battlestats": raw.get("battlestats") or {},
            "bars": bars_raw,
            "cooldowns": {
                "drug": int(cooldowns_raw.get("drug") or 0),
                "medical": med_cd,
                "booster": int(cooldowns_raw.get("booster") or 0),
                "max_medical": max_med_cd,
                "medical_allows_blood_draw": med_allows_draw,
            },
            "organized_crime": oc_data,
            "money": {
                "wallet": int(money_raw.get("wallet") or 0),
                "points": int(money_raw.get("points") or 0),
                "vault": int(money_raw.get("vault") or 0),
                "cayman_bank": int(money_raw.get("cayman_bank") or 0),
                "company": int(money_raw.get("company") or 0),
                "faction_vault": extract_faction_vault(money_raw),
                "faction": money_raw.get("faction") or {},
                "bank_interest_merits": bank_interest_merits,
                "city_bank": {
                    "amount": bank_amount,
                    "profit": int(bank_raw.get("profit") or 0),
                    "duration_days": bank_raw.get("duration"),
                    "interest_rate": bank_raw.get("interest_rate"),
                    "invested_at": bank_raw.get("invested_at"),
                    "until": bank_until,
                    "time_left": bank_time_left,
                    "is_matured": bank_matured,
                },
            },
            "travel_capacity": detected_travel_capacity,
            "travel_method": detect_travel_method(raw),
            "travel": {
                "destination": destination,
                "method": travel_raw.get("method"),
                "departed_at": travel_raw.get("departed_at"),
                "arrival_at": travel_raw.get("arrival_at"),
                "time_left": travel_time_left,
                "is_in_torn": is_in_torn,
                "is_flying": is_flying,
                "is_abroad": is_abroad,
                "is_landing_soon": is_landing_soon,
                "travel_capacity": detected_travel_capacity,
                "detected_travel_capacity": detected_travel_capacity,
                "detected_travel_method": detect_travel_method(raw),
            },
            "items": {
                "display": display_items,
                "bazaar": {
                    "exists": bazaar_data.get("exists", False),
                    "is_open": bazaar_data.get("is_open", False),
                    "items": bazaar_items,
                },
                "itemmarket": itemmarket_items,
                "networth_items": networth_raw.get("items") or {},
                "inventory_note": (
                    "Torn API v2 supports /v2/user/inventory?cat=...; "
                    "items also reflect display, bazaar, itemmarket, and networth.items totals."
                ),
            },
            "faction": faction_details,
            "networth": networth_raw,
            "education": {
                "complete": edu_raw.get("complete") or [],
                "current": edu_current,
                "education_timeleft": edu_timeleft,
                "is_finished": edu_is_finished,
            },
            "properties": raw.get("properties") or [],
            "stocks": raw.get("stocks") or [],
            "attacks": attacks_list,
            "unlocks": {
                **detect_account_unlocks(raw),
                "travel_method": detect_travel_method(raw),
            },
        }

    def fetch_user_bazaar(self) -> dict[str, Any]:
        """Fetch active user bazaar listings via GET /v2/user/bazaar."""
        try:
            data = self._request("user/bazaar")
        except TornAPIError as exc:
            return {
                "ok": False,
                "exists": False,
                "is_open": False,
                "items": [],
                "error": str(exc),
            }

        bazaar = data.get("bazaar") or {}
        raw_items = bazaar.get("items") or []
        items: list[dict[str, Any]] = []
        for entry in raw_items:
            if entry.get("id") is None or entry.get("price") is None:
                continue
            items.append(
                {
                    "id": int(entry["id"]),
                    "name": str(entry.get("name") or f"Item {entry['id']}"),
                    "type": entry.get("type"),
                    "quantity": int(entry.get("quantity") or 0),
                    "price": int(entry["price"]),
                    "market_price": int(entry["market_price"]) if entry.get("market_price") is not None else None,
                }
            )

        return {
            "ok": True,
            "exists": bool(bazaar.get("exists", False)),
            "is_open": bool(bazaar.get("is_open", False)),
            "items": items,
            "error": None,
        }

    def fetch_inventory_category(self, category: str, max_pages: int = 10) -> dict[str, Any]:
        """Fetch paginated /v2/user/inventory for a single category, handling permission errors cleanly."""
        items: list[dict[str, Any]] = []
        offset = 0
        limit = 100

        for _page in range(max_pages):
            try:
                data = self._request(
                    "user/inventory",
                    params={"cat": category, "limit": limit, "offset": offset},
                    cache_ttl=config.INVENTORY_CACHE_TTL_SECONDS,
                )
            except TornAPIError as exc:
                msg = str(exc)
                perm_err = ("error 16" in msg.lower()) or ("access level" in msg.lower()) or ("error 2 " in msg.lower())
                if perm_err:
                    print(
                        f"[INVENTORY] API key permission error on /v2/user/inventory?cat={category}: {msg}. "
                        "Enable at least 'Minimal Access' (User -> Inventory) on your Torn API key.",
                        file=sys.stderr,
                        flush=True,
                    )
                return {
                    "ok": False,
                    "permission_error": perm_err,
                    "category": category,
                    "items": [],
                    "error": msg,
                }

            inv = data.get("inventory") or {}
            page_items = inv.get("items") or []
            for entry in page_items:
                if entry.get("id") is None:
                    continue
                items.append(
                    {
                        "id": int(entry["id"]),
                        "name": str(entry.get("name") or f"Item {entry['id']}"),
                        "category": category,
                        "amount": int(entry.get("amount") or 0),
                        "equipped": bool(entry.get("equipped", False)),
                        "faction_owned": bool(entry.get("faction_owned", False)),
                    }
                )

            next_link = ((data.get("_metadata") or {}).get("links") or {}).get("next")
            if not next_link or len(page_items) < limit:
                break
            offset += limit

        return {
            "ok": True,
            "permission_error": False,
            "category": category,
            "items": items,
            "error": None,
        }

    def fetch_inventory(
        self,
        categories: tuple[str, ...] = config.INVENTORY_CATEGORIES,
    ) -> dict[str, Any]:
        """Fetch user inventory across specified categories, caching and failing gracefully on auth errors."""
        all_items: list[dict[str, Any]] = []
        counts_by_id: dict[int, int] = {}
        unequipped_counts_by_id: dict[int, int] = {}
        categories_fetched: list[str] = []
        errors: dict[str, str] = {}

        for category in categories:
            res = self.fetch_inventory_category(category)
            if not res.get("ok"):
                errors[category] = str(res.get("error") or "Unknown error")
                if res.get("permission_error"):
                    return {
                        "ok": False,
                        "permission_error": True,
                        "items": [],
                        "counts_by_id": {},
                        "unequipped_counts_by_id": {},
                        "empty_blood_bags": None,
                        "categories_fetched": categories_fetched,
                        "errors": errors,
                        "error": errors[category],
                    }
                continue

            categories_fetched.append(category)
            for item in res["items"]:
                all_items.append(item)
                if item["faction_owned"]:
                    continue
                item_id = item["id"]
                amt = item["amount"]
                counts_by_id[item_id] = counts_by_id.get(item_id, 0) + amt
                if not item["equipped"]:
                    unequipped_counts_by_id[item_id] = unequipped_counts_by_id.get(item_id, 0) + amt

        medical_ok = "Medical" in categories_fetched
        empty_blood_bags = counts_by_id.get(config.EMPTY_BLOOD_BAG_ID, 0) if medical_ok else None

        return {
            "ok": len(categories_fetched) > 0,
            "permission_error": False,
            "items": all_items,
            "counts_by_id": counts_by_id,
            "unequipped_counts_by_id": unequipped_counts_by_id,
            "empty_blood_bags": empty_blood_bags,
            "categories_fetched": categories_fetched,
            "errors": errors,
            "error": None if not errors else f"{len(errors)} category error(s)",
        }

    def fetch_museum_and_medical_inventory(self) -> dict[str, Any]:
        """Fetch only Plushie, Flower, and Medical inventory categories (3 calls)."""
        return self.fetch_inventory(config.MUSEUM_AND_MEDICAL_CATEGORIES)

    def fetch_user_display(self, max_pages: int = 10) -> dict[str, Any]:
        """Fetch Display Case items via GET /v2/user/display (handles pagination if needed)."""
        items: list[dict[str, Any]] = []
        offset = 0
        limit = 100

        for _page in range(max_pages):
            params = {"limit": limit, "offset": offset} if offset > 0 else None
            try:
                data = self._request(
                    "user/display",
                    params=params,
                    cache_ttl=config.INVENTORY_CACHE_TTL_SECONDS,
                )
            except TornAPIError as exc:
                return {
                    "ok": False,
                    "items": [],
                    "item_ids": [],
                    "error": str(exc),
                }

            disp = data.get("display") or {}
            page_items = disp.get("items") or []
            for entry in page_items:
                if entry.get("id") is None:
                    continue
                items.append(
                    {
                        "id": int(entry["id"]),
                        "name": str(entry.get("name") or f"Item {entry['id']}"),
                        "type": entry.get("type"),
                        "quantity": int(entry.get("quantity") or 0),
                    }
                )

            next_link = ((data.get("_metadata") or {}).get("links") or {}).get("next")
            if not next_link or len(page_items) < limit:
                break
            offset += limit

        item_ids = sorted({it["id"] for it in items if it["quantity"] > 0})
        return {
            "ok": True,
            "items": items,
            "item_ids": item_ids,
            "error": None,
        }

    def fetch_stocks_portfolio(
        self,
        user_stocks: list[dict[str, Any]] | dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Normalize user stocks (reusing bundled profile['stocks'] when passed) + /v2/torn/stocks."""
        try:
            if user_stocks is not None:
                user_raw: dict[str, Any] = {"stocks": user_stocks}
            else:
                user_raw = self._request("user/stocks", cache_ttl=config.MARKET_CACHE_TTL_SECONDS)
            raw_user_list = user_raw.get("stocks")
            is_empty = (isinstance(raw_user_list, list) and len(raw_user_list) == 0) or (
                isinstance(raw_user_list, dict) and len(raw_user_list) == 0
            ) or (raw_user_list is None)
            if is_empty:
                return normalize_stocks_portfolio(user_raw, {"stocks": []})
            global_raw = self._request("torn/stocks", cache_ttl=config.MARKET_CACHE_TTL_SECONDS)
            return normalize_stocks_portfolio(user_raw, global_raw)
        except TornAPIError as exc:
            return {
                "ok": False,
                "total_value": 0,
                "holdings": [],
                "holdings_count": 0,
                "ready_dividends": [],
                "ready_count": 0,
                "error": str(exc),
            }

    def fetch_bank_rates(self) -> dict[str, Any]:
        """Fetch live City Bank base APRs via GET /v2/torn/bank (30s cache)."""
        try:
            raw = self._request("torn/bank", cache_ttl=config.MARKET_CACHE_TTL_SECONDS)
            return normalize_bank_rates(raw)
        except TornAPIError as exc:
            return {"ok": False, "rates": {}, "error": str(exc)}

    def fetch_global_stocks(self) -> dict[str, Any]:
        """Fetch global stock market prices & benefit metadata via GET /v2/torn/stocks (30s cache)."""
        try:
            raw = self._request("torn/stocks", cache_ttl=config.MARKET_CACHE_TTL_SECONDS)
            return {"ok": True, "stocks": raw.get("stocks") or [], "error": None}
        except TornAPIError as exc:
            return {"ok": False, "stocks": [], "error": str(exc)}

    def fetch_torn_items_catalog(self) -> dict[str, Any]:
        """Fetch Torn item catalog (market values, types, tradeable flags) in 1 cached call."""
        try:
            data = self._request("torn/items", cache_ttl=config.ITEMS_CATALOG_CACHE_TTL_SECONDS)
        except TornAPIError as exc:
            return {
                "ok": False,
                "catalog": {},
                "count": 0,
                "error": str(exc),
            }

        catalog: dict[int, dict[str, Any]] = {}
        for entry in data.get("items") or []:
            if entry.get("id") is None:
                continue
            item_id = int(entry["id"])
            val = entry.get("value") or {}
            market_val = val.get("market_price")
            catalog[item_id] = {
                "name": str(entry.get("name") or f"Item {item_id}"),
                "type": str(entry.get("type") or ""),
                "market_value": int(market_val) if market_val is not None else 0,
                "tradeable": bool(entry.get("is_tradable", True)),
            }

        return {
            "ok": True,
            "catalog": catalog,
            "count": len(catalog),
            "error": None,
        }

    def fetch_points_market(self) -> dict[str, Any]:
        """Fetch live Points Market listings (0% sales fee) and return the lowest price."""
        data = self._request(
            "market/pointsmarket",
            cache_ttl=config.MARKET_CACHE_TTL_SECONDS,
        )
        listings = data.get("pointsmarket") or []
        valid_listings = [entry for entry in listings if entry.get("cost") is not None]
        valid_listings.sort(key=lambda x: int(x["cost"]))
        if len(valid_listings) >= 3:
            ref_cost = int(valid_listings[2]["cost"])
            filtered = [entry for entry in valid_listings if int(entry["cost"]) >= int(ref_cost * 0.5)]
            if filtered:
                valid_listings = filtered
        lowest = valid_listings[0] if valid_listings else None
        return {
            "reference_item_id": config.POINTS_ITEM_ID,
            "lowest_price": int(lowest["cost"]) if lowest else None,
            "lowest_quantity": int(lowest.get("quantity") or 0) if lowest else 0,
            "listings": valid_listings[:5],
            "fetched_at": int(time.time()),
        }

    def fetch_item_market_lowest(self, item_id: int) -> dict[str, Any]:
        """Fetch lowest Item Market listings for a single item ID, respecting the 30s cache."""
        data = self._request(
            f"market/{item_id}/itemmarket",
            params={"limit": 5},
            cache_ttl=config.MARKET_CACHE_TTL_SECONDS,
        )
        market = data.get("itemmarket") or {}
        item_info = market.get("item") or {}
        listings = market.get("listings") or []
        valid_listings = [
            {
                "price": int(entry["price"]),
                "amount": int(entry.get("amount") or 0),
            }
            for entry in listings
            if entry.get("price") is not None
        ]
        valid_listings.sort(key=lambda x: x["price"])
        lowest = valid_listings[0] if valid_listings else None

        return {
            "item_id": int(item_info.get("id") or item_id),
            "name": item_info.get("name") or f"Item {item_id}",
            "average_price": item_info.get("average_price"),
            "lowest_price": lowest["price"] if lowest else None,
            "lowest_amount": lowest["amount"] if lowest else 0,
            "listings": valid_listings[:5],
            "cache_timestamp": market.get("cache_timestamp"),
            "fetched_at": int(time.time()),
        }

    def fetch_all_tracked_markets(self, include_blood_bags: bool = True) -> dict[str, Any]:
        """Fetch Points Market and Item Market lowest listings for Plushies, Flowers, and Blood Bags."""
        points_data: dict[str, Any]
        try:
            points_data = self.fetch_points_market()
        except TornAPIError as exc:
            points_data = {"error": str(exc), "lowest_price": None}

        item_ids: list[int] = list(config.PLUSHIES.keys()) + list(config.FLOWERS.keys())
        if include_blood_bags:
            item_ids.extend(config.BLOOD_BAGS.keys())

        items: dict[int, dict[str, Any]] = {}
        errors: dict[int, str] = {}
        for item_id in item_ids:
            try:
                items[item_id] = self.fetch_item_market_lowest(item_id)
            except TornAPIError as exc:
                errors[item_id] = str(exc)

        return {
            "fetched_at": int(time.time()),
            "points": points_data,
            "items": items,
            "errors": errors,
        }

    def save_account_snapshot(
        self,
        profile: dict[str, Any],
        market_summary: dict[str, Any] | None = None,
        arbitrage_summary: dict[str, Any] | None = None,
        local_state_summary: dict[str, Any] | None = None,
        bazaar_summary: dict[str, Any] | None = None,
        display_summary: dict[str, Any] | None = None,
        flight_recommendation: dict[str, Any] | None = None,
        liquidation_summary: dict[str, Any] | None = None,
        stocks_summary: dict[str, Any] | None = None,
        path: Path = config.SNAPSHOT_PATH,
    ) -> Path:
        """Atomically persist account state and net worth progress to account_snapshot.json."""
        bank_amount = int(profile.get("money", {}).get("city_bank", {}).get("amount") or 0)
        stocks_value = int((stocks_summary or {}).get("total_value") or (profile.get("money") or {}).get("stocks_value") or 0)
        bank_pct = min(100.0, (bank_amount / config.CITY_BANK_GOAL) * 100.0)
        remaining_to_2b = max(0, config.CITY_BANK_GOAL - bank_amount)
        phase = "Phase 1: $2B City Bank" if bank_amount < config.CITY_BANK_GOAL else "Phase 2: Upgraded Private Island"

        travel_cap = int(
            profile.get("travel_capacity")
            or (profile.get("travel") or {}).get("travel_capacity")
            or config.TRAVEL_CAPACITY
        )
        snapshot = {
            "captured_at_utc": datetime.now(timezone.utc).isoformat(),
            "enable_racing": config.ENABLE_RACING,
            "travel_method": profile.get("travel_method") or config.TRAVEL_METHOD,
            "travel_capacity": travel_cap,
            "stocks_value": stocks_value,
            "goal_progress": {
                "current_phase": phase,
                "city_bank_amount": bank_amount,
                "stocks_value": stocks_value,
                "city_bank_goal": config.CITY_BANK_GOAL,
                "remaining_to_goal": remaining_to_2b,
                "progress_pct": round(bank_pct, 2),
                "pi_upgraded_target": config.PI_UPGRADED_ESTIMATE,
            },
            "account": profile,
            "local_state": local_state_summary or {},
            "bazaar_summary": bazaar_summary or {},
            "display_summary": display_summary or {},
            "flight_recommendation": flight_recommendation or {},
            "liquidation_summary": liquidation_summary or {},
            "stocks_summary": stocks_summary or {},
            "market_summary": market_summary or {},
            "arbitrage_summary": arbitrage_summary or {},
        }

        tmp_path = path.with_suffix(".json.tmp")
        with open(tmp_path, "w", encoding="utf-8") as fh:
            json.dump(snapshot, fh, indent=2)
        os.replace(tmp_path, path)
        return path
