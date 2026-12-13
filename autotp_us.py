"""Auto take-profit for Webull US options (original implementation).

When a single-leg option BUY fills, place a SELL_TO_CLOSE limit for the newly
filled contracts at (average fill + take-profit per contract).

Safety defaults: dry-run unless config says live, only fills that happen after
start, one sell per fill batch (ledger), no stop-loss, DAY orders only.

Built on Webull's official OpenAPI (webull-openapi-python-sdk). Test in the
sandbox environment first. Response shapes marked VERIFY were taken from the
docs, not from live responses.
"""
from __future__ import annotations

import argparse
import configparser
import hashlib
import json
import logging
import sys
import threading
import time
from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Iterable, Optional, Protocol

log = logging.getLogger("autotp_us")

CENT = Decimal("0.01")
NICKEL = Decimal("0.05")
DIME = Decimal("0.10")
MULTIPLIER = Decimal(100)

# ----------------------------------------------------------------- config

@dataclass
class Settings:
    app_key: str = ""
    app_secret: str = ""
    account_id: str = ""
    environment: str = "sandbox"          # sandbox | production
    tp_per_contract: Decimal = Decimal(10)  # dollars per contract
    mode: str = "dry-run"                 # dry-run | live
    symbols: tuple = ()                   # empty = every underlying
    rounding: str = "up"                  # up | nearest
    poll_seconds: float = 1.1
    penny_all: tuple = ("SPY", "QQQ", "IWM")
    coarse: tuple = ("SPX", "SPXW", "NDX", "NDXP", "RUT", "RUTW", "VIX", "VIXW")


def _split(s: str) -> tuple:
    return tuple(x.strip().upper() for x in s.split(",") if x.strip())


def load_settings(path: Path) -> Settings:
    cp = configparser.ConfigParser()
    cp.read(path)
    g = lambda sec, key, d="": cp.get(sec, key, fallback=d).strip()
    s = Settings(
        app_key=g("webull", "app_key"),
        app_secret=g("webull", "app_secret"),
        account_id=g("webull", "account_id"),
        environment=g("webull", "environment", "sandbox").lower(),
        tp_per_contract=Decimal(g("take_profit", "dollars_per_contract", "10")),
        mode=g("take_profit", "mode", "dry-run").lower(),
        symbols=_split(g("take_profit", "symbols")),
        rounding=g("take_profit", "rounding", "up").lower(),
        poll_seconds=max(1.1, float(g("advanced", "poll_seconds", "1.1"))),
    )
    if g("advanced", "penny_all_prices"):
        s.penny_all = _split(g("advanced", "penny_all_prices"))
    if g("advanced", "coarse_ticks"):
        s.coarse = _split(g("advanced", "coarse_ticks"))
    if s.mode not in ("dry-run", "live"):
        raise ValueError("mode must be dry-run or live")
    if not (Decimal(1) <= s.tp_per_contract <= Decimal(1000)):
        raise ValueError("dollars_per_contract must be between 1 and 1000")
    return s


def save_setting(path: Path, section: str, key: str, value: str) -> None:
    cp = configparser.ConfigParser()
    cp.read(path)
    if not cp.has_section(section):
        cp.add_section(section)
    cp.set(section, key, value)
    with open(path, "w") as f:
        cp.write(f)

# ----------------------------------------------------------------- pricing

def tick_for(symbol: str, price: Decimal, s: Settings) -> Decimal:
    sym = symbol.upper()
    if sym in s.penny_all:
        return CENT
    if sym in s.coarse:
        return NICKEL if price < 3 else DIME
    return CENT if price < 3 else NICKEL


def round_to_tick(price: Decimal, tick: Decimal, mode: str) -> Decimal:
    mode_ = ROUND_CEILING if mode == "up" else ROUND_HALF_UP
    return ((price / tick).quantize(Decimal(1), rounding=mode_)) * tick


def target_price(symbol: str, fill: Decimal, s: Settings, coarser: int = 0) -> Decimal:
    """Fill + take-profit, snapped to a valid tick. `coarser` bumps the tick
    on retries for symbols not known to be penny-priced."""
    raw = fill + s.tp_per_contract / MULTIPLIER
    tick = tick_for(symbol, raw, s)
    if coarser and symbol.upper() not in s.penny_all:
        tick = DIME if coarser >= 2 else max(tick, NICKEL)
    px = round_to_tick(raw, tick, s.rounding)
    # a "nearest" tick can land at or below the fill; never allow that
    return px if px > fill else px + tick

# ----------------------------------------------------------------- model

@dataclass(frozen=True)
class OptionBuy:
    client_order_id: str
    underlying: str
    strike: str
    expiry: str          # YYYY-MM-DD
    option_type: str     # CALL | PUT
    filled_qty: int
    avg_price: Decimal


def _dec(x) -> Optional[Decimal]:
    try:
        return Decimal(str(x))
    except Exception:
        return None


def parse_buys(payload) -> list[OptionBuy]:
    """Pull single-leg option BUY orders with fills out of a list-orders
    response. Shape per docs: data -> group -> orders -> legs (VERIFY live)."""
    groups = payload.get("data", payload) if isinstance(payload, dict) else payload
    out: list[OptionBuy] = []
    for grp in groups or []:
        if grp.get("combo_type", "NORMAL") != "NORMAL":
            continue  # bracket/OTO/OCO orders keep their own exits
        for o in grp.get("orders", []) or []:
            if o.get("instrument_type") != "OPTION" or o.get("side") != "BUY":
                continue
            if o.get("option_strategy", "SINGLE") != "SINGLE":
                continue
            legs = o.get("legs") or []
            if len(legs) != 1:
                continue
            qty = _dec(o.get("filled_quantity"))
            px = _dec(o.get("filled_price"))
            if not qty or qty <= 0 or px is None:
                continue
            leg = legs[0]
            out.append(OptionBuy(
                client_order_id=str(o["client_order_id"]),
                underlying=str(o.get("symbol", leg.get("symbol", ""))).upper(),
                strike=str(leg["strike_price"]),
                expiry=str(leg["option_expire_date"]),
                option_type=str(leg["option_type"]).upper(),
                filled_qty=int(qty),
                avg_price=px,
            ))
    return out


def build_sell(buy: OptionBuy, qty: int, price: Decimal, client_order_id: str) -> dict:
    leg = {"side": "SELL", "quantity": str(qty), "symbol": buy.underlying,
           "strike_price": buy.strike, "option_expire_date": buy.expiry,
           "option_type": buy.option_type, "instrument_type": "OPTION", "market": "US"}
    return {
        "combo_type": "NORMAL", "client_order_id": client_order_id,
        "symbol": buy.underlying, "instrument_type": "OPTION", "market": "US",
        "order_type": "LIMIT", "limit_price": format(price, "f"),
        "quantity": str(qty), "option_strategy": "SINGLE", "side": "SELL",
        "time_in_force": "DAY", "entrust_type": "QTY",
        "position_intent": "SELL_TO_CLOSE", "legs": [leg],
    }


def sell_id(buy_id: str, cum_qty: int, retry: int = 0) -> str:
    """Deterministic, <=32 chars: same buy + same fill count -> same ID."""
    h = hashlib.sha1(f"{buy_id}:{cum_qty}".encode()).hexdigest()[:26]
    return f"tp{h}{'' if not retry else 'r' + str(retry)}"[:32]

# ----------------------------------------------------------------- ledger

class Ledger:
    """buy client_order_id -> {qty: contracts already covered,
    notional: sum(qty*price) of covered contracts}. Persisted as JSON."""

    def __init__(self, path: Optional[Path] = None):
        self.path = path
        self.data: dict[str, dict] = {}
        if path and path.exists():
            self.data = json.loads(path.read_text())

    def covered(self, buy_id: str) -> tuple[int, Decimal]:
        d = self.data.get(buy_id)
        return (d["qty"], Decimal(d["notional"])) if d else (0, Decimal(0))

    def record(self, buy_id: str, qty: int, notional: Decimal) -> None:
        self.data[buy_id] = {"qty": qty, "notional": str(notional)}
        self._flush()

    def _flush(self) -> None:
        if self.path:
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.data))
            tmp.replace(self.path)

# ----------------------------------------------------------------- broker

class Broker(Protocol):
    def list_recent_buys(self) -> list[OptionBuy]: ...
    def place_sell(self, order: dict) -> tuple[bool, str]: ...


class RateLimited(Exception):
    pass


class WebullBroker:
    """Thin wrapper over the official SDK. Open-orders and history take turns,
    so each endpoint stays under 2 calls / 2 seconds."""

    HOSTS = {"production": "api.webull.com", "sandbox": "api.sandbox.webull.com"}

    def __init__(self, s: Settings):
        from webull.core.client import ApiClient
        from webull.trade.trade_client import TradeClient
        self.api = ApiClient(s.app_key, s.app_secret, "us")
        self.api.add_endpoint("us", self.HOSTS[s.environment])
        self.tc = TradeClient(self.api)
        self.account_id = s.account_id or self._pick_account()
        self._turn = 0

    def _pick_account(self) -> str:
        res = self.tc.account_v2.get_account_list()
        body = res.json()
        accts = body.get("data", body) if isinstance(body, dict) else body  # VERIFY
        ids = [a["account_id"] for a in accts]
        if len(ids) != 1:
            raise SystemExit(f"Set account_id in config.ini. Found: {ids}")
        return ids[0]

    _hist_ok: Optional[int] = None  # index of the history variant that worked

    def _history_variants(self):
        """Webull rejected one timestamp format, so try several and keep the
        first that works. Last resort: the older date-based call."""
        now = time.time()
        start, end = now - 1800, now + 3600
        z = lambda t: time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(t))
        colon = lambda t: time.strftime("%Y-%m-%dT%H:%M:%S.000+00:00", time.gmtime(t))
        ov3, acct = self.tc.order_v3, self.account_id
        return [
            lambda: ov3.list_order_history(acct, start_time=z(start), end_time=z(end)),
            lambda: ov3.list_order_history(acct, start_time=colon(start), end_time=colon(end)),
            lambda: ov3.get_order_history(acct, page_size=50),
        ]

    def _fetch_history(self):
        variants = self._history_variants()
        order = ([self._hist_ok] if self._hist_ok is not None
                 else range(len(variants)))
        last: Exception = RuntimeError("no history variant")
        for i in order:
            try:
                res = variants[i]()
            except Exception as e:  # noqa: BLE001
                last = e
                if self._hist_ok is not None:
                    raise
                continue
            if res.status_code == 200:
                if self._hist_ok is None:
                    self._hist_ok = i
                    log.info("order history works with variant %d", i + 1)
                return res
            last = RuntimeError(f"history HTTP {res.status_code}: {res.text[:200]}")
        raise last

    def list_recent_buys(self) -> list[OptionBuy]:
        self._turn ^= 1
        if self._turn:
            res = self.tc.order_v3.list_order_open(self.account_id)
        else:
            res = self._fetch_history()
        if res.status_code == 429:
            raise RateLimited()
        if res.status_code != 200:
            raise RuntimeError(f"order list HTTP {res.status_code}: {res.text[:200]}")
        return parse_buys(res.json())

    def place_sell(self, order: dict) -> tuple[bool, str]:
        res = self.tc.order_v3.place_order(self.account_id, [order])
        if res.status_code == 200:
            return True, "ok"
        if res.status_code == 429:
            raise RateLimited()
        return False, f"HTTP {res.status_code}: {res.text[:200]}"

# ----------------------------------------------------------------- engine

class Engine:
    def __init__(self, broker: Broker, s: Settings, ledger: Ledger):
        self.b, self.s, self.ledger = broker, s, ledger
        self.paused = False
        self.stats = {"placed": 0, "failed": 0, "dry": 0}
        self._lock = threading.Lock()

    def baseline(self) -> None:
        """Mark every fill that already exists as covered, so a restart never
        sells positions you manage yourself."""
        for b in self.b.list_recent_buys():
            if b.client_order_id not in self.ledger.data:
                self.ledger.record(b.client_order_id, b.filled_qty,
                                   b.filled_qty * b.avg_price)

    def tick(self) -> None:
        for buy in self.b.list_recent_buys():
            self.handle(buy)

    def handle(self, buy: OptionBuy) -> None:
        if self.s.symbols and buy.underlying not in self.s.symbols:
            return
        with self._lock:
            done_qty, done_notional = self.ledger.covered(buy.client_order_id)
            new_qty = buy.filled_qty - done_qty
            if new_qty <= 0:
                return
            if self.paused:
                # skipped, not queued
                self.ledger.record(buy.client_order_id, buy.filled_qty,
                                   buy.filled_qty * buy.avg_price)
                log.info("paused: skipped %s x%d", buy.client_order_id, new_qty)
                return
            batch_avg = (buy.filled_qty * buy.avg_price - done_notional) / new_qty
            if batch_avg <= 0:
                return
            # Record BEFORE placing: a crash can only skip a sell, never double it.
            self.ledger.record(buy.client_order_id, buy.filled_qty,
                               buy.filled_qty * buy.avg_price)
            self._sell(buy, new_qty, batch_avg)

    def _sell(self, buy: OptionBuy, qty: int, avg: Decimal) -> None:
        desc = f"{buy.underlying} {buy.expiry} {buy.strike} {buy.option_type}"
        for attempt in range(4):
            px = target_price(buy.underlying, avg, self.s, coarser=attempt)
            order = build_sell(buy, qty, px, sell_id(buy.client_order_id, buy.filled_qty, attempt))
            if self.s.mode == "dry-run":
                self.stats["dry"] += 1
                log.info("DRY RUN, would place: SELL %d %s at %s (buy avg %s)", qty, desc, px, avg)
                return
            try:
                ok, msg = self.b.place_sell(order)
            except RateLimited:
                time.sleep(2)
                continue
            except Exception as e:  # noqa: BLE001 - unknown outcome, do not resend blindly
                self.stats["failed"] += 1
                log.error("UNCLEAR result for %s (%s). CHECK WEBULL before retrying.", desc, e)
                return
            if ok:
                self.stats["placed"] += 1
                log.info("PLACED: SELL %d %s at %s", qty, desc, px)
                return
            log.warning("refused (%s), retrying on a coarser tick", msg)
            time.sleep(0.4 * (attempt + 1))
        self.stats["failed"] += 1
        log.error("GAVE UP on %s x%d. Place this sell yourself.", desc, qty)

# ----------------------------------------------------------------- console

def console(engine: Engine, cfg_path: Path, stop: threading.Event) -> None:
    help_ = "tp N | status | pause | resume | live | dry | quit"
    for line in sys.stdin:
        cmd = line.strip().lower().split()
        if not cmd:
            continue
        try:
            if cmd[0] == "tp" and len(cmd) == 2:
                v = Decimal(cmd[1].lstrip("$"))
                if not Decimal(1) <= v <= Decimal(1000):
                    raise ValueError("1 to 1000")
                engine.s.tp_per_contract = v
                save_setting(cfg_path, "take_profit", "dollars_per_contract", str(v))
                print(f"take-profit ${v} per contract (next fills)")
            elif cmd[0] in ("live", "dry"):
                engine.s.mode = "live" if cmd[0] == "live" else "dry-run"
                save_setting(cfg_path, "take_profit", "mode", engine.s.mode)
                print(f"mode: {engine.s.mode} (next fills)")
            elif cmd[0] == "pause":
                engine.paused = True; print("paused")
            elif cmd[0] == "resume":
                engine.paused = False; print("resumed")
            elif cmd[0] == "status":
                print(engine.s.mode, f"tp=${engine.s.tp_per_contract}",
                      "paused" if engine.paused else "running", engine.stats)
            elif cmd[0] == "quit":
                stop.set(); return
            else:
                print(help_)
        except Exception as e:  # noqa: BLE001
            print("error:", e)

# ----------------------------------------------------------------- main

def main(argv: Optional[Iterable[str]] = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="config.ini")
    ap.add_argument("--check", action="store_true", help="connect, list buys, exit")
    a = ap.parse_args(argv)
    cfg = Path(a.config)
    if not cfg.exists():
        cfg.write_text(Path(__file__).with_name("config.example.ini").read_text())
        print(f"Created {cfg}. Add your App Key and Secret, then run again.")
        return 0
    s = load_settings(cfg)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s",
                        handlers=[logging.StreamHandler(),
                                  logging.FileHandler("autotp_us.log")])
    broker = WebullBroker(s)
    engine = Engine(broker, s, Ledger(Path("ledger.json")))
    engine.baseline()
    log.info("env=%s mode=%s tp=$%s/contract symbols=%s",
             s.environment, s.mode, s.tp_per_contract, s.symbols or "all")
    if a.check:
        return 0
    stop = threading.Event()
    threading.Thread(target=console, args=(engine, cfg, stop), daemon=True).start()
    while not stop.is_set():
        try:
            engine.tick()
        except RateLimited:
            time.sleep(2)
        except Exception as e:  # noqa: BLE001
            log.error("poll error: %s", e)
        stop.wait(s.poll_seconds)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
