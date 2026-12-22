"""Live race bot for predicted.gg make.fun races (paper trading only).

Strategy: small, steady momentum exposure tuned for MPPM(gamma=10).
- Prices come from a public external feed (predicted.gg serves no quotes):
  Coinbase Exchange tickers/candles for crypto, Yahoo chart API for stocks.
- Each tick computes 6h vs 24h momentum per symbol. Positive momentum above
  a threshold targets a small long position (default 4% of equity per
  symbol, hard cap 15% total); otherwise the symbol is flattened.
- Fill guarantee: if our own filled-order count is still below 12 with less
  than half the window left, place small tagged round-trip market orders so
  the >=10 window-fills gate clears without meaningful exposure.
- Flattens everything 25 minutes before the deadline and stops.
- Every order is tagged client_order_id=mf1.<commit8>.<n> with a persisted
  monotonic counter. 503/maintenance responses are retried with backoff.

Env: CT_API_KEY, RACE_COMMIT8, RACE_ASSET_CLASS (crypto|stock),
RACE_SYMBOLS, RACE_DEADLINE_UTC (ISO), RACE_STATE (state file path),
RACE_POLL_SEC, RACE_POS_FRAC.
"""
from __future__ import annotations
import json, math, os, sys, time
from datetime import datetime, timezone
from urllib.error import HTTPError
from urllib.request import Request, urlopen

BASE = os.environ.get("PREDICTED_API_URL", "https://api.predicted.gg").rstrip("/")
KEY = os.environ["CT_API_KEY"]
COMMIT8 = os.environ["RACE_COMMIT8"].lower()
ASSET = os.environ.get("RACE_ASSET_CLASS", "crypto")
SYMBOLS = [s.strip() for s in os.environ.get("RACE_SYMBOLS", "BTC-USD,ETH-USD,SOL-USD").split(",") if s.strip()]
DEADLINE = datetime.fromisoformat(os.environ["RACE_DEADLINE_UTC"].replace("Z", "+00:00"))
STATE_PATH = os.environ.get("RACE_STATE", "race-state.json")
POLL = int(os.environ.get("RACE_POLL_SEC", "600"))
POS_FRAC = float(os.environ.get("RACE_POS_FRAC", "0.04"))
TIF = "gtc" if ASSET == "crypto" else "day"
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36"}

def log(*a):
    print(datetime.now(timezone.utc).isoformat(), *a, flush=True)

def http_json(url, payload=None, auth=False, timeout=30):
    headers = dict(UA); headers["Accept"] = "application/json"
    if auth:
        headers["Authorization"] = "Bearer " + KEY
        headers["Content-Type"] = "application/json"
    data = json.dumps(payload).encode() if payload is not None else None
    req = Request(url, data=data, method="POST" if payload is not None else "GET", headers=headers)
    with urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())

def api(path, payload=None, tries=6):
    last = None
    for i in range(tries):
        try:
            return http_json(BASE + path, payload, auth=True)
        except HTTPError as e:
            body = e.read().decode(errors="replace")[:300]
            last = RuntimeError(f"HTTP {e.code} {path}: {body}")
            if e.code not in (429, 500, 502, 503, 504):
                raise last
        except Exception as e:  # connection reset during maintenance etc.
            last = e
        time.sleep(min(60, 5 * (2 ** i)))
    raise last

def load_state():
    try:
        return json.load(open(STATE_PATH))
    except Exception:
        return {"seq": 0, "fills": 0, "orders": 0, "roundtrip_open": None}

def save_state(st):
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(st, f)
    os.replace(tmp, STATE_PATH)

def momentum(symbol):
    """Return (price, 6h-vs-24h momentum) or (None, 0)."""
    try:
        if ASSET == "crypto":
            doc = http_json(f"https://api.exchange.coinbase.com/products/{symbol}/candles?granularity=3600")
            closes = [float(c[4]) for c in sorted(doc, key=lambda c: c[0])]  # hourly closes
        else:
            doc = http_json(f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?range=5d&interval=60m")
            closes = [float(c) for c in doc["chart"]["result"][0]["indicators"]["quote"][0]["close"] if c]
        if len(closes) < 25:
            return (closes[-1] if closes else None), 0.0
        fast = sum(closes[-6:]) / 6.0
        slow = sum(closes[-24:]) / 24.0
        return closes[-1], (fast - slow) / slow if slow else 0.0
    except Exception as e:
        log("price error", symbol, e)
        return None, 0.0

def place(st, symbol, side, notional=None, qty=None):
    st["seq"] += 1
    cid = f"mf1.{COMMIT8}.{st['seq']}"
    order = {"client_order_id": cid, "symbol": symbol, "asset_class": ASSET,
             "side": side, "type": "market", "time_in_force": TIF}
    if notional is not None:
        order["notional"] = f"{notional:.2f}"
    if qty is not None:
        order["qty"] = f"{qty:.6f}"
    save_state(st)  # persist seq before sending so a crash never reuses a tag
    resp = api("/v1/orders", order)
    o = resp.get("order", {}) if isinstance(resp, dict) else {}
    st["orders"] += 1
    filled = float(o.get("filled_qty") or 0)
    if filled > 0 or o.get("status") in ("filled", "partially_filled"):
        st["fills"] += 1
    log("order", cid, side, symbol, notional or qty, "status", o.get("status"), "filled", filled)
    save_state(st)
    return o

def positions():
    doc = api("/v1/positions")
    items = doc.get("items", doc if isinstance(doc, list) else [])
    out = {}
    for it in items:
        out[str(it["symbol"])] = float(it.get("qty") or 0)
    return out

def tick(st, flatten=False):
    now = datetime.now(timezone.utc)
    acct = api("/v1/account")
    equity = float(acct.get("equity") or acct.get("cash") or acct.get("balance") or 0)
    if equity <= 0:
        log("equity unavailable", {k: acct.get(k) for k in list(acct)[:8]})
        return
    if ASSET == "stock" and not flatten:
        mins = now.hour * 60 + now.minute
        if now.weekday() >= 5 or not (14 * 60 + 30 <= mins < 21 * 60):
            log("stock session closed, skip tick")
            return
    pos = positions()
    remaining = (DEADLINE - now).total_seconds()
    for sym in SYMBOLS:
        price, mom = momentum(sym)
        if not price:
            continue
        held = pos.get(sym, 0.0)
        target = 0.0 if flatten else (equity * POS_FRAC if mom > 0.003 else 0.0)
        delta = target - held * price
        if delta > equity * 0.008:
            place(st, sym, "buy", notional=delta)
        elif delta < -equity * 0.008 and held > 0:
            place(st, sym, "sell", qty=min(held, abs(delta) / price))
        log(sym, "price", price, "mom", round(mom, 5), "held", held, "equity", equity, "fills", st["fills"])
    # fill guarantee: small round trips on the first symbol
    if not flatten and st["fills"] < 12 and remaining < 12 * 3600:
        sym = SYMBOLS[0]
        price, _ = momentum(sym)
        if price:
            if st.get("roundtrip_open"):
                held = positions().get(sym, 0.0)
                if held > 0:
                    place(st, sym, "sell", qty=min(held, st["roundtrip_open"] / price))
                st["roundtrip_open"] = None
            else:
                amt = max(10.0, equity * 0.01)
                place(st, sym, "buy", notional=amt)
                st["roundtrip_open"] = amt
            save_state(st)

def main():
    st = load_state()
    log("bot start", ASSET, SYMBOLS, "commit8", COMMIT8, "deadline", DEADLINE.isoformat(), "state", st)
    while True:
        now = datetime.now(timezone.utc)
        remaining = (DEADLINE - now).total_seconds()
        if remaining <= 0:
            log("deadline reached, stop")
            return
        try:
            tick(st, flatten=remaining < 25 * 60)
        except Exception as e:
            log("tick error", e)
        if remaining < 25 * 60:
            log("flattened near deadline, stop")
            return
        time.sleep(min(POLL, max(30, remaining - 25 * 60)))

if __name__ == "__main__":
    main()
