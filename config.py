"""Configuration, Torn Item IDs, Museum Sets, Split Polling, and Alert Thresholds."""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

def _parse_hour_env(name: str, default: int) -> int:
    """Parse an integer hour (0-23) from environment variable with safe fallback."""
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        val = int(raw)
    except ValueError:
        return default
    return val if 0 <= val <= 23 else default


def _parse_bool_env(name: str, default: bool) -> bool:
    """Parse a boolean toggle from environment variable with safe fallback."""
    raw = os.getenv(name, "").strip().lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on")


def _parse_mode_env(name: str, default: str = "auto") -> str:
    """Parse a tri-state feature mode ('auto', 'true', 'false') from environment."""
    raw = os.getenv(name, "").strip().lower()
    if raw in ("auto", "true", "false", "1", "0", "yes", "no", "on", "off"):
        if raw in ("1", "yes", "on"):
            return "true"
        if raw in ("0", "no", "off"):
            return "false"
        return raw
    return default


def _parse_non_neg_int_env(name: str, default: int) -> int:
    """Parse a non-negative integer from environment variable with safe fallback."""
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        val = int(raw)
    except ValueError:
        return default
    return val if val >= 0 else default


BACHELOR_OF_HISTORY_COURSE_ID: int = 21

# Environment credentials (loaded from .env)
TORN_API_KEY: str = os.getenv("TORN_API_KEY", "").strip()
DISCORD_WEBHOOK_URL: str = os.getenv("DISCORD_WEBHOOK_URL", "").strip()
DISCORD_USER_ID: str = os.getenv("DISCORD_USER_ID", "").strip()
DISCORD_WEBHOOK_URGENT: str = os.getenv("DISCORD_WEBHOOK_URGENT", "").strip()
DISCORD_WEBHOOK_TRAVEL: str = os.getenv("DISCORD_WEBHOOK_TRAVEL", "").strip()
DISCORD_WEBHOOK_FINANCE: str = os.getenv("DISCORD_WEBHOOK_FINANCE", "").strip()
DISCORD_WEBHOOK_COMBAT: str = os.getenv("DISCORD_WEBHOOK_COMBAT", "").strip()
DISCORD_WEBHOOK_STATUS: str = os.getenv("DISCORD_WEBHOOK_STATUS", "").strip()
FFSCOUTER_API_KEY: str = os.getenv("FFSCOUTER_API_KEY", "").strip()
TORNSTATS_API_KEY: str = os.getenv("TORNSTATS_API_KEY", "").strip()

# Feature flag: Keep disabled until $2B City Bank + fully upgraded Private Island + Happy Jumping are achieved.
ENABLE_RACING = False

# Wealth targets
CITY_BANK_GOAL: int = 2_000_000_000
PI_UPGRADED_ESTIMATE: int = 2_000_000_000
BANK_INTEREST_MERITS: int = 10

# API endpoints and conservative rate-limit / split-interval cadence
TORN_API_BASE_URL: str = "https://api.torn.com/v2"
YATA_TRAVEL_EXPORT_URL: str = "https://yata.yt/api/v1/travel/export/"
TORN_MAX_REQ_PER_MIN: int = 20  # Conservative cap well below Torn's 100 req/min limit
MARKET_CACHE_TTL_SECONDS: int = 30
USER_POLL_SECONDS: int = 120
USER_POLL_LANDING_SECONDS: int = 30
USER_POLL_HOSP_SECONDS: int = 15
FLIGHT_FAST_POLL_THRESHOLD_SECONDS: int = 180
HOSP_FAST_POLL_THRESHOLD_SECONDS: int = 180
MARKET_POLL_SECONDS: int = 600
MONITOR_LOOP_SECONDS: int = USER_POLL_SECONDS
YATA_MAX_AGE_SECONDS: int = 900  # Filter out reports older than 15 minutes
SUPERVISOR_POLL_SECONDS: float = 5.0
SUPERVISOR_DEBOUNCE_SECONDS: float = 3.0
SUPERVISOR_CRASH_RETRY_SECONDS: float = 60.0
SNAPSHOT_PATH: Path = BASE_DIR / "account_snapshot.json"
LOCAL_STATE_PATH: Path = BASE_DIR / "local_state.json"

# Torn Item IDs
# Note: Item ID 79 is kept per specification as the Points reference constant;
# in Torn API v2, /v2/market/79/itemmarket maps to "Echo Quadrato" (Car),
# so live Points pricing is fetched from /v2/market/pointsmarket.
POINTS_ITEM_ID: int = 79

PLUSHIES: dict[int, dict[str, str]] = {
    186: {"name": "Sheep Plushie", "country": "torn"},
    187: {"name": "Teddy Bear Plushie", "country": "torn"},
    215: {"name": "Kitten Plushie", "country": "torn"},
    258: {"name": "Jaguar Plushie", "country": "mex"},
    261: {"name": "Wolverine Plushie", "country": "can"},
    266: {"name": "Nessie Plushie", "country": "uni"},
    268: {"name": "Red Fox Plushie", "country": "uni"},
    269: {"name": "Monkey Plushie", "country": "arg"},
    273: {"name": "Chamois Plushie", "country": "swi"},
    274: {"name": "Panda Plushie", "country": "chi"},
    281: {"name": "Lion Plushie", "country": "sou"},
    384: {"name": "Camel Plushie", "country": "uae"},
    618: {"name": "Stingray Plushie", "country": "cay"},
}

FLOWERS: dict[int, dict[str, str]] = {
    260: {"name": "Dahlia", "country": "mex"},
    263: {"name": "Crocus", "country": "can"},
    264: {"name": "Orchid", "country": "haw"},
    267: {"name": "Heather", "country": "uni"},
    271: {"name": "Ceibo Flower", "country": "arg"},
    272: {"name": "Edelweiss", "country": "swi"},
    276: {"name": "Peony", "country": "chi"},
    277: {"name": "Cherry Blossom", "country": "jap"},
    282: {"name": "African Violet", "country": "sou"},
    385: {"name": "Tribulus Omanense", "country": "uae"},
    617: {"name": "Banana Orchid", "country": "cay"},
}

EMPTY_BLOOD_BAG_ID: int = 731

BLOOD_BAGS: dict[int, str] = {
    731: "Empty Blood Bag",
    732: "Blood Bag : A+",
    733: "Blood Bag : A-",
    734: "Blood Bag : B+",
    735: "Blood Bag : B-",
    736: "Blood Bag : AB+",
    737: "Blood Bag : AB-",
    738: "Blood Bag : O+",
    739: "Blood Bag : O-",
    1012: "Blood Bag : Irradiated",
}

STANDARD_BLOOD_BAG_TYPES: dict[int, str] = {
    732: "A+",
    733: "A-",
    734: "B+",
    735: "B-",
    736: "AB+",
    737: "AB-",
    738: "O+",
    739: "O-",
}
IRRADIATED_BLOOD_BAG_ID: int = 1012
VALID_BLOOD_TYPES: frozenset[str] = frozenset(STANDARD_BLOOD_BAG_TYPES.values())


def normalize_blood_type(raw: str | None) -> str:
    """Normalize a blood type string (e.g. ' a+ ' -> 'A+'); return '' if invalid/unset."""
    if not raw:
        return ""
    clean = str(raw).strip().replace(" ", "").upper()
    return clean if clean in VALID_BLOOD_TYPES else ""

MUSEUM_DAY_BONUS_POINTS: int = 1
MUSEUM_SETS: dict[str, dict[str, object]] = {
    "plushie_set": {
        "label": "Plushie Set (13 items)",
        "item_ids": list(PLUSHIES.keys()),
        "points_payout": 10,
    },
    "flower_set": {
        "label": "Exotic Flower Set (11 items)",
        "item_ids": list(FLOWERS.keys()),
        "points_payout": 10,
    },
}

YATA_COUNTRY_NAMES: dict[str, str] = {
    "mex": "Mexico",
    "cay": "Cayman Islands",
    "can": "Canada",
    "haw": "Hawaii",
    "uni": "United Kingdom",
    "arg": "Argentina",
    "swi": "Switzerland",
    "jap": "Japan",
    "chi": "China",
    "uae": "UAE",
    "sou": "South Africa",
}

HIGH_PROFIT_COUNTRIES: tuple[str, ...] = ("uae", "chi", "sou", "uni", "arg", "jap")
ALERT_STOCK_COUNTRIES: tuple[str, ...] = ("chi", "uae", "uni", "sou", "arg")

# Item Market 2.0 sales fee (5% on Item Market vs 0% on Bazaar and Points Market)
ITEM_MARKET_FEE_RATE: float = 0.05

# Verified Torn one-way travel durations (minutes) for profit-per-hour ranking
TRAVEL_TIME_MINUTES_STANDARD: dict[str, int] = {
    "mex": 24,
    "cay": 33,
    "can": 39,
    "haw": 127,
    "uni": 151,
    "arg": 158,
    "swi": 166,
    "jap": 213,
    "chi": 229,
    "uae": 257,
    "sou": 282,
}
TRAVEL_TIME_MINUTES_AIRSTRIP: dict[str, int] = {
    "mex": 17,
    "cay": 23,
    "can": 27,
    "haw": 89,
    "uni": 106,
    "arg": 111,
    "swi": 116,
    "jap": 149,
    "chi": 160,
    "uae": 180,
    "sou": 197,
}
TRAVEL_TIME_MINUTES_WLT: dict[str, int] = {
    k: max(1, int(round(v * 0.50))) for k, v in TRAVEL_TIME_MINUTES_STANDARD.items()
}
TRAVEL_TIME_MINUTES_BUSINESS: dict[str, int] = {
    k: max(1, int(round(v * 0.30))) for k, v in TRAVEL_TIME_MINUTES_STANDARD.items()
}

TRAVEL_METHOD: str = os.getenv("TRAVEL_METHOD", "auto").strip().lower() or "auto"
TRAVEL_CAPACITY: int = 13  # Safe fallback (war mode); overridden dynamically via travelinventory / perks
TRAVEL_CAPACITY_STANDARD_MAX: int = 19  # Legacy constant kept for compatibility
TRAVEL_ROUNDTRIP_MINUTES_STANDARD: dict[str, int] = {
    k: v * 2 for k, v in TRAVEL_TIME_MINUTES_STANDARD.items()
}
TRAVEL_ROUNDTRIP_MINUTES_AIRSTRIP: dict[str, int] = {
    k: v * 2 for k, v in TRAVEL_TIME_MINUTES_AIRSTRIP.items()
}
TRAVEL_ROUNDTRIP_MINUTES_WLT: dict[str, int] = {
    k: v * 2 for k, v in TRAVEL_TIME_MINUTES_WLT.items()
}
TRAVEL_ROUNDTRIP_MINUTES_BUSINESS: dict[str, int] = {
    k: v * 2 for k, v in TRAVEL_TIME_MINUTES_BUSINESS.items()
}

# Progression-aware feature modes ('auto', 'true', 'false') and toggles
MUSEUM_MODE: str = _parse_mode_env("MUSEUM_MODE", "auto")
BAZAAR_MODE: str = _parse_mode_env("BAZAAR_MODE", "auto")
DISPLAY_CASE_MODE: str = _parse_mode_env("DISPLAY_CASE_MODE", "auto")
ENABLE_DISPLAY_CASE_ALERTS: bool = _parse_bool_env("ENABLE_DISPLAY_CASE_ALERTS", True)

SLEEP_START_HOUR: int = _parse_hour_env("SLEEP_START_HOUR", 23)
SLEEP_END_HOUR: int = _parse_hour_env("SLEEP_END_HOUR", 6)
SLEEP_CURFEW_START_HOUR: int = SLEEP_START_HOUR
SLEEP_CURFEW_END_HOUR: int = SLEEP_END_HOUR
TRAVEL_TURNAROUND_BUFFER_MINUTES: int = 5 # Buffer for buying items & boarding return flight

# Bank pre-maturity & Weekly report settings
BANK_HEADSUP_24H_SECONDS: int = 86_400
BANK_HEADSUP_1H_SECONDS: int = 3_600
WEEKLY_REPORT_SECONDS: int = 604_800  # 7 days

# Alert thresholds
FLIGHT_LANDING_THRESHOLD_SECONDS: int = 60
FLIGHT_CONFLICT_BUFFER_MINUTES: int = 15
WALLET_MUG_GUARD_THRESHOLD: int = 1_000_000
ARBITRAGE_MIN_PROFIT: int = 15_000
OVERSEAS_HIGH_STOCK_THRESHOLD: int = 200

# Organized Crime & Blood Extraction thresholds
OC_NO_FLY_WARNING_SECONDS: int = 3 * 3600
OC_IMMINENT_WARNING_SECONDS: int = 30 * 60
OC_SUPPRESS_OVERSEAS_SECONDS: int = 4 * 3600
BASE_MAX_MEDICAL_COOLDOWN_SECONDS: int = 21_600  # 6 hours base max medical cooldown
BLOOD_DRAW_COOLDOWN_SECONDS: int = 3_600         # 1 hour added per blood draw
BLOOD_DRAW_MIN_LIFE_PCT: int = min(100, _parse_non_neg_int_env("BLOOD_DRAW_MIN_LIFE_PCT", 50))
EMPTY_BLOOD_BAG_LOW_THRESHOLD: int = 15
USER_BLOOD_TYPE: str = normalize_blood_type(os.getenv("USER_BLOOD_TYPE", ""))
BLOOD_BAG_RESERVE: int = _parse_non_neg_int_env("BLOOD_BAG_RESERVE", 100)
IRRADIATED_BLOOD_RESERVE: int = _parse_non_neg_int_env("IRRADIATED_BLOOD_RESERVE", 5)
BLOOD_BAG_HOURLY_MIN_EXCESS: int = _parse_non_neg_int_env("BLOOD_BAG_HOURLY_MIN_EXCESS", 50)
EXCESS_BLOOD_BAG_HOURLY_COOLDOWN_SECONDS: int = 3600
EXCESS_BLOOD_BAG_DELTA_THRESHOLD: int = 10

# Bazaar Price Monitor settings
BAZAAR_POLL_SECONDS: int = 3600        # 1 hour
BAZAAR_UNDERCUT_PERCENT: float = 0.02  # Target 2% lower than cheapest Item Market listing
BAZAAR_MIN_DIFF_PERCENT: float = 0.01  # 1% deadband to ignore tiny fluctuations

# Stock-Aware Smart Flight & Daily Display Case Collector settings
MUSEUM_ITEM_SURPLUS_CAP: int = 50
DISPLAY_POLL_SECONDS: int = 86400      # Legacy constant kept for compatibility
DAILY_DISPLAY_LIQUIDATION_HOUR: int = 7    # 7:00 AM local time
DAILY_DISPLAY_LIQUIDATION_MINUTE: int = 0
INVENTORY_CACHE_TTL_SECONDS: int = 300
MUSEUM_AND_MEDICAL_CATEGORIES: tuple[str, ...] = ("Plushie", "Flower", "Medical")
INVENTORY_CATEGORIES: tuple[str, ...] = (
    "Primary",
    "Secondary",
    "Melee",
    "Temporary",
    "Defensive",
    "Medical",
    "Drug",
    "Energy Drink",
    "Alcohol",
    "Candy",
    "Booster",
    "Enhancer",
    "Supply Pack",
    "Flower",
    "Plushie",
    "Car",
    "Clothing",
    "Jewelry",
    "Tool",
    "Material",
    "Special",
    "Collectible",
    "Artifact",
    "Book",
    "Other",
)

# Daily Inventory Liquidation Advisor settings
LIQUIDATION_MIN_STACK_VALUE: int = 100_000
LIQUIDATION_BATCH_MAX_VALUE: int = 2_000_000  # Strictly < $2M for standard mug-safe Bazaar batches
ITEMS_CATALOG_CACHE_TTL_SECONDS: int = 86400
LIQUIDATION_PROTECTED_CATEGORIES: frozenset[str] = frozenset(
    {
        "Medical",
        "Drug",
        "Booster",
        "Energy Drink",
        "Alcohol",
        "Candy",
        "Temporary",
        "Book",
        "Artifact",
        "Plushie",
        "Flower",
        "Enhancer",
        "Tool",
        "Material",
        "Supply Pack",
        "Virus",
    }
)
LIQUIDATION_PROTECTED_ITEM_NAMES: frozenset[str] = frozenset(
    {
        # Travel & Tech Essentials
        "large suitcase",
        "personal computer",
        "laptop",
        "gold laptop",
        # Crimes 2.0 enhancers, keys, and tools
        "glasses",
        "high-speed drive",
        "paint mask",
        "mountain bike",
        "duct tape",
        "flashlight",
        "cut-throat razor",
        "latex gloves",
        "office chair",
        "magnifying glass",
        "ergonomic keyboard",
        "windproof lighter",
        "metal detector",
        "cemetery key",
        "lost and found office key",
        "police badge",
        "ladder",
        "wire cutters",
        "lockpicks",
        "skeleton key",
        "window breaker",
        "jemmy",
        "rope",
        "card skimmer",
        "spy camera",
        "blank dvds",
        "spray paint",
        # Common Organized Crime required items
        "zip ties",
        "hand drill",
        "core drill",
        "angle grinder",
        "bolt cutters",
        "c4 explosive",
        "thermite",
        "shaped charge",
        "remote detonator",
        "igniter cord",
        "binoculars",
        "tracking device",
        "dslr camera",
        "bone saw",
        "cigar cutter",
        "car battery",
        "syringe",
        "chloroform",
        "ipecac syrup",
        "cattle prod",
        "megaphone",
        "dental mirror",
        "floor cleaner",
        "razor wire",
        "dog treats",
        "net",
        "cassock",
        "cell phone",
        "id badge",
        "psu",
        "hard drive",
        # Museum Artifacts
        "quran script : ibn masud",
        "quran script : ubaidullah",
        "quran script : ali",
        "senet game",
        "amulet",
        "ankh",
        "scarab",
        "canopic jar",
        "shabti",
        "egyptian amulet",
        "medieval coin",
        "viking coin",
        "roman coin",
        "terracotta warrior",
        "companion page",
        "sculpture",
        *(meta["name"].lower() for meta in PLUSHIES.values()),
        *(meta["name"].lower() for meta in FLOWERS.values()),
    }
)

# War & Travel Survival + Zero-Waste Bars & Cooldowns thresholds
HOSP_COUNTDOWN_MILESTONES: tuple[tuple[str, int, str], ...] = (
    ("30s", 30, "<= 30 seconds"),
    ("3m", 180, "<= 3 minutes"),
    ("15m", 900, "<= 15 minutes"),
)
RW_NO_FLY_HOURS: int = 6
LONG_HAUL_COUNTRIES: frozenset[str] = frozenset({"chi", "uae", "sou", "arg", "swi", "jap"})
CHAIN_ALERT_MIN_HITS: int = 10
CHAIN_ALERT_TIMEOUT_SECONDS: int = 90
CHAIN_ALERT_MIN_ENERGY: int = 25
NERVE_FULL_THRESHOLD_RATIO: float = 0.90

# Per-alert anti-spam cooldowns (seconds)
ALERT_COOLDOWNS: dict[str, int] = {
    "flight_landing": 45,
    "landed_abroad": 600,
    "wallet_mug_guard": 600,
    "bank_matured": 1800,
    "med_cooldown_zero": 900,
    "arbitrage_plushie_set": 300,
    "arbitrage_flower_set": 300,
    "overseas_stock": 600,
    "oc_no_fly": 3600,
    "oc_imminent": 600,
    "rw_no_fly": 3600,
    "low_empty_blood_bags": 3600,
    "excess_blood_bags": 3600,
    "bazaar_reprice": 3300,
    "display_case_collector": 3600,
    "liquidation_advisor": 3600,
    "chain_timer_urgent": 90,
    "nerve_bar_full": 1800,
    "energy_bar_full": 1800,
    "drug_cooldown_ready": 14400,
    "education_finished": 21600,
    "museum_sets_ready": 43200,
    "stock_dividend_ready": 21600,
    "weekly_wealth_report": 600000,
}


def validate_config() -> list[str]:
    """Return a list of missing required environment variable names."""
    missing: list[str] = []
    if not TORN_API_KEY:
        missing.append("TORN_API_KEY")
    has_any_webhook = any(
        (
            DISCORD_WEBHOOK_URL,
            DISCORD_WEBHOOK_URGENT,
            DISCORD_WEBHOOK_TRAVEL,
            DISCORD_WEBHOOK_FINANCE,
            DISCORD_WEBHOOK_COMBAT,
            DISCORD_WEBHOOK_STATUS,
        )
    )
    if not has_any_webhook:
        missing.append("DISCORD_WEBHOOK_URL")
    return missing
