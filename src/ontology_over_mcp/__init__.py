"""
Ontology over MCP (`io.github.hurrybill/ontology`) Python SDK, Compiler & Proxy Gateway.

Provides:
- Concise YAML / `SKILL.md` -> W3C OWL 2 RL + SHACL (`.ttl`) + contract compiler (`compiler.py`)
- Stateless TBox resource manifests & custom frontmatter integration (`protocol.py`)
- Declarative JSON-to-RDF ephemeral session ABox lifting (`lifter.py`)
- OWL 2 RL + W3C SHACL closed-world validation (`reasoner.py`)
- Zero-intrusion transparent Proxy CLI (`onto-mcp-proxy` in `proxy.py` & `cli.py`)
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from .contracts import (
    ArgBinding,
    CollectionLiftingRule,
    DeclarativeEffectSpec,
    FieldTripleRule,
    RetractionRule,
    ToolSemanticContract,
)
from .extension import ENTRYPOINT_GROUP, ExtensionRegistry, OntologyExtension
from .lifter import DeclarativeJSONLifter
from .protocol import (
    CONTRACT_META_KEY,
    DEFAULT_CACHE_SCOPE,
    DEFAULT_REASONING_TIMEOUT_MS,
    DEFAULT_TTL_MS,
    EXTENSION_ID,
    MAX_BYTES_PER_ONTOLOGY,
    MAX_FILES_PER_ONTOLOGY,
    MAX_INFERRED_TRIPLES,
    MAX_REASONING_TIMEOUT_MS,
    PACKAGE_VERSION,
    RECEIPT_HEADER,
    RECEIPT_META_KEY,
    WORKFLOW_ID_HEADER,
    WORKFLOW_ID_META_KEY,
    OntologyEntry,
    OntologyIntegrityError,
    OntologyLimitError,
    OntologyMetadata,
    ResourceDigestEntry,
    build_capabilities_declaration,
    compute_sha256_digest,
    parse_skill_ontology_imports,
    verify_pinned_digest,
    verify_resource_bytes,
)
from .proxy import (
    OntologyProxyConfig,
    ProxyRuntimeConfig,
    SidecarOntologySpec,
    SidecarSkillSpec,
    UpstreamConfig,
    build_proxy_server,
)

__version__ = PACKAGE_VERSION

__all__ = [
    "__version__",
    "ENTRYPOINT_GROUP",
    "OntologyExtension",
    "ExtensionRegistry",
    "EXTENSION_ID",
    "CONTRACT_META_KEY",
    "WORKFLOW_ID_META_KEY",
    "WORKFLOW_ID_HEADER",
    "RECEIPT_META_KEY",
    "RECEIPT_HEADER",
    "DEFAULT_TTL_MS",
    "DEFAULT_CACHE_SCOPE",
    "DEFAULT_REASONING_TIMEOUT_MS",
    "MAX_FILES_PER_ONTOLOGY",
    "MAX_BYTES_PER_ONTOLOGY",
    "MAX_INFERRED_TRIPLES",
    "MAX_REASONING_TIMEOUT_MS",
    "ResourceDigestEntry",
    "OntologyMetadata",
    "OntologyEntry",
    "OntologyIntegrityError",
    "OntologyLimitError",
    "build_capabilities_declaration",
    "compute_sha256_digest",
    "parse_skill_ontology_imports",
    "verify_pinned_digest",
    "verify_resource_bytes",
    "ArgBinding",
    "FieldTripleRule",
    "CollectionLiftingRule",
    "RetractionRule",
    "DeclarativeEffectSpec",
    "ToolSemanticContract",
    "DeclarativeJSONLifter",
    "CompilationArtifacts",
    "TBoxSpecCompiler",
    "compile_guard_source",
    "extract_guard_spec_from_markdown",
    "inject_ontology_import_into_skill_md",
    "UpstreamConfig",
    "SidecarOntologySpec",
    "SidecarSkillSpec",
    "ProxyRuntimeConfig",
    "OntologyProxyConfig",
    "build_proxy_server",
    "DualCoreTBoxReasoner",
    "ValidationReport",
    "is_rust_available",
    "rust_backend_info",
    "OntologyOverMCPMiddleware",
    "OntologyProvider",
    "EphemeralSessionState",
    "WorkflowStateStore",
    "InMemoryWorkflowStore",
    "SQLiteWorkflowStore",
    "RedisWorkflowStore",
    "WorkflowReceiptCodec",
]

if TYPE_CHECKING:
    from .compiler import (
        CompilationArtifacts,
        TBoxSpecCompiler,
        compile_guard_source,
        extract_guard_spec_from_markdown,
        inject_ontology_import_into_skill_md,
    )
    from .middleware import OntologyOverMCPMiddleware
    from .provider import OntologyProvider
    from .reasoner import DualCoreTBoxReasoner, ValidationReport
    from .rust_backend import is_rust_available, rust_backend_info
    from .store import (
        EphemeralSessionState,
        InMemoryWorkflowStore,
        RedisWorkflowStore,
        SQLiteWorkflowStore,
        WorkflowReceiptCodec,
        WorkflowStateStore,
    )

_COMPILER_EXPORTS = {
    "CompilationArtifacts",
    "TBoxSpecCompiler",
    "compile_guard_source",
    "extract_guard_spec_from_markdown",
    "inject_ontology_import_into_skill_md",
}
_STORE_EXPORTS = {
    "EphemeralSessionState",
    "WorkflowStateStore",
    "InMemoryWorkflowStore",
    "SQLiteWorkflowStore",
    "RedisWorkflowStore",
    "WorkflowReceiptCodec",
}


def __getattr__(name: str) -> Any:
    if name in _COMPILER_EXPORTS:
        from . import compiler

        return getattr(compiler, name)
    if name in ("DualCoreTBoxReasoner", "ValidationReport"):
        from . import reasoner

        return getattr(reasoner, name)
    if name in ("is_rust_available", "rust_backend_info"):
        from . import rust_backend

        return getattr(rust_backend, name)
    if name == "OntologyOverMCPMiddleware":
        from .middleware import OntologyOverMCPMiddleware

        return OntologyOverMCPMiddleware
    if name == "OntologyProvider":
        from .provider import OntologyProvider

        return OntologyProvider
    if name in _STORE_EXPORTS:
        from . import store

        return getattr(store, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
