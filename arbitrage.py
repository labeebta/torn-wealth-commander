"""Museum Set arbitrage and Blood Bag draw spread calculator."""

from __future__ import annotations

import math
from typing import Any

import config


def calculate_museum_set_arbitrage(
    set_key: str,
    market_data: dict[str, Any],
    min_profit: int = config.ARBITRAGE_MIN_PROFIT,
) -> dict[str, Any]:
    """Calculate total Item Market buy cost vs 10-Point Museum payout (0% sales fee)."""
    set_cfg = config.MUSEUM_SETS[set_key]
    label = str(set_cfg["label"])
    item_ids: list[int] = list(set_cfg["item_ids"])  # type: ignore[arg-type]
    points_payout = int(set_cfg["points_payout"])  # type: ignore[arg-type]

    points_info = market_data.get("points") or {}
    point_price = points_info.get("lowest_price")
    items_map = market_data.get("items") or {}

    total_buy_cost = 0
    missing_items: list[int] = []
    item_breakdown: list[dict[str, Any]] = []
    max_sets_at_lowest: int | None = None

    for item_id in item_ids:
        entry = items_map.get(item_id)
        if not entry or entry.get("lowest_price") is None:
            missing_items.append(item_id)
            continue

        price = int(entry["lowest_price"])
        amount = int(entry.get("lowest_amount") or 0)
        total_buy_cost += price
        if amount > 0:
            max_sets_at_lowest = amount if max_sets_at_lowest is None else min(max_sets_at_lowest, amount)

        item_breakdown.append(
            {
                "item_id": item_id,
                "name": entry.get("name") or f"Item {item_id}",
                "lowest_price": price,
                "lowest_amount": amount,
            }
        )

    complete = len(missing_items) == 0 and point_price is not None
    points_payout_value = (points_payout * int(point_price)) if point_price is not None else None
    net_profit = (points_payout_value - total_buy_cost) if (complete and points_payout_value is not None) else None
    museum_day_points = points_payout + config.MUSEUM_DAY_BONUS_POINTS
    museum_day_payout_value = (museum_day_points * int(point_price)) if point_price is not None else None
    museum_day_net_profit = (
        (museum_day_payout_value - total_buy_cost)
        if (complete and museum_day_payout_value is not None)
        else None
    )
    break_even_point_price = (
        math.ceil(total_buy_cost / points_payout)
        if (not missing_items and points_payout > 0)
        else None
    )
    item_market_net_sell_value = (
        int(total_buy_cost * (1.0 - config.ITEM_MARKET_FEE_RATE))
        if not missing_items
        else None
    )
    museum_vs_market_premium = (
        (points_payout_value - item_market_net_sell_value)
        if (complete and points_payout_value is not None and item_market_net_sell_value is not None)
        else None
    )
    roi_pct = (
        round((net_profit / total_buy_cost) * 100.0, 2)
        if (net_profit is not None and total_buy_cost > 0)
        else None
    )
    is_profitable = bool(complete and net_profit is not None and net_profit > min_profit)

    most_expensive = max(item_breakdown, key=lambda x: x["lowest_price"]) if item_breakdown else None

    return {
        "set_key": set_key,
        "label": label,
        "item_count": len(item_ids),
        "points_payout": points_payout,
        "point_price": point_price,
        "points_payout_value": points_payout_value,
        "museum_day_payout_value": museum_day_payout_value,
        "museum_day_net_profit": museum_day_net_profit,
        "break_even_point_price": break_even_point_price,
        "total_buy_cost": total_buy_cost if not missing_items else None,
        "item_market_net_sell_value": item_market_net_sell_value,
        "museum_vs_market_premium": museum_vs_market_premium,
        "net_profit": net_profit,
        "roi_pct": roi_pct,
        "min_profit_threshold": min_profit,
        "is_profitable": is_profitable,
        "complete": complete,
        "missing_items": missing_items,
        "max_sets_at_lowest": max_sets_at_lowest or 0,
        "most_expensive_item": most_expensive,
    }


def calculate_blood_bag_summary(market_data: dict[str, Any]) -> dict[str, Any]:
    """Summarize Empty Blood Bag cost vs filled Blood Bag market prices (0% Bazaar vs 5% Item Market)."""
    items_map = market_data.get("items") or {}
    empty_entry = items_map.get(config.EMPTY_BLOOD_BAG_ID) or {}
    empty_price = empty_entry.get("lowest_price")

    filled: list[dict[str, Any]] = []
    for item_id, name in config.BLOOD_BAGS.items():
        if item_id == config.EMPTY_BLOOD_BAG_ID:
            continue
        entry = items_map.get(item_id)
        if not entry or entry.get("lowest_price") is None:
            continue
        sell_price = int(entry["lowest_price"])
        gross_spread = (sell_price - int(empty_price)) if empty_price is not None else None
        market_net_spread = (
            (int(sell_price * (1.0 - config.ITEM_MARKET_FEE_RATE)) - int(empty_price))
            if empty_price is not None
            else None
        )
        filled.append(
            {
                "item_id": item_id,
                "name": name,
                "lowest_price": sell_price,
                "gross_spread": gross_spread,
                "market_net_spread": market_net_spread,
            }
        )

    filled.sort(key=lambda x: x["lowest_price"], reverse=True)
    best_bag = filled[0] if filled else None
    best_standard_bag = next((b for b in filled if b["item_id"] != 1012), None)
    profitable_im_count = sum(
        1 for b in filled if b["market_net_spread"] is not None and b["market_net_spread"] > 0
    )

    return {
        "empty_bag_price": int(empty_price) if empty_price is not None else None,
        "filled_bags": filled,
        "best_bag": best_bag,
        "best_standard_bag": best_standard_bag,
        "profitable_im_count": profitable_im_count,
    }


def analyze_markets(market_data: dict[str, Any]) -> dict[str, Any]:
    """Run all arbitrage and blood bag economics checks on fetched market data."""
    plushie_set = calculate_museum_set_arbitrage("plushie_set", market_data)
    flower_set = calculate_museum_set_arbitrage("flower_set", market_data)
    profitable_sets = [s for s in (plushie_set, flower_set) if s["is_profitable"]]

    return {
        "point_price": (market_data.get("points") or {}).get("lowest_price"),
        "sets": {
            "plushie_set": plushie_set,
            "flower_set": flower_set,
        },
        "profitable_sets": profitable_sets,
        "blood_bags": calculate_blood_bag_summary(market_data),
    }


def calculate_ready_museum_sets(
    owned_counts: dict[int, int] | None,
    point_price: int | None,
    market_items: dict[int, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Compute complete Plushie (13) and Flower (11) sets ready to convert at the Museum."""
    del market_items
    if owned_counts is None:
        return {
            "available": False,
            "complete_plushie_sets": 0,
            "complete_flower_sets": 0,
            "total_sets": 0,
            "total_points": 0,
            "point_price": point_price,
            "points_market_value": None,
            "has_ready_sets": False,
        }

    complete_plushie_sets = min(int(owned_counts.get(pid, 0)) for pid in config.PLUSHIES.keys())
    complete_flower_sets = min(int(owned_counts.get(fid, 0)) for fid in config.FLOWERS.keys())
    total_sets = complete_plushie_sets + complete_flower_sets
    total_points = total_sets * 10
    points_market_value = (total_points * int(point_price)) if point_price is not None else None
    museum_day_value = (
        (total_sets * (10 + config.MUSEUM_DAY_BONUS_POINTS) * int(point_price))
        if point_price is not None
        else None
    )

    return {
        "available": True,
        "complete_plushie_sets": complete_plushie_sets,
        "complete_flower_sets": complete_flower_sets,
        "total_sets": total_sets,
        "total_points": total_points,
        "point_price": point_price,
        "points_market_value": points_market_value,
        "museum_day_value": museum_day_value,
        "has_ready_sets": bool(complete_plushie_sets >= 1 or complete_flower_sets >= 1),
    }
