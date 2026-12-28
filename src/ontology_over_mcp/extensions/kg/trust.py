"""
Three-Tier Epistemic Trust Model & Provenance Ledger for the Knowledge Graph Extension.

Enforces strict Fail-Safe epistemic separation:
- `live_authoritative`: Live transactional tool outputs & structured mappings -> core `session.abox`.
- `curated_kg`: Audited enterprise CMDB / asset registries -> extension `curated_graph`;
  only triples whose predicate is in `allowed_gate_predicates` may enter strict SHACL gating.
- `extracted_kg`: LLM / GraphRAG extracted unstructured knowledge -> extension `advisory_graph`;
  NEVER permitted to satisfy strict SHACL preconditions, used exclusively for agent querying,
  entity explanation, and advisory risk warnings.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Sequence

from rdflib import Graph

from ...lifter import RDF_TYPE_IRI, triple_key

TRUST_LIVE_AUTHORITATIVE = "live_authoritative"
TRUST_CURATED_KG = "curated_kg"
TRUST_EXTRACTED_KG = "extracted_kg"
VALID_TRUST_TIERS: tuple[str, ...] = (
    TRUST_LIVE_AUTHORITATIVE,
    TRUST_CURATED_KG,
    TRUST_EXTRACTED_KG,
)

DEFAULT_CURATED_GATE_PREDICATES: frozenset[str] = frozenset({RDF_TYPE_IRI})
KG_EXTENSION_STATE_KEY = "kg"


@dataclass(frozen=True)
class FactProvenance:
    """Triple-level provenance and epistemic trust metadata."""

    source_id: str
    trust_tier: str
    observed_at: float = field(default_factory=time.time)
    confidence: float = 1.0
    evidence: str | None = None
    expires_at: float | None = None

    def __post_init__(self) -> None:
        if self.trust_tier not in VALID_TRUST_TIERS:
            raise ValueError(
                f"trust_tier must be one of {VALID_TRUST_TIERS}, got {self.trust_tier!r}"
            )
        if not (0.0 <= self.confidence <= 1.0):
            raise ValueError(f"confidence must be within [0.0, 1.0], got {self.confidence!r}")

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "source_id": self.source_id,
            "trust_tier": self.trust_tier,
            "observed_at": self.observed_at,
            "confidence": self.confidence,
        }
        if self.evidence is not None:
            out["evidence"] = self.evidence
        if self.expires_at is not None:
            out["expires_at"] = self.expires_at
        return out

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> FactProvenance:
        raw_exp = data.get("expires_at")
        return cls(
            source_id=str(data["source_id"]),
            trust_tier=str(data["trust_tier"]),
            observed_at=float(data.get("observed_at", time.time())),
            confidence=float(data.get("confidence", 1.0)),
            evidence=str(data["evidence"]) if data.get("evidence") is not None else None,
            expires_at=float(raw_exp) if raw_exp is not None else None,
        )


@dataclass(frozen=True)
class ProvenancedTriple:
    """An RDF triple paired with its epistemic trust and provenance metadata."""

    subject: Any
    predicate: Any
    obj: Any
    provenance: FactProvenance

    @property
    def triple(self) -> tuple[Any, Any, Any]:
        return (self.subject, self.predicate, self.obj)


@dataclass
class KGSessionLedger:
    """
    Extension-owned per-workflow ledger persisted transparently inside
    `session.extension_state["kg"]` so SQLite/Redis workflow continuity works out-of-the-box.
    """

    curated_graph: Graph = field(default_factory=Graph)
    advisory_graph: Graph = field(default_factory=Graph)
    provenance: dict[tuple[str, str, str], FactProvenance] = field(default_factory=dict)
    advisory_provenance: dict[tuple[str, str, str], FactProvenance] = field(default_factory=dict)
    gate_eligible_keys: set[tuple[str, str, str]] = field(default_factory=set)
    pull_timestamps: dict[str, float] = field(default_factory=dict)

    def prune_expired(self, now: float | None = None) -> int:
        current = time.time() if now is None else now
        expired_trusted = {
            k
            for k, prov in self.provenance.items()
            if prov.expires_at is not None and prov.expires_at <= current
        }
        expired_advisory = {
            k
            for k, prov in self.advisory_provenance.items()
            if prov.expires_at is not None and prov.expires_at <= current
        }
        if not expired_trusted and not expired_advisory:
            return 0

        removed = 0
        if expired_trusted:
            to_del = [t for t in self.curated_graph if triple_key(t) in expired_trusted]
            for t in to_del:
                self.curated_graph.remove(t)
                removed += 1
            for k in expired_trusted:
                self.provenance.pop(k, None)
                self.gate_eligible_keys.discard(k)

        if expired_advisory:
            to_del_adv = [t for t in self.advisory_graph if triple_key(t) in expired_advisory]
            for t in to_del_adv:
                self.advisory_graph.remove(t)
                removed += 1
            for k in expired_advisory:
                self.advisory_provenance.pop(k, None)
        return removed

    def ingest_triples(
        self,
        items: Sequence[ProvenancedTriple],
        *,
        allowed_gate_predicates: frozenset[str] = DEFAULT_CURATED_GATE_PREDICATES,
        live_abox: Graph | None = None,
        live_fact_expiries: dict[tuple[str, str, str], float] | None = None,
    ) -> dict[str, int]:
        """Route incoming triples strictly according to their epistemic trust tier."""
        counts = {"live_authoritative": 0, "curated_kg": 0, "extracted_kg": 0}
        for item in items:
            t = item.triple
            tk = triple_key(t)
            tier = item.provenance.trust_tier

            if tier == TRUST_LIVE_AUTHORITATIVE:
                if live_abox is not None:
                    if t not in live_abox:
                        counts["live_authoritative"] += 1
                    live_abox.add(t)
                    if live_fact_expiries is not None and item.provenance.expires_at is not None:
                        live_fact_expiries[tk] = item.provenance.expires_at
                self.provenance[tk] = item.provenance
                continue

            if tier == TRUST_CURATED_KG:
                if t not in self.curated_graph:
                    counts["curated_kg"] += 1
                self.curated_graph.add(t)
                self.provenance[tk] = item.provenance
                if str(item.predicate) in allowed_gate_predicates:
                    self.gate_eligible_keys.add(tk)
                continue

            # TRUST_EXTRACTED_KG: strictly isolated into advisory_graph & advisory_provenance, NEVER gate-eligible!
            if t not in self.advisory_graph:
                counts["extracted_kg"] += 1
            self.advisory_graph.add(t)
            self.advisory_provenance[tk] = item.provenance

        return counts

    def gate_eligible_triples(self) -> list[tuple[Any, Any, Any]]:
        """Return ONLY curated_kg triples explicitly authorized by predicate whitelist."""
        if not self.gate_eligible_keys:
            return []
        return [t for t in self.curated_graph if triple_key(t) in self.gate_eligible_keys]

    def to_state_dict(self) -> dict[str, Any]:
        curated_nt = self.curated_graph.serialize(format="nt")
        if isinstance(curated_nt, bytes):
            curated_nt = curated_nt.decode("utf-8")
        advisory_nt = self.advisory_graph.serialize(format="nt")
        if isinstance(advisory_nt, bytes):
            advisory_nt = advisory_nt.decode("utf-8")
        return {
            "curated_nt": curated_nt,
            "advisory_nt": advisory_nt,
            "provenance": [
                [k[0], k[1], k[2], prov.to_dict()] for k, prov in self.provenance.items()
            ],
            "advisory_provenance": [
                [k[0], k[1], k[2], prov.to_dict()] for k, prov in self.advisory_provenance.items()
            ],
            "gate_eligible_keys": [[k[0], k[1], k[2]] for k in sorted(self.gate_eligible_keys)],
            "pull_timestamps": dict(self.pull_timestamps),
        }

    @classmethod
    def from_state_dict(cls, data: dict[str, Any] | None) -> KGSessionLedger:
        if not isinstance(data, dict):
            return cls()
        curated = Graph()
        c_nt = str(data.get("curated_nt") or "").strip()
        if c_nt:
            curated.parse(data=c_nt, format="nt")

        advisory = Graph()
        a_nt = str(data.get("advisory_nt") or "").strip()
        if a_nt:
            advisory.parse(data=a_nt, format="nt")

        prov_map: dict[tuple[str, str, str], FactProvenance] = {}
        for row in data.get("provenance") or []:
            if isinstance(row, list) and len(row) == 4 and isinstance(row[3], dict):
                prov_map[(str(row[0]), str(row[1]), str(row[2]))] = FactProvenance.from_dict(row[3])

        adv_prov_map: dict[tuple[str, str, str], FactProvenance] = {}
        for row in data.get("advisory_provenance") or []:
            if isinstance(row, list) and len(row) == 4 and isinstance(row[3], dict):
                adv_prov_map[(str(row[0]), str(row[1]), str(row[2]))] = FactProvenance.from_dict(row[3])

        gate_keys: set[tuple[str, str, str]] = set()
        for row in data.get("gate_eligible_keys") or []:
            if isinstance(row, list) and len(row) == 3:
                gate_keys.add((str(row[0]), str(row[1]), str(row[2])))

        pull_ts = {
            str(k): float(v) for k, v in (data.get("pull_timestamps") or {}).items()
        }
        return cls(
            curated_graph=curated,
            advisory_graph=advisory,
            provenance=prov_map,
            advisory_provenance=adv_prov_map,
            gate_eligible_keys=gate_keys,
            pull_timestamps=pull_ts,
        )

    @classmethod
    def load_from_session(cls, session: Any) -> KGSessionLedger:
        ext_state = getattr(session, "extension_state", None)
        if not isinstance(ext_state, dict):
            return cls()
        return cls.from_state_dict(ext_state.get(KG_EXTENSION_STATE_KEY))

    def save_to_session(self, session: Any) -> None:
        ext_state = getattr(session, "extension_state", None)
        if isinstance(ext_state, dict):
            ext_state[KG_EXTENSION_STATE_KEY] = self.to_state_dict()
