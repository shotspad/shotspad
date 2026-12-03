"""The private pool database. Unused slices are future mint private keys."""

from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timezone

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    job_id TEXT PRIMARY KEY,
    backend TEXT NOT NULL,
    shots INTEGER NOT NULL,
    dry_run INTEGER NOT NULL,
    blockhash TEXT,              -- fresh Solana blockhash in the circuit metadata and job tags
    blockhash_network TEXT,
    submitted_utc TEXT NOT NULL,
    status TEXT NOT NULL,        -- submitted | stored
    finished_utc TEXT,
    submit_memo TEXT,            -- signature of the memo naming the job ID
    submit_memo_network TEXT,
    merkle_root TEXT,
    seal_sig TEXT,
    seal_network TEXT,
    seal_block_time INTEGER,
    drand_round INTEGER,
    drand_randomness TEXT,
    drand_signature TEXT
);
CREATE TABLE IF NOT EXISTS slots (
    job_id TEXT NOT NULL REFERENCES jobs(job_id),
    slice_index INTEGER NOT NULL,
    bitstrings TEXT NOT NULL,
    counter INTEGER,
    mint TEXT,
    status TEXT NOT NULL DEFAULT 'new',   -- new | ready | reserved | launched
    launch_sig TEXT,
    launch_network TEXT,
    launched_utc TEXT,
    name TEXT, symbol TEXT, uri TEXT,
    PRIMARY KEY (job_id, slice_index)
);
CREATE INDEX IF NOT EXISTS slots_status ON slots (status, job_id, slice_index);
"""


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def connect(path: str | None = None) -> sqlite3.Connection:
    path = path or config.DB_PATH
    config.ensure_private()
    if not os.path.exists(path):
        os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    db = sqlite3.connect(path, timeout=30)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript(SCHEMA)
    return db


def job(db: sqlite3.Connection, job_id: str) -> sqlite3.Row:
    row = db.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
    if row is None:
        raise SystemExit(f"{job_id} is not in the pool")
    return row
