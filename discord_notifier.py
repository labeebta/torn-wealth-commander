"""Discord Webhook notifier with color-coded embeds and per-alert anti-spam cooldowns."""

from __future__ import annotations

import sys
import time
from datetime import datetime, timezone
from typing import Any

import requests

import config
import liquidation_advisor
import torn_client
import yata_client

COLOR_URGENT = 0xE74C3C      # Red
COLOR_WARNING = 0xF39C12     # Orange/Amber
COLOR_PROFIT = 0x2ECC71      # Green
COLOR_INFO = 0x3498DB        # Blue
COLOR_GOLD = 0xF1C40F        # Gold


def _fmt_money(amount: int | float | None) -> str:
    if amount is None:
        return "N/A"
    return f"${int(amount):,}"


def _fmt_duration(seconds: int) -> str:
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


def _fmt_hour_12h_clock(hour: int) -> str:
    """Format an integer hour (0-23) cleanly as '11:00 PM' or '6:00 AM'."""
    h = int(hour) % 24
    suffix = "AM" if h < 12 else "PM"
    h12 = h % 12 or 12
    return f"{h12}:00 {suffix}"


def _fmt_curfew_suffix(flight: dict[str, Any]) -> str:
    """Format estimated return time and configurable sleep curfew warning suffix for flight displays."""
    est_time = flight.get("est_return_time")
    start_h = config.SLEEP_START_HOUR
    end_h = config.SLEEP_END_HOUR
    if start_h == end_h:
        return f" | Est. back ~{est_time}" if est_time else ""
    start_clock = _fmt_hour_12h_clock(start_h)
    window_label = f"{yata_client._format_hour_short_12h(start_h)}–{yata_client._format_hour_short_12h(end_h)}"
    if flight.get("misses_curfew"):
        warn = flight.get("curfew_warning") or (
            f"Won't reach Torn by {start_clock} (Est. back ~{est_time})"
            if est_time
            else f"Won't reach Torn by {start_clock}"
        )
        return f" | ⚠️ {warn}"
    if flight.get("in_sleep_window"):
        warn = flight.get("curfew_warning") or (
            f"Sleep hours ({window_label}) — Est. back ~{est_time}"
            if est_time
            else f"Sleep hours ({window_label})"
        )
        return f" | ⚠️ {warn}"
    if est_time:
        return f" | Est. back ~{est_time}"
    return ""


def _fmt_bar_warning_suffix(flight: dict[str, Any]) -> str:
    """Format an optional in-flight Energy/Nerve bar overcap warning suffix."""
    warn = flight.get("bar_warning")
    if warn:
        return f" | {warn}"
    return ""


def _fmt_flight_profit_summary(flight: dict[str, Any], bold: bool = False) -> str:
    """Format round-trip duration and profit summary (Museum Set Points or Direct Resale)."""
    parts: list[str] = []
    rt_mins = flight.get("roundtrip_minutes")
    if rt_mins is not None:
        parts.append(f"RT: {int(rt_mins)}m")
    if flight.get("est_unit_profit") is not None or flight.get("est_profit_per_trip") is not None:
        trip_p = flight.get("est_profit_per_trip")
        ppm = flight.get("est_profit_per_minute")
        val_label = (
            "Direct Resale Est."
            if str(flight.get("valuation_mode") or "") == "direct_resale"
            else "Museum Set Est."
        )
        trip_part = (
            f"{val_label}: **+{_fmt_money(trip_p)}/trip**"
            if (bold and trip_p is not None)
            else (f"{val_label}: +{_fmt_money(trip_p)}/trip" if trip_p is not None else val_label)
        )
        ppm_part = (
            f" (**{_fmt_money(ppm)}/min**)"
            if (bold and ppm is not None)
            else (f" ({_fmt_money(ppm)}/min)" if ppm is not None else "")
        )
        parts.append(f"{trip_part}{ppm_part}")
    return (" | " + " | ".join(parts)) if parts else ""


def _format_roi_embed_field(roi_report: dict[str, Any] | None) -> dict[str, Any] | None:
    """Build a compact Bank vs. Stock Benefit Block ROI Discord field."""
    if not isinstance(roi_report, dict) or not roi_report.get("ok"):
        return None
    bank_bench = roi_report.get("bank_benchmark") or {}
    lines: list[str] = [f"**Pick:** {roi_report.get('top_recommendation')}"]
    term = bank_bench.get("active_term", "2w")
    eff_apr = float(bank_bench.get("active_effective_apr") or 0.0)
    base_apr = float(bank_bench.get("active_base_apr") or 0.0)
    tci_tag = " + 10% TCI" if roi_report.get("owns_tci") else ""
    if eff_apr > 0:
        lines.append(
            f"**City Bank ({term}):** {eff_apr:.2f}% eff. APR (base {base_apr:.2f}%, "
            f"{roi_report.get('bank_merits', config.BANK_INTEREST_MERITS)} merits{tci_tag})"
        )
    for idx, blk in enumerate(roi_report.get("top_stocks") or [], start=1):
        aff_tag = " **[AFFORDABLE]**" if blk.get("affordable") else ""
        payback = f", {blk['payback_days']:.0f}d payback" if blk.get("payback_days") is not None else ""
        lines.append(
            f"{idx}. **{blk['acronym']}#{blk['next_increment']}**: **{blk['roi_apr']:.2f}% APR** "
            f"({_fmt_money(blk.get('next_block_cost'))}{payback}){aff_tag}"
        )
    return {
        "name": "Bank vs. Stock Benefit Block ROI",
        "value": "\n".join(lines)[:1024],
        "inline": False,
    }


def _build_abroad_buy_lines(
    dest: str | None,
    abroad_rec: dict[str, Any] | None,
    yata_data: dict[str, Any] | None,
    arbitrage_data: dict[str, Any] | None,
    buy_label: str = "Buy Now",
    include_age: bool = False,
    museum_unlocked: bool = True,
    has_bazaar: bool = True,
    market_items: dict[int, dict[str, Any]] | None = None,
    owned_counts: dict[int, int] | None = None,
    travel_capacity: int = config.TRAVEL_CAPACITY,
) -> list[str]:
    """Build in-stock recommendation + plain YATA out-of-stock note without redundant calls."""
    rec = abroad_rec
    if rec is None and isinstance(yata_data, dict) and yata_data.get("ok"):
        pt_price = arbitrage_data.get("point_price") if isinstance(arbitrage_data, dict) else None
        rec = yata_client.recommend_abroad_buy(
            dest,
            yata_data,
            owned_counts=owned_counts,
            points_market_price=pt_price,
            travel_capacity=travel_capacity,
            market_items=market_items,
            museum_unlocked=museum_unlocked,
            has_bazaar=has_bazaar,
        )

    lines: list[str] = []
    if isinstance(rec, dict) and rec.get("ok") and rec.get("has_yata_data"):
        in_stock = rec.get("in_stock") or []
        out_of_stock = rec.get("out_of_stock") or []
        if in_stock:
            top_buy = in_stock[0]
            is_direct = str(top_buy.get("valuation_mode") or rec.get("valuation_mode") or "") == "direct_resale"
            owned_part = (
                ""
                if is_direct
                else (f" | You own: **{top_buy['owned']}**" if top_buy.get("owned") is not None else "")
            )
            val_label = "Direct Resale Est." if is_direct else "Museum Set Est."
            museum_part = (
                f" | {val_label}: +{_fmt_money(top_buy.get('est_profit_per_trip'))}/trip"
                if top_buy.get("est_profit_per_trip") is not None
                else ""
            )
            eff_cap = int(rec.get("travel_capacity") or top_buy.get("travel_capacity") or travel_capacity)
            carry_cost = top_buy.get("cash_to_carry")
            if carry_cost is None and top_buy.get("cost") is not None:
                carry_cost = int(int(top_buy["cost"]) * eff_cap)
            carry_part = f" | Carry: {_fmt_money(carry_cost)}" if carry_cost is not None else ""
            age_secs = top_buy.get("age_seconds") if top_buy.get("age_seconds") is not None else rec.get("age_seconds")
            age_part = f" | YATA age: **{_fmt_duration(int(age_secs))}**" if (include_age and age_secs is not None) else ""
            lines.append(
                f"**{buy_label}:** **{top_buy['name']}** — Stock: **{top_buy['quantity']:,}** "
                f"@ {_fmt_money(top_buy.get('cost'))}{carry_part}{owned_part}{museum_part}{age_part}"
            )
        if out_of_stock:
            item_noun = "items" if str(rec.get("valuation_mode") or "") == "direct_resale" else "Museum items"
            if rec.get("all_out_of_stock"):
                lines.append(f"All {item_noun} out of stock on YATA")
            else:
                oos_names = ", ".join(str(it["name"]) for it in out_of_stock)
                lines.append(f"Out of stock on YATA: {oos_names}")
    return lines


class DiscordNotifier:
    """Sends Discord Webhook embeds with per-alert cooldowns and urgent user pings."""

    def __init__(
        self,
        webhook_url: str = config.DISCORD_WEBHOOK_URL,
        user_id: str = config.DISCORD_USER_ID,
        cooldowns: dict[str, int] | None = None,
        enabled: bool = True,
        session: requests.Session | None = None,
        channel_webhooks: dict[str, str] | None = None,
    ) -> None:
        self.webhook_url = str(webhook_url or "").strip()
        self.user_id = str(user_id or "").strip()
        self.cooldowns = cooldowns if cooldowns is not None else dict(config.ALERT_COOLDOWNS)
        self.enabled = enabled
        self.session = session or requests.Session()
        if channel_webhooks is not None:
            self.channel_webhooks: dict[str, str] = {
                str(k).strip().lower(): str(v or "").strip() for k, v in channel_webhooks.items()
            }
        elif self.webhook_url == config.DISCORD_WEBHOOK_URL:
            self.channel_webhooks = {
                "urgent": config.DISCORD_WEBHOOK_URGENT,
                "travel": config.DISCORD_WEBHOOK_TRAVEL,
                "finance": config.DISCORD_WEBHOOK_FINANCE,
                "combat": config.DISCORD_WEBHOOK_COMBAT,
                "status": config.DISCORD_WEBHOOK_STATUS,
            }
        else:
            self.channel_webhooks = {}
        self._last_sent: dict[str, float] = {}
        self._hosp_milestones_sent: dict[int, set[str]] = {}
        self._bank_milestones_sent: dict[int, set[str]] = {}
        self._rw_milestones_sent: dict[str, set[str]] = {}
        self._drug_ready_notified: bool = False
        self._last_excess_blood_state: dict[str, Any] | None = None
        self._last_excess_blood_alert_ts: float | None = None

    def resolve_webhook_url(self, channel: str = "status") -> str:
        """Resolve webhook URL for a logical channel with safe fallback."""
        ch = str(channel or "status").strip().lower()
        if ch in ("default", "general"):
            if self.webhook_url:
                return self.webhook_url
            for fallback_ch in ("status", "urgent", "travel", "finance", "combat"):
                url = self.channel_webhooks.get(fallback_ch)
                if url:
                    return url
            return ""
        if ch == "combat":
            return (
                self.channel_webhooks.get("combat")
                or self.channel_webhooks.get("urgent")
                or self.webhook_url
            )
        return self.channel_webhooks.get(ch) or self.webhook_url

    def get_channel_routing_summary(self) -> dict[str, str]:
        """Return safe non-secret routing labels ('dedicated', 'fallback:urgent', 'default', 'unconfigured')."""
        summary: dict[str, str] = {}
        for ch in ("urgent", "travel", "finance", "combat", "status"):
            if self.channel_webhooks.get(ch):
                summary[ch] = "dedicated"
            elif ch == "combat" and self.channel_webhooks.get("urgent"):
                summary[ch] = "fallback:urgent"
            elif self.webhook_url:
                summary[ch] = "default"
            else:
                summary[ch] = "unconfigured"
        return summary

    def can_send(self, alert_key: str, cooldown_seconds: int | None = None) -> bool:
        """Check whether an alert is outside its anti-spam cooldown window."""
        cd = self.cooldowns.get(alert_key, 300) if cooldown_seconds is None else cooldown_seconds
        last = self._last_sent.get(alert_key)
        if last is None:
            return True
        return (time.monotonic() - last) >= cd

    def send_embed(
        self,
        alert_key: str,
        title: str,
        description: str,
        color: int,
        fields: list[dict[str, Any]] | None = None,
        urgent: bool = False,
        bypass_cooldown: bool = False,
        cooldown_seconds: int | None = None,
        channel: str = "status",
    ) -> bool:
        """Post a Discord webhook embed to the resolved channel if enabled and outside cooldown."""
        target_url = self.resolve_webhook_url(channel)
        if not self.enabled:
            return False
        if not target_url:
            print(
                f"[DISCORD] Webhook unconfigured for channel '{channel}' (alert '{alert_key}'); skipping delivery.",
                file=sys.stderr,
                flush=True,
            )
            return False
        if not bypass_cooldown and not self.can_send(alert_key, cooldown_seconds=cooldown_seconds):
            return False

        embed: dict[str, Any] = {
            "title": title,
            "description": description,
            "color": color,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "footer": {"text": "Torn $2B Wealth Commander"},
        }
        if fields:
            embed["fields"] = fields

        payload: dict[str, Any] = {
            "username": "Torn $2B Wealth Commander",
            "embeds": [embed],
        }
        clean_uid = str(self.user_id or "").strip()
        if urgent and clean_uid:
            payload["content"] = f"<@{clean_uid}>"
            payload["allowed_mentions"] = {"users": [clean_uid]}

        try:
            resp = self.session.post(target_url, json=payload, timeout=10)
        except requests.RequestException as exc:
            print(
                f"[DISCORD] Webhook request failed for channel '{channel}' (alert '{alert_key}'): {exc}",
                file=sys.stderr,
                flush=True,
            )
            return False

        if resp.status_code in (200, 204):
            self._last_sent[alert_key] = time.monotonic()
            return True
        raw_body = getattr(resp, "text", None)
        body_snippet = raw_body.strip().replace("\n", " ")[:300] if isinstance(raw_body, str) else ""
        print(
            f"[DISCORD] Webhook HTTP {resp.status_code} for channel '{channel}' (alert '{alert_key}'): "
            f"{body_snippet or '<empty body>'}",
            file=sys.stderr,
            flush=True,
        )
        return False

    def send_startup_test(
        self,
        profile: dict[str, Any] | None = None,
        yata_data: dict[str, Any] | None = None,
        arbitrage_data: dict[str, Any] | None = None,
        avg_rpm: float | None = None,
        channel: str = "default",
        is_dry_run: bool = False,
    ) -> bool:
        """Send a startup verification embed showing initial connection and $2B Bank status."""
        fields: list[dict[str, Any]] = []
        if profile:
            acct = profile.get("profile") or {}
            bank = (profile.get("money") or {}).get("city_bank") or {}
            bank_amt = int(bank.get("amount") or 0)
            pct = (bank_amt / config.CITY_BANK_GOAL) * 100.0
            fields.append(
                {
                    "name": "Account",
                    "value": f"{acct.get('name', 'Unknown')} (Lv {acct.get('level', '?')})",
                    "inline": True,
                }
            )
            fields.append(
                {
                    "name": "Phase 1: City Bank ($2B Goal)",
                    "value": f"{_fmt_money(bank_amt)} ({pct:.2f}%)",
                    "inline": True,
                }
            )
            fields.append(
                {
                    "name": "Wallet",
                    "value": _fmt_money((profile.get("money") or {}).get("wallet")),
                    "inline": True,
                }
            )
            oc = profile.get("organized_crime") or {}
            if torn_client.is_oc_countdown_active(oc):
                eta_str = _fmt_duration(oc["time_left"]) if oc.get("time_left") is not None else "Ready"
                oc_val = f"{oc.get('name')} ({oc.get('status')}) — {eta_str}"
            elif oc.get("is_recruiting") or str(oc.get("status") or "").strip().lower() == "recruiting":
                oc_val = f"{oc.get('name') or 'Organized Crime'} ({oc.get('status') or 'Recruiting'}) — Waiting for slots"
            else:
                oc_val = "None active"
            fields.append({"name": "Organized Crime", "value": oc_val, "inline": True})

        if arbitrage_data:
            pt_price = arbitrage_data.get("point_price")
            plushie = (arbitrage_data.get("sets") or {}).get("plushie_set") or {}
            flower = (arbitrage_data.get("sets") or {}).get("flower_set") or {}
            fields.append(
                {
                    "name": "Points Market (0% fee)",
                    "value": f"{_fmt_money(pt_price)} / pt",
                    "inline": True,
                }
            )
            museum_unlocked = bool(((profile or {}).get("unlocks") or {}).get("museum_unlocked", True))
            if museum_unlocked:
                fields.append(
                    {
                        "name": "Museum Net Profit (10 pts)",
                        "value": (
                            f"Plushies: {_fmt_money(plushie.get('net_profit'))}\n"
                            f"Flowers: {_fmt_money(flower.get('net_profit'))}"
                        ),
                        "inline": True,
                    }
                )
        if yata_data:
            fresh_cnt = len(yata_data.get("fresh_countries") or {})
            stale_cnt = len(yata_data.get("stale_countries") or [])
            fields.append(
                {
                    "name": "YATA Overseas Feed",
                    "value": f"{fresh_cnt} fresh / {stale_cnt} stale (>15m) filtered",
                    "inline": True,
                }
            )

        rate_text = (
            f"Cap {config.TORN_MAX_REQ_PER_MIN}/min | Avg {avg_rpm:.2f} req/min"
            if avg_rpm is not None
            else f"Cap {config.TORN_MAX_REQ_PER_MIN}/min"
        )
        fields.append({"name": "API Cadence", "value": rate_text, "inline": True})
        fields.append({"name": "Racing Module", "value": f"ENABLE_RACING = {config.ENABLE_RACING}", "inline": True})

        title = (
            "Wealth Commander Online — Dry-Run Verified"
            if is_dry_run
            else "Wealth Commander Online — Live Worker Started"
        )
        return self.send_embed(
            alert_key="startup_test",
            title=title,
            description=(
                "Torn API v2, OC Monitor, YATA travel export, Museum arbitrage, and Discord alerts "
                "are active. Objective: **$2,000,000,000 City Bank** -> **Upgraded PI**."
            ),
            color=COLOR_INFO,
            fields=fields,
            urgent=False,
            bypass_cooldown=True,
            channel=channel,
        )

    def send_bazaar_reprice_alert(self, bazaar_report: dict[str, Any]) -> bool:
        """Send one consolidated standard embed listing bazaar items needing LOWER/RAISE."""
        if not bazaar_report.get("ok"):
            return False
        flagged = bazaar_report.get("flagged") or []
        if not flagged:
            return False

        lines: list[str] = []
        omitted = 0
        for item in flagged:
            line = (
                f"- **{item['action']}** `{item['name']}` (x{item['quantity']:,}): "
                f"Bazaar **{_fmt_money(item['current_price'])}** | "
                f"Mkt **{_fmt_money(item['lowest_market_price'])}** -> "
                f"Rec **{_fmt_money(item['recommended_price'])}**"
            )
            candidate = "\n".join(lines + [line])
            if len(candidate) > 3700:
                omitted += 1
                continue
            lines.append(line)

        if omitted > 0:
            lines.append(f"... and **{omitted}** more item(s) needing adjustment.")

        return self.send_embed(
            alert_key="bazaar_reprice",
            title=f"Bazaar Price Monitor — {len(flagged)} Item(s) Need Repricing (-2% Target)",
            description="\n".join(lines),
            color=COLOR_INFO,
            fields=[
                {"name": "Flagged", "value": str(len(flagged)), "inline": True},
                {
                    "name": "LOWER / RAISE",
                    "value": f"{bazaar_report.get('lower_count', 0)} / {bazaar_report.get('raise_count', 0)}",
                    "inline": True,
                },
                {
                    "name": "Total Listings",
                    "value": str(bazaar_report.get("total_listings", 0)),
                    "inline": True,
                },
            ],
            urgent=False,
            channel="finance",
        )

    def send_smart_flight_alert(self, flight_rec: dict[str, Any]) -> bool:
        """Send stock-aware flight recommendation highlighting #1 pick and runner-ups."""
        if not flight_rec.get("ok"):
            return False
        top_pick = flight_rec.get("top_pick")
        if not top_pick:
            return False

        owned_top = top_pick.get("owned")
        owned_label = f"You own: **{owned_top}**" if owned_top is not None else "Inventory unavailable"
        top_profit_str = _fmt_flight_profit_summary(top_pick, bold=True)
        top_curfew = _fmt_curfew_suffix(top_pick)
        top_bar_warn = _fmt_bar_warning_suffix(top_pick)
        cap = int(flight_rec.get("travel_capacity") or top_pick.get("travel_capacity") or config.TRAVEL_CAPACITY)
        top_carry = (
            top_pick.get("cash_to_carry")
            if top_pick.get("cash_to_carry") is not None
            else int(int(top_pick.get("cost") or 0) * cap)
        )
        is_direct = str(flight_rec.get("valuation_mode") or "") == "direct_resale"
        mode_label = flight_rec.get("mode_label") or (
            "Direct Resale Mode — Museum Locked" if is_direct else "Museum Set Mode"
        )
        fee_note = (
            " *(0% Bazaar)*"
            if (is_direct and flight_rec.get("has_bazaar", True))
            else (" *(-5% Item Market fee)*" if is_direct else "")
        )
        owned_str_top = "" if is_direct else f" ({owned_label})"
        lines = [
            f"*{mode_label}{fee_note}*",
            f"**#1 Recommended Flight: {top_pick['country_name']}**",
            (
                f"-> **{top_pick['name']}**{owned_str_top}{top_profit_str} | "
                f"Stock: **{top_pick['quantity']:,}** @ {_fmt_money(top_pick['cost'])} | "
                f"Carry: {_fmt_money(top_carry)} "
                f"({_fmt_duration(top_pick['age_seconds'])} ago){top_curfew}{top_bar_warn}"
            ),
        ]

        runner_ups = flight_rec.get("runner_ups") or []
        if runner_ups:
            lines.append("")
            lines.append("**Runner-Up Destinations:**")
            for idx, ru in enumerate(runner_ups, start=2):
                ru_owned = f"You own: **{ru['owned']}**" if ru.get("owned") is not None else "Owned: N/A"
                ru_owned_str = "" if is_direct else f" ({ru_owned})"
                ru_profit_str = _fmt_flight_profit_summary(ru, bold=False)
                ru_curfew = _fmt_curfew_suffix(ru)
                ru_bar_warn = _fmt_bar_warning_suffix(ru)
                ru_carry = (
                    ru.get("cash_to_carry")
                    if ru.get("cash_to_carry") is not None
                    else int(int(ru.get("cost") or 0) * cap)
                )
                lines.append(
                    f"{idx}. **{ru['country_name']}** — {ru['name']}{ru_owned_str}{ru_profit_str} | "
                    f"Stock: **{ru['quantity']:,}** @ {_fmt_money(ru['cost'])} | "
                    f"Carry: {_fmt_money(ru_carry)} "
                    f"({_fmt_duration(ru['age_seconds'])} ago){ru_curfew}{ru_bar_warn}"
                )

        skipped_cnt = len(flight_rec.get("skipped_surplus") or [])
        fields: list[dict[str, Any]] = []
        rw_banner = flight_rec.get("rw_banner")
        if not rw_banner and (flight_rec.get("rw_is_upcoming") or flight_rec.get("rw_is_active")):
            rw_banner = yata_client.format_ranked_war_banner(
                rw_opponent_name=flight_rec.get("rw_opponent_name"),
                rw_start_ts=flight_rec.get("rw_start_ts"),
                rw_time_left_seconds=flight_rec.get("rw_time_left_seconds"),
                rw_is_upcoming=bool(flight_rec.get("rw_is_upcoming")),
                rw_is_active=bool(flight_rec.get("rw_is_active")),
            )
        if rw_banner:
            fields.append(
                {
                    "name": "⚔️ Ranked War",
                    "value": str(rw_banner),
                    "inline": False,
                }
            )
        if skipped_cnt > 0:
            fields.append(
                {
                    "name": "Surplus Filtered",
                    "value": f"Skipped {skipped_cnt} destination item(s) with >= {flight_rec.get('surplus_cap', 50)} owned",
                    "inline": False,
                }
            )
        if flight_rec.get("suppression_reason"):
            fields.append(
                {
                    "name": "Flight Conflict Filter",
                    "value": str(flight_rec["suppression_reason"]),
                    "inline": False,
                }
            )
        elif flight_rec.get("rw_long_haul_suppressed"):
            fields.append(
                {
                    "name": "Ranked War No-Fly Active",
                    "value": "Long-haul destinations (CN/UAE/ZA/AR/CH/JP) suppressed during Ranked War window.",
                    "inline": False,
                }
            )
        return self.send_embed(
            alert_key="overseas_stock",
            title=f"Smart Flight Pick: Fly to {top_pick['country_name']} ({top_pick['name']})",
            description="\n".join(lines),
            color=COLOR_WARNING,
            fields=fields or None,
            urgent=False,
            channel="travel",
        )

    def send_display_case_alert(self, display_report: dict[str, Any]) -> bool:
        """Send one daily standard embed listing inventory items missing from Display Case."""
        if not display_report.get("ok"):
            return False
        missing_items = display_report.get("missing_items") or []
        if not missing_items:
            return False

        by_cat: dict[str, list[dict[str, Any]]] = {}
        for item in missing_items:
            cat = str(item.get("category") or "Other")
            by_cat.setdefault(cat, []).append(item)

        lines: list[str] = []
        displayed_items = 0
        for cat in sorted(by_cat.keys()):
            cat_items = by_cat[cat]
            names_part = ", ".join(
                f"{it['name']} (x{it['amount']})" if it["amount"] > 1 else it["name"]
                for it in cat_items
            )
            line = f"**{cat}**: {names_part}"
            candidate = "\n".join(lines + [line])
            if len(candidate) > 3500:
                break
            lines.append(line)
            displayed_items += len(cat_items)

        remaining = len(missing_items) - displayed_items
        if remaining > 0:
            lines.append(f"... + **{remaining}** more item(s) not shown.")

        return self.send_embed(
            alert_key="display_case_collector",
            title=f"Daily Display Case Check — {len(missing_items)} Owned Item(s) Missing",
            description="\n".join(lines),
            color=COLOR_INFO,
            fields=[
                {"name": "Missing from Display", "value": str(len(missing_items)), "inline": True},
                {
                    "name": "Currently Displayed",
                    "value": str(display_report.get("total_display_unique", 0)),
                    "inline": True,
                },
                {
                    "name": "Owned Unique Items",
                    "value": str(display_report.get("total_inventory_unique", 0)),
                    "inline": True,
                },
            ],
            urgent=False,
            channel="finance",
        )

    @staticmethod
    def _format_blood_bag_price_parts(row: dict[str, Any]) -> tuple[str, str, str]:
        """Return formatted (Mkt, Rec -2%, Total) strings for any blood bag row."""
        unit_mkt = int(
            row.get("lowest_market_price")
            or row.get("reference_market_price")
            or row.get("unit_value")
            or 0
        )
        rec_price = int(
            row.get("recommended_price")
            or (
                max(1, int(unit_mkt * (1.0 - config.BAZAAR_UNDERCUT_PERCENT)))
                if unit_mkt > 0
                else 0
            )
        )
        qty = int(
            row.get("recommended_qty")
            if row.get("recommended_qty") is not None
            else (row.get("sellable_qty") or 0)
        )
        line_total = int(
            row.get("line_total")
            if row.get("line_total") is not None
            else (qty * rec_price if rec_price > 0 else int(row.get("total_value") or 0))
        )
        mkt_str = _fmt_money(unit_mkt) if unit_mkt > 0 else "N/A"
        rec_str = _fmt_money(rec_price) if rec_price > 0 else "N/A"
        total_str = _fmt_money(line_total) if line_total > 0 else "N/A"
        return mkt_str, rec_str, total_str

    def send_liquidation_alert(self, liquidation_report: dict[str, Any]) -> bool:
        """Send one consolidated standard embed highlighting today's mug-safe Bazaar batch at -2%."""
        if not liquidation_report.get("ok"):
            return False

        batch_items = liquidation_report.get("batch_items") or []
        candidate_count = int(liquidation_report.get("candidate_count") or 0)
        if not batch_items and candidate_count <= 0:
            return False

        if batch_items:
            batch_mode = str(liquidation_report.get("batch_mode") or "standard")
            mode_banner = str(
                liquidation_report.get("mode_banner")
                or (
                    "High-Value Solo Listing (> $2M — List 1 at a time & stay mug-safe)"
                    if batch_mode == "solo"
                    else "Daily Safe Bazaar Batch (< $2M Cap)"
                )
            )
            batch_total = int(liquidation_report.get("batch_total") or 0)
            backlog_stacks = int(liquidation_report.get("backlog_stacks") or 0)
            backlog_units = int(liquidation_report.get("backlog_units") or 0)
            backlog_value = int(liquidation_report.get("backlog_value") or 0)
            total_cash = int(liquidation_report.get("total_unlockable_cash") or 0)

            lines: list[str] = [
                f"**{mode_banner}**",
                "",
            ]
            shown = 0
            shown_blood_ids: set[int] = set()
            for item in batch_items:
                is_blood = bool(item.get("is_blood_bag"))
                tag = "BLOOD" if is_blood else ("CAR" if item.get("is_car") else str(item.get("category") or "Item"))
                if is_blood:
                    reserve_note = f" *(kept {int(item.get('reserve_kept') or 0)} reserve)*"
                else:
                    reserve_note = "" if item.get("in_display", True) else " *(kept 1 for Display)*"
                lowest_mkt = item.get("lowest_market_price")
                mkt_str = (
                    _fmt_money(lowest_mkt)
                    if lowest_mkt
                    else f"{_fmt_money(item.get('reference_market_price'))} (catalog est.)"
                )
                line = (
                    f"- **[{tag}] `{item['name']}`** — List **{int(item['recommended_qty']):,} of "
                    f"{int(item['sellable_qty']):,} excess**{reserve_note}\n"
                    f"  Mkt: {mkt_str} -> **Rec (-2%): {_fmt_money(item.get('recommended_price'))}** | "
                    f"Total: **{_fmt_money(item.get('line_total'))}**"
                )
                if len("\n".join(lines + [line])) > 3450:
                    break
                lines.append(line)
                shown += 1
                if is_blood and item.get("item_id") is not None:
                    shown_blood_ids.add(int(item["item_id"]))

            if shown < len(batch_items):
                lines.append(f"... + **{len(batch_items) - shown}** more batch item(s) not shown.")

            extra_blood = [
                b
                for b in (liquidation_report.get("blood_bags") or [])
                if b.get("item_id") is not None and int(b["item_id"]) not in shown_blood_ids
            ]
            if extra_blood and len("\n".join(lines + ["", "**Excess Filled Blood Bags:**"])) <= 3450:
                lines.append("")
                lines.append("**Excess Filled Blood Bags:**")
                for b in extra_blood:
                    mkt_str, rec_str, total_str = self._format_blood_bag_price_parts(b)
                    b_line = (
                        f"- `{b['name']}` — Sell **x{int(b['sellable_qty']):,}** "
                        f"*(kept {int(b.get('reserve_kept') or 0)} reserve)*\n"
                        f"  Mkt: {mkt_str} -> **Rec (-2%): {rec_str}** | Total: **{total_str}**"
                    )
                    if len("\n".join(lines + [b_line])) > 3450:
                        break
                    lines.append(b_line)

            lines.append("")
            lines.append(f"**Batch Total:** {_fmt_money(batch_total)}")
            if backlog_stacks > 0:
                lines.append(
                    f"**Remaining Excess Backlog:** {backlog_stacks:,} stack(s) "
                    f"({backlog_units:,} unit(s), ~{_fmt_money(backlog_value)}) queued for future days"
                )
            else:
                lines.append("**Remaining Excess Backlog:** None (all excess items fit in today's batch!)")

            mode_label = "Solo (> $2M)" if batch_mode == "solo" else "Standard (< $2M)"
            backlog_field = (
                f"{backlog_stacks:,} stacks (~{_fmt_money(backlog_value)})" if backlog_stacks > 0 else "None"
            )
            return self.send_embed(
                alert_key="liquidation_advisor",
                title=f"Daily Liquidation Advisor — {_fmt_money(batch_total)} Today's Safe Batch",
                description="\n".join(lines),
                color=COLOR_PROFIT,
                fields=[
                    {"name": "Mode", "value": mode_label, "inline": True},
                    {"name": "Batch Total", "value": _fmt_money(batch_total), "inline": True},
                    {"name": "Remaining Backlog", "value": backlog_field, "inline": True},
                    {"name": "Total Unlockable", "value": _fmt_money(total_cash), "inline": True},
                ],
                urgent=False,
                channel="finance",
            )

        cars = liquidation_report.get("cars") or []
        blood_bags_legacy = liquidation_report.get("blood_bags") or []
        high_val = liquidation_report.get("high_value_items") or []
        total_cash = liquidation_report.get("total_unlockable_cash", 0)

        lines = [
            f"Estimated Unlockable Cash toward **$2B Bank**: **{_fmt_money(total_cash)}**",
        ]
        shown = 0

        if cars:
            lines.append("")
            lines.append("**Cars to Sell in Bazaar:**")
            for c in cars:
                reserve_note = "" if c["in_display"] else " *(kept 1 for Display)*"
                line = f"- `{c['name']}` (x{c['sellable_qty']:,}): **{_fmt_money(c['total_value'])}**{reserve_note}"
                if len("\n".join(lines + [line])) > 3450:
                    break
                lines.append(line)
                shown += 1

        if blood_bags_legacy:
            header = "**Excess Filled Blood Bags:**"
            if len("\n".join(lines + ["", header])) <= 3450:
                lines.append("")
                lines.append(header)
                for b in blood_bags_legacy:
                    mkt_str, rec_str, total_str = self._format_blood_bag_price_parts(b)
                    line = (
                        f"- `{b['name']}` — Sell **x{int(b['sellable_qty']):,}** "
                        f"*(kept {int(b.get('reserve_kept') or 0)} reserve)*\n"
                        f"  Mkt: {mkt_str} -> **Rec (-2%): {rec_str}** | Total: **{total_str}**"
                    )
                    if len("\n".join(lines + [line])) > 3500:
                        break
                    lines.append(line)
                    shown += 1

        if high_val:
            header = "**High-Value Unused Items to Sell:**"
            if len("\n".join(lines + ["", header])) <= 3450:
                lines.append("")
                lines.append(header)
                for h in high_val:
                    reserve_note = "" if h["in_display"] else " *(kept 1 for Display)*"
                    line = (
                        f"- [{h['category']}] `{h['name']}` (x{h['sellable_qty']:,}): "
                        f"**{_fmt_money(h['total_value'])}**{reserve_note}"
                    )
                    if len("\n".join(lines + [line])) > 3500:
                        break
                    lines.append(line)
                    shown += 1

        remaining = candidate_count - shown
        if remaining > 0:
            lines.append(f"... + **{remaining}** more item(s) not shown.")

        return self.send_embed(
            alert_key="liquidation_advisor",
            title=f"Daily Liquidation Advisor — {_fmt_money(total_cash)} Unlockable Cash",
            description="\n".join(lines),
            color=COLOR_PROFIT,
            fields=[
                {"name": "Cars Value", "value": _fmt_money(liquidation_report.get("cars_value")), "inline": True},
                {
                    "name": "High-Value Items",
                    "value": _fmt_money(liquidation_report.get("high_value_total")),
                    "inline": True,
                },
                {
                    "name": "Sellable Stacks",
                    "value": str(candidate_count),
                    "inline": True,
                },
            ],
            urgent=False,
            channel="finance",
        )

    def send_museum_sets_ready_alert(self, ready_sets: dict[str, Any]) -> bool:
        """Send a 12h-cooldown standard embed when >=1 complete Plushie or Flower set is ready."""
        if not ready_sets.get("has_ready_sets"):
            return False

        p_sets = int(ready_sets.get("complete_plushie_sets") or 0)
        f_sets = int(ready_sets.get("complete_flower_sets") or 0)
        total_pts = int(ready_sets.get("total_points") or 0)
        pts_val = ready_sets.get("points_market_value")
        mday_val = ready_sets.get("museum_day_value")

        desc_lines = [
            "You have complete Museum sets in your inventory ready to convert for **0%-fee Points**:",
            f"- **Plushie Sets (13 items):** {p_sets}",
            f"- **Exotic Flower Sets (11 items):** {f_sets}",
        ]
        if mday_val is not None:
            desc_lines.append(
                f"- **Museum Day Value (11 pts/set):** **{_fmt_money(mday_val)}**"
            )

        fields = [
            {"name": "Total Points", "value": f"{total_pts:,} pts", "inline": True},
            {"name": "Points Market Value (0% fee)", "value": _fmt_money(pts_val), "inline": True},
        ]

        return self.send_embed(
            alert_key="museum_sets_ready",
            title=f"Museum Sets Ready to Convert ({p_sets + f_sets} set(s) = {total_pts} Points)",
            description="\n".join(desc_lines),
            color=COLOR_PROFIT,
            fields=fields,
            urgent=False,
            channel="travel",
        )

    def send_stock_dividend_ready_alert(self, stocks_summary: dict[str, Any]) -> bool:
        """Send a 6h-cooldown standard embed whenever one or more Stock Benefit Blocks are ready."""
        if not stocks_summary or not stocks_summary.get("ok"):
            return False
        ready = [
            item
            for item in (stocks_summary.get("ready_dividends") or [])
            if not item.get("benefit_passive")
        ]
        if not ready:
            return False

        lines: list[str] = ["The following **Stock Benefit Block** dividend(s) are ready to collect:"]
        for item in ready:
            ticker = str(item.get("acronym") or f"S{item.get('stock_id', '?')}")
            name = str(item.get("name") or ticker)
            benefit = str(item.get("benefit_description") or "Benefit Block payout ready")
            shares = int(item.get("shares") or 0)
            val = _fmt_money(item.get("total_value"))
            lines.append(f"- **[{ticker}] {name}** — **{benefit}** ({shares:,} shares | Value: {val})")

        return self.send_embed(
            alert_key="stock_dividend_ready",
            title="Stock Dividend Ready to Collect!",
            description="\n".join(lines),
            color=COLOR_GOLD,
            fields=[
                {"name": "Ready Blocks", "value": str(len(ready)), "inline": True},
                {"name": "Portfolio Value", "value": _fmt_money(stocks_summary.get("total_value")), "inline": True},
            ],
            urgent=False,
            channel="finance",
        )

    def send_excess_blood_bags_alert(
        self,
        report: dict[str, Any],
        trigger_reason: str = "",
    ) -> bool:
        """Send a deduplicated Finance embed for excess filled blood bags ready to sell."""
        if not isinstance(report, dict) or not report.get("has_excess"):
            return False
        sellable = report.get("sellable_bags") or []
        if not sellable:
            return False

        total_qty = int(report.get("total_sellable_qty") or 0)
        total_val = int(report.get("total_estimated_value") or 0)
        user_btype = str(report.get("user_blood_type") or "")
        std_res = int(report.get("blood_bag_reserve") or 0)
        irr_res = int(report.get("irradiated_reserve") or 0)

        if user_btype:
            mode_label = f"Blood Type: {user_btype}"
            header = (
                f"**Blood Type (`{user_btype}`):** Keeping **{std_res:,}** own-type and "
                f"**{irr_res:,}** Irradiated; sell excess below:"
            )
        else:
            mode_label = "Combined Reserve Fallback"
            header = (
                f"**Combined Standard Fallback:** Keeping **{std_res:,}** standard and "
                f"**{irr_res:,}** Irradiated (`USER_BLOOD_TYPE` unset); sell excess below:"
            )

        lines: list[str] = [header, ""]
        computed_rec_total = 0
        for row in sellable:
            mkt_str, rec_str, total_str = self._format_blood_bag_price_parts(row)
            sell_qty = int(row.get("sellable_qty") or 0)
            unit_mkt = int(row.get("lowest_market_price") or row.get("reference_market_price") or row.get("unit_value") or 0)
            rec_unit = int(
                row.get("recommended_price")
                or (max(1, int(unit_mkt * (1.0 - config.BAZAAR_UNDERCUT_PERCENT))) if unit_mkt > 0 else 0)
            )
            computed_rec_total += int(row.get("recommended_total") or (sell_qty * rec_unit))
            lines.append(
                f"- `{row['name']}` — Sell **x{sell_qty:,}** "
                f"*(kept {int(row.get('reserve_kept') or 0)} reserve | owned {int(row.get('owned_qty') or 0)})*\n"
                f"  Mkt: {mkt_str} -> **Rec (-2%): {rec_str}** | Total: **{total_str}**"
            )

        display_total = computed_rec_total or int(report.get("total_recommended_value") or 0) or total_val
        if trigger_reason:
            lines.append("")
            lines.append(f"*Trigger:* `{trigger_reason}`")

        return self.send_embed(
            alert_key="excess_blood_bags",
            title=f"Excess Filled Blood Bags Ready to Sell ({total_qty:,} bag{'s' if total_qty != 1 else ''})",
            description="\n".join(lines),
            color=COLOR_PROFIT,
            fields=[
                {"name": "Sellable Bags", "value": f"{total_qty:,}", "inline": True},
                {"name": "Est. Bazaar Value (-2%)", "value": _fmt_money(display_total) if display_total > 0 else "N/A", "inline": True},
                {"name": "Reserve Mode", "value": mode_label, "inline": True},
            ],
            urgent=False,
            bypass_cooldown=True,
            channel="finance",
        )

    def send_weekly_wealth_report(
        self,
        report: dict[str, Any],
        roi_report: dict[str, Any] | None = None,
    ) -> bool:
        """Send weekly City Bank progress, velocity, and $2B ETA embed."""
        if not report.get("ok"):
            return False

        bank_amt = int(report.get("city_bank") or 0)
        pct = report.get("progress_pct", 0.0)
        bank_gain = report.get("weekly_bank_gain")
        cash_gain = report.get("weekly_cash_gain")
        velocity = report.get("avg_weekly_velocity")
        eta_date = report.get("eta_date") or "Collecting baseline — first ETA next week"

        bank_gain_str = f"{'+' if bank_gain >= 0 else ''}{_fmt_money(bank_gain)}" if bank_gain is not None else "Baseline"
        cash_gain_str = f"{'+' if cash_gain >= 0 else ''}{_fmt_money(cash_gain)}" if cash_gain is not None else "Baseline"
        vel_str = f"{_fmt_money(velocity)} / week" if velocity is not None else "Baseline"
        faction_vault = int(report.get("faction_vault") or 0)
        stocks_amt = int(report.get("stocks_value") or 0)
        wallet_amt = int(report.get("wallet") or 0)

        fields: list[dict[str, Any]] = [
            {"name": "Weekly Velocity", "value": vel_str, "inline": True},
            {"name": "Estimated $2B Completion", "value": str(eta_date), "inline": True},
            {"name": "Remaining to $2B", "value": _fmt_money(report.get("remaining_to_2b")), "inline": True},
        ]
        roi_field = _format_roi_embed_field(roi_report)
        if roi_field:
            fields.append(roi_field)

        return self.send_embed(
            alert_key="weekly_wealth_report",
            title=f"Weekly Wealth & $2B ETA Report ({pct:.2f}% Complete)",
            description=(
                f"**City Bank Progress:** {_fmt_money(bank_amt)} / {_fmt_money(report.get('city_bank_goal'))} "
                f"({pct:.2f}% | Weekly Bank Delta: **{bank_gain_str}**)\n"
                f"**Faction Vault:** {_fmt_money(faction_vault)} | **Stocks:** {_fmt_money(stocks_amt)} | "
                f"**Wallet:** {_fmt_money(wallet_amt)}\n"
                f"**Total Liquid Cash:** {_fmt_money(report.get('total_tracked_cash'))} "
                f"(Weekly Cash Delta: **{cash_gain_str}**)"
            ),
            color=COLOR_GOLD,
            fields=fields,
            urgent=False,
            channel="finance",
        )

    def evaluate_and_notify(
        self,
        profile: dict[str, Any],
        arbitrage_data: dict[str, Any],
        yata_data: dict[str, Any],
        bag_state: dict[str, Any] | None = None,
        bazaar_report: dict[str, Any] | None = None,
        flight_recommendation: dict[str, Any] | None = None,
        display_report: dict[str, Any] | None = None,
        liquidation_report: dict[str, Any] | None = None,
        ready_museum_sets: dict[str, Any] | None = None,
        weekly_report: dict[str, Any] | None = None,
        abroad_buy_recommendation: dict[str, Any] | None = None,
        stocks_summary: dict[str, Any] | None = None,
        roi_report: dict[str, Any] | None = None,
        return_prep_context: dict[str, Any] | None = None,
        state_store: Any | None = None,
        market_items: dict[int, dict[str, Any]] | None = None,
        owned_counts: dict[int, int] | None = None,
        excess_blood_report: dict[str, Any] | None = None,
    ) -> list[str]:
        """Evaluate all urgent and standard wealth/safety/OC/blood alerts and return keys sent."""
        sent: list[str] = []

        travel = profile.get("travel") or {}
        money = profile.get("money") or {}
        bank = money.get("city_bank") or {}
        cooldowns = profile.get("cooldowns") or {}
        bars = profile.get("bars") or {}
        life_bar = bars.get("life") or {}
        energy_bar = bars.get("energy") or {}
        nerve_bar = bars.get("nerve") or {}
        oc = profile.get("organized_crime") or {}
        faction = profile.get("faction") or {}
        ranked_war = faction.get("ranked_war") or {}
        chain = faction.get("chain") or bars.get("chain") or {}
        edu = profile.get("education") or {}
        status_obj = (profile.get("profile") or {}).get("status") or {}
        status_state = str(status_obj.get("state") or "")
        hospital = profile.get("hospital") or {}
        unlocks = profile.get("unlocks") or {}
        museum_unlocked = bool(unlocks.get("museum_unlocked", True))
        has_bazaar = bool(unlocks.get("has_bazaar", True))
        has_display_case = bool(unlocks.get("has_display_case", True))
        display_alerts_enabled = has_display_case and bool(config.ENABLE_DISPLAY_CASE_ALERTS)

        # 0. URGENT: Hospital Exit Countdown (15m / 3m / 30s), once per stay (status.until)
        if status_state.strip().lower() == "hospital":
            hosp_until = hospital.get("until") if hospital.get("until") is not None else status_obj.get("until")
            if hospital.get("time_left") is not None:
                hosp_left = int(hospital["time_left"])
            elif hosp_until is not None:
                hosp_left = max(0, int(int(hosp_until) - int(profile.get("fetched_at") or time.time())))
            else:
                hosp_left = 0

            if hosp_until is not None and hosp_left > 0:
                stay_key = int(hosp_until)
                # Prune old hospital stay keys
                self._hosp_milestones_sent = {
                    k: v for k, v in self._hosp_milestones_sent.items() if k == stay_key
                }
                sent_tags = self._hosp_milestones_sent.setdefault(stay_key, set())
                for tag, threshold_sec, label in config.HOSP_COUNTDOWN_MILESTONES:
                    if hosp_left <= threshold_sec:
                        if tag not in sent_tags:
                            if travel.get("is_in_torn"):
                                loc_msg = "Location: **Torn City** — prepare to med/fly/bank immediately."
                            else:
                                loc_msg = (
                                    f"Location: **ABROAD in {travel.get('destination')}** — "
                                    "buy stock and fly home immediately upon release!"
                                )
                            ok = self.send_embed(
                                alert_key=f"hosp_exit_{tag}",
                                title=f"URGENT: Hospital Release {label} ({_fmt_duration(hosp_left)})!",
                                description=f"Leaving hospital in **{_fmt_duration(hosp_left)}**.\n{loc_msg}",
                                color=COLOR_URGENT,
                                urgent=True,
                                bypass_cooldown=True,
                                channel="urgent",
                            )
                            if ok:
                                sent_tags.add(tag)
                                sent.append(f"hosp_exit_{tag}")
                        break

        # 1. URGENT: Flight landing in <= 60s or already landed abroad (mug protection)
        wallet = int(money.get("wallet") or 0)
        eff_travel_cap = int(profile.get("travel_capacity") or travel.get("travel_capacity") or config.TRAVEL_CAPACITY)
        if travel.get("is_landing_soon"):
            dest = travel.get("destination")
            if str(dest or "").strip().lower() == "torn":
                landing_lines = [
                    f"Arriving home in **Torn** in **{travel.get('time_left')}s**. Prepare to bank cash and spend bars!"
                ]
                prep_items: list[str] = []
                prep_ctx = return_prep_context or {}
                if prep_ctx.get("pending_daily_display"):
                    prep_items.append("7 AM Daily Display/Liquidation queued")
                if prep_ctx.get("pending_bazaar"):
                    prep_items.append("Hourly Bazaar reprice check queued")
                e_curr = int(energy_bar.get("current") or 0)
                e_max = int(energy_bar.get("maximum") or 0)
                if e_max > 0 and (e_curr / e_max) >= 0.90:
                    prep_items.append(f"Energy {e_curr}/{e_max} ({e_curr / e_max * 100:.0f}%)")
                n_curr = int(nerve_bar.get("current") or 0)
                n_max = int(nerve_bar.get("maximum") or 0)
                if n_max > 0 and (n_curr / n_max) >= config.NERVE_FULL_THRESHOLD_RATIO:
                    prep_items.append(f"Nerve {n_curr}/{n_max}")
                if wallet >= config.WALLET_MUG_GUARD_THRESHOLD:
                    prep_items.append(f"Stash {_fmt_money(wallet)} wallet cash in Faction Vault")
                if prep_items:
                    landing_lines.append(f"**Return Prep (Torn):** {' | '.join(prep_items)}")
                else:
                    landing_lines.append("**Return Prep (Torn):** Arriving home — check bars and vault on landing.")
            else:
                landing_lines = [
                    f"Arriving at **{dest}** in **{travel.get('time_left')}s**. Buy stock and fly back immediately!",
                    f"**Wallet at Risk:** {_fmt_money(wallet)}",
                ]
                landing_lines.extend(
                    _build_abroad_buy_lines(
                        dest,
                        abroad_buy_recommendation,
                        yata_data,
                        arbitrage_data,
                        buy_label="#1 Recommended Buy",
                        include_age=True,
                        museum_unlocked=museum_unlocked,
                        has_bazaar=has_bazaar,
                        market_items=market_items,
                        owned_counts=owned_counts,
                        travel_capacity=eff_travel_cap,
                    )
                )

            ok = self.send_embed(
                alert_key="flight_landing",
                title="URGENT: Flight Landing <= 60s — Mug Protection!",
                description="\n".join(landing_lines),
                color=COLOR_URGENT,
                urgent=True,
                channel="urgent",
            )
            if ok:
                sent.append("flight_landing")
        elif travel.get("is_abroad") and status_state.strip().lower() not in ("hospital", "jail"):
            dest = travel.get("destination")
            desc_lines = [
                (
                    f"Currently sitting abroad in **{dest}**. "
                    "Purchase items and initiate return flight immediately."
                ),
                f"**Wallet at Risk:** {_fmt_money(wallet)}",
            ]
            desc_lines.extend(
                _build_abroad_buy_lines(
                    dest,
                    abroad_buy_recommendation,
                    yata_data,
                    arbitrage_data,
                    buy_label="Buy Now",
                    include_age=True,
                    museum_unlocked=museum_unlocked,
                    has_bazaar=has_bazaar,
                    market_items=market_items,
                    owned_counts=owned_counts,
                    travel_capacity=eff_travel_cap,
                )
            )

            ok = self.send_embed(
                alert_key="landed_abroad",
                title="URGENT: Landed Abroad — Mug Exposure!",
                description="\n".join(desc_lines),
                color=COLOR_URGENT,
                urgent=True,
                channel="urgent",
            )
            if ok:
                sent.append("landed_abroad")

        # 2. URGENT: Cash-in-Wallet Mug Guard (>= $1M when in Torn & Okay)
        is_in_torn_now = bool(travel.get("is_in_torn"))
        status_is_okay = status_state.strip().lower() == "okay"
        if is_in_torn_now and status_is_okay and wallet >= config.WALLET_MUG_GUARD_THRESHOLD:
            ok = self.send_embed(
                alert_key="wallet_mug_guard",
                title="URGENT: High Wallet Cash — Mug Risk!",
                description=(
                    f"Wallet holds **{_fmt_money(wallet)}** in Torn "
                    f"(threshold {_fmt_money(config.WALLET_MUG_GUARD_THRESHOLD)}). "
                    "Deposit it into the **Faction Vault** immediately!"
                ),
                color=COLOR_URGENT,
                urgent=True,
                channel="urgent",
            )
            if ok:
                sent.append("wallet_mug_guard")

        # 3. URGENT & PRE-MATURITY: City Bank maturity heads-ups (24h & 1h per term) + matured alert
        bank_amount = int(bank.get("amount") or 0)
        bank_until = bank.get("until")
        bank_time_left = int(bank.get("time_left") or 0)
        raw_fv = money.get("faction_vault")
        if raw_fv is None:
            fac_money_obj = money.get("faction")
            raw_fv = fac_money_obj.get("money") if isinstance(fac_money_obj, dict) else 0
        faction_vault = max(0, int(raw_fv or 0))
        stocks_value = int((stocks_summary or {}).get("total_value") or money.get("stocks_value") or 0)
        if bank.get("is_matured"):
            ok = self.send_embed(
                alert_key="bank_matured",
                title="URGENT: City Bank Investment Matured!",
                description=(
                    f"**{_fmt_money(bank_amount)}** has matured.\n"
                    f"**Faction Vault Ready to Withdraw:** {_fmt_money(faction_vault)} | "
                    f"**Stocks Value:** {_fmt_money(stocks_value)} | **Wallet:** {_fmt_money(wallet)}\n"
                    "Roll over principal + new cash on a **2-week cycle** until $2,000,000,000!"
                ),
                color=COLOR_GOLD,
                urgent=True,
                channel="urgent",
            )
            if ok:
                sent.append("bank_matured")
        elif bank_amount > 0 and bank_until is not None and bank_time_left > 0:
            term_key = int(bank_until)
            self._bank_milestones_sent = {
                k: v for k, v in self._bank_milestones_sent.items() if k == term_key
            }
            sent_bank_tags = self._bank_milestones_sent.setdefault(term_key, set())
            if bank_time_left <= config.BANK_HEADSUP_1H_SECONDS:
                if "1h" not in sent_bank_tags:
                    ok = self.send_embed(
                        alert_key="bank_headsup_1h",
                        title=f"URGENT: City Bank Matures in {_fmt_duration(bank_time_left)}!",
                        description=(
                            f"**{_fmt_money(bank_amount)}** matures in under 1 hour.\n"
                            f"**Faction Vault Ready to Withdraw:** {_fmt_money(faction_vault)} | "
                            f"**Stocks Value:** {_fmt_money(stocks_value)} | **Wallet:** {_fmt_money(wallet)}\n"
                            "Be ready to roll over principal + liquid cash on a **2-week cycle**!"
                        ),
                        color=COLOR_URGENT,
                        urgent=True,
                        bypass_cooldown=True,
                        channel="urgent",
                    )
                    if ok:
                        sent_bank_tags.add("1h")
                        sent.append("bank_headsup_1h")
            elif bank_time_left <= config.BANK_HEADSUP_24H_SECONDS:
                if "24h" not in sent_bank_tags:
                    roi_field_24 = _format_roi_embed_field(roi_report)
                    ok = self.send_embed(
                        alert_key="bank_headsup_24h",
                        title=f"City Bank Matures in {_fmt_duration(bank_time_left)} — Prepare Rollover",
                        description=(
                            f"**{_fmt_money(bank_amount)}** matures within 24 hours.\n"
                            f"**Faction Vault Ready to Withdraw:** {_fmt_money(faction_vault)} | "
                            f"**Stocks Value:** {_fmt_money(stocks_value)} | **Wallet:** {_fmt_money(wallet)}\n"
                            "Pull cash from **Faction Vault, Stocks, or Bazaar** so maximum principal is ready for rollover!"
                        ),
                        color=COLOR_GOLD,
                        fields=[roi_field_24] if roi_field_24 else None,
                        urgent=False,
                        bypass_cooldown=True,
                        channel="finance",
                    )
                    if ok:
                        sent_bank_tags.add("24h")
                        sent.append("bank_headsup_24h")

        # 4. URGENT: Organized Crime Imminent (<= 30m) or No-Fly Warning (<= 3h) — Planning/countdown only
        oc_countdown_active = torn_client.is_oc_countdown_active(oc)
        if oc_countdown_active and oc.get("time_left") is not None:
            oc_time_left_val = int(oc["time_left"])
            oc_eta = _fmt_duration(oc_time_left_val)
            oc_name = oc.get("name") or "Organized Crime"
            if bool(oc.get("is_imminent")) or oc_time_left_val <= config.OC_IMMINENT_WARNING_SECONDS:
                ok = self.send_embed(
                    alert_key="oc_imminent",
                    title=f"URGENT: OC Imminent ({oc_eta}) — {oc_name}",
                    description=(
                        f"Organized Crime **{oc_name}** is ready in **{oc_eta}**. "
                        "Be in **Torn City** and **out of hospital**!"
                    ),
                    color=COLOR_URGENT,
                    urgent=True,
                    channel="urgent",
                )
                if ok:
                    sent.append("oc_imminent")
            elif bool(oc.get("is_no_fly_window")) or oc_time_left_val <= config.OC_NO_FLY_WARNING_SECONDS:
                ok = self.send_embed(
                    alert_key="oc_no_fly",
                    title=f"URGENT: OC No-Fly Warning ({oc_eta}) — {oc_name}",
                    description=(
                        f"Organized Crime **{oc_name}** starts within 3 hours (**{oc_eta}**). "
                        "Do NOT board a long overseas flight!"
                    ),
                    color=COLOR_URGENT,
                    urgent=True,
                    channel="urgent",
                )
                if ok:
                    sent.append("oc_no_fly")

        # 4c. COMBAT: Ranked War Milestone Alerts ('matched', '24h', '1h', 'started') persisted per rw_id
        rw_id = ranked_war.get("rw_id") if ranked_war.get("rw_id") is not None else ranked_war.get("war_id")
        rw_state_str = str(ranked_war.get("state") or "")
        rw_is_active = bool(ranked_war.get("rw_is_active")) or rw_state_str == "active"
        rw_is_upcoming = bool(ranked_war.get("rw_is_upcoming")) or (
            not rw_is_active and rw_state_str in ("scheduled", "upcoming")
        )
        rw_time_left = (
            ranked_war.get("rw_time_left_seconds")
            if ranked_war.get("rw_time_left_seconds") is not None
            else ranked_war.get("starts_in")
        )
        rw_opponent = str(ranked_war.get("rw_opponent_name") or "Opponent")
        rw_start_ts = ranked_war.get("rw_start_ts") if ranked_war.get("rw_start_ts") is not None else ranked_war.get("start")

        if rw_id is not None and (rw_is_upcoming or rw_is_active):
            rw_key = str(rw_id)
            if state_store is not None:
                notified_rw = set(state_store.get_notified_rw_milestones(rw_key))
            else:
                notified_rw = set(self._rw_milestones_sent.get(rw_key, set()))

            def _mark_rw(milestone: str) -> None:
                notified_rw.add(milestone)
                self._rw_milestones_sent.setdefault(rw_key, set()).add(milestone)
                if state_store is not None:
                    state_store.mark_rw_milestone_notified(rw_key, milestone)

            if rw_start_ts is not None:
                ts_int = int(rw_start_ts)
                rw_local_str = datetime.fromtimestamp(ts_int).strftime("%Y-%m-%d %H:%M Local")
                rw_tct_str = datetime.fromtimestamp(ts_int, tz=timezone.utc).strftime("%Y-%m-%d %H:%M TCT")
                start_line = f"{rw_local_str} ({rw_tct_str})"
            else:
                start_line = "TBD"

            if rw_is_active:
                if "started" not in notified_rw:
                    ok = self.send_embed(
                        alert_key=f"rw_{rw_key}_started",
                        title=f"URGENT: Ranked War Started vs. {rw_opponent}!",
                        description=(
                            f"Ranked War **#{rw_key}** against **{rw_opponent}** is **LIVE**!\n"
                            "Long-haul overseas flights (CN/UAE/ZA/AR/CH/JP) are suppressed — stay combat-ready."
                        ),
                        color=COLOR_URGENT,
                        urgent=True,
                        bypass_cooldown=True,
                        channel="combat",
                    )
                    if ok:
                        _mark_rw("started")
                        sent.append("rw_started")
            elif rw_is_upcoming and rw_time_left is not None:
                t_left = max(0, int(rw_time_left))
                rw_hours = t_left // 3600
                rw_mins = (t_left % 3600) // 60
                countdown_hm = f"{rw_hours}h {rw_mins}m"

                if 0 < t_left <= 3600:
                    if "1h" not in notified_rw:
                        ok = self.send_embed(
                            alert_key=f"rw_{rw_key}_1h",
                            title=f"URGENT: Ranked War in {countdown_hm} (<= 1h) vs. {rw_opponent}!",
                            description=(
                                f"Ranked War **#{rw_key}** against **{rw_opponent}** starts in **{countdown_hm}**!\n"
                                f"**Start Time:** {start_line}\n"
                                "Do NOT board any flight conflicting with war start — stay in Torn & combat-ready!"
                            ),
                            color=COLOR_URGENT,
                            urgent=True,
                            bypass_cooldown=True,
                            channel="combat",
                        )
                        if ok:
                            _mark_rw("matched")
                            _mark_rw("24h")
                            _mark_rw("1h")
                            sent.append("rw_1h")
                elif 0 < t_left <= 86400:
                    if "24h" not in notified_rw:
                        ok = self.send_embed(
                            alert_key=f"rw_{rw_key}_24h",
                            title=f"Ranked War in {countdown_hm} (<= 24h) vs. {rw_opponent}",
                            description=(
                                f"Ranked War **#{rw_key}** against **{rw_opponent}** starts in **{countdown_hm}**.\n"
                                f"**Start Time:** {start_line}\n"
                                "Plan Gym Energy, Xanax stack, and hospital/flight timing ahead of war start."
                            ),
                            color=COLOR_WARNING,
                            urgent=False,
                            bypass_cooldown=True,
                            channel="combat",
                        )
                        if ok:
                            _mark_rw("matched")
                            _mark_rw("24h")
                            sent.append("rw_24h")
                elif t_left > 0:
                    if "matched" not in notified_rw:
                        ok = self.send_embed(
                            alert_key=f"rw_{rw_key}_matched",
                            title=f"Ranked War Matched vs. {rw_opponent} ({countdown_hm})",
                            description=(
                                f"Faction matched for Ranked War **#{rw_key}** against **{rw_opponent}**.\n"
                                f"**Start Time:** {start_line}\n"
                                f"**Countdown:** **{countdown_hm}**"
                            ),
                            color=COLOR_INFO,
                            urgent=False,
                            bypass_cooldown=True,
                            channel="combat",
                        )
                        if ok:
                            _mark_rw("matched")
                            sent.append("rw_matched")

        in_torn_okay = (
            str(travel.get("destination") or "").strip().lower() == "torn"
            and bool(travel.get("is_in_torn"))
            and status_state.strip().lower() == "okay"
        )

        # 4b. URGENT: Active Faction Chain Timer < 90s (current >= 10, in Torn & Okay, energy >= 25)
        chain_current = int(chain.get("current") or 0)
        chain_timeout = int(chain.get("timeout") or 0)
        energy_curr = int(energy_bar.get("current") or 0)
        if (
            in_torn_okay
            and chain_current >= config.CHAIN_ALERT_MIN_HITS
            and 0 < chain_timeout < config.CHAIN_ALERT_TIMEOUT_SECONDS
            and energy_curr >= config.CHAIN_ALERT_MIN_ENERGY
        ):
            ok = self.send_embed(
                alert_key="chain_timer_urgent",
                title=f"URGENT: Faction Chain Dropping ({chain_timeout}s left)!",
                description=(
                    f"Chain is at **{chain_current} hits** with only **{chain_timeout}s** remaining! "
                    f"You are in **Torn** with **{energy_curr} Energy** — hit now to save the chain!"
                ),
                color=COLOR_URGENT,
                urgent=True,
                channel="urgent",
            )
            if ok:
                sent.append("chain_timer_urgent")

        # 5. STANDARD: Blood Extraction Reminder (safe life %, Torn & Okay, med cooldown room, empty bags > 0)
        life_curr = int(life_bar.get("current") or 0)
        life_max = int(life_bar.get("maximum") or 0)
        life_pct = (life_curr / life_max * 100.0) if life_max > 0 else 0.0
        life_allows_draw = life_max > 0 and life_pct >= config.BLOOD_DRAW_MIN_LIFE_PCT
        med_cd = int(cooldowns.get("medical") or 0)
        max_med_cd = int(cooldowns.get("max_medical") or config.BASE_MAX_MEDICAL_COOLDOWN_SECONDS)
        med_allows_draw = (med_cd == 0) or (med_cd + config.BLOOD_DRAW_COOLDOWN_SECONDS <= max_med_cd)
        empty_bags_known: int | None = None
        if isinstance(bag_state, dict) and bag_state.get("empty_blood_bags") is not None:
            empty_bags_known = int(bag_state["empty_blood_bags"])
        elif isinstance(owned_counts, dict) and config.EMPTY_BLOOD_BAG_ID in owned_counts:
            empty_bags_known = int(owned_counts[config.EMPTY_BLOOD_BAG_ID])
        has_empty_bags = empty_bags_known is None or empty_bags_known > 0

        if in_torn_okay and life_allows_draw and med_allows_draw and has_empty_bags:
            blood_summary = arbitrage_data.get("blood_bags") or {}
            empty_bag_price = blood_summary.get("empty_bag_price")
            if empty_bag_price is None and isinstance(market_items, dict):
                empty_entry = market_items.get(config.EMPTY_BLOOD_BAG_ID) or {}
                if isinstance(empty_entry, dict):
                    empty_bag_price = empty_entry.get("lowest_price")
            user_btype = config.normalize_blood_type(config.USER_BLOOD_TYPE)
            extra = ""
            if user_btype:
                user_bag_id = next(
                    (iid for iid, btype in config.STANDARD_BLOOD_BAG_TYPES.items() if btype == user_btype),
                    None,
                )
                user_bag_row = next(
                    (b for b in (blood_summary.get("filled_bags") or []) if b.get("item_id") == user_bag_id),
                    None,
                )
                sell_price = user_bag_row.get("lowest_price") if isinstance(user_bag_row, dict) else None
                spread = user_bag_row.get("gross_spread") if isinstance(user_bag_row, dict) else None
                if sell_price is None and isinstance(market_items, dict) and user_bag_id is not None:
                    mkt_entry = market_items.get(user_bag_id) or {}
                    if isinstance(mkt_entry, dict) and mkt_entry.get("lowest_price") is not None:
                        sell_price = int(mkt_entry["lowest_price"])
                        if empty_bag_price is not None:
                            spread = sell_price - int(empty_bag_price)
                if sell_price is not None:
                    bag_name = config.BLOOD_BAGS.get(user_bag_id or 0, f"Blood Bag : {user_btype}")
                    spread_part = f" (spread {_fmt_money(spread)})" if spread is not None else ""
                    extra = f"\nYour Blood Bag (**{bag_name}**): **{_fmt_money(sell_price)}**{spread_part}."
            elif blood_summary.get("best_bag"):
                best_bag = blood_summary["best_bag"]
                extra = (
                    f"\nBest Blood Bag: **{best_bag.get('name')}** at "
                    f"**{_fmt_money(best_bag.get('lowest_price'))}** "
                    f"(spread {_fmt_money(best_bag.get('gross_spread'))})."
                )
            ok = self.send_embed(
                alert_key="med_cooldown_zero",
                title="Blood Extraction Ready — Draw Blood Now",
                description=(
                    f"In **Torn** (Okay) with **{life_pct:.0f}% Life** ({life_curr}/{life_max}) and "
                    f"Med Cooldown **{_fmt_duration(med_cd)} / {_fmt_duration(max_med_cd)}** "
                    f"(room for +1h draw).{extra}"
                ),
                color=COLOR_INFO,
                urgent=False,
                channel="status",
            )
            if ok:
                sent.append("med_cooldown_zero")

        # 6. STANDARD: Low Empty Blood Bag Stock (< 15 bags, only when in Torn to buy)
        is_in_torn = bool(travel.get("is_in_torn"))
        if is_in_torn and bag_state is not None:
            bag_count = bag_state.get("empty_blood_bags")
            if bag_count is not None and int(bag_count) < config.EMPTY_BLOOD_BAG_LOW_THRESHOLD:
                empty_price = ((arbitrage_data.get("blood_bags") or {}).get("empty_bag_price"))
                price_note = f" Current lowest market price: **{_fmt_money(empty_price)}**." if empty_price else ""
                ok = self.send_embed(
                    alert_key="low_empty_blood_bags",
                    title=f"Low Empty Blood Bags ({bag_count} remaining)",
                    description=(
                        f"Tracked **Empty Blood Bag (731)** stock is **{bag_count}** "
                        f"(below {config.EMPTY_BLOOD_BAG_LOW_THRESHOLD}). Buy more soon!{price_note}"
                    ),
                    color=COLOR_WARNING,
                    urgent=False,
                    channel="status",
                )
                if ok:
                    sent.append("low_empty_blood_bags")

        # 7. STANDARD: Profitable Museum Set arbitrage (> $15,000 net profit, only in Torn & when Museum unlocked)
        if is_in_torn and museum_unlocked:
            for set_key in ("plushie_set", "flower_set"):
                set_info = (arbitrage_data.get("sets") or {}).get(set_key) or {}
                if set_info.get("is_profitable"):
                    alert_key = f"arbitrage_{set_key}"
                    ok = self.send_embed(
                        alert_key=alert_key,
                        title=f"Museum Arbitrage Opportunity: {set_info.get('label')}",
                        description=(
                            f"Buy full set on Item Market for **{_fmt_money(set_info.get('total_buy_cost'))}**, "
                            f"trade at Museum for 10 Points (**{_fmt_money(set_info.get('points_payout_value'))}** at 0% fee)."
                        ),
                        color=COLOR_PROFIT,
                        fields=[
                            {"name": "Net Profit / Set", "value": _fmt_money(set_info.get("net_profit")), "inline": True},
                            {"name": "ROI", "value": f"{set_info.get('roi_pct')}%", "inline": True},
                            {"name": "Sets at Lowest", "value": str(set_info.get("max_sets_at_lowest", 0)), "inline": True},
                        ],
                        urgent=False,
                        channel="travel",
                    )
                    if ok:
                        sent.append(alert_key)

        # 8. STANDARD: Smart Overseas Flight Recommendations (or legacy YATA fallback) while idle in Torn
        # Exact-duration OC/RW filtered recommendations already exclude conflicting flights; legacy path suppresses <=4h OC
        rw_suppress = bool(ranked_war.get("suppress_long_haul"))
        has_exact_filter = bool(flight_recommendation and flight_recommendation.get("exact_duration_filtered"))
        smart_flight_sent = False
        all_flights_blocked_by_war = False
        effective_rec_for_war: dict[str, Any] | None = None
        oc_suppresses_flights = bool(oc_countdown_active and oc.get("suppress_overseas_alerts"))
        if in_torn_okay and (has_exact_filter or not oc_suppresses_flights):
            if flight_recommendation is not None:
                effective_rec = dict(flight_recommendation)
                if rw_is_active or (rw_suppress and not effective_rec.get("rw_long_haul_suppressed") and not has_exact_filter):
                    filtered = [
                        r
                        for r in (effective_rec.get("recommendations") or [])
                        if str(r.get("country_code") or "").lower() not in config.LONG_HAUL_COUNTRIES
                    ]
                    effective_rec["rw_long_haul_suppressed"] = True
                    effective_rec["recommendations"] = filtered
                    effective_rec["top_pick"] = filtered[0] if filtered else None
                    effective_rec["runner_ups"] = filtered[1:3]
                    if rw_is_active:
                        effective_rec["rw_is_active"] = True
                        if not effective_rec.get("rw_banner"):
                            effective_rec["rw_banner"] = yata_client.format_ranked_war_banner(
                                rw_opponent_name=rw_opponent,
                                rw_start_ts=rw_start_ts,
                                rw_time_left_seconds=rw_time_left,
                                rw_is_upcoming=False,
                                rw_is_active=True,
                            )
                effective_rec_for_war = effective_rec
                if effective_rec.get("ok") and not effective_rec.get("top_pick"):
                    all_flights_blocked_by_war = bool(
                        rw_is_active or rw_suppress or effective_rec.get("rw_filtered_countries")
                    )
                if self.send_smart_flight_alert(effective_rec):
                    sent.append("overseas_stock")
                    smart_flight_sent = True
            else:
                high_stock = yata_data.get("high_stock_alerts") or []
                if rw_suppress or rw_is_active:
                    high_stock = [
                        item
                        for item in high_stock
                        if str(item.get("country_code") or "").lower() not in config.LONG_HAUL_COUNTRIES
                    ]
                if high_stock:
                    lines = [
                        f"- **{item['country_name']}**: {item['name']} — **{item['quantity']}** units @ {_fmt_money(item['cost'])} ({_fmt_duration(item['age_seconds'])} ago)"
                        for item in high_stock[:8]
                    ]
                    ok = self.send_embed(
                        alert_key="overseas_stock",
                        title="High Overseas Stock (>200) — Fly Now!",
                        description="\n".join(lines),
                        color=COLOR_WARNING,
                        urgent=False,
                        channel="travel",
                    )
                    if ok:
                        sent.append("overseas_stock")
                        smart_flight_sent = True

        # 8a. WARNING: Standalone Ranked War No-Fly Travel Warning (1h cooldown, travel channel)
        rw_in_no_fly_window = bool(
            rw_is_upcoming
            and (
                (rw_time_left is not None and 0 < int(rw_time_left) <= config.RW_NO_FLY_HOURS * 3600)
                or rw_state_str == "upcoming"
                or rw_suppress
            )
        )
        if in_torn_okay and (
            ((rw_in_no_fly_window or rw_is_active) and all_flights_blocked_by_war)
            or (rw_in_no_fly_window and not smart_flight_sent)
        ):
            rw_warn_banner = (
                (effective_rec_for_war.get("rw_banner") if isinstance(effective_rec_for_war, dict) else None)
                or yata_client.format_ranked_war_banner(
                    rw_opponent_name=rw_opponent,
                    rw_start_ts=rw_start_ts,
                    rw_time_left_seconds=rw_time_left,
                    rw_is_upcoming=rw_is_upcoming,
                    rw_is_active=rw_is_active,
                )
            )
            warn_lines: list[str] = [
                rw_warn_banner
                or f"⚔️ Ranked War against **{rw_opponent}** is within the {config.RW_NO_FLY_HOURS}h no-fly window."
            ]
            if all_flights_blocked_by_war:
                supp_reason = (effective_rec_for_war or {}).get("suppression_reason")
                warn_lines.append(
                    f"**Blocked Flights:** {supp_reason}"
                    if supp_reason
                    else "All available overseas flights conflict with the Ranked War window — stay in Torn!"
                )
            else:
                warn_lines.append(
                    "Do NOT board long-haul or war-conflicting flights — stay in Torn & combat-ready!"
                )
            rw_warn_title = (
                f"Ranked War Travel Warning — All Flights Blocked ({rw_opponent})"
                if all_flights_blocked_by_war
                else f"Ranked War No-Fly Warning — Stay Ready vs. {rw_opponent}"
            )
            ok = self.send_embed(
                alert_key="rw_no_fly",
                title=rw_warn_title,
                description="\n".join(warn_lines),
                color=COLOR_WARNING,
                urgent=False,
                channel="travel",
            )
            if ok:
                sent.append("rw_no_fly")

        # 8b. STANDARD: Zero-Waste Bars & Cooldowns (only while in Torn & Okay)
        has_drug = "drug" in cooldowns and cooldowns.get("drug") is not None
        drug_cd = int(cooldowns.get("drug") or 0)
        if has_drug and drug_cd > 0:
            self._drug_ready_notified = False

        if in_torn_okay:
            nerve_curr = int(nerve_bar.get("current") or 0)
            nerve_max = int(nerve_bar.get("maximum") or 0)
            if nerve_max > 0 and (nerve_curr / nerve_max) >= config.NERVE_FULL_THRESHOLD_RATIO:
                ok = self.send_embed(
                    alert_key="nerve_bar_full",
                    title=f"Nerve Bar Nearly Full ({nerve_curr}/{nerve_max}) — Run Crimes 2.0",
                    description=f"Nerve is at **{nerve_curr}/{nerve_max}** (>= 90%). Spend Nerve on Crimes 2.0 now!",
                    color=COLOR_INFO,
                    urgent=False,
                    channel="status",
                )
                if ok:
                    sent.append("nerve_bar_full")

            energy_max = int(energy_bar.get("maximum") or 0)
            if energy_max > 0 and energy_curr >= energy_max:
                ok = self.send_embed(
                    alert_key="energy_bar_full",
                    title=f"Energy Bar Full ({energy_curr}/{energy_max}) — Spend Energy!",
                    description=f"Energy is capped at **{energy_curr}/{energy_max}** (100%). Train or hit now to avoid waste.",
                    color=COLOR_INFO,
                    urgent=False,
                    channel="status",
                )
                if ok:
                    sent.append("energy_bar_full")

            if has_drug and drug_cd == 0 and not self._drug_ready_notified:
                ok = self.send_embed(
                    alert_key="drug_cooldown_ready",
                    title="Drug Cooldown Ready (0s) — Take Xanax / Booster",
                    description="Drug cooldown has reached **0s**. Take your next Xanax to keep gym/energy velocity high.",
                    color=COLOR_INFO,
                    urgent=False,
                    channel="status",
                )
                if ok:
                    self._drug_ready_notified = True
                    sent.append("drug_cooldown_ready")

            if edu:
                edu_current = edu.get("current")
                if "education_timeleft" in edu:
                    edu_left = int(edu.get("education_timeleft") or 0)
                    edu_finished = bool(edu.get("is_finished", edu_left == 0 and not edu_current))
                else:
                    edu_until = edu_current.get("until") if isinstance(edu_current, dict) else None
                    edu_left = max(0, int(int(edu_until) - time.time())) if edu_until is not None else 0
                    edu_finished = (edu_left == 0) and (not isinstance(edu_current, dict) or edu_current.get("id") is None)
                if edu_finished:
                    ok = self.send_embed(
                        alert_key="education_finished",
                        title="Education Course Finished — Enroll in Next Course!",
                        description="No active Education course is running (`timeleft == 0`). Start your next course immediately.",
                        color=COLOR_WARNING,
                        urgent=False,
                        channel="status",
                    )
                    if ok:
                        sent.append("education_finished")

        # 9. STANDARD: Hourly Bazaar Price Monitor (only in Torn, has Bazaar, & >=1 item needs LOWER or RAISE)
        if is_in_torn and has_bazaar and bazaar_report is not None and bazaar_report.get("flagged"):
            if self.send_bazaar_reprice_alert(bazaar_report):
                sent.append("bazaar_reprice")

        # 10. STANDARD: Daily Display Case Collector Check (gated on Display Case ownership, toggle, & in Torn)
        if is_in_torn and display_alerts_enabled and display_report is not None and display_report.get("missing_count", 0) > 0:
            if self.send_display_case_alert(display_report):
                sent.append("display_case_collector")

        # 11. STANDARD: Daily Inventory Liquidation Advisor (gated on Bazaar ownership & in Torn)
        covered_blood_in_liquidation = False
        if is_in_torn and has_bazaar and liquidation_report is not None and liquidation_report.get("candidate_count", 0) > 0:
            if self.send_liquidation_alert(liquidation_report):
                sent.append("liquidation_advisor")
                if liquidation_report.get("blood_bags"):
                    covered_blood_in_liquidation = True
                    cov_report = liquidation_report.get("excess_blood_bags") or excess_blood_report
                    if isinstance(cov_report, dict):
                        if state_store is not None and hasattr(state_store, "mark_excess_blood_bags_alerted"):
                            state_store.mark_excess_blood_bags_alerted(cov_report)
                        else:
                            self._last_excess_blood_state = {
                                "total_sellable_qty": int(cov_report.get("total_sellable_qty") or 0),
                                "non_matching_item_ids": sorted(
                                    int(x) for x in (cov_report.get("non_matching_item_ids") or [])
                                ),
                            }

        # 11b. STANDARD: Excess Filled Blood Bags Ready to Sell (hourly throttle, in Torn & Okay only, Finance channel)
        if not covered_blood_in_liquidation and excess_blood_report is not None:
            has_any_excess = bool(
                excess_blood_report.get("has_excess")
                and int(excess_blood_report.get("total_sellable_qty") or 0) > 0
            )
            if not has_any_excess:
                if state_store is not None and hasattr(state_store, "clear_excess_blood_bags_alert_state"):
                    state_store.clear_excess_blood_bags_alert_state()
                else:
                    self._last_excess_blood_alert_ts = None
            elif in_torn_okay:
                hourly_report = liquidation_advisor.filter_hourly_excess_blood_bags(excess_blood_report)
                should_send_blood = False
                blood_reason = ""
                if state_store is not None and hasattr(state_store, "should_alert_excess_blood_bags"):
                    should_send_blood, blood_reason = state_store.should_alert_excess_blood_bags(excess_blood_report)
                elif hourly_report.get("has_excess"):
                    now_wall = time.time()
                    if (
                        self._last_excess_blood_alert_ts is None
                        or (now_wall - self._last_excess_blood_alert_ts) >= config.EXCESS_BLOOD_BAG_HOURLY_COOLDOWN_SECONDS
                    ):
                        should_send_blood, blood_reason = True, "hourly_excess"

                if (
                    should_send_blood
                    and hourly_report.get("has_excess")
                    and self.send_excess_blood_bags_alert(hourly_report, trigger_reason=blood_reason)
                ):
                    sent.append("excess_blood_bags")
                    if state_store is not None and hasattr(state_store, "mark_excess_blood_bags_alerted"):
                        state_store.mark_excess_blood_bags_alerted(hourly_report)
                    else:
                        self._last_excess_blood_alert_ts = time.time()

        # 12. STANDARD: Complete Museum Sets Ready to Convert (12h cooldown, only in Torn & when Museum unlocked)
        if is_in_torn and museum_unlocked and ready_museum_sets is not None and ready_museum_sets.get("has_ready_sets"):
            if self.send_museum_sets_ready_alert(ready_museum_sets):
                sent.append("museum_sets_ready")

        # 13. STANDARD: Weekly Wealth & $2B ETA Report
        if weekly_report is not None and weekly_report.get("ok"):
            if self.send_weekly_wealth_report(weekly_report, roi_report=roi_report):
                sent.append("weekly_wealth_report")

        # 14. STANDARD: Stock Benefit Block Dividend Ready Alert (6h cooldown, anywhere)
        if stocks_summary is not None and stocks_summary.get("ready_dividends"):
            if self.send_stock_dividend_ready_alert(stocks_summary):
                sent.append("stock_dividend_ready")

        return sent

    def send_incoming_attack_alert(
        self,
        attack: dict[str, Any],
        intel: dict[str, Any],
    ) -> bool:
        """Send Discord embed for a new incoming attack with Battle Stat Intel and Retaliation Verdict."""
        if not isinstance(attack, dict) or not isinstance(intel, dict):
            return False

        attack_id = intel.get("attack_id") or attack.get("id") or 0
        result = str(intel.get("result") or attack.get("result") or "Unknown")
        is_rw = bool(intel.get("is_ranked_war", attack.get("is_ranked_war")))
        is_stealthed = bool(intel.get("is_stealthed"))
        urgent = result.strip().lower() in ("mugged", "hospitalized") or is_rw

        att = intel.get("attacker") or {}
        if is_stealthed or att.get("id") is None:
            attacker_label = "Stealthed Attacker"
            attacker_detail = "**Stealthed Attacker** (ID hidden)"
        else:
            att_id = int(att["id"])
            att_name = str(att.get("name") or f"User {att_id}")
            lvl_part = f"Lv {att['level']}" if att.get("level") is not None else "Lv ?"
            fac_part = str(att.get("faction_name") or "No Faction")
            attacker_label = f"{att_name} [{att_id}]"
            attacker_detail = f"**{attacker_label}** ({lvl_part} | {fac_part})"

        rw_tag = " `[RANKED WAR]`" if is_rw else ""
        ff_obj = intel.get("fair_fight") or {}
        ff_val = ff_obj.get("ff")
        ff_str = f"{float(ff_val):.2f}" if ff_val is not None else "N/A"
        resp_loss = float(intel.get("respect_loss") or 0.0)
        resp_gain = float(intel.get("respect_gain") or 0.0)

        lines: list[str] = [
            f"**Attacker:** {attacker_detail}",
            f"**Result:** **{result}**{rw_tag} | **Fair Fight:** `{ff_str}` | **Respect Lost:** `{resp_loss:.2f}`"
            + (f" (Gained by attacker: `{resp_gain:.2f}`)" if resp_gain > 0 else ""),
            "",
            "**Battle Stat Intel:**",
        ]

        ts_spy = intel.get("tornstats") or {}
        if ts_spy.get("available"):
            lines.append(
                f"- **TornStats Spy:** STR `{ts_spy['strength']:,}` / DEF `{ts_spy['defense']:,}` / "
                f"SPD `{ts_spy['speed']:,}` / DEX `{ts_spy['dexterity']:,}` | "
                f"**Total: {ts_spy['total']:,}** ({ts_spy.get('age', 'unknown age')})"
            )

        ff_scout = intel.get("ffscouter") or {}
        if ff_scout.get("available"):
            upd = f", updated {ff_scout['updated_label']}" if ff_scout.get("updated_label") else ""
            ff_s = f", FF {ff_scout['fair_fight']:.2f}" if ff_scout.get("fair_fight") is not None else ""
            lines.append(
                f"- **FFScouter:** Est. **{ff_scout.get('bs_estimate_human', 'N/A')}**{ff_s}{upd}"
            )

        lines.append(f"- **Fair Fight Math:** {ff_obj.get('label', 'Unavailable')}")
        lines.append("")
        lines.append(
            f"**Retaliation Verdict:** **{intel.get('verdict', 'Unknown (Stealthed / Capped)')}** "
            f"*(Source: {intel.get('best_source', 'Fair Fight Math')})*"
        )

        attack_url = intel.get("attack_url")
        if attack_url and not is_stealthed:
            lines.append(f"**Retaliate:** {attack_url}")

        title_prefix = "URGENT: " if urgent else ""
        rw_title = " [RW]" if is_rw else ""
        title = f"{title_prefix}Incoming {result}{rw_title} — {attacker_label}"

        return self.send_embed(
            alert_key=f"incoming_attack_{attack_id}",
            title=title,
            description="\n".join(lines),
            color=COLOR_URGENT if urgent else COLOR_WARNING,
            urgent=urgent,
            bypass_cooldown=True,
            channel="combat",
        )
