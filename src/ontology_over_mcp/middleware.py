"""
FastMCP Middleware implementing:
1. `on_list_tools`: Dynamic `_meta` semantic contract injection for zero-intrusion proxied tools.
2. `on_read_resource`: Companion `skill://` progressive TBox loading & SHA-256 verification.
3. `on_call_tool`: Origin- & principal-isolated Ephemeral/Stateless Workflow ABox
   + per-fact TTL pruning + non-blocking OWL 2 RL + SHACL pre-call interception
   + declarative lifting & retraction.
4. Non-blocking, redactable append-only JSONL Provenance Audit Log output
   (safe for `stdio` JSON-RPC framing).
"""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import json
import logging
import pathlib
import time
from typing import Any, Callable

from fastmcp.exceptions import ToolError
from fastmcp.server.middleware import Middleware, MiddlewareContext
from rdflib import Graph

from .contracts import ToolSemanticContract
from .lifter import DeclarativeJSONLifter
from .protocol import (
    CONTRACT_META_KEY,
    OntologyEntry,
    OntologyIntegrityError,
    OntologyLimitError,
    RECEIPT_HEADER,
    RECEIPT_META_KEY,
    WORKFLOW_ID_HEADER,
    WORKFLOW_ID_META_KEY,
    parse_skill_ontology_imports,
    verify_resource_bytes,
)
from .reasoner import DualCoreTBoxReasoner, split_owl_and_shacl_graphs
from .store import (
    DEFAULT_MAX_AUDIT_ENTRIES,
    DEFAULT_MAX_SESSIONS,
    DEFAULT_SESSION_TTL_SECONDS,
    EphemeralSessionState,
    InMemoryWorkflowStore,
    WorkflowKey,
    WorkflowReceiptCodec,
    WorkflowStateStore,
)

logger = logging.getLogger(__name__)

DEFAULT_AUDIT_REDACT_PATTERNS: frozenset[str] = frozenset(
    {
        "password",
        "passwd",
        "secret",
        "token",
        "api_key",
        "apikey",
        "authorization",
        "credential",
        "private_key",
        "cookie",
        "ssn",
    }
)


def sanitize_audit_data(
    value: Any,
    redact_patterns: frozenset[str] = DEFAULT_AUDIT_REDACT_PATTERNS,
) -> Any:
    """Recursively redact sensitive keys from dictionaries/lists prior to logging or error reflection."""
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            key_lower = str(k).lower()
            if any(pat in key_lower for pat in redact_patterns):
                out[str(k)] = "[REDACTED]"
            else:
                out[str(k)] = sanitize_audit_data(v, redact_patterns)
        return out
    if isinstance(value, list):
        return [sanitize_audit_data(item, redact_patterns) for item in value]
    if isinstance(value, tuple):
        return [sanitize_audit_data(item, redact_patterns) for item in value]
    return value


def _extract_request_meta(fastmcp_ctx: Any) -> dict[str, Any]:
    rc = getattr(fastmcp_ctx, "request_context", None)
    meta = getattr(rc, "meta", None)
    if meta is None:
        return {}
    if isinstance(meta, dict):
        return meta
    if hasattr(meta, "model_dump"):
        dumped = meta.model_dump(by_alias=True, exclude_none=True)
        if isinstance(dumped, dict):
            return dumped
    return {}


def _extract_http_headers_safe() -> dict[str, str]:
    try:
        from fastmcp.server.dependencies import get_http_headers

        raw = get_http_headers(include={WORKFLOW_ID_HEADER, RECEIPT_HEADER})
        if isinstance(raw, dict):
            return {str(k).lower(): str(v) for k, v in raw.items()}
    except Exception:
        pass
    return {}


def _extract_principal_safe(fastmcp_ctx: Any) -> str:
    try:
        from fastmcp.server.dependencies import get_access_token

        token = get_access_token()
        if token is not None:
            claims = getattr(token, "claims", None)
            if isinstance(claims, dict) and claims.get("sub"):
                return str(claims["sub"])
            cid = getattr(token, "client_id", None)
            if cid:
                return str(cid)
    except Exception:
        pass
    ctx_client_id = getattr(fastmcp_ctx, "client_id", None)
    if ctx_client_id:
        return str(ctx_client_id)
    return "anonymous"


class OntologyOverMCPMiddleware(Middleware):
    """Deterministic `io.github.hurrybill/ontology` guardrail middleware for FastMCP & Proxies."""

    def __init__(
        self,
        origin_id: str,
        contracts: dict[str, ToolSemanticContract],
        ontology_fetcher: Callable[[str], tuple[OntologyEntry, bytes | dict[str, bytes]]],
        reasoner: DualCoreTBoxReasoner | None = None,
        lifter: DeclarativeJSONLifter | None = None,
        audit_log_path: str | pathlib.Path | None = None,
        store: WorkflowStateStore | None = None,
        session_ttl_seconds: float | None = DEFAULT_SESSION_TTL_SECONDS,
        max_sessions: int = DEFAULT_MAX_SESSIONS,
        max_audit_entries: int = DEFAULT_MAX_AUDIT_ENTRIES,
        default_fact_ttl_seconds: float | None = None,
        receipt_codec: WorkflowReceiptCodec | None = None,
        require_signed_receipt: bool = False,
        principal_resolver: Callable[[MiddlewareContext], str] | None = None,
        audit_redact_keys: set[str] | frozenset[str] | None = None,
        audit_include_args: bool = True,
        audit_hash_session_id: bool = False,
        extensions: list[Any] | None = None,
    ) -> None:
        super().__init__()
        if default_fact_ttl_seconds is not None and default_fact_ttl_seconds <= 0:
            raise ValueError("default_fact_ttl_seconds must be > 0 or None.")
        if require_signed_receipt and receipt_codec is None:
            raise ValueError("require_signed_receipt=True requires a WorkflowReceiptCodec instance.")
        self.origin_id = origin_id
        self.contracts = contracts
        self.ontology_fetcher = ontology_fetcher
        self.reasoner = reasoner or DualCoreTBoxReasoner()
        self.lifter = lifter or DeclarativeJSONLifter()
        self.audit_log_path = pathlib.Path(audit_log_path) if audit_log_path else None
        self.store: WorkflowStateStore = store or InMemoryWorkflowStore(
            session_ttl_seconds=session_ttl_seconds,
            max_sessions=max_sessions,
            max_audit_entries=max_audit_entries,
        )
        self.default_fact_ttl_seconds = default_fact_ttl_seconds
        self.receipt_codec = receipt_codec
        self.require_signed_receipt = require_signed_receipt
        self.principal_resolver = principal_resolver
        self.audit_redact_patterns: frozenset[str] = (
            frozenset(k.lower() for k in audit_redact_keys)
            if audit_redact_keys is not None
            else DEFAULT_AUDIT_REDACT_PATTERNS
        )
        self.audit_include_args = audit_include_args
        self.audit_hash_session_id = audit_hash_session_id
        self._audit_file_lock = asyncio.Lock()
        # Cache of parsed (owl_graph, shacl_graph) keyed by (uri, verified_digest)
        self._parsed_tbox_cache: dict[tuple[str, str], tuple[Graph, Graph]] = {}
        self.extensions: list[Any] = list(extensions or [])

    def register_extension(self, extension: Any) -> None:
        """Attach an `OntologyExtension` instance to participate in optional gate enrichment."""
        if any(getattr(e, "name", None) == getattr(extension, "name", None) for e in self.extensions):
            raise ValueError(f"Extension {getattr(extension, 'name', extension)!r} is already registered.")
        self.extensions.append(extension)

    @property
    def sessions(self) -> dict[tuple[str, str], EphemeralSessionState]:
        """Backward-compatible inspection view keyed by `(origin_id, session_id)`."""
        return self.store.snapshot_legacy_sessions()

    def resolve_workflow_key_from_fastmcp_ctx(
        self,
        fastmcp_ctx: Any,
        context: MiddlewareContext | None = None,
    ) -> WorkflowKey:
        """Resolve `(origin_id, principal_id, workflow_id)` directly from a FastMCP `Context`."""
        principal = (
            self.principal_resolver(context)
            if (self.principal_resolver is not None and context is not None)
            else _extract_principal_safe(fastmcp_ctx)
        )
        req_meta = _extract_request_meta(fastmcp_ctx)
        headers = _extract_http_headers_safe()

        # 1. Signed stateless receipt (cryptographically binds origin + principal + workflow_id)
        receipt_token = req_meta.get(RECEIPT_META_KEY) or headers.get(RECEIPT_HEADER)
        if receipt_token:
            if self.receipt_codec is None:
                raise ToolError("Server received a workflow receipt, but no receipt_codec is configured.")
            try:
                claims = self.receipt_codec.verify(
                    str(receipt_token),
                    expected_origin_id=self.origin_id,
                    expected_principal_id=principal,
                )
            except ValueError as exc:
                raise ToolError(f"Invalid workflow receipt: {exc}") from exc
            return (self.origin_id, principal, str(claims["workflow_id"]))

        if self.require_signed_receipt:
            raise ToolError("A signed workflow receipt is required for ontology-guarded requests.")

        # 2. Explicit stateless workflow ID via request _meta or HTTP header
        explicit_wf = req_meta.get(WORKFLOW_ID_META_KEY) or headers.get(WORKFLOW_ID_HEADER)
        if explicit_wf is not None and str(explicit_wf).strip():
            return (self.origin_id, principal, str(explicit_wf).strip())

        # 3. Fallback to FastMCP session identifier
        sid = getattr(fastmcp_ctx, "session_id", None)
        if not sid:
            raise ToolError("A session or workflow identifier is required for ontology checks.")
        return (self.origin_id, principal, str(sid))

    def resolve_workflow_key(self, context: MiddlewareContext) -> WorkflowKey:
        """
        Resolve `(origin_id, principal_id, workflow_id)` across:
        1. HMAC-signed stateless workflow receipts (`_meta` or HTTP header)
        2. Explicit stateless workflow IDs (`_meta['io.github.hurrybill.ontology/workflowId']`
           or `X-Ontology-Workflow-Id` HTTP header)
        3. Legacy FastMCP connection `session_id`
        """
        fastmcp_ctx = getattr(context, "fastmcp_context", None)
        return self.resolve_workflow_key_from_fastmcp_ctx(fastmcp_ctx, context=context)

    def get_session(self, context: MiddlewareContext) -> EphemeralSessionState:
        """Synchronous helper retained for compatibility with InMemoryWorkflowStore callers."""
        key = self.resolve_workflow_key(context)
        if isinstance(self.store, InMemoryWorkflowStore):
            return self.store.get_or_create_sync(key)
        raise RuntimeError("Use `await middleware.get_session_async(context)` with async workflow stores.")

    async def get_session_async(self, context: MiddlewareContext) -> EphemeralSessionState:
        key = self.resolve_workflow_key(context)
        return await self.store.get_or_create(key)

    def _format_audit_session_id(self, session_id: str) -> str:
        if not self.audit_hash_session_id:
            return session_id
        digest = hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:16]
        return f"sha256:{digest}"

    def _prepare_audit_record(
        self, session: EphemeralSessionState, record: dict[str, Any]
    ) -> dict[str, Any]:
        sanitized = sanitize_audit_data(record, self.audit_redact_patterns)
        if not self.audit_include_args and "args" in sanitized:
            raw_args = record.get("args")
            sanitized["args"] = (
                {"_redacted_keys": sorted(raw_args.keys())} if isinstance(raw_args, dict) else "[REDACTED]"
            )
        return {
            "timestamp": dt.datetime.now(dt.timezone.utc).isoformat(),
            "origin": session.origin_id,
            "principal": session.principal_id,
            "session_id": self._format_audit_session_id(session.session_id),
            **sanitized,
        }

    def _append_audit_line_sync(self, line: str) -> None:
        assert self.audit_log_path is not None
        self.audit_log_path.parent.mkdir(parents=True, exist_ok=True)
        with self.audit_log_path.open("a", encoding="utf-8") as fh:
            fh.write(line)

    async def _record_audit_async(self, session: EphemeralSessionState, record: dict[str, Any]) -> None:
        enriched = self._prepare_audit_record(session, record)
        session.append_audit(enriched, max_entries=self.store.max_audit_entries)
        if self.audit_log_path is not None:
            line = json.dumps(enriched, ensure_ascii=False) + "\n"
            async with self._audit_file_lock:
                await asyncio.to_thread(self._append_audit_line_sync, line)

    def _record_audit(self, session: EphemeralSessionState, record: dict[str, Any]) -> None:
        """Synchronous audit recording helper for direct/sync callers."""
        enriched = self._prepare_audit_record(session, record)
        session.append_audit(enriched, max_entries=self.store.max_audit_entries)
        if self.audit_log_path is not None:
            self._append_audit_line_sync(json.dumps(enriched, ensure_ascii=False) + "\n")

    def _load_and_parse_ontology_bundle(self, uri: str) -> tuple[str, Graph, Graph]:
        entry, raw_payload = self.ontology_fetcher(uri)
        entry.validate_limits()

        file_map: dict[str, bytes] = (
            {uri: raw_payload} if isinstance(raw_payload, bytes) else dict(raw_payload)
        )

        verified_digest = "dynamic"
        turtle_documents: list[str] = []

        if isinstance(entry.resources, list):
            root_manifest = next((r for r in entry.resources if r.uri == uri), None)
            if root_manifest is None:
                raise OntologyIntegrityError(f"Manifest for {uri} does not include root entry URI.")

            digest_parts: list[str] = []
            for res_item in entry.resources:
                raw_bytes = file_map.get(res_item.uri)
                if raw_bytes is None:
                    raise OntologyIntegrityError(
                        f"Missing content bytes for ontology package member {res_item.uri}."
                    )
                verify_resource_bytes(raw_bytes, res_item.digest, res_item.size, uri=res_item.uri)
                digest_parts.append(f"{res_item.uri}={res_item.digest}")
                if res_item.mime_type == "text/turtle" or res_item.uri.endswith(".ttl"):
                    turtle_documents.append(raw_bytes.decode("utf-8"))

            verified_digest = (
                root_manifest.digest
                if len(entry.resources) == 1
                else f"sha256:{hashlib.sha256(';'.join(sorted(digest_parts)).encode('utf-8')).hexdigest()}"
            )
        else:
            root_bytes = file_map.get(uri)
            if root_bytes is None:
                raise OntologyIntegrityError(f"Missing content bytes for dynamic ontology {uri}.")
            turtle_documents.append(root_bytes.decode("utf-8"))

        cache_key = (uri, verified_digest)
        cached = self._parsed_tbox_cache.get(cache_key)
        if cached is not None and verified_digest != "dynamic":
            return verified_digest, cached[0], cached[1]

        combined_owl = Graph()
        combined_shacl = Graph()
        for ttl_text in turtle_documents:
            owl_part, shacl_part = split_owl_and_shacl_graphs(ttl_text)
            for prefix, ns in owl_part.namespaces():
                combined_owl.bind(prefix, ns)
            for prefix, ns in shacl_part.namespaces():
                combined_shacl.bind(prefix, ns)
            for triple in owl_part:
                combined_owl.add(triple)
            for triple in shacl_part:
                combined_shacl.add(triple)

        if verified_digest != "dynamic":
            self._parsed_tbox_cache[cache_key] = (combined_owl, combined_shacl)

        return verified_digest, combined_owl, combined_shacl

    def ensure_ontology_loaded(self, session: EphemeralSessionState, uri: str) -> bool:
        """
        Verify and merge an ontology bundle into `session.owl_tbox` / `session.shacl_tbox`.

        Returns `True` if this was a newly recorded load (should emit audit event),
        or `False` if already loaded or merely re-hydrated from persistent storage.
        """
        if uri in session.hydrated_ontologies:
            return False

        already_recorded = uri in session.loaded_ontologies
        verified_digest, owl_part, shacl_part = self._load_and_parse_ontology_bundle(uri)

        for prefix, ns in owl_part.namespaces():
            session.owl_tbox.bind(prefix, ns)
            session.abox.bind(prefix, ns)
        for prefix, ns in shacl_part.namespaces():
            session.shacl_tbox.bind(prefix, ns)
        for triple in owl_part:
            session.owl_tbox.add(triple)
        for triple in shacl_part:
            session.shacl_tbox.add(triple)

        session.loaded_ontologies[uri] = verified_digest
        session.hydrated_ontologies.add(uri)
        return not already_recorded

    async def ensure_ontology_loaded_async(self, session: EphemeralSessionState, uri: str) -> None:
        newly_loaded = await asyncio.to_thread(self.ensure_ontology_loaded, session, uri)
        if newly_loaded:
            await self._record_audit_async(
                session,
                {
                    "event": "ontology_tbox_loaded",
                    "uri": uri,
                    "digest": session.loaded_ontologies[uri],
                },
            )

    async def _ensure_ontology_loaded_async(self, session: EphemeralSessionState, uri: str) -> None:
        await self.ensure_ontology_loaded_async(session, uri)

    async def build_gate_abox_async(
        self,
        session: EphemeralSessionState,
        tool_name: str,
        args: dict[str, Any],
        contract: ToolSemanticContract,
    ) -> Graph:
        """
        Return the ABox graph for precondition evaluation: `session.abox` plus any
        ephemeral triples contributed by attached extensions (never mutating `session.abox`).
        """
        if not self.extensions:
            return session.abox

        supplemental: list[tuple[Any, Any, Any]] = []
        for ext in self.extensions:
            contributed = await ext.contribute_gate_triples(
                session=session,
                tool_name=tool_name,
                args=args,
                contract=contract,
            )
            if contributed:
                supplemental.extend(contributed)

        if not supplemental:
            return session.abox

        gate_graph = Graph()
        for prefix, ns in session.abox.namespaces():
            gate_graph.bind(prefix, ns)
        for triple in session.abox:
            gate_graph.add(triple)
        for triple in supplemental:
            gate_graph.add(triple)
        return gate_graph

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
                    tool_obj.meta = {CONTRACT_META_KEY: contract_dict}
                except Exception as exc:
                    logger.warning(
                        "Failed to attach ontology contract metadata to tool %r: %s",
                        t_name,
                        exc,
                    )
        return tools

    async def on_read_resource(self, context: MiddlewareContext, call_next: Any) -> Any:
        uri = str(context.message.uri)
        result = await call_next(context)

        if uri.startswith("skill://") and uri.endswith("SKILL.md"):
            wf_key = self.resolve_workflow_key(context)
            async with self.store.session_lock(wf_key):
                session = await self.store.get_or_create(wf_key)
                skill_text = self._extract_resource_text(result)
                for onto_uri in parse_skill_ontology_imports(skill_text):
                    await self.ensure_ontology_loaded_async(session, onto_uri)
                await self.store.save(wf_key, session)

        return result

    async def on_call_tool(self, context: MiddlewareContext, call_next: Any) -> Any:
        tool_name = context.message.name
        args = dict(context.message.arguments or {})
        contract = self.contracts.get(tool_name)

        if contract is None:
            return await call_next(context)

        wf_key = self.resolve_workflow_key(context)
        async with self.store.session_lock(wf_key):
            session = await self.store.get_or_create(wf_key)
            expired_facts = session.prune_expired_facts()
            if expired_facts > 0:
                await self._record_audit_async(
                    session,
                    {
                        "event": "facts_expired",
                        "expired_triples": expired_facts,
                        "session_abox_size": len(session.abox),
                    },
                )

            try:
                for onto_uri in contract.required_ontologies:
                    await self.ensure_ontology_loaded_async(session, onto_uri)
            except OntologyIntegrityError as exc:
                await self._record_audit_async(
                    session,
                    {
                        "event": "ontology_integrity_error",
                        "tool": tool_name,
                        "error": str(exc),
                    },
                )
                await self.store.save(wf_key, session)
                raise ToolError(f"Ontology integrity verification failed: {exc}") from exc
            except OntologyLimitError as exc:
                await self._record_audit_async(
                    session,
                    {
                        "event": "tool_limit_exceeded",
                        "tool": tool_name,
                        "args": args,
                        "error": str(exc),
                    },
                )
                await self.store.save(wf_key, session)
                raise ToolError(f"Ontology limit exceeded: {exc}") from exc

            try:
                gate_abox = await self.build_gate_abox_async(
                    session=session,
                    tool_name=tool_name,
                    args=args,
                    contract=contract,
                )
                report = await self.reasoner.validate_invocation_async(
                    contract=contract,
                    args=args,
                    session_abox=gate_abox,
                    owl_tbox=session.owl_tbox,
                    shacl_tbox=session.shacl_tbox,
                )
            except OntologyLimitError as exc:
                await self._record_audit_async(
                    session,
                    {
                        "event": "tool_limit_exceeded",
                        "tool": tool_name,
                        "args": args,
                        "error": str(exc),
                    },
                )
                await self.store.save(wf_key, session)
                raise ToolError(f"Ontology reasoning limit exceeded: {exc}") from exc
            except ValueError as exc:
                await self._record_audit_async(
                    session,
                    {
                        "event": "tool_validation_error",
                        "tool": tool_name,
                        "args": args,
                        "error": str(exc),
                    },
                )
                await self.store.save(wf_key, session)
                raise ToolError(f"Ontology validation failed: {exc}") from exc

            if not report.conforms:
                await self._record_audit_async(
                    session,
                    {
                        "event": "tool_blocked",
                        "tool": tool_name,
                        "args": args,
                        "owl_inferred_triples": report.owl_inferred_triples,
                        "elapsed_ms": report.elapsed_ms,
                        "inconsistent_entities": report.inconsistent_entities,
                        "violations": [v.to_dict() for v in report.violations],
                    },
                )
                await self.store.save(wf_key, session)
                safe_args = sanitize_audit_data(args, self.audit_redact_patterns)
                repair_message = self.reasoner.format_counterfactual_repair(
                    origin_id=self.origin_id,
                    tool_name=tool_name,
                    args=safe_args if isinstance(safe_args, dict) else args,
                    report=report,
                    loaded_ontologies=list(session.loaded_ontologies.keys()),
                    abox_triple_count=len(session.abox),
                )
                raise ToolError(repair_message)

            result = await call_next(context)

            lifted_count = 0
            retracted_count = 0
            failed = getattr(result, "is_error", False) or getattr(result, "isError", False)
            payload = None if failed else self.extract_tool_json(result)

            if not failed:
                eff = contract.postcondition_effect
                if eff is not None and (payload is not None or eff.retractions):
                    ttl = (
                        eff.fact_ttl_seconds
                        if eff.fact_ttl_seconds is not None
                        else self.default_fact_ttl_seconds
                    )
                    expires_at = (time.time() + ttl) if ttl is not None else None
                    try:
                        effect_res = self.lifter.apply_effect(
                            payload=payload or {},
                            spec=eff,
                            target_graph=session.abox,
                            args=args,
                            fact_expiries=session.fact_expiries,
                            expires_at=expires_at,
                        )
                        lifted_count += effect_res.added
                        retracted_count += effect_res.retracted
                    except ValueError as exc:
                        await self._record_audit_async(
                            session,
                            {
                                "event": "postcondition_lift_rejected",
                                "tool": tool_name,
                                "error": str(exc),
                            },
                        )
                        await self.store.save(wf_key, session)
                        raise ToolError(f"Postcondition fact lifting rejected: {exc}") from exc

                if payload is not None and contract.custom_effect_hook is not None:
                    lifted_count += contract.custom_effect_hook(payload, session.abox)

            audit_payload: dict[str, Any] = {
                "event": "tool_executed",
                "tool": tool_name,
                "args": args,
                "lifted_triples": lifted_count,
                "session_abox_size": len(session.abox),
                "gate_elapsed_ms": report.elapsed_ms,
            }
            if retracted_count > 0:
                audit_payload["retracted_triples"] = retracted_count
            await self._record_audit_async(session, audit_payload)
            await self.store.save(wf_key, session)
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
