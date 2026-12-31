"""
Dual-Core TBox Reasoner:
1. Splits incoming Turtle TBox into an OWL 2 RL axiom graph and an untouched
   pristine W3C SHACL shapes graph (via BFS blank-node isolation).
2. Evaluates OWL 2 RL deductive closure + consistency checks (`owl:Nothing`,
   explicit `owl:disjointWith`, `owl:AllDisjointClasses`, `owl:IrreflexiveProperty`)
   + W3C SHACL closed-world validation over an Ephemeral Session ABox.
3. Supports non-blocking async execution (`thread` via `asyncio.to_thread`,
   `process` via pre-warmed killable `spawn` worker for genuinely interruptible
   wall-clock timeouts across both OWL-RL and SHACL, or `inline`).
4. Formats validation messages for tool execution errors (`zh` or `en` locale).
"""

from __future__ import annotations

import asyncio
import atexit
import json
import multiprocessing
import threading
import time
import uuid
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from typing import Any

import owlrl
from pyshacl import validate as shacl_validate
from rdflib import BNode, Graph, Namespace, OWL, RDF, RDFS, URIRef
from rdflib.collection import Collection

from .contracts import ToolSemanticContract
from .lifter import DEFAULT_ENTITY_PREFIX, _TermAdapter
from .protocol import DEFAULT_REASONING_TIMEOUT_MS, MAX_INFERRED_TRIPLES, OntologyLimitError

SH = Namespace("http://www.w3.org/ns/shacl#")
CALL_NS = Namespace("urn:mcp:session:invocation:")

_ANNOTATION_NS_PREFIXES: tuple[str, ...] = (
    "http://www.w3.org/2004/02/skos/core#",
    "http://purl.org/dc/elements/1.1/",
    "http://purl.org/dc/terms/",
    "http://xmlns.com/foaf/0.1/",
)

_FAST_TBOX_PREDICATES: frozenset[URIRef] = frozenset(
    {
        RDF.type,
        RDFS.subClassOf,
        RDFS.subPropertyOf,
        RDFS.domain,
        RDFS.range,
        RDFS.label,
        RDFS.comment,
        RDFS.isDefinedBy,
        RDFS.seeAlso,
        OWL.inverseOf,
        OWL.equivalentClass,
        OWL.equivalentProperty,
        OWL.disjointWith,
        OWL.members,
        OWL.imports,
        OWL.versionInfo,
        OWL.versionIRI,
        OWL.deprecated,
        RDF.first,
        RDF.rest,
    }
)

_FAST_TBOX_DECL_TYPES: frozenset[URIRef] = frozenset(
    {
        OWL.Class,
        RDFS.Class,
        OWL.ObjectProperty,
        OWL.DatatypeProperty,
        OWL.AnnotationProperty,
        OWL.Ontology,
        OWL.SymmetricProperty,
        OWL.TransitiveProperty,
        OWL.IrreflexiveProperty,
        OWL.AllDisjointClasses,
        OWL.NamedIndividual,
        RDF.Property,
    }
)

_FALLBACK_ABOX_PREDICATES: frozenset[URIRef] = frozenset(
    {
        OWL.sameAs,
        OWL.differentFrom,
        RDFS.subClassOf,
        RDFS.subPropertyOf,
        RDFS.domain,
        RDFS.range,
        OWL.inverseOf,
        OWL.equivalentClass,
        OWL.equivalentProperty,
        OWL.disjointWith,
    }
)


def _transitive_closure_map(adj: dict[URIRef, set[URIRef]]) -> dict[URIRef, frozenset[URIRef]]:
    closed: dict[URIRef, frozenset[URIRef]] = {}
    for node in adj:
        visited: set[URIRef] = set()
        stack = list(adj.get(node, ()))
        while stack:
            curr = stack.pop()
            if curr == node or curr in visited:
                continue
            visited.add(curr)
            stack.extend(adj.get(curr, ()))
        if visited:
            closed[node] = frozenset(visited)
    return closed


@dataclass(frozen=True)
class CompiledTBoxIndex:
    """
    Pre-compiled OWL 2 RL / RDFS TBox index enabling sub-millisecond incremental closure
    for standard ontology guards (`subClassOf`, `subPropertyOf`, `inverseOf`, `domain`,
    `range`, `equivalentClass/Property`, `SymmetricProperty`, `TransitiveProperty`,
    `disjointWith`, `AllDisjointClasses`, `IrreflexiveProperty`).

    Automatically sets `can_use_fast_engine = False` whenever the TBox contains complex
    OWL 2 RL constructs (e.g. `owl:Restriction`, `owl:propertyChainAxiom`, `owl:hasKey`,
    `owl:FunctionalProperty`, `owl:sameAs`) so the reasoner transparently falls back to
    full `owlrl.DeductiveClosure`.
    """

    can_use_fast_engine: bool
    superclasses: dict[URIRef, frozenset[URIRef]]
    superproperties: dict[URIRef, frozenset[URIRef]]
    inverses: dict[URIRef, frozenset[URIRef]]
    symmetric_props: frozenset[URIRef]
    transitive_props: frozenset[URIRef]
    domains: dict[URIRef, frozenset[URIRef]]
    ranges: dict[URIRef, frozenset[URIRef]]
    disjoint_pairs: tuple[tuple[URIRef, URIRef], ...]
    irreflexive_props: frozenset[URIRef]

    @classmethod
    def compile(cls, owl_tbox: Graph) -> CompiledTBoxIndex:
        annotation_props: set[URIRef] = {
            s for s in owl_tbox.subjects(RDF.type, OWL.AnnotationProperty) if isinstance(s, URIRef)
        }

        # Collect blank nodes belonging strictly to owl:AllDisjointClasses declarations & their rdf:List chains
        allowed_bnodes: set[BNode] = set()
        disjoint_pairs_set: set[tuple[URIRef, URIRef]] = set()
        for adc in owl_tbox.subjects(RDF.type, OWL.AllDisjointClasses):
            if isinstance(adc, BNode):
                allowed_bnodes.add(adc)
            members_node = owl_tbox.value(adc, OWL.members)
            if members_node is not None and (members_node, RDF.first, None) in owl_tbox:
                curr: Any = members_node
                members: list[URIRef] = []
                while curr is not None and curr != RDF.nil:
                    if isinstance(curr, BNode):
                        allowed_bnodes.add(curr)
                    first_val = owl_tbox.value(curr, RDF.first)
                    if isinstance(first_val, URIRef):
                        members.append(first_val)
                    else:
                        # Complex class expression inside AllDisjointClasses -> fallback
                        allowed_bnodes.clear()
                        break
                    curr = owl_tbox.value(curr, RDF.rest)
                for i in range(len(members)):
                    for j in range(i + 1, len(members)):
                        disjoint_pairs_set.add((members[i], members[j]))

        for c1, _, c2 in owl_tbox.triples((None, OWL.disjointWith, None)):
            if isinstance(c1, URIRef) and isinstance(c2, URIRef):
                disjoint_pairs_set.add((c1, c2))

        irreflexive_props = frozenset(
            p for p in owl_tbox.subjects(RDF.type, OWL.IrreflexiveProperty) if isinstance(p, URIRef)
        )

        # Verify whether every triple in owl_tbox stays strictly inside the fast-supported subset
        fast_ok = True
        sub_cls_adj: dict[URIRef, set[URIRef]] = {}
        sub_prop_adj: dict[URIRef, set[URIRef]] = {}
        inv_adj: dict[URIRef, set[URIRef]] = {}
        sym_props: set[URIRef] = set()
        trans_props: set[URIRef] = set()
        raw_domains: dict[URIRef, set[URIRef]] = {}
        raw_ranges: dict[URIRef, set[URIRef]] = {}

        for s, p, o in owl_tbox:
            if not isinstance(p, URIRef):
                fast_ok = False
                continue

            if isinstance(s, BNode) and s not in allowed_bnodes:
                fast_ok = False
                continue
            if isinstance(o, BNode) and o not in allowed_bnodes:
                fast_ok = False
                continue

            if p in annotation_props or str(p).startswith(_ANNOTATION_NS_PREFIXES):
                continue
            if p not in _FAST_TBOX_PREDICATES:
                fast_ok = False
                continue

            if p == RDF.type:
                if not isinstance(o, URIRef):
                    fast_ok = False
                elif o in _FAST_TBOX_DECL_TYPES:
                    if o == OWL.SymmetricProperty and isinstance(s, URIRef):
                        sym_props.add(s)
                    elif o == OWL.TransitiveProperty and isinstance(s, URIRef):
                        trans_props.add(s)
                else:
                    # Named individual typed by a domain class in TBox is fine unless it is an unsupported OWL builtin
                    if str(o).startswith(str(OWL)) and o not in (OWL.Thing, OWL.Nothing):
                        fast_ok = False
            elif p == RDFS.subClassOf:
                if isinstance(s, URIRef) and isinstance(o, URIRef):
                    sub_cls_adj.setdefault(s, set()).add(o)
                else:
                    fast_ok = False
            elif p == OWL.equivalentClass:
                if isinstance(s, URIRef) and isinstance(o, URIRef):
                    sub_cls_adj.setdefault(s, set()).add(o)
                    sub_cls_adj.setdefault(o, set()).add(s)
                else:
                    fast_ok = False
            elif p == RDFS.subPropertyOf:
                if isinstance(s, URIRef) and isinstance(o, URIRef):
                    sub_prop_adj.setdefault(s, set()).add(o)
                else:
                    fast_ok = False
            elif p == OWL.equivalentProperty:
                if isinstance(s, URIRef) and isinstance(o, URIRef):
                    sub_prop_adj.setdefault(s, set()).add(o)
                    sub_prop_adj.setdefault(o, set()).add(s)
                else:
                    fast_ok = False
            elif p == OWL.inverseOf:
                if isinstance(s, URIRef) and isinstance(o, URIRef):
                    inv_adj.setdefault(s, set()).add(o)
                    inv_adj.setdefault(o, set()).add(s)
                else:
                    fast_ok = False
            elif p == RDFS.domain:
                if isinstance(s, URIRef) and isinstance(o, URIRef):
                    raw_domains.setdefault(s, set()).add(o)
                else:
                    fast_ok = False
            elif p == RDFS.range:
                if isinstance(s, URIRef) and isinstance(o, URIRef):
                    raw_ranges.setdefault(s, set()).add(o)
                else:
                    fast_ok = False
            elif p == OWL.disjointWith:
                if not (isinstance(s, URIRef) and isinstance(o, URIRef)):
                    fast_ok = False

        superclasses = _transitive_closure_map(sub_cls_adj)
        superproperties = _transitive_closure_map(sub_prop_adj)

        # Expand domain and range class targets with their full superclass closures
        domains: dict[URIRef, frozenset[URIRef]] = {}
        for prop, clss in raw_domains.items():
            expanded = set(clss)
            for c in clss:
                expanded.update(superclasses.get(c, ()))
            domains[prop] = frozenset(expanded)

        ranges: dict[URIRef, frozenset[URIRef]] = {}
        for prop, clss in raw_ranges.items():
            expanded = set(clss)
            for c in clss:
                expanded.update(superclasses.get(c, ()))
            ranges[prop] = frozenset(expanded)

        inverses = {k: frozenset(v) for k, v in inv_adj.items()}

        return cls(
            can_use_fast_engine=fast_ok,
            superclasses=superclasses,
            superproperties=superproperties,
            inverses=inverses,
            symmetric_props=frozenset(sym_props),
            transitive_props=frozenset(trans_props),
            domains=domains,
            ranges=ranges,
            disjoint_pairs=tuple(sorted(disjoint_pairs_set, key=lambda pair: (str(pair[0]), str(pair[1])))),
            irreflexive_props=irreflexive_props,
        )

    def abox_compatible(self, abox_triples: Any) -> bool:
        if not self.can_use_fast_engine:
            return False
        for _, p, _ in abox_triples:
            if p in _FALLBACK_ABOX_PREDICATES:
                return False
        return True

    def expand_graph(
        self,
        working_graph: Graph,
        *,
        max_inferred_triples: int = MAX_INFERRED_TRIPLES,
        max_timeout_ms: int = DEFAULT_REASONING_TIMEOUT_MS,
        t0: float | None = None,
    ) -> int:
        """
        Materialize exact least-fixpoint ABox closure for all fast-supported OWL 2 RL axioms
        directly into `working_graph`, enforcing triple and timeout caps incrementally.
        """
        start = time.perf_counter() if t0 is None else t0
        existing: set[tuple[Any, Any, Any]] = set(working_graph)
        base_count = len(existing)
        if base_count > max_inferred_triples:
            raise OntologyLimitError(
                f"OWL 2 RL closure expanded to {base_count} triples, "
                f"exceeding safety cap {max_inferred_triples}."
            )

        added: set[tuple[Any, Any, Any]] = set()
        prop_queue: deque[tuple[Any, URIRef, Any]] = deque()
        prop_seen: set[tuple[Any, URIRef, Any]] = set()
        out_trans: dict[URIRef, dict[Any, set[Any]]] = {}
        in_trans: dict[URIRef, dict[Any, set[Any]]] = {}
        type_seeds: list[tuple[Any, URIRef]] = []

        for s, p, o in existing:
            if p == RDF.type:
                if isinstance(o, URIRef):
                    type_seeds.append((s, o))
            elif isinstance(p, URIRef):
                # Skip pure TBox axiom predicates so we only reason over instance assertions
                if p in _FAST_TBOX_PREDICATES:
                    continue
                edge = (s, p, o)
                prop_seen.add(edge)
                prop_queue.append(edge)
                if p in self.transitive_props:
                    out_trans.setdefault(p, {}).setdefault(s, set()).add(o)
                    in_trans.setdefault(p, {}).setdefault(o, set()).add(s)

        def _enqueue_prop(s_node: Any, p_node: URIRef, o_node: Any) -> None:
            edge = (s_node, p_node, o_node)
            if edge in prop_seen:
                return
            prop_seen.add(edge)
            if edge not in existing:
                added.add(edge)
                if base_count + len(added) > max_inferred_triples:
                    raise OntologyLimitError(
                        f"OWL 2 RL closure expanded to {base_count + len(added)} triples, "
                        f"exceeding safety cap {max_inferred_triples}."
                    )
            if p_node in self.transitive_props:
                out_trans.setdefault(p_node, {}).setdefault(s_node, set()).add(o_node)
                in_trans.setdefault(p_node, {}).setdefault(o_node, set()).add(s_node)
            prop_queue.append(edge)

        # Phase 1: Property fixpoint (subPropertyOf, inverseOf, SymmetricProperty, TransitiveProperty)
        iters = 0
        while prop_queue:
            iters += 1
            if (iters & 255) == 0 and ((time.perf_counter() - start) * 1000.0) > max_timeout_ms:
                elapsed_ms = (time.perf_counter() - start) * 1000.0
                raise OntologyLimitError(
                    f"OWL 2 RL closure exceeded timeout budget ({elapsed_ms:.1f}ms > {max_timeout_ms}ms)."
                )
            s_node, p_node, o_node = prop_queue.popleft()

            for sp in self.superproperties.get(p_node, ()):
                _enqueue_prop(s_node, sp, o_node)

            if isinstance(o_node, (URIRef, BNode)):
                for inv_p in self.inverses.get(p_node, ()):
                    _enqueue_prop(o_node, inv_p, s_node)
                if p_node in self.symmetric_props:
                    _enqueue_prop(o_node, p_node, s_node)

            if p_node in self.transitive_props:
                preds_of_s = list(in_trans.get(p_node, {}).get(s_node, ()))
                for u in preds_of_s:
                    _enqueue_prop(u, p_node, o_node)
                succs_of_o = list(out_trans.get(p_node, {}).get(o_node, ()))
                for v in succs_of_o:
                    _enqueue_prop(s_node, p_node, v)

        # Phase 2: Domain / Range + Class hierarchy closure
        def _add_type(subj: Any, cls_ref: URIRef) -> None:
            t = (subj, RDF.type, cls_ref)
            if t not in existing and t not in added:
                added.add(t)
                if base_count + len(added) > max_inferred_triples:
                    raise OntologyLimitError(
                        f"OWL 2 RL closure expanded to {base_count + len(added)} triples, "
                        f"exceeding safety cap {max_inferred_triples}."
                    )

        if self.domains or self.ranges:
            for s_node, p_node, o_node in prop_seen:
                dom_clss = self.domains.get(p_node)
                if dom_clss:
                    for c in dom_clss:
                        _add_type(s_node, c)
                rng_clss = self.ranges.get(p_node)
                if rng_clss and isinstance(o_node, (URIRef, BNode)):
                    for c in rng_clss:
                        _add_type(o_node, c)

        for subj, cls_ref in type_seeds:
            for sup in self.superclasses.get(cls_ref, ()):
                _add_type(subj, sup)

        for triple in added:
            working_graph.add(triple)
        return len(added)


_TBOX_INDEX_CACHE_LOCK = threading.Lock()
_TBOX_INDEX_CACHE: OrderedDict[Any, CompiledTBoxIndex] = OrderedDict()
_TBOX_INDEX_CACHE_MAX = 32


def get_compiled_tbox_index(owl_tbox: Graph) -> CompiledTBoxIndex:
    """Compile (or fetch cached) `CompiledTBoxIndex` for `owl_tbox`."""
    if len(owl_tbox) <= 2000:
        cache_key: Any = frozenset(owl_tbox)
        with _TBOX_INDEX_CACHE_LOCK:
            cached = _TBOX_INDEX_CACHE.get(cache_key)
            if cached is not None:
                _TBOX_INDEX_CACHE.move_to_end(cache_key)
                return cached
        compiled = CompiledTBoxIndex.compile(owl_tbox)
        with _TBOX_INDEX_CACHE_LOCK:
            _TBOX_INDEX_CACHE[cache_key] = compiled
            _TBOX_INDEX_CACHE.move_to_end(cache_key)
            while len(_TBOX_INDEX_CACHE) > _TBOX_INDEX_CACHE_MAX:
                _TBOX_INDEX_CACHE.popitem(last=False)
        return compiled
    return CompiledTBoxIndex.compile(owl_tbox)


@dataclass(frozen=True)
class ViolationItem:
    path: str
    offending_value: str
    message: str

    def to_dict(self) -> dict[str, str]:
        return {
            "path": self.path,
            "offending_value": self.offending_value,
            "message": self.message,
        }


@dataclass
class ValidationReport:
    conforms: bool
    owl_inferred_triples: int
    elapsed_ms: float
    inconsistent_entities: list[str] = field(default_factory=list)
    violations: list[ViolationItem] = field(default_factory=list)


def split_owl_and_shacl_graphs(turtle_text: str) -> tuple[Graph, Graph]:
    """
    Isolate OWL/RDFS axioms from SHACL shapes including all nested blank nodes
    (property shapes, RDF Collection sequence paths, sh:or/sh:not lists) so
    OWL-RL closure never mutates SHACL list structures.
    """
    full_graph = Graph()
    full_graph.parse(data=turtle_text, format="turtle")

    shacl_roots: set[Any] = set()
    for s, p, o in full_graph:
        if str(p).startswith(str(SH)) or str(o).startswith(str(SH)):
            shacl_roots.add(s)

    excluded_nodes: set[Any] = set(shacl_roots)
    queue = list(shacl_roots)
    while queue:
        curr = queue.pop()
        for _, _, obj in full_graph.triples((curr, None, None)):
            if isinstance(obj, BNode) and obj not in excluded_nodes:
                excluded_nodes.add(obj)
                queue.append(obj)

    owl_graph = Graph()
    for prefix, ns in full_graph.namespaces():
        owl_graph.bind(prefix, ns)

    for s, p, o in full_graph:
        if s in excluded_nodes or str(p).startswith(str(SH)) or str(o).startswith(str(SH)):
            continue
        owl_graph.add((s, p, o))

    return owl_graph, full_graph


def _subprocess_worker_loop(conn: Any) -> None:
    """Isolated `spawn` worker loop executing OWL-RL + SHACL so the parent can hard-kill on timeout."""
    tbox_cache: OrderedDict[tuple[str, str], tuple[Graph, Graph]] = OrderedDict()
    conn.send(("READY", None))
    while True:
        try:
            msg = conn.recv()
        except EOFError:
            break
        if msg is None:
            break
        try:
            (
                tool_name,
                contract_dict,
                args,
                abox_nt,
                owl_ttl,
                shacl_ttl,
                entity_prefix,
                max_inferred_triples,
                max_timeout_ms,
                locale,
                reasoner_engine,
            ) = msg

            contract = ToolSemanticContract.from_contract_dict(tool_name, contract_dict)
            abox_g = Graph()
            if abox_nt:
                abox_g.parse(data=abox_nt, format="nt")

            cache_key = (owl_ttl, shacl_ttl)
            cached_pair = tbox_cache.get(cache_key)
            if cached_pair is not None:
                owl_g, shacl_g = cached_pair
                tbox_cache.move_to_end(cache_key)
            else:
                owl_g = Graph()
                if owl_ttl:
                    owl_g.parse(data=owl_ttl, format="turtle")
                shacl_g = Graph()
                if shacl_ttl:
                    shacl_g.parse(data=shacl_ttl, format="turtle")
                tbox_cache[cache_key] = (owl_g, shacl_g)
                while len(tbox_cache) > 8:
                    tbox_cache.popitem(last=False)

            runner = DualCoreTBoxReasoner(
                entity_prefix=entity_prefix,
                max_inferred_triples=max_inferred_triples,
                max_timeout_ms=max_timeout_ms,
                execution_mode="inline",
                locale=locale,
                reasoner_engine=reasoner_engine,
            )
            report = runner.validate_invocation(
                contract=contract,
                args=args,
                session_abox=abox_g,
                owl_tbox=owl_g,
                shacl_tbox=shacl_g,
            )
            conn.send(
                (
                    "OK",
                    {
                        "conforms": report.conforms,
                        "owl_inferred_triples": report.owl_inferred_triples,
                        "elapsed_ms": report.elapsed_ms,
                        "inconsistent_entities": report.inconsistent_entities,
                        "violations": [v.to_dict() for v in report.violations],
                    },
                )
            )
        except OntologyLimitError as exc:
            conn.send(("LIMIT_ERROR", str(exc)))
        except ValueError as exc:
            conn.send(("VALUE_ERROR", str(exc)))
        except Exception as exc:
            conn.send(("RUNTIME_ERROR", f"{type(exc).__name__}: {exc}"))


class _IsolatedReasonerWorker:
    """Manages a single pre-warmed killable `spawn` worker process for hard timeout enforcement."""

    def __init__(self, startup_timeout_s: float = 15.0) -> None:
        self._startup_timeout_s = startup_timeout_s
        self._lock = threading.Lock()
        self._proc: Any = None
        self._conn: Any = None
        atexit.register(self.close)

    def _ensure_started(self) -> None:
        if self._proc is not None and self._proc.is_alive() and self._conn is not None:
            return
        self._teardown()
        ctx = multiprocessing.get_context("spawn")
        parent_conn, child_conn = ctx.Pipe(duplex=True)
        proc = ctx.Process(target=_subprocess_worker_loop, args=(child_conn,), daemon=True)
        proc.start()
        child_conn.close()
        if not parent_conn.poll(self._startup_timeout_s):
            proc.kill()
            proc.join(timeout=2.0)
            parent_conn.close()
            raise RuntimeError("Isolated reasoner worker failed to initialize within startup budget.")
        status, _ = parent_conn.recv()
        if status != "READY":
            proc.kill()
            proc.join(timeout=2.0)
            parent_conn.close()
            raise RuntimeError(f"Unexpected worker handshake: {status!r}")
        self._proc = proc
        self._conn = parent_conn

    def _teardown(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None
        if self._proc is not None:
            try:
                if self._proc.is_alive():
                    self._proc.kill()
                self._proc.join(timeout=2.0)
            except Exception:
                pass
            self._proc = None

    def run(self, payload: tuple[Any, ...], timeout_ms: int) -> ValidationReport:
        with self._lock:
            self._ensure_started()
            assert self._conn is not None
            assert self._proc is not None
            self._conn.send(payload)
            timeout_s = max(0.01, timeout_ms / 1000.0)
            if not self._conn.poll(timeout_s):
                self._teardown()
                raise OntologyLimitError(
                    f"Isolated reasoning subprocess exceeded timeout budget ({timeout_ms}ms) and was terminated."
                )
            try:
                status, data = self._conn.recv()
            except EOFError as exc:
                self._teardown()
                raise OntologyLimitError(
                    "Isolated reasoning subprocess terminated unexpectedly during validation."
                ) from exc

            if status == "OK":
                return ValidationReport(
                    conforms=bool(data["conforms"]),
                    owl_inferred_triples=int(data["owl_inferred_triples"]),
                    elapsed_ms=float(data["elapsed_ms"]),
                    inconsistent_entities=list(data["inconsistent_entities"]),
                    violations=[
                        ViolationItem(
                            path=str(v["path"]),
                            offending_value=str(v["offending_value"]),
                            message=str(v["message"]),
                        )
                        for v in data["violations"]
                    ],
                )
            if status == "LIMIT_ERROR":
                raise OntologyLimitError(str(data))
            if status == "VALUE_ERROR":
                raise ValueError(str(data))
            raise RuntimeError(f"Isolated reasoning worker failed: {data}")

    def close(self) -> None:
        with self._lock:
            if self._conn is not None and self._proc is not None and self._proc.is_alive():
                try:
                    self._conn.send(None)
                    self._proc.join(timeout=1.0)
                except Exception:
                    pass
            self._teardown()


class DualCoreTBoxReasoner:
    """
    Executes OWL 2 RL closure + SHACL Core gating on candidate tool calls.

    Engine priority in `reasoner_engine="auto"` mode:
    1. Optional GIL-free Rust kernel (`ontology_over_mcp_rs`) when installed and both
       TBox + SHACL shapes fall within its exact-semantics subset.
    2. Pre-compiled pure-Python `CompiledTBoxIndex` + `pyshacl` when Rust is unavailable
       or SHACL uses advanced constructs (`sh:sparql`, complex property paths, etc.).
    3. Full `owlrl.DeductiveClosure` + `pyshacl` when complex OWL 2 RL axioms appear
       (`owl:propertyChainAxiom`, `owl:Restriction`, `owl:sameAs`, etc.).
    """

    def __init__(
        self,
        entity_prefix: str = DEFAULT_ENTITY_PREFIX,
        max_inferred_triples: int = MAX_INFERRED_TRIPLES,
        max_timeout_ms: int = DEFAULT_REASONING_TIMEOUT_MS,
        execution_mode: str = "thread",  # "thread" | "process" | "inline"
        locale: str = "zh",  # "zh" | "en"
        reasoner_engine: str = "auto",  # "auto" | "rust" | "python" | "owlrl"
    ) -> None:
        if execution_mode not in ("thread", "process", "inline"):
            raise ValueError(
                f"execution_mode must be 'thread', 'process', or 'inline', got {execution_mode!r}"
            )
        if locale not in ("zh", "en"):
            raise ValueError(f"locale must be 'zh' or 'en', got {locale!r}")
        if reasoner_engine not in ("auto", "rust", "python", "owlrl"):
            raise ValueError(
                f"reasoner_engine must be 'auto', 'rust', 'python', or 'owlrl', got {reasoner_engine!r}"
            )
        if reasoner_engine == "rust":
            from .rust_backend import is_rust_available

            if not is_rust_available():
                raise RuntimeError(
                    "Rust backend 'ontology_over_mcp_rs' is not installed. "
                    "Build it with: maturin develop --release --manifest-path rust/ontology-py/Cargo.toml"
                )
        self.entity_prefix = entity_prefix
        self.max_inferred_triples = max_inferred_triples
        self.max_timeout_ms = max_timeout_ms
        self.execution_mode = execution_mode
        self.locale = locale
        self.reasoner_engine = reasoner_engine
        self.terms = _TermAdapter(use_rdflib=True)
        self._worker: _IsolatedReasonerWorker | None = (
            _IsolatedReasonerWorker() if execution_mode == "process" else None
        )

    def close(self) -> None:
        if self._worker is not None:
            self._worker.close()

    def expand_closure(
        self,
        working_graph: Graph,
        owl_tbox: Graph,
        *,
        abox_triples: Any = (),
        t0: float | None = None,
    ) -> tuple[int, CompiledTBoxIndex]:
        """
        Expand OWL 2 RL closure into `working_graph` using the Rust kernel (when available
        and compatible) or pre-compiled `CompiledTBoxIndex`, automatically falling back to
        full `owlrl.DeductiveClosure` when complex OWL 2 RL constructs are present.
        """
        compiled = get_compiled_tbox_index(owl_tbox)
        if self.reasoner_engine != "owlrl" and compiled.abox_compatible(abox_triples):
            if self.reasoner_engine in ("auto", "rust"):
                from .rust_backend import (
                    get_rust_closure_kernel,
                    rdflib_triples_to_rust,
                    rust_triples_to_rdflib,
                    translate_rust_error,
                )

                rust_kernel = get_rust_closure_kernel(owl_tbox, compiled)
                if rust_kernel is not None:
                    try:
                        inferred_raw = rust_kernel.expand_closure(
                            rdflib_triples_to_rust(abox_triples),
                            self.max_inferred_triples,
                            self.max_timeout_ms,
                        )
                    except Exception as exc:
                        translated = translate_rust_error(exc)
                        if translated is not exc:
                            raise translated from exc
                        raise
                    inferred_rdflib = rust_triples_to_rdflib(inferred_raw)
                    before = len(working_graph)
                    for triple in inferred_rdflib:
                        working_graph.add(triple)
                    return len(working_graph) - before, compiled

            inferred_delta = compiled.expand_graph(
                working_graph,
                max_inferred_triples=self.max_inferred_triples,
                max_timeout_ms=self.max_timeout_ms,
                t0=t0,
            )
            return inferred_delta, compiled

        before_count = len(working_graph)
        owlrl.DeductiveClosure(owlrl.OWLRL_Semantics).expand(working_graph)
        inferred_delta = len(working_graph) - before_count
        return inferred_delta, compiled

    def _detect_inconsistencies(
        self,
        working_graph: Graph,
        owl_tbox: Graph,
        compiled: CompiledTBoxIndex | None = None,
    ) -> list[str]:
        """Detect `owl:Nothing`, explicit disjoint class collisions, and irreflexive violations."""
        idx = compiled if compiled is not None else get_compiled_tbox_index(owl_tbox)
        found: set[str] = set()

        for s in working_graph.subjects(RDF.type, OWL.Nothing):
            if isinstance(s, URIRef):
                found.add(self._compact_term(working_graph, s))

        for c1, c2 in idx.disjoint_pairs:
            inst1 = set(working_graph.subjects(RDF.type, c1))
            if not inst1:
                continue
            inst2 = set(working_graph.subjects(RDF.type, c2))
            for conflict in inst1.intersection(inst2):
                if isinstance(conflict, URIRef):
                    found.add(self._compact_term(working_graph, conflict))

        for prop in idx.irreflexive_props:
            for s, _, o in working_graph.triples((None, prop, None)):
                if s == o and isinstance(s, URIRef):
                    found.add(self._compact_term(working_graph, s))

        return sorted(found)

    def validate_invocation(
        self,
        contract: ToolSemanticContract,
        args: dict[str, Any],
        session_abox: Graph,
        owl_tbox: Graph,
        shacl_tbox: Graph,
    ) -> ValidationReport:
        if not contract.invocation_class and not contract.precondition_shape:
            return ValidationReport(conforms=True, owl_inferred_triples=0, elapsed_ms=0.0)
        if not contract.invocation_class or not contract.precondition_shape:
            raise ValueError("A precondition needs both an invocation class and a target shape.")
        shape = URIRef(contract.precondition_shape)
        if (shape, SH.targetClass, URIRef(contract.invocation_class)) not in shacl_tbox:
            raise ValueError(f"Missing sh:targetClass binding for shape {shape}")

        t0 = time.perf_counter()
        abox_list = list(session_abox)

        call_node = CALL_NS[uuid.uuid4().hex[:8]]
        inv_triples: list[tuple[Any, Any, Any]] = [
            (call_node, RDF.type, URIRef(contract.invocation_class))
        ]
        for arg_name, binding in contract.arg_bindings.items():
            if arg_name not in args or args[arg_name] is None:
                continue
            pred = URIRef(binding.predicate)
            if binding.node_kind == "iri":
                obj = self.terms.entity(args[arg_name], self.entity_prefix)
            else:
                obj = self.terms.literal(args[arg_name], binding.datatype)
            inv_triples.append((call_node, pred, obj))

        # Tier 1 Fast Path: GIL-free compiled Rust kernel (skips RDFLib graph clone & pyshacl completely!)
        if self.reasoner_engine in ("auto", "rust"):
            compiled = get_compiled_tbox_index(owl_tbox)
            if compiled.abox_compatible(abox_list) and compiled.abox_compatible(inv_triples):
                from .rust_backend import (
                    get_rust_kernel,
                    rdflib_triples_to_rust,
                    translate_rust_error,
                )

                rust_kernel = get_rust_kernel(owl_tbox, shacl_tbox, compiled)
                if rust_kernel is not None:
                    try:
                        (
                            conforms_rs,
                            inferred_rs,
                            _kernel_ms,
                            inconsistent_rs,
                            raw_violations_rs,
                        ) = rust_kernel.validate_invocation(
                            rdflib_triples_to_rust(abox_list),
                            rdflib_triples_to_rust(inv_triples),
                            contract.invocation_class,
                            contract.precondition_shape,
                            self.entity_prefix,
                            self.locale,
                            self.max_inferred_triples,
                            self.max_timeout_ms,
                        )
                    except Exception as exc:
                        translated = translate_rust_error(exc)
                        if translated is not exc:
                            raise translated from exc
                        raise

                    elapsed_rs_ms = (time.perf_counter() - t0) * 1000.0
                    if elapsed_rs_ms > self.max_timeout_ms:
                        raise OntologyLimitError(
                            f"Total reasoning and SHACL validation exceeded timeout budget "
                            f"({elapsed_rs_ms:.1f}ms > {self.max_timeout_ms}ms)."
                        )
                    return ValidationReport(
                        conforms=bool(conforms_rs),
                        owl_inferred_triples=int(inferred_rs),
                        elapsed_ms=round(elapsed_rs_ms, 2),
                        inconsistent_entities=list(inconsistent_rs),
                        violations=[
                            ViolationItem(path=p, offending_value=v, message=m)
                            for p, v, m in raw_violations_rs
                        ],
                    )

        # Tier 2 / Tier 3 Path: Pure-Python compiled TBox engine (or full owlrl) + pyshacl
        working_graph = Graph()
        for prefix, ns in owl_tbox.namespaces():
            working_graph.bind(prefix, ns)
        for triple in owl_tbox:
            working_graph.add(triple)
        for triple in abox_list:
            working_graph.add(triple)
        for triple in inv_triples:
            working_graph.add(triple)

        inferred_delta, compiled = self.expand_closure(
            working_graph,
            owl_tbox,
            abox_triples=abox_list + inv_triples,
            t0=t0,
        )

        if len(working_graph) > self.max_inferred_triples:
            raise OntologyLimitError(
                f"OWL 2 RL closure expanded to {len(working_graph)} triples, "
                f"exceeding safety cap {self.max_inferred_triples}."
            )

        elapsed_after_owl_ms = (time.perf_counter() - t0) * 1000.0
        if elapsed_after_owl_ms > self.max_timeout_ms:
            raise OntologyLimitError(
                f"OWL 2 RL closure exceeded timeout budget ({elapsed_after_owl_ms:.1f}ms > {self.max_timeout_ms}ms)."
            )

        inconsistent = self._detect_inconsistencies(working_graph, owl_tbox, compiled=compiled)

        conforms, results_graph, _ = shacl_validate(
            data_graph=working_graph,
            shacl_graph=shacl_tbox,
            inference="none",
            abort_on_first=False,
        )

        elapsed_total_ms = (time.perf_counter() - t0) * 1000.0
        if elapsed_total_ms > self.max_timeout_ms:
            raise OntologyLimitError(
                f"Total reasoning and SHACL validation exceeded timeout budget "
                f"({elapsed_total_ms:.1f}ms > {self.max_timeout_ms}ms)."
            )

        violations = (
            []
            if conforms
            else self._extract_violations(results_graph, working_graph, shacl_tbox)
        )
        return ValidationReport(
            conforms=bool(conforms and not inconsistent),
            owl_inferred_triples=inferred_delta,
            elapsed_ms=round(elapsed_total_ms, 2),
            inconsistent_entities=inconsistent,
            violations=violations,
        )

    def _validate_in_subprocess(
        self,
        contract: ToolSemanticContract,
        args: dict[str, Any],
        session_abox: Graph,
        owl_tbox: Graph,
        shacl_tbox: Graph,
    ) -> ValidationReport:
        if not contract.invocation_class and not contract.precondition_shape:
            return ValidationReport(conforms=True, owl_inferred_triples=0, elapsed_ms=0.0)
        if self._worker is None:
            self._worker = _IsolatedReasonerWorker()

        abox_nt = session_abox.serialize(format="nt")
        if isinstance(abox_nt, bytes):
            abox_nt = abox_nt.decode("utf-8")
        owl_ttl = owl_tbox.serialize(format="turtle")
        if isinstance(owl_ttl, bytes):
            owl_ttl = owl_ttl.decode("utf-8")
        shacl_ttl = shacl_tbox.serialize(format="turtle")
        if isinstance(shacl_ttl, bytes):
            shacl_ttl = shacl_ttl.decode("utf-8")

        payload = (
            contract.tool_name,
            contract.to_contract_dict(),
            args,
            abox_nt,
            owl_ttl,
            shacl_ttl,
            self.entity_prefix,
            self.max_inferred_triples,
            self.max_timeout_ms,
            self.locale,
            self.reasoner_engine,
        )
        return self._worker.run(payload, timeout_ms=self.max_timeout_ms)

    async def validate_invocation_async(
        self,
        contract: ToolSemanticContract,
        args: dict[str, Any],
        session_abox: Graph,
        owl_tbox: Graph,
        shacl_tbox: Graph,
    ) -> ValidationReport:
        """Non-blocking async validation entrypoint honoring `self.execution_mode`."""
        if not contract.invocation_class and not contract.precondition_shape:
            return ValidationReport(conforms=True, owl_inferred_triples=0, elapsed_ms=0.0)
        if self.execution_mode == "inline":
            return self.validate_invocation(contract, args, session_abox, owl_tbox, shacl_tbox)
        if self.execution_mode == "process":
            return await asyncio.to_thread(
                self._validate_in_subprocess, contract, args, session_abox, owl_tbox, shacl_tbox
            )
        return await asyncio.to_thread(
            self.validate_invocation, contract, args, session_abox, owl_tbox, shacl_tbox
        )

    def format_counterfactual_repair(
        self,
        origin_id: str,
        tool_name: str,
        args: dict[str, Any],
        report: ValidationReport,
        loaded_ontologies: list[str],
        abox_triple_count: int,
    ) -> str:
        total_issues = len(report.violations) + len(report.inconsistent_entities)
        if self.locale == "en":
            lines = [
                f"[Ontology over MCP Gate Blocked | origin: {origin_id}] Tool `{tool_name}` was not executed ({total_issues} violation(s)):",
                f"- Blocked arguments: {json.dumps(args, ensure_ascii=False)}",
                f"- Active TBox modules: {loaded_ontologies}",
                f"- Ephemeral session ABox: {abox_triple_count} triples (OWL-RL inferred +{report.owl_inferred_triples}, elapsed {report.elapsed_ms} ms)",
            ]
            if report.inconsistent_entities:
                lines.append(
                    f"- [OWL Disjoint/Consistency Conflict] Entities {report.inconsistent_entities} are inconsistent (owl:Nothing / disjoint violation)."
                )
            if report.violations:
                lines.append("- Precondition diagnostics & repair guidance (from SHACL shapes):")
                for idx, v in enumerate(report.violations, start=1):
                    lines.append(
                        f"  {idx}. {v.message} (path: {v.path} | value: {v.offending_value})"
                    )
            return "\n".join(lines)

        lines = [
            f"[本体 over MCP 门禁拦截 | 源服务端: {origin_id}] 工具 `{tool_name}` 未执行（共检出 {total_issues} 项契约违约）：",
            f"- 拦截入参: {json.dumps(args, ensure_ascii=False)}",
            f"- 已激活 TBox 模块: {loaded_ontologies}",
            f"- 会话瞬态 ABox 事实数: {abox_triple_count} 条三元组（本次 OWL-RL 演绎新增 {report.owl_inferred_triples} 条，耗时 {report.elapsed_ms} ms）",
        ]
        if report.inconsistent_entities:
            lines.append(
                f"- [OWL 互斥冲突] 实体 {report.inconsistent_entities} 归属于 owl:Nothing 或触发互斥公理冲突。"
            )
        if report.violations:
            lines.append("- 违约诊断与反事实修复指引（源自 SHACL 形状声明）:")
            for idx, v in enumerate(report.violations, start=1):
                lines.append(
                    f"  {idx}. {v.message} (校验路径: {v.path} | 当前值: {v.offending_value})"
                )
        return "\n".join(lines)

    def _extract_violations(
        self, results_graph: Graph, data_graph: Graph, shacl_graph: Graph
    ) -> list[ViolationItem]:
        missing_label = "Missing" if self.locale == "en" else "缺失 (Missing)"
        default_msg = (
            "SHACL closed-world precondition not satisfied"
            if self.locale == "en"
            else "未满足 SHACL 闭世界契约"
        )
        items: list[ViolationItem] = []
        for res_node in results_graph.subjects(RDF.type, SH.ValidationResult):
            path_node = results_graph.value(res_node, SH.resultPath)
            val_node = results_graph.value(res_node, SH.value)
            msg_node = results_graph.value(res_node, SH.resultMessage)
            items.append(
                ViolationItem(
                    path=self._format_shacl_path(results_graph, shacl_graph, path_node),
                    offending_value=(
                        self._compact_term(data_graph, val_node)
                        if val_node is not None
                        else missing_label
                    ),
                    message=str(msg_node) if msg_node is not None else default_msg,
                )
            )
        items.sort(key=lambda x: x.message)
        return items

    def _format_shacl_path(self, results_g: Graph, shacl_g: Graph, path_node: Any) -> str:
        if path_node is None:
            return "(root)"
        if isinstance(path_node, BNode):
            for candidate_g in (results_g, shacl_g):
                if (path_node, RDF.first, None) in candidate_g:
                    steps = [
                        self._compact_term(candidate_g, item)
                        for item in Collection(candidate_g, path_node)
                    ]
                    return " -> ".join(steps)
        return self._compact_term(results_g, path_node)

    def _compact_term(self, g: Graph, term: Any) -> str:
        s = str(term)
        if s.startswith(self.entity_prefix):
            return "inst:" + s[len(self.entity_prefix) :]
        if s.startswith(str(CALL_NS)):
            return "call:" + s[len(str(CALL_NS)) :]
        if isinstance(term, URIRef):
            try:
                return g.namespace_manager.normalizeUri(s)
            except Exception:
                return s
        return s
