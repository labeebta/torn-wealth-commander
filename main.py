"""Torn $2B Wealth Commander — split-interval monitoring loop, dashboard, OC & blood tracking."""

from __future__ import annotations

import argparse
import os
import signal
import subprocess
import sys
import threading
import time
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import arbitrage
import attack_intel
import bazaar_monitor
import config
import display_collector
import liquidation_advisor
import roi_advisor
from discord_notifier import DiscordNotifier, _fmt_bar_warning_suffix, _fmt_curfew_suffix
from local_state import LocalStateStore
from torn_client import TornAPIError, TornClient, detect_travel_method, is_oc_countdown_active
from yata_client import YataClient, recommend_abroad_buy, recommend_smart_flights


def _configure_stdio() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")


def _fmt_money(amount: int | float | None) -> str:
    if amount is None:
        return "N/A"
    return f"${int(amount):,}"


def _fmt_cli_flight_profit(rec: dict[str, Any]) -> str:
    """Format round-trip duration and profit summary (Museum Set or Direct Resale) for CLI."""
    parts: list[str] = []
    if rec.get("roundtrip_minutes") is not None:
        parts.append(f"RT: {int(rec['roundtrip_minutes'])}m")
    if rec.get("est_unit_profit") is not None or rec.get("est_profit_per_trip") is not None:
        label = (
            "Direct Resale Est."
            if str(rec.get("valuation_mode") or "") == "direct_resale"
            else "Museum Set Est."
        )
        parts.append(
            f"{label}: +{_fmt_money(rec.get('est_profit_per_trip'))}/trip "
            f"({_fmt_money(rec.get('est_profit_per_minute'))}/min)"
        )
    return (" | " + " | ".join(parts)) if parts else ""


def _fmt_duration(seconds: int | None) -> str:
    if seconds is None:
        return "N/A"
    seconds = max(0, int(seconds))
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    mins, secs = divmod(rem, 60)
    if days > 0:
        return f"{days}d {hours}h {mins}m"
    if hours > 0:
        return f"{hours}h {mins}m {secs}s"
    if mins > 0:
        return f"{mins}m {secs}s"
    return f"{secs}s"


def _progress_bar(current: int, goal: int, width: int = 24) -> str:
    ratio = min(1.0, max(0.0, current / goal)) if goal > 0 else 0.0
    filled = int(round(ratio * width))
    return f"[{'#' * filled}{'-' * (width - filled)}] {ratio * 100:.2f}%"


def _get_profile_unlocks(profile: dict[str, Any] | None) -> dict[str, bool]:
    """Read normalized unlock flags from profile, preserving all-True defaults for legacy mocks."""
    unlocks = (profile or {}).get("unlocks") if isinstance(profile, dict) else None
    if not isinstance(unlocks, dict):
        return {"museum_unlocked": True, "has_bazaar": True, "has_display_case": True}
    return {
        "museum_unlocked": bool(unlocks.get("museum_unlocked", True)),
        "has_bazaar": bool(unlocks.get("has_bazaar", True)),
        "has_display_case": bool(unlocks.get("has_display_case", True)),
    }


def _detect_travel_method(profile: dict[str, Any] | None) -> str:
    """Resolve travel speed tier from explicit config override or auto-detected Torn perks."""
    cfg_norm = str(config.TRAVEL_METHOD or "auto").strip().lower()
    if cfg_norm in ("standard", "airstrip", "wlt", "business", "business class", "bct"):
        raw_method = cfg_norm
    elif isinstance(profile, dict):
        raw_method = str(
            profile.get("travel_method")
            or (profile.get("unlocks") or {}).get("travel_method")
            or (profile.get("travel") or {}).get("detected_travel_method")
            or detect_travel_method(profile, mode="auto")
        ).strip().lower()
    else:
        raw_method = "standard"

    if raw_method == "airstrip":
        return "Airstrip"
    if raw_method in ("wlt", "private", "private jet"):
        return "WLT"
    if raw_method in ("business", "business class", "bct"):
        return "Business"
    return "Standard"


def _detect_travel_capacity(profile: dict[str, Any] | None, travel_method: str | None = None) -> int:
    """Resolve dynamic travel carry capacity from normalized profile or safe fallback."""
    del travel_method
    if isinstance(profile, dict):
        top_cap = profile.get("travel_capacity")
        if isinstance(top_cap, int) and top_cap > 0:
            return top_cap
        travel = profile.get("travel") or {}
        for key in ("travel_capacity", "detected_travel_capacity"):
            val = travel.get(key)
            if isinstance(val, int) and val > 0:
                return val
    return config.TRAVEL_CAPACITY


def compute_next_user_poll_interval(profile: dict[str, Any] | None) -> int:
    """Return 15s when hosp exit <=180s, 30s when flight landing <=180s, else 120s."""
    if not profile:
        return config.USER_POLL_SECONDS

    hospital = profile.get("hospital") or {}
    status_state = str(((profile.get("profile") or {}).get("status") or {}).get("state") or "")
    if hospital.get("in_hospital") or status_state.strip().lower() == "hospital":
        hosp_left = int(hospital.get("time_left") or 0)
        if 0 < hosp_left <= config.HOSP_FAST_POLL_THRESHOLD_SECONDS:
            return config.USER_POLL_HOSP_SECONDS

    travel = profile.get("travel") or {}
    time_left = int(travel.get("time_left") or 0)
    if travel.get("is_flying") and 0 < time_left <= config.FLIGHT_FAST_POLL_THRESHOLD_SECONDS:
        return config.USER_POLL_LANDING_SECONDS
    return config.USER_POLL_SECONDS


def _is_profile_in_torn(profile: dict[str, Any] | None) -> bool:
    """Return True when in Torn (or when profile is unknown/omitted); False if traveling or abroad."""
    if not profile:
        return True
    travel = profile.get("travel") or {}
    if "is_in_torn" in travel:
        return bool(travel.get("is_in_torn"))
    if travel:
        return (
            not bool(travel.get("is_flying"))
            and not bool(travel.get("is_abroad"))
            and int(travel.get("time_left") or 0) == 0
            and str(travel.get("destination") or "Torn") == "Torn"
        )
    return True


LANDING_YATA_REFRESH_COOLDOWN_SECONDS: float = 60.0
last_landing_yata_refresh_ts: float | None = None


def is_in_fast_poll_window(profile: dict[str, Any] | None) -> bool:
    """Return True during 15s hospital exit or 30s flight landing fast-poll windows."""
    return compute_next_user_poll_interval(profile) < config.USER_POLL_SECONDS


def should_run_market_poll(
    last_market_poll: float | None,
    now_mono: float,
    profile: dict[str, Any] | None = None,
) -> bool:
    """Return True every 600s unless currently in a fast-poll window (hospital/landing <=180s)."""
    if is_in_fast_poll_window(profile):
        return False
    if last_market_poll is None:
        return True
    return (now_mono - last_market_poll) >= config.MARKET_POLL_SECONDS


def should_run_bazaar_poll(
    last_bazaar_poll: float | None,
    now_mono: float,
    profile: dict[str, Any] | None = None,
) -> bool:
    """Return True every 3600s only when Bazaar is owned, in Torn, and outside fast-poll windows."""
    if not _get_profile_unlocks(profile)["has_bazaar"]:
        return False
    if is_in_fast_poll_window(profile) or not _is_profile_in_torn(profile):
        return False
    if last_bazaar_poll is None:
        return True
    return (now_mono - last_bazaar_poll) >= config.BAZAAR_POLL_SECONDS


def should_run_display_poll(
    state_store: LocalStateStore,
    profile: dict[str, Any] | None = None,
    now_dt: datetime | None = None,
) -> bool:
    """Return True once per local day at >=7 AM when Display Case & alerts are enabled and in Torn."""
    if not _get_profile_unlocks(profile)["has_display_case"] or not config.ENABLE_DISPLAY_CASE_ALERTS:
        return False
    if is_in_fast_poll_window(profile) or not _is_profile_in_torn(profile):
        return False
    return state_store.should_run_daily_display_check(
        now_dt=now_dt,
        target_hour=config.DAILY_DISPLAY_LIQUIDATION_HOUR,
        target_minute=config.DAILY_DISPLAY_LIQUIDATION_MINUTE,
    )


def should_run_daily_liquidation_poll(
    state_store: LocalStateStore,
    profile: dict[str, Any] | None = None,
    now_dt: datetime | None = None,
) -> bool:
    """Return True once per local day at >=7 AM when Bazaar is owned and in Torn (independent of Display Case)."""
    if not _get_profile_unlocks(profile)["has_bazaar"]:
        return False
    if is_in_fast_poll_window(profile) or not _is_profile_in_torn(profile):
        return False
    return state_store.should_run_daily_display_check(
        now_dt=now_dt,
        target_hour=config.DAILY_DISPLAY_LIQUIDATION_HOUR,
        target_minute=config.DAILY_DISPLAY_LIQUIDATION_MINUTE,
    )


def _seconds_until_next_daily_display(
    state_store: LocalStateStore,
    now_dt: datetime | None = None,
) -> int:
    """Return seconds remaining until the next 7:00 AM local daily Display/Liquidation run."""
    current_dt = datetime.now() if now_dt is None else now_dt
    target_today = current_dt.replace(
        hour=config.DAILY_DISPLAY_LIQUIDATION_HOUR,
        minute=config.DAILY_DISPLAY_LIQUIDATION_MINUTE,
        second=0,
        microsecond=0,
    )
    today_str = current_dt.strftime("%Y-%m-%d")
    if state_store.get_last_daily_display_date() == today_str:
        next_run = target_today + timedelta(days=1)
        return max(0, int((next_run - current_dt).total_seconds()))
    if current_dt < target_today:
        return max(0, int((target_today - current_dt).total_seconds()))
    return 0


def should_run_weekly_poll(
    state_store: LocalStateStore,
    profile: dict[str, Any] | None = None,
    now_ts: float | None = None,
) -> bool:
    """Return True once every 7 days (persisted in local_state.json), deferred during fast-poll windows."""
    if is_in_fast_poll_window(profile):
        return False
    return state_store.should_run_weekly_report(
        now_ts=now_ts,
        interval_seconds=config.WEEKLY_REPORT_SECONDS,
    )


def estimate_average_rpm(include_blood_bags: bool = True) -> dict[str, float]:
    """Compute steady-state average Torn API requests per minute under split intervals."""
    user_reqs_per_cycle = 3.0  # /v2/user?... (includes travelinventory, attacks, stocks) + organizedcrime + faction/chain
    user_rpm = user_reqs_per_cycle * (60.0 / config.USER_POLL_SECONDS)

    market_reqs_per_cycle = (
        2.0  # faction/rankedwars + faction?selections=basic,wars
        + 1.0  # torn/stocks (user stocks reused from 2m /v2/user bundle)
        + 1.0  # torn/bank
        + 1.0  # pointsmarket
        + float(len(config.MUSEUM_AND_MEDICAL_CATEGORIES))  # 3x /v2/user/inventory (Plushie, Flower, Medical)
        + float(len(config.PLUSHIES))
        + float(len(config.FLOWERS))
        + (float(len(config.BLOOD_BAGS)) if include_blood_bags else 0.0)
    )
    market_rpm = market_reqs_per_cycle * (60.0 / config.MARKET_POLL_SECONDS)
    total_rpm = round(user_rpm + market_rpm, 2)
    return {
        "user_rpm": round(user_rpm, 2),
        "market_rpm": round(market_rpm, 2),
        "total_rpm": total_rpm,
        "peak_cap_rpm": float(config.TORN_MAX_REQ_PER_MIN),
    }


def render_dashboard(
    profile: dict[str, Any],
    market_data: dict[str, Any],
    arbitrage_data: dict[str, Any],
    yata_data: dict[str, Any],
    bag_state: dict[str, Any],
    alerts_sent: list[str],
    rate_count: int,
    cycle_num: int,
    cycle_mode: str,
    next_user_poll: int,
    next_market_in: int,
    bazaar_report: dict[str, Any] | None = None,
    next_bazaar_in: int | None = None,
    flight_recommendation: dict[str, Any] | None = None,
    display_report: dict[str, Any] | None = None,
    next_display_in: int | None = None,
    liquidation_report: dict[str, Any] | None = None,
    ready_museum_sets: dict[str, Any] | None = None,
    stocks_summary: dict[str, Any] | None = None,
    roi_report: dict[str, Any] | None = None,
    excess_blood_report: dict[str, Any] | None = None,
) -> None:
    """Render a clean terminal status dashboard."""
    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    acct = profile.get("profile") or {}
    status = acct.get("status") or {}
    bars = profile.get("bars") or {}
    cooldowns = profile.get("cooldowns") or {}
    money = profile.get("money") or {}
    bank = money.get("city_bank") or {}
    travel = profile.get("travel") or {}
    faction = profile.get("faction") or {}
    networth = profile.get("networth") or {}
    oc = profile.get("organized_crime") or {}

    bank_amt = int(bank.get("amount") or 0)
    bank_eta = "MATURED!" if bank.get("is_matured") else _fmt_duration(bank.get("time_left"))
    energy = bars.get("energy") or {}
    nerve = bars.get("nerve") or {}
    life = bars.get("life") or {}
    life_curr = int(life.get("current") or 0)
    life_max = int(life.get("maximum") or 0)
    life_pct = (life_curr / life_max * 100.0) if life_max > 0 else 0.0

    if travel.get("is_flying"):
        loc_str = f"Flying -> {travel.get('destination')} (ETA {_fmt_duration(travel.get('time_left'))})"
    elif travel.get("is_abroad"):
        loc_str = f"ABROAD in {travel.get('destination')} (MUG EXPOSURE!)"
    else:
        loc_str = "Torn City"

    war_str = "ACTIVE WAR" if faction.get("in_active_war") else "Peacetime"
    rw = faction.get("ranked_war") or {}
    if rw.get("state") == "upcoming":
        war_str = f"RW in {_fmt_duration(rw.get('starts_in'))} [NO LONG-HAUL]"
    elif rw.get("state") == "active":
        war_str = "ACTIVE RANKED WAR [NO LONG-HAUL]"
    elif rw.get("state") == "scheduled":
        war_str = f"RW scheduled ({_fmt_duration(rw.get('starts_in'))})"

    chain = faction.get("chain") or {}
    chain_curr = int(chain.get("current") or 0)
    chain_timeout = int(chain.get("timeout") or 0)
    chain_part = f" | Chain: {chain_curr} ({chain_timeout}s)" if chain_curr > 0 else ""

    hosp = profile.get("hospital") or {}
    status_str = str(status.get("state", "?"))
    if hosp.get("in_hospital") and hosp.get("time_left"):
        status_str = f"Hospital ({_fmt_duration(hosp.get('time_left'))})"

    edu = profile.get("education") or {}
    edu_str = "FINISHED!" if edu.get("is_finished") else _fmt_duration(edu.get("education_timeleft"))

    if is_oc_countdown_active(oc):
        oc_eta = _fmt_duration(oc.get("time_left")) if oc.get("time_left") is not None else "Ready"
        oc_flags: list[str] = []
        if oc.get("is_imminent"):
            oc_flags.append("IMMINENT <=30m")
        elif oc.get("is_no_fly_window"):
            oc_flags.append("NO-FLY <=3h")
        if oc.get("suppress_overseas_alerts"):
            oc_flags.append("FLIGHT ALERTS SUPPRESSED <=4h")
        flag_suffix = f" [{' | '.join(oc_flags)}]" if oc_flags else ""
        oc_line = f"{oc.get('name')} ({oc.get('status')}) | Ready in: {oc_eta}{flag_suffix}"
    elif oc.get("is_recruiting") or str(oc.get("status") or "").strip().lower() == "recruiting":
        oc_line = f"{oc.get('name') or 'Organized Crime'} ({oc.get('status') or 'Recruiting'}) | Waiting for slots — no flight block"
    elif oc.get("ok") is False:
        oc_line = f"Error — {oc.get('error')}"
    else:
        oc_line = "None active"

    bag_count = bag_state.get("empty_blood_bags")
    if bag_count is None:
        bag_str = "Unset (run --set-bags <N>)"
    else:
        low_tag = f" [LOW <{config.EMPTY_BLOOD_BAG_LOW_THRESHOLD}!]" if bag_state.get("low_stock") else ""
        draw_tag = " [Draw detected -1]" if bag_state.get("draw_detected") else ""
        bag_str = f"{bag_count}{low_tag}{draw_tag}"

    rpm_est = estimate_average_rpm()
    med_cd = int(cooldowns.get("medical") or 0)
    max_med = int(cooldowns.get("max_medical") or config.BASE_MAX_MEDICAL_COOLDOWN_SECONDS)

    raw_fv = money.get("faction_vault")
    if raw_fv is None:
        fac_money_obj = money.get("faction")
        raw_fv = fac_money_obj.get("money") if isinstance(fac_money_obj, dict) else 0
    faction_vault = max(0, int(raw_fv or 0))
    effective_stocks = stocks_summary if isinstance(stocks_summary, dict) else (market_data.get("stocks_summary") if isinstance(market_data, dict) else None)
    stocks_value = int((effective_stocks or {}).get("total_value") or money.get("stocks_value") or 0)
    ready_div_cnt = int((effective_stocks or {}).get("ready_count") or 0)
    div_suffix = f" [{ready_div_cnt} Dividend Ready!]" if ready_div_cnt > 0 else ""

    if excess_blood_report and excess_blood_report.get("has_excess"):
        ex_qty = int(excess_blood_report.get("total_sellable_qty") or 0)
        ex_val = int(excess_blood_report.get("total_estimated_value") or 0)
        ex_val_part = f" (~{_fmt_money(ex_val)})" if ex_val > 0 else ""
        excess_blood_suffix = f" | Excess Filled: {ex_qty:,}{ex_val_part}"
    else:
        excess_blood_suffix = ""
    lines = [
        "=" * 78,
        f" TORN $2B WEALTH COMMANDER | Cycle #{cycle_num} ({cycle_mode}) | {now_str}",
        (
            f" Racing: {'ENABLED' if config.ENABLE_RACING else 'DISABLED (post-$2B + PI + HJ)'} | "
            f"API: {rate_count}/{config.TORN_MAX_REQ_PER_MIN} req/60s (Avg {rpm_est['total_rpm']:.2f}/min)"
        ),
        f" Cadence : Next User Poll in {next_user_poll}s | Next Market/YATA Scan in {_fmt_duration(next_market_in)}",
        "=" * 78,
        f" Account : {acct.get('name', '?')} [{acct.get('id', '?')}] Lv {acct.get('level', '?')} | Status: {status_str} | Loc: {loc_str}",
        f" Faction : {faction.get('name') or 'None'} [{faction.get('tag') or '-'}] ({war_str}{chain_part})",
        f" OC      : {oc_line}",
        f" Bars    : Energy {energy.get('current', '?')}/{energy.get('maximum', '?')} | Nerve {nerve.get('current', '?')}/{nerve.get('maximum', '?')} | Life {life_curr}/{life_max} ({life_pct:.0f}%)",
        f" Cooldown: Med {_fmt_duration(med_cd)} / {_fmt_duration(max_med)} | Drug {_fmt_duration(cooldowns.get('drug'))} | Booster {_fmt_duration(cooldowns.get('booster'))} | Edu: {edu_str}",
        f" BloodBag: Empty Bags (731): {bag_str}{excess_blood_suffix}",
        "-" * 78,
        f" Phase 1 : City Bank {_fmt_money(bank_amt)} / {_fmt_money(config.CITY_BANK_GOAL)} | Maturity: {bank_eta}",
        f"           {_progress_bar(bank_amt, config.CITY_BANK_GOAL)}",
        f" Cash    : Wallet {_fmt_money(money.get('wallet'))} | Faction Vault {_fmt_money(faction_vault)} | Stocks {_fmt_money(stocks_value)}{div_suffix} | Net Worth {_fmt_money(networth.get('total'))}",
        "-" * 78,
        f" MUSEUM ARBITRAGE (Points Market 0% fee: {_fmt_money(arbitrage_data.get('point_price'))}/pt | Min Profit: {_fmt_money(config.ARBITRAGE_MIN_PROFIT)})",
    ]

    for key in ("plushie_set", "flower_set"):
        s = (arbitrage_data.get("sets") or {}).get(key) or {}
        flag = "PROFITABLE" if s.get("is_profitable") else "WAIT"
        roi = f"{s['roi_pct']}%" if s.get("roi_pct") is not None else "N/A"
        lines.append(
            f"   * {s.get('label', key):<28} Buy: {_fmt_money(s.get('total_buy_cost')):<11} "
            f"10pt: {_fmt_money(s.get('points_payout_value')):<11} "
            f"Net: {_fmt_money(s.get('net_profit')):<10} ({roi}) [{flag}]"
        )

    bb = arbitrage_data.get("blood_bags") or {}
    best_bb = bb.get("best_bag") or {}
    lines.append(
        f"   * Blood Draw: Empty Bag {_fmt_money(bb.get('empty_bag_price'))} | "
        f"Best Filled: {best_bb.get('name', 'N/A')} @ {_fmt_money(best_bb.get('lowest_price'))} "
        f"(Spread {_fmt_money(best_bb.get('gross_spread'))})"
    )
    if ready_museum_sets and ready_museum_sets.get("has_ready_sets"):
        lines.append(
            f"   * Ready Sets: {ready_museum_sets.get('complete_plushie_sets', 0)} Plushie + "
            f"{ready_museum_sets.get('complete_flower_sets', 0)} Flower = "
            f"{ready_museum_sets.get('total_points', 0)} pts ({_fmt_money(ready_museum_sets.get('points_market_value'))} @ 0% fee)"
        )

    lines.append("-" * 78)
    if yata_data.get("ok"):
        fresh_cnt = len(yata_data.get("fresh_countries") or {})
        stale_cnt = len(yata_data.get("stale_countries") or [])
        sup_note = (
            " [SUPPRESSED: OC <= 4h]"
            if (is_oc_countdown_active(oc) and oc.get("suppress_overseas_alerts"))
            else ""
        )
        t_method = _detect_travel_method(profile)
        t_cap = _detect_travel_capacity(profile, t_method)
        mode_lbl = (flight_recommendation or {}).get("mode_label") or (
            "Museum Set Mode" if _get_profile_unlocks(profile)["museum_unlocked"] else "Direct Resale Mode — Museum Locked"
        )
        lines.append(
            f" YATA OVERSEAS STOCK ({fresh_cnt} fresh <=15m, {stale_cnt} stale filtered){sup_note} — {mode_lbl} [{t_method}, Cap {t_cap}]:"
        )
        if (flight_recommendation or {}).get("rw_banner"):
            lines.append(f"   * {flight_recommendation['rw_banner']}")
        top_pick = (flight_recommendation or {}).get("top_pick")
        if top_pick:
            owned_txt = f"You own: {top_pick['owned']}" if top_pick.get("owned") is not None else "Owned: N/A"
            profit_txt = _fmt_cli_flight_profit(top_pick)
            top_carry = (
                top_pick.get("cash_to_carry")
                if top_pick.get("cash_to_carry") is not None
                else int(int(top_pick.get("cost") or 0) * t_cap)
            )
            lines.append(
                f"   * #1 Pick: {top_pick['country_name']:<14} {top_pick['name']:<20} "
                f"({owned_txt}) Qty: {top_pick['quantity']:<5} Cost: {_fmt_money(top_pick['cost'])} | "
                f"Carry: {_fmt_money(top_carry)}"
                f"{profit_txt}{_fmt_curfew_suffix(top_pick)}{_fmt_bar_warning_suffix(top_pick)}"
            )
            for ru in (flight_recommendation or {}).get("runner_ups") or []:
                ru_owned = f"You own: {ru['owned']}" if ru.get("owned") is not None else "Owned: N/A"
                ru_profit_txt = _fmt_cli_flight_profit(ru)
                ru_carry = (
                    ru.get("cash_to_carry")
                    if ru.get("cash_to_carry") is not None
                    else int(int(ru.get("cost") or 0) * t_cap)
                )
                lines.append(
                    f"   * Runner : {ru['country_name']:<14} {ru['name']:<20} "
                    f"({ru_owned}) Qty: {ru['quantity']:<5} Cost: {_fmt_money(ru['cost'])} | "
                    f"Carry: {_fmt_money(ru_carry)}"
                    f"{ru_profit_txt}{_fmt_curfew_suffix(ru)}{_fmt_bar_warning_suffix(ru)}"
                )
            if (flight_recommendation or {}).get("suppression_reason"):
                lines.append(f"   * Filter : {flight_recommendation['suppression_reason']}")
        elif (flight_recommendation or {}).get("suppression_reason"):
            lines.append(f"   * No safe flights right now — {flight_recommendation['suppression_reason']}")
        else:
            lines.append("   * No non-surplus in-stock destinations right now.")
    else:
        lines.append(f" YATA OVERSEAS STOCK: Error — {yata_data.get('error')}")

    market_errs = market_data.get("errors") or {}
    if market_errs:
        lines.append(f" Market Item Warnings: {len(market_errs)} item(s) failed to fetch.")

    unlocks_dash = _get_profile_unlocks(profile)
    allow_bazaar_dash = unlocks_dash["has_bazaar"]
    allow_display_dash = unlocks_dash["has_display_case"] and config.ENABLE_DISPLAY_CASE_ALERTS

    next_baz_str = _fmt_duration(next_bazaar_in) if next_bazaar_in is not None else "N/A"
    if not allow_bazaar_dash:
        bazaar_line = " Bazaar  : Disabled (No Bazaar detected / BAZAAR_MODE=false)"
    elif bazaar_report is None:
        bazaar_line = f" Bazaar  : Pending | Next check in {next_baz_str}"
    elif not bazaar_report.get("ok"):
        bazaar_line = f" Bazaar  : Error — {bazaar_report.get('error')} | Next check in {next_baz_str}"
    elif bazaar_report.get("total_listings", 0) == 0:
        bazaar_line = f" Bazaar  : Empty (0 items) | Next check in {next_baz_str}"
    else:
        flagged_cnt = len(bazaar_report.get("flagged") or [])
        low_cnt = bazaar_report.get("lower_count", 0)
        raise_cnt = bazaar_report.get("raise_count", 0)
        bazaar_line = (
            f" Bazaar  : {bazaar_report.get('total_listings', 0)} listings | "
            f"{flagged_cnt} need reprice ({low_cnt} LOWER, {raise_cnt} RAISE) | Next check in {next_baz_str}"
        )

    next_disp_str = _fmt_duration(next_display_in) if next_display_in is not None else "N/A"
    if not allow_display_dash:
        disp_reason = (
            "ENABLE_DISPLAY_CASE_ALERTS=false"
            if unlocks_dash["has_display_case"]
            else "No Display Case detected"
        )
        display_line = f" Display : Disabled ({disp_reason})"
    elif display_report is None:
        display_line = f" Display : Pending | Next daily check in {next_disp_str}"
    elif not display_report.get("ok"):
        display_line = f" Display : Error — {display_report.get('error')} | Next check in {next_disp_str}"
    else:
        display_line = (
            f" Display : {display_report.get('total_display_unique', 0)} displayed | "
            f"{display_report.get('missing_count', 0)} owned item(s) missing | Next check in {next_disp_str}"
        )

    if not allow_bazaar_dash:
        liq_line = " Liquidat: Disabled (No Bazaar detected — direct Item Market selling only)"
    elif liquidation_report is None:
        liq_line = " Liquidat: Pending daily check"
    elif not liquidation_report.get("ok"):
        liq_line = f" Liquidat: Error — {liquidation_report.get('error')}"
    elif liquidation_report.get("batch_items"):
        batch_mode = liquidation_report.get("batch_mode")
        mode_tag = "SOLO >$2M" if batch_mode == "solo" else "BATCH <$2M"
        batch_cnt = len(liquidation_report.get("batch_items") or [])
        batch_total = liquidation_report.get("batch_total", 0)
        backlog_stacks = int(liquidation_report.get("backlog_stacks") or 0)
        backlog_val = liquidation_report.get("backlog_value", 0)
        liq_line = (
            f" Liquidat: [{mode_tag}] Today: {batch_cnt} item(s) = {_fmt_money(batch_total)} | "
            f"Backlog: {backlog_stacks} stack(s) (~{_fmt_money(backlog_val)})"
        )
    else:
        liq_line = (
            f" Liquidat: {liquidation_report.get('candidate_count', 0)} sellable stack(s) "
            f"({len(liquidation_report.get('cars') or [])} cars) | "
            f"Unlockable: {_fmt_money(liquidation_report.get('total_unlockable_cash'))}"
        )

    lines.append("-" * 78)
    lines.append(bazaar_line)
    lines.append(display_line)
    lines.append(liq_line)
    effective_roi = roi_report if isinstance(roi_report, dict) else (market_data.get("roi_report") if isinstance(market_data, dict) else None)
    if isinstance(effective_roi, dict) and effective_roi.get("ok"):
        top_blks = effective_roi.get("top_stocks") or []
        blk_str = " | ".join(
            f"{b['acronym']}#{b['next_increment']} {b['roi_apr']:.1f}% ({_fmt_money(b['next_block_cost'])}{'*' if b.get('affordable') else ''})"
            for b in top_blks[:3]
        )
        lines.append(f" ROI Adv : {effective_roi.get('top_recommendation')}")
        if blk_str:
            lines.append(f"           Top Blocks: {blk_str}")
    lines.append(f" Alerts Sent This Cycle: {', '.join(alerts_sent) if alerts_sent else 'None'}")
    lines.append("=" * 78)
    print("\n".join(lines), flush=True)


def run_cycle(
    torn_client: TornClient,
    yata_client: YataClient,
    notifier: DiscordNotifier,
    state_store: LocalStateStore,
    cycle_num: int,
    run_markets: bool = True,
    run_bazaar: bool = False,
    run_display: bool = False,
    run_weekly: bool = False,
    cached_market_data: dict[str, Any] | None = None,
    cached_arbitrage_data: dict[str, Any] | None = None,
    cached_yata_data: dict[str, Any] | None = None,
    cached_bazaar_report: dict[str, Any] | None = None,
    cached_flight_rec: dict[str, Any] | None = None,
    cached_display_report: dict[str, Any] | None = None,
    cached_liquidation_report: dict[str, Any] | None = None,
    cached_ready_sets: dict[str, Any] | None = None,
    last_market_poll_mono: float | None = None,
    last_bazaar_poll_mono: float | None = None,
    send_alerts: bool = True,
) -> tuple[
    dict[str, Any],
    dict[str, Any],
    dict[str, Any],
    dict[str, Any],
    dict[str, Any],
    dict[str, Any] | None,
    dict[str, Any] | None,
    dict[str, Any] | None,
    dict[str, Any] | None,
    dict[str, Any] | None,
    dict[str, Any] | None,
    list[str],
    float,
    float | None,
]:
    """Execute one telemetry cycle, optionally running market/YATA, bazaar, display/liquidation, and weekly checks."""
    profile = torn_client.fetch_account_profile(include_faction=run_markets)
    unlocks = _get_profile_unlocks(profile)
    museum_unlocked = unlocks["museum_unlocked"]
    allow_bazaar = unlocks["has_bazaar"]
    allow_display = unlocks["has_display_case"] and bool(config.ENABLE_DISPLAY_CASE_ALERTS)
    bag_state: dict[str, Any] | None = None

    if send_alerts:
        if not _is_profile_in_torn(profile):
            run_bazaar = False
            run_display_task = False
            run_liquidation_task = False
        else:
            if not run_bazaar and should_run_bazaar_poll(last_bazaar_poll_mono, time.monotonic(), profile):
                run_bazaar = True
            daily_disp_due = run_display or should_run_display_poll(state_store, profile)
            daily_liq_due = daily_disp_due or should_run_daily_liquidation_poll(state_store, profile)
            run_display_task = bool(daily_disp_due and allow_display)
            run_liquidation_task = bool(daily_liq_due and allow_bazaar)
    else:
        run_display_task = bool(run_display and allow_display)
        run_liquidation_task = bool(run_display and allow_bazaar)

    if not allow_bazaar:
        run_bazaar = False

    if run_markets or cached_market_data is None or cached_arbitrage_data is None or cached_yata_data is None:
        travel_method = _detect_travel_method(profile)
        travel_capacity = _detect_travel_capacity(profile, travel_method)
        market_data = torn_client.fetch_all_tracked_markets(include_blood_bags=True)
        arbitrage_data = arbitrage.analyze_markets(market_data)
        raw_stocks = (
            torn_client.fetch_stocks_portfolio(user_stocks=profile.get("stocks"))
            if "stocks" in profile
            else torn_client.fetch_stocks_portfolio()
        )
        stocks_summary: dict[str, Any] | None = (
            raw_stocks if (isinstance(raw_stocks, dict) and "ok" in raw_stocks) else None
        )
        raw_bank = torn_client.fetch_bank_rates()
        bank_rates: dict[str, Any] | None = (
            raw_bank if (isinstance(raw_bank, dict) and "ok" in raw_bank) else None
        )
        if isinstance(market_data, dict):
            market_data["stocks_summary"] = stocks_summary
            market_data["bank_rates"] = bank_rates
        yata_data = yata_client.fetch_overseas_stock()

        inv_mm = torn_client.fetch_museum_and_medical_inventory()
        if inv_mm.get("ok") and inv_mm.get("empty_blood_bags") is not None:
            bag_state = state_store.sync_empty_blood_bags_from_api(inv_mm["empty_blood_bags"])
        owned_counts = inv_mm.get("counts_by_id") if inv_mm.get("ok") else None
        if isinstance(market_data, dict):
            market_data["owned_counts"] = owned_counts

        raw_cat = torn_client.fetch_torn_items_catalog()
        catalog_map = raw_cat.get("catalog") if (isinstance(raw_cat, dict) and raw_cat.get("ok")) else {}
        has_pre_global = isinstance(stocks_summary, dict) and bool(stocks_summary.get("global_stocks"))
        if has_pre_global:
            global_stocks_raw = None
        else:
            raw_gs = torn_client.fetch_global_stocks()
            global_stocks_raw = raw_gs if (isinstance(raw_gs, dict) and raw_gs.get("ok")) else None

        if bank_rates or stocks_summary or global_stocks_raw:
            roi_report: dict[str, Any] | None = roi_advisor.analyze_bank_vs_stocks_roi(
                profile=profile,
                bank_rates=bank_rates,
                stocks_summary=stocks_summary,
                global_stocks_raw=global_stocks_raw,
                items_catalog=catalog_map,
                points_market_price=arbitrage_data.get("point_price"),
            )
        else:
            roi_report = None
        if isinstance(market_data, dict):
            market_data["roi_report"] = roi_report

        oc_obj = profile.get("organized_crime") or {}
        oc_countdown = is_oc_countdown_active(oc_obj)
        oc_time_left = oc_obj.get("time_left") if oc_countdown else None
        rw_obj = (profile.get("faction") or {}).get("ranked_war") or {}
        rw_state = str(rw_obj.get("state") or "")
        rw_is_active = bool(rw_obj.get("rw_is_active")) or rw_state == "active"
        rw_is_upcoming = bool(rw_obj.get("rw_is_upcoming")) or (
            not rw_is_active and rw_state in ("upcoming", "scheduled")
        )
        rw_time_left = (
            rw_obj.get("rw_time_left_seconds")
            if rw_obj.get("rw_time_left_seconds") is not None
            else (rw_obj.get("starts_in") if rw_is_upcoming else None)
        )
        bars_obj = profile.get("bars") or {}
        flight_recommendation = recommend_smart_flights(
            yata_data,
            owned_counts,
            points_market_price=arbitrage_data.get("point_price"),
            travel_method=travel_method,
            travel_capacity=travel_capacity,
            excluded_countries=config.LONG_HAUL_COUNTRIES if rw_is_active else None,
            oc_time_left_seconds=oc_time_left,
            rw_time_left_seconds=rw_time_left,
            rw_is_active=rw_is_active,
            market_items=market_data.get("items") if isinstance(market_data, dict) else None,
            energy_bar=bars_obj.get("energy"),
            nerve_bar=bars_obj.get("nerve"),
            rw_opponent_name=rw_obj.get("rw_opponent_name"),
            rw_start_ts=rw_obj.get("rw_start_ts") or rw_obj.get("start"),
            rw_is_upcoming=rw_is_upcoming,
            museum_unlocked=museum_unlocked,
            has_bazaar=allow_bazaar,
            oc_is_planning=oc_countdown,
        )
        ready_museum_sets = (
            arbitrage.calculate_ready_museum_sets(
                owned_counts,
                arbitrage_data.get("point_price"),
            )
            if museum_unlocked
            else None
        )
        excess_blood_report = liquidation_advisor.analyze_excess_blood_bags(
            owned_counts=owned_counts,
            items_catalog=catalog_map,
            market_items=market_data.get("items") if isinstance(market_data, dict) else None,
        )
        if isinstance(market_data, dict):
            market_data["excess_blood_bags"] = excess_blood_report

        did_market_scan = True
        market_poll_mono = time.monotonic()
        cycle_mode = "USER+MARKET"
    else:
        did_market_scan = False
        market_data = cached_market_data
        arbitrage_data = cached_arbitrage_data
        stocks_summary = (
            cached_market_data.get("stocks_summary")
            if isinstance(cached_market_data, dict) and isinstance(cached_market_data.get("stocks_summary"), dict)
            else None
        )
        owned_counts = (
            cached_market_data.get("owned_counts")
            if isinstance(cached_market_data, dict) and isinstance(cached_market_data.get("owned_counts"), dict)
            else None
        )
        roi_report = (
            cached_market_data.get("roi_report")
            if isinstance(cached_market_data, dict) and isinstance(cached_market_data.get("roi_report"), dict)
            else None
        )
        yata_data = cached_yata_data
        flight_recommendation = cached_flight_rec
        ready_museum_sets = cached_ready_sets
        excess_blood_report = (
            cached_market_data.get("excess_blood_bags")
            if isinstance(cached_market_data, dict)
            else None
        )
        market_poll_mono = last_market_poll_mono if last_market_poll_mono is not None else time.monotonic()
        cycle_mode = "USER-ONLY"

    stocks_value = int(stocks_summary.get("total_value") or 0) if isinstance(stocks_summary, dict) else 0
    if isinstance(profile.get("money"), dict):
        profile["money"]["stocks_value"] = stocks_value

    global last_landing_yata_refresh_ts
    travel_info = profile.get("travel") or {}
    dest_str = str(travel_info.get("destination") or "Torn")
    time_left_val = int(travel_info.get("time_left") or 0)
    status_state = str(((profile.get("profile") or {}).get("status") or {}).get("state") or "")
    is_landed_abroad_okay = (
        not _is_profile_in_torn(profile)
        and time_left_val == 0
        and status_state.strip().lower() not in ("hospital", "jail")
    )
    is_outbound_prelanding = (
        dest_str.strip().lower() != "torn"
        and 0 < time_left_val <= config.FLIGHT_LANDING_THRESHOLD_SECONDS
    )
    is_inbound_prelanding = (
        dest_str.strip().lower() == "torn"
        and 0 < time_left_val <= config.FLIGHT_LANDING_THRESHOLD_SECONDS
    )
    should_fresh_yata = is_landed_abroad_okay or is_outbound_prelanding
    if did_market_scan:
        if should_fresh_yata:
            last_landing_yata_refresh_ts = time.time()
    elif should_fresh_yata:
        now_wall = time.time()
        if (
            last_landing_yata_refresh_ts is None
            or (now_wall - last_landing_yata_refresh_ts) >= LANDING_YATA_REFRESH_COOLDOWN_SECONDS
        ):
            fresh_yata = yata_client.fetch_abroad_stocks()
            last_landing_yata_refresh_ts = now_wall
            if fresh_yata.get("ok"):
                yata_data = fresh_yata
                cycle_mode = f"{cycle_mode}+YATA"

    abroad_buy_rec: dict[str, Any] | None = None
    if should_fresh_yata and isinstance(yata_data, dict) and yata_data.get("ok"):
        eff_method = _detect_travel_method(profile)
        eff_cap = _detect_travel_capacity(profile, eff_method)
        abroad_buy_rec = recommend_abroad_buy(
            dest_str,
            yata_data,
            owned_counts=owned_counts,
            points_market_price=arbitrage_data.get("point_price") if isinstance(arbitrage_data, dict) else None,
            travel_capacity=eff_cap,
            market_items=market_data.get("items") if isinstance(market_data, dict) else None,
            museum_unlocked=museum_unlocked,
            has_bazaar=allow_bazaar,
        )

    if bag_state is None:
        bag_state = state_store.record_observation_and_detect_draw(profile)

    if run_bazaar:
        bazaar_report = bazaar_monitor.run_bazaar_check(
            torn_client,
            prefetched_items=market_data.get("items") if run_markets else None,
        )
        bazaar_poll_mono: float | None = time.monotonic()
        cycle_mode = f"{cycle_mode}+BAZAAR"
    else:
        bazaar_report = cached_bazaar_report
        bazaar_poll_mono = last_bazaar_poll_mono

    if run_display_task:
        display_report = display_collector.run_display_case_check(torn_client)
        if display_report.get("ok") and display_report.get("empty_blood_bags") is not None:
            bag_state = state_store.sync_empty_blood_bags_from_api(display_report["empty_blood_bags"])
        if display_report.get("ok") and run_liquidation_task:
            liquidation_report = liquidation_advisor.run_liquidation_check(
                torn_client,
                display_report.get("inventory_items") or [],
                display_report.get("display_items") or [],
                prefetched_market_items=market_data.get("items") if isinstance(market_data, dict) else None,
            )
            if isinstance(liquidation_report, dict) and isinstance(liquidation_report.get("excess_blood_bags"), dict):
                excess_blood_report = liquidation_report["excess_blood_bags"]
            if send_alerts:
                state_store.mark_daily_display_ran()
        elif display_report.get("ok"):
            liquidation_report = None
            if send_alerts:
                state_store.mark_daily_display_ran()
        else:
            liquidation_report = cached_liquidation_report if allow_bazaar else None
        cycle_mode = f"{cycle_mode}+DISPLAY"
    elif run_liquidation_task:
        display_report = None
        inv_res = torn_client.fetch_inventory(config.INVENTORY_CATEGORIES)
        if inv_res.get("ok"):
            if inv_res.get("empty_blood_bags") is not None:
                bag_state = state_store.sync_empty_blood_bags_from_api(inv_res["empty_blood_bags"])
            disp_items = (profile.get("items") or {}).get("display") or [] if unlocks["has_display_case"] else []
            liquidation_report = liquidation_advisor.run_liquidation_check(
                torn_client,
                inv_res.get("items") or [],
                disp_items,
                prefetched_market_items=market_data.get("items") if isinstance(market_data, dict) else None,
            )
            if isinstance(liquidation_report, dict) and isinstance(liquidation_report.get("excess_blood_bags"), dict):
                excess_blood_report = liquidation_report["excess_blood_bags"]
            if send_alerts:
                state_store.mark_daily_display_ran()
        else:
            liquidation_report = {
                "ok": False,
                "permission_error": bool(inv_res.get("permission_error")),
                "error": inv_res.get("error") or "Inventory fetch failed",
                "candidate_count": 0,
                "batch_items": [],
            }
        cycle_mode = f"{cycle_mode}+LIQUIDATION"
    else:
        display_report = cached_display_report if allow_display else None
        liquidation_report = cached_liquidation_report if allow_bazaar else None

    weekly_report: dict[str, Any] | None = None
    if run_weekly:
        weekly_report = state_store.build_weekly_wealth_report(
            profile,
            persist=send_alerts,
            stocks_value=stocks_value,
        )
        cycle_mode = f"{cycle_mode}+WEEKLY"

    compact_market = {
        "fetched_at": market_data.get("fetched_at"),
        "points_lowest": (market_data.get("points") or {}).get("lowest_price"),
        "tracked_items_count": len(market_data.get("items") or {}),
        "error_count": len(market_data.get("errors") or {}),
        "lowest_prices": {
            str(item_id): {
                "name": entry.get("name"),
                "lowest_price": entry.get("lowest_price"),
                "lowest_amount": entry.get("lowest_amount"),
            }
            for item_id, entry in (market_data.get("items") or {}).items()
        },
    }
    compact_display = (
        {k: v for k, v in display_report.items() if k not in ("inventory_items", "display_items")}
        if display_report
        else None
    )
    torn_client.save_account_snapshot(
        profile,
        market_summary=compact_market,
        arbitrage_summary=arbitrage_data,
        local_state_summary=bag_state,
        bazaar_summary=bazaar_report,
        display_summary=compact_display,
        flight_recommendation=flight_recommendation,
        liquidation_summary=liquidation_report,
        stocks_summary=stocks_summary,
    )

    return_prep_ctx: dict[str, Any] | None = None
    if is_inbound_prelanding:
        return_prep_ctx = {
            "pending_daily_display": (allow_display or allow_bazaar) and state_store.should_run_daily_display_check(),
            "pending_bazaar": allow_bazaar and (
                bazaar_poll_mono is None
                or (time.monotonic() - bazaar_poll_mono) >= config.BAZAAR_POLL_SECONDS
            ),
        }

    alerts_sent = (
        notifier.evaluate_and_notify(
            profile,
            arbitrage_data,
            yata_data,
            bag_state=bag_state,
            bazaar_report=bazaar_report if run_bazaar else None,
            flight_recommendation=flight_recommendation,
            display_report=display_report if run_display_task else None,
            liquidation_report=liquidation_report if run_liquidation_task else None,
            ready_museum_sets=ready_museum_sets,
            weekly_report=weekly_report if run_weekly else None,
            abroad_buy_recommendation=abroad_buy_rec,
            stocks_summary=stocks_summary,
            roi_report=roi_report,
            return_prep_context=return_prep_ctx,
            state_store=state_store,
            market_items=market_data.get("items") if isinstance(market_data, dict) else None,
            owned_counts=owned_counts,
            excess_blood_report=excess_blood_report,
        )
        if send_alerts
        else []
    )

    if send_alerts:
        my_user_id = (profile.get("profile") or {}).get("id")
        atk_check = state_store.get_new_incoming_attacks(
            profile.get("attacks") or [],
            my_user_id=my_user_id,
            persist_seed=True,
        )
        for new_atk in atk_check.get("new_attacks") or []:
            intel = attack_intel.analyze_incoming_attack(new_atk, profile.get("battlestats"))
            if notifier.send_incoming_attack_alert(new_atk, intel):
                alerts_sent.append("incoming_attack")
            if new_atk.get("id") is not None:
                state_store.set_last_seen_incoming_attack_id(int(new_atk["id"]))

    next_user_poll = compute_next_user_poll_interval(profile)
    elapsed_market = int(time.monotonic() - market_poll_mono)
    next_market_in = max(0, config.MARKET_POLL_SECONDS - elapsed_market)
    if bazaar_poll_mono is not None:
        elapsed_bazaar = int(time.monotonic() - bazaar_poll_mono)
        next_bazaar_in: int | None = max(0, config.BAZAAR_POLL_SECONDS - elapsed_bazaar)
    else:
        next_bazaar_in = 0

    next_display_in: int | None = _seconds_until_next_daily_display(state_store)

    render_dashboard(
        profile=profile,
        market_data=market_data,
        arbitrage_data=arbitrage_data,
        yata_data=yata_data,
        bag_state=bag_state,
        alerts_sent=alerts_sent,
        rate_count=torn_client.rate_limiter.requests_in_window(),
        cycle_num=cycle_num,
        cycle_mode=cycle_mode,
        next_user_poll=next_user_poll,
        next_market_in=next_market_in,
        bazaar_report=bazaar_report,
        next_bazaar_in=next_bazaar_in,
        flight_recommendation=flight_recommendation,
        display_report=display_report,
        next_display_in=next_display_in,
        liquidation_report=liquidation_report,
        ready_museum_sets=ready_museum_sets,
        stocks_summary=stocks_summary,
        roi_report=roi_report,
        excess_blood_report=excess_blood_report,
    )
    return (
        profile,
        market_data,
        arbitrage_data,
        yata_data,
        bag_state,
        bazaar_report,
        flight_recommendation,
        display_report,
        liquidation_report,
        ready_museum_sets,
        weekly_report,
        alerts_sent,
        market_poll_mono,
        bazaar_poll_mono,
    )


def run_dry_run(no_discord: bool = False) -> int:
    """Verify .env, Torn API v2, OC, Inventory/Display, Liquidation, Smart Flights, Weekly ETA, Bazaar, YATA, and Discord."""
    print("[DRY-RUN] Verifying .env configuration...")
    missing = config.validate_config()
    if missing:
        print(f"[DRY-RUN] FAIL — Missing required .env keys: {', '.join(missing)}", file=sys.stderr)
        return 1
    ping_status = "enabled" if config.DISCORD_USER_ID else "optional/unset"
    print(f"[DRY-RUN] PASS — .env loaded (TORN_API_KEY, Discord webhook configured; user_ping={ping_status}).")

    torn_client = TornClient()
    yata_client = YataClient()
    notifier = DiscordNotifier(enabled=not no_discord)
    routing_summary = notifier.get_channel_routing_summary()
    routing_str = " | ".join(f"{ch}={routing_summary[ch]}" for ch in ("urgent", "travel", "finance", "combat", "status"))
    print(f"[DRY-RUN] Discord Channel Routing: {routing_str}")
    state_store = LocalStateStore()
    rpm_est = estimate_average_rpm()

    try:
        (
            profile,
            _market_data,
            arbitrage_data,
            yata_data,
            bag_state,
            bazaar_report,
            flight_rec,
            display_report,
            liquidation_report,
            ready_museum_sets,
            weekly_report,
            _alerts,
            _mp,
            _bp,
        ) = run_cycle(
            torn_client=torn_client,
            yata_client=yata_client,
            notifier=notifier,
            state_store=state_store,
            cycle_num=1,
            run_markets=True,
            run_bazaar=True,
            run_display=True,
            run_weekly=True,
            send_alerts=False,
        )
    except TornAPIError as exc:
        print(f"[DRY-RUN] FAIL — Torn API error: {exc}", file=sys.stderr)
        return 1

    unlocks = _get_profile_unlocks(profile)
    allow_bazaar = unlocks["has_bazaar"]
    allow_display = unlocks["has_display_case"] and bool(config.ENABLE_DISPLAY_CASE_ALERTS)
    curfew_lbl = (
        "disabled"
        if config.SLEEP_START_HOUR == config.SLEEP_END_HOUR
        else f"{config.SLEEP_START_HOUR:02d}:00-{config.SLEEP_END_HOUR:02d}:00"
    )
    print(
        "[DRY-RUN] Account Unlocks & Progression: "
        f"museum_unlocked={unlocks['museum_unlocked']} (mode={config.MUSEUM_MODE}) | "
        f"has_bazaar={unlocks['has_bazaar']} (mode={config.BAZAAR_MODE}) | "
        f"has_display_case={unlocks['has_display_case']} (mode={config.DISPLAY_CASE_MODE}, "
        f"alerts={'on' if config.ENABLE_DISPLAY_CASE_ALERTS else 'off'}) | "
        f"travel={_detect_travel_method(profile)} | curfew={curfew_lbl}"
    )

    oc = profile.get("organized_crime") or {}
    oc_ok = bool(oc.get("ok"))
    bazaar_ok = True if not allow_bazaar else bool(bazaar_report and bazaar_report.get("ok"))
    display_ok = True if not allow_display else bool(display_report and display_report.get("ok"))
    liquidation_ok = True if not allow_bazaar else bool(liquidation_report and liquidation_report.get("ok"))
    stocks_summary = (_market_data or {}).get("stocks_summary") if isinstance(_market_data, dict) else None
    stocks_ok = bool(stocks_summary and stocks_summary.get("ok"))
    bank_rates = (_market_data or {}).get("bank_rates") if isinstance(_market_data, dict) else None
    bank_rates_ok = bool(bank_rates and bank_rates.get("ok"))
    roi_report = (_market_data or {}).get("roi_report") if isinstance(_market_data, dict) else None
    snapshot_ok = config.SNAPSHOT_PATH.exists() and config.SNAPSHOT_PATH.stat().st_size > 0
    yata_ok = bool(yata_data.get("ok"))

    owned_counts_live = (_market_data or {}).get("owned_counts") if isinstance(_market_data, dict) else None
    if isinstance(owned_counts_live, dict):
        stock_by_id: dict[int, int] = {}
        for cinfo in (yata_data.get("fresh_countries") or {}).values():
            for entry in cinfo.get("items") or []:
                if entry.get("id") is not None:
                    stock_by_id[int(entry["id"])] = int(entry.get("quantity") or 0)
        inv_rows: list[tuple[int, int, str, str, str, int | None]] = []
        for iid, meta in config.PLUSHIES.items():
            cc = str(meta.get("country") or "")
            if cc != "torn":
                cname = config.YATA_COUNTRY_NAMES.get(cc, cc.upper())
                inv_rows.append((int(owned_counts_live.get(iid, 0)), iid, "Plushie", cname, str(meta["name"]), stock_by_id.get(iid)))
        for iid, meta in config.FLOWERS.items():
            cc = str(meta.get("country") or "")
            if cc != "torn":
                cname = config.YATA_COUNTRY_NAMES.get(cc, cc.upper())
                inv_rows.append((int(owned_counts_live.get(iid, 0)), iid, "Flower", cname, str(meta["name"]), stock_by_id.get(iid)))
        inv_rows.sort(key=lambda r: (r[0], r[3], r[4]))
        print(f"[DRY-RUN] Live Overseas Museum Inventory ({len(inv_rows)} tracked items, sorted by owned asc):")
        print("   Owned | ID  | Cat     | Country        | Item                 | YATA Stock")
        for owned_val, iid, cat_lbl, cname, iname, yqty in inv_rows:
            qty_str = f"{yqty:,}" if yqty is not None else "N/A"
            print(f"   {owned_val:>5} | {iid:>3} | {cat_lbl:<7} | {cname:<14} | {iname:<20} | {qty_str}")

    if flight_rec and flight_rec.get("ok"):
        top5 = (flight_rec.get("recommendations") or [])[:5]
        skipped_cnt = len(flight_rec.get("skipped_surplus") or [])
        cap_val = int(flight_rec.get("travel_capacity") or config.TRAVEL_CAPACITY)
        print(
            f"[DRY-RUN] Smart Flight Recommendation ({flight_rec.get('mode_label', 'Museum Set Mode')}, "
            f"mode={flight_rec.get('valuation_mode')}, "
            f"inventory_aware={flight_rec.get('inventory_aware')}, "
            f"cap={cap_val}, surplus_cap={flight_rec.get('surplus_cap')}, skipped_surplus={skipped_cnt}):"
        )
        if flight_rec.get("rw_banner"):
            print(f"   * {flight_rec['rw_banner']}")
        if top5:
            for idx, rec in enumerate(top5, start=1):
                label = "#1 Pick" if idx == 1 else f"#{idx}     "
                rec_profit = _fmt_cli_flight_profit(rec)
                rec_carry = (
                    rec.get("cash_to_carry")
                    if rec.get("cash_to_carry") is not None
                    else int(int(rec.get("cost") or 0) * cap_val)
                )
                print(
                    f"   * {label}: {rec['country_name']} — {rec['name']} "
                    f"(You own: {rec.get('owned')}){rec_profit} | Stock: {rec['quantity']:,} @ {_fmt_money(rec['cost'])} | "
                    f"Carry: {_fmt_money(rec_carry)}"
                    f"{_fmt_curfew_suffix(rec)}{_fmt_bar_warning_suffix(rec)}"
                )
            if flight_rec.get("suppression_reason"):
                print(f"   * Conflict Filter: {flight_rec['suppression_reason']}")
        elif flight_rec.get("suppression_reason"):
            print(f"   * No safe flights right now — {flight_rec['suppression_reason']}")
        else:
            print("   * No non-surplus in-stock destinations right now.")

    if ready_museum_sets and ready_museum_sets.get("available"):
        print(
            f"[DRY-RUN] Museum Ready Sets: {ready_museum_sets.get('complete_plushie_sets')} Plushie set(s) + "
            f"{ready_museum_sets.get('complete_flower_sets')} Flower set(s) = "
            f"{ready_museum_sets.get('total_points')} pts ({_fmt_money(ready_museum_sets.get('points_market_value'))})"
        )

    if stocks_ok and stocks_summary is not None:
        print(
            f"[DRY-RUN] Stock Portfolio: {stocks_summary.get('holdings_count', 0)} holding(s) | "
            f"Total Value: {_fmt_money(stocks_summary.get('total_value'))} | "
            f"Ready Dividends: {stocks_summary.get('ready_count', 0)}"
        )
        for st in stocks_summary.get("holdings") or []:
            div_tag = " [DIVIDEND READY!]" if (st.get("benefit_ready") and not st.get("benefit_passive")) else ""
            print(
                f"   * [{st['acronym']}] {st['name']:<26} {st['shares']:,} shares @ "
                f"${st['current_price']:,.2f} = {_fmt_money(st['total_value'])}{div_tag}"
            )
    else:
        print(f"[DRY-RUN] Stock Portfolio Error: {stocks_summary.get('error') if stocks_summary else 'Unavailable'}")

    if roi_report and roi_report.get("ok"):
        bb = roi_report.get("bank_benchmark") or {}
        print(
            f"[DRY-RUN] Bank vs. Stock ROI ({roi_report.get('bank_merits')} merits"
            f"{', +10% TCI' if roi_report.get('owns_tci') else ''}): "
            f"Bank {bb.get('active_term')} eff. {bb.get('active_effective_apr', 0.0):.2f}% "
            f"(2m/3m {bb.get('effective_long_apr', 0.0):.2f}%) | {roi_report.get('top_recommendation')}"
        )
        for idx, blk in enumerate(roi_report.get("top_stocks") or [], start=1):
            aff = " [AFFORDABLE]" if blk.get("affordable") else ""
            print(
                f"   * #{idx} Stock Block: {blk['acronym']}#{blk['next_increment']} "
                f"({blk['payout_label']}) -> {blk['roi_apr']:.2f}% APR | "
                f"Cost: {_fmt_money(blk['next_block_cost'])} ({blk.get('payback_days')}d payback){aff}"
            )

    if weekly_report and weekly_report.get("ok"):
        print(
            f"[DRY-RUN] Weekly Wealth & $2B ETA: Bank {_fmt_money(weekly_report.get('city_bank'))} "
            f"({weekly_report.get('progress_pct')}%) | Faction Vault: {_fmt_money(weekly_report.get('faction_vault'))} | "
            f"Stocks: {_fmt_money(weekly_report.get('stocks_value'))} | "
            f"Liquid Cash: {_fmt_money(weekly_report.get('total_tracked_cash'))} | ETA: {weekly_report.get('eta_date')}"
        )

    if not allow_display:
        print("[DRY-RUN] Display Case Collector: Skipped (Display Case unowned or ENABLE_DISPLAY_CASE_ALERTS=false).")
    elif display_ok and display_report is not None:
        missing_list = display_report.get("missing_items") or []
        print(
            f"[DRY-RUN] Display Case Collector: {display_report.get('total_display_unique')} displayed | "
            f"{display_report.get('total_inventory_unique')} owned unique | "
            f"{len(missing_list)} missing from Display Case | "
            f"Empty Blood Bags (731): {bag_state.get('empty_blood_bags')}"
        )
        for it in missing_list[:10]:
            print(f"   * Move to Display: [{it['category']}] {it['name']} (x{it['amount']})")
        if len(missing_list) > 10:
            print(f"   * ... + {len(missing_list) - 10} more item(s)")
    else:
        print(f"[DRY-RUN] Display Case Check Error: {display_report.get('error') if display_report else 'Unknown'}")

    if not allow_bazaar:
        print("[DRY-RUN] Liquidation Advisor: Skipped (No Bazaar detected / BAZAAR_MODE=false).")
    elif liquidation_ok and liquidation_report is not None:
        batch_items = liquidation_report.get("batch_items") or []
        print(
            f"[DRY-RUN] Liquidation Advisor (catalog={liquidation_report.get('catalog_count')} items, "
            f"lookups={liquidation_report.get('market_lookups', 0)}): "
            f"{liquidation_report.get('mode_banner', 'Daily Safe Bazaar Batch (< $2M Cap)')}"
        )
        if batch_items:
            for item in batch_items:
                is_blood = bool(item.get("is_blood_bag"))
                tag = "BLOOD" if is_blood else ("CAR" if item.get("is_car") else item.get("category", "Item"))
                disp_note = (
                    f"kept {int(item.get('reserve_kept') or 0)} reserve"
                    if is_blood
                    else ("in display" if item.get("in_display", True) else "kept 1 for display")
                )
                mkt_str = (
                    _fmt_money(item.get("lowest_market_price"))
                    if item.get("lowest_market_price")
                    else f"{_fmt_money(item.get('reference_market_price'))} (cat)"
                )
                print(
                    f"   * [{tag}] {item['name']:<24} List {item['recommended_qty']} of {item['sellable_qty']} excess "
                    f"({disp_note}) | Mkt: {mkt_str} -> Rec(-2%): {_fmt_money(item['recommended_price'])} | "
                    f"Line Total: {_fmt_money(item['line_total'])}"
                )
            print(
                f"   * Batch Total: {_fmt_money(liquidation_report.get('batch_total'))} | "
                f"Remaining Excess Backlog: {liquidation_report.get('backlog_stacks', 0)} stack(s), "
                f"{liquidation_report.get('backlog_units', 0)} unit(s) (~{_fmt_money(liquidation_report.get('backlog_value'))}) | "
                f"Total Unlockable: {_fmt_money(liquidation_report.get('total_unlockable_cash'))}"
            )
        else:
            print(
                f"   * No sellable liquidation batch ({liquidation_report.get('candidate_count', 0)} candidate(s), "
                f"Unlockable: {_fmt_money(liquidation_report.get('total_unlockable_cash'))})"
            )
    else:
        print(f"[DRY-RUN] Liquidation Advisor Error: {liquidation_report.get('error') if liquidation_report else 'Unknown'}")

    ex_blood_dry = (_market_data or {}).get("excess_blood_bags") if isinstance(_market_data, dict) else None
    if isinstance(ex_blood_dry, dict) and ex_blood_dry.get("ok"):
        ex_mode = (
            f"USER_BLOOD_TYPE={ex_blood_dry['user_blood_type']}"
            if ex_blood_dry.get("user_blood_type")
            else "Combined Reserve Fallback"
        )
        print(
            f"[DRY-RUN] Excess Filled Blood Bags ({ex_mode}, keep={ex_blood_dry.get('blood_bag_reserve')}, "
            f"irr_keep={ex_blood_dry.get('irradiated_reserve')}): "
            f"{ex_blood_dry.get('total_sellable_qty', 0)} sellable (~{_fmt_money(ex_blood_dry.get('total_estimated_value'))})"
        )
        for brow in ex_blood_dry.get("sellable_bags") or []:
            print(
                f"   * {brow['name']:<24} Sell x{brow['sellable_qty']:<4} "
                f"(kept {brow['reserve_kept']} reserve, owned {brow['owned_qty']}) | "
                f"Est.: {_fmt_money(brow['total_value'])}"
            )

    if not allow_bazaar:
        print("[DRY-RUN] Bazaar Price Recommendations: Skipped (No Bazaar detected / BAZAAR_MODE=false).")
    elif bazaar_ok and bazaar_report is not None:
        flagged = bazaar_report.get("flagged") or []
        print(
            f"[DRY-RUN] Bazaar Price Recommendations "
            f"({bazaar_report.get('total_listings', 0)} listings, {bazaar_report.get('api_lookups', 0)} new market lookups):"
        )
        if flagged:
            for item in flagged[:8]:
                print(
                    f"   * {item['action']:<5} {item['name']:<24} x{item['quantity']:<4} "
                    f"Bazaar: {_fmt_money(item['current_price']):<10} "
                    f"Mkt: {_fmt_money(item['lowest_market_price']):<10} "
                    f"Rec(-2%): {_fmt_money(item['recommended_price'])}"
                )
            if len(flagged) > 8:
                print(f"   * ... + {len(flagged) - 8} more item(s)")
        elif bazaar_report.get("total_listings", 0) == 0:
            print("   * Bazaar is empty (0 listings).")
        else:
            print("   * All bazaar prices are within the 1% deadband of -2% Item Market target.")
    else:
        print(f"[DRY-RUN] Bazaar Check Error: {bazaar_report.get('error') if bazaar_report else 'Unknown'}")

    my_user_id = (profile.get("profile") or {}).get("id")
    incoming_list = attack_intel.extract_incoming_attacks(profile.get("attacks") or [], my_user_id=my_user_id)
    if incoming_list:
        latest_atk = incoming_list[-1]
        atk_intel = attack_intel.analyze_incoming_attack(latest_atk, profile.get("battlestats"))
        att_info = atk_intel.get("attacker") or {}
        att_lbl = "Stealthed" if atk_intel.get("is_stealthed") else f"{att_info.get('name')} [{att_info.get('id')}] (Lv {att_info.get('level')})"
        rw_lbl = " [RANKED WAR]" if atk_intel.get("is_ranked_war") else ""
        ff_lbl = (atk_intel.get("fair_fight") or {}).get("label")
        print(
            f"[DRY-RUN] Incoming Attack Intel (latest #{atk_intel.get('attack_id')}, "
            f"{len(incoming_list)} incoming in recent log): "
            f"{att_lbl} | {atk_intel.get('result')}{rw_lbl} | Respect Lost: {atk_intel.get('respect_loss'):.2f}"
        )
        print(f"   * Fair Fight Math: {ff_lbl}")
        if (atk_intel.get("tornstats") or {}).get("available"):
            ts_s = atk_intel["tornstats"]
            print(f"   * TornStats Spy : Total {ts_s['total']:,} ({ts_s.get('age')})")
        if (atk_intel.get("ffscouter") or {}).get("available"):
            ff_s = atk_intel["ffscouter"]
            print(f"   * FFScouter     : Est. {ff_s.get('bs_estimate_human')}")
        print(f"   * Verdict       : {atk_intel.get('verdict')} (source: {atk_intel.get('best_source')})")
        attack_intel_ok = True
    else:
        print("[DRY-RUN] Incoming Attack Intel: No incoming attacks found in recent log.")
        attack_intel_ok = True

    discord_ok = True
    if not no_discord:
        discord_ok = notifier.send_startup_test(
            profile=profile,
            yata_data=yata_data,
            arbitrage_data=arbitrage_data,
            avg_rpm=rpm_est["total_rpm"],
            channel="default",
            is_dry_run=True,
        )

    print(
        "[DRY-RUN] Steady-State API Budget: "
        f"User={rpm_est['user_rpm']:.2f}/min (every {config.USER_POLL_SECONDS}s, or {config.USER_POLL_LANDING_SECONDS}s when landing <= {config.FLIGHT_FAST_POLL_THRESHOLD_SECONDS}s) + "
        f"Market={rpm_est['market_rpm']:.2f}/min (every {config.MARKET_POLL_SECONDS}s) = "
        f"{rpm_est['total_rpm']:.2f} avg req/min (Cap: {config.TORN_MAX_REQ_PER_MIN} req/min)"
    )
    print(
        "[DRY-RUN] Summary: "
        f"env=PASS | torn_api=PASS | organized_crime={'PASS' if oc_ok else 'FAIL'} | "
        f"bazaar={'SKIPPED' if not allow_bazaar else ('PASS' if bazaar_ok else 'FAIL')} | "
        f"display_check={'SKIPPED' if not allow_display else ('PASS' if display_ok else 'FAIL')} | "
        f"liquidation={'SKIPPED' if not allow_bazaar else ('PASS' if liquidation_ok else 'FAIL')} | "
        f"stocks={'PASS' if stocks_ok else 'FAIL'} | "
        f"bank_rates={'PASS' if bank_rates_ok else 'FAIL'} | attack_intel={'PASS' if attack_intel_ok else 'FAIL'} | "
        f"snapshot={'PASS' if snapshot_ok else 'FAIL'} | yata_api={'PASS' if yata_ok else 'FAIL'} | "
        f"discord_embed={'SKIPPED' if no_discord else ('PASS' if discord_ok else 'FAIL')}"
    )
    return 0 if (oc_ok and bazaar_ok and display_ok and liquidation_ok and stocks_ok and bank_rates_ok and attack_intel_ok and snapshot_ok and yata_ok and discord_ok) else 1


def main() -> int:
    _configure_stdio()
    parser = argparse.ArgumentParser(description="Torn $2B Wealth Commander")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Verify .env, Torn API v2, OC parsing, YATA API, snapshot export, and Discord test embed.",
    )
    parser.add_argument(
        "--no-discord",
        action="store_true",
        help="Disable sending Discord webhook messages.",
    )
    parser.add_argument(
        "--set-bags",
        type=int,
        default=None,
        metavar="COUNT",
        help="Set current Empty Blood Bag (Item 731) inventory count in local_state.json and exit.",
    )
    parser.add_argument(
        "--worker",
        action="store_true",
        help="Run the monitoring loop directly without the auto-reload supervisor.",
    )
    args = parser.parse_args()

    if args.set_bags is not None:
        if args.set_bags < 0:
            print("Error: --set-bags COUNT must be 0 or greater.", file=sys.stderr)
            return 1
        state = LocalStateStore().set_empty_blood_bags(args.set_bags)
        print(
            f"Saved Empty Blood Bag (731) count = {state['empty_blood_bags']} "
            f"to {config.LOCAL_STATE_PATH} (updated {state['empty_blood_bags_updated_at']})."
        )
        return 0

    if args.dry_run:
        return run_dry_run(no_discord=args.no_discord)

    if args.worker:
        return run_worker(no_discord=args.no_discord)

    extra_args: list[str] = ["--no-discord"] if args.no_discord else []
    return run_supervisor(extra_args=extra_args)


SUPERVISOR_EXCLUDED_DIRS = {".venv", "__pycache__", ".git"}


def collect_watched_mtimes(watch_dir: Path = config.BASE_DIR) -> dict[str, float]:
    """Collect modification times for all *.py files (excluding .venv/__pycache__) and .env."""
    mtimes: dict[str, float] = {}
    root = Path(watch_dir)
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SUPERVISOR_EXCLUDED_DIRS]
        for fname in filenames:
            if not fname.endswith(".py"):
                continue
            fpath = Path(dirpath) / fname
            try:
                rel = fpath.relative_to(root).as_posix()
                mtimes[rel] = os.path.getmtime(fpath)
            except OSError:
                continue

    env_path = root / ".env"
    try:
        if env_path.exists():
            mtimes[".env"] = os.path.getmtime(env_path)
    except OSError:
        pass
    return mtimes


def detect_changed_files(prev_mtimes: dict[str, float], curr_mtimes: dict[str, float]) -> list[str]:
    """Return sorted list of files added, removed, or modified since the last scan."""
    all_keys = set(prev_mtimes.keys()) | set(curr_mtimes.keys())
    changed = [key for key in all_keys if prev_mtimes.get(key) != curr_mtimes.get(key)]
    return sorted(changed)


def _terminate_process(proc: subprocess.Popen[Any] | None, timeout: float = 5.0) -> None:
    """Gracefully terminate a child worker process and force-kill if it does not exit in time."""
    if proc is None or proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        try:
            proc.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
            pass
    except OSError:
        pass


def _ts_now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def run_worker(no_discord: bool = False) -> int:
    """Execute the split-interval monitoring loop."""
    missing = config.validate_config()
    if missing:
        print(f"Missing required .env keys: {', '.join(missing)}", file=sys.stderr)
        return 1

    stop_event = threading.Event()

    def _handle_signal(signum: int, _frame: Any) -> None:
        print(f"\nReceived signal {signum}; shutting down worker gracefully...", flush=True)
        stop_event.set()

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    torn_client = TornClient(stop_event=stop_event)
    yata_client = YataClient()
    notifier = DiscordNotifier(enabled=not no_discord)
    state_store = LocalStateStore()
    rpm_est = estimate_average_rpm()

    cycle_num = 0
    startup_sent = False
    cached_profile: dict[str, Any] | None = None
    cached_market_data: dict[str, Any] | None = None
    cached_arbitrage_data: dict[str, Any] | None = None
    cached_yata_data: dict[str, Any] | None = None
    cached_bazaar_report: dict[str, Any] | None = None
    cached_flight_rec: dict[str, Any] | None = None
    cached_display_report: dict[str, Any] | None = None
    cached_liquidation_report: dict[str, Any] | None = None
    cached_ready_sets: dict[str, Any] | None = None
    last_market_poll: float | None = None
    last_bazaar_poll: float | None = None

    while not stop_event.is_set():
        cycle_num += 1
        cycle_start = time.monotonic()
        run_markets = should_run_market_poll(last_market_poll, cycle_start, cached_profile)
        run_bazaar = should_run_bazaar_poll(last_bazaar_poll, cycle_start, cached_profile)
        run_display = should_run_display_poll(state_store, cached_profile) or should_run_daily_liquidation_poll(
            state_store, cached_profile
        )
        run_weekly = should_run_weekly_poll(state_store, cached_profile)

        try:
            (
                cached_profile,
                cached_market_data,
                cached_arbitrage_data,
                cached_yata_data,
                _bag_state,
                cached_bazaar_report,
                cached_flight_rec,
                cached_display_report,
                cached_liquidation_report,
                cached_ready_sets,
                _weekly_report,
                _alerts,
                last_market_poll,
                last_bazaar_poll,
            ) = run_cycle(
                torn_client=torn_client,
                yata_client=yata_client,
                notifier=notifier,
                state_store=state_store,
                cycle_num=cycle_num,
                run_markets=run_markets,
                run_bazaar=run_bazaar,
                run_display=run_display,
                run_weekly=run_weekly,
                cached_market_data=cached_market_data,
                cached_arbitrage_data=cached_arbitrage_data,
                cached_yata_data=cached_yata_data,
                cached_bazaar_report=cached_bazaar_report,
                cached_flight_rec=cached_flight_rec,
                cached_display_report=cached_display_report,
                cached_liquidation_report=cached_liquidation_report,
                cached_ready_sets=cached_ready_sets,
                last_market_poll_mono=last_market_poll,
                last_bazaar_poll_mono=last_bazaar_poll,
                send_alerts=True,
            )
            if not startup_sent and not no_discord:
                notifier.send_startup_test(
                    profile=cached_profile,
                    yata_data=cached_yata_data,
                    arbitrage_data=cached_arbitrage_data,
                    avg_rpm=rpm_est["total_rpm"],
                    channel="default",
                )
                startup_sent = True
        except KeyboardInterrupt:
            stop_event.set()
            break
        except TornAPIError as exc:
            print(f"[Cycle #{cycle_num}] Torn API error: {exc}", file=sys.stderr, flush=True)
        except Exception as exc:
            print(f"[Cycle #{cycle_num}] Unexpected error: {exc}", file=sys.stderr, flush=True)
            traceback.print_exc(file=sys.stderr)

        next_interval = compute_next_user_poll_interval(cached_profile)
        elapsed = time.monotonic() - cycle_start
        sleep_remaining = max(0.0, next_interval - elapsed)
        stop_event.wait(timeout=sleep_remaining)

    print("Torn $2B Wealth Commander worker stopped cleanly.", flush=True)
    return 0


def run_supervisor(
    extra_args: list[str] | None = None,
    watch_dir: Path = config.BASE_DIR,
    poll_interval: float = config.SUPERVISOR_POLL_SECONDS,
    debounce_seconds: float = config.SUPERVISOR_DEBOUNCE_SECONDS,
    crash_retry_seconds: float = config.SUPERVISOR_CRASH_RETRY_SECONDS,
    worker_cmd: list[str] | None = None,
    stop_event: threading.Event | None = None,
    install_signal_handlers: bool = True,
) -> int:
    """Supervise the --worker process in the same terminal and auto-reload on file edits."""
    ev = stop_event or threading.Event()
    cmd = worker_cmd or [sys.executable, str(Path(__file__).resolve()), "--worker", *(extra_args or [])]

    if install_signal_handlers:
        def _handle_sig(signum: int, _frame: Any) -> None:
            print(f"\n[AUTO-RELOAD] {_ts_now()} Received signal {signum}; stopping monitor...", flush=True)
            ev.set()

        signal.signal(signal.SIGINT, _handle_sig)
        signal.signal(signal.SIGTERM, _handle_sig)
        if hasattr(signal, "SIGBREAK"):
            signal.signal(signal.SIGBREAK, _handle_sig)

    last_mtimes = collect_watched_mtimes(watch_dir)
    last_scan_mono = time.monotonic()
    crashed_at: float | None = None

    print(
        f"[AUTO-RELOAD] {_ts_now()} Supervisor started (watching {len(last_mtimes)} files every {poll_interval:.0f}s).",
        flush=True,
    )
    proc: subprocess.Popen[Any] | None = subprocess.Popen(cmd)

    try:
        while not ev.is_set():
            tick = min(0.25, max(0.05, poll_interval))
            if ev.wait(timeout=tick):
                break

            now_mono = time.monotonic()

            if (now_mono - last_scan_mono) >= poll_interval:
                last_scan_mono = now_mono
                curr_mtimes = collect_watched_mtimes(watch_dir)
                changed = detect_changed_files(last_mtimes, curr_mtimes)
                if changed:
                    if ev.wait(timeout=debounce_seconds):
                        break
                    last_mtimes = collect_watched_mtimes(watch_dir)
                    last_scan_mono = time.monotonic()
                    print(
                        f"[AUTO-RELOAD] {_ts_now()} Detected code change in {', '.join(changed)}. Restarting monitor...",
                        flush=True,
                    )
                    _terminate_process(proc)
                    proc = subprocess.Popen(cmd)
                    crashed_at = None
                    continue

            if proc is not None and proc.poll() is not None:
                rc = proc.returncode
                if ev.wait(timeout=0.15):
                    break
                print(
                    f"[AUTO-RELOAD] {_ts_now()} Worker exited unexpectedly (code {rc}). "
                    f"Waiting for file change or retrying in {int(crash_retry_seconds)}s...",
                    file=sys.stderr,
                    flush=True,
                )
                proc = None
                crashed_at = time.monotonic()
            elif proc is None and crashed_at is not None and (now_mono - crashed_at) >= crash_retry_seconds:
                print(
                    f"[AUTO-RELOAD] {_ts_now()} Retrying worker start after {int(crash_retry_seconds)}s backoff...",
                    flush=True,
                )
                proc = subprocess.Popen(cmd)
                crashed_at = None
    finally:
        if proc is not None and proc.poll() is None:
            try:
                proc.wait(timeout=1.5)
            except subprocess.TimeoutExpired:
                pass
            _terminate_process(proc)
        print(f"[AUTO-RELOAD] {_ts_now()} Supervisor stopped cleanly.", flush=True)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
