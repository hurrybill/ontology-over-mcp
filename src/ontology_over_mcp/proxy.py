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
    """External pure-TBox `.ttl` file (plus optional companion bundle files) mounted onto the proxy."""

    uri: str
    path: pathlib.Path
    ontology_iri: str
    description: str
    name: str | None = None
    version: str = "1.0.0"
    expected_digest: str | None = None
    extra_files: tuple[tuple[str, pathlib.Path, str | None], ...] = ()  # (uri, path, expected_digest)

    @classmethod
    def from_dict(cls, data: dict[str, Any], base_dir: pathlib.Path) -> SidecarOntologySpec:
        uri = str(data["uri"]).strip()
        if not uri.startswith("ontology://"):
            raise ValueError(f"Ontology URI must start with 'ontology://', got {uri!r}")
        raw_path = pathlib.Path(str(data["path"]))
        resolved = raw_path if raw_path.is_absolute() else (base_dir / raw_path).resolve()
        raw_digest = data.get("sha256") or data.get("digest")
        expected_digest = str(raw_digest).strip() if raw_digest else None

        extra_parsed: list[tuple[str, pathlib.Path, str | None]] = []
        raw_extras = data.get("extra_files") or []
        if isinstance(raw_extras, list):
            for item in raw_extras:
                if not isinstance(item, dict):
                    raise ValueError("Each item in ontology 'extra_files' must be an object.")
                e_uri = str(item["uri"]).strip()
                if not e_uri.startswith("ontology://"):
                    raise ValueError(f"Extra ontology file URI must start with 'ontology://', got {e_uri!r}")
                e_raw = pathlib.Path(str(item["path"]))
                e_path = e_raw if e_raw.is_absolute() else (base_dir / e_raw).resolve()
                e_dig = item.get("sha256") or item.get("digest")
                extra_parsed.append((e_uri, e_path, str(e_dig).strip() if e_dig else None))
        elif isinstance(raw_extras, dict):
            for e_uri, e_path_str in raw_extras.items():
                clean_uri = str(e_uri).strip()
                if not clean_uri.startswith("ontology://"):
                    raise ValueError(
                        f"Extra ontology file URI must start with 'ontology://', got {clean_uri!r}"
                    )
                e_raw = pathlib.Path(str(e_path_str))
                e_path = e_raw if e_raw.is_absolute() else (base_dir / e_raw).resolve()
                extra_parsed.append((clean_uri, e_path, None))

        return cls(
            uri=uri,
            path=resolved,
            ontology_iri=str(data["ontology_iri"]).strip(),
            description=str(data.get("description", "Sidecar TBox ontology")),
            name=data.get("name"),
            version=str(data.get("version", "1.0.0")),
            expected_digest=expected_digest,
            extra_files=tuple(extra_parsed),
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


@dataclass(frozen=True)
class ProxyRuntimeConfig:
    """Optional runtime storage, reasoning isolation, localization, and security settings."""

    store_type: str = "memory"  # "memory" | "sqlite" | "redis"
    sqlite_path: pathlib.Path | None = None
    redis_url: str | None = None
    session_ttl_seconds: float | None = 1800.0
    max_sessions: int = 1024
    max_audit_entries: int = 500
    default_fact_ttl_seconds: float | None = None
    reasoner_mode: str = "thread"  # "thread" | "process" | "inline"
    reasoner_engine: str = "auto"  # "auto" | "rust" | "python" | "owlrl"
    max_inferred_triples: int = 50_000
    max_timeout_ms: int = 2_000
    locale: str = "zh"  # "zh" | "en"
    receipt_secret: str | None = None
    require_signed_receipt: bool = False
    audit_include_args: bool = True
    audit_hash_session_id: bool = False
    audit_redact_keys: tuple[str, ...] | None = None

    @classmethod
    def from_dict(
        cls,
        data: dict[str, Any],
        base_dir: pathlib.Path,
        env_map: dict[str, str] | None = None,
    ) -> ProxyRuntimeConfig:
        store_type = str(data.get("store_type", "memory")).strip().lower()
        if store_type not in ("memory", "sqlite", "redis"):
            raise ValueError(f"runtime.store_type must be 'memory', 'sqlite', or 'redis', got {store_type!r}")

        sqlite_raw = data.get("sqlite_path")
        sqlite_path: pathlib.Path | None = None
        if sqlite_raw:
            expanded = expand_env_placeholders(str(sqlite_raw), env_map)
            p = pathlib.Path(expanded)
            sqlite_path = p if p.is_absolute() else (base_dir / p).resolve()

        redis_raw = data.get("redis_url")
        redis_url = expand_env_placeholders(str(redis_raw), env_map) if redis_raw else None

        reasoner_mode = str(data.get("reasoner_mode", "thread")).strip().lower()
        if reasoner_mode not in ("thread", "process", "inline"):
            raise ValueError(
                f"runtime.reasoner_mode must be 'thread', 'process', or 'inline', got {reasoner_mode!r}"
            )

        reasoner_engine = str(data.get("reasoner_engine", "auto")).strip().lower()
        if reasoner_engine not in ("auto", "rust", "python", "owlrl"):
            raise ValueError(
                f"runtime.reasoner_engine must be 'auto', 'rust', 'python', or 'owlrl', got {reasoner_engine!r}"
            )

        locale = str(data.get("locale", "zh")).strip().lower()
        if locale not in ("zh", "en"):
            raise ValueError(f"runtime.locale must be 'zh' or 'en', got {locale!r}")

        raw_secret = data.get("receipt_secret")
        receipt_secret = expand_env_placeholders(str(raw_secret), env_map) if raw_secret else None
        if receipt_secret == "":
            receipt_secret = None

        raw_redact = data.get("audit_redact_keys")
        redact_keys = tuple(str(x) for x in raw_redact) if isinstance(raw_redact, list) else None

        raw_session_ttl = data.get("session_ttl_seconds", 1800.0)
        raw_fact_ttl = data.get("default_fact_ttl_seconds")
        return cls(
            store_type=store_type,
            sqlite_path=sqlite_path,
            redis_url=redis_url,
            session_ttl_seconds=float(raw_session_ttl) if raw_session_ttl is not None else None,
            max_sessions=int(data.get("max_sessions", 1024)),
            max_audit_entries=int(data.get("max_audit_entries", 500)),
            default_fact_ttl_seconds=float(raw_fact_ttl) if raw_fact_ttl is not None else None,
            reasoner_mode=reasoner_mode,
            reasoner_engine=reasoner_engine,
            max_inferred_triples=int(data.get("max_inferred_triples", 50_000)),
            max_timeout_ms=int(data.get("max_timeout_ms", 2_000)),
            locale=locale,
            receipt_secret=receipt_secret,
            require_signed_receipt=bool(data.get("require_signed_receipt", False)),
            audit_include_args=bool(data.get("audit_include_args", True)),
            audit_hash_session_id=bool(data.get("audit_hash_session_id", False)),
            audit_redact_keys=redact_keys,
        )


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
    extensions: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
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
        if self.extensions:
            out["extensions"] = self.extensions
        return out


@dataclass
class OntologyProxyConfig:
    """Complete declarative configuration for `onto-mcp-proxy`."""

    proxy_name: str
    origin_id: str
    upstream: UpstreamConfig
    ontologies: list[SidecarOntologySpec] = field(default_factory=list)
    skills: list[SidecarSkillSpec] = field(default_factory=list)
    tool_contracts: dict[str, ToolSemanticContract] = field(default_factory=dict)
    runtime: ProxyRuntimeConfig = field(default_factory=ProxyRuntimeConfig)
    extensions: dict[str, dict[str, Any]] = field(default_factory=dict)
    base_dir: pathlib.Path | None = None
    env_map: dict[str, str] | None = None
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

        raw_runtime = data.get("runtime") or {}
        if not isinstance(raw_runtime, dict):
            raise ValueError("'runtime' must be a JSON object.")
        runtime = ProxyRuntimeConfig.from_dict(raw_runtime, base_dir=anchor, env_map=env_map)

        raw_extensions = data.get("extensions") or {}
        if not isinstance(raw_extensions, dict):
            raise ValueError("'extensions' must be a JSON object keyed by extension name.")
        extensions_map: dict[str, dict[str, Any]] = {}
        for ext_name, ext_cfg in raw_extensions.items():
            if not isinstance(ext_cfg, dict):
                raise ValueError(f"Extension config for '{ext_name}' must be a JSON object.")
            extensions_map[str(ext_name)] = dict(ext_cfg)

        return cls(
            proxy_name=proxy_name,
            origin_id=origin_id,
            upstream=upstream,
            ontologies=ontologies,
            skills=skills,
            tool_contracts=contracts,
            runtime=runtime,
            extensions=extensions_map,
            base_dir=anchor,
            env_map=dict(env_map) if env_map is not None else None,
            source_path=source_path,
        )

    def validate_offline(self) -> ProxyValidationSummary:
        """
        Perform deterministic offline verification of sidecar files, pinned SHA-256 digests,
        SEP normative size/count quotas, skill->ontology references, tool->ontology
        references, and optional rdflib Turtle/SHACL parsing when rdflib is installed.
        """
        from .protocol import verify_pinned_digest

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
            if spec.expected_digest:
                verify_pinned_digest(raw_bytes, spec.expected_digest, uri=spec.uri)
            text = raw_bytes.decode("utf-8")
            raw_tbox_texts[spec.uri] = text

            digest_items: list[ResourceDigestEntry] = [
                ResourceDigestEntry.from_bytes(
                    uri=spec.uri, raw_bytes=raw_bytes, mime_type="text/turtle"
                )
            ]
            for extra_uri, extra_path, extra_digest in spec.extra_files:
                if not extra_path.is_file():
                    raise FileNotFoundError(
                        f"Sidecar ontology bundle file not found for {extra_uri}: {extra_path}"
                    )
                e_bytes = extra_path.read_bytes()
                if extra_digest:
                    verify_pinned_digest(e_bytes, extra_digest, uri=extra_uri)
                mime = "application/ld+json" if extra_uri.endswith(".jsonld") else "text/turtle"
                digest_items.append(
                    ResourceDigestEntry.from_bytes(uri=extra_uri, raw_bytes=e_bytes, mime_type=mime)
                )
                if mime == "text/turtle":
                    raw_tbox_texts[extra_uri] = e_bytes.decode("utf-8")

            segments = spec.uri.rstrip("/").split("/")
            inferred_name = spec.name or (segments[-2] if len(segments) >= 2 else segments[-1])
            entry = OntologyEntry(
                uri=spec.uri,
                metadata=OntologyMetadata(
                    name=inferred_name,
                    ontology_iri=spec.ontology_iri,
                    description=spec.description,
                    version=spec.version,
                ),
                resources=digest_items,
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

        extensions_summary: dict[str, Any] = {}
        if self.extensions:
            from .extension import ExtensionRegistry

            anchor = self.base_dir or (
                self.source_path.parent if self.source_path is not None else pathlib.Path.cwd()
            )
            for ext_name, ext_cfg in self.extensions.items():
                ext_cls = ExtensionRegistry.resolve(ext_name)
                extensions_summary[ext_name] = ext_cls.validate_config(
                    ext_cfg, base_dir=anchor, env_map=self.env_map
                )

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
            extensions=extensions_summary,
        )


def _instantiate_fastmcp_proxy(target: Any, name: str) -> Any:
    """Compatibility bridge supporting FastMCP 3/4 `create_proxy` and FastMCP 2 `FastMCP.as_proxy`."""
    try:
        from fastmcp.server import create_proxy

        return create_proxy(target, name=name)
    except ImportError as exc:
        from fastmcp import FastMCP

        if hasattr(FastMCP, "as_proxy"):
            return FastMCP.as_proxy(target, name=name)
        raise RuntimeError(
            "Installed FastMCP version supports neither `fastmcp.server.create_proxy` nor `FastMCP.as_proxy`."
        ) from exc


def _build_upstream_transport(upstream: UpstreamConfig) -> Any:
    """Construct the FastMCP client transport for `stdio` or `http` upstream servers."""
    if upstream.transport_type == "stdio":
        from fastmcp.client.transports import StdioTransport

        return StdioTransport(
            command=str(upstream.command),
            args=list(upstream.args),
            env=upstream.env or None,
            cwd=upstream.cwd,
        )

    if upstream.headers:
        try:
            from fastmcp.client.transports import StreamableHttpTransport

            return StreamableHttpTransport(url=str(upstream.url), headers=upstream.headers)
        except ImportError:
            pass
    return str(upstream.url)


def _build_workflow_store(
    runtime: ProxyRuntimeConfig,
    sqlite_path_override: str | pathlib.Path | None = None,
    session_ttl_override: float | None = None,
) -> Any:
    from .store import InMemoryWorkflowStore, RedisWorkflowStore, SQLiteWorkflowStore

    effective_ttl = (
        session_ttl_override if session_ttl_override is not None else runtime.session_ttl_seconds
    )
    if sqlite_path_override is not None:
        return SQLiteWorkflowStore(
            db_path=sqlite_path_override,
            session_ttl_seconds=effective_ttl,
            max_sessions=runtime.max_sessions,
            max_audit_entries=runtime.max_audit_entries,
        )
    if runtime.store_type == "sqlite":
        if runtime.sqlite_path is None:
            raise ValueError("runtime.store_type='sqlite' requires 'runtime.sqlite_path'.")
        return SQLiteWorkflowStore(
            db_path=runtime.sqlite_path,
            session_ttl_seconds=effective_ttl,
            max_sessions=runtime.max_sessions,
            max_audit_entries=runtime.max_audit_entries,
        )
    if runtime.store_type == "redis":
        if not runtime.redis_url:
            raise ValueError("runtime.store_type='redis' requires 'runtime.redis_url'.")
        return RedisWorkflowStore(
            redis_url=runtime.redis_url,
            session_ttl_seconds=effective_ttl,
            max_sessions=runtime.max_sessions,
            max_audit_entries=runtime.max_audit_entries,
        )
    return InMemoryWorkflowStore(
        session_ttl_seconds=effective_ttl,
        max_sessions=runtime.max_sessions,
        max_audit_entries=runtime.max_audit_entries,
    )


def build_proxy_server(
    config: OntologyProxyConfig,
    audit_log_path: str | pathlib.Path | None = None,
    upstream_override: Any = None,
    store: Any = None,
    state_db_path: str | pathlib.Path | None = None,
    session_ttl_seconds: float | None = None,
    default_fact_ttl_seconds: float | None = None,
    reasoner_mode: str | None = None,
    reasoner_engine: str | None = None,
    locale: str | None = None,
    audit_include_args: bool | None = None,
    audit_hash_session_id: bool | None = None,
    receipt_secret: str | None = None,
    require_signed_receipt: bool | None = None,
    extensions: list[Any] | None = None,
) -> tuple[Any, Any]:
    """
    Create a live transparent FastMCP proxy server wrapping `config.upstream`
    (or an in-memory `upstream_override` FastMCP instance for testing), mounted
    with sidecar `ontology://` TBoxes, `skill://` SOPs, `_meta` contract injection,
    optional `OntologyExtension` plugins, and `OntologyOverMCPMiddleware` guardrails.
    """
    config.validate_offline()
    from .extension import ExtensionRegistry
    from .provider import OntologyProvider
    from .reasoner import DualCoreTBoxReasoner
    from .store import WorkflowReceiptCodec

    rt = config.runtime
    resolved_store = store or _build_workflow_store(
        rt,
        sqlite_path_override=state_db_path,
        session_ttl_override=session_ttl_seconds,
    )
    resolved_reasoner = DualCoreTBoxReasoner(
        max_inferred_triples=rt.max_inferred_triples,
        max_timeout_ms=rt.max_timeout_ms,
        execution_mode=reasoner_mode or rt.reasoner_mode,
        locale=locale or rt.locale,
        reasoner_engine=reasoner_engine or rt.reasoner_engine,
    )
    eff_secret = receipt_secret if receipt_secret is not None else rt.receipt_secret
    codec = WorkflowReceiptCodec(eff_secret) if eff_secret else None

    target = upstream_override if upstream_override is not None else _build_upstream_transport(config.upstream)
    proxy_mcp = _instantiate_fastmcp_proxy(target, name=config.proxy_name)

    provider = OntologyProvider(
        proxy_mcp,
        origin_id=config.origin_id,
        audit_log_path=audit_log_path,
        store=resolved_store,
        reasoner=resolved_reasoner,
        default_fact_ttl_seconds=(
            default_fact_ttl_seconds
            if default_fact_ttl_seconds is not None
            else rt.default_fact_ttl_seconds
        ),
        receipt_codec=codec,
        require_signed_receipt=(
            require_signed_receipt
            if require_signed_receipt is not None
            else rt.require_signed_receipt
        ),
        audit_redact_keys=frozenset(rt.audit_redact_keys) if rt.audit_redact_keys is not None else None,
        audit_include_args=(
            audit_include_args if audit_include_args is not None else rt.audit_include_args
        ),
        audit_hash_session_id=(
            audit_hash_session_id
            if audit_hash_session_id is not None
            else rt.audit_hash_session_id
        ),
    )

    for onto_spec in config.ontologies:
        files: dict[str, str | bytes] = {onto_spec.uri: onto_spec.path.read_bytes()}
        digests: dict[str, str] = {}
        if onto_spec.expected_digest:
            digests[onto_spec.uri] = onto_spec.expected_digest
        for extra_uri, extra_path, extra_digest in onto_spec.extra_files:
            files[extra_uri] = extra_path.read_bytes()
            if extra_digest:
                digests[extra_uri] = extra_digest

        provider.register_tbox_bundle(
            uri=onto_spec.uri,
            files=files,
            ontology_iri=onto_spec.ontology_iri,
            description=onto_spec.description,
            name=onto_spec.name,
            version=onto_spec.version,
            expected_digests=digests or None,
        )

    for skill_spec in config.skills:
        provider.register_skill_file(uri=skill_spec.uri, file_path=skill_spec.path)

    for contract in config.tool_contracts.values():
        provider.register_overlay_contract(contract)

    anchor = config.base_dir or (
        config.source_path.parent if config.source_path is not None else pathlib.Path.cwd()
    )
    for ext_name, ext_cfg in config.extensions.items():
        ext_cls = ExtensionRegistry.resolve(ext_name)
        ext_instance = ext_cls.from_config(ext_cfg, base_dir=anchor, env_map=config.env_map)
        provider.use(ext_instance)

    for extra_ext in extensions or []:
        provider.use(extra_ext)

    return proxy_mcp, provider
