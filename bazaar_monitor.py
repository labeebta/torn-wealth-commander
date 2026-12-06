"""Hourly Bazaar Price Monitor: compares bazaar listings against -2% Item Market undercut."""

from __future__ import annotations

import time
from typing import Any

import config
from torn_client import TornAPIError, TornClient


def evaluate_bazaar_listings(
    bazaar_items: list[dict[str, Any]],
    market_prices: dict[int, int | None],
    undercut_pct: float = config.BAZAAR_UNDERCUT_PERCENT,
    min_diff_pct: float = config.BAZAAR_MIN_DIFF_PERCENT,
) -> dict[str, Any]:
    """Compare active bazaar listings against cheapest Item Market prices with a deadband."""
    if not bazaar_items:
        return {
            "total_listings": 0,
            "unique_items": 0,
            "flagged": [],
            "lower_count": 0,
            "raise_count": 0,
            "ok_count": 0,
            "missing_market": [],
        }

    # Aggregate identical (item_id, price) entries while preserving distinct price rows
    grouped: dict[tuple[int, int], dict[str, Any]] = {}
    unique_ids: set[int] = set()
    for entry in bazaar_items:
        item_id = int(entry["id"])
        price = int(entry["price"])
        qty = int(entry.get("quantity") or 0)
        if qty <= 0:
            continue
        unique_ids.add(item_id)
        key = (item_id, price)
        if key not in grouped:
            grouped[key] = {
                "item_id": item_id,
                "name": str(entry.get("name") or f"Item {item_id}"),
                "quantity": qty,
                "current_price": price,
            }
        else:
            grouped[key]["quantity"] += qty

    flagged: list[dict[str, Any]] = []
    missing_market: list[int] = []
    lower_count = 0
    raise_count = 0
    ok_count = 0

    for row in grouped.values():
        item_id = row["item_id"]
        current_price = row["current_price"]
        lowest_market = market_prices.get(item_id)
        if lowest_market is None or int(lowest_market) <= 0:
            missing_market.append(item_id)
            continue

        lowest_market_int = int(lowest_market)
        recommended_price = max(1, int(lowest_market_int * (1.0 - undercut_pct)))
        upper_bound = recommended_price * (1.0 + min_diff_pct)
        lower_bound = recommended_price * (1.0 - min_diff_pct)

        if current_price > upper_bound:
            action = "LOWER"
            lower_count += 1
        elif current_price < lower_bound:
            action = "RAISE"
            raise_count += 1
        else:
            ok_count += 1
            continue

        diff_per_unit = recommended_price - current_price
        diff_pct = round(((current_price - recommended_price) / recommended_price) * 100.0, 2)
        flagged.append(
            {
                "item_id": item_id,
                "name": row["name"],
                "quantity": row["quantity"],
                "current_price": current_price,
                "lowest_market_price": lowest_market_int,
                "recommended_price": recommended_price,
                "action": action,
                "diff_per_unit": diff_per_unit,
                "diff_pct": diff_pct,
                "total_delta": diff_per_unit * row["quantity"],
            }
        )

    flagged.sort(key=lambda x: abs(int(x["total_delta"])), reverse=True)

    return {
        "total_listings": len(grouped),
        "unique_items": len(unique_ids),
        "flagged": flagged,
        "lower_count": lower_count,
        "raise_count": raise_count,
        "ok_count": ok_count,
        "missing_market": sorted(set(missing_market)),
    }


def run_bazaar_check(
    torn_client: TornClient,
    prefetched_items: dict[int, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Fetch user bazaar, look up cheapest Item Market listings (reusing cache), and flag reprices."""
    now_ts = int(time.time())
    bazaar_data = torn_client.fetch_user_bazaar()
    if not bazaar_data.get("ok"):
        return {
            "ok": False,
            "exists": False,
            "is_open": False,
            "checked_at": now_ts,
            "api_lookups": 0,
            "errors": {},
            "error": bazaar_data.get("error"),
            "total_listings": 0,
            "unique_items": 0,
            "flagged": [],
            "lower_count": 0,
            "raise_count": 0,
            "ok_count": 0,
            "missing_market": [],
        }

    bazaar_items = bazaar_data.get("items") or []
    if not bazaar_items:
        return {
            "ok": True,
            "exists": bazaar_data.get("exists", False),
            "is_open": bazaar_data.get("is_open", False),
            "checked_at": now_ts,
            "api_lookups": 0,
            "errors": {},
            "error": None,
            **evaluate_bazaar_listings([], {}),
        }

    market_prices: dict[int, int | None] = {}
    errors: dict[int, str] = {}
    api_lookups = 0
    prefetched = prefetched_items or {}

    unique_ids = sorted({int(item["id"]) for item in bazaar_items if item.get("id") is not None})
    for item_id in unique_ids:
        pre_entry = prefetched.get(item_id)
        if pre_entry and pre_entry.get("lowest_price") is not None:
            market_prices[item_id] = int(pre_entry["lowest_price"])
            continue
        try:
            res = torn_client.fetch_item_market_lowest(item_id)
            api_lookups += 1
            market_prices[item_id] = res.get("lowest_price")
        except TornAPIError as exc:
            errors[item_id] = str(exc)

    evaluated = evaluate_bazaar_listings(bazaar_items, market_prices)
    return {
        "ok": True,
        "exists": bazaar_data.get("exists", False),
        "is_open": bazaar_data.get("is_open", False),
        "checked_at": now_ts,
        "api_lookups": api_lookups,
        "errors": errors,
        "error": None,
        **evaluated,
    }
