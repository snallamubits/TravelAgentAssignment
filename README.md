# ✈️ Flight Deal Tracker (open-source, Windows-first)

Tracks Google Flights for **multi-stop (≥ 2 stops)** fares from your home airport and nearby
Canadian/US airports. It enforces a maximum layover per stop, a price ceiling and an evening
departure window, keeps price history in SQLite, and emails you when a new fare qualifies.
It uses no paid APIs and no API keys.

```
TravekAgent/
├── app.py                    Streamlit UI (dashboard, nearby-origin suggester, results, trends, email)
├── airport_suggester.py      Offline Haversine + two-tier CA/US hub recommender (airportsdata)
├── scraper.py                Google Flights fetcher/parser + stop/layover/price/time rules
├── worker.py                 Standalone APScheduler background worker
├── notifier.py               HTML email alerts (smtplib + email.mime)
├── database.py               SQLite schema, config persistence, alert de-duplication
├── requirements.txt
├── setup.ps1                 One-time setup (venv + deps + Chromium)
├── start_ui.bat              Double-click: open the UI
├── start_worker.bat          Double-click: run the background worker in a window
├── register_worker_task.ps1  Run the worker silently at every log-on (Task Scheduler)
├── .env.example              SMTP settings template
├── Dockerfile / docker-compose.yml   Optional Docker setup
├── data/flights.db           (created automatically) config, price history, alerted fares
└── logs/worker.log           (created automatically)
```

---

## 1. Setup (PowerShell)

Requires **Python 3.10+** ([python.org](https://www.python.org/downloads/); tick *"Add python.exe to PATH"*).

```powershell
cd "E:\My Apps\TravekAgent"

# Option A: one command
powershell -ExecutionPolicy Bypass -File .\setup.ps1

# Option B: step by step
python -m venv venv
.\venv\Scripts\Activate.ps1          # if blocked: Set-ExecutionPolicy -Scope CurrentUser RemoteSigned
python -m pip install --upgrade pip
pip install -r requirements.txt
python -m playwright install chromium   # headless browser used to load Google Flights
copy .env.example .env
```

## 2. Run

| What | How |
|---|---|
| UI | double-click **`start_ui.bat`**, which opens http://localhost:8501 |
| Background worker | double-click **`start_worker.bat`** (keep the window open), or use Task Scheduler (section 4) |
| One search from the command line | `venv\Scripts\python worker.py --once` |

The UI and the worker are separate processes that share `data/flights.db`. When you save
settings in the UI, the worker picks them up within 30 seconds. **Run Search Now** runs a
search inside the UI with a progress bar. **Ask worker to run now** hands the search to the
background worker, so you can close the tab.

## 3. Using the UI

1. **Sidebar:** set your home airport, destinations (default MAA + BLR), round-trip or
   multi-city (open-jaw: fly into MAA, return from BLR), minimum stops (default ≥ 2;
   the toggle relaxes it), outbound date and departure window (default after 17:00), return
   window (default Sep 1–7), maximum layover (default < 6 h) and maximum price
   (default < 2,000 CAD). Click **Save parameters**.
2. **📍 Nearby Origins:** shows Tier 1 (driving distance, ≤ 4.5 h) and Tier 2 (positioning
   hubs, ≤ 800 km), ranked by total route distance Home → hub → destination. Tick the
   airports you want, add custom IATA codes, then click **Save origin selection**.
   - Drive times are estimated offline from straight-line distance. Click **Refine with real
     road times (OSRM)** once to get actual road times from the free, open-source OSRM
     router. This matters around the Great Lakes, where straight-line distance ignores the
     drive around Lake Erie or Ontario. The results are cached for 90 days.
3. **📋 Results:** a sortable table with origin, airlines, stops, each layover city and
   duration, travel time, price and a Google Flights link. You can export it to CSV.
4. **📈 Price Trends:** the cheapest compliant fare per route over time, plus the cheapest
   fare per origin.
5. **✉️ Email & Worker:** SMTP settings (saved to `.env`), **Send Test Email**, worker
   status, recent runs and the log.

## 4. Run the worker silently at start-up (Task Scheduler)

**Script (recommended):**

```powershell
powershell -ExecutionPolicy Bypass -File .\register_worker_task.ps1          # register + start
powershell -ExecutionPolicy Bypass -File .\register_worker_task.ps1 -Remove  # unregister
```

This registers a task called `FlightDealTrackerWorker`. It runs `venv\Scripts\pythonw.exe worker.py`,
which has no console window, one minute after you log on. It restarts on failure and only ever runs
one instance. Output goes to `logs\worker.log`.

**Manual (GUI):**

1. Open **Task Scheduler**, then **Create Task…** (not "Basic Task").
2. **General** tab: name it `FlightDealTrackerWorker` and select *Run only when user is logged on*.
3. **Triggers** tab: **New…**, *At log on*, your user, and *Delay task for: 1 minute*.
4. **Actions** tab: **New…**, *Start a program*:
   - Program: `E:\My Apps\TravekAgent\venv\Scripts\pythonw.exe`
   - Arguments: `worker.py`
   - Start in: `E:\My Apps\TravekAgent`
5. **Settings** tab: tick *If the task fails, restart every 5 minutes*, untick *Stop the task
   if it runs longer than…*, and set *If the task is already running: Do not start a new
   instance*.
6. Click OK, then right-click the task and choose **Run**. The UI header should turn green within 30 s.

(*Run whether user is logged on or not* also works, but Windows will ask for your password.)

## 5. Gmail App Password (free SMTP)

Gmail won't accept your normal password over SMTP. You need an App Password:

1. Turn on **2-Step Verification**: https://myaccount.google.com/security, then *2-Step Verification*.
2. Open https://myaccount.google.com/apppasswords. If the page is missing, 2-Step isn't on yet, or a
   Workspace admin has disabled App Passwords.
3. Enter a name (e.g. `Flight Tracker`) and click **Create**.
4. Copy the 16-character password. The spaces don't matter.
5. In the UI's **✉️ Email & Worker** tab (or in `.env`), enter:
   - Host `smtp.gmail.com`, Port `587`, Security `starttls`
   - Username: your full Gmail address. Password: the App Password.
   - From: your Gmail address. To: one or more addresses, comma-separated.
6. Click **Send Test Email**. Check your spam folder the first time and mark the email *Not spam*.

Other providers: Outlook.com uses `smtp-mail.outlook.com:587` (starttls). Port `465` uses `ssl`.

## 6. How the data is fetched (and its limits)

- `scraper.py` builds Google Flights' public `tfs` search URL (the same protobuf format as the
  MIT-licensed *fast-flights* project, encoded in ~30 lines with no dependency). It loads the
  page in **headless Chromium (Playwright)** because Google renders results with JavaScript,
  and clicks **"View more flights"**, since most 2+-stop itineraries are hidden behind it.
  It then reads each result's accessibility label, which gives airlines, stops, each
  layover's airport and duration, times, total duration and price.
- **Politeness:** a random 4–9 s delay between queries (configurable), retries with
  exponential back-off, one browser reused for the whole run, and a fresh browser context
  and user agent for each query.
- **Bot checks:** if Google shows its "unusual traffic" page, the run **stops immediately**
  and is recorded as `blocked`. The next scheduled run tries again. To avoid this, keep
  queries per run modest (the dashboard shows the count), check every 2nd return day, and
  keep the interval at 4 h or more. Shared office or VPN IPs get flagged faster than home
  connections.
- **Round trips:** Google lists outbound flights with the round-trip total price. The return
  flight is only chosen on Google's next page. With *Verify return leg* on, the tracker runs
  one extra one-way search to confirm that a return with ≥ 2 stops and short layovers exists
  on that date, and records the best one in the alert. It confirms such a return exists; it
  does not bind that exact flight to the fare.
- **Corporate proxies:** `HTTP(S)_PROXY` is picked up and passed to Chromium automatically.
- If Google changes its page layout, parsing may return nothing. The page is then saved to
  `logs/last_unparsed.html` so the regexes in `scraper.py` can be updated.
- Use this for personal tracking at low volume, and respect Google's Terms of Service.

## 7. Docker (optional)

```bash
cp .env.example .env      # fill in SMTP settings
docker compose up -d --build
# UI: http://localhost:8501   ·   worker runs as a second container sharing ./data
```
