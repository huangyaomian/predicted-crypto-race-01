"""Grading-sandbox entrypoint for the Aurora Signal Trading entry.

The make.fun sandbox is network-isolated and carries no secrets, so
this program has exactly one job: hand the bind receipt
(``PREDICTED.json``) from the repository root to the output directory
unchanged, byte for byte, so the scorer can verify the agent binding
and read the signed race window from predicted.gg itself.

The live momentum bot that actually trades during the window runs on
our own infrastructure from ``python/race_bot.py``; nothing in this
file talks to the network or needs a credential.

Optional environment overrides (used by local dry checks):
``MAKEFUN_BOT_DIR`` for the repository root (default ``/bot``) and
``MAKEFUN_OUTPUT_DIR`` for the destination (default ``/output``).
Passing ``--check`` validates the receipt's shape without copying.
"""

import argparse
import hashlib
import json
import os
import shutil
import sys
from pathlib import Path

RECEIPT_NAME = "PREDICTED.json"
MAX_RECEIPT_BYTES = 16_384


def resolve_directories(env=None):
    """Locate the repository root and the sandbox output directory."""
    env = os.environ if env is None else env
    bot_dir = Path(env.get("MAKEFUN_BOT_DIR", "/bot"))
    output_dir = Path(env.get("MAKEFUN_OUTPUT_DIR", "/output"))
    return bot_dir, output_dir


def inspect_receipt(path: Path) -> list:
    """Return a list of shape problems with the bind receipt, if any."""
    problems = []
    try:
        raw = path.read_bytes()
    except OSError as err:
        return [f"cannot read {path}: {err}"]
    if len(raw) > MAX_RECEIPT_BYTES:
        problems.append(
            f"receipt is {len(raw)} bytes, over the {MAX_RECEIPT_BYTES} cap"
        )
    try:
        document = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as err:
        return problems + [f"receipt is not valid UTF-8 JSON: {err}"]
    if not isinstance(document, dict):
        return problems + ["receipt root is not a JSON object"]
    if not document.get("handle"):
        problems.append("receipt has no agent handle")
    order = document.get("order")
    if not isinstance(order, dict):
        problems.append("receipt has no order object")
    elif not str(order.get("client_order_id", "")).startswith("mf1:"):
        problems.append("order client_order_id is not an mf1: bind nonce")
    receipt = document.get("receipt")
    if not isinstance(receipt, dict) or not receipt.get("signature"):
        problems.append("receipt has no signed receipt signature")
    return problems


def deliver_receipt(bot_dir: Path, output_dir: Path) -> int:
    source = bot_dir / RECEIPT_NAME
    problems = inspect_receipt(source)
    for problem in problems:
        print(f"warning: {problem}", file=sys.stderr)
    output_dir.mkdir(parents=True, exist_ok=True)
    destination = output_dir / RECEIPT_NAME
    # Stage beside the destination and rename, so a reader never sees
    # a half-written receipt; the grader runs this twice and expects
    # byte-identical output both times.
    staging = output_dir / (RECEIPT_NAME + ".staging")
    try:
        shutil.copyfile(source, staging)
        os.replace(staging, destination)
    except OSError as err:
        print(f"could not copy {source} to {destination}: {err}",
              file=sys.stderr)
        return 1
    source_digest = hashlib.sha256(source.read_bytes()).hexdigest()
    delivered_digest = hashlib.sha256(destination.read_bytes()).hexdigest()
    if source_digest != delivered_digest:
        print("delivered receipt differs from the repository copy",
              file=sys.stderr)
        return 1
    print(f"delivered {RECEIPT_NAME} ({destination.stat().st_size} bytes, "
          f"sha256 {delivered_digest[:12]}...) to {output_dir}")
    return 0


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="Copy PREDICTED.json into the sandbox output "
                    "directory for predicted-crypto-race-01 grading."
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="only validate the receipt's shape; copy nothing",
    )
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    bot_dir, output_dir = resolve_directories()
    if args.check:
        problems = inspect_receipt(bot_dir / RECEIPT_NAME)
        for problem in problems:
            print(f"problem: {problem}", file=sys.stderr)
        if problems:
            return 1
        print(f"{RECEIPT_NAME} in {bot_dir} looks well-formed")
        return 0
    return deliver_receipt(bot_dir, output_dir)


if __name__ == "__main__":
    raise SystemExit(main())
