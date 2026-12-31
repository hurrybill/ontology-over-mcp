"""
Ontology-Driven Instance Query Engine & Backward-Chaining Goal Planner
(`OntologyQueryPlanner`) for `KnowledgeGraphExtension`.

Provides four controlled, provenance-aware primitives for MCP Agents:
1. `describe_schema` : Inspect TBox classes, relations, inverse axioms, KG sources, and tool contracts.
2. `query_instances` : Query OWL 2 RL inferred instances across live + curated + extracted KG tiers.
3. `explain_entity`  : 360-degree entity semantic dossier with TTL remaining & advisory warnings.
4. `plan_goal`       : Dry-run SHACL gap analysis + inverse-aware backward chaining over tool contracts
                       + surfaced advisory warnings from `extracted_kg`.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Sequence

from rdflib import BNode, Graph, Namespace, OWL, RDF, RDFS, URIRef
from rdflib.collection import Collection

from ...contracts import ToolSemanticContract
from ...lifter import DEFAULT_ENTITY_PREFIX, RDF_TYPE_IRI, _TermAdapter, triple_key
from ...reasoner import SH, DualCoreTBoxReasoner
from .connectors import KnowledgeGraphConnector, PropertyGraphKGConnector
from .trust import (
    TRUST_CURATED_KG,
    TRUST_EXTRACTED_KG,
    TRUST_LIVE_AUTHORITATIVE,
    KGSessionLedger,
)

OWL_NS = Namespace("http://www.w3.org/2002/07/owl#")


def _local_name(iri: str) -> str:
    if "#" in iri:
        return iri.rsplit("#", 1)[1]
    if "/" in iri:
        return iri.rsplit("/", 1)[1]
    if ":" in iri:
        return iri.rsplit(":", 1)[1]
    return iri


class OntologyQueryPlanner:
    """Executes ontology-guided queries, entity explanation, and backward-chaining goal planning."""

    def __init__(
        self,
        *,
        provider: Any,
        connectors: Sequence[KnowledgeGraphConnector],
        entity_prefix: str = DEFAULT_ENTITY_PREFIX,
    ) -> None:
        self.provider = provider
        self.connectors = list(connectors)
        self.entity_prefix = entity_prefix
        self.terms = _TermAdapter(use_rdflib=True)

    def _canonicalize_id(self, raw_id: str) -> str:
        clean = str(raw_id).strip()
        for conn in self.connectors:
            if isinstance(conn, PropertyGraphKGConnector):
                clean = conn.alignment.canonicalize_entity_id(clean)
        return clean

    def _compact(self, g: Graph, term: Any) -> str:
        s = str(term)
        if s.startswith(self.entity_prefix):
            return s[len(self.entity_prefix) :]
        if isinstance(term, URIRef):
            try:
                return g.namespace_manager.normalizeUri(s)
            except Exception:
                return s
        return s

    def _resolve_tbox_term(self, owl_tbox: Graph, shacl_tbox: Graph, raw: str) -> URIRef | None:
        clean = raw.strip()
        if clean.startswith(("http://", "https://", "urn:")):
            return URIRef(clean)
        # Try prefix:local expansion
        if ":" in clean:
            pfx, local = clean.split(":", 1)
            for ns_p, ns_uri in list(owl_tbox.namespaces()) + list(shacl_tbox.namespaces()):
                if str(ns_p) == pfx:
                    return URIRef(f"{ns_uri}{local}")
        # Match by local name across declared classes & properties
        candidates: set[URIRef] = set()
        for g in (owl_tbox, shacl_tbox):
            for s, p, o in g:
                for node in (s, p, o):
                    if isinstance(node, URIRef) and _local_name(str(node)) == clean:
                        candidates.add(node)
        if candidates:
            # Prefer non-W3C domain IRI
            domain = [
                c
                for c in sorted(candidates, key=str)
                if not str(c).startswith(
                    (
                        "http://www.w3.org/2002/07/owl#",
                        "http://www.w3.org/1999/02/22-rdf-syntax-ns#",
                        "http://www.w3.org/2000/01/rdf-schema#",
                        "http://www.w3.org/ns/shacl#",
                    )
                )
            ]
            return domain[0] if domain else sorted(candidates, key=str)[0]
        return None

    async def ensure_all_ontologies_loaded(self, session: Any) -> None:
        for uri in self.provider.list_ontology_uris():
            await self.provider.middleware.ensure_ontology_loaded_async(session, uri)

    async def pull_connectors_into_ledger(
        self,
        *,
        session: Any,
        ledger: KGSessionLedger,
        entity_ids: Sequence[str] = (),
        class_iris: Sequence[str] = (),
        max_hops: int = 2,
        tiers: Sequence[str] | None = None,
    ) -> dict[str, dict[str, int]]:
        """Pull scoped subgraphs from matching connectors into `ledger` (respecting cache TTL)."""
        canonical_eids = [self._canonicalize_id(e) for e in entity_ids if str(e).strip()]
        now = time.time()
        ledger.prune_expired(now)
        pull_stats: dict[str, dict[str, int]] = {}

        for conn in self.connectors:
            if tiers is not None and conn.trust_tier not in tiers:
                continue
            cache_key = (
                f"{conn.source_id}|e={','.join(sorted(canonical_eids))}|"
                f"c={','.join(sorted(class_iris))}|h={max_hops}"
            )
            last_pull = ledger.pull_timestamps.get(cache_key, 0.0)
            if (now - last_pull) < conn.cache_ttl_seconds:
                continue

            res = await conn.fetch_subgraph(
                entity_ids=canonical_eids,
                class_iris=class_iris,
                max_hops=max_hops,
            )
            counts = ledger.ingest_triples(
                res.triples,
                allowed_gate_predicates=conn.allowed_gate_predicates,
                live_abox=session.abox,
                live_fact_expiries=session.fact_expiries,
            )
            ledger.pull_timestamps[cache_key] = now
            pull_stats[conn.source_id] = counts

        return pull_stats

    def _expand_trusted_graph_sync(
        self,
        owl_tbox: Graph,
        live_abox: Graph,
        curated_graph: Graph,
    ) -> Graph:
        working = Graph()
        for prefix, ns in owl_tbox.namespaces():
            working.bind(prefix, ns)
        for t in owl_tbox:
            working.add(t)
        abox_triples = list(live_abox) + list(curated_graph)
        for t in abox_triples:
            working.add(t)
        reasoner: DualCoreTBoxReasoner = self.provider.middleware.reasoner
        reasoner.expand_closure(working, owl_tbox, abox_triples=abox_triples)
        return working

    async def describe_schema(
        self,
        session: Any,
        concept: str | None = None,
    ) -> dict[str, Any]:
        await self.ensure_all_ontologies_loaded(session)
        owl_g: Graph = session.owl_tbox
        shacl_g: Graph = session.shacl_tbox

        target_ref = self._resolve_tbox_term(owl_g, shacl_g, concept) if concept else None

        classes: dict[str, dict[str, Any]] = {}
        for cls_node in owl_g.subjects(RDF.type, OWL.Class):
            if not isinstance(cls_node, URIRef):
                continue
            if target_ref is not None and cls_node != target_ref:
                continue
            c_key = self._compact(owl_g, cls_node)
            parents = sorted(
                self._compact(owl_g, p)
                for p in owl_g.objects(cls_node, RDFS.subClassOf)
                if isinstance(p, URIRef)
            )
            disjoints = sorted(
                self._compact(owl_g, d)
                for d in owl_g.objects(cls_node, OWL.disjointWith)
                if isinstance(d, URIRef)
            )
            classes[c_key] = {
                "iri": str(cls_node),
                "sub_class_of": parents,
                "disjoint_with": disjoints,
            }

        relations: dict[str, dict[str, Any]] = {}
        for prop_node in owl_g.subjects(RDF.type, OWL.ObjectProperty):
            if not isinstance(prop_node, URIRef):
                continue
            if target_ref is not None and prop_node != target_ref:
                continue
            p_key = self._compact(owl_g, prop_node)
            invs = sorted(
                self._compact(owl_g, inv)
                for inv in list(owl_g.objects(prop_node, OWL.inverseOf))
                + list(owl_g.subjects(OWL.inverseOf, prop_node))
                if isinstance(inv, URIRef)
            )
            relations[p_key] = {
                "iri": str(prop_node),
                "inverse_of": invs,
            }

        attributes: dict[str, dict[str, Any]] = {}
        for attr_node in owl_g.subjects(RDF.type, OWL.DatatypeProperty):
            if not isinstance(attr_node, URIRef):
                continue
            if target_ref is not None and attr_node != target_ref:
                continue
            a_key = self._compact(owl_g, attr_node)
            ranges = sorted(
                self._compact(owl_g, r)
                for r in owl_g.objects(attr_node, RDFS.range)
                if isinstance(r, URIRef)
            )
            attributes[a_key] = {"iri": str(attr_node), "range": ranges}

        tool_contracts_summary: dict[str, Any] = {}
        for t_name, contract in sorted(self.provider.contracts.items()):
            eff = contract.postcondition_effect
            produced_types: list[str] = []
            produced_preds: list[str] = []
            if eff is not None:
                produced_types.extend(self._compact(owl_g, URIRef(t)) for t in eff.root_static_types)
                produced_preds.extend(self._compact(owl_g, URIRef(r.predicate)) for r in eff.root_rules)
                for col in eff.collections:
                    produced_types.extend(self._compact(owl_g, URIRef(t)) for t in col.static_types)
                    if col.dynamic_type_field:
                        produced_types.append(f"dynamic:{col.dynamic_type_field}")
                    if col.link_to_root_predicate:
                        produced_preds.append(self._compact(owl_g, URIRef(col.link_to_root_predicate)))
                    produced_preds.extend(self._compact(owl_g, URIRef(r.predicate)) for r in col.item_rules)
            tool_contracts_summary[t_name] = {
                "has_precondition": bool(contract.precondition_shape),
                "precondition_shape": (
                    self._compact(shacl_g, URIRef(contract.precondition_shape))
                    if contract.precondition_shape
                    else None
                ),
                "args": sorted(contract.arg_bindings.keys()),
                "produces_types": sorted(set(produced_types)),
                "produces_predicates": sorted(set(produced_preds)),
                "has_retractions": bool(eff and eff.retractions),
            }

        return {
            "loaded_ontologies": list(session.loaded_ontologies.keys()),
            "classes": classes,
            "relations": relations,
            "attributes": attributes,
            "connectors": [c.describe() for c in self.connectors],
            "tool_contracts": tool_contracts_summary,
        }

    def _collect_entity_facts(
        self,
        *,
        entity_node: URIRef,
        session: Any,
        ledger: KGSessionLedger,
        inferred_trusted: Graph,
        now: float,
    ) -> dict[str, Any]:
        owl_g: Graph = session.owl_tbox
        inferred_types = sorted(
            {
                self._compact(owl_g, c)
                for c in inferred_trusted.objects(entity_node, RDF.type)
                if isinstance(c, URIRef)
                and not str(c).startswith(
                    (
                        "http://www.w3.org/2002/07/owl#",
                        "http://www.w3.org/2000/01/rdf-schema#",
                        "http://www.w3.org/1999/02/22-rdf-syntax-ns#",
                    )
                )
            }
        )

        live_facts: list[dict[str, Any]] = []
        for s, p, o in list(session.abox.triples((entity_node, None, None))) + list(
            session.abox.triples((None, None, entity_node))
        ):
            direction = "outgoing" if s == entity_node else "incoming"
            other = o if direction == "outgoing" else s
            tk = triple_key((s, p, o))
            exp = session.fact_expiries.get(tk)
            prov = ledger.provenance.get(tk)
            live_facts.append(
                {
                    "direction": direction,
                    "predicate": self._compact(owl_g, p),
                    "value": self._compact(owl_g, other),
                    "trust_tier": TRUST_LIVE_AUTHORITATIVE,
                    "source_id": prov.source_id if prov else "workflow:tool",
                    "ttl_remaining_s": round(max(0.0, exp - now), 2) if exp is not None else None,
                }
            )

        curated_facts: list[dict[str, Any]] = []
        for s, p, o in list(ledger.curated_graph.triples((entity_node, None, None))) + list(
            ledger.curated_graph.triples((None, None, entity_node))
        ):
            direction = "outgoing" if s == entity_node else "incoming"
            other = o if direction == "outgoing" else s
            tk = triple_key((s, p, o))
            prov = ledger.provenance.get(tk)
            curated_facts.append(
                {
                    "direction": direction,
                    "predicate": self._compact(owl_g, p),
                    "value": self._compact(owl_g, other),
                    "trust_tier": TRUST_CURATED_KG,
                    "gate_eligible": tk in ledger.gate_eligible_keys,
                    "source_id": prov.source_id if prov else "curated_kg",
                    "confidence": prov.confidence if prov else 1.0,
                    "evidence": prov.evidence if prov else None,
                }
            )

        advisory_facts: list[dict[str, Any]] = []
        for s, p, o in list(ledger.advisory_graph.triples((entity_node, None, None))) + list(
            ledger.advisory_graph.triples((None, None, entity_node))
        ):
            direction = "outgoing" if s == entity_node else "incoming"
            other = o if direction == "outgoing" else s
            tk = triple_key((s, p, o))
            prov = ledger.advisory_provenance.get(tk)
            advisory_facts.append(
                {
                    "direction": direction,
                    "predicate": self._compact(owl_g, p),
                    "value": self._compact(owl_g, other),
                    "trust_tier": TRUST_EXTRACTED_KG,
                    "gate_eligible": False,
                    "source_id": prov.source_id if prov else "extracted_kg",
                    "confidence": prov.confidence if prov else 0.85,
                    "evidence": prov.evidence if prov else None,
                }
            )

        return {
            "entity_id": self._compact(owl_g, entity_node),
            "iri": str(entity_node),
            "inferred_types": inferred_types,
            "live_authoritative": live_facts,
            "curated_kg": curated_facts,
            "extracted_kg_advisories": advisory_facts,
        }

    async def query_instances(
        self,
        *,
        session: Any,
        ledger: KGSessionLedger,
        class_name: str,
        filters: dict[str, Any] | None = None,
        entity_ids: Sequence[str] | None = None,
        include_kg: bool = True,
        max_hops: int = 1,
    ) -> dict[str, Any]:
        await self.ensure_all_ontologies_loaded(session)
        owl_g: Graph = session.owl_tbox
        shacl_g: Graph = session.shacl_tbox
        session.prune_expired_facts()
        ledger.prune_expired()

        cls_ref = self._resolve_tbox_term(owl_g, shacl_g, class_name)
        if cls_ref is None:
            raise ValueError(f"Unknown ontology class {class_name!r}.")

        # Collect target class plus all declared subclasses so KG connectors can pull subtype instances
        subclasses: set[str] = {str(cls_ref)}
        changed = True
        while changed:
            changed = False
            for sub, _, sup in owl_g.triples((None, RDFS.subClassOf, None)):
                if isinstance(sub, URIRef) and str(sup) in subclasses and str(sub) not in subclasses:
                    subclasses.add(str(sub))
                    changed = True

        pull_stats: dict[str, dict[str, int]] = {}
        if include_kg and self.connectors:
            pull_stats = await self.pull_connectors_into_ledger(
                session=session,
                ledger=ledger,
                entity_ids=entity_ids or (),
                class_iris=sorted(subclasses),
                max_hops=max_hops,
            )

        inferred_trusted = await asyncio.to_thread(
            self._expand_trusted_graph_sync, owl_g, session.abox, ledger.curated_graph
        )

        filter_pairs: list[tuple[URIRef, str]] = []
        for fk, fv in (filters or {}).items():
            pred_ref = self._resolve_tbox_term(owl_g, shacl_g, fk)
            if pred_ref is None:
                raise ValueError(f"Unknown filter property {fk!r}.")
            filter_pairs.append((pred_ref, str(fv)))

        explicit_nodes = (
            {self.terms.entity(self._canonicalize_id(e), self.entity_prefix) for e in entity_ids}
            if entity_ids
            else None
        )

        matched_nodes: list[URIRef] = []
        for subj in sorted(set(inferred_trusted.subjects(RDF.type, cls_ref)), key=str):
            if not isinstance(subj, URIRef):
                continue
            if explicit_nodes is not None and subj not in explicit_nodes:
                continue
            # Exclude TBox class definitions themselves
            if (subj, RDF.type, OWL.Class) in owl_g:
                continue
            ok = True
            for pred_ref, expected_val in filter_pairs:
                vals = [self._compact(owl_g, o) for o in inferred_trusted.objects(subj, pred_ref)]
                raw_vals = [str(o) for o in inferred_trusted.objects(subj, pred_ref)]
                if expected_val not in vals and expected_val not in raw_vals:
                    ok = False
                    break
            if ok:
                matched_nodes.append(subj)

        now = time.time()
        instances = [
            self._collect_entity_facts(
                entity_node=node,
                session=session,
                ledger=ledger,
                inferred_trusted=inferred_trusted,
                now=now,
            )
            for node in matched_nodes
        ]
        return {
            "class": self._compact(owl_g, cls_ref),
            "class_iri": str(cls_ref),
            "count": len(instances),
            "pull_stats": pull_stats,
            "instances": instances,
        }

    async def explain_entity(
        self,
        *,
        session: Any,
        ledger: KGSessionLedger,
        entity_id: str,
        include_kg: bool = True,
        max_hops: int = 2,
    ) -> dict[str, Any]:
        await self.ensure_all_ontologies_loaded(session)
        session.prune_expired_facts()
        ledger.prune_expired()

        canonical = self._canonicalize_id(entity_id)
        entity_node = self.terms.entity(canonical, self.entity_prefix)

        pull_stats: dict[str, dict[str, int]] = {}
        if include_kg and self.connectors:
            pull_stats = await self.pull_connectors_into_ledger(
                session=session,
                ledger=ledger,
                entity_ids=[canonical],
                max_hops=max_hops,
            )

        inferred_trusted = await asyncio.to_thread(
            self._expand_trusted_graph_sync, session.owl_tbox, session.abox, ledger.curated_graph
        )
        dossier = self._collect_entity_facts(
            entity_node=entity_node,
            session=session,
            ledger=ledger,
            inferred_trusted=inferred_trusted,
            now=time.time(),
        )
        dossier["requested_id"] = entity_id
        dossier["canonical_id"] = canonical
        dossier["pull_stats"] = pull_stats
        return dossier

    def _build_inverse_map(self, owl_g: Graph) -> dict[str, set[str]]:
        inv_map: dict[str, set[str]] = {}
        for p1, _, p2 in owl_g.triples((None, OWL.inverseOf, None)):
            if isinstance(p1, URIRef) and isinstance(p2, URIRef):
                inv_map.setdefault(str(p1), set()).add(str(p2))
                inv_map.setdefault(str(p2), set()).add(str(p1))
        return inv_map

    def _build_subclass_ancestors(self, owl_g: Graph) -> dict[str, set[str]]:
        ancestors: dict[str, set[str]] = {}
        for cls_node in owl_g.subjects(RDF.type, OWL.Class):
            if isinstance(cls_node, URIRef):
                ancestors.setdefault(str(cls_node), {str(cls_node)})
        changed = True
        while changed:
            changed = False
            for sub, _, sup in owl_g.triples((None, RDFS.subClassOf, None)):
                if isinstance(sub, URIRef) and isinstance(sup, URIRef):
                    s_set = ancestors.setdefault(str(sub), {str(sub)})
                    sup_anc = ancestors.get(str(sup), {str(sup)})
                    before = len(s_set)
                    s_set.add(str(sup))
                    s_set.update(sup_anc)
                    if len(s_set) != before:
                        changed = True
        return ancestors

    def _index_tool_producers(
        self, owl_g: Graph
    ) -> tuple[dict[str, set[str]], dict[str, set[str]], dict[str, set[str]]]:
        """
        Return:
        - class_producers: target_class_iri -> set of tool_names producing it (via subclasses or dynamic ns)
        - pred_producers: target_predicate_iri -> set of tool_names producing it (including inverseOf)
        - tool_produces_labels: tool_name -> human-readable summary list of produced compact terms
        """
        inv_map = self._build_inverse_map(owl_g)
        ancestors = self._build_subclass_ancestors(owl_g)
        class_producers: dict[str, set[str]] = {}
        pred_producers: dict[str, set[str]] = {}
        tool_labels: dict[str, set[str]] = {}

        def _reg_class(tool_name: str, cls_iri: str) -> None:
            for anc in ancestors.get(cls_iri, {cls_iri}):
                class_producers.setdefault(anc, set()).add(tool_name)
            tool_labels.setdefault(tool_name, set()).add(self._compact(owl_g, URIRef(cls_iri)))

        def _reg_pred(tool_name: str, pred_iri: str) -> None:
            pred_producers.setdefault(pred_iri, set()).add(tool_name)
            tool_labels.setdefault(tool_name, set()).add(self._compact(owl_g, URIRef(pred_iri)))
            for inv in inv_map.get(pred_iri, ()):
                pred_producers.setdefault(inv, set()).add(tool_name)
                tool_labels.setdefault(tool_name, set()).add(
                    f"{self._compact(owl_g, URIRef(inv))} (via inverseOf {self._compact(owl_g, URIRef(pred_iri))})"
                )

        for t_name, contract in self.provider.contracts.items():
            eff = contract.postcondition_effect
            if eff is None:
                continue
            for c_iri in eff.root_static_types:
                _reg_class(t_name, c_iri)
            for rule in eff.root_rules:
                _reg_pred(t_name, rule.predicate)
            for col in eff.collections:
                for c_iri in col.static_types:
                    _reg_class(t_name, c_iri)
                if col.dynamic_type_field and col.dynamic_type_namespace:
                    # A collection emitting dynamic classes in namespace NS can produce domain classes in NS
                    ns_prefix = col.dynamic_type_namespace
                    for cls_node in owl_g.subjects(RDF.type, OWL.Class):
                        if isinstance(cls_node, URIRef) and str(cls_node).startswith(ns_prefix):
                            _reg_class(t_name, str(cls_node))
                if col.link_to_root_predicate:
                    _reg_pred(t_name, col.link_to_root_predicate)
                for rule in col.item_rules:
                    _reg_pred(t_name, rule.predicate)

        return class_producers, pred_producers, tool_labels

    def _extract_shape_requirements(
        self, shacl_g: Graph, shape_iri: str
    ) -> list[dict[str, Any]]:
        """Extract structured property requirements from a SHACL NodeShape for backward-chaining."""
        shape_node = URIRef(shape_iri)
        reqs: list[dict[str, Any]] = []
        for prop_shape in shacl_g.objects(shape_node, SH.property):
            path_node = shacl_g.value(prop_shape, SH.path)
            steps: list[URIRef] = []
            if isinstance(path_node, BNode) and (path_node, RDF.first, None) in shacl_g:
                steps = [item for item in Collection(shacl_g, path_node) if isinstance(item, URIRef)]
            elif isinstance(path_node, URIRef):
                steps = [path_node]
            req_class = shacl_g.value(prop_shape, SH["class"])
            msg = shacl_g.value(prop_shape, SH.message)
            min_cnt = shacl_g.value(prop_shape, SH.minCount)
            max_cnt = shacl_g.value(prop_shape, SH.maxCount)
            has_not = shacl_g.value(prop_shape, SH["not"]) is not None
            min_inc = shacl_g.value(prop_shape, SH.minInclusive)
            max_inc = shacl_g.value(prop_shape, SH.maxInclusive)
            has_val = shacl_g.value(prop_shape, SH.hasValue)
            max_cnt_int = int(str(max_cnt)) if max_cnt is not None else None
            is_negative_only = (max_cnt_int == 0) or (
                has_not and req_class is None and has_val is None and min_cnt is None
            )
            reqs.append(
                {
                    "steps": [str(s) for s in steps],
                    "compact_path": " -> ".join(self._compact(shacl_g, s) for s in steps),
                    "required_class": str(req_class) if isinstance(req_class, URIRef) else None,
                    "has_value": str(has_val) if has_val is not None else None,
                    "max_count": max_cnt_int,
                    "is_negative_only": is_negative_only,
                    "min_inclusive": str(min_inc) if min_inc is not None else None,
                    "max_inclusive": str(max_inc) if max_inc is not None else None,
                    "message": str(msg) if msg is not None else "",
                }
            )
        return reqs

    async def plan_goal(
        self,
        *,
        session: Any,
        ledger: KGSessionLedger,
        target_tool: str,
        arguments: dict[str, Any],
        include_kg: bool = True,
    ) -> dict[str, Any]:
        """
        Dry-run SHACL precondition check + backward-chaining tool planner + advisory risk overlay.
        Never executes the target tool and never lets `extracted_kg` satisfy strict preconditions.
        """
        await self.ensure_all_ontologies_loaded(session)
        session.prune_expired_facts()
        ledger.prune_expired()

        contract: ToolSemanticContract | None = self.provider.contracts.get(target_tool)
        if contract is None:
            return {
                "target_tool": target_tool,
                "arguments": arguments,
                "guarded": False,
                "ready_to_execute": True,
                "missing_preconditions": [],
                "recommended_steps": [],
                "argument_adjustments": [],
                "advisory_warnings": [],
                "untrusted_kg_claims_ignored_by_gate": [],
            }

        # Extract entity IDs referenced by IRI arg bindings
        target_entities: list[str] = []
        for arg_name, binding in contract.arg_bindings.items():
            if binding.node_kind == "iri" and arguments.get(arg_name) is not None:
                target_entities.append(self._canonicalize_id(str(arguments[arg_name])))

        if include_kg and self.connectors and target_entities:
            await self.pull_connectors_into_ledger(
                session=session,
                ledger=ledger,
                entity_ids=target_entities,
                max_hops=2,
            )

        # Build the exact same gate_abox that real tool interception uses (strictly excluding extracted_kg!)
        gate_abox = await self.provider.middleware.build_gate_abox_async(
            session=session,
            tool_name=target_tool,
            args=arguments,
            contract=contract,
        )
        reasoner: DualCoreTBoxReasoner = self.provider.middleware.reasoner
        report = await reasoner.validate_invocation_async(
            contract=contract,
            args=arguments,
            session_abox=gate_abox,
            owl_tbox=session.owl_tbox,
            shacl_tbox=session.shacl_tbox,
        )

        # Match violations back to SHACL shape constraints and run backward chaining
        owl_g: Graph = session.owl_tbox
        shacl_g: Graph = session.shacl_tbox
        class_producers, pred_producers, tool_labels = self._index_tool_producers(owl_g)

        shape_reqs = sorted(
            (
                self._extract_shape_requirements(shacl_g, contract.precondition_shape)
                if contract.precondition_shape
                else []
            ),
            key=lambda r: (len(r["steps"]), r["compact_path"], r["message"]),
        )
        violated_paths = {v.path for v in report.violations}
        violated_msgs = {v.message for v in report.violations}

        needed_set: set[str] = set()
        dep_edges: dict[str, set[str]] = {}
        tool_reasons: dict[str, list[str]] = {}
        argument_adjustments: list[dict[str, str]] = []
        sub_conforms_cache: dict[str, bool] = {}

        def _collect_producers_for_req(req: dict[str, Any], exclude_tool: str) -> list[str]:
            if req.get("is_negative_only"):
                return []
            steps = req["steps"]
            found: set[str] = set()
            if len(steps) >= 2:
                # Sequence path e.g. (targetDevice, operatingState) or (targetDevice, hasActiveLock)
                final_pred = steps[-1]
                found.update(pred_producers.get(final_pred, set()))
            if req["required_class"]:
                cls_tools = class_producers.get(req["required_class"], set())
                if found:
                    narrowed = found.intersection(cls_tools)
                    found = narrowed if narrowed else found.union(cls_tools)
                else:
                    found.update(cls_tools)
            found.discard(exclude_tool)
            return sorted(found)

        async def _sub_tool_already_conforms(prod_tool: str, prod_contract: ToolSemanticContract) -> bool:
            if prod_tool in sub_conforms_cache:
                return sub_conforms_cache[prod_tool]
            sub_args = {k: v for k, v in arguments.items() if k in prod_contract.arg_bindings}
            if len(sub_args) < len(prod_contract.arg_bindings):
                sub_conforms_cache[prod_tool] = False
                return False
            sub_report = await reasoner.validate_invocation_async(
                contract=prod_contract,
                args=sub_args,
                session_abox=gate_abox,
                owl_tbox=owl_g,
                shacl_tbox=shacl_g,
            )
            sub_conforms_cache[prod_tool] = sub_report.conforms
            return sub_report.conforms

        async def _add_tool_with_deps(prod_tool: str, reason: str, visiting: set[str]) -> None:
            if prod_tool in visiting:
                return
            visiting.add(prod_tool)
            needed_set.add(prod_tool)
            dep_edges.setdefault(prod_tool, set())
            prod_contract: ToolSemanticContract | None = self.provider.contracts.get(prod_tool)
            if prod_contract and prod_contract.precondition_shape:
                already_ok = await _sub_tool_already_conforms(prod_tool, prod_contract)
                if not already_ok:
                    # Recursively schedule upstream prerequisites of `prod_tool` only when unmet
                    sub_reqs = sorted(
                        self._extract_shape_requirements(shacl_g, prod_contract.precondition_shape),
                        key=lambda r: (len(r["steps"]), r["compact_path"]),
                    )
                    for sub_req in sub_reqs:
                        for dep_tool in _collect_producers_for_req(sub_req, exclude_tool=prod_tool):
                            if dep_tool != target_tool:
                                dep_edges[prod_tool].add(dep_tool)
                                await _add_tool_with_deps(
                                    dep_tool,
                                    f"prerequisite for `{prod_tool}` ({sub_req['compact_path']})",
                                    visiting,
                                )
            tool_reasons.setdefault(prod_tool, [])
            if reason not in tool_reasons[prod_tool]:
                tool_reasons[prod_tool].append(reason)

        for req in shape_reqs:
            is_violated = (req["compact_path"] in violated_paths) or (
                req["message"] and req["message"] in violated_msgs
            )
            if not is_violated:
                continue
            # Pure scalar/bounds constraint directly on an invocation argument (1-step literal bound)
            if len(req["steps"]) == 1 and (req["min_inclusive"] is not None or req["max_inclusive"] is not None):
                argument_adjustments.append(
                    {
                        "path": req["compact_path"],
                        "min_inclusive": str(req["min_inclusive"]),
                        "max_inclusive": str(req["max_inclusive"]),
                        "message": req["message"],
                    }
                )
                continue

            producers = _collect_producers_for_req(req, exclude_tool=target_tool)
            for prod in producers:
                await _add_tool_with_deps(
                    prod,
                    f"satisfies `{req['compact_path']}`"
                    + (f" ({self._compact(owl_g, URIRef(req['required_class']))})" if req["required_class"] else ""),
                    visiting=set(),
                )

        # Deterministic topological sort: unguarded observation tools first, then guarded mutations
        def _tool_sort_key(t_name: str) -> tuple[int, str]:
            c = self.provider.contracts.get(t_name)
            has_pre = 1 if (c is not None and c.precondition_shape) else 0
            return (has_pre, t_name)

        needed_tools: list[str] = []
        remaining = set(needed_set)
        while remaining:
            ready_nodes = sorted(
                [t for t in remaining if not (dep_edges.get(t, set()) & remaining)],
                key=_tool_sort_key,
            )
            if not ready_nodes:
                ready_nodes = sorted(remaining, key=_tool_sort_key)
            nxt = ready_nodes[0]
            needed_tools.append(nxt)
            remaining.remove(nxt)

        recommended_steps = [
            {
                "step": idx,
                "tool": t_name,
                "reasons": tool_reasons.get(t_name, []),
                "produces": sorted(tool_labels.get(t_name, set())),
            }
            for idx, t_name in enumerate(needed_tools, start=1)
        ]

        # Surface advisory warnings & flag any untrusted extracted_kg claims that look like gate facts
        advisory_warnings: list[dict[str, Any]] = []
        untrusted_shadow_claims: list[dict[str, Any]] = []
        gate_pred_iris = {step for req in shape_reqs for step in req["steps"][1:]}
        inv_map = self._build_inverse_map(owl_g)
        gate_pred_with_inv = set(gate_pred_iris)
        for gp in gate_pred_iris:
            gate_pred_with_inv.update(inv_map.get(gp, set()))

        for eid in target_entities:
            e_node = self.terms.entity(eid, self.entity_prefix)
            for s, p, o in list(ledger.advisory_graph.triples((e_node, None, None))) + list(
                ledger.advisory_graph.triples((None, None, e_node))
            ):
                tk = triple_key((s, p, o))
                prov = ledger.advisory_provenance.get(tk)
                entry = {
                    "entity": eid,
                    "subject": self._compact(owl_g, s),
                    "predicate": self._compact(owl_g, p),
                    "value": self._compact(owl_g, o),
                    "source_id": prov.source_id if prov else "extracted_kg",
                    "trust_tier": TRUST_EXTRACTED_KG,
                    "confidence": prov.confidence if prov else 0.85,
                    "evidence": prov.evidence if prov else None,
                }
                if str(p) in gate_pred_with_inv:
                    untrusted_shadow_claims.append(entry)
                elif str(p) != RDF_TYPE_IRI:
                    advisory_warnings.append(entry)

        return {
            "target_tool": target_tool,
            "arguments": arguments,
            "guarded": True,
            "ready_to_execute": report.conforms,
            "inconsistent_entities": report.inconsistent_entities,
            "missing_preconditions": [v.to_dict() for v in report.violations],
            "recommended_steps": recommended_steps,
            "argument_adjustments": argument_adjustments,
            "advisory_warnings": advisory_warnings,
            "untrusted_kg_claims_ignored_by_gate": untrusted_shadow_claims,
        }
