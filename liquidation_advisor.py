"""Daily Inventory Liquidation Advisor: identifies sellable Cars and unused high-value items."""

from __future__ import annotations

import time
from typing import Any

import config
from torn_client import TornAPIError, TornClient

MODE_BANNER_SOLO = "High-Value Solo Listing (> $2M — List 1 at a time & stay mug-safe)"
MODE_BANNER_STANDARD = "Daily Safe Bazaar Batch (< $2M Cap)"


def analyze_liquidation(
    inventory_items: list[dict[str, Any]],
    display_items: list[dict[str, Any]],
    items_catalog: dict[int, dict[str, Any]],
    min_stack_value: int = config.LIQUIDATION_MIN_STACK_VALUE,
    protected_categories: frozenset[str] = config.LIQUIDATION_PROTECTED_CATEGORIES,
    protected_names: frozenset[str] = config.LIQUIDATION_PROTECTED_ITEM_NAMES,
) -> dict[str, Any]:
    """Identify sellable Cars and high-value unused items, protecting utilities and 1 Display copy."""
    display_ids: set[int] = {
        int(entry["id"])
        for entry in display_items
        if entry.get("id") is not None and int(entry.get("quantity") or 0) > 0
    }
    protected_cats_lower = {c.strip().lower() for c in protected_categories}
    protected_names_lower = {n.strip().lower() for n in protected_names}

    owned_by_id: dict[int, dict[str, Any]] = {}
    for entry in inventory_items:
        if entry.get("id") is None:
            continue
        if entry.get("equipped") or entry.get("faction_owned"):
            continue
        amount = int(entry.get("amount") or 0)
        if amount <= 0:
            continue

        item_id = int(entry["id"])
        if item_id not in owned_by_id:
            owned_by_id[item_id] = {
                "item_id": item_id,
                "name": str(entry.get("name") or f"Item {item_id}"),
                "category": str(entry.get("category") or "Other"),
                "amount": amount,
            }
        else:
            owned_by_id[item_id]["amount"] += amount

    cars: list[dict[str, Any]] = []
    high_value_items: list[dict[str, Any]] = []

    for item_id, owned in owned_by_id.items():
        meta = items_catalog.get(item_id) or {}
        if meta.get("tradeable") is False:
            continue

        inv_cat = owned["category"]
        cat_type = str(meta.get("type") or "")
        if inv_cat.strip().lower() in protected_cats_lower or cat_type.strip().lower() in protected_cats_lower:
            continue

        item_name = owned["name"]
        meta_name = str(meta.get("name") or item_name)
        if (
            item_name.strip().lower() in protected_names_lower
            or meta_name.strip().lower() in protected_names_lower
        ):
            continue

        in_display = item_id in display_ids
        sellable_qty = owned["amount"] if in_display else (owned["amount"] - 1)
        if sellable_qty <= 0:
            continue

        unit_value = int(meta.get("market_value") or 0)
        total_value = sellable_qty * unit_value
        is_car = (inv_cat.strip().lower() == "car") or (cat_type.strip().lower() == "car")

        if not is_car and total_value < min_stack_value:
            continue

        row = {
            "item_id": item_id,
            "name": meta_name,
            "category": inv_cat,
            "is_car": is_car,
            "owned_qty": owned["amount"],
            "in_display": in_display,
            "sellable_qty": sellable_qty,
            "unit_value": unit_value,
            "total_value": total_value,
        }
        if is_car:
            cars.append(row)
        else:
            high_value_items.append(row)

    cars.sort(key=lambda x: (-x["total_value"], x["name"]))
    high_value_items.sort(key=lambda x: (-x["total_value"], x["name"]))

    candidates = cars + high_value_items
    cars_value = sum(c["total_value"] for c in cars)
    high_value_total = sum(h["total_value"] for h in high_value_items)

    return {
        "cars": cars,
        "high_value_items": high_value_items,
        "candidates": candidates,
        "candidate_count": len(candidates),
        "cars_value": cars_value,
        "high_value_total": high_value_total,
        "total_unlockable_cash": cars_value + high_value_total,
    }


def _compute_recommended_price(
    lowest_market_price: int | None,
    fallback_market_value: int,
    undercut_pct: float = config.BAZAAR_UNDERCUT_PERCENT,
) -> tuple[int, int, str]:
    """Compute reference price and -2% undercut Bazaar price with catalog fallback."""
    if lowest_market_price is not None and int(lowest_market_price) > 0:
        ref_price = int(lowest_market_price)
        source = "live_market"
    else:
        ref_price = max(0, int(fallback_market_value or 0))
        source = "catalog_fallback"

    if ref_price <= 0:
        return 0, 0, source

    rec_price = max(1, int(ref_price * (1.0 - undercut_pct)))
    return ref_price, rec_price, source


def build_mug_safe_batch(
    candidates: list[dict[str, Any]],
    live_market_prices: dict[int, int | None] | None = None,
    max_batch_value: int = config.LIQUIDATION_BATCH_MAX_VALUE,
    undercut_pct: float = config.BAZAAR_UNDERCUT_PERCENT,
) -> dict[str, Any]:
    """Select today's mug-safe Bazaar batch (<$2M cap, or Solo qty=1 if >$2M unit exists)."""
    if not candidates:
        return {
            "batch_mode": "empty",
            "mode_banner": MODE_BANNER_STANDARD,
            "batch_max_value": max_batch_value,
            "batch_items": [],
            "batch_total": 0,
            "backlog_stacks": 0,
            "backlog_units": 0,
            "backlog_value": 0,
        }

    live_prices = live_market_prices or {}
    priced_rows: list[tuple[dict[str, Any], int | None, int, int, str]] = []
    solo_candidates: list[tuple[dict[str, Any], int | None, int, int, str]] = []

    for c in candidates:
        item_id = int(c["item_id"])
        raw_live = live_prices.get(item_id)
        lowest_mkt = int(raw_live) if raw_live is not None and int(raw_live) > 0 else None
        ref_price, rec_price, source = _compute_recommended_price(
            lowest_mkt,
            int(c.get("unit_value") or 0),
            undercut_pct=undercut_pct,
        )
        row_tuple = (c, lowest_mkt, ref_price, rec_price, source)
        priced_rows.append(row_tuple)
        if ref_price > max_batch_value or rec_price >= max_batch_value:
            solo_candidates.append(row_tuple)

    def _make_batch_entry(
        cand: dict[str, Any],
        lowest_mkt: int | None,
        ref_price: int,
        rec_price: int,
        source: str,
        list_qty: int,
    ) -> dict[str, Any]:
        return {
            "item_id": int(cand["item_id"]),
            "name": cand["name"],
            "category": cand["category"],
            "is_car": bool(cand.get("is_car")),
            "in_display": bool(cand.get("in_display")),
            "owned_qty": int(cand["owned_qty"]),
            "sellable_qty": int(cand["sellable_qty"]),
            "recommended_qty": list_qty,
            "lowest_market_price": lowest_mkt,
            "reference_market_price": ref_price,
            "recommended_price": rec_price,
            "price_source": source,
            "line_total": list_qty * rec_price,
        }

    batch_items: list[dict[str, Any]] = []
    listed_qty_by_id: dict[int, int] = {}

    if solo_candidates:
        solo_candidates.sort(
            key=lambda r: (-r[2], -r[3], -int(bool(r[0].get("is_car"))), str(r[0]["name"]))
        )
        top_cand, lowest_mkt, ref_price, rec_price, source = solo_candidates[0]
        entry = _make_batch_entry(top_cand, lowest_mkt, ref_price, rec_price, source, list_qty=1)
        batch_items.append(entry)
        listed_qty_by_id[int(top_cand["item_id"])] = 1
        batch_mode = "solo"
        mode_banner = MODE_BANNER_SOLO
        batch_total = entry["line_total"]
    else:
        batch_mode = "standard"
        mode_banner = MODE_BANNER_STANDARD
        budget_ceiling = max(0, max_batch_value - 1)
        running_total = 0

        for cand, lowest_mkt, ref_price, rec_price, source in priced_rows:
            remaining_budget = budget_ceiling - running_total
            if rec_price <= 0 or remaining_budget < rec_price:
                continue
            list_qty = min(int(cand["sellable_qty"]), remaining_budget // rec_price)
            if list_qty <= 0:
                continue
            entry = _make_batch_entry(cand, lowest_mkt, ref_price, rec_price, source, list_qty=list_qty)
            batch_items.append(entry)
            listed_qty_by_id[int(cand["item_id"])] = list_qty
            running_total += entry["line_total"]

        batch_total = running_total

    backlog_stacks = 0
    backlog_units = 0
    backlog_value = 0
    for cand, _lowest_mkt, _ref_price, rec_price, _source in priced_rows:
        item_id = int(cand["item_id"])
        leftover_qty = int(cand["sellable_qty"]) - listed_qty_by_id.get(item_id, 0)
        if leftover_qty > 0:
            backlog_stacks += 1
            backlog_units += leftover_qty
            unit_val = rec_price if rec_price > 0 else int(cand.get("unit_value") or 0)
            backlog_value += leftover_qty * unit_val

    return {
        "batch_mode": batch_mode,
        "mode_banner": mode_banner,
        "batch_max_value": max_batch_value,
        "batch_items": batch_items,
        "batch_total": batch_total,
        "backlog_stacks": backlog_stacks,
        "backlog_units": backlog_units,
        "backlog_value": backlog_value,
    }


def _fetch_lowest_price(torn_client: TornClient, item_id: int) -> int | None:
    """Safely fetch cheapest Item Market listing price for one item, returning None on error or empty market."""
    try:
        mkt = torn_client.fetch_item_market_lowest(item_id)
    except TornAPIError:
        return None
    lowest = mkt.get("lowest_price")
    return int(lowest) if lowest is not None and int(lowest) > 0 else None


def run_liquidation_check(
    torn_client: TornClient,
    inventory_items: list[dict[str, Any]],
    display_items: list[dict[str, Any]],
) -> dict[str, Any]:
    """Fetch 24h-cached /v2/torn/items catalog, select daily mug-safe batch, and price at live -2%."""
    checked_at = int(time.time())
    catalog_res = torn_client.fetch_torn_items_catalog()
    if not catalog_res.get("ok"):
        return {
            "ok": False,
            "checked_at": checked_at,
            "catalog_count": 0,
            "cars": [],
            "high_value_items": [],
            "candidates": [],
            "candidate_count": 0,
            "cars_value": 0,
            "high_value_total": 0,
            "total_unlockable_cash": 0,
            "batch_mode": "empty",
            "mode_banner": MODE_BANNER_STANDARD,
            "batch_max_value": config.LIQUIDATION_BATCH_MAX_VALUE,
            "batch_items": [],
            "batch_total": 0,
            "backlog_stacks": 0,
            "backlog_units": 0,
            "backlog_value": 0,
            "market_lookups": 0,
            "error": catalog_res.get("error") or "Catalog fetch failed",
        }

    analysis = analyze_liquidation(inventory_items, display_items, catalog_res["catalog"])
    candidates = analysis["candidates"]
    max_val = config.LIQUIDATION_BATCH_MAX_VALUE
    live_prices: dict[int, int | None] = {}
    market_lookups = 0
    solo_confirmed = False

    # Step 1: Check catalog >$2M candidates first (highest value first) to minimize API calls in Solo Mode
    high_catalog = sorted(
        (c for c in candidates if int(c.get("unit_value") or 0) > max_val),
        key=lambda c: (-int(c.get("unit_value") or 0), -int(bool(c.get("is_car"))), str(c["name"])),
    )
    for c in high_catalog:
        item_id = int(c["item_id"])
        if item_id not in live_prices:
            live_prices[item_id] = _fetch_lowest_price(torn_client, item_id)
            market_lookups += 1
        ref_price, rec_price, _ = _compute_recommended_price(
            live_prices[item_id],
            int(c.get("unit_value") or 0),
        )
        if ref_price > max_val or rec_price >= max_val:
            solo_confirmed = True
            break

    # Step 2: If no verified >$2M solo item, pack Standard Batch (<$2M) fetching live prices only for packed items
    if not solo_confirmed and candidates:
        budget_ceiling = max(0, max_val - 1)
        running_total = 0
        for c in candidates:
            remaining_budget = budget_ceiling - running_total
            if remaining_budget <= 0:
                break
            item_id = int(c["item_id"])
            cat_val = int(c.get("unit_value") or 0)
            if item_id not in live_prices:
                if running_total > 0 and cat_val > 0 and int(cat_val * 0.5) > remaining_budget:
                    continue
                live_prices[item_id] = _fetch_lowest_price(torn_client, item_id)
                market_lookups += 1
            ref_price, rec_price, _ = _compute_recommended_price(live_prices[item_id], cat_val)
            if ref_price > max_val or rec_price >= max_val:
                break
            if 0 < rec_price <= remaining_budget:
                list_qty = min(int(c["sellable_qty"]), remaining_budget // rec_price)
                running_total += list_qty * rec_price

    batch = build_mug_safe_batch(
        candidates,
        live_market_prices=live_prices,
        max_batch_value=max_val,
        undercut_pct=config.BAZAAR_UNDERCUT_PERCENT,
    )

    return {
        "ok": True,
        "checked_at": checked_at,
        "catalog_count": catalog_res["count"],
        "market_lookups": market_lookups,
        "error": None,
        **analysis,
        **batch,
    }
