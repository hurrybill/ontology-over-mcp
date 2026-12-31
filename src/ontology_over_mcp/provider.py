"""
Ergonomic Server-Side & Proxy-Side SDK Wrapper (`OntologyProvider`).
"""

from __future__ import annotations

import json
import pathlib
from typing import Any, Callable

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError

from .contracts import ToolSemanticContract
from .lifter import DeclarativeJSONLifter
from .middleware import OntologyOverMCPMiddleware
from .protocol import (
    DEFAULT_CACHE_SCOPE,
    DEFAULT_TTL_MS,
    EXTENSION_ID,
    OntologyEntry,
    OntologyMetadata,
    ResourceDigestEntry,
    build_capabilities_declaration,
    verify_pinned_digest,
)
from .reasoner import DualCoreTBoxReasoner
from .store import (
    DEFAULT_MAX_AUDIT_ENTRIES,
    DEFAULT_MAX_SESSIONS,
    DEFAULT_SESSION_TTL_SECONDS,
    WorkflowReceiptCodec,
    WorkflowStateStore,
)


class OntologyProvider:
    """
    Attaches `io.github.hurrybill/ontology` TBox resources, `ontologies/list`
    catalog resource, sidecar `skill://` resources, experimental server capability
    advertisement, and `OntologyOverMCPMiddleware` to any `FastMCP` server or proxy.
    """

    def __init__(
        self,
        mcp: FastMCP,
        origin_id: str = "default-origin",
        audit_log_path: str | pathlib.Path | None = None,
        store: WorkflowStateStore | None = None,
        reasoner: DualCoreTBoxReasoner | None = None,
        lifter: DeclarativeJSONLifter | None = None,
        session_ttl_seconds: float | None = DEFAULT_SESSION_TTL_SECONDS,
        max_sessions: int = DEFAULT_MAX_SESSIONS,
        max_audit_entries: int = DEFAULT_MAX_AUDIT_ENTRIES,
        default_fact_ttl_seconds: float | None = None,
        receipt_codec: WorkflowReceiptCodec | None = None,
        require_signed_receipt: bool = False,
        audit_redact_keys: set[str] | frozenset[str] | None = None,
        audit_include_args: bool = True,
        audit_hash_session_id: bool = False,
        locale: str = "zh",
        reasoner_mode: str = "thread",
        reasoner_engine: str = "auto",
    ) -> None:
        self.mcp = mcp
        self.origin_id = origin_id
        self.contracts: dict[str, ToolSemanticContract] = {}
        self._entries: dict[str, OntologyEntry] = {}
        self._raw_store: dict[str, dict[str, bytes]] = {}
        resolved_reasoner = reasoner or DualCoreTBoxReasoner(
            execution_mode=reasoner_mode,
            locale=locale,
            reasoner_engine=reasoner_engine,
        )
        self.middleware = OntologyOverMCPMiddleware(
            origin_id=origin_id,
            contracts=self.contracts,
            ontology_fetcher=self._fetch_local_ontology,
            reasoner=resolved_reasoner,
            lifter=lifter,
            audit_log_path=audit_log_path,
            store=store,
            session_ttl_seconds=session_ttl_seconds,
            max_sessions=max_sessions,
            max_audit_entries=max_audit_entries,
            default_fact_ttl_seconds=default_fact_ttl_seconds,
            receipt_codec=receipt_codec,
            require_signed_receipt=require_signed_receipt,
            audit_redact_keys=audit_redact_keys,
            audit_include_args=audit_include_args,
            audit_hash_session_id=audit_hash_session_id,
        )
        self.mcp.add_middleware(self.middleware)
        self._extensions: dict[str, Any] = {}
        self._advertise_capabilities()

        # Expose standard catalog resource view for hosts without custom JSON-RPC method extensions
        @self.mcp.resource(
            "ontology://catalog/index.json",
            mime_type="application/json",
            description="Ontology over MCP catalog manifest (equivalent to ontologies/list).",
        )
        def _serve_catalog_index() -> str:
            return json.dumps(self.list_ontologies_payload(), ensure_ascii=False, indent=2)

    def _advertise_capability_entry(self, key: str, payload: dict[str, Any]) -> None:
        current = getattr(self.mcp, "experimental_capabilities", None)
        if isinstance(current, dict):
            current[key] = payload
        elif current is None and hasattr(self.mcp, "experimental_capabilities"):
            try:
                self.mcp.experimental_capabilities = {key: payload}
            except Exception:
                pass

    def _advertise_capabilities(self) -> None:
        ext_caps = self.capabilities()["extensions"][EXTENSION_ID]
        self._advertise_capability_entry(EXTENSION_ID, ext_caps)

    def use(self, extension: Any) -> OntologyProvider:
        """
        Attach a pluggable `OntologyExtension` component to this provider.

        Registers the extension with middleware, merges its capability metadata into
        FastMCP `experimental_capabilities`, and invokes `extension.on_attach(self)`.
        """
        from .extension import OntologyExtension

        if not isinstance(extension, OntologyExtension):
            raise TypeError(f"Expected an OntologyExtension instance, got {type(extension).__name__}")
        ext_name = extension.name.strip()
        if not ext_name:
            raise ValueError(f"Extension {extension!r} must define a non-empty `name`.")
        if ext_name in self._extensions:
            raise ValueError(f"Extension {ext_name!r} is already attached to this OntologyProvider.")

        self.middleware.register_extension(extension)
        self._extensions[ext_name] = extension

        caps = extension.capabilities()
        if caps and extension.extension_id:
            self._advertise_capability_entry(extension.extension_id, caps)

        extension.on_attach(self)
        return self

    def get_extension(self, name: str) -> Any | None:
        return self._extensions.get(name)

    def list_extensions(self) -> list[str]:
        return sorted(self._extensions.keys())

    def list_ontology_uris(self) -> list[str]:
        return list(self._entries.keys())

    def _fetch_local_ontology(self, uri: str) -> tuple[OntologyEntry, dict[str, bytes]]:
        if uri not in self._entries or uri not in self._raw_store:
            raise ToolError(f"Unknown ontology URI (-32602): {uri}")
        return self._entries[uri], self._raw_store[uri]

    def capabilities(self) -> dict[str, Any]:
        return build_capabilities_declaration(server_side_guard=True)

    def list_ontologies_payload(self) -> dict[str, Any]:
        """Build the proposed `ontologies/list` result object (design note Section 3.5.1)."""
        return {
            "resultType": "complete",
            "ontologies": [entry.to_dict() for entry in self._entries.values()],
            "ttlMs": DEFAULT_TTL_MS,
            "cacheScope": DEFAULT_CACHE_SCOPE,
        }

    def get_ontology_payload(self, uri: str) -> dict[str, Any]:
        """Build the proposed `ontologies/get` result object (design note Section 3.5.2)."""
        if uri not in self._entries:
            raise ValueError(f"-32602: Unknown ontology URI: {uri}")
        return {
            "resultType": "complete",
            "ontology": self._entries[uri].to_dict(),
            "ttlMs": DEFAULT_TTL_MS,
            "cacheScope": DEFAULT_CACHE_SCOPE,
        }

    def register_tbox_bundle(
        self,
        uri: str,
        files: dict[str, str | bytes],
        ontology_iri: str,
        description: str,
        name: str | None = None,
        version: str = "1.0.0",
        expected_digests: dict[str, str] | None = None,
    ) -> OntologyEntry:
        """
        Register a multi-file pure-TBox ontology package (`tbox.ttl` plus companion
        `.ttl` shapes or metadata files) with per-file SHA-256 verification.
        """
        if uri not in files:
            raise ValueError(f"Ontology bundle for {uri} must include root entry {uri!r}.")

        raw_map: dict[str, bytes] = {}
        digest_entries: list[ResourceDigestEntry] = []
        for file_uri, content in files.items():
            raw_bytes = content.encode("utf-8") if isinstance(content, str) else bytes(content)
            if expected_digests and file_uri in expected_digests:
                verify_pinned_digest(raw_bytes, expected_digests[file_uri], uri=file_uri)
            mime = "application/ld+json" if file_uri.endswith(".jsonld") else "text/turtle"
            raw_map[file_uri] = raw_bytes
            digest_entries.append(
                ResourceDigestEntry.from_bytes(uri=file_uri, raw_bytes=raw_bytes, mime_type=mime)
            )

        segments = uri.rstrip("/").split("/")
        inferred_name = name or (segments[-2] if len(segments) >= 2 else segments[-1])
        entry = OntologyEntry(
            uri=uri,
            metadata=OntologyMetadata(
                name=inferred_name,
                ontology_iri=ontology_iri,
                description=description,
                version=version,
            ),
            resources=digest_entries,
        )
        entry.validate_limits()
        self._entries[uri] = entry
        self._raw_store[uri] = raw_map

        for file_uri, raw_bytes in raw_map.items():
            text_val = raw_bytes.decode("utf-8")
            mime = "application/ld+json" if file_uri.endswith(".jsonld") else "text/turtle"

            def _make_handler(body: str) -> Callable[[], str]:
                def _serve() -> str:
                    return body

                return _serve

            self.mcp.resource(file_uri, mime_type=mime, description=description)(
                _make_handler(text_val)
            )

        return entry

    def register_tbox_text(
        self,
        uri: str,
        turtle_text: str,
        ontology_iri: str,
        description: str,
        name: str | None = None,
        version: str = "1.0.0",
        expected_digest: str | None = None,
    ) -> OntologyEntry:
        """Register an inline pure-TBox Turtle module under `ontology://.../tbox.ttl`."""
        digests = {uri: expected_digest} if expected_digest else None
        return self.register_tbox_bundle(
            uri=uri,
            files={uri: turtle_text},
            ontology_iri=ontology_iri,
            description=description,
            name=name,
            version=version,
            expected_digests=digests,
        )

    def register_tbox_file(
        self,
        uri: str,
        file_path: str | pathlib.Path,
        ontology_iri: str,
        description: str,
        name: str | None = None,
        version: str = "1.0.0",
        expected_digest: str | None = None,
        extra_files: dict[str, str | pathlib.Path] | None = None,
    ) -> OntologyEntry:
        files: dict[str, str | bytes] = {uri: pathlib.Path(file_path).read_bytes()}
        if extra_files:
            for extra_uri, extra_path in extra_files.items():
                files[extra_uri] = pathlib.Path(extra_path).read_bytes()
        digests = {uri: expected_digest} if expected_digest else None
        return self.register_tbox_bundle(
            uri=uri,
            files=files,
            ontology_iri=ontology_iri,
            description=description,
            name=name,
            version=version,
            expected_digests=digests,
        )

    def register_skill_file(self, uri: str, file_path: str | pathlib.Path) -> None:
        """Register a companion `skill://.../SKILL.md` Markdown resource."""
        skill_text = pathlib.Path(file_path).read_text(encoding="utf-8")

        @self.mcp.resource(uri, mime_type="text/markdown")
        def _serve_skill() -> str:
            return skill_text

    def register_overlay_contract(self, contract: ToolSemanticContract) -> None:
        """Bind a sidecar semantic contract onto an upstream proxied tool without re-defining it."""
        self.contracts[contract.tool_name] = contract

    def tool(self, contract: ToolSemanticContract) -> Callable[[Callable[..., Any]], Any]:
        """Decorator registering both a FastMCP tool with `_meta` and its active TBox contract."""

        def decorator(fn: Callable[..., Any]) -> Any:
            self.contracts[contract.tool_name] = contract
            return self.mcp.tool(name=contract.tool_name, meta=contract.to_tool_meta())(fn)

        return decorator
