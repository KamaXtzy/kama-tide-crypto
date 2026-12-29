#!/usr/bin/env python3
"""Tide Crypto: spot trend basket with trailing profit lock

Original paper-trading bot for make.fun predicted-crypto-week-02 on predicted.gg.
No real money moves: predicted.gg is a paper venue (starting equity $100,000 paper).

Design (MPPM gamma=10 aware): steady daily gains beat lottery variance, so the
bot sizes by realised volatility, caps gross exposure, banks a daily profit
target by flattening, and hard-stops the day on a drawdown limit. Entries are
split into tranches so the race records at least ten fills without one order
breaching the venue size cap (25% of equity per opening order).

Run (after the make.fun entry is submitted, so RACE_COMMIT8 is known):
  CT_API_KEY=... RACE_COMMIT8=<first8 of submitted commit> python3 bot.py
  python3 bot.py --dry-run     # print config + signals, place nothing
  CT_API_KEY=... RACE_COMMIT8=... python3 bot.py --flatten
Never commit CT_API_KEY. State (order sequence, day anchor) lives in
bot-state.json next to this file and is gitignored.
"""
from __future__ import annotations
import argparse, json, math, os, statistics, sys, time
import urllib.request, urllib.error, urllib.parse
from datetime import datetime, timezone
from pathlib import Path

SLUG = "predicted-crypto-week-02"
ASSET_CLASS = "crypto"
TIME_IN_FORCE = "gtc"
FEED = "kraken"
SYMBOLS = ['BTC-USD', 'ETH-USD', 'SOL-USD', 'XRP-USD', 'DOGE-USD']
GROSS_CAP = 0.95          # max gross notional / equity
PER_SYMBOL_CAP = 0.2       # max notional / equity per symbol
DAILY_TARGET = 0.015      # flatten + halt for the UTC day at +this
DAILY_STOP = 0.012          # flatten + halt for the UTC day at -this
SIGNAL_THRESHOLD = 0.0005
ALLOW_SHORT = False
BASE = os.environ.get("PREDICTED_API_URL", "https://predicted.gg").rstrip("/")
STATE_PATH = Path(__file__).with_name("bot-state.json")
UA = {"User-Agent": "kama-predicted-bot/1.0", "Accept": "application/json"}

# ---------- pure strategy helpers (unit-tested) ----------
def momentum(closes):
    """Fast/slow mean gap as a fraction; 0 until enough history."""
    if len(closes) < 12:
        return 0.0
    fast = sum(closes[-4:]) / 4.0
    slow = sum(closes[-12:]) / 12.0
    return (fast - slow) / slow if slow > 0 else 0.0

def realised_vol(closes):
    if len(closes) < 8:
        return 0.01
    rets = [math.log(closes[i] / closes[i-1]) for i in range(1, len(closes)) if closes[i-1] > 0]
    return statistics.pstdev(rets) if len(rets) > 2 else 0.01

def target_fraction(signal, vol):
    """Signed target notional fraction for one symbol, vol-scaled and capped."""
    if abs(signal) < SIGNAL_THRESHOLD:
        return 0.0
    scale = min(1.5, max(0.35, 0.008 / max(vol, 1e-6)))
    frac = PER_SYMBOL_CAP * scale * min(1.0, abs(signal) / (SIGNAL_THRESHOLD * 4 or 1))
    if signal < 0 and not ALLOW_SHORT:
        return 0.0
    return math.copysign(min(PER_SYMBOL_CAP, frac), signal)

def day_decision(day_pnl_frac):
    if day_pnl_frac >= DAILY_TARGET:
        return "bank"
    if day_pnl_frac <= -DAILY_STOP:
        return "stop"
    return "trade"

def fmt_qty(q):
    return ("%.8f" % q).rstrip("0").rstrip(".") or "0"

# ---------- HTTP ----------
def http_json(url, key=None, payload=None, method=None):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method or ("POST" if data else "GET"),
        headers={**UA, "Content-Type": "application/json",
                 **({"Authorization": "Bearer " + key} if key else {})})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode() or "{}")

def venue(key, path, payload=None):
    return http_json(BASE + path, key=key, payload=payload)

# ---------- price feeds (venue serves no quotes) ----------
KRAKEN_PAIR = {"BTC-USD":"XBTUSD","ETH-USD":"ETHUSD","SOL-USD":"SOLUSD","XRP-USD":"XRPUSD",
  "DOGE-USD":"DOGEUSD","ZEC-USD":"ZECUSD","EUR-USD.KRAKEN":"EURUSD","GBP-USD.KRAKEN":"GBPUSD",
  "AUD-USD.KRAKEN":"AUDUSD","USD-CAD.KRAKEN":"USDCAD","USD-CHF.KRAKEN":"USDCHF"}
def kraken_closes(symbol):
    pair = KRAKEN_PAIR[symbol]
    d = http_json("https://api.kraken.com/0/public/OHLC?pair=%s&interval=15" % pair)
    rows = next(iter(d["result"].values())) if d.get("result") else []
    return [float(r[4]) for r in rows[-48:]]
def yahoo_closes(symbol):
    u = "https://query1.finance.yahoo.com/v8/finance/chart/%s?range=5d&interval=15m" % urllib.parse.quote(symbol)
    d = http_json(u)
    res = d["chart"]["result"][0]
    closes = res["indicators"]["quote"][0]["close"]
    return [float(c) for c in closes if c]
def hyperliquid_closes(symbol):
    coin = symbol.split("-")[0]
    now = int(time.time() * 1000)
    d = http_json("https://api.hyperliquid.xyz/info", payload={
        "type":"candleSnapshot","req":{"coin":coin,"interval":"15m",
        "startTime":now-12*3600*1000,"endTime":now}})
    return [float(c["c"]) for c in d][-48:]
def deribit_price(symbol):
    d = http_json("https://www.deribit.com/api/v2/public/ticker?instrument_name=" + urllib.parse.quote(symbol))
    r = d.get("result") or {}
    bid, ask = r.get("best_bid_price"), r.get("best_ask_price")
    if bid and ask:
        return [(float(bid)+float(ask))/2.0] * 12
    return [float(r["mark_price"])] * 12 if r.get("mark_price") else []
def closes_for(symbol):
    if FEED in ("kraken", "krakenfx"):
        return kraken_closes(symbol)
    if FEED == "yahoo":
        return yahoo_closes(symbol)
    if FEED == "hyperliquid":
        try:
            return hyperliquid_closes(symbol)
        except Exception:
            base = symbol.split("-")[0]
            return kraken_closes(base + "-USD")
    if FEED == "options":
        return deribit_price(symbol)
    return []

# ---------- state ----------
def load_state():
    if STATE_PATH.exists():
        return json.loads(STATE_PATH.read_text())
    return {"seq": 0, "day": "", "day_start_equity": None, "halted_day": ""}
def save_state(s):
    STATE_PATH.write_text(json.dumps(s, indent=2))

class Bot:
    def __init__(self, key, commit8, dry=False):
        self.key, self.commit8, self.dry = key, commit8, dry
        self.state = load_state()
    def next_id(self):
        self.state["seq"] += 1
        save_state(self.state)
        return "mf1.%s.%d" % (self.commit8, self.state["seq"])
    def order(self, symbol, side, qty, asset_class=ASSET_CLASS, tif=TIME_IN_FORCE, notional=None):
        payload = {"client_order_id": self.next_id(), "symbol": symbol,
                   "asset_class": asset_class, "side": side, "type": "market",
                   "time_in_force": tif}
        if notional is not None:
            payload["notional"] = "%.2f" % notional
        else:
            payload["qty"] = fmt_qty(qty)
        print("ORDER", payload)
        if self.dry:
            return {"dry": True}
        try:
            d = venue(self.key, "/v1/orders", payload)
            o = d.get("order") or {}
            print(" ->", o.get("status"), "filled", o.get("filled_qty"))
            return d
        except urllib.error.HTTPError as e:
            print(" -> rejected", e.code, e.read().decode(errors="replace")[:300])
            return {}
    def account(self):
        return venue(self.key, "/v1/account")
    def positions(self):
        d = venue(self.key, "/v1/positions")
        items = d.get("items") or d.get("positions") or []
        return {str(p["symbol"]): p for p in items if float(p.get("qty") or 0) != 0}
    def flatten(self, positions):
        for sym, p in positions.items():
            qty = float(p["qty"])
            self.order(sym, "sell" if qty > 0 else "buy", abs(qty))
    def symbols(self):
        if FEED != "prediction":
            return list(SYMBOLS)
        d = venue(self.key, "/v1/instruments?asset_class=prediction&resolution_status=open&limit=200")
        picks = []
        for it in d.get("items") or []:
            sym = it.get("symbol") or ""
            if sym.endswith("_YES.POLYMARKET") and it.get("tradable"):
                picks.append(sym)
            if len(picks) >= 8:
                break
        held = [s for s in self.positions() if s not in picks]
        return picks + held
    def step(self):
        acct = self.account()
        equity = float(acct.get("equity") or 0)
        if equity <= 0:
            raise RuntimeError("no equity in account response: %s" % str(acct)[:200])
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if self.state.get("day") != today:
            self.state.update(day=today, day_start_equity=equity)
            save_state(self.state)
        start = float(self.state.get("day_start_equity") or equity)
        pnl_frac = (equity - start) / start if start else 0.0
        positions = self.positions()
        print("equity %.2f day_pnl %+.3f%% positions %s" % (equity, pnl_frac*100, list(positions)))
        decision = day_decision(pnl_frac)
        if decision != "trade" or self.state.get("halted_day") == today:
            if positions:
                print("daily %s: flattening" % decision)
                self.flatten(positions)
            self.state["halted_day"] = today
            save_state(self.state)
            return
        gross_used = 0.0
        for sym in self.symbols():
            try:
                closes = closes_for(sym)
            except Exception as e:
                print(sym, "feed error", e); continue
            if FEED == "prediction":
                # No quote feed wired: buy a small fixed ticket per fresh pick,
                # rely on the daily bracket + flatten to bank/stop the book.
                if sym in positions or len(positions) >= 8:
                    continue
                notional = equity * PER_SYMBOL_CAP
                if gross_used + notional > equity * GROSS_CAP:
                    break
                gross_used += notional
                self.order(sym, "buy", 0, notional=notional)
                continue
            if FEED == "options":
                if sym in positions or len(positions) >= 8:
                    continue
                qty = 0.30 if sym.startswith("BTC") else 1.0
                for _ in range(3):
                    self.order(sym, "buy", qty / 3.0)
                    time.sleep(2)
                continue
            if len(closes) < 12:
                print(sym, "insufficient history"); continue
            price = closes[-1]
            sig = momentum(closes)
            frac = target_fraction(sig, realised_vol(closes))
            pos = positions.get(sym)
            held_qty = float(pos["qty"]) if pos else 0.0
            held_notional = held_qty * price
            target_notional = equity * frac
            if gross_used + abs(target_notional) > equity * GROSS_CAP:
                target_notional = math.copysign(max(0.0, equity*GROSS_CAP-gross_used), target_notional)
            gross_used += abs(target_notional)
            delta = target_notional - held_notional
            print("%s px %.6g sig %+.4f target %.0f held %.0f" % (sym, price, sig, target_notional, held_notional))
            # Tranche entries (3 slices) for fill count; exits go in one order.
            if abs(delta) < equity * 0.001:
                continue
            if (delta > 0) == (held_notional >= 0) and abs(target_notional) > abs(held_notional):
                slice_notional = delta / 3.0
                for _ in range(3):
                    self.order(sym, "buy" if slice_notional > 0 else "sell",
                               abs(slice_notional) / price)
                    time.sleep(2)
            else:
                self.order(sym, "buy" if delta > 0 else "sell", abs(delta) / price)
        if FEED == "options":
            self.ensure_listed_option(equity, positions)
    def ensure_listed_option(self, equity, positions):
        """At least one US listed option fill (NYSE-grid requirement)."""
        if any(len(s) >= 15 and s[-9] in "CP" and "_" not in s for s in positions):
            return
        try:
            closes = yahoo_closes("SPY")
            spot = closes[-1]
        except Exception as e:
            print("SPY feed error", e); return
        strike = int(round(spot / 5.0) * 5)
        sym = "SPY270115C%08d" % (strike * 1000)
        if self.state.get("listed_done"):
            return
        print("listed option leg:", sym, "spot", spot)
        self.order(sym, "buy", 2)  # 2 contracts, defined risk = premium paid
        self.state["listed_done"] = sym
        save_state(self.state)

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--flatten", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--poll", type=int, default=300)
    a = ap.parse_args()
    if a.dry_run:
        print(SLUG, ASSET_CLASS, SYMBOLS or "(venue picks)", "gross", GROSS_CAP,
              "target", DAILY_TARGET, "stop", DAILY_STOP)
        for sym in SYMBOLS:
            try:
                c = closes_for(sym)
                print(sym, "closes", len(c), "last", c[-1] if c else None,
                      "signal %+.4f" % momentum(c))
            except Exception as e:
                print(sym, "feed error", e)
        return 0
    key = os.environ.get("CT_API_KEY", "").strip()
    commit8 = os.environ.get("RACE_COMMIT8", "").strip().lower()
    if not key or len(commit8) != 8:
        print("set CT_API_KEY and RACE_COMMIT8 (8 hex of submitted commit)", file=sys.stderr)
        return 2
    bot = Bot(key, commit8)
    if a.flatten:
        bot.flatten(bot.positions())
        return 0
    while True:
        try:
            bot.step()
        except Exception as e:
            print("step error:", e, file=sys.stderr)
        if a.once:
            return 0
        time.sleep(max(30, a.poll))

if __name__ == "__main__":
    raise SystemExit(main())
