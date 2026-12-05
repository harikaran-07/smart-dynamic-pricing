"""store.py — thread-safe in-memory dataset store with TTL and size-bounded eviction.

Env vars:
  DATASET_TTL_SECONDS : inactivity TTL in seconds (default 7200 = 2 hours)
  MAX_DATASETS        : max number of datasets held (default 20)
  MAX_STORE_BYTES     : max total DataFrame memory in bytes (default 150 MB)
"""
from __future__ import annotations

import os
import secrets
import threading
import time
from collections import OrderedDict
from typing import Any


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        val = int(raw)
        return val if val > 0 else default
    except ValueError:
        return default


def estimate_df_bytes(df: Any) -> int:
    try:
        return int(df.memory_usage(deep=True).sum())
    except Exception:
        return 1024


class DatasetStore:
    """In-memory LRU + TTL store for uploaded DataFrames."""

    def __init__(
        self,
        ttl_seconds: int | None = None,
        max_datasets: int | None = None,
        max_bytes: int | None = None,
    ) -> None:
        self._ttl = ttl_seconds
        self._max_datasets = max_datasets
        self._max_bytes = max_bytes
        self._lock = threading.RLock()
        self._items: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._total_bytes = 0

    @property
    def ttl_seconds(self) -> int:
        if self._ttl is not None:
            return self._ttl
        return _env_int("DATASET_TTL_SECONDS", 7200)

    @property
    def max_datasets(self) -> int:
        if self._max_datasets is not None:
            return self._max_datasets
        return _env_int("MAX_DATASETS", 20)

    @property
    def max_bytes(self) -> int:
        if self._max_bytes is not None:
            return self._max_bytes
        return _env_int("MAX_STORE_BYTES", 150 * 1024 * 1024)

    def put(self, record: dict[str, Any], dataset_id: str | None = None) -> str:
        """Store a dataset record, evicting expired or oldest entries as needed."""
        with self._lock:
            self.purge_expired()
            did = dataset_id or secrets.token_urlsafe(16)
            size = int(record.get("bytes") or estimate_df_bytes(record.get("df")))
            now = time.monotonic()
            entry = dict(record)
            entry["bytes"] = size
            entry["created_at"] = now
            entry["last_accessed"] = now

            if did in self._items:
                old = self._items.pop(did)
                self._total_bytes = max(0, self._total_bytes - int(old.get("bytes", 0)))

            max_ds = self.max_datasets
            max_b = self.max_bytes
            while self._items and (
                len(self._items) >= max_ds or (self._total_bytes + size > max_b)
            ):
                _, evicted = self._items.popitem(last=False)
                self._total_bytes = max(0, self._total_bytes - int(evicted.get("bytes", 0)))

            self._items[did] = entry
            self._total_bytes += size
            return did

    def get(self, dataset_id: str) -> dict[str, Any] | None:
        """Fetch a dataset record and refresh its inactivity timestamp."""
        with self._lock:
            self.purge_expired()
            entry = self._items.get(dataset_id)
            if entry is None:
                return None
            entry["last_accessed"] = time.monotonic()
            self._items.move_to_end(dataset_id)
            return entry

    def delete(self, dataset_id: str) -> bool:
        """Delete a dataset by id. Returns True if it existed."""
        with self._lock:
            entry = self._items.pop(dataset_id, None)
            if entry is None:
                return False
            self._total_bytes = max(0, self._total_bytes - int(entry.get("bytes", 0)))
            return True

    def purge_expired(self, now: float | None = None) -> int:
        """Remove all entries whose inactivity exceeds ttl_seconds."""
        with self._lock:
            ts = time.monotonic() if now is None else now
            ttl = self.ttl_seconds
            expired = [
                k for k, v in self._items.items()
                if (ts - float(v.get("last_accessed", 0))) > ttl
            ]
            for k in expired:
                entry = self._items.pop(k)
                self._total_bytes = max(0, self._total_bytes - int(entry.get("bytes", 0)))
            return len(expired)

    def clear(self) -> None:
        with self._lock:
            self._items.clear()
            self._total_bytes = 0

    def __len__(self) -> int:
        with self._lock:
            return len(self._items)

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {
                "datasets": len(self._items),
                "bytes": self._total_bytes,
                "ttl_seconds": self.ttl_seconds,
                "max_datasets": self.max_datasets,
                "max_bytes": self.max_bytes,
            }
