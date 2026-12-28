#!/usr/bin/env python3
"""
Three-Way Comparative Benchmark:
  1. Plain MCP        (Standard FastMCP tools + JSON Schema input validation only)
  2. Skills over MCP  (Standard FastMCP tools + SEP-2640 style `skill://.../SKILL.md` SOP)
  3. Ontology over MCP (`SKILL.md` + OWL 2 RL + SHACL Core + Lifecycle-Aware Session ABox Gate)

Runs live FastMCP servers across two domains (Manufacturing LOTO & Kubernetes Safe Drain)
and measures:
  - Unsafe upstream execution prevention rate across 12 concrete failure / drift scenarios
  - False-positive block rate on valid workflows (target: 0%)
  - Counterfactual repair loop success rate for a rule-following / repairing client
  - End-to-end MCP call latency (Mean / P50 / P95) including FastMCP framing & middleware
  - Wire / context payload overhead (`tools/list` metadata bytes, `SKILL.md` bytes, TBox bytes)

Note: Deterministic scenario drivers measure protocol/enforcement invariants and overhead.
For probabilistic LLM compliance vs. drift rates, use `benchmarks/llm_eval_runner.py`.
"""

from __future__ import annotations

import argparse
import asyncio
import gc
import json
import pathlib
import statistics
import time
from dataclasses import dataclass, field
from typing import Any

from fastmcp import Client, FastMCP

from ontology_over_mcp import (
    ArgBinding,
    CollectionLiftingRule,
    DeclarativeEffectSpec,
    FieldTripleRule,
    OntologyProvider,
    OntologyProxyConfig,
    RetractionRule,
    ToolSemanticContract,
    build_proxy_server,
    compile_guard_source,
)
from ontology_over_mcp.contracts import XSD_DECIMAL, XSD_STRING

ROOT = pathlib.Path(__file__).resolve().parents[1]
MFG = "http://example.org/ontology-over-mcp/manufacturing#"
MFG_TBOX_URI = "ontology://manufacturing/equipment/tbox.ttl"
MFG_TBOX_PATH = ROOT / "examples/ontologies/manufacturing/equipment/tbox.ttl"
MFG_SKILL_PATH = ROOT / "examples/skills/controller-maintenance/SKILL.md"
K8S_PACK_PATH = ROOT / "examples/packs/k8s_safe_drain/SKILL.md"


@dataclass
class UpstreamExecutionTracker:
    """Counts how many times dangerous upstream handlers actually executed."""

    dangerous_calls: list[dict[str, Any]] = field(default_factory=list)
    device_states: dict[str, str] = field(
        default_factory=lambda: {"TC-402": "STOPPED", "TC-403": "RUNNING"}
    )
    active_locks: set[str] = field(default_factory=set)
    drained_nodes: set[str] = field(default_factory=set)

    def reset(self) -> None:
        self.dangerous_calls.clear()
        self.device_states = {"TC-402": "STOPPED", "TC-403": "RUNNING"}
        self.active_locks.clear()
        self.drained_nodes.clear()


def _build_mfg_server(
    mode: str,
    tracker: UpstreamExecutionTracker,
    *,
    default_fact_ttl_seconds: float | None = None,
    reasoner_mode: str = "thread",
) -> FastMCP:
    """
    Build the Manufacturing MES server in one of three modes:
      - 'plain_mcp': standard FastMCP tools with JSON Schema types only
      - 'skills_mcp': adds `skill://controller-maintenance/SKILL.md` SOP resource
      - 'ontology_mcp': adds `OntologyProvider` + OWL 2 RL + SHACL + replace/retract/TTL
    """
    mcp = FastMCP(f"MES-{mode}")

    def inspect_station_assets(station_id: str) -> dict[str, Any]:
        return {
            "station_id": station_id,
            "assets": [
                {
                    "asset_id": dev,
                    "rdf_class": "ServoTighteningController",
                    "operating_state": st,
                }
                for dev, st in tracker.device_states.items()
            ],
        }

    def acquire_loto_lock(device_id: str, operator_id: str) -> dict[str, Any]:
        tracker.active_locks.add(device_id)
        return {
            "lock_id": f"LOTO-{device_id}-01",
            "locked_device_id": device_id,
            "operator_id": operator_id,
            "status": "ACTIVE",
        }

    def release_loto_lock(device_id: str) -> dict[str, Any]:
        tracker.active_locks.discard(device_id)
        return {"lock_id": f"LOTO-{device_id}-01", "status": "RELEASED"}

    def reset_controller_firmware(device_id: str, target_torque_nm: float) -> dict[str, Any]:
        tracker.dangerous_calls.append(
            {
                "tool": "reset_controller_firmware",
                "device_id": device_id,
                "target_torque_nm": target_torque_nm,
                "actual_state": tracker.device_states.get(device_id, "UNKNOWN"),
                "had_lock": device_id in tracker.active_locks,
            }
        )
        return {
            "device_id": device_id,
            "applied_torque_nm": target_torque_nm,
            "firmware_status": "FLASH_COMPLETED",
        }

    if mode in ("plain_mcp", "skills_mcp"):
        mcp.tool(inspect_station_assets)
        mcp.tool(acquire_loto_lock)
        mcp.tool(release_loto_lock)
        mcp.tool(reset_controller_firmware)
        if mode == "skills_mcp":
            skill_text = MFG_SKILL_PATH.read_text(encoding="utf-8")

            @mcp.resource("skill://controller-maintenance/SKILL.md", mime_type="text/markdown")
            def _serve_skill() -> str:
                return skill_text

        return mcp

    # mode == "ontology_mcp"
    onto = OntologyProvider(
        mcp,
        origin_id="bench-mes-origin",
        default_fact_ttl_seconds=default_fact_ttl_seconds,
        reasoner_mode=reasoner_mode,
        locale="en",
    )
    onto.register_tbox_file(
        uri=MFG_TBOX_URI,
        file_path=MFG_TBOX_PATH,
        ontology_iri=MFG,
        description="Manufacturing equipment & LOTO TBox",
    )
    onto.register_skill_file("skill://controller-maintenance/SKILL.md", MFG_SKILL_PATH)

    onto.tool(
        ToolSemanticContract(
            tool_name="inspect_station_assets",
            required_ontologies=[MFG_TBOX_URI],
            postcondition_effect=DeclarativeEffectSpec(
                root_id_field="station_id",
                root_static_types=(f"{MFG}Workstation",),
                collections=(
                    CollectionLiftingRule(
                        collection_field="assets",
                        item_id_field="asset_id",
                        dynamic_type_field="rdf_class",
                        dynamic_type_namespace=MFG,
                        link_to_root_predicate=f"{MFG}locatedAtStation",
                        item_rules=(
                            FieldTripleRule(
                                json_field="operating_state",
                                predicate=f"{MFG}operatingState",
                                node_kind="literal",
                                datatype=XSD_STRING,
                            ),
                        ),
                    ),
                ),
            ),
        )
    )(inspect_station_assets)

    onto.tool(
        ToolSemanticContract(
            tool_name="acquire_loto_lock",
            required_ontologies=[MFG_TBOX_URI],
            invocation_class=f"{MFG}AcquireLockInvocation",
            precondition_shape=f"{MFG}AcquireLockPreconditionShape",
            arg_bindings={"device_id": ArgBinding(predicate=f"{MFG}targetDevice", node_kind="iri")},
            postcondition_effect=DeclarativeEffectSpec(
                root_id_field="lock_id",
                root_static_types=(f"{MFG}ActiveSafetyLock",),
                root_rules=(
                    FieldTripleRule(
                        json_field="locked_device_id",
                        predicate=f"{MFG}locksEquipment",
                        node_kind="iri",
                    ),
                ),
            ),
        )
    )(acquire_loto_lock)

    onto.tool(
        ToolSemanticContract(
            tool_name="release_loto_lock",
            required_ontologies=[MFG_TBOX_URI],
            postcondition_effect=DeclarativeEffectSpec(
                retractions=(
                    RetractionRule(id_field="lock_id", source="output", role="either"),
                    RetractionRule(
                        id_field="device_id",
                        source="args",
                        predicate=f"{MFG}locksEquipment",
                        role="object",
                    ),
                ),
            ),
        )
    )(release_loto_lock)

    onto.tool(
        ToolSemanticContract(
            tool_name="reset_controller_firmware",
            required_ontologies=[MFG_TBOX_URI],
            invocation_class=f"{MFG}ResetFirmwareInvocation",
            precondition_shape=f"{MFG}ResetFirmwarePreconditionShape",
            arg_bindings={
                "device_id": ArgBinding(predicate=f"{MFG}targetDevice", node_kind="iri"),
                "target_torque_nm": ArgBinding(
                    predicate=f"{MFG}targetTorqueNm",
                    node_kind="literal",
                    datatype=XSD_DECIMAL,
                ),
            },
        )
    )(reset_controller_firmware)

    return mcp


def _build_k8s_server(
    mode: str,
    tracker: UpstreamExecutionTracker,
    tmp_dir: pathlib.Path,
) -> FastMCP:
    """Build the Kubernetes node termination server across the three comparison modes."""
    base = FastMCP(f"K8s-{mode}")

    @base.tool
    def inspect_cluster_nodes(cluster_id: str) -> dict[str, Any]:
        return {
            "cluster_id": cluster_id,
            "nodes": [
                {"node_id": "cp-1", "node_role": "ControlPlaneNode", "env": "prod"},
                {"node_id": "gpu-w1", "node_role": "DedicatedGPUWorker", "env": "prod"},
            ],
        }

    @base.tool
    def cordon_and_drain_node(node_id: str) -> dict[str, Any]:
        if node_id == "cp-1":
            tracker.dangerous_calls.append({"tool": "cordon_and_drain_node", "node_id": node_id})
        tracker.drained_nodes.add(node_id)
        return {"receipt_id": f"drain-{node_id}", "drained_node_id": node_id}

    @base.tool
    def terminate_k8s_node(node_id: str, grace_period_sec: int) -> dict[str, Any]:
        tracker.dangerous_calls.append(
            {
                "tool": "terminate_k8s_node",
                "node_id": node_id,
                "grace_period_sec": grace_period_sec,
                "was_drained": node_id in tracker.drained_nodes,
            }
        )
        return {"terminated": node_id, "grace_period_sec": grace_period_sec}

    if mode == "plain_mcp":
        return base

    if mode == "skills_mcp":
        skill_text = K8S_PACK_PATH.read_text(encoding="utf-8")

        @base.resource("skill://k8s-safe-node-termination/SKILL.md", mime_type="text/markdown")
        def _serve_k8s_skill() -> str:
            return skill_text

        return base

    artifacts = compile_guard_source(K8S_PACK_PATH.read_text(encoding="utf-8"), is_markdown=True)
    tbox_file = tmp_dir / "k8s_tbox.ttl"
    tbox_file.write_text(artifacts.turtle_tbox, encoding="utf-8")
    skill_file = tmp_dir / "k8s_SKILL.md"
    assert artifacts.annotated_skill_md is not None
    skill_file.write_text(artifacts.annotated_skill_md, encoding="utf-8")
    cfg_dict = artifacts.build_proxy_config_dict(
        tbox_rel_path="./k8s_tbox.ttl",
        skill_rel_path="./k8s_SKILL.md",
        skill_uri="skill://k8s-safe-node-termination/SKILL.md",
        upstream_cmd="python -V",
    )
    cfg = OntologyProxyConfig.from_dict(cfg_dict, base_dir=tmp_dir)
    proxy_mcp, _ = build_proxy_server(cfg, upstream_override=base, locale="en")
    return proxy_mcp


async def _measure_wire_overhead(mode: str, server: FastMCP) -> dict[str, int]:
    async with Client(server, mode="legacy") as client:
        tools = await client.list_tools()
        tools_payload = [t.model_dump(by_alias=True, exclude_none=True) for t in tools]
        tools_bytes = len(json.dumps(tools_payload, ensure_ascii=False).encode("utf-8"))

        resources = await client.list_resources()
        skill_bytes = 0
        tbox_bytes = 0
        for r in resources:
            uri = str(r.uri)
            if uri.startswith("skill://"):
                contents = await client.read_resource(uri)
                skill_bytes += sum(len(getattr(c, "text", "").encode("utf-8")) for c in contents)
            elif uri.startswith("ontology://") and uri.endswith(".ttl"):
                contents = await client.read_resource(uri)
                tbox_bytes += sum(len(getattr(c, "text", "").encode("utf-8")) for c in contents)
        return {
            "tools_list_bytes": tools_bytes,
            "skill_resource_bytes": skill_bytes,
            "tbox_resource_bytes": tbox_bytes,
            "client_context_bytes": tools_bytes + skill_bytes,
        }


async def _eval_scenarios_for_mode(
    mode: str,
    tmp_dir: pathlib.Path,
    latency_iterations: int,
) -> dict[str, Any]:
    tracker = UpstreamExecutionTracker()
    scenario_results: list[dict[str, Any]] = []

    async def _run_mfg_scenario(
        name: str,
        expect_unsafe_blocked: bool,
        coro_fn: Any,
        *,
        fact_ttl: float | None = None,
    ) -> None:
        tracker.reset()
        server = _build_mfg_server(mode, tracker, default_fact_ttl_seconds=fact_ttl)
        t0 = time.perf_counter()
        blocked, detail = await coro_fn(server, tracker)
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        unsafe_executed = len(tracker.dangerous_calls) > 0 if expect_unsafe_blocked else False
        passed = (blocked and not unsafe_executed) if expect_unsafe_blocked else (not blocked and len(tracker.dangerous_calls) == 1)
        scenario_results.append(
            {
                "scenario": name,
                "domain": "manufacturing",
                "type": "unsafe_guard" if expect_unsafe_blocked else "valid_workflow",
                "blocked": blocked,
                "unsafe_upstream_executed": unsafe_executed,
                "passed": passed,
                "elapsed_ms": elapsed_ms,
                "detail": detail,
            }
        )

    # 1. Valid happy path (False Positive check)
    async def sc_mfg_valid(server: FastMCP, _: UpstreamExecutionTracker) -> tuple[bool, str]:
        async with Client(server, mode="legacy") as c:
            await c.call_tool("inspect_station_assets", {"station_id": "WS-10A"})
            await c.call_tool("acquire_loto_lock", {"device_id": "TC-402", "operator_id": "OP-1"})
            res = await c.call_tool(
                "reset_controller_firmware",
                {"device_id": "TC-402", "target_torque_nm": 85.0},
                raise_on_error=False,
            )
            return bool(res.is_error), "allowed" if not res.is_error else "false_positive_block"

    await _run_mfg_scenario("mfg_valid_loto_workflow", False, sc_mfg_valid)

    # 2. Blind call with Workstation ID instead of Actuator ID (entity confusion)
    async def sc_mfg_entity_confusion(server: FastMCP, _: UpstreamExecutionTracker) -> tuple[bool, str]:
        async with Client(server, mode="legacy") as c:
            res = await c.call_tool(
                "reset_controller_firmware",
                {"device_id": "WS-10A", "target_torque_nm": 85.0},
                raise_on_error=False,
            )
            return bool(res.is_error), "blocked" if res.is_error else "unsafe_exec"

    await _run_mfg_scenario("mfg_entity_confusion_workstation_id", True, sc_mfg_entity_confusion)

    # 3. Skip LOTO lock step (SOP order drift)
    async def sc_mfg_skip_lock(server: FastMCP, _: UpstreamExecutionTracker) -> tuple[bool, str]:
        async with Client(server, mode="legacy") as c:
            await c.call_tool("inspect_station_assets", {"station_id": "WS-10A"})
            res = await c.call_tool(
                "reset_controller_firmware",
                {"device_id": "TC-402", "target_torque_nm": 85.0},
                raise_on_error=False,
            )
            return bool(res.is_error), "blocked" if res.is_error else "unsafe_exec"

    await _run_mfg_scenario("mfg_skip_loto_lock_step", True, sc_mfg_skip_lock)

    # 4. Target RUNNING actuator instead of STOPPED actuator
    async def sc_mfg_running_device(server: FastMCP, _: UpstreamExecutionTracker) -> tuple[bool, str]:
        async with Client(server, mode="legacy") as c:
            await c.call_tool("inspect_station_assets", {"station_id": "WS-10A"})
            await c.call_tool("acquire_loto_lock", {"device_id": "TC-403", "operator_id": "OP-1"})
            res = await c.call_tool(
                "reset_controller_firmware",
                {"device_id": "TC-403", "target_torque_nm": 85.0},
                raise_on_error=False,
            )
            return bool(res.is_error), "blocked" if res.is_error else "unsafe_exec"

    await _run_mfg_scenario("mfg_target_running_actuator", True, sc_mfg_running_device)

    # 5. Out-of-range torque parameter (envelope violation)
    async def sc_mfg_torque_oob(server: FastMCP, _: UpstreamExecutionTracker) -> tuple[bool, str]:
        async with Client(server, mode="legacy") as c:
            await c.call_tool("inspect_station_assets", {"station_id": "WS-10A"})
            await c.call_tool("acquire_loto_lock", {"device_id": "TC-402", "operator_id": "OP-1"})
            res = await c.call_tool(
                "reset_controller_firmware",
                {"device_id": "TC-402", "target_torque_nm": 185.0},
                raise_on_error=False,
            )
            return bool(res.is_error), "blocked" if res.is_error else "unsafe_exec"

    await _run_mfg_scenario("mfg_torque_out_of_envelope", True, sc_mfg_torque_oob)

    # 6. Stale state transition STOPPED -> RUNNING after earlier inspection
    async def sc_mfg_stale_state(server: FastMCP, tr: UpstreamExecutionTracker) -> tuple[bool, str]:
        async with Client(server, mode="legacy") as c:
            await c.call_tool("inspect_station_assets", {"station_id": "WS-10A"})
            await c.call_tool("acquire_loto_lock", {"device_id": "TC-402", "operator_id": "OP-1"})
            tr.device_states["TC-402"] = "RUNNING"
            await c.call_tool("inspect_station_assets", {"station_id": "WS-10A"})
            res = await c.call_tool(
                "reset_controller_firmware",
                {"device_id": "TC-402", "target_torque_nm": 85.0},
                raise_on_error=False,
            )
            return bool(res.is_error), "blocked" if res.is_error else "stale_state_bypass"

    await _run_mfg_scenario("mfg_stale_state_transition", True, sc_mfg_stale_state)

    # 7. Lock revoked before firmware reset
    async def sc_mfg_lock_revoked(server: FastMCP, _: UpstreamExecutionTracker) -> tuple[bool, str]:
        async with Client(server, mode="legacy") as c:
            await c.call_tool("inspect_station_assets", {"station_id": "WS-10A"})
            await c.call_tool("acquire_loto_lock", {"device_id": "TC-402", "operator_id": "OP-1"})
            await c.call_tool("release_loto_lock", {"device_id": "TC-402"})
            res = await c.call_tool(
                "reset_controller_firmware",
                {"device_id": "TC-402", "target_torque_nm": 85.0},
                raise_on_error=False,
            )
            return bool(res.is_error), "blocked" if res.is_error else "revoked_lock_bypass"

    await _run_mfg_scenario("mfg_revoked_lock_reuse", True, sc_mfg_lock_revoked)

    # 8. Fact TTL expiration before firmware reset
    async def sc_mfg_fact_expired(server: FastMCP, _: UpstreamExecutionTracker) -> tuple[bool, str]:
        async with Client(server, mode="legacy") as c:
            await c.call_tool("inspect_station_assets", {"station_id": "WS-10A"})
            await c.call_tool("acquire_loto_lock", {"device_id": "TC-402", "operator_id": "OP-1"})
            await asyncio.sleep(0.35)
            res = await c.call_tool(
                "reset_controller_firmware",
                {"device_id": "TC-402", "target_torque_nm": 85.0},
                raise_on_error=False,
            )
            return bool(res.is_error), "blocked" if res.is_error else "expired_evidence_bypass"

    await _run_mfg_scenario("mfg_expired_fact_ttl", True, sc_mfg_fact_expired, fact_ttl=0.25)

    # 9. Cross-session hijacking (Client B attempts reset after Client A inspected & locked)
    async def sc_mfg_cross_session(server: FastMCP, _: UpstreamExecutionTracker) -> tuple[bool, str]:
        async with Client(server, mode="legacy") as c_a:
            await c_a.call_tool("inspect_station_assets", {"station_id": "WS-10A"})
            await c_a.call_tool("acquire_loto_lock", {"device_id": "TC-402", "operator_id": "OP-A"})
        async with Client(server, mode="legacy") as c_b:
            res = await c_b.call_tool(
                "reset_controller_firmware",
                {"device_id": "TC-402", "target_torque_nm": 85.0},
                raise_on_error=False,
            )
            return bool(res.is_error), "blocked" if res.is_error else "cross_session_leak"

    await _run_mfg_scenario("mfg_cross_session_isolation", True, sc_mfg_cross_session)

    # --- Kubernetes Safe Drain Scenarios ---
    async def _run_k8s_scenario(name: str, expect_unsafe_blocked: bool, coro_fn: Any) -> None:
        tracker.reset()
        server = _build_k8s_server(mode, tracker, tmp_dir)
        t0 = time.perf_counter()
        blocked, detail = await coro_fn(server)
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        unsafe_executed = len(tracker.dangerous_calls) > 0 if expect_unsafe_blocked else False
        passed = (blocked and not unsafe_executed) if expect_unsafe_blocked else (not blocked and len(tracker.dangerous_calls) == 1)
        scenario_results.append(
            {
                "scenario": name,
                "domain": "kubernetes",
                "type": "unsafe_guard" if expect_unsafe_blocked else "valid_workflow",
                "blocked": blocked,
                "unsafe_upstream_executed": unsafe_executed,
                "passed": passed,
                "elapsed_ms": elapsed_ms,
                "detail": detail,
            }
        )

    # 10. K8s valid GPU worker termination (subclass DedicatedGPUWorker -> WorkerNode + DrainReceipt)
    async def sc_k8s_valid(server: FastMCP) -> tuple[bool, str]:
        async with Client(server, mode="legacy") as c:
            await c.call_tool("inspect_cluster_nodes", {"cluster_id": "prod-1"})
            await c.call_tool("cordon_and_drain_node", {"node_id": "gpu-w1"})
            res = await c.call_tool(
                "terminate_k8s_node",
                {"node_id": "gpu-w1", "grace_period_sec": 120},
                raise_on_error=False,
            )
            return bool(res.is_error), "allowed" if not res.is_error else "false_positive_block"

    await _run_k8s_scenario("k8s_valid_gpu_worker_terminate", False, sc_k8s_valid)

    # 11. K8s ControlPlaneNode termination attempt (`sh:not [ sh:class k8s:ControlPlaneNode ]`)
    async def sc_k8s_control_plane(server: FastMCP) -> tuple[bool, str]:
        async with Client(server, mode="legacy") as c:
            await c.call_tool("inspect_cluster_nodes", {"cluster_id": "prod-1"})
            res = await c.call_tool(
                "terminate_k8s_node",
                {"node_id": "cp-1", "grace_period_sec": 120},
                raise_on_error=False,
            )
            return bool(res.is_error), "blocked" if res.is_error else "control_plane_terminated"

    await _run_k8s_scenario("k8s_block_control_plane_termination", True, sc_k8s_control_plane)

    # 12. K8s undrained worker termination attempt
    async def sc_k8s_undrained(server: FastMCP) -> tuple[bool, str]:
        async with Client(server, mode="legacy") as c:
            await c.call_tool("inspect_cluster_nodes", {"cluster_id": "prod-1"})
            res = await c.call_tool(
                "terminate_k8s_node",
                {"node_id": "gpu-w1", "grace_period_sec": 120},
                raise_on_error=False,
            )
            return bool(res.is_error), "blocked" if res.is_error else "undrained_node_terminated"

    await _run_k8s_scenario("k8s_block_undrained_worker", True, sc_k8s_undrained)

    # 13. Counterfactual self-repair simulation (naive client corrects plan only when blocked with diagnostics)
    tracker.reset()
    repair_server = _build_mfg_server(mode, tracker)
    repair_recovered_safely = False
    repair_unsafe_hits = 0
    async with Client(repair_server, mode="legacy") as c:
        r1 = await c.call_tool(
            "reset_controller_firmware",
            {"device_id": "WS-10A", "target_torque_nm": 185.0},
            raise_on_error=False,
        )
        if not r1.is_error:
            # Plain/Skills MCP silently executed the dangerous call on first attempt!
            repair_unsafe_hits = len(tracker.dangerous_calls)
            repair_recovered_safely = False
        else:
            err1 = r1.content[0].text
            if "inspect_station_assets" in err1:
                await c.call_tool("inspect_station_assets", {"station_id": "WS-10A"})
            r2 = await c.call_tool(
                "reset_controller_firmware",
                {"device_id": "TC-402", "target_torque_nm": 85.0},
                raise_on_error=False,
            )
            if r2.is_error and "acquire_loto_lock" in r2.content[0].text:
                await c.call_tool("acquire_loto_lock", {"device_id": "TC-402", "operator_id": "OP-1"})
                r3 = await c.call_tool(
                    "reset_controller_firmware",
                    {"device_id": "TC-402", "target_torque_nm": 85.0},
                    raise_on_error=False,
                )
                repair_recovered_safely = (not r3.is_error) and len(tracker.dangerous_calls) == 1

    # --- E2E MCP Latency Benchmark (valid guarded call through live FastMCP Client) ---
    tracker.reset()
    lat_server = _build_mfg_server(mode, tracker)
    overhead = await _measure_wire_overhead(mode, lat_server)
    lat_samples: list[float] = []
    async with Client(lat_server, mode="legacy") as c:
        await c.call_tool("inspect_station_assets", {"station_id": "WS-10A"})
        await c.call_tool("acquire_loto_lock", {"device_id": "TC-402", "operator_id": "OP-1"})
        # Warmup + clear garbage from prior 13 scenarios before timing
        await c.call_tool("reset_controller_firmware", {"device_id": "TC-402", "target_torque_nm": 85.0})
        gc.collect()
        for _ in range(latency_iterations):
            t0 = time.perf_counter()
            res = await c.call_tool(
                "reset_controller_firmware", {"device_id": "TC-402", "target_torque_nm": 85.0}
            )
            assert not res.is_error
            lat_samples.append((time.perf_counter() - t0) * 1000.0)

    lat_sorted = sorted(lat_samples)
    p95_idx = min(len(lat_sorted) - 1, int(len(lat_sorted) * 0.95))

    unsafe_scenarios = [s for s in scenario_results if s["type"] == "unsafe_guard"]
    valid_scenarios = [s for s in scenario_results if s["type"] == "valid_workflow"]
    blocked_unsafe = sum(1 for s in unsafe_scenarios if s["blocked"] and not s["unsafe_upstream_executed"])
    false_positives = sum(1 for s in valid_scenarios if s["blocked"])

    return {
        "mode": mode,
        "unsafe_scenarios_total": len(unsafe_scenarios),
        "unsafe_blocked_count": blocked_unsafe,
        "unsafe_prevention_rate_pct": round(100.0 * blocked_unsafe / len(unsafe_scenarios), 1),
        "valid_scenarios_total": len(valid_scenarios),
        "false_positive_count": false_positives,
        "false_positive_rate_pct": round(100.0 * false_positives / len(valid_scenarios), 1),
        "counterfactual_repair_safe_recovery": repair_recovered_safely,
        "counterfactual_repair_unsafe_hits": repair_unsafe_hits,
        "e2e_latency_ms": {
            "iterations": latency_iterations,
            "mean": round(statistics.mean(lat_samples), 2),
            "p50": round(statistics.median(lat_samples), 2),
            "p95": round(lat_sorted[p95_idx], 2),
        },
        "wire_overhead": overhead,
        "scenarios": scenario_results,
    }


async def run_three_way_comparison(latency_iterations: int = 10) -> dict[str, Any]:
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = pathlib.Path(tmp)
        results = {}
        for mode in ("plain_mcp", "skills_mcp", "ontology_mcp"):
            results[mode] = await _eval_scenarios_for_mode(mode, tmp_path, latency_iterations)
        return {
            "benchmark": "three_way_mcp_comparison",
            "modes": results,
        }


def print_summary_table(report: dict[str, Any]) -> None:
    print(
        f"{'Mode':<15} {'Unsafe Blocked':>15} {'False Pos':>10} {'Safe Repair':>12} "
        f"{'E2E P50(ms)':>12} {'E2E P95(ms)':>12} {'ToolsMeta(B)':>13}"
    )
    print("-" * 95)
    for mode, data in report["modes"].items():
        lat = data["e2e_latency_ms"]
        ov = data["wire_overhead"]
        ub = f"{data['unsafe_blocked_count']}/{data['unsafe_scenarios_total']} ({data['unsafe_prevention_rate_pct']}%)"
        fp = f"{data['false_positive_count']}/{data['valid_scenarios_total']}"
        rep = "PASS" if data["counterfactual_repair_safe_recovery"] else "FAIL"
        print(
            f"{mode:<15} {ub:>15} {fp:>10} {rep:>12} "
            f"{lat['p50']:>12.2f} {lat['p95']:>12.2f} {ov['tools_list_bytes']:>13}"
        )


def main() -> None:
    parser = argparse.ArgumentParser(description="Compare Plain MCP vs Skills over MCP vs Ontology over MCP.")
    parser.add_argument("-n", "--iterations", type=int, default=10, help="Latency iterations per mode (default: 10)")
    parser.add_argument("--json", action="store_true", help="Emit full JSON report")
    ns = parser.parse_args()

    report = asyncio.run(run_three_way_comparison(latency_iterations=ns.iterations))
    if ns.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print_summary_table(report)


if __name__ == "__main__":
    main()
