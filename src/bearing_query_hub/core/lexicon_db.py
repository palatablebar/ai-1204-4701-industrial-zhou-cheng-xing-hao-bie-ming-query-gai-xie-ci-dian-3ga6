"""SQLite WAL state repository for bearing lexicon editions, cache, telemetry, and audit ledger."""

from __future__ import annotations

import contextlib
import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator


class OptimisticLockError(RuntimeError):
    """Raised when an edition update references a stale lock version."""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def compute_config_hash(policy: dict[str, Any]) -> str:
    """Compute stable SHA-256 digest of policy parameters affecting rewrite or scoring."""
    canonical = json.dumps(policy, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]


def compute_edition_fingerprint(
    edition_id: str,
    status: str,
    effective_start: str,
    effective_end: str,
    canary_ratio: float,
    lock_version: int,
    aliases: list[dict[str, Any]],
) -> str:
    """Compute order-independent SHA-256 fingerprint for a lexicon edition."""
    normalized_aliases = sorted(
        (
            str(item.get("alias_code", "")).strip().upper(),
            str(item.get("target_code", "")).strip().upper(),
            str(item.get("brand", "ISO")).strip().upper(),
            round(float(item.get("weight", 1.0)), 6),
            str(item.get("rule_type", "alias")).strip().lower(),
        )
        for item in aliases
    )
    payload = {
        "edition_id": edition_id,
        "status": status,
        "effective_start": effective_start,
        "effective_end": effective_end,
        "canary_ratio": round(float(canary_ratio), 6),
        "lock_version": int(lock_version),
        "aliases": normalized_aliases,
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def load_policy_config(path: str | Path | None = None) -> dict[str, Any]:
    """Load runtime policy JSON with resilient defaults if path is omitted."""
    default_policy: dict[str, Any] = {
        "policy_version": "2026.12.1",
        "parser": {
            "max_query_chars": 256,
            "preserve_offset_map": True,
            "strip_emoji_and_controls": True,
            "default_clearance": "CN",
        },
        "expander": {
            "beam_width": 6,
            "max_depth": 4,
            "length_penalty_alpha": 0.72,
            "min_step_gain": -1.8,
            "allow_cross_brand_hop": True,
            "max_candidates": 8,
        },
        "scorer": {
            "temperature": 1.65,
            "ood_min_confidence": 0.42,
            "ood_max_entropy": 1.55,
            "ood_min_margin": 0.08,
            "logit_clamp_guard": 500.0,
            "calibration": {
                "min_id_samples": 6,
                "min_ood_samples": 3,
                "shrink_strength": 8.0,
            },
        },
        "rollback_guard": {
            "max_ood_rate": 0.35,
            "max_error_rate": 0.12,
            "min_sample_window": 4,
            "cache_ttl_seconds": 3600,
        },
    }
    if path is None:
        return default_policy
    target = Path(path)
    if not target.is_file():
        return default_policy
    loaded = json.loads(target.read_text(encoding="utf-8"))
    for section, values in loaded.items():
        if isinstance(values, dict) and isinstance(default_policy.get(section), dict):
            merged = dict(default_policy[section])
            merged.update(values)
            default_policy[section] = merged
        else:
            default_policy[section] = values
    return default_policy


class LexiconDatabase:
    """Thread-safe SQLite WAL repository shared across bearing query hub modules."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA busy_timeout=5000;")
        return conn

    @contextlib.contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            yield conn
            if conn.in_transaction:
                conn.execute("COMMIT;")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

    @contextlib.contextmanager
    def readonly(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    def _init_schema(self) -> None:
        conn = self._connect()
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS lexicon_editions (
                    edition_id TEXT PRIMARY KEY,
                    status TEXT NOT NULL CHECK(status IN ('draft', 'canary', 'active', 'rolled_back', 'archived')),
                    effective_start TEXT NOT NULL,
                    effective_end TEXT NOT NULL,
                    canary_ratio REAL NOT NULL DEFAULT 0.0,
                    lock_version INTEGER NOT NULL DEFAULT 1,
                    fingerprint TEXT NOT NULL,
                    notes TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS alias_mappings (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    edition_id TEXT NOT NULL REFERENCES lexicon_editions(edition_id) ON DELETE CASCADE,
                    alias_code TEXT NOT NULL,
                    target_code TEXT NOT NULL,
                    brand TEXT NOT NULL DEFAULT 'ISO',
                    weight REAL NOT NULL DEFAULT 0.95,
                    rule_type TEXT NOT NULL DEFAULT 'alias',
                    UNIQUE(edition_id, alias_code, target_code, brand)
                );

                CREATE INDEX IF NOT EXISTS idx_alias_edition ON alias_mappings(edition_id);

                CREATE TABLE IF NOT EXISTS rewrite_cache (
                    cache_key TEXT PRIMARY KEY,
                    normalized_query TEXT NOT NULL,
                    edition_id TEXT NOT NULL,
                    edition_fingerprint TEXT NOT NULL,
                    config_hash TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    expires_at INTEGER NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_cache_edition ON rewrite_cache(edition_id);

                CREATE TABLE IF NOT EXISTS telemetry_events (
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    edition_id TEXT NOT NULL,
                    query_id TEXT NOT NULL,
                    is_ood INTEGER NOT NULL DEFAULT 0,
                    has_error INTEGER NOT NULL DEFAULT 0,
                    calibrated_confidence REAL NOT NULL DEFAULT 0.0,
                    recorded_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_telemetry_edition ON telemetry_events(edition_id);

                CREATE TABLE IF NOT EXISTS audit_receipts (
                    receipt_id TEXT PRIMARY KEY,
                    query_id TEXT NOT NULL,
                    tenant_id TEXT NOT NULL,
                    raw_query TEXT NOT NULL,
                    edition_id TEXT NOT NULL,
                    edition_fingerprint TEXT NOT NULL,
                    config_hash TEXT NOT NULL,
                    cache_status TEXT NOT NULL,
                    decision TEXT NOT NULL,
                    top_canonical TEXT NOT NULL,
                    calibrated_confidence REAL NOT NULL,
                    payload_json TEXT NOT NULL,
                    receipt_hash TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_audit_edition ON audit_receipts(edition_id);

                CREATE TABLE IF NOT EXISTS propagation_events (
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    action TEXT NOT NULL,
                    source_edition_id TEXT NOT NULL,
                    target_edition_id TEXT NOT NULL,
                    invalidated_cache_rows INTEGER NOT NULL DEFAULT 0,
                    reason TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS edition_calibration (
                    edition_id TEXT PRIMARY KEY,
                    edition_fingerprint TEXT NOT NULL,
                    temperature REAL NOT NULL,
                    ood_min_confidence REAL NOT NULL,
                    ood_max_entropy REAL NOT NULL,
                    ood_min_margin REAL NOT NULL,
                    calibration_fingerprint TEXT NOT NULL,
                    fit_status TEXT NOT NULL DEFAULT 'prior_only',
                    id_sample_count INTEGER NOT NULL DEFAULT 0,
                    ood_sample_count INTEGER NOT NULL DEFAULT 0,
                    nll_before REAL NOT NULL DEFAULT 0.0,
                    nll_after REAL NOT NULL DEFAULT 0.0,
                    ece_before REAL NOT NULL DEFAULT 0.0,
                    ece_after REAL NOT NULL DEFAULT 0.0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )
            self._migrate_cache_calibration_column(conn)
        finally:
            conn.close()

    def _migrate_cache_calibration_column(self, conn: sqlite3.Connection) -> None:
        """Add the TRAP-61 calibration fingerprint column to databases created before the upgrade."""
        existing = {row["name"] for row in conn.execute("PRAGMA table_info(rewrite_cache)").fetchall()}
        if "calibration_fingerprint" not in existing:
            conn.execute(
                "ALTER TABLE rewrite_cache ADD COLUMN calibration_fingerprint TEXT NOT NULL DEFAULT ''"
            )

    def upsert_edition(
        self,
        edition_id: str,
        status: str,
        effective_start: str,
        effective_end: str,
        canary_ratio: float,
        aliases: list[dict[str, Any]],
        notes: str = "",
        expected_lock_version: int | None = None,
    ) -> dict[str, Any]:
        """Insert a new lexicon edition or update an existing one with optimistic locking."""
        now = utc_now_iso()
        with self.transaction() as conn:
            existing = conn.execute(
                "SELECT edition_id, lock_version, created_at FROM lexicon_editions WHERE edition_id = ?",
                (edition_id,),
            ).fetchone()
            if existing is None:
                if expected_lock_version is not None and expected_lock_version != 0:
                    raise OptimisticLockError(
                        f"Edition {edition_id} does not exist for expected lock_version={expected_lock_version}"
                    )
                next_version = 1
                created_at = now
                fingerprint = compute_edition_fingerprint(
                    edition_id, status, effective_start, effective_end, canary_ratio, next_version, aliases
                )
                conn.execute(
                    """
                    INSERT INTO lexicon_editions (
                        edition_id, status, effective_start, effective_end,
                        canary_ratio, lock_version, fingerprint, notes, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        edition_id,
                        status,
                        effective_start,
                        effective_end,
                        float(canary_ratio),
                        next_version,
                        fingerprint,
                        notes,
                        created_at,
                        now,
                    ),
                )
            else:
                current_version = int(existing["lock_version"])
                if expected_lock_version is None or expected_lock_version != current_version:
                    raise OptimisticLockError(
                        f"Stale lock_version={expected_lock_version} for edition {edition_id}; "
                        f"current version is {current_version}"
                    )
                next_version = current_version + 1
                created_at = str(existing["created_at"])
                fingerprint = compute_edition_fingerprint(
                    edition_id, status, effective_start, effective_end, canary_ratio, next_version, aliases
                )
                cursor = conn.execute(
                    """
                    UPDATE lexicon_editions
                    SET status = ?, effective_start = ?, effective_end = ?,
                        canary_ratio = ?, lock_version = ?, fingerprint = ?,
                        notes = ?, updated_at = ?
                    WHERE edition_id = ? AND lock_version = ?
                    """,
                    (
                        status,
                        effective_start,
                        effective_end,
                        float(canary_ratio),
                        next_version,
                        fingerprint,
                        notes,
                        now,
                        edition_id,
                        current_version,
                    ),
                )
                if cursor.rowcount != 1:
                    raise OptimisticLockError(f"Concurrent modification detected on edition {edition_id}")
                conn.execute("DELETE FROM alias_mappings WHERE edition_id = ?", (edition_id,))

            for item in aliases:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO alias_mappings (
                        edition_id, alias_code, target_code, brand, weight, rule_type
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        edition_id,
                        str(item["alias_code"]).strip().upper(),
                        str(item["target_code"]).strip().upper(),
                        str(item.get("brand", "ISO")).strip().upper(),
                        float(item.get("weight", 0.95)),
                        str(item.get("rule_type", "alias")).strip().lower(),
                    ),
                )
        return self.get_edition(edition_id)  # type: ignore[return-value]

    def update_edition_status(
        self,
        edition_id: str,
        new_status: str,
        expected_lock_version: int,
        canary_ratio: float | None = None,
        notes: str | None = None,
    ) -> dict[str, Any]:
        """Transition an edition status under strict optimistic locking and recompute fingerprint."""
        now = utc_now_iso()
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM lexicon_editions WHERE edition_id = ?",
                (edition_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"Edition {edition_id} not found")
            current_version = int(row["lock_version"])
            if expected_lock_version != current_version:
                raise OptimisticLockError(
                    f"Stale lock_version={expected_lock_version} for {edition_id}; current={current_version}"
                )
            aliases = [
                dict(a)
                for a in conn.execute(
                    "SELECT alias_code, target_code, brand, weight, rule_type FROM alias_mappings WHERE edition_id = ?",
                    (edition_id,),
                ).fetchall()
            ]
            next_ratio = float(row["canary_ratio"]) if canary_ratio is None else float(canary_ratio)
            next_notes = str(row["notes"]) if notes is None else notes
            next_version = current_version + 1
            fingerprint = compute_edition_fingerprint(
                edition_id,
                new_status,
                str(row["effective_start"]),
                str(row["effective_end"]),
                next_ratio,
                next_version,
                aliases,
            )
            cursor = conn.execute(
                """
                UPDATE lexicon_editions
                SET status = ?, canary_ratio = ?, lock_version = ?, fingerprint = ?,
                    notes = ?, updated_at = ?
                WHERE edition_id = ? AND lock_version = ?
                """,
                (
                    new_status,
                    next_ratio,
                    next_version,
                    fingerprint,
                    next_notes,
                    now,
                    edition_id,
                    current_version,
                ),
            )
            if cursor.rowcount != 1:
                raise OptimisticLockError(f"Concurrent modification detected on edition {edition_id}")
        return self.get_edition(edition_id)  # type: ignore[return-value]

    def get_edition(self, edition_id: str) -> dict[str, Any] | None:
        with self.readonly() as conn:
            row = conn.execute(
                "SELECT * FROM lexicon_editions WHERE edition_id = ?",
                (edition_id,),
            ).fetchone()
            if row is None:
                return None
            aliases = [
                dict(a)
                for a in conn.execute(
                    """
                    SELECT alias_code, target_code, brand, weight, rule_type
                    FROM alias_mappings
                    WHERE edition_id = ?
                    ORDER BY alias_code ASC, target_code ASC, brand ASC
                    """,
                    (edition_id,),
                ).fetchall()
            ]
            item = dict(row)
            item["aliases"] = aliases
            return item

    def list_editions(self, statuses: tuple[str, ...] | None = None) -> list[dict[str, Any]]:
        with self.readonly() as conn:
            if statuses:
                placeholders = ",".join("?" for _ in statuses)
                rows = conn.execute(
                    f"SELECT * FROM lexicon_editions WHERE status IN ({placeholders}) ORDER BY effective_start ASC, edition_id ASC",
                    statuses,
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM lexicon_editions ORDER BY effective_start ASC, edition_id ASC"
                ).fetchall()
            results: list[dict[str, Any]] = []
            for row in rows:
                item = dict(row)
                item["aliases"] = [
                    dict(a)
                    for a in conn.execute(
                        """
                        SELECT alias_code, target_code, brand, weight, rule_type
                        FROM alias_mappings
                        WHERE edition_id = ?
                        ORDER BY alias_code ASC, target_code ASC, brand ASC
                        """,
                        (item["edition_id"],),
                    ).fetchall()
                ]
                results.append(item)
            return results

    def put_cache_entry(
        self,
        cache_key: str,
        normalized_query: str,
        edition_id: str,
        edition_fingerprint: str,
        config_hash: str,
        payload: dict[str, Any],
        expires_at: int,
        calibration_fingerprint: str = "",
    ) -> None:
        now = utc_now_iso()
        serialized = json.dumps(payload, sort_keys=True, ensure_ascii=False)
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO rewrite_cache (
                    cache_key, normalized_query, edition_id, edition_fingerprint,
                    config_hash, calibration_fingerprint, payload_json, created_at, expires_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cache_key,
                    normalized_query,
                    edition_id,
                    edition_fingerprint,
                    config_hash,
                    calibration_fingerprint,
                    serialized,
                    now,
                    int(expires_at),
                ),
            )

    def get_cache_entry(self, cache_key: str) -> dict[str, Any] | None:
        with self.readonly() as conn:
            row = conn.execute(
                "SELECT * FROM rewrite_cache WHERE cache_key = ?",
                (cache_key,),
            ).fetchone()
            if row is None:
                return None
            record = dict(row)
            record["payload"] = json.loads(record["payload_json"])
            return record

    def invalidate_cache_for_edition(self, edition_id: str) -> int:
        with self.transaction() as conn:
            cursor = conn.execute("DELETE FROM rewrite_cache WHERE edition_id = ?", (edition_id,))
            return int(cursor.rowcount)

    def invalidate_mismatched_cache(
        self,
        edition_id: str,
        active_fingerprint: str,
        active_config_hash: str,
        active_calibration_fingerprint: str | None = None,
    ) -> int:
        with self.transaction() as conn:
            if active_calibration_fingerprint is None:
                cursor = conn.execute(
                    """
                    DELETE FROM rewrite_cache
                    WHERE edition_id = ?
                      AND (edition_fingerprint != ? OR config_hash != ?)
                    """,
                    (edition_id, active_fingerprint, active_config_hash),
                )
            else:
                cursor = conn.execute(
                    """
                    DELETE FROM rewrite_cache
                    WHERE edition_id = ?
                      AND (edition_fingerprint != ? OR config_hash != ?
                           OR calibration_fingerprint != ?)
                    """,
                    (
                        edition_id,
                        active_fingerprint,
                        active_config_hash,
                        active_calibration_fingerprint,
                    ),
                )
            return int(cursor.rowcount)

    def invalidate_cache_for_calibration(
        self,
        edition_id: str,
        active_calibration_fingerprint: str,
    ) -> int:
        """Evict every cached rewrite of an edition whose calibration fingerprint is stale (TRAP-61)."""
        with self.transaction() as conn:
            cursor = conn.execute(
                """
                DELETE FROM rewrite_cache
                WHERE edition_id = ? AND calibration_fingerprint != ?
                """,
                (edition_id, active_calibration_fingerprint),
            )
            return int(cursor.rowcount)

    def put_edition_calibration(self, calibration: dict[str, Any]) -> None:
        """Upsert the independent calibration parameters owned by one lexicon edition."""
        now = utc_now_iso()
        with self.transaction() as conn:
            existing = conn.execute(
                "SELECT edition_id, created_at FROM edition_calibration WHERE edition_id = ?",
                (str(calibration["edition_id"]),),
            ).fetchone()
            created_at = str(existing["created_at"]) if existing is not None else now
            conn.execute(
                """
                INSERT OR REPLACE INTO edition_calibration (
                    edition_id, edition_fingerprint, temperature,
                    ood_min_confidence, ood_max_entropy, ood_min_margin,
                    calibration_fingerprint, fit_status, id_sample_count, ood_sample_count,
                    nll_before, nll_after, ece_before, ece_after, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(calibration["edition_id"]),
                    str(calibration["edition_fingerprint"]),
                    float(calibration["temperature"]),
                    float(calibration["ood_min_confidence"]),
                    float(calibration["ood_max_entropy"]),
                    float(calibration["ood_min_margin"]),
                    str(calibration["calibration_fingerprint"]),
                    str(calibration.get("fit_status", "prior_only")),
                    int(calibration.get("id_sample_count", 0)),
                    int(calibration.get("ood_sample_count", 0)),
                    float(calibration.get("nll_before", 0.0)),
                    float(calibration.get("nll_after", 0.0)),
                    float(calibration.get("ece_before", 0.0)),
                    float(calibration.get("ece_after", 0.0)),
                    created_at,
                    now,
                ),
            )

    def get_edition_calibration(self, edition_id: str) -> dict[str, Any] | None:
        """Return the persisted calibration row for an edition, or None when it has never been fitted."""
        with self.readonly() as conn:
            row = conn.execute(
                "SELECT * FROM edition_calibration WHERE edition_id = ?",
                (edition_id,),
            ).fetchone()
            return dict(row) if row is not None else None

    def list_edition_calibrations(self) -> list[dict[str, Any]]:
        with self.readonly() as conn:
            rows = conn.execute(
                "SELECT * FROM edition_calibration ORDER BY updated_at DESC, edition_id ASC"
            ).fetchall()
            return [dict(r) for r in rows]

    def count_cache_entries(self, edition_id: str | None = None) -> int:
        with self.readonly() as conn:
            if edition_id:
                row = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM rewrite_cache WHERE edition_id = ?",
                    (edition_id,),
                ).fetchone()
            else:
                row = conn.execute("SELECT COUNT(*) AS cnt FROM rewrite_cache").fetchone()
            return int(row["cnt"]) if row else 0

    def record_telemetry(
        self,
        edition_id: str,
        query_id: str,
        is_ood: bool,
        has_error: bool,
        calibrated_confidence: float,
    ) -> None:
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO telemetry_events (
                    edition_id, query_id, is_ood, has_error, calibrated_confidence, recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    edition_id,
                    query_id,
                    1 if is_ood else 0,
                    1 if has_error else 0,
                    float(calibrated_confidence),
                    utc_now_iso(),
                ),
            )

    def list_telemetry(self, edition_id: str, limit: int = 100) -> list[dict[str, Any]]:
        with self.readonly() as conn:
            rows = conn.execute(
                """
                SELECT event_id, edition_id, query_id, is_ood, has_error, calibrated_confidence, recorded_at
                FROM telemetry_events
                WHERE edition_id = ?
                ORDER BY event_id DESC
                LIMIT ?
                """,
                (edition_id, int(limit)),
            ).fetchall()
            return [dict(r) for r in rows]

    def record_propagation_event(
        self,
        action: str,
        source_edition_id: str,
        target_edition_id: str,
        invalidated_cache_rows: int,
        reason: str,
    ) -> int:
        with self.transaction() as conn:
            cursor = conn.execute(
                """
                INSERT INTO propagation_events (
                    action, source_edition_id, target_edition_id,
                    invalidated_cache_rows, reason, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    action,
                    source_edition_id,
                    target_edition_id,
                    int(invalidated_cache_rows),
                    reason,
                    utc_now_iso(),
                ),
            )
            return int(cursor.lastrowid)

    def list_propagation_events(self, limit: int = 50) -> list[dict[str, Any]]:
        with self.readonly() as conn:
            rows = conn.execute(
                "SELECT * FROM propagation_events ORDER BY event_id DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
            return [dict(r) for r in rows]

    def write_audit_receipt(self, record: dict[str, Any]) -> None:
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO audit_receipts (
                    receipt_id, query_id, tenant_id, raw_query, edition_id,
                    edition_fingerprint, config_hash, cache_status, decision,
                    top_canonical, calibrated_confidence, payload_json, receipt_hash, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record["receipt_id"],
                    record["query_id"],
                    record["tenant_id"],
                    record["raw_query"],
                    record["edition_id"],
                    record["edition_fingerprint"],
                    record["config_hash"],
                    record["cache_status"],
                    record["decision"],
                    record["top_canonical"],
                    float(record["calibrated_confidence"]),
                    json.dumps(record["payload"], sort_keys=True, ensure_ascii=False),
                    record["receipt_hash"],
                    record["created_at"],
                ),
            )

    def list_audit_receipts(self, limit: int = 50) -> list[dict[str, Any]]:
        with self.readonly() as conn:
            rows = conn.execute(
                "SELECT * FROM audit_receipts ORDER BY created_at DESC, receipt_id DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
            out: list[dict[str, Any]] = []
            for row in rows:
                item = dict(row)
                item["payload"] = json.loads(item["payload_json"])
                out.append(item)
            return out

    def seed_from_json(self, json_path: str | Path) -> list[str]:
        """Idempotently load sample editions from JSON if database is empty."""
        data = json.loads(Path(json_path).read_text(encoding="utf-8"))
        seeded: list[str] = []
        for ed in data.get("editions", []):
            existing = self.get_edition(ed["edition_id"])
            if existing is not None:
                continue
            self.upsert_edition(
                edition_id=ed["edition_id"],
                status=ed["status"],
                effective_start=ed["effective_start"],
                effective_end=ed["effective_end"],
                canary_ratio=float(ed.get("canary_ratio", 0.0)),
                aliases=list(ed.get("aliases", [])),
                notes=str(ed.get("notes", "")),
                expected_lock_version=0,
            )
            seeded.append(ed["edition_id"])
        return seeded
