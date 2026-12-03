"""Paths and project settings. The project name lives only in project.json."""

from __future__ import annotations

import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PRIVATE = os.path.join(ROOT, "private")
DB_PATH = os.path.join(PRIVATE, "pool.db")
SEALS_PATH = os.path.join(ROOT, "seals.json")
sys.path.insert(0, os.path.join(ROOT, "verify"))

with open(os.path.join(ROOT, "project.json")) as _fh:
    PROJECT = json.load(_fh)

NAME = PROJECT["name"]
RULE_TAG = f"{NAME}/rule-v{PROJECT['ruleVersion']}"

def _private_url(name: str) -> str | None:
    """An RPC URL kept in private/ (it carries an API key: never in the repo, never printed)."""
    path = os.path.join(PRIVATE, name)
    if os.path.exists(path):
        with open(path) as fh:
            return fh.read().strip() or None
    return None


RPC = {
    "devnet": os.environ.get("DEVNET_RPC_URL", "https://api.devnet.solana.com"),
    "mainnet": os.environ.get("MAINNET_RPC_URL") or _private_url("mainnet-rpc-url") or "https://api.mainnet-beta.solana.com",
}


def ensure_private() -> None:
    os.makedirs(PRIVATE, mode=0o700, exist_ok=True)
    os.chmod(PRIVATE, 0o700)


def write_private(path: str, data: bytes | str) -> None:
    """Create a mode-0600 file; never replaces an existing one."""
    ensure_private()
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb" if isinstance(data, bytes) else "w") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
