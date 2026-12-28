"""
FastMCP Middleware implementing:
1. `on_list_tools`: Dynamic `_meta` semantic contract injection for zero-intrusion proxied tools.
2. `on_read_resource`: companion `skill://` progressive TBox loading & SHA-256 verification.
3. `on_call_tool`: Origin-isolated Ephemeral Session ABox + OWL 2 RL + SHACL pre-call interception.
4. Append-only JSONL Provenance Audit Log output (safe for `stdio` JSON-RPC framing).
"""

from __future__ import annotations

import datetime as dt
import json
import pathlib
from dataclasses import dataclass, field
from typing import Any, Callable

from fastmcp.exceptions import ToolError
from fastmcp.server.middleware import Middleware, MiddlewareContext
from rdflib import Graph

from .contracts import ToolSemanticContract
from .lifter import DeclarativeJSONLifter
from .protocol import (
    CONTRACT_META_KEY,
    OntologyEntry,
    parse_skill_ontology_imports,
    verify_resource_bytes,
)
from .reasoner import DualCoreTBoxReasoner, split_owl_and_shacl_graphs


@dataclass
class EphemeralSessionState:
    """Origin- and session-scoped transient knowledge state (`(origin_id, session_id)`)."""

    origin_id: str
    session_id: str
    abox: Graph = field(default_factory=Graph)
    loaded_ontologies: dict[str, str] = field(default_factory=dict)  # uri -> verified digest
    owl_tbox: Graph = field(default_factory=Graph)
    shacl_tbox: Graph = field(default_factory=Graph)
    audit_trace: list[dict[str, Any]] = field(default_factory=list)


class OntologyOverMCPMiddleware(Middleware):
    """Deterministic `io.github.hurrybill/ontology` guardrail middleware for FastMCP & Proxies."""

    def __init__(
        self,
        origin_id: str,
        contracts: dict[str, ToolSemanticContract],
        ontology_fetcher: Callable[[str], tuple[OntologyEntry, bytes]],
        reasoner: DualCoreTBoxReasoner | None = None,
        lifter: DeclarativeJSONLifter | None = None,
        audit_log_path: str | pathlib.Path | None = None,
    ) -> None:
        super().__init__()
        self.origin_id = origin_id
        self.contracts = contracts
        self.ontology_fetcher = ontology_fetcher
        self.reasoner = reasoner or DualCoreTBoxReasoner()
        self.lifter = lifter or DeclarativeJSONLifter()
        self.audit_log_path = pathlib.Path(audit_log_path) if audit_log_path else None
        # Keyed strictly by (origin_id, session_id) per design note Section 6.2
        self.sessions: dict[tuple[str, str], EphemeralSessionState] = {}

    def get_session(self, context: MiddlewareContext) -> EphemeralSessionState:
        fastmcp_ctx = getattr(context, "fastmcp_context", None)
        sid = getattr(fastmcp_ctx, "session_id", None)
        if not sid:
            raise ToolError("A session identifier is required for ontology checks.")
        key = (self.origin_id, sid)
        if key not in self.sessions:
            self.sessions[key] = EphemeralSessionState(origin_id=self.origin_id, session_id=sid)
        return self.sessions[key]

    def _record_audit(self, session: EphemeralSessionState, record: dict[str, Any]) -> None:
        enriched = {
            "timestamp": dt.datetime.now(dt.timezone.utc).isoformat(),
            "origin": session.origin_id,
            "session_id": session.session_id,
            **record,
        }
        session.audit_trace.append(enriched)
        if self.audit_log_path is not None:
            self.audit_log_path.parent.mkdir(parents=True, exist_ok=True)
            with self.audit_log_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(enriched, ensure_ascii=False) + "\n")

    def ensure_ontology_loaded(self, session: EphemeralSessionState, uri: str) -> None:
        if uri in session.loaded_ontologies:
            return

        entry, raw_bytes = self.ontology_fetcher(uri)
        entry.validate_limits()

        verified_digest = "dynamic"
        if isinstance(entry.resources, list):
            root_manifest = next((r for r in entry.resources if r.uri == uri), None)
            if root_manifest is None:
                raise ToolError(f"[本体完整性错误] 清单中未包含入口文件 {uri}")
            verify_resource_bytes(raw_bytes, root_manifest.digest, root_manifest.size, uri=uri)
            verified_digest = root_manifest.digest

        turtle_text = raw_bytes.decode("utf-8")
        owl_part, shacl_part = split_owl_and_shacl_graphs(turtle_text)
        for prefix, ns in owl_part.namespaces():
            session.owl_tbox.bind(prefix, ns)
            session.abox.bind(prefix, ns)
        for triple in owl_part:
            session.owl_tbox.add(triple)
        for triple in shacl_part:
            session.shacl_tbox.add(triple)

        session.loaded_ontologies[uri] = verified_digest
        self._record_audit(
            session,
            {
                "event": "ontology_tbox_loaded",
                "uri": uri,
                "digest": verified_digest,
            },
        )

    async def on_list_tools(self, context: MiddlewareContext, call_next: Any) -> Any:
        """
        Zero-intrusion Proxy enrichment: attach `_meta['io.github.hurrybill.ontology/contract']`
        onto upstream legacy tools dynamically so downstream clients discover semantic contracts.
        """
        tools = await call_next(context)
        if not isinstance(tools, list):
            return tools

        for tool_obj in tools:
            t_name = getattr(tool_obj, "name", None)
            if not t_name or t_name not in self.contracts:
                continue
            contract_dict = self.contracts[t_name].to_contract_dict()
            existing_meta = getattr(tool_obj, "meta", None)
            if isinstance(existing_meta, dict):
                if CONTRACT_META_KEY not in existing_meta:
                    existing_meta[CONTRACT_META_KEY] = contract_dict
            else:
                try:
                    setattr(tool_obj, "meta", {CONTRACT_META_KEY: contract_dict})
                except Exception:
                    pass
        return tools

    async def on_read_resource(self, context: MiddlewareContext, call_next: Any) -> Any:
        uri = str(context.message.uri)
        result = await call_next(context)

        if uri.startswith("skill://") and uri.endswith("SKILL.md"):
            session = self.get_session(context)
            skill_text = self._extract_resource_text(result)
            for onto_uri in parse_skill_ontology_imports(skill_text):
                self.ensure_ontology_loaded(session, onto_uri)

        return result

    async def on_call_tool(self, context: MiddlewareContext, call_next: Any) -> Any:
        tool_name = context.message.name
        args = dict(context.message.arguments or {})
        contract = self.contracts.get(tool_name)

        if contract is None:
            return await call_next(context)

        session = self.get_session(context)
        for onto_uri in contract.required_ontologies:
            self.ensure_ontology_loaded(session, onto_uri)

        try:
            report = self.reasoner.validate_invocation(
                contract=contract,
                args=args,
                session_abox=session.abox,
                owl_tbox=session.owl_tbox,
                shacl_tbox=session.shacl_tbox,
            )
        except ValueError as exc:
            raise ToolError(f"Ontology validation failed: {exc}") from exc

        if not report.conforms:
            self._record_audit(
                session,
                {
                    "event": "tool_blocked",
                    "tool": tool_name,
                    "args": args,
                    "owl_inferred_triples": report.owl_inferred_triples,
                    "elapsed_ms": report.elapsed_ms,
                    "violations": [v.to_dict() for v in report.violations],
                },
            )
            repair_message = self.reasoner.format_counterfactual_repair(
                origin_id=self.origin_id,
                tool_name=tool_name,
                args=args,
                report=report,
                loaded_ontologies=list(session.loaded_ontologies.keys()),
                abox_triple_count=len(session.abox),
            )
            raise ToolError(repair_message)

        result = await call_next(context)

        lifted_count = 0
        failed = getattr(result, "is_error", False) or getattr(result, "isError", False)
        payload = None if failed else self.extract_tool_json(result)
        if payload is not None:
            if contract.postcondition_effect is not None:
                lifted_count += self.lifter.lift(
                    payload, contract.postcondition_effect, session.abox
                )
            if contract.custom_effect_hook is not None:
                lifted_count += contract.custom_effect_hook(payload, session.abox)

        self._record_audit(
            session,
            {
                "event": "tool_executed",
                "tool": tool_name,
                "args": args,
                "lifted_triples": lifted_count,
                "session_abox_size": len(session.abox),
                "gate_elapsed_ms": report.elapsed_ms,
            },
        )
        return result

    @staticmethod
    def _extract_resource_text(result: Any) -> str:
        if isinstance(result, str):
            return result
        contents = getattr(result, "contents", None) or (result if isinstance(result, list) else [])
        for item in contents:
            text = getattr(item, "text", None) or getattr(item, "content", None)
            if isinstance(text, str):
                return text
        return str(result)

    @staticmethod
    def extract_tool_json(result: Any) -> dict[str, Any] | None:
        if isinstance(result, dict):
            return result
        structured = getattr(result, "structured_content", None)
        if isinstance(structured, dict):
            return structured
        blocks = getattr(result, "content", None) or (result if isinstance(result, list) else [])
        for block in blocks:
            text = getattr(block, "text", None)
            if isinstance(text, str):
                try:
                    parsed = json.loads(text)
                    if isinstance(parsed, dict):
                        return parsed
                except json.JSONDecodeError:
                    continue
        return None
