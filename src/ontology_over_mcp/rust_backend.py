"""
Optional GIL-Free Rust Acceleration Bridge (`ontology_over_mcp_rs`).

Translates static OWL 2 RL TBox axioms and W3C SHACL Core shapes ONCE into an
immutable, thread-safe `CompiledRustKernel` cached in a bounded LRU.

Fail-Safe design:
- If `ontology_over_mcp_rs` is not installed, returns `None` and core falls back
  transparently to the pure-Python compiled engine + `pyshacl`.
- If a TBox or SHACL graph contains any exotic construct outside the Rust kernel's
  exact-semantics subset (e.g. `owl:propertyChainAxiom`, `owl:sameAs`, `sh:sparql`,
  `sh:alternativePath`), returns `None` and falls back transparently to `owlrl`/`pyshacl`.
"""

from __future__ import annotations

import json
import threading
from collections import OrderedDict
from typing import Any

from rdflib import BNode, Graph, Literal, Namespace, RDF, RDFS, URIRef
from rdflib.collection import Collection

from .protocol import OntologyLimitError

SH = Namespace("http://www.w3.org/ns/shacl#")

try:
    import ontology_over_mcp_rs as _rs
except ImportError:
    _rs = None

_SUPPORTED_NODESHAPE_PREDS: frozenset[URIRef] = frozenset(
    {
        RDF.type,
        SH.targetClass,
        SH.property,
        SH.message,
        SH.name,
        SH.description,
        RDFS.label,
        RDFS.comment,
    }
)

_SUPPORTED_PROPSHAPE_PREDS: frozenset[URIRef] = frozenset(
    {
        RDF.type,
        SH.path,
        SH.minCount,
        SH.maxCount,
        SH["class"],
        SH.hasValue,
        SH.minInclusive,
        SH.maxInclusive,
        SH.minExclusive,
        SH.maxExclusive,
        SH["in"],
        SH.datatype,
        SH.nodeKind,
        SH["not"],
        SH["or"],
        SH.pattern,
        SH.message,
        SH.name,
        SH.description,
        SH.order,
        SH.severity,
        RDFS.label,
        RDFS.comment,
    }
)

_NODE_KIND_MAP: dict[URIRef, str] = {
    SH.IRI: "Iri",
    SH.BlankNode: "BlankNode",
    SH.Literal: "Literal",
    SH.BlankNodeOrIRI: "BlankNodeOrIri",
    SH.BlankNodeOrLiteral: "BlankNodeOrLiteral",
    SH.IRIOrLiteral: "IriOrLiteral",
}

_RUST_KERNEL_CACHE_LOCK = threading.Lock()
_RUST_KERNEL_CACHE: OrderedDict[Any, Any] = OrderedDict()
_RUST_KERNEL_CACHE_MAX = 32


def is_rust_available() -> bool:
    """Return True if the compiled `ontology_over_mcp_rs` PyO3 extension is importable."""
    return _rs is not None


def rust_backend_info() -> dict[str, Any]:
    """Return diagnostic metadata about the optional Rust acceleration extension."""
    if _rs is None:
        return {"available": False, "version": None, "gil_released": False}
    return {
        "available": True,
        "version": str(_rs.backend_version()),
        "gil_released": True,
    }


def _term_to_rust_json(term: Any) -> dict[str, Any]:
    if isinstance(term, URIRef):
        return {"Iri": str(term)}
    if isinstance(term, BNode):
        return {"BNode": str(term)}
    if isinstance(term, Literal):
        return {
            "Literal": {
                "value": str(term),
                "datatype": str(term.datatype) if term.datatype is not None else None,
                "lang": str(term.language) if term.language is not None else None,
            }
        }
    return {"Literal": {"value": str(term), "datatype": None, "lang": None}}


def rdflib_triples_to_rust(
    triples: Any,
) -> list[tuple[str, str, str, str, str, str | None, str | None]]:
    """Encode an iterable of RDFLib `(s, p, o)` triples into compact Rust FFI tuples."""
    out: list[tuple[str, str, str, str, str, str | None, str | None]] = []
    for s, p, o in triples:
        if isinstance(s, URIRef):
            sk, sv = "u", str(s)
        elif isinstance(s, BNode):
            sk, sv = "b", str(s)
        else:
            sk, sv = "l", str(s)

        if isinstance(o, URIRef):
            ok, ov, odt, olang = "u", str(o), None, None
        elif isinstance(o, BNode):
            ok, ov, odt, olang = "b", str(o), None, None
        elif isinstance(o, Literal):
            ok = "l"
            ov = str(o)
            odt = str(o.datatype) if o.datatype is not None else None
            olang = str(o.language) if o.language is not None else None
        else:
            ok, ov, odt, olang = "l", str(o), None, None

        out.append((sk, sv, str(p), ok, ov, odt, olang))
    return out


def rust_triples_to_rdflib(
    raw: list[tuple[str, str, str, str, str, str | None, str | None]],
) -> list[tuple[Any, Any, Any]]:
    """Decode compact Rust FFI triple tuples back into RDFLib `(s, p, o)` terms."""
    out: list[tuple[Any, Any, Any]] = []
    for sk, sv, p, ok, ov, odt, olang in raw:
        s_term: Any = URIRef(sv) if sk == "u" else (BNode(sv) if sk == "b" else Literal(sv))
        if ok == "u":
            o_term: Any = URIRef(ov)
        elif ok == "b":
            o_term = BNode(ov)
        elif olang is not None:
            o_term = Literal(ov, lang=olang)
        elif odt is not None:
            o_term = Literal(ov, datatype=URIRef(odt))
        else:
            o_term = Literal(ov)
        out.append((s_term, URIRef(p), o_term))
    return out


def _compact_uri(g: Graph, term: URIRef) -> str:
    try:
        return g.namespace_manager.normalizeUri(str(term))
    except Exception:
        return str(term)


def _compile_property_shape(shacl_g: Graph, node: Any, *, allow_path: bool = True) -> tuple[bool, dict[str, Any]]:
    for _, pred, obj in shacl_g.triples((node, None, None)):
        if pred not in _SUPPORTED_PROPSHAPE_PREDS:
            return False, {}
        if pred == SH.severity and obj != SH.Violation:
            return False, {}
        if pred == RDF.type and obj not in (SH.PropertyShape, SH.NodeShape):
            return False, {}

    steps: list[str] = []
    compact_path = ""
    if allow_path:
        path_nodes = list(shacl_g.objects(node, SH.path))
        if len(path_nodes) != 1:
            return False, {}
        path_node = path_nodes[0]
        if isinstance(path_node, URIRef):
            steps = [str(path_node)]
            compact_path = _compact_uri(shacl_g, path_node)
        elif isinstance(path_node, BNode) and (path_node, RDF.first, None) in shacl_g:
            col_items = list(Collection(shacl_g, path_node))
            uri_items = [x for x in col_items if isinstance(x, URIRef)]
            if not col_items or len(uri_items) != len(col_items):
                return False, {}
            steps = [str(x) for x in uri_items]
            compact_path = " -> ".join(_compact_uri(shacl_g, x) for x in uri_items)
        else:
            return False, {}

    def _opt_int(pred: URIRef) -> tuple[bool, int | None]:
        vals = list(shacl_g.objects(node, pred))
        if not vals:
            return True, None
        if len(vals) != 1:
            return False, None
        try:
            return True, int(str(vals[0]))
        except ValueError:
            return False, None

    def _opt_float(pred: URIRef) -> tuple[bool, float | None]:
        vals = list(shacl_g.objects(node, pred))
        if not vals:
            return True, None
        if len(vals) != 1:
            return False, None
        try:
            return True, float(str(vals[0]))
        except ValueError:
            return False, None

    ok_min, min_count = _opt_int(SH.minCount)
    ok_max, max_count = _opt_int(SH.maxCount)
    ok_mini, min_inc = _opt_float(SH.minInclusive)
    ok_maxi, max_inc = _opt_float(SH.maxInclusive)
    ok_mine, min_exc = _opt_float(SH.minExclusive)
    ok_maxe, max_exc = _opt_float(SH.maxExclusive)
    if not (ok_min and ok_max and ok_mini and ok_maxi and ok_mine and ok_maxe):
        return False, {}

    cls_vals = list(shacl_g.objects(node, SH["class"]))
    if len(cls_vals) > 1 or (cls_vals and not isinstance(cls_vals[0], URIRef)):
        return False, {}
    req_class = str(cls_vals[0]) if cls_vals else None

    has_vals = list(shacl_g.objects(node, SH.hasValue))
    if len(has_vals) > 1:
        return False, {}
    has_val = _term_to_rust_json(has_vals[0]) if has_vals else None

    dt_vals = list(shacl_g.objects(node, SH.datatype))
    if len(dt_vals) > 1 or (dt_vals and not isinstance(dt_vals[0], URIRef)):
        return False, {}
    datatype = str(dt_vals[0]) if dt_vals else None

    nk_vals = list(shacl_g.objects(node, SH.nodeKind))
    if len(nk_vals) > 1:
        return False, {}
    node_kind: str | None = None
    if nk_vals:
        nk_ref = nk_vals[0]
        if not isinstance(nk_ref, URIRef) or nk_ref not in _NODE_KIND_MAP:
            return False, {}
        node_kind = _NODE_KIND_MAP[nk_ref]

    in_nodes = list(shacl_g.objects(node, SH["in"]))
    if len(in_nodes) > 1:
        return False, {}
    in_values: list[dict[str, Any]] | None = None
    if in_nodes:
        if (in_nodes[0], RDF.first, None) not in shacl_g:
            return False, {}
        in_values = [_term_to_rust_json(x) for x in Collection(shacl_g, in_nodes[0])]

    not_classes: list[str] = []
    for not_node in shacl_g.objects(node, SH["not"]):
        not_preds = list(shacl_g.triples((not_node, None, None)))
        if not not_preds:
            return False, {}
        for _, np, no in not_preds:
            if np == SH["class"] and isinstance(no, URIRef):
                not_classes.append(str(no))
            elif np in (RDF.type, RDFS.label, RDFS.comment):
                continue
            else:
                return False, {}

    pat_vals = list(shacl_g.objects(node, SH.pattern))
    if len(pat_vals) > 1:
        return False, {}
    pattern = str(pat_vals[0]) if pat_vals else None

    or_nodes = list(shacl_g.objects(node, SH["or"]))
    if len(or_nodes) > 1:
        return False, {}
    or_branches: list[dict[str, Any]] | None = None
    if or_nodes:
        if (or_nodes[0], RDF.first, None) not in shacl_g:
            return False, {}
        or_branches = []
        for branch_node in Collection(shacl_g, or_nodes[0]):
            b_ok, b_spec = _compile_property_shape(shacl_g, branch_node, allow_path=False)
            if not b_ok:
                return False, {}
            or_branches.append(b_spec)

    msg_vals = list(shacl_g.objects(node, SH.message))
    message = str(msg_vals[0]) if msg_vals else None

    return True, {
        "path": steps,
        "compact_path": compact_path,
        "min_count": min_count,
        "max_count": max_count,
        "required_class": req_class,
        "has_value": has_val,
        "min_inclusive": min_inc,
        "max_inclusive": max_inc,
        "min_exclusive": min_exc,
        "max_exclusive": max_exc,
        "in_values": in_values,
        "datatype": datatype,
        "node_kind": node_kind,
        "not_classes": not_classes,
        "pattern": pattern,
        "or_branches": or_branches,
        "message": message,
    }


def compile_shacl_for_rust(shacl_tbox: Graph) -> tuple[bool, list[dict[str, Any]]]:
    """
    Compile W3C SHACL Core NodeShapes into serializable specs for `ontology-core`.
    Returns `(False, [])` if any unsupported SHACL feature is present so caller falls back to `pyshacl`.
    """
    shape_nodes: set[Any] = set(shacl_tbox.subjects(RDF.type, SH.NodeShape))
    shape_nodes.update(shacl_tbox.subjects(SH.targetClass, None))

    # Reject any non-targetClass target declarations (targetNode, targetSubjectsOf, targetObjectsOf)
    for unsupported_target in (SH.targetNode, SH.targetSubjectsOf, SH.targetObjectsOf, SH.target):
        if any(True for _ in shacl_tbox.triples((None, unsupported_target, None))):
            return False, []

    compiled: list[dict[str, Any]] = []
    for s_node in sorted(shape_nodes, key=str):
        if not isinstance(s_node, URIRef):
            return False, []
        for _, pred, _ in shacl_tbox.triples((s_node, None, None)):
            if pred not in _SUPPORTED_NODESHAPE_PREDS:
                return False, []
        target_classes = [
            str(tc) for tc in shacl_tbox.objects(s_node, SH.targetClass) if isinstance(tc, URIRef)
        ]
        props: list[dict[str, Any]] = []
        for prop_node in shacl_tbox.objects(s_node, SH.property):
            ok, prop_spec = _compile_property_shape(shacl_tbox, prop_node, allow_path=True)
            if not ok:
                return False, []
            props.append(prop_spec)
        compiled.append(
            {
                "shape_iri": str(s_node),
                "target_classes": target_classes,
                "properties": props,
            }
        )
    return True, compiled


def serialize_tbox_for_rust(owl_tbox: Graph, compiled_index: Any) -> dict[str, Any]:
    """Serialize `CompiledTBoxIndex` + `owl_tbox` edges into `ontology_core::TBoxSpec` JSON dict."""
    sub_class_edges: list[list[str]] = []
    for c, sups in compiled_index.superclasses.items():
        for sup in sups:
            sub_class_edges.append([str(c), str(sup)])

    sub_prop_edges: list[list[str]] = []
    for p, sups in compiled_index.superproperties.items():
        for sup in sups:
            sub_prop_edges.append([str(p), str(sup)])

    inv_pairs: list[list[str]] = []
    seen_inv: set[tuple[str, str]] = set()
    for p, invs in compiled_index.inverses.items():
        for inv in invs:
            pair = (min(str(p), str(inv)), max(str(p), str(inv)))
            if pair not in seen_inv:
                seen_inv.add(pair)
                inv_pairs.append([pair[0], pair[1]])

    domains: list[list[str]] = []
    for p, clss in compiled_index.domains.items():
        for c in clss:
            domains.append([str(p), str(c)])

    ranges: list[list[str]] = []
    for p, clss in compiled_index.ranges.items():
        for c in clss:
            ranges.append([str(p), str(c)])

    disjoint_pairs = [[str(c1), str(c2)] for c1, c2 in compiled_index.disjoint_pairs]
    namespaces = [[str(pfx), str(uri)] for pfx, uri in owl_tbox.namespaces() if str(pfx)]

    return {
        "tbox_triple_count": len(owl_tbox),
        "sub_class_edges": sub_class_edges,
        "sub_property_edges": sub_prop_edges,
        "inverse_pairs": inv_pairs,
        "symmetric_props": [str(p) for p in compiled_index.symmetric_props],
        "transitive_props": [str(p) for p in compiled_index.transitive_props],
        "domains": domains,
        "ranges": ranges,
        "disjoint_pairs": disjoint_pairs,
        "irreflexive_props": [str(p) for p in compiled_index.irreflexive_props],
        "namespaces": namespaces,
    }


def get_rust_kernel(
    owl_tbox: Graph,
    shacl_tbox: Graph,
    compiled_index: Any,
) -> Any | None:
    """
    Return a cached `CompiledRustKernel` when the Rust extension is available and BOTH
    OWL TBox and SHACL shapes fall within its exact-semantics subset; otherwise return `None`.
    """
    if _rs is None or not compiled_index.can_use_fast_engine:
        return None

    use_cache = len(owl_tbox) <= 2000 and len(shacl_tbox) <= 4000
    cache_key: Any = None
    if use_cache:
        cache_key = (frozenset(owl_tbox), frozenset(shacl_tbox))
        with _RUST_KERNEL_CACHE_LOCK:
            if cache_key in _RUST_KERNEL_CACHE:
                cached = _RUST_KERNEL_CACHE[cache_key]
                _RUST_KERNEL_CACHE.move_to_end(cache_key)
                return cached

    shacl_ok, shapes_payload = compile_shacl_for_rust(shacl_tbox)
    if not shacl_ok:
        kernel: Any = None
    else:
        tbox_payload = serialize_tbox_for_rust(owl_tbox, compiled_index)
        try:
            kernel = _rs.CompiledRustKernel(
                json.dumps(tbox_payload),
                json.dumps(shapes_payload),
            )
        except Exception:
            kernel = None

    if use_cache:
        with _RUST_KERNEL_CACHE_LOCK:
            _RUST_KERNEL_CACHE[cache_key] = kernel
            _RUST_KERNEL_CACHE.move_to_end(cache_key)
            while len(_RUST_KERNEL_CACHE) > _RUST_KERNEL_CACHE_MAX:
                _RUST_KERNEL_CACHE.popitem(last=False)
    return kernel


def get_rust_closure_kernel(owl_tbox: Graph, compiled_index: Any) -> Any | None:
    """Return a cached `CompiledRustKernel` (with empty shapes) purely for OWL 2 RL closure."""
    if _rs is None or not compiled_index.can_use_fast_engine:
        return None
    empty_shacl = Graph()
    return get_rust_kernel(owl_tbox, empty_shacl, compiled_index)


def translate_rust_error(exc: Exception) -> Exception:
    """Translate `ontology_over_mcp_rs.RustLimitError` into `OntologyLimitError`."""
    if _rs is not None and isinstance(exc, _rs.RustLimitError):
        return OntologyLimitError(str(exc))
    return exc
