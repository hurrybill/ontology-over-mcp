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
from .middleware import OntologyOverMCPMiddleware
from .protocol import (
    DEFAULT_CACHE_SCOPE,
    DEFAULT_TTL_MS,
    OntologyEntry,
    OntologyMetadata,
    ResourceDigestEntry,
    build_capabilities_declaration,
)


class OntologyProvider:
    """
    Attaches `io.github.hurrybill/ontology` TBox resources, `ontologies/list`
    catalog resource, sidecar `skill://` resources, and `OntologyOverMCPMiddleware`
    to any `FastMCP` server or `FastMCP` proxy instance.
    """

    def __init__(
        self,
        mcp: FastMCP,
        origin_id: str = "default-origin",
        audit_log_path: str | pathlib.Path | None = None,
    ) -> None:
        self.mcp = mcp
        self.origin_id = origin_id
        self.contracts: dict[str, ToolSemanticContract] = {}
        self._entries: dict[str, OntologyEntry] = {}
        self._raw_store: dict[str, bytes] = {}
        self.middleware = OntologyOverMCPMiddleware(
            origin_id=origin_id,
            contracts=self.contracts,
            ontology_fetcher=self._fetch_local_ontology,
            audit_log_path=audit_log_path,
        )
        self.mcp.add_middleware(self.middleware)

        # Expose standard catalog resource view for hosts without custom JSON-RPC method extensions
        @self.mcp.resource(
            "ontology://catalog/index.json",
            mime_type="application/json",
            description="Ontology over MCP catalog manifest (equivalent to ontologies/list).",
        )
        def _serve_catalog_index() -> str:
            return json.dumps(self.list_ontologies_payload(), ensure_ascii=False, indent=2)

    def _fetch_local_ontology(self, uri: str) -> tuple[OntologyEntry, bytes]:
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

    def register_tbox_text(
        self,
        uri: str,
        turtle_text: str,
        ontology_iri: str,
        description: str,
        name: str | None = None,
        version: str = "1.0.0",
    ) -> OntologyEntry:
        """Register an inline pure-TBox Turtle module under `ontology://.../tbox.ttl`."""
        raw_bytes = turtle_text.encode("utf-8")
        segments = uri.rstrip("/").split("/")
        inferred_name = name or (segments[-2] if len(segments) >= 2 else segments[-1])
        digest_entry = ResourceDigestEntry.from_bytes(
            uri=uri, raw_bytes=raw_bytes, mime_type="text/turtle"
        )
        entry = OntologyEntry(
            uri=uri,
            metadata=OntologyMetadata(
                name=inferred_name,
                ontology_iri=ontology_iri,
                description=description,
                version=version,
            ),
            resources=[digest_entry],
        )
        entry.validate_limits()
        self._entries[uri] = entry
        self._raw_store[uri] = raw_bytes

        @self.mcp.resource(uri, mime_type="text/turtle", description=description)
        def _serve_tbox() -> str:
            return turtle_text

        return entry

    def register_tbox_file(
        self,
        uri: str,
        file_path: str | pathlib.Path,
        ontology_iri: str,
        description: str,
        name: str | None = None,
        version: str = "1.0.0",
    ) -> OntologyEntry:
        text = pathlib.Path(file_path).read_text(encoding="utf-8")
        return self.register_tbox_text(
            uri=uri,
            turtle_text=text,
            ontology_iri=ontology_iri,
            description=description,
            name=name,
            version=version,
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
