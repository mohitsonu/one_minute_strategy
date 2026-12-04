# One-Minute NIFTY ATM CE/PE Paper Strategy

A Windows-focused, safety-first paper-trading project for a one-minute NIFTY or BANKNIFTY options strategy. Shoonya supplies quotes and contract data; paper orders and fills are simulated locally.

> **Important:** This project is for testing and education. It does not guarantee profit. Options can lose the full premium paid. Paper fills can differ materially from real fills. Live order mode is disabled in the supplied configuration.

## Strategy at a glance

All times are Indian Standard Time (IST).

1. At **09:15:10**, select the nearest-expiry ATM strike.
2. Buy **1 CE lot and 1 PE lot** at the same strike and expiry.
3. At **09:15:20, 09:15:30, 09:15:40, 09:15:50, and 09:16:00**, evaluate each leg separately.
4. Add only to a leg whose current best bid is above its average filled buy price.
5. At **09:16:10**, exit every filled lot in both legs.

Dynamic paper additions use this scale:

| Gross price gain above average buy price | Requested add |
|---:|---:|
| More than 0% but below 2% | 1 lot |
| 2% to below 4% | 2 lots |
| 4% to below 6% | 3 lots |
| 6% to below 8% | 4 lots |
| 8% or more | 5 lots |

The requested quantity can be reduced or skipped by capital, risk, quote-depth, timing, or fill checks.

## Supplied risk controls

The default paper account uses **₹4,00,000** of virtual capital.

- Maximum total paid premium: **50%**, or ₹2,00,000.
- Maximum paid premium in one leg: **30%**, or ₹1,20,000.
- Maximum additions at one ten-second check: **10%**, or ₹40,000.
- New additions pause when combined open gross loss reaches **2%**, or ₹8,000.
- If both legs qualify, the budget must cover one base lot for each before extra lots are assigned to the stronger leg.
- Entry requires both initial legs to fill completely; otherwise the strategy attempts to flatten.
- A missed or late check is skipped instead of being executed outside its allowed window.
- Every run uses a process lock to prevent two strategy instances from trading simultaneously.
- The strategy attempts recovery and flattening after an interruption or order error.

The loss threshold prevents new additions; it is **not** a guaranteed stop-loss. Existing positions remain subject to the planned exit and recovery process.

## Current operating mode

The included [strategy_config.json](strategy_config.json) has:

- `paper_initial_lots: 1`
- `paper_dynamic_adds: true`
- `paper_max_add_lots_per_leg_per_check: 5`
- `paper_capital: 400000`
- `live_trading_enabled: false`

Paper mode sends no broker orders. The separate live-order path remains deliberately disabled and requires additional broker authorization and an Algo ID.

## Requirements

- Windows 10 or 11.
- Python 3.11 or newer recommended.
- A Shoonya account with market-data/API access.
- A companion Shoonya project containing:
  - `shoonya_auth.py`
  - `expiry_resolver.py`
  - `totp_time.py`
  - a private `.env` file with the credentials expected by that project

The companion project is intentionally not included because it contains account-specific authentication code and secrets.

## Installation

From PowerShell in this repository:

```powershell
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

By default, `strategy_config.json` expects the companion project in a sibling folder named `SHOONYA PAPER`:

```text
parent-folder\
├── this-repository\
└── SHOONYA PAPER\
```

For another location, set the environment variable before running:

```powershell
$env:SHOONYA_PROJECT_DIR = 'C:\path\to\your\shoonya-project'
```

To save it for future Windows sessions:

```powershell
[Environment]::SetEnvironmentVariable(
    'SHOONYA_PROJECT_DIR',
    'C:\path\to\your\shoonya-project',
    'User'
)
```

Relative `broker_project` values are resolved from the directory containing `strategy_config.json`. `SHOONYA_PROJECT_DIR` overrides that setting.

## Validate before a session

This checks configuration and required companion files. It does not log in or place orders.

```powershell
.\.venv\Scripts\python.exe .\run_strategy.py --check
```

Expected strategy summary:

```text
buy 1 lot each ... dynamically add 1-5 lots ... exit 09:16:10 IST
```

## Running paper mode

For the scheduled session, start before **09:10:10 IST**:

```powershell
.\.venv\Scripts\python.exe .\run_strategy.py --paper
```

Or double-click [START_STRATEGY.bat](START_STRATEGY.bat).

For a separate one-minute practice session during market hours:

```powershell
.\.venv\Scripts\python.exe .\run_strategy.py --paper --test-now
```

Or double-click [TEST_NOW.bat](TEST_NOW.bat). A practice run cannot recreate the missed 09:15 market and refuses to start if a paper position is not flat.

The batch files use, in order:

1. `STRATEGY_PYTHON`, if set;
2. this repository's `.venv`;
3. the companion project's `.venv` as a backward-compatible fallback.

## Optional automatic start

Run PowerShell as the same Windows user who will remain signed in:

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\INSTALL_AUTO_START.ps1
```

This registers and starts a per-user scheduled task named `Opening Straddle Paper Strategy`. Set `STRATEGY_TASK_NAME` first if a different name is required.

## Trade records and CSV files

Local state is written under `runtime\`. This repository intentionally allows reviewed CSV reports to be versioned, while order JSON, session state, event logs, WebSocket diagnostics, locks, and other runtime files remain excluded.

### Paper mode

- `runtime\paper\trades-YYYY-MM-DD.csv`: one row per filled paper order, in fill-time order.
- `runtime\paper\leg-summary-YYYY-MM-DD.csv`: one completed-leg summary row per CE or PE leg.
- `runtime\paper\paper-orders-YYYY-MM-DD.json`: durable simulated order history.
- `runtime\paper\session-*.json`: detailed session state and risk decisions.
- `runtime\paper\events-*.jsonl`: chronological strategy events.

CSV price columns are explicit:

- `buy_price` is populated only on BUY rows.
- `sell_price` is populated only on SELL rows.
- `average_buy_price_for_sell` records the paper cost basis used for realized P&L.
- `fill_price` remains for compatibility.

Repair paper CSVs from durable order history without logging in:

```powershell
.\.venv\Scripts\python.exe .\run_strategy.py --rebuild-csv
```

### Read-only live/account exports

Export today's algo fills without placing orders:

```powershell
.\.venv\Scripts\python.exe .\run_strategy.py --export-live-csv
```

Export all current-day Shoonya account fills, including manual trades:

```powershell
.\.venv\Scripts\python.exe .\run_strategy.py --export-account-csv
```

Shoonya Trade Book is current-day data, so export on the same trading day.

## Isolated WebSocket test

The production strategy currently uses its established REST quote path. The WebSocket probe is separate and read-only:

```powershell
.\.venv\Scripts\python.exe .\websocket_probe.py --headless --duration 20
```

Or double-click [TEST_WEBSOCKET.bat](TEST_WEBSOCKET.bat). Results are saved under `runtime\websocket_probe\`. Outside market hours, receiving snapshots with no changing ticks is normal.

## Tests

The test suite uses fakes and temporary directories; it sends no broker orders.

```powershell
.\.venv\Scripts\python.exe -m unittest test_strategy test_websocket_probe -q
```

## Repository map

| Path | Purpose |
|---|---|
| `strategy.py` | Strategy rules, dynamic sizing, risk allocation, recovery, and exits |
| `paper_broker.py` | Local paper-order and depth-based fill simulator |
| `shoonya_broker.py` | Shoonya REST adapter |
| `run_strategy.py` | Command-line entry point and CSV coordination |
| `paper_trade_log.py` | Replayable paper fill ledger |
| `live_trade_log.py` | Read-only Shoonya Trade Book CSV exports |
| `trusted_clock.py` | Network-time clock anchored to a monotonic timer |
| `websocket_probe.py` | Isolated read-only feed test |
| `auto_runner.py` | Weekday scheduled-session supervisor |
| `strategy_config.json` | Strategy and risk configuration |
| `strategy_guide.html` | Printable plain-English strategy guide source |
| `One_Minute_CE_PE_Strategy_Guide.pdf` | Generated strategy guide |

## Sharing safely

Never share `.env`, access tokens, OAuth caches, account identifiers, or unreviewed runtime files. This repository includes paper CSV reports by request; they expose trade symbols, prices, quantities, and timestamps, so inspect them before making a repository public.

Create a sanitized ZIP with:

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\BUILD_SHARE_PACKAGE.ps1
```

The script excludes credentials, virtual environments, caches, non-CSV runtime records, editor settings, and previous release archives. Reviewed CSV reports are included.

## Limitations

- Displayed quotes do not guarantee fills.
- Multi-lot paper orders use visible depth from up to five levels and may partially fill or cancel.
- Real execution includes latency, slippage, brokerage, taxes, and exchange charges not included in gross paper P&L.
- The strategy has only five add checks and a one-minute planned holding period; network or order issues can delay the actual exit.
- Profitability must be evaluated over many sessions. A profitable CSV from one day is not evidence of a reliable edge.

The detailed printable explanation is available in [One_Minute_CE_PE_Strategy_Guide.pdf](One_Minute_CE_PE_Strategy_Guide.pdf).
