"""Daily Display Case Collector: finds inventory items missing from your Display Case."""

from __future__ import annotations

import time
from typing import Any

import config
from torn_client import TornClient


def find_missing_display_items(
    inventory_items: list[dict[str, Any]],
    display_items: list[dict[str, Any]],
) -> dict[str, Any]:
    """Return owned, unequipped, non-faction inventory items that have 0 quantity in Display Case."""
    display_ids: set[int] = {
        int(entry["id"])
        for entry in display_items
        if entry.get("id") is not None and int(entry.get("quantity") or 0) > 0
    }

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
                "id": item_id,
                "name": str(entry.get("name") or f"Item {item_id}"),
                "category": str(entry.get("category") or "Other"),
                "amount": amount,
            }
        else:
            owned_by_id[item_id]["amount"] += amount

    missing_items = [
        item for item_id, item in owned_by_id.items() if item_id not in display_ids
    ]
    missing_items.sort(key=lambda x: (x["category"], x["name"]))

    return {
        "total_inventory_unique": len(owned_by_id),
        "total_display_unique": len(display_ids),
        "missing_count": len(missing_items),
        "missing_items": missing_items,
    }


def run_display_case_check(torn_client: TornClient) -> dict[str, Any]:
    """Fetch full user inventory and Display Case, then identify items to move to Display Case."""
    checked_at = int(time.time())
    inv_res = torn_client.fetch_inventory(config.INVENTORY_CATEGORIES)
    if not inv_res.get("ok"):
        return {
            "ok": False,
            "permission_error": bool(inv_res.get("permission_error")),
            "checked_at": checked_at,
            "error": inv_res.get("error") or "Inventory fetch failed",
            "total_inventory_unique": 0,
            "total_display_unique": 0,
            "missing_count": 0,
            "missing_items": [],
        }

    disp_res = torn_client.fetch_user_display()
    if not disp_res.get("ok"):
        return {
            "ok": False,
            "permission_error": False,
            "checked_at": checked_at,
            "error": disp_res.get("error") or "Display fetch failed",
            "total_inventory_unique": 0,
            "total_display_unique": 0,
            "missing_count": 0,
            "missing_items": [],
        }

    diff = find_missing_display_items(inv_res["items"], disp_res["items"])
    return {
        "ok": True,
        "permission_error": False,
        "checked_at": checked_at,
        "error": None,
        "empty_blood_bags": inv_res.get("empty_blood_bags"),
        "inventory_items": inv_res["items"],
        "display_items": disp_res["items"],
        **diff,
    }
