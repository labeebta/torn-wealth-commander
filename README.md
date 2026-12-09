# Torn $2B Wealth Commander

Automated Torn City wealth, travel, war, and survival companion with Discord webhook alerts — engineered to stay well under Torn's API rate limit (`20 req/min` hard cap; ~`5.70 avg req/min` steady-state).

---

## Step 1 — Configure `.env` (Do This First)

1. Copy the template file `.env.example` to `.env` in the project root:
   - **Windows (Command Prompt / PowerShell):**
     ```powershell
     copy .env.example .env
     ```
   - **Linux / macOS:**
     ```bash
     cp .env.example .env
     ```
2. **WARNING — NEVER share or commit `.env`!** It holds your private API keys and Discord webhook URLs (`.env` is already excluded in `.gitignore`).
3. Open `.env` in a text editor and fill in your keys:

| Variable | Required? | How to Get It |
| :--- | :---: | :--- |
| `TORN_API_KEY` | **Required** | In Torn, go to **Settings -> API Key** and generate a **Limited Access** key. |
| `DISCORD_WEBHOOK_URL` | **Required** | Default fallback channel webhook (steps below). |
| `DISCORD_WEBHOOK_URGENT` | Optional | Dedicated webhook for urgent/mug alerts (falls back to `DISCORD_WEBHOOK_URL` if blank). |
| `DISCORD_WEBHOOK_TRAVEL` | Optional | Dedicated webhook for Smart Flights & Museum alerts (falls back to `DISCORD_WEBHOOK_URL` if blank). |
| `DISCORD_WEBHOOK_FINANCE` | Optional | Dedicated webhook for Bank, Stocks, Bazaar & Display alerts (falls back to `DISCORD_WEBHOOK_URL` if blank). |
| `DISCORD_WEBHOOK_COMBAT` | Optional | Dedicated webhook for Incoming Attack Intel & Ranked War alerts (falls back `COMBAT -> URGENT -> DISCORD_WEBHOOK_URL` if blank). |
| `DISCORD_WEBHOOK_STATUS` | Optional | Dedicated webhook for bars, cooldowns & blood bags (falls back to `DISCORD_WEBHOOK_URL` if blank). |
| `DISCORD_USER_ID` | Optional | Enables `<@ID>` `@mention` pings on urgent alerts (leave blank to disable pings cleanly). |
| `FFSCOUTER_API_KEY` | Optional | Extra attacker stat estimates from FFScouter (Fair Fight math still runs if blank). |
| `TORNSTATS_API_KEY` | Optional | Extra attacker spy reports from TornStats (Fair Fight math still runs if blank). |

### How to Get Discord Webhook URLs
1. In Discord, click the **gear icon (Edit Channel)** on the text channel where you want alerts posted.
2. Go to **Integrations -> Webhooks -> New Webhook -> Copy Webhook URL**.
3. Paste that full URL into `.env`.
   - **WARNING:** Always paste the full `https://discord.com/api/webhooks/...` URL — **NOT** the numeric Channel ID! A numeric Channel ID will fail with a missing-URL-scheme error.
   - Any channel webhook variable left blank (`DISCORD_WEBHOOK_URGENT`, `TRAVEL`, `FINANCE`, `COMBAT`, `STATUS`) automatically falls back to `DISCORD_WEBHOOK_URL`.

### How to Get Your Discord User ID (`DISCORD_USER_ID`, Optional)
1. In Discord, open **User Settings -> Advanced** and turn on **Developer Mode**.
2. Close Settings, right-click your own username/profile in Discord, and click **Copy User ID**.
3. Paste that numeric ID into `DISCORD_USER_ID=` to receive `<@ID>` pings on urgent alerts (Mug Guard, 60-Second Pre-Landing, Hospital Exit, Ranked War `1h` / `started`, Incoming Mug/Hospital/RW attacks). Leave it blank to send embeds without `@mention` pings.

### Optional Attack Intel Keys (`FFSCOUTER_API_KEY` & `TORNSTATS_API_KEY`)
- **Without either key:** Built-in Fair Fight reverse-engineering math still estimates attacker battle stats automatically on every non-capped incoming hit.
- **`FFSCOUTER_API_KEY`:** Register a minimal **Custom** Torn API key on [ffscouter.com](https://ffscouter.com) and paste that same key into `FFSCOUTER_API_KEY=`.
- **`TORNSTATS_API_KEY`:** Link a Limited Torn API key on [tornstats.com](https://www.tornstats.com), then open TornStats **Settings** and copy your native `TS_...` key into `TORNSTATS_API_KEY=`.

### Optional Progression & Schedule Customization (30-Second Tuning)
Leave these unset (or at defaults) to auto-detect your travel method and account unlocks directly from `/v2/user` perks (`0` extra API calls), or customize any setting in `.env` in 30 seconds:

| Variable | Default | Options / Effect |
| :--- | :---: | :--- |
| `SLEEP_START_HOUR` | `23` | Local hour (`0`–`23`) when your sleep curfew begins (`23` = 11 PM). Set `SLEEP_START_HOUR` equal to `SLEEP_END_HOUR` (e.g., `0` and `0`) to disable curfew warnings completely. |
| `SLEEP_END_HOUR` | `6` | Local hour (`0`–`23`) when your sleep curfew ends (`6` = 6 AM). |
| `TRAVEL_METHOD` | `auto` | `auto` detects **Standard Travel Agency**, **Airstrip** (`perks.property` + hired pilot), or **WLT Private Jet** (`perks.stock`) directly from `/v2/user` perks with `0` extra API calls. Faction mates only need to override (`standard`, `airstrip`, `wlt`, `business`) if forcing a specific method. |
| `MUSEUM_MODE` | `auto` | `auto` checks Torn API v2 (`education.complete` course `21` / `Bachelor of History` + `perks.education`). When `false`, disables Museum hoarding/Points alerts and switches Smart Flights to **Direct Resale Mode** (highest `$/min` on Item Market/Bazaar). Use `true` or `false` to override. |
| `BAZAAR_MODE` | `auto` | `auto` reads Torn API v2 `bazaar.exists`. When `false`, skips hourly Bazaar reprice scans & daily Bazaar liquidation alerts and deducts the 5% Item Market fee in Direct Resale travel math. |
| `DISPLAY_CASE_MODE` | `auto` | `auto` detects Display Case items via Torn API v2 (`display.items`); set `DISPLAY_CASE_MODE=true` if you own an **empty** Display Case (Torn API v2 does not expose an explicit empty-case ownership flag), or `false` if you don't own one. |
| `ENABLE_DISPLAY_CASE_ALERTS` | `true` | Set to `false` to mute 7:00 AM Display Case collection scans and Discord alerts even if you own a Display Case. |
| `USER_BLOOD_TYPE` | *(blank)* | Optional blood type (`A+`, `A-`, `B+`, `B-`, `AB+`, `AB-`, `O+`, `O-`). Torn's API does not expose blood type; when set, keeps `BLOOD_BAG_RESERVE` of your own type and sells all other standard types. When blank, keeps `BLOOD_BAG_RESERVE` across combined standard bags. |
| `BLOOD_BAG_RESERVE` | `100` | Filled blood bag reserve to keep (`USER_BLOOD_TYPE` if set, or combined standard `732`–`739` bags if blank). |
| `IRRADIATED_BLOOD_RESERVE` | `5` | Reserve to keep for `Blood Bag : Irradiated` (`1012`); excess is flagged for sale. |

---

## Step 2 — Install Python & Set Up the App

1. **Install Python 3.10+:**
   - Download from [python.org/downloads](https://www.python.org/downloads/).
   - On Windows, **check "Add Python to PATH"** at the bottom of the first installer screen before clicking Install.
2. **Download / Clone the Repository:**
   - Clone or unzip this repository, then open PowerShell (Windows) or Terminal (Linux/macOS) inside the project folder.
3. **Create a Virtual Environment (`.venv`) & Install Dependencies:**
   - Create `.venv`:
     ```bash
     python -m venv .venv
     ```
   - Install requirements:
     - **Windows (PowerShell / CMD):**
       ```powershell
       .\.venv\Scripts\pip.exe install -r requirements.txt
       ```
     - **Linux / macOS:**
       ```bash
       .venv/bin/pip install -r requirements.txt
       ```
4. **Verify Setup with a Dry-Run:**
   - **Windows:**
     ```powershell
     .\.venv\Scripts\python.exe main.py --dry-run
     ```
   - **Linux / macOS:**
     ```bash
     .venv/bin/python main.py --dry-run
     ```
   - **What to check in the output:**
     - `[DRY-RUN] Discord Channel Routing:` shows each logical channel's resolved status (`dedicated`, `default`, or `fallback:urgent`).
     - `[DRY-RUN] Account Unlocks & Progression:` confirms your auto-detected `travel` method (`Standard` / `Airstrip` / `WLT`), `museum_unlocked`, `has_bazaar`, `has_display_case`, and `curfew`.
     - The final `[DRY-RUN] Summary:` line shows **`env=PASS`**, **`torn_api=PASS`**, and **`discord_embed=PASS`** (confirming your Torn API key, YATA stock fetch, and Discord webhook test embed all succeeded; gated-off features show `SKIPPED`).
5. **Start the Tracker:**
   - **Windows:**
     ```powershell
     .\.venv\Scripts\python.exe main.py
     ```
   - **Linux / macOS:**
     ```bash
     .venv/bin/python main.py
     ```
   - Running `main.py` starts the built-in **auto-reload supervisor**, which automatically restarts the worker if a crash occurs or if you edit `.env` or any `.py` file.

### Available CLI Flags
- `--dry-run`: Run one full check across `.env`, Torn API v2, YATA, and Discord (sends one startup test embed unless `--no-discord` is set), then exit.
- `--no-discord`: Disable sending any Discord webhook messages (works with `--dry-run` or live runs).
- `--set-bags COUNT`: Manually save your current Empty Blood Bag (`731`) stock count to `local_state.json` and exit.
- `--worker`: Run the polling loop directly without the auto-reload supervisor wrapper.

---

## Step 3 — Running 24/7 (Windows Task Scheduler & Cloud Hosting)

> **Important:** If you run the tracker on your home PC or laptop, **your computer must stay powered on and awake 24/7** for alerts to fire. If your PC sleeps, hibernates, or shuts down, polling stops immediately.

### Option A: Windows Task Scheduler (Auto-Start at Logon or Startup)
1. Press **Win + R**, type `taskschd.msc`, and press Enter to open **Task Scheduler**, then click **Create Task...** in the right sidebar.
2. **General tab:**
   - Name: `Torn Wealth Commander`
   - Optionally select **Run whether user is logged on or not** for headless startup (Windows will ask for your account password on save).
3. **Triggers tab:**
   - Click **New...** and set **Begin the task** to **At log on** (or **At startup**).
4. **Actions tab:**
   - Click **New...** -> Action: **Start a program**
   - **Program/script:** `C:\path\to\torn_tracker\.venv\Scripts\python.exe` *(tip: use `pythonw.exe` in the same folder instead of `python.exe` to run silently without a console window)*
   - **Add arguments:** `main.py`
   - **Start in:** `C:\path\to\torn_tracker` *(important so relative `.env` and state files resolve cleanly)*
5. **Conditions & Settings tabs:**
   - **Conditions:** Uncheck **Start the task only if the computer is on AC power** (recommended on laptops).
   - **Settings:** Uncheck **Stop the task if it runs longer than 3 days**, and check **If the task fails, restart every: `1 minute`**.

### Option B: 24/7 Cloud Hosting (Linux VPS / Oracle Cloud Always Free + `systemd`)
For true 24/7 uptime without keeping a PC running (Ranked War milestones, 60-second landing alerts, and incoming attack pings), any lightweight Ubuntu/Debian VPS (512 MB–1 GB RAM) works well. **Oracle Cloud Always Free** (`VM.Standard.E2.1.Micro`, 1 GB RAM, Ubuntu 24.04) is a **$0/month** option *(tip: upgrading your Oracle account to PAYG with a `$1` budget alert prevents 7-day idle VM reclamation while remaining `$0/month` on Always Free shapes)*.

1. **Server Prep (Timezone, 1 GB Swap, Packages & Dry-Run):**
   ```bash
   # Set local timezone so 7:00 AM sweeps and sleep curfew match your clock (e.g. Europe/London, America/New_York)
   sudo timedatectl set-timezone <Region/City>

   # Add a 1 GB swap file for stability on 1 GB Micro VMs
   sudo fallocate -l 1G /swapfile && sudo chmod 600 /swapfile && sudo mkswap /swapfile && sudo swapon /swapfile
   echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab

   # Install dependencies, clone, configure .env, and run dry-run check
   sudo apt update && sudo apt install -y git python3 python3-venv python3-pip
   git clone <YOUR_REPO_URL> ~/torn_tracker && cd ~/torn_tracker
   python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
   cp .env.example .env && nano .env && chmod 600 .env
   .venv/bin/python main.py --dry-run
   ```

2. **`systemd` Service (`/etc/systemd/system/torn-tracker.service`):**
   Run with `--worker` so `systemd` manages restarts cleanly without the local file-watcher supervisor *(replace `ubuntu` if your Linux user differs)*:
   ```bash
   sudo tee /etc/systemd/system/torn-tracker.service > /dev/null <<'EOF'
   [Unit]
   Description=Torn $2B Wealth Commander
   After=network-online.target
   Wants=network-online.target

   [Service]
   Type=simple
   User=ubuntu
   WorkingDirectory=/home/ubuntu/torn_tracker
   Environment=PYTHONUNBUFFERED=1
   ExecStart=/home/ubuntu/torn_tracker/.venv/bin/python -u /home/ubuntu/torn_tracker/main.py --worker
   Restart=always
   RestartSec=15

   [Install]
   WantedBy=multi-user.target
   EOF
   ```

3. **Day-to-Day Commands:**
   ```bash
   # Enable on boot and start immediately
   sudo systemctl daemon-reload && sudo systemctl enable --now torn-tracker

   # View live logs
   journalctl -u torn-tracker -f

   # Pull repository updates and restart
   cd ~/torn_tracker && git pull && sudo systemctl restart torn-tracker
   ```

- **Important:** **Stop your local PC instance as soon as the VPS service is running to avoid duplicate Discord alerts and doubled Torn API usage.**

---

## About the App (Features, Channel Routing & API Budget)

### Core Features
- **Progression-Aware Modes:**
  - Automatically detects **Museum unlock** (`Bachelor of History` / perk), switching cleanly between **Museum Set Mode** (`10 Points / set` strict `owned`-first completion) and **Direct Resale Mode** (`5%` Item Market fee when `has_bazaar=False` vs. `0%` Bazaar fee when `has_bazaar=True`).
  - Automatically detects **Bazaar ownership** (`bazaar.exists`) and **Display Case ownership** (`display.items` + `ENABLE_DISPLAY_CASE_ALERTS`), skipping unneeded scans/alerts on newer accounts.
  - Supports custom local sleep curfew windows (`SLEEP_START_HOUR` / `SLEEP_END_HOUR`, or disabled when equal).
- **Smart Flights (`Auto-Detected Travel Method` & Dynamic Capacity):**
  - **Auto-Detected Travel Method:** Automatically detects **Standard**, **Airstrip**, or **WLT** (`perks.property` / `perks.stock`, or manual `standard`/`airstrip`/`wlt`/`business` override via `TRAVEL_METHOD`) alongside dynamic carry capacity via `travelinventory`.
  - In **Museum Set Mode**, strictly prioritizes completing **13-item Plushie** and **11-item Flower** sets (`10 Points / set`) sorted by `(owned ascending, caps_bars, -est_profit_per_minute, roundtrip_minutes)`.
  - In **Direct Resale Mode — Museum Locked**, ranks in-stock destinations by direct resale `$/min` (deducting 5% Item Market fee unless `has_bazaar=True`).
  - Calculates **Cash-to-Carry** (`cost * travel_capacity`), filters Organized Crime & Ranked War flight conflicts, and flags flights overlapping your configured sleep curfew.
- **60-Second Pre-Landing YATA Briefing & Inbound Return Prep:**
  - Forces an immediate YATA overseas stock check `<= 60s` before landing abroad so you get **Mug Guard + Buy Now** alerts before touchdown.
  - Warns `<= 60s` before landing back in Torn with high wallet cash (`>= $1,000,000`) so you can bank or vault safely.
- **Ranked War Milestone Alerts & Smart Flight War Timer:**
  - Persists per-war milestone alerts (`matched`, `24h`, `1h` urgent, `started` urgent) across restarts in `local_state.json` and displays an active Ranked War countdown & conflict banner on Smart Flight alerts.
- **Incoming Attack Intel:**
  - Seeds existing attack logs cleanly on startup (zero historical spam) and analyzes new incoming hits using built-in **Fair Fight reverse-engineering math**, plus optional **FFScouter** and **TornStats** spy lookups.
- **Wealth, Bank & Survival Suite:**
  - `$1M` Wallet Mug Guard, `7:00 AM` local Display Case collector & mug-safe Bazaar liquidation advisor (`< $2M` daily cap or solo mode), hourly `-2%` Bazaar reprice monitor, live **City Bank vs. Stock Benefit Block ROI Advisor**, Stock dividend alerts, Weekly `$2B` City Bank ETA tracking (including Bank, Faction Vault, Stocks & Wallet), Hospital exit countdowns, Faction Chain `< 90s` emergency alerts, Blood Extraction readiness, Low Empty Blood Bags (only when in Torn), Energy/Nerve full bars, Drug & Education reminders.

### Discord Channel Routing Table

| Logical Channel | `.env` Variable | Fallback Chain | Alerts Routed Here |
| :--- | :--- | :--- | :--- |
| `urgent` | `DISCORD_WEBHOOK_URGENT` | `DISCORD_WEBHOOK_URL` | Wallet Mug Guard, Hospital Exit (`15m`/`3m`/`30s`), Chain `< 90s`, 60s Pre-Landing & Landed Abroad, OC Imminent / No-Fly, 1h Bank Heads-Up, Bank Matured |
| `travel` | `DISCORD_WEBHOOK_TRAVEL` | `DISCORD_WEBHOOK_URL` | Smart Flight picks & RW timer banner, Museum Arbitrage, Museum Sets Ready |
| `finance` | `DISCORD_WEBHOOK_FINANCE` | `DISCORD_WEBHOOK_URL` | 24h Bank Heads-Up + ROI Advisor, Weekly Wealth & `$2B` ETA, Stock Dividend Ready, Hourly Bazaar Reprice, Excess Filled Blood Bags, 7 AM Display Case & Liquidation Batch |
| `combat` | `DISCORD_WEBHOOK_COMBAT` | `DISCORD_WEBHOOK_URGENT` -> `DISCORD_WEBHOOK_URL` | Incoming Attack Intel, Ranked War Milestones (`matched`, `24h`, `1h`, `started`) |
| `status` | `DISCORD_WEBHOOK_STATUS` | `DISCORD_WEBHOOK_URL` | Energy/Nerve full bars, Drug/Education finished, Blood Draw Ready, Low Empty Blood Bags (in Torn) |
| `default` / `general` | `DISCORD_WEBHOOK_URL` | Any configured webhook if blank | Live Worker Startup & `--dry-run` Test Embeds, plus global fallback for any unconfigured channel |

### API Rate Limit & Testing
- **API Budget:** Polls Torn every `120s` for account/OC/chain state (`30s` during fast-poll hospital/landing windows) and every `600s` for market/YATA/faction war scans, averaging ~**`5.70 req/min`** under the hard **`20 req/min`** rate-limiter cap (`0` extra Torn API calls for Ranked War milestones, Cash-to-Carry, or auto-detected unlocks and travel method).
- **Offline Unit Tests (102 tests):**
  - **Windows:**
    ```powershell
    .\.venv\Scripts\python.exe -m unittest discover -s tests -v
    ```
  - **Linux / macOS:**
    ```bash
    .venv/bin/python -m unittest discover -s tests -v
    ```
