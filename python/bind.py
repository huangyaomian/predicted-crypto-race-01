"""Bind-by-receipt helper for predicted-crypto-race-01 (Python 3.13, stdlib only).

Computes the deterministic bind nonce, places one far-below-touch resting limit order
on predicted.gg, unwraps OrderAccepted {order, receipt}, and writes PREDICTED.json
at the repository root.

Required environment variables (never commit keys):
  PREDICTED_API_URL or CT_API_URL  Base URL of the predicted.gg API (default "https://api.predicted.gg")
  CT_API_KEY                       API key for your fresh predicted.gg agent
  MAKEFUN_ACCOUNT_ID               Your make.fun account ID
  PREDICTED_AGENT_ID               Your fresh predicted.gg agent ID (agt_...)
  PREDICTED_AGENT_HANDLE           Your fresh predicted.gg agent handle
Optional environment variables:
  COMPETITION_SLUG                 Defaults to "predicted-crypto-race-01"
  BIND_SYMBOL                      Defaults to "BTC-USD"
  BIND_ASSET_CLASS                 Defaults to "crypto"
  BIND_TIME_IN_FORCE               Defaults to "gtc"
  BIND_QTY                         Defaults to "0.0001"
  BIND_LIMIT_PRICE                 Explicit resting limit price (default "1" for BTC-USD)
  REFERENCE_PRICE                  Optional external reference price (multiplied by BIND_DISCOUNT)
  BIND_DISCOUNT                    Fraction of REFERENCE_PRICE for resting limit (default "0.20")
  PREDICTED_OUT                    Output path (default "../PREDICTED.json")
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
import re
import sys
from typing import Any
from urllib.error import HTTPError
from urllib.request import Request, urlopen

DECIMAL_RE = re.compile(r"^[0-9]+(\.[0-9]+)?$")


def compute_bind_nonce(slug: str, makefun_account_id: str, agent_id: str) -> str:
    """Return the 44-char bind nonce matching ^mf1:[a-z2-7]{40}$."""
    preimage = f"makefun predicted bind v1\n{slug}\n{makefun_account_id}\n{agent_id}".encode("utf-8")
    digest = hashlib.sha256(preimage).digest()
    encoded = base64.b32encode(digest).decode("ascii").rstrip("=").lower()
    return f"mf1:{encoded[:40]}"


def required_env(*names: str) -> str:
    for name in names:
        val = os.environ.get(name, "").strip()
        if val:
            return val
    raise RuntimeError(f"Missing required environment variable: {' or '.join(names)}")


def api_json(base_url: str, api_key: str, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    url = f"{base_url.rstrip('/')}{path}"
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    method = "GET" if payload is None else "POST"
    req = Request(
        url,
        data=data,
        method=method,
        headers={
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
    )
    try:
        with urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code} {path}: {body[:400]}") from exc


def resolve_far_below_touch_price(symbol: str) -> str:
    """Return a far-below-touch resting limit price without calling any venue quote endpoint."""
    explicit = os.environ.get("BIND_LIMIT_PRICE", "").strip()
    if explicit:
        if not DECIMAL_RE.match(explicit) or float(explicit) <= 0.0:
            raise ValueError("BIND_LIMIT_PRICE must be a positive decimal string")
        return explicit
    ref_raw = os.environ.get("REFERENCE_PRICE", "").strip()
    if ref_raw:
        ref_price = float(ref_raw)
        discount = float(os.environ.get("BIND_DISCOUNT", "0.20"))
        if ref_price <= 0.0:
            raise ValueError("REFERENCE_PRICE must be a positive number")
        if not (0.0 < discount < 0.9):
            raise ValueError("BIND_DISCOUNT must be between 0 and 0.9")
        return f"{ref_price * discount:.2f}"
    if symbol == "BTC-USD":
        return "1"
    raise RuntimeError(
        f"predicted.gg serves no market quotes; set BIND_LIMIT_PRICE or REFERENCE_PRICE for custom symbol {symbol}"
    )


def main() -> int:
    base_url = os.environ.get("PREDICTED_API_URL", "").strip() or os.environ.get("CT_API_URL", "").strip() or "https://api.predicted.gg"
    api_key = required_env("CT_API_KEY")
    account_id = required_env("MAKEFUN_ACCOUNT_ID")
    agent_id = required_env("PREDICTED_AGENT_ID")
    handle = required_env("PREDICTED_AGENT_HANDLE")
    slug = os.environ.get("COMPETITION_SLUG", "predicted-crypto-race-01").strip() or "predicted-crypto-race-01"
    # 24/7 resting far-below-touch bind limit on BTC-USD; never fills, so out_of_class_fills stays 0.
    symbol = os.environ.get("BIND_SYMBOL", "BTC-USD").strip() or "BTC-USD"
    asset_class = os.environ.get("BIND_ASSET_CLASS", "crypto").strip() or "crypto"
    time_in_force = os.environ.get("BIND_TIME_IN_FORCE", "gtc").strip() or "gtc"
    qty = os.environ.get("BIND_QTY", "0.0001").strip() or "0.0001"
    out_path = Path(os.environ.get("PREDICTED_OUT", "../PREDICTED.json")).resolve()

    nonce = compute_bind_nonce(slug, account_id, agent_id)
    limit_price = resolve_far_below_touch_price(symbol)

    order_request: dict[str, Any] = {
        "client_order_id": nonce,
        "symbol": symbol,
        "asset_class": asset_class,
        "side": "buy",
        "type": "limit",
        "qty": qty,
        "limit_price": limit_price,
        "time_in_force": time_in_force,
    }
    accepted = api_json(base_url, api_key, "/v1/orders", payload=order_request)
    order = accepted.get("order")
    receipt = accepted.get("receipt")
    if not isinstance(order, dict) or not isinstance(receipt, dict):
        raise RuntimeError("Unexpected POST /v1/orders response: expected OrderAccepted {order, receipt}")

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps({"handle": handle, "order": order, "receipt": receipt}, indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"Wrote bind receipt for @{handle} ({nonce}, order {receipt.get('order_id')}) to {out_path}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1)
