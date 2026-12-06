"""YATA travel stock client for overseas Plushie and Flower availability."""

from __future__ import annotations

import math
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import requests

import config


class YataClient:
    """Fetches and filters live overseas stock from YATA's travel export API."""

    def __init__(
        self,
        url: str = config.YATA_TRAVEL_EXPORT_URL,
        max_age_seconds: int = config.YATA_MAX_AGE_SECONDS,
        session: requests.Session | None = None,
    ) -> None:
        self.url = url
        self.max_age_seconds = max_age_seconds
        self.session = session or requests.Session()
        self.session.headers.update({"User-Agent": "TornWealthCommander/1.0"})

    def fetch_overseas_stock(self, now: float | None = None, max_retries: int = 1) -> dict[str, Any]:
        """Fetch YATA travel export, drop reports older than 15 minutes, and flag top opportunities."""
        current_ts = time.time() if now is None else now
        last_exc: Exception | None = None
        payload: dict[str, Any] | None = None

        for attempt in range(max_retries + 1):
            try:
                resp = self.session.get(self.url, timeout=25)
                resp.raise_for_status()
                payload = resp.json()
                break
            except (requests.RequestException, ValueError) as exc:
                last_exc = exc
                if attempt < max_retries:
                    time.sleep(2.0)

        if payload is None:
            return {
                "ok": False,
                "fetched_at": int(current_ts),
                "fresh_countries": {},
                "stale_countries": [],
                "high_profit_highlights": [],
                "high_stock_alerts": [],
                "error": str(last_exc),
            }

        return self.parse_payload(payload, now=current_ts)

    def fetch_abroad_stocks(self, now: float | None = None, max_retries: int = 1) -> dict[str, Any]:
        """Alias to fetch live overseas stock immediately (used on landing abroad)."""
        return self.fetch_overseas_stock(now=now, max_retries=max_retries)

    def parse_payload(self, payload: dict[str, Any], now: float | None = None) -> dict[str, Any]:
        """Parse and filter a YATA travel export payload (separated for clean unit testing)."""
        current_ts = time.time() if now is None else now
        stocks_by_country = payload.get("stocks") or {}

        fresh_countries: dict[str, dict[str, Any]] = {}
        stale_countries: list[dict[str, Any]] = []
        high_profit_highlights: list[dict[str, Any]] = []
        high_stock_alerts: list[dict[str, Any]] = []

        for country_code, country_data in stocks_by_country.items():
            if not isinstance(country_data, dict):
                continue
            updated_ts = country_data.get("update")
            if updated_ts is None:
                stale_countries.append(
                    {
                        "country_code": country_code,
                        "country_name": config.YATA_COUNTRY_NAMES.get(country_code, country_code.upper()),
                        "age_seconds": None,
                    }
                )
                continue

            age_seconds = max(0, int(current_ts - int(updated_ts)))
            country_name = config.YATA_COUNTRY_NAMES.get(country_code, country_code.upper())

            if age_seconds > self.max_age_seconds:
                stale_countries.append(
                    {
                        "country_code": country_code,
                        "country_name": country_name,
                        "age_seconds": age_seconds,
                    }
                )
                continue

            tracked_items: list[dict[str, Any]] = []
            for item in country_data.get("stocks") or []:
                item_id = item.get("id")
                if item_id in config.PLUSHIES:
                    category = "Plushie"
                elif item_id in config.FLOWERS:
                    category = "Flower"
                else:
                    continue

                entry = {
                    "id": int(item_id),
                    "name": str(item.get("name") or f"Item {item_id}"),
                    "category": category,
                    "quantity": int(item.get("quantity") or 0),
                    "cost": int(item.get("cost") or 0),
                    "country_code": country_code,
                    "country_name": country_name,
                    "age_seconds": age_seconds,
                }
                tracked_items.append(entry)

                if country_code in config.HIGH_PROFIT_COUNTRIES and entry["quantity"] > 0:
                    high_profit_highlights.append(entry)

                if (
                    country_code in config.ALERT_STOCK_COUNTRIES
                    and entry["quantity"] > config.OVERSEAS_HIGH_STOCK_THRESHOLD
                ):
                    high_stock_alerts.append(entry)

            fresh_countries[country_code] = {
                "country_name": country_name,
                "updated": int(updated_ts),
                "age_seconds": age_seconds,
                "items": tracked_items,
            }

        high_profit_highlights.sort(key=lambda x: (-x["quantity"], x["country_name"], x["name"]))
        high_stock_alerts.sort(key=lambda x: (-x["quantity"], x["country_name"], x["name"]))

        return {
            "ok": True,
            "fetched_at": int(current_ts),
            "yata_timestamp": payload.get("timestamp"),
            "fresh_countries": fresh_countries,
            "stale_countries": stale_countries,
            "high_profit_highlights": high_profit_highlights,
            "high_stock_alerts": high_stock_alerts,
            "error": None,
        }


def _format_clock_12h(dt: datetime) -> str:
    """Format a datetime as cross-platform 12-hour clock time (e.g., '10:45 PM')."""
    hour_12 = dt.hour % 12 or 12
    ampm = "AM" if dt.hour < 12 else "PM"
    return f"{hour_12}:{dt.minute:02d} {ampm}"


def _format_hour_short_12h(hour: int) -> str:
    """Format an hour (0-23) cleanly as '11 PM' or '6 AM'."""
    h = int(hour) % 24
    suffix = "AM" if h < 12 else "PM"
    h12 = h % 12 or 12
    return f"{h12} {suffix}"


def _resolve_travel_roundtrip_table(travel_method: str | None) -> tuple[str, dict[str, int]]:
    """Resolve canonical travel method label and round-trip minute table."""
    norm = str(travel_method or "").strip().lower()
    if not norm or norm == "auto":
        cfg_norm = str(config.TRAVEL_METHOD or "auto").strip().lower()
        norm = cfg_norm if cfg_norm in ("standard", "airstrip", "wlt", "business", "business class", "bct") else "standard"
    if norm == "airstrip":
        return "Airstrip", config.TRAVEL_ROUNDTRIP_MINUTES_AIRSTRIP
    if norm in ("wlt", "private", "private jet"):
        return "WLT", config.TRAVEL_ROUNDTRIP_MINUTES_WLT
    if norm in ("business", "business class", "bct"):
        return "Business", config.TRAVEL_ROUNDTRIP_MINUTES_BUSINESS
    return "Standard", config.TRAVEL_ROUNDTRIP_MINUTES_STANDARD


def _lookup_market_lowest_price(
    market_items: dict[Any, dict[str, Any]] | None,
    item_id: int,
) -> int | None:
    """Safely look up Item Market lowest price by int or str item ID."""
    if not isinstance(market_items, dict):
        return None
    entry = market_items.get(item_id)
    if entry is None:
        entry = market_items.get(str(item_id))
    if not isinstance(entry, dict):
        return None
    raw_price = entry.get("lowest_price")
    if raw_price is None:
        return None
    try:
        val = int(raw_price)
        return val if val > 0 else None
    except (TypeError, ValueError):
        return None


def evaluate_travel_curfew(
    roundtrip_minutes: int | None,
    now_dt: datetime | None = None,
    curfew_start_hour: int | None = None,
    curfew_end_hour: int | None = None,
    buffer_minutes: int = config.TRAVEL_TURNAROUND_BUFFER_MINUTES,
) -> dict[str, Any]:
    """Compute estimated local return time and configurable sleep curfew warnings without hiding flights."""
    if roundtrip_minutes is None or int(roundtrip_minutes) <= 0:
        return {
            "est_return_time": None,
            "est_return_str": None,
            "misses_curfew": False,
            "in_sleep_window": False,
            "curfew_warning": None,
        }

    start_h = (config.SLEEP_START_HOUR if curfew_start_hour is None else int(curfew_start_hour)) % 24
    end_h = (config.SLEEP_END_HOUR if curfew_end_hour is None else int(curfew_end_hour)) % 24

    current_dt = datetime.now() if now_dt is None else now_dt
    est_return_dt = current_dt + timedelta(minutes=int(roundtrip_minutes) + int(buffer_minutes))
    est_return_time = _format_clock_12h(est_return_dt)
    est_return_str = f"Est. back ~{est_return_time}"

    if start_h == end_h:
        return {
            "est_return_time": est_return_time,
            "est_return_str": est_return_str,
            "misses_curfew": False,
            "in_sleep_window": False,
            "curfew_warning": None,
        }

    if start_h > end_h:
        currently_sleeping = current_dt.hour >= start_h or current_dt.hour < end_h
    else:
        currently_sleeping = start_h <= current_dt.hour < end_h

    if currently_sleeping:
        in_sleep_window = True
        misses_curfew = False
        window_label = f"{_format_hour_short_12h(start_h)}–{_format_hour_short_12h(end_h)}"
        curfew_warning: str | None = f"Sleep hours ({window_label}) — {est_return_str}"
    else:
        curfew_dt = current_dt.replace(hour=start_h, minute=0, second=0, microsecond=0)
        if curfew_dt <= current_dt:
            curfew_dt += timedelta(days=1)
        curfew_label = _format_clock_12h(curfew_dt)
        in_sleep_window = False
        if est_return_dt >= curfew_dt:
            misses_curfew = True
            curfew_warning = f"Won't reach Torn by {curfew_label} ({est_return_str})"
        else:
            misses_curfew = False
            curfew_warning = None

    return {
        "est_return_time": est_return_time,
        "est_return_str": est_return_str,
        "misses_curfew": misses_curfew,
        "in_sleep_window": in_sleep_window,
        "curfew_warning": curfew_warning,
    }


def _extract_bar_times(bar: dict[str, Any] | None) -> tuple[int | None, int | None]:
    """Extract (seconds_to_full, max_empty_to_full_seconds) from a Torn energy or nerve bar dict."""
    if not isinstance(bar, dict):
        return None, None

    raw_full = bar.get("full_time") if ("full_time" in bar and bar.get("full_time") is not None) else bar.get("fulltime")
    if raw_full is not None:
        full_secs: int | None = max(0, int(raw_full))
    elif bar.get("current") is not None and bar.get("maximum") is not None and int(bar["current"]) >= int(bar["maximum"]):
        full_secs = 0
    else:
        full_secs = None

    maximum = bar.get("maximum")
    increment = bar.get("increment")
    interval = bar.get("interval")
    if (
        maximum is not None
        and increment is not None
        and interval is not None
        and float(maximum) > 0
        and float(increment) > 0
        and float(interval) > 0
    ):
        max_recharge_secs: int | None = int(round((float(maximum) / float(increment)) * float(interval)))
    else:
        max_recharge_secs = None

    return full_secs, max_recharge_secs


def evaluate_bar_overcap(
    roundtrip_minutes: int | None,
    energy_bar: dict[str, Any] | None = None,
    nerve_bar: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Check whether a flight round-trip duration would overcap Energy or Nerve in-flight."""
    if roundtrip_minutes is None:
        return {
            "caps_energy": False,
            "caps_nerve": False,
            "caps_bars": False,
            "caps_energy_from_empty": False,
            "caps_nerve_from_empty": False,
            "caps_bars_from_empty": False,
            "capped_bars": [],
            "bar_warning": None,
        }

    rt_secs = int(roundtrip_minutes) * 60
    e_full, e_max = _extract_bar_times(energy_bar)
    n_full, n_max = _extract_bar_times(nerve_bar)

    caps_energy = e_full is not None and rt_secs > e_full
    caps_nerve = n_full is not None and rt_secs > n_full
    caps_bars = caps_energy or caps_nerve

    caps_energy_from_empty = e_max is not None and rt_secs > e_max
    caps_nerve_from_empty = n_max is not None and rt_secs > n_max
    caps_bars_from_empty = caps_energy_from_empty or caps_nerve_from_empty

    capped_bars = (["Energy"] if caps_energy else []) + (["Nerve"] if caps_nerve else [])
    bar_warning = f"⚠️ Caps {'/'.join(capped_bars)} — drain bars before boarding" if capped_bars else None

    return {
        "caps_energy": caps_energy,
        "caps_nerve": caps_nerve,
        "caps_bars": caps_bars,
        "caps_energy_from_empty": caps_energy_from_empty,
        "caps_nerve_from_empty": caps_nerve_from_empty,
        "caps_bars_from_empty": caps_bars_from_empty,
        "capped_bars": capped_bars,
        "bar_warning": bar_warning,
    }


def format_ranked_war_banner(
    rw_opponent_name: str | None = None,
    rw_start_ts: int | float | None = None,
    rw_time_left_seconds: int | float | None = None,
    rw_is_upcoming: bool = False,
    rw_is_active: bool = False,
    conflict_buffer_minutes: int = config.FLIGHT_CONFLICT_BUFFER_MINUTES,
) -> str | None:
    """Format a concise Ranked War status banner for Smart Flight alerts and dashboards."""
    opponent = str(rw_opponent_name or "Opponent")
    if rw_is_active:
        return f"⚔️ Ranked War ACTIVE vs. {opponent} — long-haul flights suppressed"
    if rw_is_upcoming and rw_time_left_seconds is not None:
        t_left = max(0, int(float(rw_time_left_seconds)))
        hours = t_left // 3600
        mins = (t_left % 3600) // 60
        if rw_start_ts is not None:
            ts_int = int(rw_start_ts)
            local_time = datetime.fromtimestamp(ts_int).strftime("%b %d %H:%M Local")
            tct_time = datetime.fromtimestamp(ts_int, tz=timezone.utc).strftime("%H:%M TCT")
            time_part = f"({local_time} / {tct_time})"
        else:
            time_part = "(Start TBD)"
        safe_window = max(0, (t_left // 60) - int(conflict_buffer_minutes))
        return (
            f"⚔️ Ranked War vs. {opponent} starts in {hours}h {mins}m {time_part} — "
            f"flights needing >= {safe_window}m blocked"
        )
    return None


def recommend_smart_flights(
    yata_data: dict[str, Any],
    owned_counts: dict[int, int] | None,
    surplus_cap: int = config.MUSEUM_ITEM_SURPLUS_CAP,
    min_stock: int | None = None,
    points_market_price: int | None = None,
    travel_method: str | None = None,
    travel_capacity: int = config.TRAVEL_CAPACITY,
    excluded_countries: set[str] | frozenset[str] | None = None,
    now_dt: datetime | None = None,
    oc_time_left_seconds: int | float | None = None,
    rw_time_left_seconds: int | float | None = None,
    rw_is_active: bool = False,
    conflict_buffer_minutes: int = config.FLIGHT_CONFLICT_BUFFER_MINUTES,
    market_items: dict[int, dict[str, Any]] | None = None,
    energy_bar: dict[str, Any] | None = None,
    nerve_bar: dict[str, Any] | None = None,
    rw_opponent_name: str | None = None,
    rw_start_ts: int | float | None = None,
    rw_is_upcoming: bool | None = None,
    museum_unlocked: bool = True,
    has_bazaar: bool = True,
) -> dict[str, Any]:
    """Rank fresh overseas destinations (Museum Set Mode when unlocked, Direct Resale $/min when locked)."""
    method_label, roundtrip_table = _resolve_travel_roundtrip_table(travel_method)
    pt_price = int(points_market_price) if (points_market_price is not None and int(points_market_price) > 0) else None
    exact_filtered = bool(oc_time_left_seconds is not None or rw_time_left_seconds is not None or rw_is_active)
    eff_rw_is_upcoming = (
        bool(rw_is_upcoming)
        if rw_is_upcoming is not None
        else bool(not rw_is_active and rw_time_left_seconds is not None and float(rw_time_left_seconds) > 0)
    )
    rw_banner = format_ranked_war_banner(
        rw_opponent_name=rw_opponent_name,
        rw_start_ts=rw_start_ts,
        rw_time_left_seconds=rw_time_left_seconds,
        rw_is_upcoming=eff_rw_is_upcoming,
        rw_is_active=rw_is_active,
        conflict_buffer_minutes=conflict_buffer_minutes,
    )
    valuation_mode = "museum_points" if museum_unlocked else "direct_resale"
    mode_label = "Museum Set Mode" if museum_unlocked else "Direct Resale Mode — Museum Locked"
    resale_fee_rate = 0.0 if has_bazaar else config.ITEM_MARKET_FEE_RATE
    if not yata_data.get("ok"):
        return {
            "ok": False,
            "inventory_aware": bool(museum_unlocked and owned_counts is not None),
            "profit_aware": pt_price is not None if museum_unlocked else bool(market_items),
            "valuation_mode": valuation_mode,
            "mode_label": mode_label,
            "museum_unlocked": bool(museum_unlocked),
            "has_bazaar": bool(has_bazaar),
            "points_market_price": pt_price,
            "travel_method": method_label,
            "travel_capacity": travel_capacity,
            "rw_long_haul_suppressed": bool(excluded_countries or rw_is_active),
            "exact_duration_filtered": exact_filtered,
            "excluded_long_haul": [],
            "oc_filtered_countries": [],
            "rw_filtered_countries": [],
            "oc_time_left_seconds": oc_time_left_seconds,
            "rw_time_left_seconds": rw_time_left_seconds,
            "rw_is_active": rw_is_active,
            "rw_is_upcoming": eff_rw_is_upcoming,
            "rw_opponent_name": rw_opponent_name,
            "rw_start_ts": rw_start_ts,
            "rw_banner": rw_banner,
            "suppression_reason": None,
            "surplus_cap": surplus_cap,
            "recommendations": [],
            "top_pick": None,
            "runner_ups": [],
            "skipped_surplus": [],
            "error": yata_data.get("error"),
        }

    fresh_countries = yata_data.get("fresh_countries") or {}
    inventory_aware = bool(museum_unlocked and owned_counts is not None)
    profit_aware = (pt_price is not None) if museum_unlocked else bool(market_items)
    excluded_set = {c.strip().lower() for c in (excluded_countries or ())}
    if rw_is_active:
        excluded_set |= set(config.LONG_HAUL_COUNTRIES)

    overseas_plushie_ids = [iid for iid, meta in config.PLUSHIES.items() if meta.get("country") != "torn"]
    overseas_flower_ids = [iid for iid, meta in config.FLOWERS.items() if meta.get("country") != "torn"]
    plushie_set_size = len(config.PLUSHIES)
    flower_set_size = len(config.FLOWERS)

    plushie_min = min((owned_counts.get(iid, 0) for iid in overseas_plushie_ids), default=0) if owned_counts is not None else 0
    flower_min = min((owned_counts.get(iid, 0) for iid in overseas_flower_ids), default=0) if owned_counts is not None else 0

    candidates: list[dict[str, Any]] = []
    skipped_surplus: list[dict[str, Any]] = []
    excluded_long_haul: list[dict[str, Any]] = []
    oc_filtered_countries: list[dict[str, Any]] = []
    rw_filtered_countries: list[dict[str, Any]] = []
    ref_now = datetime.now() if now_dt is None else now_dt

    for country_code, country_info in fresh_countries.items():
        roundtrip_min = roundtrip_table.get(country_code)
        one_way_min = roundtrip_min // 2 if roundtrip_min else None
        required_seconds = (
            (int(roundtrip_min) + int(conflict_buffer_minutes)) * 60
            if roundtrip_min is not None
            else None
        )
        country_items = country_info.get("items") or []
        country_name = str(country_info.get("country_name") or config.YATA_COUNTRY_NAMES.get(country_code, country_code.upper()))

        is_excluded_explicit = country_code.lower() in excluded_set
        is_oc_conflict = (
            oc_time_left_seconds is not None
            and required_seconds is not None
            and required_seconds >= float(oc_time_left_seconds)
        )
        is_rw_conflict = (
            rw_time_left_seconds is not None
            and not rw_is_active
            and required_seconds is not None
            and required_seconds >= float(rw_time_left_seconds)
        )

        if is_excluded_explicit or is_oc_conflict or is_rw_conflict:
            for item in country_items:
                iqty = int(item.get("quantity") or 0)
                if iqty > 0 and (min_stock is None or iqty > min_stock):
                    excluded_long_haul.append(item)
            filter_entry = {
                "country_code": country_code,
                "country_name": country_name,
                "roundtrip_minutes": roundtrip_min,
                "required_seconds": required_seconds,
            }
            if is_oc_conflict:
                oc_filtered_countries.append(filter_entry)
            if is_excluded_explicit or is_rw_conflict:
                rw_filtered_countries.append(filter_entry)
            continue

        curfew_info = evaluate_travel_curfew(roundtrip_min, now_dt=ref_now)
        bar_info = evaluate_bar_overcap(roundtrip_min, energy_bar=energy_bar, nerve_bar=nerve_bar)
        for item in country_items:
            qty = int(item.get("quantity") or 0)
            if qty <= 0:
                continue
            if min_stock is not None and qty <= min_stock:
                continue

            item_id = int(item["id"])
            category = str(item.get("category") or "")
            owned = int(owned_counts.get(item_id, 0)) if owned_counts is not None else None
            set_min = plushie_min if category == "Plushie" else flower_min

            if museum_unlocked and owned is not None and (owned >= surplus_cap or owned >= set_min + surplus_cap):
                skipped_surplus.append(
                    {
                        **item,
                        "owned": owned,
                        "reason": f"owned {owned} >= surplus cap {surplus_cap}",
                    }
                )
                continue

            cost = int(item.get("cost") or 0)
            if museum_unlocked:
                set_size = plushie_set_size if category == "Plushie" else flower_set_size
                effective_unit_value = (
                    round((10 * pt_price) / set_size, 2) if pt_price is not None else None
                )
            else:
                mkt_low = _lookup_market_lowest_price(market_items, item_id)
                effective_unit_value = (
                    round(mkt_low * (1.0 - resale_fee_rate), 2) if mkt_low is not None else None
                )

            est_unit_profit = (
                round(effective_unit_value - cost, 2) if effective_unit_value is not None else None
            )
            est_profit_per_trip = (
                int(round((effective_unit_value - cost) * travel_capacity))
                if effective_unit_value is not None
                else None
            )
            est_profit_per_minute = (
                round(est_profit_per_trip / roundtrip_min, 1)
                if (est_profit_per_trip is not None and roundtrip_min and roundtrip_min > 0)
                else None
            )
            est_profit_per_hour = (
                int(round((est_profit_per_trip / roundtrip_min) * 60))
                if (est_profit_per_trip is not None and roundtrip_min and roundtrip_min > 0)
                else None
            )

            candidates.append(
                {
                    **item,
                    "owned": owned,
                    "set_bottleneck": set_min if (museum_unlocked and owned is not None) else None,
                    "valuation_mode": valuation_mode,
                    "resale_fee_rate": 0.0 if museum_unlocked else resale_fee_rate,
                    "is_high_profit_country": country_code in config.HIGH_PROFIT_COUNTRIES,
                    "one_way_minutes": one_way_min,
                    "roundtrip_minutes": roundtrip_min,
                    "travel_capacity": travel_capacity,
                    "cash_to_carry": int(cost * travel_capacity),
                    "effective_unit_value": effective_unit_value,
                    "est_unit_profit": est_unit_profit,
                    "est_profit_per_trip": est_profit_per_trip,
                    "est_profit_per_minute": est_profit_per_minute,
                    "est_profit_per_hour": est_profit_per_hour,
                    **bar_info,
                    **curfew_info,
                }
            )

    if inventory_aware:
        # Full-capacity stock (>= travel_capacity) preferred over partial (>0);
        # within tier: STRICTLY (owned ascending, caps_bars, -est_profit_per_minute, roundtrip_minutes).
        candidates.sort(
            key=lambda x: (
                0 if x["quantity"] >= travel_capacity else 1,
                x["owned"],
                1 if x["caps_bars"] else 0,
                -(x["est_profit_per_minute"] if x["est_profit_per_minute"] is not None else -1e9),
                x["roundtrip_minutes"] if x["roundtrip_minutes"] is not None else 9999,
                -x["quantity"],
                x["age_seconds"],
                x["country_name"],
            )
        )
    else:
        candidates.sort(
            key=lambda x: (
                0 if x["quantity"] >= travel_capacity else 1,
                1 if x["caps_bars"] else 0,
                -(x["est_profit_per_minute"] if x["est_profit_per_minute"] is not None else -1e9),
                x["roundtrip_minutes"] if x["roundtrip_minutes"] is not None else 9999,
                -x["quantity"],
                x["age_seconds"],
                x["country_name"],
            )
        )

    # Deduplicate by destination country, keeping top-ranked item per country
    recommendations: list[dict[str, Any]] = []
    by_country: dict[str, dict[str, Any]] = {}
    for cand in candidates:
        cc = cand["country_code"]
        if cc not in by_country:
            rec = {**cand, "secondary_items": []}
            by_country[cc] = rec
            recommendations.append(rec)
        else:
            by_country[cc]["secondary_items"].append(
                {
                    "id": cand["id"],
                    "name": cand["name"],
                    "quantity": cand["quantity"],
                    "cost": cand["cost"],
                    "cash_to_carry": cand["cash_to_carry"],
                    "owned": cand["owned"],
                    "valuation_mode": valuation_mode,
                    "effective_unit_value": cand["effective_unit_value"],
                    "est_unit_profit": cand["est_unit_profit"],
                    "est_profit_per_trip": cand["est_profit_per_trip"],
                    "est_profit_per_minute": cand["est_profit_per_minute"],
                    "est_profit_per_hour": cand["est_profit_per_hour"],
                }
            )

    reason_parts: list[str] = []
    if oc_filtered_countries and oc_time_left_seconds is not None:
        oc_mins = max(1, int(round(float(oc_time_left_seconds) / 60.0)))
        names = ", ".join(c["country_name"] for c in oc_filtered_countries)
        reason_parts.append(
            f"Filtered {len(oc_filtered_countries)} destination(s) conflicting with upcoming OC ({oc_mins}m left): {names}"
        )
    if rw_is_active:
        reason_parts.append("Active Ranked War — long-haul destinations suppressed")
    elif rw_filtered_countries and rw_time_left_seconds is not None:
        rw_mins = max(1, int(round(float(rw_time_left_seconds) / 60.0)))
        names = ", ".join(c["country_name"] for c in rw_filtered_countries)
        reason_parts.append(
            f"Filtered {len(rw_filtered_countries)} destination(s) conflicting with upcoming Ranked War ({rw_mins}m left): {names}"
        )
    elif excluded_set and not rw_is_active:
        reason_parts.append(f"Filtered {len(excluded_set)} excluded destination(s)")

    suppression_reason = "; ".join(reason_parts) if reason_parts else None

    return {
        "ok": True,
        "inventory_aware": inventory_aware,
        "profit_aware": profit_aware,
        "valuation_mode": valuation_mode,
        "mode_label": mode_label,
        "museum_unlocked": bool(museum_unlocked),
        "has_bazaar": bool(has_bazaar),
        "points_market_price": pt_price,
        "travel_method": method_label,
        "travel_capacity": travel_capacity,
        "rw_long_haul_suppressed": bool(excluded_set or rw_is_active or rw_filtered_countries),
        "exact_duration_filtered": exact_filtered,
        "excluded_long_haul": excluded_long_haul,
        "oc_filtered_countries": oc_filtered_countries,
        "rw_filtered_countries": rw_filtered_countries,
        "oc_time_left_seconds": oc_time_left_seconds,
        "rw_time_left_seconds": rw_time_left_seconds,
        "rw_is_active": rw_is_active,
        "rw_is_upcoming": eff_rw_is_upcoming,
        "rw_opponent_name": rw_opponent_name,
        "rw_start_ts": rw_start_ts,
        "rw_banner": rw_banner,
        "suppression_reason": suppression_reason,
        "surplus_cap": surplus_cap,
        "recommendations": recommendations,
        "top_pick": recommendations[0] if recommendations else None,
        "runner_ups": recommendations[1:3],
        "skipped_surplus": skipped_surplus,
        "error": None,
    }


def get_next_restock_tick(now_dt: datetime | None = None) -> dict[str, Any]:
    """Compute next Torn 15-minute overseas restock clock mark (:00, :15, :30, :45) strictly after now_dt."""
    current_dt = datetime.now() if now_dt is None else now_dt
    base_hour = current_dt.replace(minute=0, second=0, microsecond=0)
    next_quarter_min = ((current_dt.minute // 15) + 1) * 15
    next_tick_dt = base_hour + timedelta(minutes=next_quarter_min)
    delta_seconds = max(1.0, (next_tick_dt - current_dt).total_seconds())
    minutes_until = max(1, math.ceil(delta_seconds / 60.0))
    next_tick_str = f":{next_tick_dt.minute:02d}"
    return {
        "next_tick_str": next_tick_str,
        "minutes_until": minutes_until,
        "countdown_label": f"Next restock tick at {next_tick_str} (in {minutes_until}m)",
    }


_COUNTRY_ALIASES: dict[str, str] = {
    "uk": "uni",
    "united kingdom": "uni",
    "uae": "uae",
    "united arab emirates": "uae",
    "cayman": "cay",
    "cayman islands": "cay",
    "south africa": "sou",
    "mexico": "mex",
    "canada": "can",
    "hawaii": "haw",
    "argentina": "arg",
    "switzerland": "swi",
    "japan": "jap",
    "china": "chi",
}


def _resolve_country_code(destination: str | None) -> str | None:
    """Resolve a Torn destination name or YATA country code into a canonical YATA country code."""
    if not destination:
        return None
    clean = str(destination).strip().lower()
    if clean in config.YATA_COUNTRY_NAMES:
        return clean
    if clean in _COUNTRY_ALIASES:
        return _COUNTRY_ALIASES[clean]
    for code, name in config.YATA_COUNTRY_NAMES.items():
        if name.strip().lower() == clean:
            return code
    return None


def recommend_abroad_buy(
    destination: str | None,
    yata_data: dict[str, Any] | None,
    owned_counts: dict[int, int] | None = None,
    points_market_price: int | None = None,
    travel_capacity: int = config.TRAVEL_CAPACITY,
    now_dt: datetime | None = None,
    market_items: dict[int, dict[str, Any]] | None = None,
    museum_unlocked: bool = True,
    has_bazaar: bool = True,
) -> dict[str, Any]:
    """Summarize in-stock vs out-of-stock tracked items in current country (Museum Sets or Direct Resale)."""
    country_code = _resolve_country_code(destination)
    country_name = (
        config.YATA_COUNTRY_NAMES.get(country_code, destination or "Unknown")
        if country_code
        else str(destination or "Unknown")
    )
    valuation_mode = "museum_points" if museum_unlocked else "direct_resale"
    if not country_code or not yata_data or not yata_data.get("ok"):
        return {
            "ok": False,
            "country_code": country_code,
            "country_name": country_name,
            "has_yata_data": False,
            "valuation_mode": valuation_mode,
            "museum_unlocked": bool(museum_unlocked),
            "top_buy": None,
            "in_stock": [],
            "out_of_stock": [],
            "all_out_of_stock": False,
            "next_restock_tick": None,
        }

    fresh_countries = yata_data.get("fresh_countries") or {}
    country_info = fresh_countries.get(country_code)
    if not isinstance(country_info, dict):
        return {
            "ok": False,
            "country_code": country_code,
            "country_name": country_name,
            "has_yata_data": False,
            "valuation_mode": valuation_mode,
            "museum_unlocked": bool(museum_unlocked),
            "top_buy": None,
            "in_stock": [],
            "out_of_stock": [],
            "all_out_of_stock": False,
            "next_restock_tick": None,
        }

    pt_price = (
        int(points_market_price)
        if (points_market_price is not None and int(points_market_price) > 0)
        else None
    )
    resale_fee_rate = 0.0 if has_bazaar else config.ITEM_MARKET_FEE_RATE
    plushie_set_size = len(config.PLUSHIES)
    flower_set_size = len(config.FLOWERS)

    tracked_meta: dict[int, dict[str, Any]] = {}
    for iid, meta in config.PLUSHIES.items():
        if meta.get("country") == country_code:
            tracked_meta[iid] = {"id": iid, "name": meta["name"], "category": "Plushie"}
    for iid, meta in config.FLOWERS.items():
        if meta.get("country") == country_code:
            tracked_meta[iid] = {"id": iid, "name": meta["name"], "category": "Flower"}

    live_by_id: dict[int, dict[str, Any]] = {}
    for entry in country_info.get("items") or []:
        if entry.get("id") is not None:
            live_by_id[int(entry["id"])] = entry

    in_stock: list[dict[str, Any]] = []
    out_of_stock: list[dict[str, Any]] = []
    country_age_seconds = country_info.get("age_seconds")

    for iid, meta in tracked_meta.items():
        live = live_by_id.get(iid) or {}
        qty = int(live.get("quantity") or 0)
        cost = int(live.get("cost") or 0)
        name = str(live.get("name") or meta["name"])
        category = str(live.get("category") or meta["category"])
        owned = int(owned_counts.get(iid, 0)) if owned_counts is not None else None
        if museum_unlocked:
            set_size = plushie_set_size if category == "Plushie" else flower_set_size
            eff_val = round((10 * pt_price) / set_size, 2) if pt_price is not None else None
        else:
            mkt_low = _lookup_market_lowest_price(market_items, iid)
            eff_val = round(mkt_low * (1.0 - resale_fee_rate), 2) if mkt_low is not None else None
        unit_profit = round(eff_val - cost, 2) if eff_val is not None else None

        row = {
            "id": iid,
            "name": name,
            "category": category,
            "quantity": qty,
            "cost": cost,
            "owned": owned,
            "valuation_mode": valuation_mode,
            "age_seconds": country_age_seconds,
            "effective_unit_value": eff_val,
            "est_unit_profit": unit_profit,
            "est_profit_per_trip": (
                int(round((eff_val - cost) * travel_capacity)) if eff_val is not None else None
            ),
        }
        if qty > 0:
            in_stock.append(row)
        else:
            out_of_stock.append(row)

    if museum_unlocked:
        in_stock.sort(
            key=lambda x: (
                (0 if x["owned"] == 0 else 1, x["owned"]) if x["owned"] is not None else (0, 0),
                -(x["est_unit_profit"] if x["est_unit_profit"] is not None else -1e9),
                -x["quantity"],
                x["name"],
            )
        )
    else:
        in_stock.sort(
            key=lambda x: (
                -(x["est_unit_profit"] if x["est_unit_profit"] is not None else -1e9),
                -x["quantity"],
                x["name"],
            )
        )
    out_of_stock.sort(key=lambda x: x["name"])

    all_out_of_stock = bool(not in_stock and out_of_stock)
    next_restock_tick = get_next_restock_tick(now_dt=now_dt) if out_of_stock else None

    return {
        "ok": True,
        "country_code": country_code,
        "country_name": country_name,
        "has_yata_data": True,
        "valuation_mode": valuation_mode,
        "museum_unlocked": bool(museum_unlocked),
        "age_seconds": country_age_seconds,
        "top_buy": in_stock[0] if in_stock else None,
        "in_stock": in_stock,
        "out_of_stock": out_of_stock,
        "all_out_of_stock": all_out_of_stock,
        "next_restock_tick": next_restock_tick,
    }
