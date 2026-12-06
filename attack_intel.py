"""Incoming attack Battle Stat Intel (Fair Fight reverse-engineering, TornStats spy, FFScouter)."""

from __future__ import annotations

import math
import time
from typing import Any

import requests

import config


def format_stat_compact(value: int | float | None) -> str:
    """Format a stat total concisely (e.g. 809.7k, 12.4m, 1.25b)."""
    if value is None:
        return "N/A"
    num = float(value)
    abs_num = abs(num)
    if abs_num >= 1_000_000_000:
        return f"{num / 1_000_000_000:.2f}b"
    if abs_num >= 1_000_000:
        return f"{num / 1_000_000:.2f}m"
    if abs_num >= 1_000:
        return f"{num / 1_000:.1f}k"
    return f"{int(round(num)):,}"


def _extract_stat_value(raw_val: Any) -> float:
    """Extract numeric stat from Torn API v2 {'value': N} dicts or plain ints/floats."""
    if isinstance(raw_val, dict):
        raw_val = raw_val.get("value")
    try:
        return max(0.0, float(raw_val or 0.0))
    except (TypeError, ValueError):
        return 0.0


def compute_self_battle_stats(battlestats: dict[str, Any] | None) -> dict[str, Any]:
    """Compute Battle Stat Score bs_self = sum(sqrt(stat)) and total stats from /v2/user/battlestats."""
    bs = battlestats if isinstance(battlestats, dict) else {}
    str_val = _extract_stat_value(bs.get("strength"))
    def_val = _extract_stat_value(bs.get("defense"))
    spd_val = _extract_stat_value(bs.get("speed"))
    dex_val = _extract_stat_value(bs.get("dexterity"))

    component_sum = str_val + def_val + spd_val + dex_val
    if component_sum > 0:
        total_stats = int(round(component_sum))
        bs_self = math.sqrt(str_val) + math.sqrt(def_val) + math.sqrt(spd_val) + math.sqrt(dex_val)
    else:
        raw_total = _extract_stat_value(bs.get("total"))
        total_stats = int(round(raw_total))
        bs_self = 2.0 * math.sqrt(raw_total) if raw_total > 0 else 0.0

    return {
        "strength": int(round(str_val)),
        "defense": int(round(def_val)),
        "speed": int(round(spd_val)),
        "dexterity": int(round(dex_val)),
        "my_total_stats": total_stats,
        "bs_self": bs_self,
    }


def estimate_attacker_from_fair_fight(
    ff: float | None,
    bs_self: float,
    result: str | None = None,
) -> dict[str, Any]:
    """Reverse-engineer attacker Battle Stat Score and balanced 4-stat total from Fair Fight multiplier."""
    del result
    if ff is None or bs_self <= 0:
        return {
            "status": "unavailable",
            "ff": ff,
            "bs_attacker": None,
            "est_total_stats": None,
            "bs_upper_bound": None,
            "est_total_upper": None,
            "label": "Fair Fight unavailable",
        }

    ff_val = float(ff)
    if 1.00 < ff_val < 3.00:
        bs_attacker = (8.0 / 3.0) * bs_self / (ff_val - 1.0)
        est_total = int(round((bs_attacker ** 2) / 4.0))
        return {
            "status": "estimated",
            "ff": ff_val,
            "bs_attacker": round(bs_attacker, 1),
            "est_total_stats": est_total,
            "bs_upper_bound": None,
            "est_total_upper": None,
            "label": f"~{format_stat_compact(est_total)} total (BS ~{bs_attacker:,.0f}, FF {ff_val:.2f})",
        }

    if ff_val >= 3.00:
        bs_upper = (4.0 / 3.0) * bs_self
        est_total_upper = int(round((bs_upper ** 2) / 4.0))
        return {
            "status": "capped",
            "ff": ff_val,
            "bs_attacker": None,
            "est_total_stats": None,
            "bs_upper_bound": round(bs_upper, 1),
            "est_total_upper": est_total_upper,
            "label": (
                f"FF 3.00 cap (roughly your size or weaker; "
                f"BS <= {bs_upper:,.0f}, est <= ~{format_stat_compact(est_total_upper)})"
            ),
        }

    return {
        "status": "floor",
        "ff": ff_val,
        "bs_attacker": None,
        "est_total_stats": None,
        "bs_upper_bound": None,
        "est_total_upper": None,
        "label": "FF 1.00 floor (much stronger than you, or attacker lost/stalemated)",
    }


def _format_age(seconds: float) -> str:
    secs = max(0, int(seconds))
    days, rem = divmod(secs, 86400)
    hours, rem = divmod(rem, 3600)
    mins, _ = divmod(rem, 60)
    if days > 0:
        return f"{days}d ago"
    if hours > 0:
        return f"{hours}h ago"
    if mins > 0:
        return f"{mins}m ago"
    return f"{secs}s ago"


def lookup_tornstats_spy(
    attacker_id: int,
    api_key: str | None = None,
    session: requests.Session | None = None,
    timeout: float = 5.0,
) -> dict[str, Any]:
    """Query TornStats v2 spy endpoint if TORNSTATS_API_KEY is configured, failing gracefully."""
    key = config.TORNSTATS_API_KEY if api_key is None else api_key.strip()
    if not key:
        return {"available": False, "source": "tornstats", "error": "not_configured"}

    url = f"https://www.tornstats.com/api/v2/{key}/spy/user/{int(attacker_id)}"
    http = session or requests.Session()
    try:
        resp = http.get(url, timeout=timeout)
        if resp.status_code != 200:
            return {"available": False, "source": "tornstats", "error": f"HTTP {resp.status_code}"}
        payload = resp.json()
    except (requests.RequestException, ValueError) as exc:
        return {"available": False, "source": "tornstats", "error": str(exc)}

    if not isinstance(payload, dict) or not payload.get("status"):
        return {"available": False, "source": "tornstats", "error": "no_spy"}
    spy = payload.get("spy")
    if not isinstance(spy, dict) or not spy.get("status"):
        return {"available": False, "source": "tornstats", "error": "no_spy"}

    s_val = int(spy.get("strength") or 0)
    d_val = int(spy.get("defense") or 0)
    sp_val = int(spy.get("speed") or 0)
    dx_val = int(spy.get("dexterity") or 0)
    total = int(spy.get("total") or (s_val + d_val + sp_val + dx_val))
    if total <= 0:
        return {"available": False, "source": "tornstats", "error": "empty_spy"}

    bs_score = (
        math.sqrt(max(0, s_val))
        + math.sqrt(max(0, d_val))
        + math.sqrt(max(0, sp_val))
        + math.sqrt(max(0, dx_val))
    )
    ts = spy.get("timestamp")
    age = spy.get("difference")
    if not age and isinstance(ts, (int, float)) and ts > 0:
        age = _format_age(time.time() - float(ts))

    return {
        "available": True,
        "source": "tornstats",
        "strength": s_val,
        "defense": d_val,
        "speed": sp_val,
        "dexterity": dx_val,
        "total": total,
        "bs_score": round(bs_score, 1),
        "timestamp": ts,
        "age": str(age) if age else "unknown age",
    }


def lookup_ffscouter(
    attacker_id: int,
    api_key: str | None = None,
    session: requests.Session | None = None,
    timeout: float = 5.0,
) -> dict[str, Any]:
    """Query FFScouter get-stats API if FFSCOUTER_API_KEY is configured, failing gracefully."""
    key = config.FFSCOUTER_API_KEY if api_key is None else api_key.strip()
    if not key:
        return {"available": False, "source": "ffscouter", "error": "not_configured"}

    url = "https://ffscouter.com/api/v1/get-stats"
    http = session or requests.Session()
    try:
        resp = http.get(url, params={"key": key, "targets": str(int(attacker_id))}, timeout=timeout)
        if resp.status_code != 200:
            return {"available": False, "source": "ffscouter", "error": f"HTTP {resp.status_code}"}
        payload = resp.json()
    except (requests.RequestException, ValueError) as exc:
        return {"available": False, "source": "ffscouter", "error": str(exc)}

    entry: dict[str, Any] | None = None
    if isinstance(payload, list):
        for row in payload:
            if isinstance(row, dict) and (row.get("player_id") in (int(attacker_id), str(attacker_id), None)):
                entry = row
                break
        if entry is None and payload and isinstance(payload[0], dict):
            entry = payload[0]
    elif isinstance(payload, dict):
        if payload.get("error"):
            return {"available": False, "source": "ffscouter", "error": str(payload["error"])}
        if str(int(attacker_id)) in payload and isinstance(payload[str(int(attacker_id))], dict):
            entry = payload[str(int(attacker_id))]
        elif isinstance(payload.get("stats"), list) and payload["stats"]:
            entry = payload["stats"][0]
        elif "bs_estimate" in payload or "bs_estimate_human" in payload:
            entry = payload

    if not isinstance(entry, dict) or (entry.get("bs_estimate") is None and not entry.get("bs_estimate_human")):
        return {"available": False, "source": "ffscouter", "error": "no_estimate"}

    raw_est = entry.get("bs_estimate")
    bs_est = int(round(float(raw_est))) if raw_est is not None else None
    human = str(entry.get("bs_estimate_human") or (format_stat_compact(bs_est) if bs_est is not None else "N/A"))
    ff_val = float(entry["fair_fight"]) if entry.get("fair_fight") is not None else None
    last_upd = entry.get("last_updated")
    updated_str = (
        _format_age(time.time() - float(last_upd))
        if isinstance(last_upd, (int, float)) and last_upd > 1_000_000
        else (str(last_upd) if last_upd else None)
    )

    return {
        "available": True,
        "source": "ffscouter",
        "bs_estimate": bs_est,
        "bs_estimate_human": human,
        "fair_fight": ff_val,
        "last_updated": last_upd,
        "updated_label": updated_str,
    }


def _classify_ratio(ratio: float) -> str:
    if ratio <= 0.75:
        return "Weaker — Safe Retal"
    if ratio <= 1.35:
        return "Comparable — Fair Fight"
    return "Stronger — Avoid Solo"


def classify_retaliation_verdict(
    self_stats: dict[str, Any],
    ff_intel: dict[str, Any],
    tornstats_spy: dict[str, Any],
    ffscouter_intel: dict[str, Any],
    is_stealthed: bool = False,
    result: str | None = None,
) -> tuple[str, str]:
    """Rank best available source (TornStats > FFScouter > Fair Fight) and return (verdict, source)."""
    if is_stealthed:
        return "Unknown (Stealthed / Capped)", "Stealthed"

    my_total = float(self_stats.get("my_total_stats") or 0)
    bs_self = float(self_stats.get("bs_self") or 0)

    if tornstats_spy.get("available") and my_total > 0 and tornstats_spy.get("total"):
        ratio = float(tornstats_spy["total"]) / my_total
        return _classify_ratio(ratio), "TornStats Spy"

    if ffscouter_intel.get("available") and my_total > 0 and ffscouter_intel.get("bs_estimate"):
        ratio = float(ffscouter_intel["bs_estimate"]) / my_total
        return _classify_ratio(ratio), "FFScouter"

    ff_status = ff_intel.get("status")
    if ff_status == "estimated":
        if my_total > 0 and ff_intel.get("est_total_stats"):
            return _classify_ratio(float(ff_intel["est_total_stats"]) / my_total), "Fair Fight Math"
        if bs_self > 0 and ff_intel.get("bs_attacker"):
            est_bs = float(ff_intel["bs_attacker"])
            return _classify_ratio((est_bs / bs_self) ** 2), "Fair Fight Math"

    if ff_status == "floor":
        clean_res = str(result or "").strip().lower()
        if clean_res in ("attacked", "mugged", "hospitalized"):
            return "Stronger — Avoid Solo", "Fair Fight Math"
        return "Unknown (Stealthed / Capped)", "Fair Fight Math"

    return "Unknown (Stealthed / Capped)", "Fair Fight Math"


def extract_incoming_attacks(
    attacks: list[dict[str, Any]] | None,
    my_user_id: int | None,
) -> list[dict[str, Any]]:
    """Filter user attacks to incoming hits (defender.id == my_user_id), sorted oldest-to-newest."""
    if not isinstance(attacks, list) or my_user_id is None:
        return []
    uid = int(my_user_id)
    incoming: list[dict[str, Any]] = []
    for atk in attacks:
        if not isinstance(atk, dict) or atk.get("id") is None:
            continue
        defender = atk.get("defender") or {}
        if defender.get("id") == uid:
            incoming.append(atk)
    incoming.sort(key=lambda a: int(a["id"]))
    return incoming


def analyze_incoming_attack(
    attack: dict[str, Any],
    battlestats: dict[str, Any] | None,
    tornstats_api_key: str | None = None,
    ffscouter_api_key: str | None = None,
    session: requests.Session | None = None,
) -> dict[str, Any]:
    """Build full Battle Stat Intel for an incoming attack using Fair Fight + optional TornStats/FFScouter."""
    attacker = attack.get("attacker") if isinstance(attack.get("attacker"), dict) else None
    attacker_id = int(attacker["id"]) if (attacker and attacker.get("id") is not None) else None
    is_stealthed = bool(attack.get("is_stealthed")) or (attacker_id is None)

    faction_obj = (attacker or {}).get("faction") if attacker else None
    faction_id = int(faction_obj["id"]) if (isinstance(faction_obj, dict) and faction_obj.get("id") is not None) else None
    faction_name = str(faction_obj["name"]) if (isinstance(faction_obj, dict) and faction_obj.get("name")) else None

    modifiers = attack.get("modifiers") if isinstance(attack.get("modifiers"), dict) else {}
    raw_ff = modifiers.get("fair_fight")
    ff_val = float(raw_ff) if raw_ff is not None else None
    result = str(attack.get("result") or "Unknown")

    self_stats = compute_self_battle_stats(battlestats)
    ff_intel = estimate_attacker_from_fair_fight(ff_val, self_stats["bs_self"], result=result)

    if is_stealthed or attacker_id is None:
        tornstats_spy = {"available": False, "source": "tornstats", "error": "stealthed"}
        ffscouter_intel = {"available": False, "source": "ffscouter", "error": "stealthed"}
        attack_url = None
    else:
        tornstats_spy = lookup_tornstats_spy(attacker_id, api_key=tornstats_api_key, session=session)
        ffscouter_intel = lookup_ffscouter(attacker_id, api_key=ffscouter_api_key, session=session)
        attack_url = f"https://www.torn.com/loader.php?sid=attack&user2ID={attacker_id}"

    verdict, best_source = classify_retaliation_verdict(
        self_stats=self_stats,
        ff_intel=ff_intel,
        tornstats_spy=tornstats_spy,
        ffscouter_intel=ffscouter_intel,
        is_stealthed=is_stealthed,
        result=result,
    )

    return {
        "attack_id": int(attack["id"]) if attack.get("id") is not None else None,
        "result": result,
        "is_stealthed": is_stealthed,
        "is_ranked_war": bool(attack.get("is_ranked_war")),
        "respect_gain": float(attack.get("respect_gain") or 0.0),
        "respect_loss": float(attack.get("respect_loss") or 0.0),
        "ended": attack.get("ended"),
        "attacker": {
            "id": None if is_stealthed else attacker_id,
            "name": "Stealthed" if is_stealthed else str((attacker or {}).get("name") or f"User {attacker_id}"),
            "level": None if is_stealthed else (attacker or {}).get("level"),
            "faction_id": None if is_stealthed else faction_id,
            "faction_name": None if is_stealthed else faction_name,
        },
        "self_stats": self_stats,
        "fair_fight": ff_intel,
        "tornstats": tornstats_spy,
        "ffscouter": ffscouter_intel,
        "verdict": verdict,
        "best_source": best_source,
        "attack_url": attack_url,
    }
