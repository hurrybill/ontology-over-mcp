"""
Declarative JSON-to-RDF Ephemeral Session ABox Lifter & Retractor.

Supports:
- Nested dot-path JSON extraction (`declarative-path-v1`)
- Single-valued replacement (`cardinality="replace"`) vs multi-valued append
- Explicit declarative fact revocation (`RetractionRule`)
- Per-triple expiry timestamp tracking (`fact_expiries`)
- Safe IRI percent-encoding and dynamic class namespace isolation
- Lightweight tuple-sink fallback for zero-dependency unit tests
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import quote

from .contracts import (
    DeclarativeEffectSpec,
    FieldTripleRule,
    RetractionRule,
    XSD_DECIMAL,
)

DEFAULT_ENTITY_PREFIX = "urn:mcp:session:entity:"
RDF_TYPE_IRI = "http://www.w3.org/1999/02/22-rdf-syntax-ns#type"
XSD_INTEGER = "http://www.w3.org/2001/XMLSchema#integer"
XSD_BOOLEAN = "http://www.w3.org/2001/XMLSchema#boolean"

_UNSAFE_IRI_CHARS_RE = re.compile(r'[\s<>"{}|\\^`\x00-\x1f\x7f]')
_LOCAL_CLASS_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]*$")
_MISSING = object()


@dataclass(frozen=True)
class EffectApplicationResult:
    """Summary returned after applying declarative retractions and assertions."""

    added: int
    retracted: int


def _resolve_json_path(record: dict[str, Any], field_path: str) -> Any:
    """Resolve either a direct flat key or a dot-separated nested path inside `record`."""
    if field_path in record:
        return record[field_path]
    if "." not in field_path:
        return _MISSING
    curr: Any = record
    for part in field_path.split("."):
        if isinstance(curr, dict) and part in curr:
            curr = curr[part]
        else:
            return _MISSING
    return curr


def triple_key(triple: tuple[Any, Any, Any]) -> tuple[str, str, str]:
    """Stable canonical key for tracking per-triple TTL metadata alongside an rdflib.Graph or set."""
    s, p, o = triple
    if hasattr(o, "n3"):
        o_key = str(o.n3())
    else:
        o_key = repr(o)
    return (str(s), str(p), o_key)


class _TermAdapter:
    """Lazily wraps rdflib URIRef/Literal when rdflib is installed, or plain tagged tuples in tests."""

    def __init__(self, use_rdflib: bool = True) -> None:
        self._rdflib_available = False
        if use_rdflib:
            try:
                from rdflib import Literal, URIRef

                self._URIRef = URIRef
                self._Literal = Literal
                self._rdflib_available = True
            except ImportError:
                self._rdflib_available = False

    def iri(self, uri_str: str) -> Any:
        if _UNSAFE_IRI_CHARS_RE.search(uri_str):
            raise ValueError(f"Unsafe characters in IRI: {uri_str!r}")
        if self._rdflib_available:
            return self._URIRef(uri_str)
        return ("IRI", uri_str)

    def entity(self, raw_id: Any, prefix: str = DEFAULT_ENTITY_PREFIX) -> Any:
        clean = str(raw_id).strip()
        if not clean:
            raise ValueError("Entity identifier cannot be empty.")
        if clean.startswith(("http://", "https://", "urn:")):
            if _UNSAFE_IRI_CHARS_RE.search(clean):
                raise ValueError(f"Unsafe characters in entity IRI: {clean!r}")
            return self.iri(clean)
        encoded = quote(clean, safe="-._~:")
        return self.iri(f"{prefix}{encoded}")

    def literal(self, value: Any, datatype_iri: str) -> Any:
        if self._rdflib_available:
            if datatype_iri == XSD_DECIMAL:
                try:
                    return self._Literal(Decimal(str(value)), datatype=self._URIRef(datatype_iri))
                except InvalidOperation:
                    return self._Literal(str(value))
            if datatype_iri == XSD_INTEGER and not isinstance(value, bool):
                try:
                    return self._Literal(int(value), datatype=self._URIRef(datatype_iri))
                except (ValueError, TypeError):
                    return self._Literal(str(value))
            if datatype_iri == XSD_BOOLEAN:
                if isinstance(value, bool):
                    return self._Literal(value, datatype=self._URIRef(datatype_iri))
                if isinstance(value, str) and value.lower() in ("true", "false"):
                    return self._Literal(value.lower() == "true", datatype=self._URIRef(datatype_iri))
            return self._Literal(
                str(value) if isinstance(value, str) else value,
                datatype=self._URIRef(datatype_iri),
            )
        return ("LIT", str(value), datatype_iri)


class DeclarativeJSONLifter:
    """Lifts and retracts structured tool JSON payloads into/from an Ephemeral Session ABox."""

    def __init__(self, entity_prefix: str = DEFAULT_ENTITY_PREFIX, use_rdflib: bool = True) -> None:
        self.entity_prefix = entity_prefix
        self.terms = _TermAdapter(use_rdflib=use_rdflib)

    def _add_triple(
        self,
        target_graph: Any,
        triple: tuple[Any, Any, Any],
        fact_expiries: dict[tuple[str, str, str], float] | None,
        expires_at: float | None,
    ) -> int:
        existed = triple in target_graph
        target_graph.add(triple)
        if fact_expiries is not None:
            k = triple_key(triple)
            if expires_at is not None:
                fact_expiries[k] = expires_at
            else:
                fact_expiries.pop(k, None)
        return 0 if existed else 1

    def _remove_triples(
        self,
        target_graph: Any,
        triples: list[tuple[Any, Any, Any]],
        fact_expiries: dict[tuple[str, str, str], float] | None,
    ) -> int:
        removed = 0
        for t in triples:
            if t in target_graph:
                target_graph.remove(t)
                removed += 1
            if fact_expiries is not None:
                fact_expiries.pop(triple_key(t), None)
        return removed

    def _find_matching(
        self,
        target_graph: Any,
        subject: Any = None,
        predicate: Any = None,
        obj: Any = None,
    ) -> list[tuple[Any, Any, Any]]:
        if hasattr(target_graph, "triples"):
            return list(target_graph.triples((subject, predicate, obj)))
        matched: list[tuple[Any, Any, Any]] = []
        for t in target_graph:
            s, p, o = t
            if subject is not None and s != subject:
                continue
            if predicate is not None and p != predicate:
                continue
            if obj is not None and o != obj:
                continue
            matched.append(t)
        return matched

    def retract(
        self,
        rules: tuple[RetractionRule, ...],
        target_graph: Any,
        payload: dict[str, Any] | None = None,
        args: dict[str, Any] | None = None,
        fact_expiries: dict[tuple[str, str, str], float] | None = None,
    ) -> int:
        """Apply declarative retraction rules against `target_graph`."""
        total_retracted = 0
        rdf_type = self.terms.iri(RDF_TYPE_IRI)
        for rule in rules:
            src_map = payload if rule.source == "output" else args
            if not isinstance(src_map, dict):
                continue
            raw_id = _resolve_json_path(src_map, rule.id_field)
            if raw_id is _MISSING or raw_id is None:
                continue
            entity_node = self.terms.entity(raw_id, self.entity_prefix)
            pred_node = self.terms.iri(rule.predicate) if rule.predicate else None
            allowed_types = {self.terms.iri(t) for t in rule.match_types} if rule.match_types else None

            candidates: list[tuple[Any, Any, Any]] = []
            if rule.role in ("subject", "either"):
                p_filter = rdf_type if (pred_node is None and allowed_types is not None) else pred_node
                candidates.extend(self._find_matching(target_graph, subject=entity_node, predicate=p_filter))
            if rule.role in ("object", "either"):
                candidates.extend(self._find_matching(target_graph, predicate=pred_node, obj=entity_node))

            if allowed_types is not None:
                candidates = [t for t in candidates if t[1] == rdf_type and t[2] in allowed_types]

            # Deduplicate while preserving removal count
            unique_candidates = list(dict.fromkeys(candidates))
            total_retracted += self._remove_triples(target_graph, unique_candidates, fact_expiries)
        return total_retracted

    def apply_effect(
        self,
        payload: dict[str, Any],
        spec: DeclarativeEffectSpec,
        target_graph: Any,
        args: dict[str, Any] | None = None,
        fact_expiries: dict[tuple[str, str, str], float] | None = None,
        expires_at: float | None = None,
    ) -> EffectApplicationResult:
        """Apply retractions followed by declarative assertions, returning `(added, retracted)`."""
        retracted = 0
        if spec.retractions:
            retracted = self.retract(
                spec.retractions,
                target_graph=target_graph,
                payload=payload,
                args=args,
                fact_expiries=fact_expiries,
            )

        added = 0
        if not spec.root_id_field:
            return EffectApplicationResult(added=added, retracted=retracted)

        root_raw = _resolve_json_path(payload, spec.root_id_field)
        if root_raw is _MISSING or root_raw is None:
            return EffectApplicationResult(added=added, retracted=retracted)

        rdf_type = self.terms.iri(RDF_TYPE_IRI)
        root_node = self.terms.entity(root_raw, self.entity_prefix)

        for class_iri in spec.root_static_types:
            added += self._add_triple(
                target_graph, (root_node, rdf_type, self.terms.iri(class_iri)), fact_expiries, expires_at
            )

        added += self._apply_field_rules(
            root_node, payload, spec.root_rules, target_graph, fact_expiries, expires_at
        )

        for col in spec.collections:
            items = _resolve_json_path(payload, col.collection_field)
            if not isinstance(items, list):
                continue
            for item in items:
                if not isinstance(item, dict):
                    continue
                item_raw = _resolve_json_path(item, col.item_id_field)
                if item_raw is _MISSING or item_raw is None:
                    continue
                item_node = self.terms.entity(item_raw, self.entity_prefix)
                for class_iri in col.static_types:
                    added += self._add_triple(
                        target_graph, (item_node, rdf_type, self.terms.iri(class_iri)), fact_expiries, expires_at
                    )
                if col.dynamic_type_field:
                    dyn_raw = _resolve_json_path(item, col.dynamic_type_field)
                    if dyn_raw is not _MISSING and dyn_raw is not None and str(dyn_raw).strip():
                        dyn_val = str(dyn_raw).strip()
                        if dyn_val.startswith(("http://", "https://", "urn:")):
                            if not col.allow_external_dynamic_types:
                                raise ValueError(
                                    f"External RDF class IRI {dyn_val!r} is disallowed in dynamic_type_field "
                                    f"'{col.dynamic_type_field}' (set allow_external_dynamic_types=True to permit)."
                                )
                            dyn_iri = dyn_val
                        else:
                            if not _LOCAL_CLASS_NAME_RE.match(dyn_val):
                                raise ValueError(
                                    f"Invalid dynamic class name {dyn_val!r} in '{col.dynamic_type_field}'."
                                )
                            dyn_iri = f"{col.dynamic_type_namespace}{dyn_val}"
                        added += self._add_triple(
                            target_graph, (item_node, rdf_type, self.terms.iri(dyn_iri)), fact_expiries, expires_at
                        )
                if col.link_to_root_predicate:
                    added += self._add_triple(
                        target_graph,
                        (item_node, self.terms.iri(col.link_to_root_predicate), root_node),
                        fact_expiries,
                        expires_at,
                    )
                added += self._apply_field_rules(
                    item_node, item, col.item_rules, target_graph, fact_expiries, expires_at
                )

        return EffectApplicationResult(added=added, retracted=retracted)

    def lift(
        self,
        payload: dict[str, Any],
        spec: DeclarativeEffectSpec,
        target_graph: Any,
        args: dict[str, Any] | None = None,
        fact_expiries: dict[tuple[str, str, str], float] | None = None,
        expires_at: float | None = None,
    ) -> int:
        """Backward-compatible helper returning the number of newly asserted triples."""
        res = self.apply_effect(
            payload=payload,
            spec=spec,
            target_graph=target_graph,
            args=args,
            fact_expiries=fact_expiries,
            expires_at=expires_at,
        )
        return res.added

    def _apply_field_rules(
        self,
        subject_node: Any,
        record: dict[str, Any],
        rules: tuple[FieldTripleRule, ...],
        target_graph: Any,
        fact_expiries: dict[tuple[str, str, str], float] | None,
        expires_at: float | None,
    ) -> int:
        added = 0
        for rule in rules:
            raw_val = _resolve_json_path(record, rule.json_field)
            if raw_val is _MISSING or raw_val is None:
                continue
            pred = self.terms.iri(rule.predicate)
            if rule.node_kind == "iri":
                obj = self.terms.entity(raw_val, self.entity_prefix)
            else:
                obj = self.terms.literal(raw_val, rule.datatype)

            if rule.effective_cardinality == "replace":
                existing = self._find_matching(target_graph, subject=subject_node, predicate=pred)
                stale = [t for t in existing if t[2] != obj]
                if stale:
                    self._remove_triples(target_graph, stale, fact_expiries)

            added += self._add_triple(target_graph, (subject_node, pred, obj), fact_expiries, expires_at)
        return added
