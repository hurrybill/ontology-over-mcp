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

from .compiler import (
    CompilationArtifacts,
    TBoxSpecCompiler,
    compile_guard_source,
    extract_guard_spec_from_markdown,
    inject_ontology_import_into_skill_md,
)
from .contracts import (
    ArgBinding,
    CollectionLiftingRule,
    DeclarativeEffectSpec,
    FieldTripleRule,
    ToolSemanticContract,
)
from .lifter import DeclarativeJSONLifter
from .protocol import (
    CONTRACT_META_KEY,
    DEFAULT_CACHE_SCOPE,
    DEFAULT_TTL_MS,
    EXTENSION_ID,
    MAX_BYTES_PER_ONTOLOGY,
    MAX_FILES_PER_ONTOLOGY,
    MAX_INFERRED_TRIPLES,
    MAX_REASONING_TIMEOUT_MS,
    OntologyEntry,
    OntologyIntegrityError,
    OntologyLimitError,
    OntologyMetadata,
    ResourceDigestEntry,
    compute_sha256_digest,
    parse_skill_ontology_imports,
    verify_resource_bytes,
)
from .proxy import (
    OntologyProxyConfig,
    SidecarOntologySpec,
    SidecarSkillSpec,
    UpstreamConfig,
    build_proxy_server,
)

__version__ = "0.3.0"

__all__ = [
    "__version__",
    "EXTENSION_ID",
    "CONTRACT_META_KEY",
    "DEFAULT_TTL_MS",
    "DEFAULT_CACHE_SCOPE",
    "MAX_FILES_PER_ONTOLOGY",
    "MAX_BYTES_PER_ONTOLOGY",
    "MAX_INFERRED_TRIPLES",
    "MAX_REASONING_TIMEOUT_MS",
    "ResourceDigestEntry",
    "OntologyMetadata",
    "OntologyEntry",
    "OntologyIntegrityError",
    "OntologyLimitError",
    "compute_sha256_digest",
    "verify_resource_bytes",
    "parse_skill_ontology_imports",
    "ArgBinding",
    "FieldTripleRule",
    "CollectionLiftingRule",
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
    "OntologyProxyConfig",
    "build_proxy_server",
    "DualCoreTBoxReasoner",
    "ValidationReport",
    "OntologyOverMCPMiddleware",
    "OntologyProvider",
]

if TYPE_CHECKING:
    from .middleware import OntologyOverMCPMiddleware
    from .provider import OntologyProvider
    from .reasoner import DualCoreTBoxReasoner, ValidationReport


def __getattr__(name: str) -> Any:
    if name in ("DualCoreTBoxReasoner", "ValidationReport"):
        from . import reasoner

        return getattr(reasoner, name)
    if name == "OntologyOverMCPMiddleware":
        from .middleware import OntologyOverMCPMiddleware

        return OntologyOverMCPMiddleware
    if name == "OntologyProvider":
        from .provider import OntologyProvider

        return OntologyProvider
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
