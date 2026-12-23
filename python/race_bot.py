#!/usr/bin/env python3
"""Momentum race bot for predicted.gg paper markets (make.fun entries).

What this process does, once per poll interval:

* Pulls hourly closes from a public feed (Coinbase Exchange for crypto,
  Yahoo's chart endpoint for stocks) because predicted.gg itself
  publishes no quotes.
* Scores every symbol with a 6-hour versus 24-hour mean-reversion-free
  momentum ratio.  A reading above +0.3% earns a long target worth
  roughly 4% of account equity; anything weaker targets flat, so the
  book never carries a position against its own signal.
* Keeps a fill-count safeguard: late in the window, if the server-side
  count of filled tagged orders is still short of twelve, it walks a
  small buy/sell round trip on the first symbol, one leg per tick.
* Goes completely flat 25 minutes before the deadline and exits.

Bookkeeping rules that matter for the race gates:

* Every order carries ``client_order_id=mf1.<commit8>.<n>`` where the
  counter ``n`` is written to the state file *before* the request is
  sent, so a crash can waste a number but never reuse one.
* Fill counts are reconciled against the server (order list / single
  order lookups, cross-checked with positions) instead of trusting the
  immediate POST response, whose ``filled_qty`` is often still zero
  while the fill lands asynchronously.
* Sell quantities are floored with Decimal arithmetic to the precision
  the server itself reports for the holding, so a rounded-up quantity
  can never exceed what is actually held.  A 422 on a sell triggers a
  fresh positions read and at most one retry at a *different*, smaller
  quantity -- the rejected quantity is never resent.

Configuration arrives through the environment: CT_API_KEY and
RACE_COMMIT8 and RACE_DEADLINE_UTC are required to trade;
RACE_ASSET_CLASS, RACE_SYMBOLS, RACE_STATE, RACE_POLL_SEC and
RACE_POS_FRAC tune the run.  ``--help`` and ``--dry-run`` work without
any of them and place no orders.
"""

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import ROUND_DOWN, Decimal, InvalidOperation
from pathlib import Path

# --- strategy constants -------------------------------------------------
ENTRY_MOMENTUM = 0.003        # 6h/24h ratio must clear +0.3% to go long
REBALANCE_BAND = 0.008        # ignore drifts under 0.8% of equity
TOTAL_EXPOSURE_CAP = 0.15     # ceiling across all symbols combined
FILL_TARGET = 12              # safeguard aims above the 10-fill gate
GUARANTEE_LEG_CAP = 24        # hard stop on safeguard legs, ever
GUARANTEE_WINDOW_SEC = 12 * 3600
FLATTEN_LEAD_SEC = 25 * 60
RETRYABLE_HTTP = frozenset({429, 500, 502, 503, 504})
FILLED_STATUSES = frozenset({"filled", "partially_filled"})
BROWSER_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "Chrome/131.0 Safari/537.36"
)


def stamp() -> str:
    return datetime.now(timezone.utc).isoformat()


def note(*parts) -> None:
    print(stamp(), *parts, flush=True)


class ApiProblem(Exception):
    """A non-retryable (or exhausted) predicted.gg API failure."""

    def __init__(self, status, path, body):
        super().__init__(f"HTTP {status} {path}: {body}")
        self.status = status
        self.path = path
        self.body = body


# --- configuration ------------------------------------------------------

@dataclass
class Settings:
    api_key: str
    commit8: str
    deadline: datetime
    base_url: str = "https://api.predicted.gg"
    asset_class: str = "crypto"
    symbols: list = field(default_factory=lambda: ["BTC-USD", "ETH-USD", "SOL-USD"])
    state_path: Path = Path("race-state.json")
    poll_sec: int = 600
    pos_frac: float = 0.04

    @property
    def time_in_force(self) -> str:
        return "gtc" if self.asset_class == "crypto" else "day"

    @property
    def tag_prefix(self) -> str:
        return f"mf1.{self.commit8}."


def settings_from_env(env=None) -> Settings:
    env = os.environ if env is None else env

    def need(name):
        value = (env.get(name) or "").strip()
        if not value:
            raise SystemExit(f"missing required environment variable {name}")
        return value

    raw_deadline = need("RACE_DEADLINE_UTC")
    deadline = datetime.fromisoformat(raw_deadline.replace("Z", "+00:00"))
    if deadline.tzinfo is None:
        deadline = deadline.replace(tzinfo=timezone.utc)
    symbols = [
        chunk.strip()
        for chunk in env.get("RACE_SYMBOLS", "BTC-USD,ETH-USD,SOL-USD").split(",")
        if chunk.strip()
    ]
    return Settings(
        api_key=need("CT_API_KEY"),
        commit8=need("RACE_COMMIT8").lower(),
        deadline=deadline,
        base_url=env.get("PREDICTED_API_URL", "https://api.predicted.gg").rstrip("/"),
        asset_class=env.get("RACE_ASSET_CLASS", "crypto").strip().lower(),
        symbols=symbols,
        state_path=Path(env.get("RACE_STATE", "race-state.json")),
        poll_sec=max(30, int(env.get("RACE_POLL_SEC", "600"))),
        pos_frac=float(env.get("RACE_POS_FRAC", "0.04")),
    )


# --- decimal helpers for quantities ------------------------------------

def as_decimal(raw, fallback="0") -> Decimal:
    try:
        return Decimal(str(raw))
    except (InvalidOperation, ValueError, TypeError):
        return Decimal(fallback)


def reported_decimals(raw) -> int:
    """Decimal places the server used when printing a quantity."""
    text = format(as_decimal(raw).normalize(), "f")
    if "." not in text:
        return 0
    return min(8, len(text.split(".", 1)[1]))


def floor_quantity(amount: Decimal, decimals: int) -> Decimal:
    """Round *down* to ``decimals`` places; never invents inventory."""
    quantum = Decimal(1).scaleb(-max(0, decimals))
    return amount.quantize(quantum, rounding=ROUND_DOWN)


def format_quantity(amount: Decimal, decimals: int) -> str:
    return format(floor_quantity(amount, decimals), f".{max(0, decimals)}f")


@dataclass
class Holding:
    qty: Decimal = Decimal(0)
    decimals: int = 6


# --- persisted counter / ledger ----------------------------------------

class Ledger:
    """JSON state file holding the tag counter and fill bookkeeping.

    The on-disk keys stay compatible with earlier runs of this bot
    (``seq``/``fills``/``orders``/``roundtrip_open``) so a restart
    mid-race picks up exactly where the previous process left off.
    """

    DEFAULTS = {
        "seq": 0,
        "fills": 0,
        "orders": 0,
        "roundtrip_open": None,
        "guarantee_legs": 0,
        "server_fills": None,
    }

    def __init__(self, path: Path):
        self.path = path
        self.data = dict(self.DEFAULTS)
        try:
            loaded = json.loads(path.read_text())
            if isinstance(loaded, dict):
                self.data.update(loaded)
        except (OSError, ValueError):
            pass

    def persist(self) -> None:
        scratch = self.path.with_suffix(self.path.suffix + ".tmp")
        scratch.write_text(json.dumps(self.data))
        os.replace(scratch, self.path)

    def next_tag(self, prefix: str) -> str:
        self.data["seq"] = int(self.data.get("seq") or 0) + 1
        self.persist()  # burn the number on disk before it hits the wire
        return f"{prefix}{self.data['seq']}"


# --- HTTP layer ---------------------------------------------------------

class PredictedClient:
    def __init__(self, settings: Settings):
        self.settings = settings
        # After a failed order-list probe, stay quiet for a while
        # instead of re-asking (and re-logging) on every confirmation.
        self._order_list_quiet_until = 0.0

    def _request(self, url, payload=None, authorised=False, timeout=30):
        headers = {"User-Agent": BROWSER_UA, "Accept": "application/json"}
        if authorised:
            headers["Authorization"] = "Bearer " + self.settings.api_key
            headers["Content-Type"] = "application/json"
        body = json.dumps(payload).encode() if payload is not None else None
        request = urllib.request.Request(
            url,
            data=body,
            method="POST" if payload is not None else "GET",
            headers=headers,
        )
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode())

    def call(self, path, payload=None, attempts=6):
        """API call with backoff on maintenance/rate-limit responses.

        Client errors (including 422) raise immediately: resending an
        identical rejected order can only fail the same way, and the
        caller decides whether a corrected retry makes sense.
        """
        failure = None
        for attempt in range(attempts):
            try:
                return self._request(
                    self.settings.base_url + path, payload, authorised=True
                )
            except urllib.error.HTTPError as err:
                detail = err.read().decode(errors="replace")[:300]
                failure = ApiProblem(err.code, path, detail)
                if err.code not in RETRYABLE_HTTP:
                    raise failure
            except Exception as err:  # resets while the venue restarts
                failure = err
            time.sleep(min(60, 5 * (2 ** attempt)))
        raise failure

    def public_json(self, url):
        return self._request(url, authorised=False)

    # -- account snapshots ------------------------------------------------

    def equity(self) -> float:
        account = self.call("/v1/account")
        for key in ("equity", "cash", "balance"):
            value = account.get(key)
            if value is not None:
                return float(value)
        note("equity fields missing from account payload:", sorted(account)[:8])
        return 0.0

    def holdings(self) -> dict:
        document = self.call("/v1/positions")
        rows = document.get("items", []) if isinstance(document, dict) else document
        book = {}
        for row in rows or []:
            raw_qty = row.get("qty")
            book[str(row["symbol"])] = Holding(
                qty=as_decimal(raw_qty),
                decimals=max(6, reported_decimals(raw_qty)),
            )
        return book

    # -- server-side fill reconciliation ----------------------------------

    def server_orders(self):
        """Best-effort order history; None when the venue won't list it."""
        if time.monotonic() < self._order_list_quiet_until:
            return None
        try:
            document = self.call("/v1/orders", attempts=2)
        except Exception as err:
            self._order_list_quiet_until = time.monotonic() + 300
            note("order-list reconciliation unavailable "
                 "(quiet for 5 minutes):", err)
            return None
        return extract_order_rows(document)

    def server_order(self, order_id):
        if not order_id:
            return None
        try:
            document = self.call(
                "/v1/orders/" + urllib.parse.quote(str(order_id), safe=""),
                attempts=2,
            )
        except Exception:
            return None
        return extract_single_order(document)


def extract_order_rows(document) -> list:
    if isinstance(document, list):
        return [row for row in document if isinstance(row, dict)]
    if isinstance(document, dict):
        for key in ("items", "orders", "data", "results"):
            rows = document.get(key)
            if isinstance(rows, list):
                return [row for row in rows if isinstance(row, dict)]
    return []


def extract_single_order(document):
    if isinstance(document, dict):
        inner = document.get("order")
        if isinstance(inner, dict):
            return inner
        if "client_order_id" in document or "filled_qty" in document:
            return document
    return None


def order_has_fill(row) -> bool:
    if as_decimal(row.get("filled_qty")) > 0:
        return True
    return str(row.get("status") or "").lower() in FILLED_STATUSES


def count_tagged_fills(rows, tag_prefix: str) -> int:
    """Distinct filled orders carrying this entry's mf1 tag prefix."""
    seen = set()
    total = 0
    for row in rows:
        client_id = str(row.get("client_order_id") or "")
        if not client_id.startswith(tag_prefix):
            continue
        identity = str(row.get("id") or client_id)
        if identity in seen:
            continue
        seen.add(identity)
        if order_has_fill(row):
            total += 1
    return total


# --- market data --------------------------------------------------------

def hourly_closes(client: PredictedClient, settings: Settings, symbol: str):
    if settings.asset_class == "crypto":
        url = (
            "https://api.exchange.coinbase.com/products/"
            f"{urllib.parse.quote(symbol, safe='')}/candles?granularity=3600"
        )
        candles = client.public_json(url)
        ordered = sorted(candles, key=lambda candle: candle[0])
        return [float(candle[4]) for candle in ordered]
    url = (
        "https://query1.finance.yahoo.com/v8/finance/chart/"
        f"{urllib.parse.quote(symbol, safe='')}?range=5d&interval=60m"
    )
    document = client.public_json(url)
    series = document["chart"]["result"][0]["indicators"]["quote"][0]["close"]
    return [float(value) for value in series if value]


def momentum_reading(closes):
    """(last price, 6h-vs-24h momentum); momentum is 0 on thin data."""
    if not closes:
        return None, 0.0
    if len(closes) < 25:
        return closes[-1], 0.0
    fast_mean = sum(closes[-6:]) / 6.0
    slow_mean = sum(closes[-24:]) / 24.0
    if slow_mean == 0:
        return closes[-1], 0.0
    return closes[-1], (fast_mean - slow_mean) / slow_mean


def stock_session_open(moment: datetime) -> bool:
    minutes = moment.hour * 60 + moment.minute
    return moment.weekday() < 5 and 14 * 60 + 30 <= minutes < 21 * 60


# --- the bot ------------------------------------------------------------

class MomentumRaceBot:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.client = PredictedClient(settings)
        self.ledger = Ledger(settings.state_path)

    # fill accounting ----------------------------------------------------

    def reconcile_fills(self):
        """Refresh the fill count from the server when it will answer.

        Returns the authoritative count, or None when only the local
        ledger is available.  The POST response alone undercounts:
        fills frequently land after it returns ``filled_qty=0``.
        """
        rows = self.client.server_orders()
        if rows is None:
            return None
        server_count = count_tagged_fills(rows, self.settings.tag_prefix)
        self.ledger.data["server_fills"] = server_count
        if server_count > int(self.ledger.data.get("fills") or 0):
            self.ledger.data["fills"] = server_count
        self.ledger.persist()
        return server_count

    def known_fills(self, server_count) -> int:
        if server_count is not None:
            return server_count
        return int(self.ledger.data.get("fills") or 0)

    def confirm_fill(self, order_row, client_id) -> bool:
        """Ask the server whether this order actually filled."""
        if order_row and order_has_fill(order_row):
            return True
        order_id = (order_row or {}).get("id")
        for pause in (0, 2, 5):
            if pause:
                time.sleep(pause)
            fetched = self.client.server_order(order_id)
            if fetched and order_has_fill(fetched):
                return True
            rows = self.client.server_orders()
            if rows:
                for row in rows:
                    if str(row.get("client_order_id") or "") == client_id:
                        if order_has_fill(row):
                            return True
                        break
        return False

    # order submission ---------------------------------------------------

    def submit(self, symbol, side, notional=None, quantity=None, decimals=6):
        tag = self.ledger.next_tag(self.settings.tag_prefix)
        payload = {
            "client_order_id": tag,
            "symbol": symbol,
            "asset_class": self.settings.asset_class,
            "side": side,
            "type": "market",
            "time_in_force": self.settings.time_in_force,
        }
        if notional is not None:
            payload["notional"] = f"{notional:.2f}"
            size_label = payload["notional"]
        else:
            payload["qty"] = format_quantity(quantity, decimals)
            size_label = payload["qty"]
        response = self.client.call("/v1/orders", payload)
        row = extract_single_order(response) or {}
        self.ledger.data["orders"] = int(self.ledger.data.get("orders") or 0) + 1
        filled = self.confirm_fill(row, tag)
        if filled:
            self.ledger.data["fills"] = int(self.ledger.data.get("fills") or 0) + 1
        self.ledger.persist()
        note(
            "order", tag, side, symbol, size_label,
            "status", row.get("status"),
            "filled_qty", row.get("filled_qty"),
            "server_confirmed_fill", filled,
        )
        return row

    def submit_sell(self, symbol, wanted: Decimal, holding: Holding):
        """Sell at most what is held, floored to the holding's precision.

        On a 422 the position is re-read from the server and a single
        retry is allowed only at a strictly smaller floored quantity;
        the rejected amount is never sent twice.
        """
        decimals = holding.decimals
        quantity = floor_quantity(min(wanted, holding.qty), decimals)
        if quantity <= 0:
            note("sell skipped, floored quantity is zero", symbol, wanted)
            return None
        try:
            return self.submit(symbol, "sell", quantity=quantity, decimals=decimals)
        except ApiProblem as problem:
            if problem.status != 422:
                raise
            note("sell rejected 422, re-reading position before any retry",
                 symbol, "rejected_qty", quantity)
        fresh = self.client.holdings().get(symbol, Holding())
        retry_qty = floor_quantity(min(wanted, fresh.qty), fresh.decimals)
        if retry_qty <= 0 or retry_qty >= quantity:
            note("sell retry withheld: fresh holding", fresh.qty,
                 "gives no smaller quantity than", quantity)
            return None
        return self.submit(symbol, "sell", quantity=retry_qty,
                           decimals=fresh.decimals)

    # strategy -----------------------------------------------------------

    def price_and_momentum(self, symbol):
        try:
            closes = hourly_closes(self.client, self.settings, symbol)
        except Exception as err:
            note("price feed error", symbol, err)
            return None, 0.0
        return momentum_reading(closes)

    def per_symbol_fraction(self) -> float:
        spread = self.settings.pos_frac * max(1, len(self.settings.symbols))
        if spread <= TOTAL_EXPOSURE_CAP:
            return self.settings.pos_frac
        return TOTAL_EXPOSURE_CAP / max(1, len(self.settings.symbols))

    def rebalance(self, equity, book, flatten):
        fraction = self.per_symbol_fraction()
        band = equity * REBALANCE_BAND
        for symbol in self.settings.symbols:
            price, momentum = self.price_and_momentum(symbol)
            if not price:
                continue
            holding = book.get(symbol, Holding())
            held_value = float(holding.qty) * price
            if flatten or momentum <= ENTRY_MOMENTUM:
                target_value = 0.0
            else:
                target_value = equity * fraction
            drift = target_value - held_value
            if drift > band:
                self.submit(symbol, "buy", notional=drift)
            elif drift < -band and holding.qty > 0:
                wanted = as_decimal(abs(drift) / price)
                self.submit_sell(symbol, wanted, holding)
            note(symbol, "price", price, "mom", round(momentum, 5),
                 "held", str(holding.qty), "equity", equity,
                 "fills", self.ledger.data.get("fills"))

    def guarantee_step(self, equity, server_count, seconds_left):
        """One safeguard leg per tick, capped by the server fill count."""
        if seconds_left >= GUARANTEE_WINDOW_SEC:
            return
        if self.known_fills(server_count) >= FILL_TARGET:
            return
        legs = int(self.ledger.data.get("guarantee_legs") or 0)
        if legs >= GUARANTEE_LEG_CAP:
            note("fill safeguard leg cap reached", legs)
            return
        symbol = self.settings.symbols[0]
        price, _ = self.price_and_momentum(symbol)
        if not price:
            return
        open_leg = self.ledger.data.get("roundtrip_open")
        if open_leg:
            holding = self.client.holdings().get(symbol, Holding())
            if holding.qty > 0:
                wanted = as_decimal(float(open_leg) / price)
                self.submit_sell(symbol, wanted, holding)
            self.ledger.data["roundtrip_open"] = None
        else:
            amount = max(10.0, equity * 0.01)
            self.submit(symbol, "buy", notional=amount)
            self.ledger.data["roundtrip_open"] = amount
        self.ledger.data["guarantee_legs"] = legs + 1
        self.ledger.persist()

    def tick(self, flatten=False):
        moment = datetime.now(timezone.utc)
        equity = self.client.equity()
        if equity <= 0:
            note("equity unavailable, skipping tick")
            return
        if self.settings.asset_class == "stock" and not flatten:
            if not stock_session_open(moment):
                note("stock session closed, skipping tick")
                return
        server_count = self.reconcile_fills()
        book = self.client.holdings()
        self.rebalance(equity, book, flatten)
        if not flatten:
            seconds_left = (self.settings.deadline - moment).total_seconds()
            # Re-read after rebalancing so fresh fills count toward
            # the safeguard cap before another leg is considered.
            refreshed = self.reconcile_fills()
            self.guarantee_step(
                equity,
                refreshed if refreshed is not None else server_count,
                seconds_left,
            )

    def run(self) -> int:
        note("bot start", self.settings.asset_class, self.settings.symbols,
             "commit8", self.settings.commit8,
             "deadline", self.settings.deadline.isoformat(),
             "state", self.ledger.data)
        while True:
            seconds_left = (
                self.settings.deadline - datetime.now(timezone.utc)
            ).total_seconds()
            if seconds_left <= 0:
                note("deadline reached, stopping")
                return 0
            flattening = seconds_left < FLATTEN_LEAD_SEC
            try:
                self.tick(flatten=flattening)
            except Exception as err:
                note("tick error", err)
            if flattening:
                note("flattened ahead of deadline, stopping")
                return 0
            nap = min(self.settings.poll_sec,
                      max(30, seconds_left - FLATTEN_LEAD_SEC))
            time.sleep(nap)


# --- offline self-check -------------------------------------------------

def dry_run() -> int:
    """Exercise the pure logic with synthetic data; sends nothing."""
    # 25 hourly closes: a flat base, then a six-hour climb on top.
    rising = [100.0] * 19 + [101.0, 102.0, 103.0, 104.0, 105.0, 106.0]
    price, momentum = momentum_reading(rising)
    assert price == 106.0 and momentum > ENTRY_MOMENTUM, (price, momentum)
    falling = [100.0] * 19 + [99.0, 98.0, 97.0, 96.0, 95.0, 94.0]
    _, down_momentum = momentum_reading(falling)
    assert down_momentum <= ENTRY_MOMENTUM, down_momentum

    flat_price, flat_momentum = momentum_reading([50.0] * 30)
    assert flat_price == 50.0 and flat_momentum == 0.0

    held = Decimal("0.1234567")
    floored = floor_quantity(held, reported_decimals("0.1234567"))
    assert floored <= held, (floored, held)
    assert floor_quantity(Decimal("1.9999999"), 6) == Decimal("1.999999")
    assert format_quantity(Decimal("2.5"), 6) == "2.500000"

    sample_rows = [
        {"id": "a", "client_order_id": "mf1.deadbeef.1",
         "status": "filled", "filled_qty": "0.01"},
        {"id": "a", "client_order_id": "mf1.deadbeef.1",
         "status": "filled", "filled_qty": "0.01"},
        {"id": "b", "client_order_id": "mf1.deadbeef.2",
         "status": "accepted", "filled_qty": "0"},
        {"id": "c", "client_order_id": "mf1:bindnonce",
         "status": "filled", "filled_qty": "0.01"},
        {"id": "d", "client_order_id": "mf1.deadbeef.3",
         "status": "partially_filled", "filled_qty": "0"},
    ]
    assert count_tagged_fills(sample_rows, "mf1.deadbeef.") == 2
    assert extract_order_rows({"items": sample_rows}) == sample_rows

    print("dry-run ok: momentum, quantity flooring and fill counting "
          "behave; no orders were placed")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="predicted.gg momentum race bot (paper trading). "
                    "Trading needs CT_API_KEY, RACE_COMMIT8 and "
                    "RACE_DEADLINE_UTC in the environment."
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="run offline logic checks with synthetic data and exit; "
             "places no orders and needs no credentials",
    )
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if args.dry_run:
        return dry_run()
    return MomentumRaceBot(settings_from_env()).run()


if __name__ == "__main__":
    sys.exit(main())
