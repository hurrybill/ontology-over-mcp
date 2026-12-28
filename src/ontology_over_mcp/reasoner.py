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
from dataclasses import dataclass, field
from typing import Any

import owlrl
from pyshacl import validate as shacl_validate
from rdflib import BNode, Graph, Namespace, OWL, RDF, URIRef
from rdflib.collection import Collection

from .contracts import ToolSemanticContract
from .lifter import DEFAULT_ENTITY_PREFIX, _TermAdapter
from .protocol import DEFAULT_REASONING_TIMEOUT_MS, MAX_INFERRED_TRIPLES, OntologyLimitError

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


def _subprocess_worker_loop(conn: Any) -> None:
    """Isolated `spawn` worker loop executing OWL-RL + SHACL so the parent can hard-kill on timeout."""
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
            ) = msg

            contract = ToolSemanticContract.from_contract_dict(tool_name, contract_dict)
            abox_g = Graph()
            if abox_nt:
                abox_g.parse(data=abox_nt, format="nt")
            owl_g = Graph()
            if owl_ttl:
                owl_g.parse(data=owl_ttl, format="turtle")
            shacl_g = Graph()
            if shacl_ttl:
                shacl_g.parse(data=shacl_ttl, format="turtle")

            runner = DualCoreTBoxReasoner(
                entity_prefix=entity_prefix,
                max_inferred_triples=max_inferred_triples,
                max_timeout_ms=max_timeout_ms,
                execution_mode="inline",
                locale=locale,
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
    """Executes OWL 2 RL closure + SHACL Core gating on candidate tool calls."""

    def __init__(
        self,
        entity_prefix: str = DEFAULT_ENTITY_PREFIX,
        max_inferred_triples: int = MAX_INFERRED_TRIPLES,
        max_timeout_ms: int = DEFAULT_REASONING_TIMEOUT_MS,
        execution_mode: str = "thread",  # "thread" | "process" | "inline"
        locale: str = "zh",  # "zh" | "en"
    ) -> None:
        if execution_mode not in ("thread", "process", "inline"):
            raise ValueError(
                f"execution_mode must be 'thread', 'process', or 'inline', got {execution_mode!r}"
            )
        if locale not in ("zh", "en"):
            raise ValueError(f"locale must be 'zh' or 'en', got {locale!r}")
        self.entity_prefix = entity_prefix
        self.max_inferred_triples = max_inferred_triples
        self.max_timeout_ms = max_timeout_ms
        self.execution_mode = execution_mode
        self.locale = locale
        self.terms = _TermAdapter(use_rdflib=True)
        self._worker: _IsolatedReasonerWorker | None = (
            _IsolatedReasonerWorker() if execution_mode == "process" else None
        )

    def close(self) -> None:
        if self._worker is not None:
            self._worker.close()

    def _detect_inconsistencies(self, working_graph: Graph, owl_tbox: Graph) -> list[str]:
        """Detect `owl:Nothing`, explicit disjoint class collisions, and irreflexive violations."""
        found: set[str] = set()

        for s in working_graph.subjects(RDF.type, OWL.Nothing):
            if isinstance(s, URIRef):
                found.add(self._compact_term(working_graph, s))

        # Check explicit owl:disjointWith pairs
        disjoint_pairs: set[tuple[Any, Any]] = set()
        for c1, _, c2 in owl_tbox.triples((None, OWL.disjointWith, None)):
            if isinstance(c1, URIRef) and isinstance(c2, URIRef):
                disjoint_pairs.add((c1, c2))

        # Check owl:AllDisjointClasses members lists
        for adc in owl_tbox.subjects(RDF.type, OWL.AllDisjointClasses):
            members_node = owl_tbox.value(adc, OWL.members)
            if members_node is not None and (members_node, RDF.first, None) in owl_tbox:
                members = [m for m in Collection(owl_tbox, members_node) if isinstance(m, URIRef)]
                for i in range(len(members)):
                    for j in range(i + 1, len(members)):
                        disjoint_pairs.add((members[i], members[j]))

        for c1, c2 in disjoint_pairs:
            inst1 = set(working_graph.subjects(RDF.type, c1))
            if not inst1:
                continue
            inst2 = set(working_graph.subjects(RDF.type, c2))
            for conflict in inst1.intersection(inst2):
                if isinstance(conflict, URIRef):
                    found.add(self._compact_term(working_graph, conflict))

        # Check owl:IrreflexiveProperty self-loops
        for prop in owl_tbox.subjects(RDF.type, OWL.IrreflexiveProperty):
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

        inconsistent = self._detect_inconsistencies(working_graph, owl_tbox)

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
