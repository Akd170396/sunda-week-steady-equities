"""Sandbox entrypoint for predicted-stocks-week-01 (program/v1, stdlib only).

Validates PREDICTED.json (the bind-by-receipt file at the repository root)
and copies it byte for byte to /output/PREDICTED.json, so two grader runs
produce identical output. The live trading bot runs outside the sandbox
(python/main.py); this program runs offline with no secrets and no network.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys

MAX_BIND_BYTES = 16_384


def load_bind_file(src: Path) -> bytes:
    """Return the raw bind file after checking its shape and size."""
    raw = src.read_bytes()
    if not raw or len(raw) > MAX_BIND_BYTES:
        raise ValueError(f"PREDICTED.json is {len(raw)} bytes, outside 1..{MAX_BIND_BYTES}")
    doc = json.loads(raw.decode("utf-8"))
    if not isinstance(doc, dict):
        raise ValueError("PREDICTED.json must hold a JSON object")
    handle = doc.get("handle")
    order = doc.get("order")
    receipt = doc.get("receipt")
    if not isinstance(handle, str) or not handle.strip():
        raise ValueError("PREDICTED.json needs a non-empty agent handle")
    if not isinstance(order, dict) or not isinstance(receipt, dict):
        raise ValueError("PREDICTED.json needs order and receipt objects")
    nonce = str(order.get("client_order_id") or "")
    if not nonce.startswith("mf1:") or len(nonce) != 44:
        raise ValueError("bind order client_order_id must be the mf1:<40-char> nonce")
    if not receipt.get("signature"):
        raise ValueError("bind receipt needs a signature")
    return raw


def write_atomically(dst: Path, raw: bytes) -> None:
    """Write via a sibling temp file so /output never holds a partial copy."""
    tmp = dst.with_name(dst.name + ".tmp")
    tmp.write_bytes(raw)
    os.replace(tmp, dst)


def main() -> int:
    bot_dir = Path(os.environ.get("MAKEFUN_BOT_DIR", "/bot"))
    output_dir = Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "/output"))
    output_dir.mkdir(parents=True, exist_ok=True)
    src = bot_dir / "PREDICTED.json"
    dst = output_dir / "PREDICTED.json"
    try:
        raw = load_bind_file(src)
        write_atomically(dst, raw)
    except (OSError, ValueError) as exc:
        print(f"PREDICTED.json could not be copied from {bot_dir}: {exc}", file=sys.stderr)
        return 1
    print(f"copied {len(raw)} bytes of PREDICTED.json to {dst}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
