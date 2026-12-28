"""
Declarative JSON-to-RDF Ephemeral Session ABox Lifter.

Designed to work with `rdflib.Graph` in production while also supporting a
lightweight tuple-sink fallback so mapping rules can be unit-tested without rdflib.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any

from .contracts import DeclarativeEffectSpec, FieldTripleRule, XSD_DECIMAL

DEFAULT_ENTITY_PREFIX = "urn:mcp:session:entity:"
RDF_TYPE_IRI = "http://www.w3.org/1999/02/22-rdf-syntax-ns#type"


class _TermAdapter:
    """Lazily wraps rdflib URIRef/Literal when rdflib is installed, or plain tagged tuples in tests."""

    def __init__(self, use_rdflib: bool = True) -> None:
        self._rdflib_available = False
        if use_rdflib:
            try:
                from rdflib import Literal, URIRef  # type: ignore

                self._URIRef = URIRef
                self._Literal = Literal
                self._rdflib_available = True
            except ImportError:
                self._rdflib_available = False

    def iri(self, uri_str: str) -> Any:
        if self._rdflib_available:
            return self._URIRef(uri_str)
        return ("IRI", uri_str)

    def entity(self, raw_id: Any, prefix: str = DEFAULT_ENTITY_PREFIX) -> Any:
        clean = str(raw_id).strip()
        if clean.startswith(("http://", "https://", "urn:")):
            return self.iri(clean)
        return self.iri(f"{prefix}{clean}")

    def literal(self, value: Any, datatype_iri: str) -> Any:
        if self._rdflib_available:
            if datatype_iri == XSD_DECIMAL:
                try:
                    return self._Literal(Decimal(str(value)), datatype=self._URIRef(datatype_iri))
                except InvalidOperation:
                    return self._Literal(str(value))
            return self._Literal(str(value) if isinstance(value, str) else value, datatype=self._URIRef(datatype_iri))
        return ("LIT", str(value), datatype_iri)


class DeclarativeJSONLifter:
    """Lifts structured tool JSON responses into an Ephemeral Session ABox."""

    def __init__(self, entity_prefix: str = DEFAULT_ENTITY_PREFIX, use_rdflib: bool = True) -> None:
        self.entity_prefix = entity_prefix
        self.terms = _TermAdapter(use_rdflib=use_rdflib)

    def lift(self, payload: dict[str, Any], spec: DeclarativeEffectSpec, target_graph: Any) -> int:
        if spec.root_id_field not in payload or payload[spec.root_id_field] is None:
            return 0

        before = len(target_graph)
        rdf_type = self.terms.iri(RDF_TYPE_IRI)
        root_node = self.terms.entity(payload[spec.root_id_field], self.entity_prefix)

        for class_iri in spec.root_static_types:
            target_graph.add((root_node, rdf_type, self.terms.iri(class_iri)))

        self._apply_field_rules(root_node, payload, spec.root_rules, target_graph)

        for col in spec.collections:
            items = payload.get(col.collection_field)
            if not isinstance(items, list):
                continue
            for item in items:
                if not isinstance(item, dict) or col.item_id_field not in item:
                    continue
                item_node = self.terms.entity(item[col.item_id_field], self.entity_prefix)
                for class_iri in col.static_types:
                    target_graph.add((item_node, rdf_type, self.terms.iri(class_iri)))
                if col.dynamic_type_field and item.get(col.dynamic_type_field):
                    dyn_val = str(item[col.dynamic_type_field]).strip()
                    dyn_iri = (
                        dyn_val
                        if dyn_val.startswith(("http://", "https://", "urn:"))
                        else f"{col.dynamic_type_namespace}{dyn_val}"
                    )
                    target_graph.add((item_node, rdf_type, self.terms.iri(dyn_iri)))
                if col.link_to_root_predicate:
                    target_graph.add(
                        (item_node, self.terms.iri(col.link_to_root_predicate), root_node)
                    )
                self._apply_field_rules(item_node, item, col.item_rules, target_graph)

        return len(target_graph) - before

    def _apply_field_rules(
        self,
        subject_node: Any,
        record: dict[str, Any],
        rules: tuple[FieldTripleRule, ...],
        target_graph: Any,
    ) -> None:
        for rule in rules:
            if rule.json_field not in record or record[rule.json_field] is None:
                continue
            raw_val = record[rule.json_field]
            pred = self.terms.iri(rule.predicate)
            if rule.node_kind == "iri":
                obj = self.terms.entity(raw_val, self.entity_prefix)
            else:
                obj = self.terms.literal(raw_val, rule.datatype)
            target_graph.add((subject_node, pred, obj))
