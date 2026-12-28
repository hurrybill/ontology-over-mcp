"""
Zero-Intrusion Transparent Proxy Configuration & Gateway Builder.

Wraps a configured third-party `stdio` or `http` MCP Server with:
- External sidecar TBox ontology modules (`ontology://.../tbox.ttl`)
- External sidecar companion skills (`skill://.../SKILL.md`)
- External JSON `ToolSemanticContract` rules (`precondition` + `postconditionEffect`)

Note: Config loading and offline validation (`OntologyProxyConfig`) use local files.
`fastmcp` and `rdflib` are imported lazily when building or deep-checking.
"""

from __future__ import annotations

import json
import os
import pathlib
import re
from dataclasses import dataclass, field
from typing import Any

from .contracts import ToolSemanticContract
from .protocol import (
    DEFAULT_CACHE_SCOPE,
    DEFAULT_TTL_MS,
    OntologyEntry,
    OntologyMetadata,
    ResourceDigestEntry,
    parse_skill_ontology_imports,
)

_ENV_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")


def expand_env_placeholders(raw: str, env_map: dict[str, str] | None = None) -> str:
    """Expand `${VAR}` or `${VAR:-default}` using `env_map` (defaults to `os.environ`)."""
    source = os.environ if env_map is None else env_map

    def _repl(match: re.Match[str]) -> str:
        var_name = match.group(1)
        default_val = match.group(2)
        if var_name in source:
            return source[var_name]
        if default_val is not None:
            return default_val
        return ""

    return _ENV_PATTERN.sub(_repl, raw)


@dataclass(frozen=True)
class UpstreamConfig:
    """Connection specification for an unmodified third-party MCP Server."""

    transport_type: str  # "stdio" | "http"
    command: str | None = None
    args: tuple[str, ...] = ()
    env: dict[str, str] = field(default_factory=dict)
    cwd: str | None = None
    url: str | None = None
    headers: dict[str, str] = field(default_factory=dict)

    @classmethod
    def from_dict(
        cls,
        data: dict[str, Any],
        base_dir: pathlib.Path,
        env_map: dict[str, str] | None = None,
    ) -> UpstreamConfig:
        t_type = str(data.get("type", "stdio")).strip().lower()
        if t_type not in ("stdio", "http"):
            raise ValueError(f"upstream.type must be 'stdio' or 'http', got {t_type!r}")

        if t_type == "stdio":
            cmd = data.get("command")
            if not cmd or not str(cmd).strip():
                raise ValueError("stdio upstream requires a non-empty 'command'.")
            raw_args = [expand_env_placeholders(str(a), env_map) for a in data.get("args", [])]
            # Resolve relative script path arguments if they point to an existing file next to config
            resolved_args: list[str] = []
            for token in raw_args:
                candidate = (base_dir / token).resolve()
                if not os.path.isabs(token) and (token.startswith("./") or token.startswith("../")) and candidate.exists():
                    resolved_args.append(str(candidate))
                else:
                    resolved_args.append(token)
            raw_env = {
                str(k): expand_env_placeholders(str(v), env_map)
                for k, v in (data.get("env") or {}).items()
            }
            raw_cwd = data.get("cwd")
            resolved_cwd = (
                str((base_dir / expand_env_placeholders(str(raw_cwd), env_map)).resolve())
                if raw_cwd
                else str(base_dir)
            )
            return cls(
                transport_type="stdio",
                command=expand_env_placeholders(str(cmd), env_map),
                args=tuple(resolved_args),
                env=raw_env,
                cwd=resolved_cwd,
            )

        url = data.get("url")
        if not url or not str(url).strip():
            raise ValueError("http upstream requires a non-empty 'url'.")
        headers = {
            str(k): expand_env_placeholders(str(v), env_map)
            for k, v in (data.get("headers") or {}).items()
        }
        return cls(
            transport_type="http",
            url=expand_env_placeholders(str(url), env_map),
            headers=headers,
        )


@dataclass(frozen=True)
class SidecarOntologySpec:
    """External pure-TBox `.ttl` file mounted onto the transparent proxy."""

    uri: str
    path: pathlib.Path
    ontology_iri: str
    description: str
    name: str | None = None
    version: str = "1.0.0"

    @classmethod
    def from_dict(cls, data: dict[str, Any], base_dir: pathlib.Path) -> SidecarOntologySpec:
        uri = str(data["uri"]).strip()
        if not uri.startswith("ontology://"):
            raise ValueError(f"Ontology URI must start with 'ontology://', got {uri!r}")
        raw_path = pathlib.Path(str(data["path"]))
        resolved = raw_path if raw_path.is_absolute() else (base_dir / raw_path).resolve()
        return cls(
            uri=uri,
            path=resolved,
            ontology_iri=str(data["ontology_iri"]).strip(),
            description=str(data.get("description", "Sidecar TBox ontology")),
            name=data.get("name"),
            version=str(data.get("version", "1.0.0")),
        )


@dataclass(frozen=True)
class SidecarSkillSpec:
    """Optional external companion `SKILL.md` file mounted onto the transparent proxy."""

    uri: str
    path: pathlib.Path

    @classmethod
    def from_dict(cls, data: dict[str, Any], base_dir: pathlib.Path) -> SidecarSkillSpec:
        uri = str(data["uri"]).strip()
        if not uri.startswith("skill://") or not uri.endswith("SKILL.md"):
            raise ValueError(
                f"Skill URI must match 'skill://<path>/SKILL.md', got {uri!r}"
            )
        raw_path = pathlib.Path(str(data["path"]))
        resolved = raw_path if raw_path.is_absolute() else (base_dir / raw_path).resolve()
        return cls(uri=uri, path=resolved)


@dataclass
class ProxyValidationSummary:
    """Structured report produced by `OntologyProxyConfig.validate_offline()`."""

    proxy_name: str
    origin_id: str
    upstream_type: str
    upstream_target: str
    ontologies_manifest: dict[str, Any]
    skill_imports: dict[str, list[str]]
    guarded_tools: list[str]
    rdf_syntax_verified: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": "valid",
            "proxyName": self.proxy_name,
            "originId": self.origin_id,
            "upstream": {
                "type": self.upstream_type,
                "target": self.upstream_target,
            },
            "guardedTools": self.guarded_tools,
            "skillOntologyImports": self.skill_imports,
            "rdfSyntaxVerified": self.rdf_syntax_verified,
            "ontologiesList": self.ontologies_manifest,
        }


@dataclass
class OntologyProxyConfig:
    """Complete declarative configuration for `onto-mcp-proxy`."""

    proxy_name: str
    origin_id: str
    upstream: UpstreamConfig
    ontologies: list[SidecarOntologySpec] = field(default_factory=list)
    skills: list[SidecarSkillSpec] = field(default_factory=list)
    tool_contracts: dict[str, ToolSemanticContract] = field(default_factory=dict)
    source_path: pathlib.Path | None = None

    @classmethod
    def from_file(
        cls,
        config_path: str | pathlib.Path,
        env_map: dict[str, str] | None = None,
    ) -> OntologyProxyConfig:
        p = pathlib.Path(config_path).resolve()
        raw = json.loads(p.read_text(encoding="utf-8"))
        return cls.from_dict(raw, base_dir=p.parent, env_map=env_map, source_path=p)

    @classmethod
    def from_dict(
        cls,
        data: dict[str, Any],
        base_dir: pathlib.Path | None = None,
        env_map: dict[str, str] | None = None,
        source_path: pathlib.Path | None = None,
    ) -> OntologyProxyConfig:
        anchor = (base_dir or pathlib.Path.cwd()).resolve()
        proxy_name = str(data.get("proxy_name", "Ontology-over-MCP-Proxy")).strip()
        origin_id = str(data.get("origin_id", proxy_name.lower().replace(" ", "-"))).strip()
        if "upstream" not in data or not isinstance(data["upstream"], dict):
            raise ValueError("Proxy config requires an 'upstream' object.")

        upstream = UpstreamConfig.from_dict(data["upstream"], base_dir=anchor, env_map=env_map)
        ontologies = [
            SidecarOntologySpec.from_dict(item, base_dir=anchor)
            for item in data.get("ontologies", [])
        ]
        skills = [
            SidecarSkillSpec.from_dict(item, base_dir=anchor)
            for item in data.get("skills", [])
        ]

        contracts: dict[str, ToolSemanticContract] = {}
        raw_contracts = data.get("tool_contracts") or {}
        if not isinstance(raw_contracts, dict):
            raise ValueError("'tool_contracts' must be a JSON object keyed by upstream tool name.")
        for tool_name, c_dict in raw_contracts.items():
            if not isinstance(c_dict, dict):
                raise ValueError(f"Contract for tool '{tool_name}' must be a JSON object.")
            contracts[str(tool_name)] = ToolSemanticContract.from_contract_dict(
                str(tool_name), c_dict
            )

        return cls(
            proxy_name=proxy_name,
            origin_id=origin_id,
            upstream=upstream,
            ontologies=ontologies,
            skills=skills,
            tool_contracts=contracts,
            source_path=source_path,
        )

    def validate_offline(self) -> ProxyValidationSummary:
        """
        Perform deterministic offline verification of sidecar files, SHA-256 digests,
        SEP normative size/count quotas, skill->ontology references, tool->ontology
        references, and optional rdflib Turtle/SHACL parsing when rdflib is installed.
        """
        if not self.ontologies:
            raise ValueError("Proxy config must declare at least one sidecar TBox ontology in 'ontologies'.")

        declared_uris: set[str] = set()
        entries: list[OntologyEntry] = []
        raw_tbox_texts: dict[str, str] = {}

        for spec in self.ontologies:
            if spec.uri in declared_uris:
                raise ValueError(f"Duplicate ontology URI in proxy config: {spec.uri}")
            if not spec.path.is_file():
                raise FileNotFoundError(f"Sidecar TBox file not found for {spec.uri}: {spec.path}")

            raw_bytes = spec.path.read_bytes()
            text = raw_bytes.decode("utf-8")
            raw_tbox_texts[spec.uri] = text

            segments = spec.uri.rstrip("/").split("/")
            inferred_name = spec.name or (segments[-2] if len(segments) >= 2 else segments[-1])
            digest_item = ResourceDigestEntry.from_bytes(
                uri=spec.uri, raw_bytes=raw_bytes, mime_type="text/turtle"
            )
            entry = OntologyEntry(
                uri=spec.uri,
                metadata=OntologyMetadata(
                    name=inferred_name,
                    ontology_iri=spec.ontology_iri,
                    description=spec.description,
                    version=spec.version,
                ),
                resources=[digest_item],
            )
            entry.validate_limits()
            declared_uris.add(spec.uri)
            entries.append(entry)

        skill_imports: dict[str, list[str]] = {}
        for sk in self.skills:
            if not sk.path.is_file():
                raise FileNotFoundError(f"Sidecar SKILL.md not found for {sk.uri}: {sk.path}")
            md_text = sk.path.read_text(encoding="utf-8")
            imported = parse_skill_ontology_imports(md_text)
            for onto_uri in imported:
                if onto_uri not in declared_uris:
                    raise ValueError(
                        f"Skill {sk.uri} imports undeclared ontology {onto_uri!r}. "
                        f"Declared ontologies: {sorted(declared_uris)}"
                    )
            skill_imports[sk.uri] = imported

        for tool_name, contract in self.tool_contracts.items():
            if not contract.required_ontologies:
                raise ValueError(f"Contract for tool '{tool_name}' must list at least one URI in 'requiredOntologies'.")
            for onto_uri in contract.required_ontologies:
                if onto_uri not in declared_uris:
                    raise ValueError(
                        f"Tool contract '{tool_name}' references undeclared ontology {onto_uri!r}. "
                        f"Declared ontologies: {sorted(declared_uris)}"
                    )

        # If rdflib is installed in the current environment, also parse and split every Turtle TBox
        rdf_checked = False
        try:
            from .reasoner import split_owl_and_shacl_graphs

            for uri, ttl_text in raw_tbox_texts.items():
                try:
                    split_owl_and_shacl_graphs(ttl_text)
                except Exception as exc:
                    raise ValueError(f"Invalid Turtle/SHACL syntax in {uri}: {exc}") from exc
            rdf_checked = True
        except ImportError:
            rdf_checked = False

        target_desc = (
            f"{self.upstream.command} {' '.join(self.upstream.args)}".strip()
            if self.upstream.transport_type == "stdio"
            else str(self.upstream.url)
        )
        manifest = {
            "resultType": "complete",
            "ontologies": [e.to_dict() for e in entries],
            "ttlMs": DEFAULT_TTL_MS,
            "cacheScope": DEFAULT_CACHE_SCOPE,
        }
        return ProxyValidationSummary(
            proxy_name=self.proxy_name,
            origin_id=self.origin_id,
            upstream_type=self.upstream.transport_type,
            upstream_target=target_desc,
            ontologies_manifest=manifest,
            skill_imports=skill_imports,
            guarded_tools=sorted(self.tool_contracts.keys()),
            rdf_syntax_verified=rdf_checked,
        )


def _instantiate_fastmcp_proxy(target: Any, name: str) -> Any:
    """Compatibility bridge supporting FastMCP 3/4 `create_proxy` and FastMCP 2 `FastMCP.as_proxy`."""
    try:
        from fastmcp.server import create_proxy  # type: ignore

        return create_proxy(target, name=name)
    except ImportError:
        from fastmcp import FastMCP  # type: ignore

        if hasattr(FastMCP, "as_proxy"):
            return FastMCP.as_proxy(target, name=name)
        raise RuntimeError(
            "Installed FastMCP version supports neither `fastmcp.server.create_proxy` nor `FastMCP.as_proxy`."
        )


def _build_upstream_transport(upstream: UpstreamConfig) -> Any:
    """Construct the FastMCP client transport for `stdio` or `http` upstream servers."""
    if upstream.transport_type == "stdio":
        from fastmcp.client.transports import StdioTransport  # type: ignore

        return StdioTransport(
            command=str(upstream.command),
            args=list(upstream.args),
            env=upstream.env or None,
            cwd=upstream.cwd,
        )

    if upstream.headers:
        try:
            from fastmcp.client.transports import StreamableHttpTransport  # type: ignore

            return StreamableHttpTransport(url=str(upstream.url), headers=upstream.headers)
        except ImportError:
            pass
    return str(upstream.url)


def build_proxy_server(
    config: OntologyProxyConfig,
    audit_log_path: str | pathlib.Path | None = None,
    upstream_override: Any = None,
) -> tuple[Any, Any]:
    """
    Create a live transparent FastMCP proxy server wrapping `config.upstream`
    (or an in-memory `upstream_override` FastMCP instance for testing), mounted
    with sidecar `ontology://` TBoxes, `skill://` SOPs, `_meta` contract injection,
    and `OntologyOverMCPMiddleware` OWL-RL + SHACL guardrails.
    """
    config.validate_offline()
    from .provider import OntologyProvider

    target = upstream_override if upstream_override is not None else _build_upstream_transport(config.upstream)
    proxy_mcp = _instantiate_fastmcp_proxy(target, name=config.proxy_name)

    provider = OntologyProvider(
        proxy_mcp,
        origin_id=config.origin_id,
        audit_log_path=audit_log_path,
    )

    for onto_spec in config.ontologies:
        provider.register_tbox_file(
            uri=onto_spec.uri,
            file_path=onto_spec.path,
            ontology_iri=onto_spec.ontology_iri,
            description=onto_spec.description,
            name=onto_spec.name,
            version=onto_spec.version,
        )

    for skill_spec in config.skills:
        provider.register_skill_file(uri=skill_spec.uri, file_path=skill_spec.path)

    for contract in config.tool_contracts.values():
        provider.register_overlay_contract(contract)

    return proxy_mcp, provider
