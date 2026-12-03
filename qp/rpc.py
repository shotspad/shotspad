"""Minimal Solana JSON-RPC over urllib. RPC URLs may carry keys: they are never printed."""

from __future__ import annotations

import json
import time
import urllib.request

from . import config


class RpcError(Exception):
    pass


def call(network: str, method: str, params: list | None = None, retries: int = 3):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params or []}).encode()
    last = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(config.RPC[network], body, {"content-type": "application/json"})
            with urllib.request.urlopen(req, timeout=30) as resp:
                out = json.load(resp)
            if "error" in out:
                raise RpcError(f"{method}: {out['error']}")
            return out["result"]
        except RpcError:
            raise
        except Exception as exc:  # network hiccup: retry without leaking the URL
            last = exc
            time.sleep(1 + attempt)
    raise RpcError(f"{method} on {network} failed: {type(last).__name__}")


def latest_blockhash(network: str) -> tuple[str, int]:
    res = call(network, "getLatestBlockhash", [{"commitment": "finalized"}])
    return res["value"]["blockhash"], res["context"]["slot"]
