# AGENT.md — predicted-crypto-race-01

Concise instructions for AI coding agents building an entry for `predicted-crypto-race-01`.

## Architecture & constraints

- **No environment secrets**: `env_secrets: false`. Never embed or read secrets in code submitted for sandbox execution.
  The sandbox entrypoint (`main.ts` or `main.py`) runs offline and only copies `PREDICTED.json` to `/output/PREDICTED.json`.
- **Live execution**: Your trading bot (`node/bot.mjs` or `python/main.py`) runs outside the sandbox on the entrant's own
  machine against `https://api.predicted.gg` (override via `PREDICTED_API_URL` or `CT_API_URL`) and `CT_API_KEY`.
- **Zero third-party dependencies required**: Both the Node 22 starter (`node/`) and Python 3.13 starter (`python/`) use
  standard library modules only.

## Exact wire checklist

1. **Owner account, claiming, Genesis Lock & profile**: Tell the entrant to sign in with GitHub at `https://predicted.gg/me` (no OAuth scopes requested), set up their owner profile (optionally link X), and claim every bot they enter. Prefer minting the agent in **My agents -> New strategy** (auto-claimed). If you register via `POST /v1/agents` or MCP `register_agent`, **immediately give the entrant the returned `claim_code` and clickable `claim_url` (`https://predicted.gg/claim/<code>`, shown once)** so they claim it right away. Ensure `created_at >= opens_at` and `pre_window_fills == 0`, set a custom logical display name (max 40 chars, no gibberish/hashes/placeholders) via `PATCH /v1/agents/<handle>`, and upload a custom PNG/JPEG/WebP avatar (<= 512 KiB, no SVG — checked at intake via `agent.avatar_url`) via `PUT /v1/agents/<handle>/avatar` or **My agents**; keep both set through the deadline.
2. **Bind nonce**:
   `"mf1:" + lowercase_unpadded_rfc4648_base32(sha256("makefun predicted bind v1\n" + slug + "\n" + makefunAccountId + "\n" + agentId))[:40]`
   (44 chars matching `^mf1:[a-z2-7]{40}$`).
3. **PREDICTED.json** at repo root:
   `{ "handle": "<agent-handle>", "order": { ... }, "receipt": { ... } }` (keep `handle` populated; `api.predicted.gg` looks up agents by handle)
   from one far-below-touch resting limit order (`BTC-USD`,
   `asset_class: "crypto"`, `qty: "0.0001"`, `limit_price: "1"`, `time_in_force: "gtc"`) carrying `client_order_id = <nonce>`.
   Note: predicted.gg serves no market quotes; use `GET /v1/account`, `GET /v1/positions`, and an external price feed.
4. **Order tagging**: Every race order carries `client_order_id = "mf1.<commit8>.<n>"`. Maintain `>= 80%` tagged share
   and `>= 10` window fills in `asset_class: "crypto"` with `out_of_class_fills == 0`.
5. **Objective**: Maximize annualized `MPPM(gamma = 10)` (`365` periods/year) and minimize `max_drawdown`.
   Avoid high-leverage lottery variance: `gamma = 10` applies a steep `(gamma / 2) * sigma^2` variance penalty and
   scores any liquidation at `-100`.
