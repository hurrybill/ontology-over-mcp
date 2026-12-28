"""
Pluggable Knowledge Graph & Structured Data Connectors for `KnowledgeGraphExtension`.

Supports scoped, on-demand k-hop subgraph retrieval with strict triple & timeout caps:
1. `RDFFileKGConnector`       : Local `.ttl` / `.nt` / `.jsonld` / `.rdf` graphs (zero extra deps)
2. `PropertyGraphKGConnector` : Neo4j / GraphRAG / LLM-extracted `{nodes, edges}` JSON graphs + `KGAlignmentSpec`
3. `SPARQLKGConnector`        : Standard W3C SPARQL 1.1 HTTP endpoints (Fuseki, GraphDB, Oxigraph, Virtuoso)
4. `StructuredSQLiteMapper`   : Parameterized SQLite structured table -> RDF mapping
5. `Neo4jBoltKGConnector`     : Optional native Neo4j Bolt driver adapter (`pip install ontology-over-mcp[neo4j]`)
"""

from __future__ import annotations

import asyncio
import json
import pathlib
import re
import sqlite3
import time
import urllib.parse
import urllib.request
from abc import ABC, abstractmethod
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Sequence

from rdflib import Graph, Literal, RDF, URIRef

from ...contracts import FieldTripleRule, XSD_STRING
from ...lifter import DEFAULT_ENTITY_PREFIX, RDF_TYPE_IRI, _TermAdapter
from .trust import (
    DEFAULT_CURATED_GATE_PREDICATES,
    TRUST_CURATED_KG,
    TRUST_EXTRACTED_KG,
    TRUST_LIVE_AUTHORITATIVE,
    VALID_TRUST_TIERS,
    FactProvenance,
    ProvenancedTriple,
)

_SAFE_SQL_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_UNSAFE_SPARQL_IRI_RE = re.compile(r'[\s<>"{}|\\^`\x00-\x1f\x7f]')


@dataclass(frozen=True)
class KGAlignmentSpec:
    """
    Declarative alignment rules mapping external Property Graph / LLM-extracted KG
    labels, edge types, properties, and entity aliases onto TBox IRIs.
    """

    default_namespace: str
    entity_prefix: str = DEFAULT_ENTITY_PREFIX
    class_map: dict[str, str] = field(default_factory=dict)
    relation_map: dict[str, str] = field(default_factory=dict)
    property_map: dict[str, tuple[str, str]] = field(default_factory=dict)  # prop -> (pred_iri, xsd_iri)
    entity_aliases: dict[str, str] = field(default_factory=dict)
    canonical_patterns: tuple[tuple[str, str], ...] = ()
    confidence_field: str = "confidence"
    evidence_field: str = "evidence"

    def _expand_iri(self, raw: str) -> str:
        clean = raw.strip()
        if clean.startswith(("http://", "https://", "urn:")):
            return clean
        return f"{self.default_namespace}{clean}"

    def canonicalize_entity_id(self, raw_id: str) -> str:
        clean = str(raw_id).strip()
        if clean in self.entity_aliases:
            return self.entity_aliases[clean]
        for pattern, repl in self.canonical_patterns:
            updated = re.sub(pattern, repl, clean)
            if updated != clean:
                clean = updated
                if clean in self.entity_aliases:
                    return self.entity_aliases[clean]
        return clean

    def resolve_class_iri(self, label: str) -> str | None:
        clean = label.strip()
        if not clean:
            return None
        if clean in self.class_map:
            return self._expand_iri(self.class_map[clean])
        if clean.startswith(("http://", "https://", "urn:")):
            return clean
        return None

    def resolve_relation_iri(self, rel_type: str) -> str | None:
        clean = rel_type.strip()
        if not clean:
            return None
        if clean in self.relation_map:
            return self._expand_iri(self.relation_map[clean])
        if clean.startswith(("http://", "https://", "urn:")):
            return clean
        return None

    def resolve_property(self, prop_name: str) -> tuple[str, str] | None:
        clean = prop_name.strip()
        if clean in self.property_map:
            pred, dt = self.property_map[clean]
            return self._expand_iri(pred), dt
        return None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> KGAlignmentSpec:
        ns = str(data.get("default_namespace", "")).strip()
        if ns and not ns.endswith(("#", "/")):
            ns += "#"

        prop_map: dict[str, tuple[str, str]] = {}
        for k, v in (data.get("property_map") or {}).items():
            if isinstance(v, str):
                prop_map[str(k)] = (v, XSD_STRING)
            elif isinstance(v, dict):
                prop_map[str(k)] = (str(v["predicate"]), str(v.get("datatype", XSD_STRING)))
            elif isinstance(v, (list, tuple)) and len(v) == 2:
                prop_map[str(k)] = (str(v[0]), str(v[1]))

        patterns: list[tuple[str, str]] = []
        for item in data.get("canonical_patterns") or []:
            if isinstance(item, (list, tuple)) and len(item) == 2:
                patterns.append((str(item[0]), str(item[1])))
            elif isinstance(item, dict) and "pattern" in item and "replacement" in item:
                patterns.append((str(item["pattern"]), str(item["replacement"])))

        return cls(
            default_namespace=ns,
            entity_prefix=str(data.get("entity_prefix", DEFAULT_ENTITY_PREFIX)),
            class_map={str(k): str(v) for k, v in (data.get("class_map") or {}).items()},
            relation_map={str(k): str(v) for k, v in (data.get("relation_map") or {}).items()},
            property_map=prop_map,
            entity_aliases={str(k): str(v) for k, v in (data.get("entity_aliases") or {}).items()},
            canonical_patterns=tuple(patterns),
            confidence_field=str(data.get("confidence_field", "confidence")),
            evidence_field=str(data.get("evidence_field", "evidence")),
        )


@dataclass
class SubgraphPullResult:
    """Bounded subgraph batch returned by a `KnowledgeGraphConnector`."""

    source_id: str
    trust_tier: str
    triples: list[ProvenancedTriple]
    truncated: bool = False
    elapsed_ms: float = 0.0


class KnowledgeGraphConnector(ABC):
    """Base interface for pluggable external KG and structured data connectors."""

    def __init__(
        self,
        *,
        source_id: str,
        trust_tier: str = TRUST_EXTRACTED_KG,
        allowed_gate_predicates: Sequence[str] | frozenset[str] | None = None,
        cache_ttl_seconds: float = 300.0,
        max_triples_per_pull: int = 500,
        timeout_seconds: float = 2.0,
        entity_prefix: str = DEFAULT_ENTITY_PREFIX,
    ) -> None:
        if not source_id or not source_id.strip():
            raise ValueError("source_id must be a non-empty string.")
        if trust_tier not in VALID_TRUST_TIERS:
            raise ValueError(f"trust_tier must be one of {VALID_TRUST_TIERS}, got {trust_tier!r}")
        if cache_ttl_seconds <= 0:
            raise ValueError("cache_ttl_seconds must be > 0.")
        if max_triples_per_pull <= 0:
            raise ValueError("max_triples_per_pull must be > 0.")
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be > 0.")

        self.source_id = source_id.strip()
        self.trust_tier = trust_tier
        # Fail-Safe invariant: extracted_kg NEVER permits any predicate to enter strict SHACL gating.
        if trust_tier == TRUST_EXTRACTED_KG:
            self.allowed_gate_predicates: frozenset[str] = frozenset()
        elif allowed_gate_predicates is not None:
            self.allowed_gate_predicates = frozenset(str(p) for p in allowed_gate_predicates)
        elif trust_tier == TRUST_CURATED_KG:
            self.allowed_gate_predicates = DEFAULT_CURATED_GATE_PREDICATES
        else:
            self.allowed_gate_predicates = frozenset()

        self.cache_ttl_seconds = cache_ttl_seconds
        self.max_triples_per_pull = max_triples_per_pull
        self.timeout_seconds = timeout_seconds
        self.entity_prefix = entity_prefix
        self.terms = _TermAdapter(use_rdflib=True)

    @abstractmethod
    async def fetch_subgraph(
        self,
        *,
        entity_ids: Sequence[str] = (),
        class_iris: Sequence[str] = (),
        max_hops: int = 2,
        limit: int | None = None,
    ) -> SubgraphPullResult:
        """Fetch a bounded, scoped k-hop subgraph matching seed entities and/or target classes."""

    def describe(self) -> dict[str, Any]:
        return {
            "source_id": self.source_id,
            "connector_type": type(self).__name__,
            "trust_tier": self.trust_tier,
            "allowed_gate_predicates": sorted(self.allowed_gate_predicates),
            "cache_ttl_seconds": self.cache_ttl_seconds,
            "max_triples_per_pull": self.max_triples_per_pull,
        }


def _guess_rdf_format(path: pathlib.Path) -> str:
    suffix = path.suffix.lower()
    if suffix == ".nt":
        return "nt"
    if suffix in (".jsonld", ".json"):
        return "json-ld"
    if suffix in (".rdf", ".xml"):
        return "xml"
    return "turtle"


class RDFFileKGConnector(KnowledgeGraphConnector):
    """Connects to a local RDF file (`.ttl`, `.nt`, `.jsonld`, `.rdf`) with scoped k-hop BFS."""

    def __init__(
        self,
        *,
        source_id: str,
        path: str | pathlib.Path,
        trust_tier: str = TRUST_CURATED_KG,
        allowed_gate_predicates: Sequence[str] | frozenset[str] | None = None,
        cache_ttl_seconds: float = 300.0,
        max_triples_per_pull: int = 500,
        entity_prefix: str = DEFAULT_ENTITY_PREFIX,
        rdf_format: str | None = None,
        default_confidence: float = 1.0,
    ) -> None:
        super().__init__(
            source_id=source_id,
            trust_tier=trust_tier,
            allowed_gate_predicates=allowed_gate_predicates,
            cache_ttl_seconds=cache_ttl_seconds,
            max_triples_per_pull=max_triples_per_pull,
            entity_prefix=entity_prefix,
        )
        self.path = pathlib.Path(path).resolve()
        self.rdf_format = rdf_format or _guess_rdf_format(self.path)
        self.default_confidence = default_confidence
        self._cached_mtime: float = -1.0
        self._cached_graph: Graph | None = None

    def _load_graph_sync(self) -> Graph:
        stat = self.path.stat()
        if self._cached_graph is not None and stat.st_mtime == self._cached_mtime:
            return self._cached_graph
        g = Graph()
        g.parse(str(self.path), format=self.rdf_format)
        self._cached_graph = g
        self._cached_mtime = stat.st_mtime
        return g

    def _pull_sync(
        self,
        entity_ids: Sequence[str],
        class_iris: Sequence[str],
        max_hops: int,
        effective_limit: int,
    ) -> SubgraphPullResult:
        t0 = time.perf_counter()
        g = self._load_graph_sync()
        now = time.time()
        exp = now + self.cache_ttl_seconds

        seeds: set[Any] = set()
        for raw_id in entity_ids:
            seeds.add(self.terms.entity(raw_id, self.entity_prefix))
        for cls_iri in class_iris:
            cls_ref = URIRef(cls_iri)
            for subj in g.subjects(RDF.type, cls_ref):
                seeds.add(subj)

        collected: list[tuple[Any, Any, Any]] = []
        seen_triples: set[tuple[Any, Any, Any]] = set()
        truncated = False

        if not seeds and not entity_ids and not class_iris:
            for triple in g:
                if len(collected) >= effective_limit:
                    truncated = True
                    break
                collected.append(triple)
        else:
            visited: set[Any] = set(seeds)
            queue: deque[tuple[Any, int]] = deque((node, 0) for node in seeds)
            while queue and not truncated:
                curr, depth = queue.popleft()
                for triple in g.triples((curr, None, None)):
                    if triple not in seen_triples:
                        if len(collected) >= effective_limit:
                            truncated = True
                            break
                        seen_triples.add(triple)
                        collected.append(triple)
                    obj = triple[2]
                    if depth + 1 < max_hops and isinstance(obj, URIRef) and obj not in visited:
                        visited.add(obj)
                        queue.append((obj, depth + 1))
                if truncated:
                    break
                for triple in g.triples((None, None, curr)):
                    if triple not in seen_triples:
                        if len(collected) >= effective_limit:
                            truncated = True
                            break
                        seen_triples.add(triple)
                        collected.append(triple)
                    subj = triple[0]
                    if depth + 1 < max_hops and isinstance(subj, URIRef) and subj not in visited:
                        visited.add(subj)
                        queue.append((subj, depth + 1))

        prov = FactProvenance(
            source_id=self.source_id,
            trust_tier=self.trust_tier,
            observed_at=now,
            confidence=self.default_confidence,
            evidence=self.path.name,
            expires_at=exp,
        )
        out = [ProvenancedTriple(s, p, o, prov) for (s, p, o) in collected]
        return SubgraphPullResult(
            source_id=self.source_id,
            trust_tier=self.trust_tier,
            triples=out,
            truncated=truncated,
            elapsed_ms=round((time.perf_counter() - t0) * 1000.0, 2),
        )

    async def fetch_subgraph(
        self,
        *,
        entity_ids: Sequence[str] = (),
        class_iris: Sequence[str] = (),
        max_hops: int = 2,
        limit: int | None = None,
    ) -> SubgraphPullResult:
        eff_limit = min(limit or self.max_triples_per_pull, self.max_triples_per_pull)
        return await asyncio.to_thread(self._pull_sync, entity_ids, class_iris, max(1, max_hops), eff_limit)


class PropertyGraphKGConnector(KnowledgeGraphConnector):
    """
    Connects to a Neo4j / GraphRAG / LLM-extracted `{nodes, edges}` JSON export
    and aligns nodes, labels, properties, and relationships onto TBox IRIs via `KGAlignmentSpec`.
    """

    def __init__(
        self,
        *,
        source_id: str,
        alignment: KGAlignmentSpec,
        path: str | pathlib.Path | None = None,
        graph_data: dict[str, Any] | None = None,
        trust_tier: str = TRUST_EXTRACTED_KG,
        allowed_gate_predicates: Sequence[str] | frozenset[str] | None = None,
        cache_ttl_seconds: float = 300.0,
        max_triples_per_pull: int = 500,
        default_confidence: float = 0.85,
    ) -> None:
        super().__init__(
            source_id=source_id,
            trust_tier=trust_tier,
            allowed_gate_predicates=allowed_gate_predicates,
            cache_ttl_seconds=cache_ttl_seconds,
            max_triples_per_pull=max_triples_per_pull,
            entity_prefix=alignment.entity_prefix,
        )
        if path is None and graph_data is None:
            raise ValueError("PropertyGraphKGConnector requires either 'path' or 'graph_data'.")
        self.alignment = alignment
        self.path = pathlib.Path(path).resolve() if path is not None else None
        self._inline_data = graph_data
        self.default_confidence = default_confidence

    def _load_data_sync(self) -> dict[str, Any]:
        if self._inline_data is not None:
            return self._inline_data
        assert self.path is not None
        parsed = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(parsed, dict):
            raise ValueError(f"Property graph JSON in {self.path} must be an object with 'nodes'/'edges'.")
        return parsed

    def _pull_sync(
        self,
        entity_ids: Sequence[str],
        class_iris: Sequence[str],
        max_hops: int,
        effective_limit: int,
    ) -> SubgraphPullResult:
        t0 = time.perf_counter()
        raw = self._load_data_sync()
        now = time.time()
        exp = now + self.cache_ttl_seconds

        nodes_by_id: dict[str, dict[str, Any]] = {}
        for node in raw.get("nodes") or []:
            if not isinstance(node, dict) or "id" not in node:
                continue
            cid = self.alignment.canonicalize_entity_id(str(node["id"]))
            nodes_by_id[cid] = node

        edges_norm: list[tuple[str, str, str, dict[str, Any]]] = []
        adj: dict[str, list[str]] = {}
        for edge in raw.get("edges") or []:
            if not isinstance(edge, dict):
                continue
            src_raw = edge.get("source") or edge.get("from")
            dst_raw = edge.get("target") or edge.get("to")
            rel_raw = edge.get("type") or edge.get("relation")
            if not src_raw or not dst_raw or not rel_raw:
                continue
            src = self.alignment.canonicalize_entity_id(str(src_raw))
            dst = self.alignment.canonicalize_entity_id(str(dst_raw))
            edges_norm.append((src, str(rel_raw), dst, edge))
            adj.setdefault(src, []).append(dst)
            adj.setdefault(dst, []).append(src)

        target_cls_set = set(class_iris)
        seed_ids: set[str] = {
            self.alignment.canonicalize_entity_id(eid) for eid in entity_ids if str(eid).strip()
        }
        if target_cls_set:
            for cid, node in nodes_by_id.items():
                raw_labels = node.get("labels") or (
                    [node["label"]] if node.get("label") else ([node["type"]] if node.get("type") else [])
                )
                for lbl in raw_labels:
                    mapped = self.alignment.resolve_class_iri(str(lbl))
                    if mapped and mapped in target_cls_set:
                        seed_ids.add(cid)

        selected_nodes: set[str]
        if not seed_ids and not entity_ids and not class_iris:
            selected_nodes = set(nodes_by_id.keys())
        else:
            selected_nodes = set(seed_ids)
            q: deque[tuple[str, int]] = deque((s, 0) for s in seed_ids)
            while q:
                curr, depth = q.popleft()
                if depth >= max_hops:
                    continue
                for nxt in adj.get(curr, ()):
                    if nxt not in selected_nodes:
                        selected_nodes.add(nxt)
                        q.append((nxt, depth + 1))

        triples_out: list[ProvenancedTriple] = []
        truncated = False

        def _append(item: ProvenancedTriple) -> bool:
            nonlocal truncated
            if len(triples_out) >= effective_limit:
                truncated = True
                return False
            triples_out.append(item)
            return True

        for cid in sorted(selected_nodes):
            node = nodes_by_id.get(cid)
            if node is None:
                continue
            subj = self.terms.entity(cid, self.alignment.entity_prefix)
            raw_props = node.get("properties")
            props: dict[str, Any] = raw_props if isinstance(raw_props, dict) else {}
            raw_conf = node.get(
                self.alignment.confidence_field,
                props.get(self.alignment.confidence_field, self.default_confidence),
            )
            conf = float(self.default_confidence if raw_conf is None else raw_conf)
            ev = node.get(self.alignment.evidence_field, props.get(self.alignment.evidence_field))
            prov = FactProvenance(
                source_id=self.source_id,
                trust_tier=self.trust_tier,
                observed_at=now,
                confidence=max(0.0, min(1.0, conf)),
                evidence=str(ev) if ev is not None else (self.path.name if self.path else None),
                expires_at=exp,
            )

            raw_labels = node.get("labels") or (
                [node["label"]] if node.get("label") else ([node["type"]] if node.get("type") else [])
            )
            for lbl in raw_labels:
                cls_iri = self.alignment.resolve_class_iri(str(lbl))
                if cls_iri and not _append(
                    ProvenancedTriple(subj, URIRef(RDF_TYPE_IRI), URIRef(cls_iri), prov)
                ):
                    break
            if truncated:
                break

            for pk, pv in props.items():
                if pv is None:
                    continue
                resolved = self.alignment.resolve_property(str(pk))
                if resolved is None:
                    continue
                pred_iri, dt_iri = resolved
                lit = self.terms.literal(pv, dt_iri)
                if not _append(ProvenancedTriple(subj, URIRef(pred_iri), lit, prov)):
                    break
            if truncated:
                break

        if not truncated:
            for src, rel_raw, dst, edge in edges_norm:
                if src not in selected_nodes and dst not in selected_nodes:
                    continue
                rel_iri = self.alignment.resolve_relation_iri(rel_raw)
                if rel_iri is None:
                    continue
                raw_e_props = edge.get("properties")
                e_props: dict[str, Any] = raw_e_props if isinstance(raw_e_props, dict) else {}
                raw_e_conf = edge.get(
                    self.alignment.confidence_field,
                    e_props.get(self.alignment.confidence_field, self.default_confidence),
                )
                conf = float(self.default_confidence if raw_e_conf is None else raw_e_conf)
                ev = edge.get(self.alignment.evidence_field, e_props.get(self.alignment.evidence_field))
                prov = FactProvenance(
                    source_id=self.source_id,
                    trust_tier=self.trust_tier,
                    observed_at=now,
                    confidence=max(0.0, min(1.0, conf)),
                    evidence=str(ev) if ev is not None else (self.path.name if self.path else None),
                    expires_at=exp,
                )
                s_node = self.terms.entity(src, self.alignment.entity_prefix)
                o_node = self.terms.entity(dst, self.alignment.entity_prefix)
                if not _append(ProvenancedTriple(s_node, URIRef(rel_iri), o_node, prov)):
                    break

        return SubgraphPullResult(
            source_id=self.source_id,
            trust_tier=self.trust_tier,
            triples=triples_out,
            truncated=truncated,
            elapsed_ms=round((time.perf_counter() - t0) * 1000.0, 2),
        )

    async def fetch_subgraph(
        self,
        *,
        entity_ids: Sequence[str] = (),
        class_iris: Sequence[str] = (),
        max_hops: int = 2,
        limit: int | None = None,
    ) -> SubgraphPullResult:
        eff_limit = min(limit or self.max_triples_per_pull, self.max_triples_per_pull)
        return await asyncio.to_thread(self._pull_sync, entity_ids, class_iris, max(1, max_hops), eff_limit)


def _safe_sparql_iri(iri: str) -> str:
    clean = iri.strip()
    if not clean or _UNSAFE_SPARQL_IRI_RE.search(clean):
        raise ValueError(f"Unsafe IRI rejected for SPARQL query: {iri!r}")
    return f"<{clean}>"


class SPARQLKGConnector(KnowledgeGraphConnector):
    """
    Zero-dependency W3C SPARQL 1.1 HTTP endpoint connector (Fuseki / GraphDB / Oxigraph / Virtuoso)
    with strict IRI escaping, bounded `LIMIT`, and HTTP timeouts.
    """

    def __init__(
        self,
        *,
        source_id: str,
        endpoint_url: str,
        trust_tier: str = TRUST_CURATED_KG,
        allowed_gate_predicates: Sequence[str] | frozenset[str] | None = None,
        headers: dict[str, str] | None = None,
        named_graph_uri: str | None = None,
        cache_ttl_seconds: float = 300.0,
        max_triples_per_pull: int = 500,
        timeout_seconds: float = 2.0,
        entity_prefix: str = DEFAULT_ENTITY_PREFIX,
        default_confidence: float = 1.0,
    ) -> None:
        super().__init__(
            source_id=source_id,
            trust_tier=trust_tier,
            allowed_gate_predicates=allowed_gate_predicates,
            cache_ttl_seconds=cache_ttl_seconds,
            max_triples_per_pull=max_triples_per_pull,
            timeout_seconds=timeout_seconds,
            entity_prefix=entity_prefix,
        )
        self.endpoint_url = endpoint_url.strip()
        if not self.endpoint_url.startswith(("http://", "https://")):
            raise ValueError(f"SPARQL endpoint_url must be http:// or https://, got {endpoint_url!r}")
        self.headers = dict(headers or {})
        self.named_graph_uri = named_graph_uri
        self.default_confidence = default_confidence

    def _build_query(
        self,
        entity_ids: Sequence[str],
        class_iris: Sequence[str],
        limit: int,
    ) -> str:
        from_clause = f"FROM {_safe_sparql_iri(self.named_graph_uri)}\n" if self.named_graph_uri else ""
        entity_iris = [_safe_sparql_iri(str(self.terms.entity(eid, self.entity_prefix))) for eid in entity_ids]
        cls_iris = [_safe_sparql_iri(c) for c in class_iris]

        clauses: list[str] = []
        if entity_iris:
            vals = " ".join(entity_iris)
            clauses.append(f"{{ VALUES ?s {{ {vals} }} ?s ?p ?o . }}")
            clauses.append(f"{{ VALUES ?o {{ {vals} }} ?s ?p ?o . }}")
        if cls_iris:
            cvals = " ".join(cls_iris)
            clauses.append(f"{{ VALUES ?c {{ {cvals} }} ?s a ?c . ?s ?p ?o . }}")

        body = " UNION ".join(clauses) if clauses else "?s ?p ?o ."
        return f"SELECT DISTINCT ?s ?p ?o\n{from_clause}WHERE {{\n  {body}\n}}\nLIMIT {int(limit)}"

    @staticmethod
    def _binding_to_term(cell: dict[str, Any]) -> Any:
        btype = cell.get("type")
        val = str(cell.get("value", ""))
        if btype == "uri":
            return URIRef(val)
        if btype == "literal":
            dt = cell.get("datatype")
            lang = cell.get("xml:lang")
            if dt:
                return Literal(val, datatype=URIRef(str(dt)))
            if lang:
                return Literal(val, lang=str(lang))
            return Literal(val)
        return Literal(val)

    def _pull_sync(
        self,
        entity_ids: Sequence[str],
        class_iris: Sequence[str],
        effective_limit: int,
    ) -> SubgraphPullResult:
        t0 = time.perf_counter()
        query = self._build_query(entity_ids, class_iris, effective_limit)
        encoded = urllib.parse.urlencode({"query": query}).encode("utf-8")
        req_headers = {
            "Accept": "application/sparql-results+json",
            "Content-Type": "application/x-www-form-urlencoded",
            **self.headers,
        }
        req = urllib.request.Request(self.endpoint_url, data=encoded, headers=req_headers, method="POST")
        with urllib.request.urlopen(req, timeout=self.timeout_seconds) as resp:
            payload = json.loads(resp.read().decode("utf-8"))

        now = time.time()
        exp = now + self.cache_ttl_seconds
        prov = FactProvenance(
            source_id=self.source_id,
            trust_tier=self.trust_tier,
            observed_at=now,
            confidence=self.default_confidence,
            evidence=self.endpoint_url,
            expires_at=exp,
        )
        bindings = (payload.get("results") or {}).get("bindings") or []
        triples: list[ProvenancedTriple] = []
        for row in bindings:
            if not all(k in row for k in ("s", "p", "o")):
                continue
            s_term = self._binding_to_term(row["s"])
            p_term = self._binding_to_term(row["p"])
            o_term = self._binding_to_term(row["o"])
            if isinstance(s_term, URIRef) and isinstance(p_term, URIRef):
                triples.append(ProvenancedTriple(s_term, p_term, o_term, prov))

        return SubgraphPullResult(
            source_id=self.source_id,
            trust_tier=self.trust_tier,
            triples=triples,
            truncated=len(bindings) >= effective_limit,
            elapsed_ms=round((time.perf_counter() - t0) * 1000.0, 2),
        )

    async def fetch_subgraph(
        self,
        *,
        entity_ids: Sequence[str] = (),
        class_iris: Sequence[str] = (),
        max_hops: int = 2,
        limit: int | None = None,
    ) -> SubgraphPullResult:
        eff_limit = min(limit or self.max_triples_per_pull, self.max_triples_per_pull)
        return await asyncio.to_thread(self._pull_sync, entity_ids, class_iris, eff_limit)


def _validate_sql_ident(name: str, role: str) -> str:
    clean = name.strip()
    if not _SAFE_SQL_IDENT_RE.match(clean):
        raise ValueError(f"Unsafe SQL identifier for {role}: {name!r}")
    return clean


class StructuredSQLiteMapper(KnowledgeGraphConnector):
    """
    Maps structured rows from a SQLite table on-demand into RDF triples using
    declarative `FieldTripleRule` mappings (OBDA / RML-lite for live or curated SQL tables).
    """

    def __init__(
        self,
        *,
        source_id: str,
        db_path: str | pathlib.Path,
        table_name: str,
        id_column: str,
        static_types: Sequence[str] = (),
        dynamic_type_column: str | None = None,
        dynamic_type_namespace: str = "",
        column_rules: Sequence[FieldTripleRule] = (),
        trust_tier: str = TRUST_LIVE_AUTHORITATIVE,
        allowed_gate_predicates: Sequence[str] | frozenset[str] | None = None,
        cache_ttl_seconds: float = 60.0,
        max_triples_per_pull: int = 500,
        entity_prefix: str = DEFAULT_ENTITY_PREFIX,
    ) -> None:
        super().__init__(
            source_id=source_id,
            trust_tier=trust_tier,
            allowed_gate_predicates=allowed_gate_predicates,
            cache_ttl_seconds=cache_ttl_seconds,
            max_triples_per_pull=max_triples_per_pull,
            entity_prefix=entity_prefix,
        )
        self.db_path = pathlib.Path(db_path).resolve()
        self.table_name = _validate_sql_ident(table_name, "table_name")
        self.id_column = _validate_sql_ident(id_column, "id_column")
        self.static_types = tuple(str(t) for t in static_types)
        self.dynamic_type_column = (
            _validate_sql_ident(dynamic_type_column, "dynamic_type_column")
            if dynamic_type_column
            else None
        )
        self.dynamic_type_namespace = dynamic_type_namespace
        self.column_rules = tuple(column_rules)
        for rule in self.column_rules:
            _validate_sql_ident(rule.json_field, "column_rule")

    def _pull_sync(self, entity_ids: Sequence[str], effective_limit: int) -> SubgraphPullResult:
        t0 = time.perf_counter()
        cols = [self.id_column]
        if self.dynamic_type_column and self.dynamic_type_column not in cols:
            cols.append(self.dynamic_type_column)
        for rule in self.column_rules:
            if rule.json_field not in cols:
                cols.append(rule.json_field)

        col_sql = ", ".join(f'"{c}"' for c in cols)
        params: list[Any] = []
        where_sql = ""
        if entity_ids:
            clean_ids = [str(eid).strip() for eid in entity_ids if str(eid).strip()]
            placeholders = ", ".join("?" for _ in clean_ids)
            where_sql = f' WHERE "{self.id_column}" IN ({placeholders})'
            params.extend(clean_ids)

        sql = f'SELECT {col_sql} FROM "{self.table_name}"{where_sql} LIMIT ?'
        params.append(effective_limit)

        conn = sqlite3.connect(str(self.db_path), timeout=self.timeout_seconds)
        try:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(sql, params).fetchall()
        finally:
            conn.close()

        now = time.time()
        exp = now + self.cache_ttl_seconds
        prov = FactProvenance(
            source_id=self.source_id,
            trust_tier=self.trust_tier,
            observed_at=now,
            confidence=1.0,
            evidence=f"sqlite:{self.db_path.name}#{self.table_name}",
            expires_at=exp,
        )

        triples: list[ProvenancedTriple] = []
        truncated = False
        for row in rows:
            raw_id = row[self.id_column]
            if raw_id is None:
                continue
            subj = self.terms.entity(raw_id, self.entity_prefix)
            for cls_iri in self.static_types:
                if len(triples) >= effective_limit:
                    truncated = True
                    break
                triples.append(ProvenancedTriple(subj, URIRef(RDF_TYPE_IRI), URIRef(cls_iri), prov))
            if self.dynamic_type_column and row[self.dynamic_type_column]:
                dyn = str(row[self.dynamic_type_column]).strip()
                dyn_iri = (
                    dyn
                    if dyn.startswith(("http://", "https://", "urn:"))
                    else f"{self.dynamic_type_namespace}{dyn}"
                )
                if len(triples) < effective_limit:
                    triples.append(ProvenancedTriple(subj, URIRef(RDF_TYPE_IRI), URIRef(dyn_iri), prov))
            for rule in self.column_rules:
                val = row[rule.json_field]
                if val is None:
                    continue
                if len(triples) >= effective_limit:
                    truncated = True
                    break
                obj = (
                    self.terms.entity(val, self.entity_prefix)
                    if rule.node_kind == "iri"
                    else self.terms.literal(val, rule.datatype)
                )
                triples.append(ProvenancedTriple(subj, URIRef(rule.predicate), obj, prov))
            if truncated:
                break

        return SubgraphPullResult(
            source_id=self.source_id,
            trust_tier=self.trust_tier,
            triples=triples,
            truncated=truncated,
            elapsed_ms=round((time.perf_counter() - t0) * 1000.0, 2),
        )

    async def fetch_subgraph(
        self,
        *,
        entity_ids: Sequence[str] = (),
        class_iris: Sequence[str] = (),
        max_hops: int = 2,
        limit: int | None = None,
    ) -> SubgraphPullResult:
        eff_limit = min(limit or self.max_triples_per_pull, self.max_triples_per_pull)
        return await asyncio.to_thread(self._pull_sync, entity_ids, eff_limit)


class Neo4jBoltKGConnector(KnowledgeGraphConnector):
    """
    Optional native Neo4j Bolt connector (`pip install ontology-over-mcp[neo4j]`).

    Accepts either an injected driver (convenient for testing) or `(uri, username, password)`
    and aligns Cypher records through `KGAlignmentSpec`.
    """

    def __init__(
        self,
        *,
        source_id: str,
        alignment: KGAlignmentSpec,
        uri: str | None = None,
        username: str | None = None,
        password: str | None = None,
        database: str = "neo4j",
        driver: Any = None,
        trust_tier: str = TRUST_EXTRACTED_KG,
        allowed_gate_predicates: Sequence[str] | frozenset[str] | None = None,
        cache_ttl_seconds: float = 300.0,
        max_triples_per_pull: int = 500,
        timeout_seconds: float = 2.0,
        default_confidence: float = 0.85,
    ) -> None:
        super().__init__(
            source_id=source_id,
            trust_tier=trust_tier,
            allowed_gate_predicates=allowed_gate_predicates,
            cache_ttl_seconds=cache_ttl_seconds,
            max_triples_per_pull=max_triples_per_pull,
            timeout_seconds=timeout_seconds,
            entity_prefix=alignment.entity_prefix,
        )
        if driver is None:
            if not uri:
                raise ValueError("Neo4jBoltKGConnector requires either 'driver' or 'uri'.")
            try:
                from neo4j import GraphDatabase
            except ImportError as exc:
                raise RuntimeError(
                    "Neo4jBoltKGConnector requires the optional 'neo4j' package (`pip install ontology-over-mcp[neo4j]`)."
                ) from exc
            auth = (username, password) if (username is not None and password is not None) else None
            driver = GraphDatabase.driver(uri, auth=auth)
        self._driver = driver
        self.database = database
        self.alignment = alignment
        self.default_confidence = default_confidence

    def _pull_sync(self, entity_ids: Sequence[str], effective_limit: int) -> SubgraphPullResult:
        t0 = time.perf_counter()
        canonical_ids = [self.alignment.canonicalize_entity_id(e) for e in entity_ids if str(e).strip()]
        cypher = (
            "MATCH (n) WHERE ($ids = [] OR n.id IN $ids) "
            "OPTIONAL MATCH (n)-[r]-(m) "
            "RETURN n.id AS src_id, labels(n) AS src_labels, properties(n) AS src_props, "
            "type(r) AS rel_type, properties(r) AS rel_props, m.id AS dst_id "
            "LIMIT $limit"
        )
        with self._driver.session(database=self.database) as sess:
            rows = list(sess.run(cypher, ids=canonical_ids, limit=effective_limit))

        nodes_map: dict[str, dict[str, Any]] = {}
        edges_list: list[dict[str, Any]] = []
        for rec in rows:
            src_id = rec.get("src_id")
            if src_id is not None:
                nodes_map[str(src_id)] = {
                    "id": str(src_id),
                    "labels": list(rec.get("src_labels") or []),
                    "properties": dict(rec.get("src_props") or {}),
                }
            if rec.get("rel_type") and rec.get("dst_id") is not None and src_id is not None:
                rel_props = dict(rec.get("rel_props") or {})
                edges_list.append(
                    {
                        "source": str(src_id),
                        "type": str(rec["rel_type"]),
                        "target": str(rec["dst_id"]),
                        **rel_props,
                    }
                )

        delegate = PropertyGraphKGConnector(
            source_id=self.source_id,
            alignment=self.alignment,
            graph_data={"nodes": list(nodes_map.values()), "edges": edges_list},
            trust_tier=self.trust_tier,
            allowed_gate_predicates=self.allowed_gate_predicates,
            cache_ttl_seconds=self.cache_ttl_seconds,
            max_triples_per_pull=effective_limit,
            default_confidence=self.default_confidence,
        )
        res = delegate._pull_sync(entity_ids=canonical_ids, class_iris=(), max_hops=1, effective_limit=effective_limit)
        res.elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return res

    async def fetch_subgraph(
        self,
        *,
        entity_ids: Sequence[str] = (),
        class_iris: Sequence[str] = (),
        max_hops: int = 2,
        limit: int | None = None,
    ) -> SubgraphPullResult:
        eff_limit = min(limit or self.max_triples_per_pull, self.max_triples_per_pull)
        return await asyncio.to_thread(self._pull_sync, entity_ids, eff_limit)


def build_connector_from_dict(
    data: dict[str, Any],
    base_dir: pathlib.Path,
    env_map: dict[str, str] | None = None,
) -> KnowledgeGraphConnector:
    """Declarative factory instantiating any built-in connector from JSON config."""
    from ...proxy import expand_env_placeholders

    c_type = str(data.get("type", "")).strip().lower()
    source_id = str(data["source_id"]).strip()
    trust_tier = str(data.get("trust_tier", TRUST_EXTRACTED_KG)).strip()
    allowed_preds = data.get("allowed_gate_predicates")
    cache_ttl = float(data.get("cache_ttl_seconds", 300.0))
    max_triples = int(data.get("max_triples_per_pull", 500))
    timeout_s = float(data.get("timeout_seconds", 2.0))

    def _resolve_path(raw: str) -> pathlib.Path:
        p = pathlib.Path(expand_env_placeholders(raw, env_map))
        return p if p.is_absolute() else (base_dir / p).resolve()

    if c_type == "rdf_file":
        return RDFFileKGConnector(
            source_id=source_id,
            path=_resolve_path(str(data["path"])),
            trust_tier=trust_tier,
            allowed_gate_predicates=allowed_preds,
            cache_ttl_seconds=cache_ttl,
            max_triples_per_pull=max_triples,
            rdf_format=data.get("format"),
            default_confidence=float(data.get("default_confidence", 1.0)),
        )

    if c_type == "property_graph_json":
        alignment = KGAlignmentSpec.from_dict(data.get("alignment") or {})
        return PropertyGraphKGConnector(
            source_id=source_id,
            alignment=alignment,
            path=_resolve_path(str(data["path"])) if data.get("path") else None,
            graph_data=data.get("graph_data"),
            trust_tier=trust_tier,
            allowed_gate_predicates=allowed_preds,
            cache_ttl_seconds=cache_ttl,
            max_triples_per_pull=max_triples,
            default_confidence=float(data.get("default_confidence", 0.85)),
        )

    if c_type == "sparql":
        headers = {
            str(k): expand_env_placeholders(str(v), env_map)
            for k, v in (data.get("headers") or {}).items()
        }
        return SPARQLKGConnector(
            source_id=source_id,
            endpoint_url=expand_env_placeholders(str(data["endpoint_url"]), env_map),
            trust_tier=trust_tier,
            allowed_gate_predicates=allowed_preds,
            headers=headers,
            named_graph_uri=data.get("named_graph_uri"),
            cache_ttl_seconds=cache_ttl,
            max_triples_per_pull=max_triples,
            timeout_seconds=timeout_s,
            default_confidence=float(data.get("default_confidence", 1.0)),
        )

    if c_type == "sqlite_table":
        rules = [FieldTripleRule.from_dict(r) for r in data.get("column_rules") or []]
        return StructuredSQLiteMapper(
            source_id=source_id,
            db_path=_resolve_path(str(data["db_path"])),
            table_name=str(data["table_name"]),
            id_column=str(data["id_column"]),
            static_types=tuple(data.get("static_types") or ()),
            dynamic_type_column=data.get("dynamic_type_column"),
            dynamic_type_namespace=str(data.get("dynamic_type_namespace", "")),
            column_rules=rules,
            trust_tier=trust_tier,
            allowed_gate_predicates=allowed_preds,
            cache_ttl_seconds=cache_ttl,
            max_triples_per_pull=max_triples,
        )

    if c_type == "neo4j_bolt":
        alignment = KGAlignmentSpec.from_dict(data.get("alignment") or {})
        raw_pw = data.get("password")
        return Neo4jBoltKGConnector(
            source_id=source_id,
            alignment=alignment,
            uri=expand_env_placeholders(str(data["uri"]), env_map),
            username=expand_env_placeholders(str(data["username"]), env_map) if data.get("username") else None,
            password=expand_env_placeholders(str(raw_pw), env_map) if raw_pw is not None else None,
            database=str(data.get("database", "neo4j")),
            trust_tier=trust_tier,
            allowed_gate_predicates=allowed_preds,
            cache_ttl_seconds=cache_ttl,
            max_triples_per_pull=max_triples,
            timeout_seconds=timeout_s,
            default_confidence=float(data.get("default_confidence", 0.85)),
        )

    raise ValueError(
        f"Unsupported KG connector type {c_type!r}. "
        "Supported: 'rdf_file', 'property_graph_json', 'sparql', 'sqlite_table', 'neo4j_bolt'."
    )
