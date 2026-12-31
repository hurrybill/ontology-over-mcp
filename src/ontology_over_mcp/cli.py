"""
Command-Line Interface (`onto-mcp-proxy`) for Zero-Intrusion Transparent MCP Ontology Guardrails.

Subcommands:
- `onto-mcp-proxy compile`  : Compile concise YAML or `SKILL.md` ```ontology-guard block into `.ttl` + `proxy-config.json`.
- `onto-mcp-proxy init`     : Generate starter `proxy-config.json` & sample pure-TBox `.ttl`.
- `onto-mcp-proxy validate` : Offline check of proxy config, TBox SHA-256 manifest, quotas, and contract links.
- `onto-mcp-proxy serve`    : Run transparent proxy gateway (`stdio`, `http`, or `sse`) with stderr-only logging.
"""

from __future__ import annotations

import argparse
import json
import pathlib
import sys
from typing import Sequence

from .proxy import OntologyProxyConfig, build_proxy_server

STARTER_TBOX_TTL = """@prefix ex:   <http://example.org/ontology-over-mcp/domain#> .
@prefix owl:  <http://www.w3.org/2002/07/owl#> .
@prefix rdf:  <http://www.w3.org/1999/02/22-rdf-syntax-ns#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix sh:   <http://www.w3.org/ns/shacl#> .
@prefix xsd:  <http://www.w3.org/2001/XMLSchema#> .

ex:VerifiedResource a owl:Class .
ex:WriteInvocation  a owl:Class .
ex:targetResource   a owl:ObjectProperty .

ex:WritePreconditionShape
    a sh:NodeShape ;
    sh:targetClass ex:WriteInvocation ;
    sh:property [
        sh:path ex:targetResource ;
        sh:minCount 1 ;
        sh:class ex:VerifiedResource ;
        sh:message "[Ontology Gate] Target resource has not been verified yet. Run inspect_resource first." ;
    ] .
"""

STARTER_CONFIG: dict[str, object] = {
    "proxy_name": "OntoGuard-ThirdParty-Proxy",
    "origin_id": "third-party-upstream",
    "upstream": {
        "type": "stdio",
        "command": "python",
        "args": ["-c", "raise SystemExit('Configure a trusted upstream in proxy-config.json first.')"],
        "env": {},
    },
    "ontologies": [
        {
            "uri": "ontology://domain/core/tbox.ttl",
            "path": "./ontologies/core/tbox.ttl",
            "ontology_iri": "http://example.org/ontology-over-mcp/domain#",
            "description": "Sidecar pure-TBox axioms and SHACL closed-world precondition shapes",
            "version": "1.0.0",
        }
    ],
    "skills": [],
    "tool_contracts": {
        "inspect_resource": {
            "requiredOntologies": ["ontology://domain/core/tbox.ttl"],
            "postconditionEffect": {
                "format": "declarative-path-v1",
                "rootIdField": "id",
                "rootStaticTypes": ["http://example.org/ontology-over-mcp/domain#VerifiedResource"],
            },
        },
        "mutate_resource": {
            "requiredOntologies": ["ontology://domain/core/tbox.ttl"],
            "precondition": {
                "invocationClass": "http://example.org/ontology-over-mcp/domain#WriteInvocation",
                "targetShape": "http://example.org/ontology-over-mcp/domain#WritePreconditionShape",
                "argBindings": {
                    "id": {
                        "predicate": "http://example.org/ontology-over-mcp/domain#targetResource",
                        "nodeKind": "iri",
                    }
                },
            },
        },
    },
}


def _cmd_compile(args: argparse.Namespace) -> int:
    from .compiler import compile_guard_source

    in_path = pathlib.Path(args.input).resolve()
    if not in_path.is_file():
        print(f"[onto-mcp-proxy] Error: Input file not found: {in_path}", file=sys.stderr)
        return 1

    out_dir = pathlib.Path(args.out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    is_md = in_path.suffix.lower() in (".md", ".markdown")
    try:
        raw_text = in_path.read_text(encoding="utf-8")
        artifacts = compile_guard_source(
            raw_text,
            is_markdown=is_md,
            strip_guard_fence=bool(args.strip_fence),
        )
    except Exception as exc:
        print(f"[onto-mcp-proxy] Compilation failed: {exc}", file=sys.stderr)
        return 1

    tbox_out = out_dir / "tbox.ttl"
    tbox_out.write_text(artifacts.turtle_tbox, encoding="utf-8")

    skill_rel: str | None = None
    skill_uri: str | None = None
    if artifacts.annotated_skill_md is not None:
        skill_out = out_dir / "SKILL.md"
        skill_out.write_text(artifacts.annotated_skill_md, encoding="utf-8")
        skill_rel = "./SKILL.md"
        s_name = artifacts.skill_name or "compiled-skill"
        skill_uri = f"skill://{s_name}/SKILL.md"

    proxy_cfg_dict = artifacts.build_proxy_config_dict(
        tbox_rel_path="./tbox.ttl",
        skill_rel_path=skill_rel,
        skill_uri=skill_uri,
        upstream_cmd=args.upstream_cmd,
        upstream_url=args.upstream_url,
        proxy_name=args.proxy_name,
        origin_id=args.origin_id,
    )
    cfg_out = out_dir / "proxy-config.json"
    cfg_out.write_text(
        json.dumps(proxy_cfg_dict, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    # Self-verify compiled bundle immediately via offline validator
    try:
        loaded_cfg = OntologyProxyConfig.from_file(cfg_out)
        summary = loaded_cfg.validate_offline()
    except Exception as exc:
        print(f"[onto-mcp-proxy] Post-compile verification failed: {exc}", file=sys.stderr)
        return 1

    res0 = summary.ontologies_manifest["ontologies"][0]["resources"][0]
    print(f"[onto-mcp-proxy] Compiled successfully -> {out_dir}")
    print(f"  - Pure TBox (.ttl) : {tbox_out} ({res0['size']} bytes | {res0['digest'][:23]}...)")
    if skill_rel:
        print(f"  - Linked SKILL.md  : {out_dir / 'SKILL.md'} ({skill_uri})")
    print(f"  - Proxy Config     : {cfg_out} (guarded tools: {', '.join(summary.guarded_tools)})")
    return 0


def _cmd_init(args: argparse.Namespace) -> int:
    out_dir = pathlib.Path(args.dir).resolve()
    config_file = out_dir / args.filename
    tbox_file = out_dir / "ontologies/core/tbox.ttl"

    if config_file.exists() and not args.force:
        print(
            f"[onto-mcp-proxy] Error: Config already exists ({config_file}). Pass --force to overwrite.",
            file=sys.stderr,
        )
        return 1

    tbox_file.parent.mkdir(parents=True, exist_ok=True)
    if not tbox_file.exists() or args.force:
        tbox_file.write_text(STARTER_TBOX_TTL, encoding="utf-8")

    config_file.write_text(
        json.dumps(STARTER_CONFIG, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"[onto-mcp-proxy] Generated proxy scaffold:\n  - Config : {config_file}\n  - TBox   : {tbox_file}")
    return 0


def _cmd_validate(args: argparse.Namespace) -> int:
    try:
        cfg = OntologyProxyConfig.from_file(args.config)
        summary = cfg.validate_offline()
    except Exception as exc:
        print(f"[onto-mcp-proxy] Validation failed: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(summary.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(f"[onto-mcp-proxy] Configuration valid: {summary.proxy_name} (origin={summary.origin_id})")
        print(f"  - Upstream ({summary.upstream_type}): {summary.upstream_target}")
        print(f"  - Mounted TBoxes: {len(summary.ontologies_manifest['ontologies'])}")
        for entry in summary.ontologies_manifest["ontologies"]:
            res0 = entry["resources"][0]
            print(f"    * {entry['uri']} ({res0['size']} bytes | {res0['digest'][:23]}...)")
        print(f"  - Guarded tools ({len(summary.guarded_tools)}): {', '.join(summary.guarded_tools)}")
        if summary.skill_imports:
            print(f"  - Skill imports: {summary.skill_imports}")
        print(
            f"  - Turtle syntax check: {'passed (rdflib)' if summary.rdf_syntax_verified else 'skipped (rdflib not installed; manifest & references verified)'}"
        )
    return 0


def _cmd_serve(args: argparse.Namespace) -> int:
    # CRITICAL: Never print to stdout in `serve` because stdio MCP uses stdout for JSON-RPC frames!
    try:
        cfg = OntologyProxyConfig.from_file(args.config)
        proxy_mcp, provider = build_proxy_server(
            cfg,
            audit_log_path=args.audit_log,
            state_db_path=args.state_db,
            session_ttl_seconds=args.session_ttl,
            default_fact_ttl_seconds=args.fact_ttl,
            reasoner_mode=args.reasoner_mode,
            reasoner_engine=args.reasoner_engine,
            locale=args.locale,
            audit_include_args=False if args.redact_args else None,
            audit_hash_session_id=True if args.hash_session_id else None,
        )
    except Exception as exc:
        print(f"[onto-mcp-proxy] Startup failed: {exc}", file=sys.stderr)
        return 1

    print(
        f"[onto-mcp-proxy] Guardrail gateway active: {cfg.proxy_name} "
        f"(origin={cfg.origin_id}, transport={args.transport}, "
        f"ontologies={len(cfg.ontologies)}, guarded_tools={len(provider.contracts)}, "
        f"reasoner_mode={provider.middleware.reasoner.execution_mode}, "
        f"reasoner_engine={provider.middleware.reasoner.reasoner_engine}, "
        f"locale={provider.middleware.reasoner.locale})",
        file=sys.stderr,
    )
    if args.audit_log:
        print(f"[onto-mcp-proxy] Provenance audit log: {pathlib.Path(args.audit_log).resolve()}", file=sys.stderr)
    if args.state_db:
        print(f"[onto-mcp-proxy] Durable SQLite workflow store: {pathlib.Path(args.state_db).resolve()}", file=sys.stderr)

    run_kwargs: dict[str, object] = {"transport": args.transport}
    if args.transport in ("http", "sse", "streamable-http"):
        run_kwargs["host"] = args.host
        run_kwargs["port"] = args.port
        if args.stateless_http and args.transport in ("http", "streamable-http"):
            run_kwargs["stateless_http"] = True

    proxy_mcp.run(**run_kwargs)
    return 0


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="onto-mcp-proxy",
        description="Ontology over MCP (io.github.hurrybill/ontology) Compiler & Zero-Intrusion Proxy CLI",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_cmp = sub.add_parser(
        "compile",
        help="Compile concise YAML or SKILL.md ```ontology-guard block into OWL 2 RL + SHACL (.ttl) & proxy-config.json",
    )
    p_cmp.add_argument("-i", "--input", required=True, help="Path to SKILL.md or standalone .yaml/.yml spec")
    p_cmp.add_argument("-o", "--out-dir", required=True, help="Output directory for compiled tbox.ttl & proxy-config.json")
    target = p_cmp.add_mutually_exclusive_group(required=True)
    target.add_argument("--upstream-cmd", help="Upstream stdio command and arguments")
    target.add_argument("--upstream-url", help="Upstream HTTP MCP URL")
    p_cmp.add_argument("--proxy-name", default=None, help="Optional display name for generated proxy server")
    p_cmp.add_argument("--origin-id", default=None, help="Optional origin namespace ID for TBox/ABox isolation")
    p_cmp.add_argument("--strip-fence", action="store_true", help="Strip ```ontology-guard block from emitted SKILL.md")
    p_cmp.set_defaults(func=_cmd_compile)

    p_init = sub.add_parser("init", help="Scaffold a starter proxy-config.json and sample TBox")
    p_init.add_argument("--dir", default=".", help="Target directory (default: current directory)")
    p_init.add_argument("--filename", default="proxy-config.json", help="Config filename (default: proxy-config.json)")
    p_init.add_argument("--force", action="store_true", help="Overwrite existing files")
    p_init.set_defaults(func=_cmd_init)

    p_val = sub.add_parser("validate", help="Offline check of proxy config, TBox manifest sizes, syntax, and bindings")
    p_val.add_argument("-c", "--config", required=True, help="Path to proxy-config.json")
    p_val.add_argument("--json", action="store_true", help="Emit validation report & ontologies/list manifest as JSON")
    p_val.set_defaults(func=_cmd_validate)

    p_srv = sub.add_parser("serve", help="Launch transparent ontology guardrail proxy gateway")
    p_srv.add_argument("-c", "--config", required=True, help="Path to proxy-config.json")
    p_srv.add_argument(
        "-t",
        "--transport",
        default="stdio",
        choices=["stdio", "http", "sse", "streamable-http"],
        help="Downstream MCP transport (default: stdio)",
    )
    p_srv.add_argument("--host", default="127.0.0.1", help="Bind host for HTTP/SSE (default: 127.0.0.1)")
    p_srv.add_argument("--port", type=int, default=8765, help="Bind port for HTTP/SSE (default: 8765)")
    p_srv.add_argument("--stateless-http", action="store_true", help="Run HTTP transport in stateless mode (SEP-2575)")
    p_srv.add_argument("--audit-log", default=None, help="Append-only .jsonl path for execution provenance traces")
    p_srv.add_argument("--state-db", default=None, help="SQLite file path for persistent stateless workflow state")
    p_srv.add_argument("--session-ttl", type=float, default=None, help="Idle workflow session TTL in seconds")
    p_srv.add_argument("--fact-ttl", type=float, default=None, help="Default per-fact TTL in seconds")
    p_srv.add_argument(
        "--reasoner-mode",
        default=None,
        choices=["thread", "process", "inline"],
        help="Reasoning isolation mode (default: thread; 'process' uses killable subprocess timeout)",
    )
    p_srv.add_argument(
        "--reasoner-engine",
        default=None,
        choices=["auto", "rust", "python", "owlrl"],
        help="Reasoning backend engine (default: auto = Rust GIL-free kernel -> Python compiled -> owlrl)",
    )
    p_srv.add_argument("--locale", default=None, choices=["zh", "en"], help="Diagnostic error language (default: zh)")
    p_srv.add_argument("--redact-args", action="store_true", help="Omit raw tool argument values from JSONL audit logs")
    p_srv.add_argument("--hash-session-id", action="store_true", help="SHA-256 hash session/workflow IDs in audit logs")
    p_srv.set_defaults(func=_cmd_serve)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
