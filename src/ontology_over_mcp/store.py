"""
Pluggable Ephemeral & Stateless Workflow State Stores (`InMemoryWorkflowStore`,
`SQLiteWorkflowStore`, optional `RedisWorkflowStore`) and HMAC-SHA256
`WorkflowReceiptCodec` for Ontology over MCP.

Supports:
- Origin + Principal + Workflow scoping `(origin_id, principal_id, workflow_id)`
- Per-fact TTL expiration (`prune_expired_facts`)
- Bounded LRU & idle-TTL session eviction
- Bounded in-memory audit traces
- Cross-request / multi-process persistence for stateless MCP (SEP-2575 / Streamable HTTP)
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import pathlib
import sqlite3
import threading
import time
from abc import ABC, abstractmethod
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any

from rdflib import Graph

from .lifter import triple_key

WorkflowKey = tuple[str, str, str]  # (origin_id, principal_id, workflow_id)

DEFAULT_SESSION_TTL_SECONDS = 1800.0
DEFAULT_MAX_SESSIONS = 1024
DEFAULT_MAX_AUDIT_ENTRIES = 500


@dataclass
class EphemeralSessionState:
    """Origin-, principal-, and workflow-scoped transient knowledge state."""

    origin_id: str
    session_id: str
    principal_id: str = "anonymous"
    abox: Graph = field(default_factory=Graph)
    fact_expiries: dict[tuple[str, str, str], float] = field(default_factory=dict)
    loaded_ontologies: dict[str, str] = field(default_factory=dict)  # uri -> verified digest
    hydrated_ontologies: set[str] = field(default_factory=set, repr=False)
    owl_tbox: Graph = field(default_factory=Graph)
    shacl_tbox: Graph = field(default_factory=Graph)
    audit_trace: list[dict[str, Any]] = field(default_factory=list)
    extension_state: dict[str, Any] = field(default_factory=dict)
    created_at: float = field(default_factory=time.time)
    last_accessed_at: float = field(default_factory=time.time)

    def touch(self, now: float | None = None) -> None:
        self.last_accessed_at = time.time() if now is None else now

    def prune_expired_facts(self, now: float | None = None) -> int:
        """Remove any ABox triples whose per-fact TTL has expired."""
        if not self.fact_expiries:
            return 0
        current = time.time() if now is None else now
        expired_keys = {k for k, exp in self.fact_expiries.items() if exp <= current}
        if not expired_keys:
            return 0

        to_remove = [t for t in self.abox if triple_key(t) in expired_keys]
        for t in to_remove:
            self.abox.remove(t)
        for k in expired_keys:
            self.fact_expiries.pop(k, None)
        return len(to_remove)

    def append_audit(
        self,
        record: dict[str, Any],
        max_entries: int | None = DEFAULT_MAX_AUDIT_ENTRIES,
    ) -> None:
        self.audit_trace.append(record)
        if max_entries is not None and max_entries > 0 and len(self.audit_trace) > max_entries:
            overflow = len(self.audit_trace) - max_entries
            del self.audit_trace[:overflow]

    def to_persisted_dict(self) -> dict[str, Any]:
        """Serialize workflow ABox and metadata (TBox graphs are re-hydrated lazily from trusted fetchers)."""
        abox_nt = self.abox.serialize(format="nt")
        if isinstance(abox_nt, bytes):
            abox_nt = abox_nt.decode("utf-8")
        expiries_list = [
            [k[0], k[1], k[2], exp] for k, exp in self.fact_expiries.items()
        ]
        return {
            "origin_id": self.origin_id,
            "principal_id": self.principal_id,
            "session_id": self.session_id,
            "abox_nt": abox_nt,
            "fact_expiries": expiries_list,
            "loaded_ontologies": dict(self.loaded_ontologies),
            "audit_trace": list(self.audit_trace),
            "extension_state": dict(self.extension_state),
            "created_at": self.created_at,
            "last_accessed_at": self.last_accessed_at,
        }

    @classmethod
    def from_persisted_dict(cls, data: dict[str, Any]) -> EphemeralSessionState:
        abox = Graph()
        abox_nt = str(data.get("abox_nt") or "").strip()
        if abox_nt:
            abox.parse(data=abox_nt, format="nt")
        expiries: dict[tuple[str, str, str], float] = {}
        for item in data.get("fact_expiries") or []:
            if isinstance(item, list) and len(item) == 4:
                expiries[(str(item[0]), str(item[1]), str(item[2]))] = float(item[3])
        return cls(
            origin_id=str(data["origin_id"]),
            principal_id=str(data.get("principal_id", "anonymous")),
            session_id=str(data["session_id"]),
            abox=abox,
            fact_expiries=expiries,
            loaded_ontologies={
                str(k): str(v) for k, v in (data.get("loaded_ontologies") or {}).items()
            },
            hydrated_ontologies=set(),
            audit_trace=list(data.get("audit_trace") or []),
            extension_state=dict(data.get("extension_state") or {}),
            created_at=float(data.get("created_at", time.time())),
            last_accessed_at=float(data.get("last_accessed_at", time.time())),
        )


class WorkflowStateStore(ABC):
    """Abstract async storage backend for ephemeral and stateless MCP workflow state."""

    def __init__(
        self,
        session_ttl_seconds: float | None = DEFAULT_SESSION_TTL_SECONDS,
        max_sessions: int = DEFAULT_MAX_SESSIONS,
        max_audit_entries: int = DEFAULT_MAX_AUDIT_ENTRIES,
    ) -> None:
        if session_ttl_seconds is not None and session_ttl_seconds <= 0:
            raise ValueError("session_ttl_seconds must be > 0 or None.")
        if max_sessions <= 0:
            raise ValueError("max_sessions must be > 0.")
        self.session_ttl_seconds = session_ttl_seconds
        self.max_sessions = max_sessions
        self.max_audit_entries = max_audit_entries
        self._locks: dict[WorkflowKey, asyncio.Lock] = {}

    def session_lock(self, key: WorkflowKey) -> asyncio.Lock:
        """Return a per-workflow asyncio.Lock serializing concurrent calls within the same workflow."""
        lock = self._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[key] = lock
        return lock

    def _release_lock_if_idle(self, key: WorkflowKey) -> None:
        lock = self._locks.get(key)
        if lock is not None and not lock.locked():
            self._locks.pop(key, None)

    @abstractmethod
    async def get_or_create(self, key: WorkflowKey, now: float | None = None) -> EphemeralSessionState:
        """Load an existing non-expired workflow state or create a fresh one."""

    @abstractmethod
    async def save(self, key: WorkflowKey, state: EphemeralSessionState, now: float | None = None) -> None:
        """Persist updated workflow state back to the store."""

    @abstractmethod
    async def delete(self, key: WorkflowKey) -> None:
        """Explicitly remove a workflow state."""

    @abstractmethod
    async def prune_expired(self, now: float | None = None) -> int:
        """Evict all idle-expired workflow sessions and return the count removed."""

    def snapshot_legacy_sessions(self) -> dict[tuple[str, str], EphemeralSessionState]:
        """Optional view keyed by `(origin_id, session_id)` for inspection/tests."""
        return {}


class InMemoryWorkflowStore(WorkflowStateStore):
    """Bounded in-memory LRU + TTL store for local servers and short-lived proxies."""

    def __init__(
        self,
        session_ttl_seconds: float | None = DEFAULT_SESSION_TTL_SECONDS,
        max_sessions: int = DEFAULT_MAX_SESSIONS,
        max_audit_entries: int = DEFAULT_MAX_AUDIT_ENTRIES,
    ) -> None:
        super().__init__(
            session_ttl_seconds=session_ttl_seconds,
            max_sessions=max_sessions,
            max_audit_entries=max_audit_entries,
        )
        self._entries: OrderedDict[WorkflowKey, EphemeralSessionState] = OrderedDict()

    def prune_expired_sync(self, now: float | None = None) -> int:
        if self.session_ttl_seconds is None:
            return 0
        current = time.time() if now is None else now
        cutoff = current - self.session_ttl_seconds
        expired = [k for k, st in self._entries.items() if st.last_accessed_at <= cutoff]
        for k in expired:
            self._entries.pop(k, None)
            self._release_lock_if_idle(k)
        return len(expired)

    def _evict_lru_if_needed(self) -> None:
        while len(self._entries) > self.max_sessions:
            evicted_key, _ = self._entries.popitem(last=False)
            self._release_lock_if_idle(evicted_key)

    def get_or_create_sync(self, key: WorkflowKey, now: float | None = None) -> EphemeralSessionState:
        current = time.time() if now is None else now
        self.prune_expired_sync(current)
        existing = self._entries.get(key)
        if existing is not None:
            existing.touch(current)
            self._entries.move_to_end(key)
            return existing

        origin_id, principal_id, session_id = key
        state = EphemeralSessionState(
            origin_id=origin_id,
            principal_id=principal_id,
            session_id=session_id,
            created_at=current,
            last_accessed_at=current,
        )
        self._entries[key] = state
        self._evict_lru_if_needed()
        return state

    async def get_or_create(self, key: WorkflowKey, now: float | None = None) -> EphemeralSessionState:
        return self.get_or_create_sync(key, now=now)

    async def save(self, key: WorkflowKey, state: EphemeralSessionState, now: float | None = None) -> None:
        current = time.time() if now is None else now
        state.touch(current)
        self._entries[key] = state
        self._entries.move_to_end(key)
        self._evict_lru_if_needed()

    async def delete(self, key: WorkflowKey) -> None:
        self._entries.pop(key, None)
        self._release_lock_if_idle(key)

    async def prune_expired(self, now: float | None = None) -> int:
        return self.prune_expired_sync(now=now)

    def snapshot_legacy_sessions(self) -> dict[tuple[str, str], EphemeralSessionState]:
        out: dict[tuple[str, str], EphemeralSessionState] = {}
        for (origin_id, _principal, session_id), st in self._entries.items():
            out[(origin_id, session_id)] = st
        return out


class SQLiteWorkflowStore(WorkflowStateStore):
    """
    Zero-dependency SQLite-backed workflow store (WAL mode) enabling cross-request
    and cross-process state continuity for stateless MCP servers (SEP-2575 / HTTP).
    """

    def __init__(
        self,
        db_path: str | pathlib.Path,
        session_ttl_seconds: float | None = DEFAULT_SESSION_TTL_SECONDS,
        max_sessions: int = DEFAULT_MAX_SESSIONS,
        max_audit_entries: int = DEFAULT_MAX_AUDIT_ENTRIES,
    ) -> None:
        super().__init__(
            session_ttl_seconds=session_ttl_seconds,
            max_sessions=max_sessions,
            max_audit_entries=max_audit_entries,
        )
        self.db_path = pathlib.Path(db_path).resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._db_lock = threading.Lock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    def _init_schema(self) -> None:
        with self._db_lock, self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS workflow_sessions (
                    origin_id TEXT NOT NULL,
                    principal_id TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    last_accessed_at REAL NOT NULL,
                    expires_at REAL,
                    PRIMARY KEY (origin_id, principal_id, session_id)
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_workflow_last_accessed
                ON workflow_sessions (last_accessed_at)
                """
            )

    def _prune_expired_sync(self, conn: sqlite3.Connection, current: float) -> int:
        cur = conn.execute(
            "DELETE FROM workflow_sessions WHERE expires_at IS NOT NULL AND expires_at <= ?",
            (current,),
        )
        return int(cur.rowcount or 0)

    def _evict_lru_sync(self, conn: sqlite3.Connection) -> None:
        row = conn.execute("SELECT COUNT(*) FROM workflow_sessions").fetchone()
        count = int(row[0]) if row else 0
        overflow = count - self.max_sessions
        if overflow > 0:
            conn.execute(
                """
                DELETE FROM workflow_sessions
                WHERE rowid IN (
                    SELECT rowid FROM workflow_sessions
                    ORDER BY last_accessed_at ASC
                    LIMIT ?
                )
                """,
                (overflow,),
            )

    def _get_or_create_sync(self, key: WorkflowKey, current: float) -> EphemeralSessionState:
        origin_id, principal_id, session_id = key
        with self._db_lock, self._connect() as conn:
            self._prune_expired_sync(conn, current)
            row = conn.execute(
                """
                SELECT payload_json FROM workflow_sessions
                WHERE origin_id = ? AND principal_id = ? AND session_id = ?
                """,
                (origin_id, principal_id, session_id),
            ).fetchone()
            if row is not None:
                state = EphemeralSessionState.from_persisted_dict(json.loads(row[0]))
                state.touch(current)
                return state
        return EphemeralSessionState(
            origin_id=origin_id,
            principal_id=principal_id,
            session_id=session_id,
            created_at=current,
            last_accessed_at=current,
        )

    def _save_sync(self, key: WorkflowKey, state: EphemeralSessionState, current: float) -> None:
        origin_id, principal_id, session_id = key
        state.touch(current)
        expires_at = (
            current + self.session_ttl_seconds
            if self.session_ttl_seconds is not None
            else None
        )
        payload = json.dumps(state.to_persisted_dict(), ensure_ascii=False)
        with self._db_lock, self._connect() as conn:
            self._prune_expired_sync(conn, current)
            conn.execute(
                """
                INSERT INTO workflow_sessions (
                    origin_id, principal_id, session_id, payload_json, last_accessed_at, expires_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(origin_id, principal_id, session_id) DO UPDATE SET
                    payload_json = excluded.payload_json,
                    last_accessed_at = excluded.last_accessed_at,
                    expires_at = excluded.expires_at
                """,
                (origin_id, principal_id, session_id, payload, current, expires_at),
            )
            self._evict_lru_sync(conn)

    def _delete_sync(self, key: WorkflowKey) -> None:
        origin_id, principal_id, session_id = key
        with self._db_lock, self._connect() as conn:
            conn.execute(
                """
                DELETE FROM workflow_sessions
                WHERE origin_id = ? AND principal_id = ? AND session_id = ?
                """,
                (origin_id, principal_id, session_id),
            )

    def _prune_only_sync(self, current: float) -> int:
        with self._db_lock, self._connect() as conn:
            return self._prune_expired_sync(conn, current)

    async def get_or_create(self, key: WorkflowKey, now: float | None = None) -> EphemeralSessionState:
        current = time.time() if now is None else now
        return await asyncio.to_thread(self._get_or_create_sync, key, current)

    async def save(self, key: WorkflowKey, state: EphemeralSessionState, now: float | None = None) -> None:
        current = time.time() if now is None else now
        await asyncio.to_thread(self._save_sync, key, state, current)

    async def delete(self, key: WorkflowKey) -> None:
        await asyncio.to_thread(self._delete_sync, key)
        self._release_lock_if_idle(key)

    async def prune_expired(self, now: float | None = None) -> int:
        current = time.time() if now is None else now
        return await asyncio.to_thread(self._prune_only_sync, current)

    def snapshot_legacy_sessions(self) -> dict[tuple[str, str], EphemeralSessionState]:
        out: dict[tuple[str, str], EphemeralSessionState] = {}
        with self._db_lock, self._connect() as conn:
            rows = conn.execute("SELECT payload_json FROM workflow_sessions").fetchall()
            for (raw_json,) in rows:
                st = EphemeralSessionState.from_persisted_dict(json.loads(raw_json))
                out[(st.origin_id, st.session_id)] = st
        return out


class RedisWorkflowStore(WorkflowStateStore):
    """
    Optional Redis-backed store for distributed stateless MCP deployments.

    Accepts either an injected async Redis client (`client`) or a `redis_url`
    (requires optional `redis>=5` package when constructed from URL).
    """

    def __init__(
        self,
        redis_url: str | None = None,
        client: Any = None,
        key_prefix: str = "onto_mcp:wf:",
        session_ttl_seconds: float | None = DEFAULT_SESSION_TTL_SECONDS,
        max_sessions: int = DEFAULT_MAX_SESSIONS,
        max_audit_entries: int = DEFAULT_MAX_AUDIT_ENTRIES,
    ) -> None:
        super().__init__(
            session_ttl_seconds=session_ttl_seconds,
            max_sessions=max_sessions,
            max_audit_entries=max_audit_entries,
        )
        if client is None:
            if not redis_url:
                raise ValueError("Provide either 'client' or 'redis_url' for RedisWorkflowStore.")
            try:
                import redis.asyncio as aioredis
            except ImportError as exc:
                raise RuntimeError(
                    "RedisWorkflowStore requires the optional 'redis' package (`pip install redis`)."
                ) from exc
            client = aioredis.from_url(redis_url, decode_responses=True)
        self._client = client
        self.key_prefix = key_prefix

    def _redis_key(self, key: WorkflowKey) -> str:
        origin_id, principal_id, session_id = key
        digest = hashlib.sha256(f"{origin_id}\0{principal_id}\0{session_id}".encode("utf-8")).hexdigest()
        return f"{self.key_prefix}{digest}"

    async def get_or_create(self, key: WorkflowKey, now: float | None = None) -> EphemeralSessionState:
        current = time.time() if now is None else now
        raw = await self._client.get(self._redis_key(key))
        if raw is not None:
            text = raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)
            state = EphemeralSessionState.from_persisted_dict(json.loads(text))
            state.touch(current)
            return state
        origin_id, principal_id, session_id = key
        return EphemeralSessionState(
            origin_id=origin_id,
            principal_id=principal_id,
            session_id=session_id,
            created_at=current,
            last_accessed_at=current,
        )

    async def save(self, key: WorkflowKey, state: EphemeralSessionState, now: float | None = None) -> None:
        current = time.time() if now is None else now
        state.touch(current)
        payload = json.dumps(state.to_persisted_dict(), ensure_ascii=False)
        rkey = self._redis_key(key)
        if self.session_ttl_seconds is not None:
            await self._client.set(rkey, payload, ex=max(1, int(self.session_ttl_seconds)))
        else:
            await self._client.set(rkey, payload)

    async def delete(self, key: WorkflowKey) -> None:
        await self._client.delete(self._redis_key(key))
        self._release_lock_if_idle(key)

    async def prune_expired(self, now: float | None = None) -> int:
        # Redis handles expiration natively via key TTLs.
        return 0


class WorkflowReceiptCodec:
    """
    HMAC-SHA256 signed workflow receipt codec for stateless MCP (SEP-2575).

    Binds `(origin_id, principal_id, workflow_id, exp)` cryptographically so a
    stateless client cannot forge or cross-bind workflow handles across origins
    or principals.
    """

    def __init__(self, secret: str | bytes) -> None:
        raw_secret = secret.encode("utf-8") if isinstance(secret, str) else bytes(secret)
        if len(raw_secret) < 16:
            raise ValueError("WorkflowReceiptCodec secret must be at least 16 bytes.")
        self._secret = raw_secret

    @staticmethod
    def _b64e(data: bytes) -> str:
        return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")

    @staticmethod
    def _b64d(token: str) -> bytes:
        padding = "=" * (-len(token) % 4)
        return base64.urlsafe_b64decode(token + padding)

    def _sign(self, payload_b64: str) -> str:
        mac = hmac.new(self._secret, payload_b64.encode("ascii"), hashlib.sha256).digest()
        return self._b64e(mac)

    def issue(
        self,
        origin_id: str,
        workflow_id: str,
        principal_id: str = "anonymous",
        ttl_seconds: float = 900.0,
        now: float | None = None,
        extra_claims: dict[str, Any] | None = None,
    ) -> str:
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be > 0.")
        current = time.time() if now is None else now
        claims: dict[str, Any] = {
            "v": 1,
            "origin": origin_id,
            "principal": principal_id,
            "workflow_id": workflow_id,
            "iat": int(current),
            "exp": int(current + ttl_seconds),
        }
        if extra_claims:
            for k, v in extra_claims.items():
                if k not in claims:
                    claims[k] = v
        body = json.dumps(claims, separators=(",", ":"), sort_keys=True).encode("utf-8")
        payload_b64 = self._b64e(body)
        sig_b64 = self._sign(payload_b64)
        return f"v1.{payload_b64}.{sig_b64}"

    def verify(
        self,
        token: str,
        expected_origin_id: str,
        expected_principal_id: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        parts = token.strip().split(".")
        if len(parts) != 3 or parts[0] != "v1":
            raise ValueError("Malformed workflow receipt token.")
        _, payload_b64, sig_b64 = parts
        expected_sig = self._sign(payload_b64)
        if not hmac.compare_digest(sig_b64, expected_sig):
            raise ValueError("Invalid workflow receipt signature.")
        try:
            claims = json.loads(self._b64d(payload_b64).decode("utf-8"))
        except Exception as exc:
            raise ValueError("Corrupted workflow receipt payload.") from exc
        if not isinstance(claims, dict):
            raise ValueError("Workflow receipt payload must be a JSON object.")

        current = time.time() if now is None else now
        exp = float(claims.get("exp", 0))
        if current >= exp:
            raise ValueError("Workflow receipt has expired.")
        if claims.get("origin") != expected_origin_id:
            raise ValueError("Workflow receipt origin mismatch.")
        if expected_principal_id is not None and claims.get("principal") != expected_principal_id:
            raise ValueError("Workflow receipt principal mismatch.")
        if not claims.get("workflow_id"):
            raise ValueError("Workflow receipt missing workflow_id.")
        return claims
