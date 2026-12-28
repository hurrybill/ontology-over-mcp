"""
Pluggable `KnowledgeGraphExtension` implementing `OntologyExtension`.

Attaches cleanly to any `OntologyProvider` via `provider.use(KnowledgeGraphExtension(...))`
or declaratively via `proxy-config.json`'s `"extensions": {"kg": {...}}` section.
"""

from __future__ import annotations

import pathlib
from typing import Any, Sequence

from fastmcp import Context

from ...extension import OntologyExtension
from .connectors import KnowledgeGraphConnector, build_connector_from_dict
from .planner import OntologyQueryPlanner
from .trust import (
    TRUST_CURATED_KG,
    TRUST_EXTRACTED_KG,
    TRUST_LIVE_AUTHORITATIVE,
    KGSessionLedger,
)

KG_EXTENSION_ID = "io.github.hurrybill/ontology-kg"


class KnowledgeGraphExtension(OntologyExtension):
    """
    Self-contained Ontology over MCP extension connecting external Knowledge Graphs
    and structured data sources with three-tier epistemic trust isolation and
    agent-facing ontology query / backward-chaining goal planning tools.
    """

    name = "kg"
    extension_id = KG_EXTENSION_ID

    def __init__(
        self,
        *,
        connectors: Sequence[KnowledgeGraphConnector] = (),
        register_tools: bool = True,
        auto_pull_on_gate: bool = True,
        tool_prefix: str = "onto_",
    ) -> None:
        self.connectors: list[KnowledgeGraphConnector] = list(connectors)
        self.register_tools = register_tools
        self.auto_pull_on_gate = auto_pull_on_gate
        self.tool_prefix = tool_prefix
        self._provider: Any = None
        self._planner: OntologyQueryPlanner | None = None

    @property
    def planner(self) -> OntologyQueryPlanner:
        if self._planner is None:
            raise RuntimeError("KnowledgeGraphExtension has not been attached to an OntologyProvider yet.")
        return self._planner

    def add_connector(self, connector: KnowledgeGraphConnector) -> KnowledgeGraphExtension:
        self.connectors.append(connector)
        if self._planner is not None:
            self._planner.connectors.append(connector)
        return self

    def capabilities(self) -> dict[str, Any]:
        tool_names = (
            [
                f"{self.tool_prefix}describe_schema",
                f"{self.tool_prefix}query_instances",
                f"{self.tool_prefix}explain_entity",
                f"{self.tool_prefix}plan_goal",
            ]
            if self.register_tools
            else []
        )
        return {
            "trustTiers": [TRUST_LIVE_AUTHORITATIVE, TRUST_CURATED_KG, TRUST_EXTRACTED_KG],
            "connectors": [c.describe() for c in self.connectors],
            "agentTools": tool_names,
            "autoPullOnGate": self.auto_pull_on_gate,
        }

    def on_attach(self, provider: Any) -> None:
        self._provider = provider
        self._planner = OntologyQueryPlanner(
            provider=provider,
            connectors=self.connectors,
            entity_prefix=provider.middleware.lifter.entity_prefix,
        )
        if self.register_tools:
            self._register_agent_tools(provider)

    def _register_agent_tools(self, provider: Any) -> None:
        planner = self.planner
        mw = provider.middleware
        prefix = self.tool_prefix

        @provider.mcp.tool(
            name=f"{prefix}describe_schema",
            description=(
                "Inspect active ontology TBox classes, relations, inverse axioms, "
                "attached knowledge graph connectors, and tool semantic contracts."
            ),
        )
        async def _onto_describe_schema(
            ctx: Context,
            concept: str | None = None,
        ) -> dict[str, Any]:
            wf_key = mw.resolve_workflow_key_from_fastmcp_ctx(ctx)
            async with mw.store.session_lock(wf_key):
                session = await mw.store.get_or_create(wf_key)
                res = await planner.describe_schema(session=session, concept=concept)
                await mw.store.save(wf_key, session)
                return res

        @provider.mcp.tool(
            name=f"{prefix}query_instances",
            description=(
                "Query OWL 2 RL inferred instances of an ontology class across live authoritative facts, "
                "curated knowledge graphs, and advisory LLM-extracted knowledge graphs (with provenance)."
            ),
        )
        async def _onto_query_instances(
            ctx: Context,
            class_name: str,
            filters: dict[str, Any] | None = None,
            entity_ids: list[str] | None = None,
            include_kg: bool = True,
            max_hops: int = 1,
        ) -> dict[str, Any]:
            wf_key = mw.resolve_workflow_key_from_fastmcp_ctx(ctx)
            async with mw.store.session_lock(wf_key):
                session = await mw.store.get_or_create(wf_key)
                ledger = KGSessionLedger.load_from_session(session)
                res = await planner.query_instances(
                    session=session,
                    ledger=ledger,
                    class_name=class_name,
                    filters=filters,
                    entity_ids=entity_ids,
                    include_kg=include_kg,
                    max_hops=max_hops,
                )
                ledger.save_to_session(session)
                await mw.store.save(wf_key, session)
                return res

        @provider.mcp.tool(
            name=f"{prefix}explain_entity",
            description=(
                "Return a 360-degree semantic dossier for an entity: inferred types, live authoritative "
                "state with TTL remaining, curated KG topology, and advisory warnings from extracted KGs."
            ),
        )
        async def _onto_explain_entity(
            ctx: Context,
            entity_id: str,
            include_kg: bool = True,
            max_hops: int = 2,
        ) -> dict[str, Any]:
            wf_key = mw.resolve_workflow_key_from_fastmcp_ctx(ctx)
            async with mw.store.session_lock(wf_key):
                session = await mw.store.get_or_create(wf_key)
                ledger = KGSessionLedger.load_from_session(session)
                res = await planner.explain_entity(
                    session=session,
                    ledger=ledger,
                    entity_id=entity_id,
                    include_kg=include_kg,
                    max_hops=max_hops,
                )
                ledger.save_to_session(session)
                await mw.store.save(wf_key, session)
                return res

        @provider.mcp.tool(
            name=f"{prefix}plan_goal",
            description=(
                "Dry-run SHACL precondition check for a target tool call and synthesize an ordered "
                "prerequisite action plan via backward chaining over tool contracts, plus surface "
                "advisory warnings from attached knowledge graphs."
            ),
        )
        async def _onto_plan_goal(
            ctx: Context,
            target_tool: str,
            arguments: dict[str, Any],
            include_kg: bool = True,
        ) -> dict[str, Any]:
            wf_key = mw.resolve_workflow_key_from_fastmcp_ctx(ctx)
            async with mw.store.session_lock(wf_key):
                session = await mw.store.get_or_create(wf_key)
                ledger = KGSessionLedger.load_from_session(session)
                res = await planner.plan_goal(
                    session=session,
                    ledger=ledger,
                    target_tool=target_tool,
                    arguments=arguments,
                    include_kg=include_kg,
                )
                ledger.save_to_session(session)
                await mw.store.save(wf_key, session)
                return res

    async def contribute_gate_triples(
        self,
        *,
        session: Any,
        tool_name: str,
        args: dict[str, Any],
        contract: Any,
    ) -> list[tuple[Any, Any, Any]]:
        """
        Contribute ONLY explicitly whitelisted `curated_kg` triples (and optional live structured
        SQLite pulls) to the ephemeral gate working graph. `extracted_kg` triples are NEVER returned.
        """
        ledger = KGSessionLedger.load_from_session(session)
        ledger.prune_expired()

        if self.auto_pull_on_gate and self._planner is not None and self.connectors:
            entity_ids = [
                str(args[arg_name])
                for arg_name, binding in contract.arg_bindings.items()
                if binding.node_kind == "iri" and args.get(arg_name) is not None
            ]
            if entity_ids:
                # Only auto-pull curated_kg / live_authoritative connectors during strict gate checks;
                # NEVER auto-pull extracted_kg into the gate path!
                await self._planner.pull_connectors_into_ledger(
                    session=session,
                    ledger=ledger,
                    entity_ids=entity_ids,
                    max_hops=1,
                    tiers=(TRUST_CURATED_KG, TRUST_LIVE_AUTHORITATIVE),
                )
                ledger.save_to_session(session)

        return ledger.gate_eligible_triples()

    @classmethod
    def validate_config(
        cls,
        config: dict[str, Any],
        base_dir: pathlib.Path,
        env_map: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        raw_conns = config.get("connectors") or []
        if not isinstance(raw_conns, list):
            raise ValueError("extensions.kg.connectors must be a list of connector configs.")
        validated_ids: list[str] = []
        for idx, c_cfg in enumerate(raw_conns):
            if not isinstance(c_cfg, dict):
                raise ValueError(f"extensions.kg.connectors[{idx}] must be a JSON object.")
            conn = build_connector_from_dict(c_cfg, base_dir=base_dir, env_map=env_map)
            # Validate local file existence offline
            for attr in ("path", "db_path"):
                p = getattr(conn, attr, None)
                if p is not None and not pathlib.Path(p).is_file():
                    raise FileNotFoundError(
                        f"KG connector {conn.source_id!r} file not found: {p}"
                    )
            validated_ids.append(conn.source_id)

        return {
            "status": "valid",
            "registerTools": bool(config.get("register_tools", True)),
            "autoPullOnGate": bool(config.get("auto_pull_on_gate", True)),
            "connectors": validated_ids,
        }

    @classmethod
    def from_config(
        cls,
        config: dict[str, Any],
        base_dir: pathlib.Path,
        env_map: dict[str, str] | None = None,
    ) -> KnowledgeGraphExtension:
        connectors = [
            build_connector_from_dict(c_cfg, base_dir=base_dir, env_map=env_map)
            for c_cfg in (config.get("connectors") or [])
        ]
        return cls(
            connectors=connectors,
            register_tools=bool(config.get("register_tools", True)),
            auto_pull_on_gate=bool(config.get("auto_pull_on_gate", True)),
            tool_prefix=str(config.get("tool_prefix", "onto_")),
        )
