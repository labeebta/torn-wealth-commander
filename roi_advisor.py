"""Bank vs. Stock Benefit Block ROI Advisor (multiplier APR math + 2^k increment doubling)."""

from __future__ import annotations

from typing import Any

import config

# Verified Torn Stocks 3.0 Benefit Blocks
CASH_BLOCKS: dict[str, dict[str, Any]] = {
    "TCT": {"payout": 1_000_000, "default_req": 100_000, "default_freq": 31, "label": "$1,000,000"},
    "GRN": {"payout": 4_000_000, "default_req": 500_000, "default_freq": 31, "label": "$4,000,000"},
    "IOU": {"payout": 12_000_000, "default_req": 3_000_000, "default_freq": 31, "label": "$12,000,000"},
    "TMI": {"payout": 25_000_000, "default_req": 6_000_000, "default_freq": 31, "label": "$25,000,000"},
    "TSB": {"payout": 50_000_000, "default_req": 3_000_000, "default_freq": 31, "label": "$50,000,000"},
    "CNC": {"payout": 80_000_000, "default_req": 7_500_000, "default_freq": 31, "label": "$80,000,000"},
}

POINTS_BLOCKS: dict[str, dict[str, Any]] = {
    "PTS": {"points": 100, "default_req": 10_000_000, "default_freq": 7, "label": "100 points"},
}

ITEM_BLOCKS: dict[str, dict[str, Any]] = {
    "THS": {"item_id": 365, "default_req": 150_000, "default_freq": 7, "label": "Box of Medical Supplies"},
    "LAG": {"item_id": 368, "default_req": 750_000, "default_freq": 7, "label": "Lawyer's Business Card"},
    "SYM": {"item_id": 370, "default_req": 500_000, "default_freq": 7, "label": "Drug Pack"},
    "LSC": {"item_id": 369, "default_req": 500_000, "default_freq": 7, "label": "Lottery Voucher"},
    "PRN": {"item_id": 366, "default_req": 1_000_000, "default_freq": 7, "label": "Erotic DVD"},
    "ASS": {"item_id": 817, "default_req": 1_000_000, "default_freq": 7, "label": "Six-Pack of Alcohol"},
    "EWM": {"item_id": 364, "default_req": 1_000_000, "default_freq": 7, "label": "Box of Grenades"},
    "FHG": {"item_id": 367, "default_req": 2_000_000, "default_freq": 7, "label": "Feathery Hotel Coupon"},
    "MUN": {"item_id": 818, "default_req": 5_000_000, "default_freq": 7, "label": "Six-Pack of Energy Drink"},
}

TCI_DEFAULT_REQ: int = 1_500_000


def calculate_effective_bank_apr(
    base_apr: float,
    bank_merits: int = config.BANK_INTEREST_MERITS,
    owns_tci: bool = False,
) -> float:
    """Apply Torn's multiplier bonus formula: base * (1 + 0.05 * merits + 0.10 * TCI)."""
    multiplier = 1.0 + (0.05 * max(0, int(bank_merits))) + (0.10 if owns_tci else 0.0)
    return round(float(base_apr) * multiplier, 2)


def _index_global_stocks(
    stocks_summary: dict[str, Any] | None,
    global_stocks_raw: dict[str, Any] | list[dict[str, Any]] | None,
) -> dict[str, dict[str, Any]]:
    """Build acronym-keyed stock market lookup from cached stocks_summary or raw /v2/torn/stocks."""
    indexed: dict[str, dict[str, Any]] = {}
    pre = (stocks_summary or {}).get("global_stocks") if isinstance(stocks_summary, dict) else None
    if isinstance(pre, dict) and pre:
        for acr, row in pre.items():
            if isinstance(row, dict):
                indexed[str(acr).strip().upper()] = dict(row)
        if indexed:
            return indexed

    raw_list: list[dict[str, Any]] = []
    if isinstance(global_stocks_raw, list):
        raw_list = [e for e in global_stocks_raw if isinstance(e, dict)]
    elif isinstance(global_stocks_raw, dict):
        inner = global_stocks_raw.get("stocks")
        if isinstance(inner, dict):
            raw_list = [e for e in inner.values() if isinstance(e, dict)]
        elif isinstance(inner, list):
            raw_list = [e for e in inner if isinstance(e, dict)]

    for entry in raw_list:
        acr = str(entry.get("acronym") or "").strip().upper()
        if not acr:
            continue
        mkt = entry.get("market") or {}
        raw_price = mkt.get("price") if mkt.get("price") is not None else entry.get("current_price")
        bonus = entry.get("bonus") or entry.get("benefit") or {}
        if "passive" in bonus:
            passive = bool(bonus.get("passive"))
        else:
            passive = str(bonus.get("type") or "").strip().lower() == "passive"
        indexed[acr] = {
            "stock_id": int(entry.get("id") or entry.get("stock_id") or 0),
            "acronym": acr,
            "name": str(entry.get("name") or acr),
            "current_price": float(raw_price or 0.0),
            "requirement": int(bonus.get("requirement") or 0),
            "frequency": int(bonus.get("frequency") or 0),
            "passive": passive,
            "description": str(bonus.get("description") or ""),
        }
    return indexed


def _resolve_bank_benchmark(
    rates: dict[str, float],
    city_bank: int,
    bank_merits: int,
    owns_tci: bool,
) -> dict[str, Any]:
    """Compute City Bank effective APR benchmarks for 2w building and best of 2m/3m capped."""
    bank_under_cap = city_bank < config.CITY_BANK_GOAL
    base_2w = float(rates.get("2w") or 0.0)
    eff_2w = calculate_effective_bank_apr(base_2w, bank_merits, owns_tci) if base_2w > 0 else 0.0

    long_candidates = [(term, float(rates[term])) for term in ("2m", "3m") if rates.get(term)]
    if long_candidates:
        best_long_term, best_long_base = max(long_candidates, key=lambda pair: pair[1])
        eff_long = calculate_effective_bank_apr(best_long_base, bank_merits, owns_tci)
    else:
        best_long_term, best_long_base, eff_long = "3m", 0.0, 0.0

    if bank_under_cap and base_2w > 0:
        active_term = "2w"
        active_base = base_2w
        active_eff = eff_2w
    else:
        active_term = best_long_term
        active_base = best_long_base
        active_eff = eff_long

    return {
        "bank_under_cap": bank_under_cap,
        "active_term": active_term,
        "active_base_apr": active_base,
        "active_effective_apr": active_eff,
        "base_2w_apr": base_2w,
        "effective_2w_apr": eff_2w,
        "best_long_term": best_long_term,
        "best_long_base_apr": best_long_base,
        "effective_long_apr": eff_long,
    }


def _evaluate_income_block(
    acronym: str,
    meta: dict[str, Any],
    payout_value: int | None,
    payout_label: str,
    freq_days: int,
    base_req: int,
    current_inc: int,
    liquid_cash: int,
) -> dict[str, Any] | None:
    """Compute cost, annualized payout, ROI APR, and payback days for one next income block."""
    price = float(meta.get("current_price") or 0.0)
    if price <= 0 or base_req <= 0 or freq_days <= 0 or not payout_value or payout_value <= 0:
        return None

    next_inc = current_inc + 1
    next_shares = base_req * (2**current_inc)
    next_cost = int(round(next_shares * price))
    if next_cost <= 0:
        return None

    annual_payout = float(payout_value) * (365.0 / float(freq_days))
    roi_apr = round((annual_payout / float(next_cost)) * 100.0, 2)
    payback_days = round((float(next_cost) / annual_payout) * 365.0, 1)
    return {
        "acronym": acronym,
        "name": str(meta.get("name") or acronym),
        "kind": "income",
        "current_increment": current_inc,
        "next_increment": next_inc,
        "next_shares": next_shares,
        "share_price": price,
        "next_block_cost": next_cost,
        "payout_value": int(payout_value),
        "payout_label": payout_label,
        "frequency_days": int(freq_days),
        "annual_payout": int(round(annual_payout)),
        "roi_apr": roi_apr,
        "payback_days": payback_days,
        "affordable": liquid_cash >= next_cost,
    }


def analyze_bank_vs_stocks_roi(
    profile: dict[str, Any] | None,
    bank_rates: dict[str, Any] | None,
    stocks_summary: dict[str, Any] | None = None,
    global_stocks_raw: dict[str, Any] | list[dict[str, Any]] | None = None,
    items_catalog: dict[int, dict[str, Any]] | None = None,
    points_market_price: int | None = None,
    bank_merits: int | None = None,
) -> dict[str, Any]:
    """Compare City Bank effective APR against next-increment Stock Benefit Block ROI."""
    money = (profile or {}).get("money") or {}
    city_bank = max(0, int((money.get("city_bank") or {}).get("amount") or 0))
    wallet = max(0, int(money.get("wallet") or 0))
    raw_fv = money.get("faction_vault")
    if raw_fv is None:
        fac_obj = money.get("faction")
        raw_fv = fac_obj.get("money") if isinstance(fac_obj, dict) else 0
    faction_vault = max(0, int(raw_fv or 0))
    liquid_cash = faction_vault + wallet

    resolved_merits = (
        int(bank_merits)
        if bank_merits is not None
        else int(money.get("bank_interest_merits") if money.get("bank_interest_merits") is not None else config.BANK_INTEREST_MERITS)
    )

    holdings_by_acr: dict[str, dict[str, Any]] = {}
    for h in (stocks_summary or {}).get("holdings") or []:
        acr = str(h.get("acronym") or "").strip().upper()
        if acr:
            holdings_by_acr[acr] = h

    tci_holding = holdings_by_acr.get("TCI") or {}
    owns_tci = bool(
        int(tci_holding.get("benefit_increment") or 0) >= 1
        or int(tci_holding.get("shares") or 0) >= TCI_DEFAULT_REQ
    )

    rates_dict = (bank_rates or {}).get("rates") if isinstance(bank_rates, dict) else {}
    if not isinstance(rates_dict, dict):
        rates_dict = {}
    bank_bench = _resolve_bank_benchmark(rates_dict, city_bank, resolved_merits, owns_tci)

    global_map = _index_global_stocks(stocks_summary, global_stocks_raw)
    catalog = items_catalog or {}
    pt_price = int(points_market_price) if (points_market_price and int(points_market_price) > 0) else 0

    candidates: list[dict[str, Any]] = []

    for acr, spec in CASH_BLOCKS.items():
        meta = global_map.get(acr)
        if not meta:
            continue
        cur_inc = int((holdings_by_acr.get(acr) or {}).get("benefit_increment") or 0)
        entry = _evaluate_income_block(
            acronym=acr,
            meta=meta,
            payout_value=int(spec["payout"]),
            payout_label=str(spec["label"]),
            freq_days=int(meta.get("frequency") or spec["default_freq"]),
            base_req=int(meta.get("requirement") or spec["default_req"]),
            current_inc=cur_inc,
            liquid_cash=liquid_cash,
        )
        if entry:
            candidates.append(entry)

    for acr, spec in POINTS_BLOCKS.items():
        meta = global_map.get(acr)
        if not meta or pt_price <= 0:
            continue
        cur_inc = int((holdings_by_acr.get(acr) or {}).get("benefit_increment") or 0)
        entry = _evaluate_income_block(
            acronym=acr,
            meta=meta,
            payout_value=int(spec["points"]) * pt_price,
            payout_label=f"100 pts (${int(spec['points']) * pt_price:,})",
            freq_days=int(meta.get("frequency") or spec["default_freq"]),
            base_req=int(meta.get("requirement") or spec["default_req"]),
            current_inc=cur_inc,
            liquid_cash=liquid_cash,
        )
        if entry:
            candidates.append(entry)

    for acr, spec in ITEM_BLOCKS.items():
        meta = global_map.get(acr)
        if not meta:
            continue
        cat_item = catalog.get(int(spec["item_id"])) or {}
        mkt_val = int(cat_item.get("market_value") or 0)
        if mkt_val <= 0:
            continue
        cur_inc = int((holdings_by_acr.get(acr) or {}).get("benefit_increment") or 0)
        entry = _evaluate_income_block(
            acronym=acr,
            meta=meta,
            payout_value=mkt_val,
            payout_label=f"{spec['label']} (${mkt_val:,})",
            freq_days=int(meta.get("frequency") or spec["default_freq"]),
            base_req=int(meta.get("requirement") or spec["default_req"]),
            current_inc=cur_inc,
            liquid_cash=liquid_cash,
        )
        if entry:
            candidates.append(entry)

    tci_meta = global_map.get("TCI")
    if tci_meta and not owns_tci:
        tci_price = float(tci_meta.get("current_price") or 0.0)
        tci_req = int(tci_meta.get("requirement") or TCI_DEFAULT_REQ)
        tci_cost = int(round(tci_req * tci_price))
        if tci_cost > 0 and bank_bench["active_base_apr"] > 0:
            eff_principal = min(config.CITY_BANK_GOAL, max(0, city_bank))
            extra_annual = int(round(eff_principal * 0.10 * (bank_bench["active_base_apr"] / 100.0)))
            tci_roi = round((float(extra_annual) / float(tci_cost)) * 100.0, 2) if extra_annual > 0 else 0.0
            payback = round((float(tci_cost) / float(extra_annual)) * 365.0, 1) if extra_annual > 0 else None

            long_base = bank_bench["best_long_base_apr"] or bank_bench["active_base_apr"]
            extra_at_2b = int(round(config.CITY_BANK_GOAL * 0.10 * (long_base / 100.0)))
            apr_at_2b = round((float(extra_at_2b) / float(tci_cost)) * 100.0, 2) if tci_cost > 0 else 0.0

            candidates.append(
                {
                    "acronym": "TCI",
                    "name": str(tci_meta.get("name") or "Torn City Investments"),
                    "kind": "passive_bank",
                    "current_increment": 0,
                    "next_increment": 1,
                    "next_shares": tci_req,
                    "share_price": tci_price,
                    "next_block_cost": tci_cost,
                    "payout_value": extra_annual,
                    "payout_label": f"+10% Bank Mult (+${extra_annual:,}/yr now | {apr_at_2b:.2f}% APR @ $2B)",
                    "frequency_days": 365,
                    "annual_payout": extra_annual,
                    "roi_apr": tci_roi,
                    "roi_apr_at_2b": apr_at_2b,
                    "payback_days": payback,
                    "affordable": liquid_cash >= tci_cost,
                }
            )

    candidates.sort(key=lambda x: (-x["roi_apr"], x["next_block_cost"], x["acronym"]))
    top_stocks = candidates[:3]

    bank_eff = bank_bench["active_effective_apr"]
    bank_term = bank_bench["active_term"]
    top_stock = top_stocks[0] if top_stocks else None

    if bank_bench["bank_under_cap"] and bank_eff > 0:
        if top_stock and top_stock["roi_apr"] > bank_eff:
            top_recommendation = (
                f"{top_stock['acronym']}#{top_stock['next_increment']} ({top_stock['roi_apr']:.2f}% APR, "
                f"${top_stock['next_block_cost']:,}) beats City Bank {bank_term} ({bank_eff:.2f}%)"
            )
            winner = "stock"
        else:
            best_stock_str = (
                f" vs {top_stock['acronym']}#{top_stock['next_increment']} ({top_stock['roi_apr']:.2f}%)"
                if top_stock
                else ""
            )
            top_recommendation = f"City Bank ({bank_term} @ {bank_eff:.2f}% APR){best_stock_str} — Keep compounding to $2B"
            winner = "bank"
    elif top_stock:
        top_recommendation = (
            f"City Bank @ $2B Cap — Best Next Block: {top_stock['acronym']}#{top_stock['next_increment']} "
            f"({top_stock['roi_apr']:.2f}% APR, ${top_stock['next_block_cost']:,})"
        )
        winner = "stock"
    else:
        top_recommendation = f"City Bank ({bank_term} @ {bank_eff:.2f}% APR)" if bank_eff > 0 else "Insufficient market/bank data"
        winner = "bank"

    ok = bool(bank_eff > 0 or top_stocks)
    return {
        "ok": ok,
        "bank_under_cap": bank_bench["bank_under_cap"],
        "bank_merits": resolved_merits,
        "owns_tci": owns_tci,
        "city_bank_amount": city_bank,
        "liquid_cash": liquid_cash,
        "bank_benchmark": bank_bench,
        "top_stocks": top_stocks,
        "all_blocks": candidates,
        "winner": winner,
        "top_recommendation": top_recommendation,
    }
