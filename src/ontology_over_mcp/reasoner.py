"""
Dual-Core TBox Reasoner:
1. Splits incoming Turtle TBox into an OWL 2 RL axiom graph and an untouched
   pristine W3C SHACL shapes graph (via BFS blank-node isolation).
2. Evaluates OWL 2 RL deductive closure + owl:Nothing consistency check
   + W3C SHACL closed-world validation over an Ephemeral Session ABox.
3. Formats validation messages for tool execution errors.
"""

from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

import owlrl
from pyshacl import validate as shacl_validate
from rdflib import BNode, Graph, Namespace, OWL, RDF, URIRef
from rdflib.collection import Collection

from .contracts import ToolSemanticContract
from .lifter import DEFAULT_ENTITY_PREFIX, _TermAdapter
from .protocol import MAX_INFERRED_TRIPLES, MAX_REASONING_TIMEOUT_MS, OntologyLimitError

SH = Namespace("http://www.w3.org/ns/shacl#")
CALL_NS = Namespace("urn:mcp:session:invocation:")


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


class DualCoreTBoxReasoner:
    """Executes OWL 2 RL closure + SHACL Core gating on candidate tool calls."""

    def __init__(
        self,
        entity_prefix: str = DEFAULT_ENTITY_PREFIX,
        max_inferred_triples: int = MAX_INFERRED_TRIPLES,
        max_timeout_ms: int = MAX_REASONING_TIMEOUT_MS,
    ) -> None:
        self.entity_prefix = entity_prefix
        self.max_inferred_triples = max_inferred_triples
        self.max_timeout_ms = max_timeout_ms
        self.terms = _TermAdapter(use_rdflib=True)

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
        working_graph = Graph()
        for prefix, ns in owl_tbox.namespaces():
            working_graph.bind(prefix, ns)
        for triple in owl_tbox:
            working_graph.add(triple)
        for triple in session_abox:
            working_graph.add(triple)

        call_node = CALL_NS[uuid.uuid4().hex[:8]]
        working_graph.add((call_node, RDF.type, URIRef(contract.invocation_class)))

        for arg_name, binding in contract.arg_bindings.items():
            if arg_name not in args or args[arg_name] is None:
                continue
            pred = URIRef(binding.predicate)
            if binding.node_kind == "iri":
                obj = self.terms.entity(args[arg_name], self.entity_prefix)
            else:
                obj = self.terms.literal(args[arg_name], binding.datatype)
            working_graph.add((call_node, pred, obj))

        before_count = len(working_graph)
        owlrl.DeductiveClosure(owlrl.OWLRL_Semantics).expand(working_graph)
        inferred_delta = len(working_graph) - before_count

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

        inconsistent = [
            self._compact_term(working_graph, s)
            for s in working_graph.subjects(RDF.type, OWL.Nothing)
            if isinstance(s, URIRef)
        ]

        conforms, results_graph, _ = shacl_validate(
            data_graph=working_graph,
            shacl_graph=shacl_tbox,
            inference="none",
            abort_on_first=False,
        )

        elapsed_total_ms = (time.perf_counter() - t0) * 1000.0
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
        lines = [
            f"[本体 over MCP 门禁拦截 | 源服务端: {origin_id}] 工具 `{tool_name}` 未执行（共检出 {total_issues} 项契约违约）：",
            f"- 拦截入参: {json.dumps(args, ensure_ascii=False)}",
            f"- 已激活 TBox 模块: {loaded_ontologies}",
            f"- 会话瞬态 ABox 事实数: {abox_triple_count} 条三元组（本次 OWL-RL 演绎新增 {report.owl_inferred_triples} 条，耗时 {report.elapsed_ms} ms）",
        ]
        if report.inconsistent_entities:
            lines.append(
                f"- [OWL 互斥冲突] 实体 {report.inconsistent_entities} 归属于 owl:Nothing。"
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
                        else "缺失 (Missing)"
                    ),
                    message=str(msg_node) if msg_node is not None else "未满足 SHACL 闭世界契约",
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
