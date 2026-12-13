# Webull US Auto Take-Profit

Places your take-profit sell for you. Each time a single-leg option **buy** fills on Webull US, it places a **sell-to-close limit** for the newly filled contracts at your average fill price plus a fixed dollar amount per contract.

Example: buy 40 contracts at 3.50 with a $10-per-contract take-profit and it places SELL 40 at 3.60.

It runs on your own computer while you trade, using Webull's official OpenAPI and Python SDK. It covers option buys from any device, since it watches the account, not the app.

> **Disclaimer.** Unofficial personal project, shared as is, with no warranty. Not affiliated with, endorsed by or supported by Webull. This is not financial advice. In live mode it places real orders on your account. You are responsible for every order it places.

## Safety defaults

- **Dry-run first.** It starts in dry-run, printing the sell it *would* place. Real orders start only when you type `live`.
- **No stop-loss.** It never places one. If the price falls, only your take-profit is working.
- **DAY orders.** An unfilled take-profit expires at the close and is not placed again.
- **Only new fills.** Fills that existed when it started are ignored, so a restart never sells positions you manage yourself. Fills while it is stopped never get a take-profit later.
- **Brackets left alone.** Buys with their own exits (OTO/OCO/OTOCO), spreads, stocks and sells are ignored.
- **One sell per fill.** A persisted ledger and deterministic order IDs prevent duplicate sells. The ledger is written *before* the sell is sent, so a crash can skip a sell but never double one.
- **Unclear errors are not resent.** If a request times out, it logs a warning to check Webull instead of retrying blindly.

## Setup

1. Have a Webull US brokerage account with options trading enabled.
2. Apply for OpenAPI access on webull.com (OpenAPI Management, then My Applications), register an app with **Trading** permission, and generate an App Key and Secret.
3. Install Python 3.10 or newer, then:
   ```
   pip install -r requirements.txt
   ```
4. Run once to create `config.ini` from the template:
   ```
   python autotp_us.py
   ```
5. Put your App Key and Secret in `config.ini`. Set `environment` to `production` for your real account (keys from the website are production keys; the sandbox is a separate environment).
6. Test the connection:
   ```
   python autotp_us.py --check
   ```
   The first time, Webull asks you to approve 2FA in the app or by text. Approve it within 5 minutes.

## Run

```
python autotp_us.py
```

Leave the window open while you trade. Your computer must stay awake (set sleep to Never while the market is open).

| Command | What it does |
|---|---|
| `tp 20` | Take-profit of $20 per contract ($0.20 above fill). Range $1 to $1,000. Saved. |
| `status` | Mode, take-profit, and counts of placed, failed and dry-run sells |
| `pause` / `resume` | Stop or restart placing take-profits. Fills while paused are skipped, not queued. |
| `live` / `dry` | Real sells or dry-run, from the next fill. Saved to `config.ini`. |
| `quit` | Stop. Sells already placed stay open in Webull. |

## How it works

1. Every ~1.1 seconds it polls your open orders and your recent order history, taking turns so each endpoint stays under Webull's 2 calls per 2 seconds.
2. It parses single-leg option buys with filled quantity and average price.
3. A ledger tracks how many contracts of each buy already have a sell, so only newly filled contracts get one. Partial fills get one sell per batch, priced from that batch's own average.
4. It prices the sell as fill + take-profit, rounded **up** to a valid tick: 1 cent for SPY/QQQ/IWM, 1 cent under $3 and 5 cents from $3 for other options, 5 and 10 cents for index options (SPX, SPXW, NDX and similar).
5. It places a DAY limit SELL_TO_CLOSE. If Webull refuses the price, it retries on a coarser tick, up to four tries, then reports that you must place that sell yourself.

## Configuration

`config.ini` (copied from `config.example.ini`):

| Section | Setting | Default | Meaning |
|---|---|---|---|
| `[webull]` | `app_key`, `app_secret` | blank | Your API credentials. Keep private. |
| | `account_id` | blank | Leave blank with one account. |
| | `environment` | `sandbox` | `production` for your real account. |
| `[take_profit]` | `dollars_per_contract` | `10` | Take-profit per contract. |
| | `mode` | `dry-run` | `dry-run` or `live`. |
| | `symbols` | blank | Limit to these underlyings, e.g. `SPY, QQQ`. Blank means all. |
| | `rounding` | `up` | `up` or `nearest`. |
| `[advanced]` | `poll_seconds` | `1.1` | Minimum 1.1 (rate limit). |

## Keep your secrets out of Git

`config.ini` holds your keys and `conf/token.txt` holds your Webull login token. Both are in `.gitignore`. Never commit them. If a key ever reaches a public repo, reset it immediately in Webull's API Management page.

## Tests

```
python -m unittest -v
```

21 tests run against a fake broker, with no network and no keys. They cover pricing and ticks, parsing, partial fills, duplicate fills, restart behaviour, pause, symbol filters, refusals and retries, unclear errors, and the history-format fallback.

## Limitations

- Runs only while its window is open on an awake computer.
- Single-leg option buys only.
- No stop-loss, no trailing take-profit, no re-placing after the close.
- No holiday calendar.
- Response field names come from Webull's documentation. Test with **one contract** in dry-run, then live, before trusting it.
- A new take-profit applies to the next fills only, not sells already placed.

## License

[MIT](LICENSE). You may use, copy, modify and share this code under that license. It comes with no warranty. Trading involves risk, and you alone are responsible for any orders placed with it.
