"""
Protocol constants, manifest schemas, SHA-256 content verification, quota
limits, and custom SKILL.md frontmatter integration for `io.github.hurrybill/ontology`.

Designed with zero third-party runtime dependencies so lightweight hosts,
registries, and offline CLI linters can validate manifests without loading RDF engines.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import Any

EXTENSION_ID = "io.github.hurrybill/ontology"
CONTRACT_META_KEY = "io.github.hurrybill.ontology/contract"

DEFAULT_TTL_MS = 300_000
DEFAULT_CACHE_SCOPE = "public"

# Project limits (Section 3.6)
MAX_FILES_PER_ONTOLOGY = 64
MAX_BYTES_PER_ONTOLOGY = 4 * 1024 * 1024  # 4 MiB
MAX_INFERRED_TRIPLES = 50_000
MAX_REASONING_TIMEOUT_MS = 250


class OntologyIntegrityError(ValueError):
    """Raised when fetched ontology resource bytes violate manifest size or SHA-256 digest."""


class OntologyLimitError(ValueError):
    """Raised when an ontology package exceeds normative file count, byte size, or reasoning quotas."""


def compute_sha256_digest(raw_bytes: bytes) -> str:
    """Format raw content bytes as `sha256:{64-lowercase-hex}` matching SEP-2640."""
    return f"sha256:{hashlib.sha256(raw_bytes).hexdigest()}"


def verify_resource_bytes(raw_bytes: bytes, expected_digest: str, expected_size: int, uri: str = "") -> None:
    """Verify byte length and SHA-256 digest before parsing untrusted ontology content."""
    actual_size = len(raw_bytes)
    if actual_size != expected_size:
        raise OntologyIntegrityError(
            f"Size mismatch for {uri or 'resource'}: expected {expected_size} bytes, got {actual_size} bytes."
        )
    actual_digest = compute_sha256_digest(raw_bytes)
    if actual_digest != expected_digest:
        raise OntologyIntegrityError(
            f"Digest mismatch for {uri or 'resource'}: expected {expected_digest}, got {actual_digest}."
        )


@dataclass(frozen=True)
class ResourceDigestEntry:
    """Single file manifest item within `ontologies[].resources`."""

    uri: str
    digest: str
    size: int
    mime_type: str = "text/turtle"

    @classmethod
    def from_bytes(cls, uri: str, raw_bytes: bytes, mime_type: str = "text/turtle") -> ResourceDigestEntry:
        return cls(
            uri=uri,
            digest=compute_sha256_digest(raw_bytes),
            size=len(raw_bytes),
            mime_type=mime_type,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "uri": self.uri,
            "digest": self.digest,
            "size": self.size,
            "mimeType": self.mime_type,
        }


@dataclass(frozen=True)
class OntologyMetadata:
    """Descriptive TBox metadata carried in `ontologies/list` and `ontologies/get`."""

    name: str
    ontology_iri: str
    description: str
    version: str = "1.0.0"
    profiles: tuple[str, ...] = ("owl2-rl", "shacl-core")
    imports: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "ontologyIRI": self.ontology_iri,
            "version": self.version,
            "description": self.description,
            "profiles": list(self.profiles),
            "imports": list(self.imports),
        }


@dataclass
class OntologyEntry:
    """Complete manifest entry for a pure-TBox ontology package."""

    uri: str
    metadata: OntologyMetadata
    resources: list[ResourceDigestEntry] | str = field(default_factory=list)

    def validate_limits(self) -> None:
        """Enforce project file count (64) and total byte size (4 MiB) limits."""
        if self.resources == "dynamic":
            return
        if not isinstance(self.resources, list) or len(self.resources) == 0:
            raise ValueError(f"Ontology entry {self.uri} must contain a non-empty resources list or 'dynamic'.")
        if len(self.resources) > MAX_FILES_PER_ONTOLOGY:
            raise OntologyLimitError(
                f"Ontology {self.uri} has {len(self.resources)} files, exceeding limit {MAX_FILES_PER_ONTOLOGY}."
            )
        total_bytes = sum(r.size for r in self.resources)
        if total_bytes > MAX_BYTES_PER_ONTOLOGY:
            raise OntologyLimitError(
                f"Ontology {self.uri} totals {total_bytes} bytes, exceeding limit {MAX_BYTES_PER_ONTOLOGY}."
            )
        if not any(r.uri == self.uri for r in self.resources):
            raise ValueError(f"Ontology manifest for {self.uri} must include its root entry URI in resources.")

    def to_dict(self) -> dict[str, Any]:
        self.validate_limits()
        res_out: Any = (
            "dynamic"
            if self.resources == "dynamic"
            else [item.to_dict() for item in self.resources]  # type: ignore[union-attr]
        )
        return {
            "uri": self.uri,
            "metadata": self.metadata.to_dict(),
            "resources": res_out,
        }


def build_capabilities_declaration(
    profiles: list[str] | None = None,
    lifting_formats: list[str] | None = None,
    server_side_guard: bool = True,
) -> dict[str, Any]:
    """Build SEP-2133 `capabilities.extensions` block for `io.github.hurrybill/ontology`."""
    return {
        "resources": {},
        "extensions": {
            EXTENSION_ID: {
                "profiles": profiles or ["owl2-rl", "shacl-core"],
                "liftingFormats": lifting_formats or ["declarative-path-v1"],
                "serverSideGuard": server_side_guard,
            }
        },
    }


def parse_skill_ontology_imports(markdown_text: str) -> list[str]:
    """
    Extract linked `ontology://` URIs from a companion `SKILL.md` YAML frontmatter.

    Supports both:
    1. Project-specific extension namespace:
       metadata:
         io.github.hurrybill/ontology:
           imports:
             - ontology://domain/pkg/tbox.ttl
    2. Top-level shorthand:
       ontologies:
         - ontology://domain/pkg/tbox.ttl
    """
    lines = markdown_text.lstrip().splitlines()
    if not lines or lines[0].strip() != "---":
        return []

    fm_lines: list[str] = []
    for line in lines[1:]:
        if line.strip() == "---":
            break
        fm_lines.append(line)

    results: list[str] = []
    in_top_ontologies = False
    in_ext_block = False
    ext_indent = -1
    in_ext_imports = False
    imports_indent = -1

    for raw in fm_lines:
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        stripped = raw.strip()

        if in_ext_imports and indent <= imports_indent and not stripped.startswith("- "):
            in_ext_imports = False
        if in_ext_block and indent <= ext_indent:
            in_ext_block = False
            in_ext_imports = False
        if in_top_ontologies and indent == 0 and not stripped.startswith("- "):
            in_top_ontologies = False

        if indent == 0 and stripped.startswith("ontologies:"):
            in_top_ontologies = True
            inline = stripped[len("ontologies:") :].strip()
            if inline.startswith("[") and inline.endswith("]"):
                for token in inline[1:-1].split(","):
                    clean = token.strip().strip("'\"")
                    if clean and clean not in results:
                        results.append(clean)
                in_top_ontologies = False
            continue

        if stripped.startswith(f"{EXTENSION_ID}:") or stripped.startswith(f'"{EXTENSION_ID}":'):
            in_ext_block = True
            ext_indent = indent
            continue

        if in_ext_block and stripped.startswith("imports:"):
            in_ext_imports = True
            imports_indent = indent
            inline = stripped[len("imports:") :].strip()
            if inline.startswith("[") and inline.endswith("]"):
                for token in inline[1:-1].split(","):
                    clean = token.strip().strip("'\"")
                    if clean and clean not in results:
                        results.append(clean)
                in_ext_imports = False
            continue

        if (in_top_ontologies or in_ext_imports) and stripped.startswith("- "):
            uri = stripped[2:].strip().strip("'\"")
            if uri and uri not in results:
                results.append(uri)

    return results
