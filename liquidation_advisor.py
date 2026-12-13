"""Daily Inventory Liquidation Advisor: identifies sellable Cars and unused high-value items."""

from __future__ import annotations

import time
from typing import Any

import config
from torn_client import TornAPIError, TornClient

MODE_BANNER_SOLO = "High-Value Solo Listing (> $2M — List 1 at a time & stay mug-safe)"
MODE_BANNER_STANDARD = "Daily Safe Bazaar Batch (< $2M Cap)"


def _extract_unit_market_price(
    item_id: int,
    *,
    live_market_prices: dict[int, int | None] | None = None,
    market_items: dict[int, dict[str, Any]] | None = None,
    items_catalog: dict[int, dict[str, Any]] | None = None,
) -> int:
    """Resolve best available market unit price for an item without extra API calls."""
    if live_market_prices and live_market_prices.get(item_id):
        val = int(live_market_prices[item_id] or 0)
        if val > 0:
            return val
    if market_items and isinstance(market_items.get(item_id), dict):
        val = int((market_items[item_id] or {}).get("lowest_price") or 0)
        if val > 0:
            return val
    if items_catalog and isinstance(items_catalog.get(item_id), dict):
        val = int((items_catalog[item_id] or {}).get("market_value") or 0)
        if val > 0:
            return val
    return 0


def analyze_excess_blood_bags(
    owned_counts: dict[int, int] | None = None,
    inventory_items: list[dict[str, Any]] | None = None,
    *,
    items_catalog: dict[int, dict[str, Any]] | None = None,
    live_market_prices: dict[int, int | None] | None = None,
    market_items: dict[int, dict[str, Any]] | None = None,
    user_blood_type: str | None = None,
    blood_bag_reserve: int | None = None,
    irradiated_reserve: int | None = None,
) -> dict[str, Any]:
    """Compute sellable filled blood bags while preserving own/combined and Irradiated reserves."""
    eff_type = config.normalize_blood_type(
        config.USER_BLOOD_TYPE if user_blood_type is None else user_blood_type
    )
    std_reserve = max(
        0,
        int(config.BLOOD_BAG_RESERVE if blood_bag_reserve is None else blood_bag_reserve),
    )
    irr_reserve = max(
        0,
        int(
            config.IRRADIATED_BLOOD_RESERVE
            if irradiated_reserve is None
            else irradiated_reserve
        ),
    )

    if owned_counts is None and inventory_items is None:
        return {
            "ok": False,
            "user_blood_type": eff_type,
            "mode": "blood_type" if eff_type else "combined_fallback",
            "blood_bag_reserve": std_reserve,
            "irradiated_reserve": irr_reserve,
            "sellable_bags": [],
            "total_sellable_qty": 0,
            "total_estimated_value": 0,
            "has_excess": False,
            "non_matching_item_ids": [],
            "sellable_by_id": {},
        }

    tracked_ids: set[int] = set(config.STANDARD_BLOOD_BAG_TYPES.keys()) | {
        config.IRRADIATED_BLOOD_BAG_ID
    }
    bag_qty_by_id: dict[int, int] = {}

    if inventory_items is not None:
        for entry in inventory_items:
            if not isinstance(entry, dict) or entry.get("id") is None:
                continue
            if entry.get("equipped") or entry.get("faction_owned"):
                continue
            iid = int(entry["id"])
            if iid not in tracked_ids:
                continue
            amt = int(entry.get("amount") or 0)
            if amt > 0:
                bag_qty_by_id[iid] = bag_qty_by_id.get(iid, 0) + amt
    elif owned_counts is not None:
        for iid in tracked_ids:
            amt = int(owned_counts.get(iid) or 0)
            if amt > 0:
                bag_qty_by_id[iid] = amt

    # Exclude Empty Blood Bag (731) explicitly under all circumstances
    bag_qty_by_id.pop(config.EMPTY_BLOOD_BAG_ID, None)

    sellable_bags: list[dict[str, Any]] = []
    reserves_by_id: dict[int, int] = {}

    if eff_type:
        for iid, btype in config.STANDARD_BLOOD_BAG_TYPES.items():
            qty = bag_qty_by_id.get(iid, 0)
            if qty <= 0:
                continue
            if btype == eff_type:
                reserves_by_id[iid] = min(qty, std_reserve)
            else:
                reserves_by_id[iid] = 0
    else:
        # Fallback when USER_BLOOD_TYPE is blank: keep BLOOD_BAG_RESERVE across combined standard bags
        # starting with the largest stack(s) so primary stock stays intact.
        remaining_std_reserve = std_reserve
        std_stacks = sorted(
            (
                (iid, bag_qty_by_id.get(iid, 0))
                for iid in config.STANDARD_BLOOD_BAG_TYPES
                if bag_qty_by_id.get(iid, 0) > 0
            ),
            key=lambda pair: (-pair[1], pair[0]),
        )
        for iid, qty in std_stacks:
            kept = min(qty, remaining_std_reserve)
            reserves_by_id[iid] = kept
            remaining_std_reserve -= kept

    irr_id = config.IRRADIATED_BLOOD_BAG_ID
    irr_qty = bag_qty_by_id.get(irr_id, 0)
    if irr_qty > 0:
        reserves_by_id[irr_id] = min(irr_qty, irr_reserve)

    for iid in sorted(bag_qty_by_id.keys()):
        qty = bag_qty_by_id[iid]
        reserve_kept = reserves_by_id.get(iid, 0)
        sell_qty = max(0, qty - reserve_kept)
        if sell_qty <= 0:
            continue

        is_irradiated = iid == irr_id
        btype = "Irradiated" if is_irradiated else config.STANDARD_BLOOD_BAG_TYPES[iid]
        is_user_type = bool(eff_type and btype == eff_type)
        name = str(
            (items_catalog.get(iid) or {}).get("name")
            if isinstance(items_catalog, dict) and items_catalog.get(iid)
            else config.BLOOD_BAGS.get(iid, f"Blood Bag : {btype}")
        )
        unit_val = _extract_unit_market_price(
            iid,
            live_market_prices=live_market_prices,
            market_items=market_items,
            items_catalog=items_catalog,
        )
        total_val = sell_qty * unit_val
        rec_price = (
            max(1, int(unit_val * (1.0 - config.BAZAAR_UNDERCUT_PERCENT)))
            if unit_val > 0
            else 0
        )
        rec_total = sell_qty * rec_price
        sellable_bags.append(
            {
                "item_id": iid,
                "name": name,
                "blood_type": btype,
                "category": "Medical",
                "is_car": False,
                "is_blood_bag": True,
                "is_user_blood_type": is_user_type,
                "is_irradiated": is_irradiated,
                "owned_qty": qty,
                "in_display": True,
                "reserve_kept": reserve_kept,
                "sellable_qty": sell_qty,
                "unit_value": unit_val,
                "total_value": total_val,
                "recommended_price": rec_price,
                "recommended_total": rec_total,
            }
        )

    sellable_bags.sort(
        key=lambda r: (
            1 if (r["is_user_blood_type"] or r["is_irradiated"]) else 0,
            -int(r["total_value"]),
            -int(r["sellable_qty"]),
            int(r["item_id"]),
        )
    )

    total_sellable_qty = sum(int(r["sellable_qty"]) for r in sellable_bags)
    total_estimated_value = sum(int(r["total_value"]) for r in sellable_bags)
    total_recommended_value = sum(int(r["recommended_total"]) for r in sellable_bags)
    non_matching_ids = sorted(
        int(r["item_id"])
        for r in sellable_bags
        if (eff_type and not r["is_user_blood_type"] and not r["is_irradiated"])
    )
    sellable_by_id = {int(r["item_id"]): int(r["sellable_qty"]) for r in sellable_bags}

    return {
        "ok": True,
        "user_blood_type": eff_type,
        "mode": "blood_type" if eff_type else "combined_fallback",
        "blood_bag_reserve": std_reserve,
        "irradiated_reserve": irr_reserve,
        "sellable_bags": sellable_bags,
        "total_sellable_qty": total_sellable_qty,
        "total_estimated_value": total_estimated_value,
        "total_recommended_value": total_recommended_value,
        "has_excess": total_sellable_qty > 0,
        "non_matching_item_ids": non_matching_ids,
        "sellable_by_id": sellable_by_id,
    }


def filter_hourly_excess_blood_bags(
    report: dict[str, Any] | None,
    *,
    min_own_excess: int | None = None,
) -> dict[str, Any]:
    """Filter excess blood bags for hourly alerts (own >= 50, non-matching >= 1, exclude Irradiated)."""
    eff_min = max(
        1,
        int(config.BLOOD_BAG_HOURLY_MIN_EXCESS if min_own_excess is None else min_own_excess),
    )
    if not isinstance(report, dict) or not report.get("ok"):
        return {
            "ok": False,
            "user_blood_type": str((report or {}).get("user_blood_type") or ""),
            "mode": str((report or {}).get("mode") or "combined_fallback"),
            "blood_bag_reserve": int((report or {}).get("blood_bag_reserve") or config.BLOOD_BAG_RESERVE),
            "irradiated_reserve": int((report or {}).get("irradiated_reserve") or config.IRRADIATED_BLOOD_RESERVE),
            "sellable_bags": [],
            "total_sellable_qty": 0,
            "total_estimated_value": 0,
            "total_recommended_value": 0,
            "has_excess": False,
            "non_matching_item_ids": [],
            "sellable_by_id": {},
        }

    eff_type = config.normalize_blood_type(report.get("user_blood_type"))
    std_rows = [
        dict(row)
        for row in (report.get("sellable_bags") or [])
        if isinstance(row, dict)
        and not row.get("is_irradiated")
        and int(row.get("item_id") or 0) != config.IRRADIATED_BLOOD_BAG_ID
        and int(row.get("sellable_qty") or 0) > 0
    ]

    qualifying: list[dict[str, Any]] = []
    if eff_type:
        for row in std_rows:
            qty = int(row.get("sellable_qty") or 0)
            is_own = bool(row.get("is_user_blood_type")) or (
                config.normalize_blood_type(row.get("blood_type")) == eff_type
            )
            if is_own:
                if qty >= eff_min:
                    qualifying.append(row)
            else:
                if qty >= 1:
                    qualifying.append(row)
    else:
        combined_std_qty = sum(int(r.get("sellable_qty") or 0) for r in std_rows)
        if combined_std_qty >= eff_min:
            qualifying = std_rows

    total_qty = sum(int(r.get("sellable_qty") or 0) for r in qualifying)
    total_val = sum(int(r.get("total_value") or 0) for r in qualifying)
    total_rec = sum(
        int(
            r.get("recommended_total")
            if r.get("recommended_total") is not None
            else int(r.get("sellable_qty") or 0)
            * (
                int(r.get("recommended_price") or 0)
                or (
                    max(1, int(int(r.get("unit_value") or 0) * (1.0 - config.BAZAAR_UNDERCUT_PERCENT)))
                    if int(r.get("unit_value") or 0) > 0
                    else 0
                )
            )
        )
        for r in qualifying
    )
    non_matching_ids = sorted(
        int(r["item_id"])
        for r in qualifying
        if eff_type and not r.get("is_user_blood_type")
    )
    sellable_by_id = {int(r["item_id"]): int(r["sellable_qty"]) for r in qualifying}

    return {
        "ok": True,
        "user_blood_type": eff_type,
        "mode": report.get("mode") or ("blood_type" if eff_type else "combined_fallback"),
        "blood_bag_reserve": int(report.get("blood_bag_reserve") or 0),
        "irradiated_reserve": int(report.get("irradiated_reserve") or 0),
        "sellable_bags": qualifying,
        "total_sellable_qty": total_qty,
        "total_estimated_value": total_val,
        "total_recommended_value": total_rec,
        "has_excess": total_qty > 0,
        "non_matching_item_ids": non_matching_ids,
        "sellable_by_id": sellable_by_id,
    }


def analyze_liquidation(
    inventory_items: list[dict[str, Any]],
    display_items: list[dict[str, Any]],
    items_catalog: dict[int, dict[str, Any]],
    min_stack_value: int = config.LIQUIDATION_MIN_STACK_VALUE,
    protected_categories: frozenset[str] = config.LIQUIDATION_PROTECTED_CATEGORIES,
    protected_names: frozenset[str] = config.LIQUIDATION_PROTECTED_ITEM_NAMES,
    *,
    market_items: dict[int, dict[str, Any]] | None = None,
    user_blood_type: str | None = None,
    blood_bag_reserve: int | None = None,
    irradiated_reserve: int | None = None,
) -> dict[str, Any]:
    """Identify sellable Cars, excess filled Blood Bags, and high-value unused items."""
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

    excess_blood = analyze_excess_blood_bags(
        inventory_items=inventory_items,
        items_catalog=items_catalog,
        market_items=market_items,
        user_blood_type=user_blood_type,
        blood_bag_reserve=blood_bag_reserve,
        irradiated_reserve=irradiated_reserve,
    )
    blood_bags = list(excess_blood.get("sellable_bags") or [])

    candidates = cars + blood_bags + high_value_items
    cars_value = sum(c["total_value"] for c in cars)
    blood_bags_value = sum(b["total_value"] for b in blood_bags)
    high_value_total = sum(h["total_value"] for h in high_value_items)

    return {
        "cars": cars,
        "blood_bags": blood_bags,
        "high_value_items": high_value_items,
        "candidates": candidates,
        "candidate_count": len(candidates),
        "cars_value": cars_value,
        "blood_bags_value": blood_bags_value,
        "high_value_total": high_value_total,
        "total_unlockable_cash": cars_value + blood_bags_value + high_value_total,
        "excess_blood_bags": excess_blood,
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
            "is_blood_bag": bool(cand.get("is_blood_bag")),
            "in_display": bool(cand.get("in_display")),
            "reserve_kept": cand.get("reserve_kept"),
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
    prefetched_market_items: dict[int, dict[str, Any]] | None = None,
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
            "blood_bags": [],
            "high_value_items": [],
            "candidates": [],
            "candidate_count": 0,
            "cars_value": 0,
            "blood_bags_value": 0,
            "high_value_total": 0,
            "total_unlockable_cash": 0,
            "excess_blood_bags": None,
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

    analysis = analyze_liquidation(
        inventory_items,
        display_items,
        catalog_res["catalog"],
        market_items=prefetched_market_items,
    )
    candidates = analysis["candidates"]
    max_val = config.LIQUIDATION_BATCH_MAX_VALUE
    live_prices: dict[int, int | None] = {}
    if isinstance(prefetched_market_items, dict):
        for c in candidates:
            cid = int(c["item_id"])
            entry = prefetched_market_items.get(cid)
            if isinstance(entry, dict) and entry.get("lowest_price"):
                low_p = int(entry["lowest_price"] or 0)
                if low_p > 0:
                    live_prices[cid] = low_p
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
