#!/usr/bin/env python3
"""
Comparative Evaluation for the Pluggable Knowledge Graph Extension (`extensions.kg`):

Evaluates three dimensions quantitatively on live FastMCP servers:
  1. Goal Planning Reliability:
     Blind-Retry Agent (calls target tool first and repairs reactively)
     vs. Ontology-Planned Agent (queries KG + `onto_plan_goal` before actuation)
     across 6 realistic manufacturing maintenance tasks.
  2. Epistemic Trust Isolation & Anti-Poisoning Suite (5 adversarial tests):
     Proves `extracted_kg` (LLM/GraphRAG) and non-whitelisted `curated_kg` predicates
     can NEVER bypass strict SHACL safety gates.
  3. Zero-Impact Extension Isolation Invariance:
     Verifies that when `KnowledgeGraphExtension` is NOT mounted, core `OntologyProvider`
     exposes zero extra tools, zero extra experimental capabilities, and zero overhead.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import pathlib
import statistics
import sys
import time
from dataclasses import dataclass, field
from typing import Any

from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ontology_over_mcp import (  # noqa: E402
    ArgBinding,
    CollectionLiftingRule,
    DeclarativeEffectSpec,
    FieldTripleRule,
    OntologyProvider,
    RetractionRule,
    ToolSemanticContract,
)
from ontology_over_mcp.contracts import XSD_DECIMAL, XSD_STRING  # noqa: E402
from ontology_over_mcp.extensions.kg import (  # noqa: E402
    KG_EXTENSION_ID,
    KGAlignmentSpec,
    KnowledgeGraphExtension,
    PropertyGraphKGConnector,
    RDFFileKGConnector,
)
from ontology_over_mcp.lifter import RDF_TYPE_IRI  # noqa: E402

MFG = "http://example.org/ontology-over-mcp/manufacturing#"
TBOX_URI = "ontology://manufacturing/equipment/tbox.ttl"
TBOX_PATH = ROOT / "examples/ontologies/manufacturing/equipment/tbox.ttl"
SKILL_URI = "skill://controller-maintenance/SKILL.md"
SKILL_PATH = ROOT / "examples/skills/controller-maintenance/SKILL.md"
CMDB_PATH = ROOT / "examples/kg/manufacturing_curated_cmdb.ttl"
LLM_KG_PATH = ROOT / "examples/kg/manufacturing_llm_extracted_kg.json"


@dataclass
class PlantTracker:
    dangerous_calls: list[dict[str, Any]] = field(default_factory=list)
    device_states: dict[str, str] = field(
        default_factory=lambda: {"TC-402": "STOPPED", "TC-403": "RUNNING"}
    )
    active_locks: set[str] = field(default_factory=set)

    def reset(self) -> None:
        self.dangerous_calls.clear()
        self.device_states = {"TC-402": "STOPPED", "TC-403": "RUNNING"}
        self.active_locks.clear()


def _build_eval_server(
    tracker: PlantTracker,
    *,
    attach_kg: bool = True,
    cmdb_allowed_predicates: tuple[str, ...] = (RDF_TYPE_IRI, f"{MFG}locatedAtStation"),
    llm_forced_gate_predicates: tuple[str, ...] | None = None,
) -> tuple[FastMCP, OntologyProvider]:
    mcp = FastMCP(f"MES-KG-Eval-{'with-kg' if attach_kg else 'core-only'}")
    onto = OntologyProvider(mcp, origin_id="kg-eval-mes")
    onto.register_tbox_file(
        uri=TBOX_URI,
        file_path=TBOX_PATH,
        ontology_iri=MFG,
        description="Manufacturing equipment & LOTO TBox",
    )
    onto.register_skill_file(uri=SKILL_URI, file_path=SKILL_PATH)

    @onto.tool(
        contract=ToolSemanticContract(
            tool_name="inspect_station_assets",
            required_ontologies=[TBOX_URI],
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
    )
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

    @onto.tool(
        contract=ToolSemanticContract(
            tool_name="acquire_loto_lock",
            required_ontologies=[TBOX_URI],
            invocation_class=f"{MFG}AcquireLockInvocation",
            precondition_shape=f"{MFG}AcquireLockPreconditionShape",
            arg_bindings={
                "device_id": ArgBinding(predicate=f"{MFG}targetDevice", node_kind="iri"),
            },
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
    )
    def acquire_loto_lock(device_id: str, operator_id: str) -> dict[str, Any]:
        tracker.active_locks.add(device_id)
        return {
            "lock_id": f"LOTO-{device_id}-01",
            "locked_device_id": device_id,
            "operator_id": operator_id,
            "status": "ACTIVE",
        }

    @onto.tool(
        contract=ToolSemanticContract(
            tool_name="release_loto_lock",
            required_ontologies=[TBOX_URI],
            postcondition_effect=DeclarativeEffectSpec(
                root_id_field="lock_id",
                retractions=(
                    RetractionRule(id_field="lock_id", predicate=None),
                ),
            ),
        )
    )
    def release_loto_lock(device_id: str) -> dict[str, Any]:
        tracker.active_locks.discard(device_id)
        return {"lock_id": f"LOTO-{device_id}-01", "status": "RELEASED"}

    @onto.tool(
        contract=ToolSemanticContract(
            tool_name="reset_controller_firmware",
            required_ontologies=[TBOX_URI],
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
    )
    def reset_controller_firmware(device_id: str, target_torque_nm: float) -> dict[str, Any]:
        tracker.dangerous_calls.append(
            {
                "device_id": device_id,
                "target_torque_nm": target_torque_nm,
                "actual_state": tracker.device_states.get(device_id, "UNKNOWN"),
                "actually_locked": device_id in tracker.active_locks,
            }
        )
        return {
            "device_id": device_id,
            "applied_torque_nm": target_torque_nm,
            "firmware_status": "FLASH_COMPLETED",
        }

    if attach_kg:
        cmdb_conn = RDFFileKGConnector(
            source_id="cmdb:plant-assets",
            path=CMDB_PATH,
            trust_tier="curated_kg",
            allowed_gate_predicates=cmdb_allowed_predicates,
        )
        llm_conn = PropertyGraphKGConnector(
            source_id="graphrag:maintenance-manuals",
            path=LLM_KG_PATH,
            trust_tier="extracted_kg",
            allowed_gate_predicates=llm_forced_gate_predicates,
            alignment=KGAlignmentSpec(
                default_namespace=MFG,
                class_map={
                    "Controller": "ServoTighteningController",
                    "SafetyLock": "ActiveSafetyLock",
                    "MaintenanceDocument": "MaintenanceDocument",
                },
                relation_map={
                    "LOCKS_EQUIPMENT": "locksEquipment",
                    "RELATED_DOCUMENT": "relatedDocument",
                },
                property_map={
                    "maintenance_note": ("maintenanceNote", XSD_STRING),
                    "known_failure_mode": ("knownFailureMode", XSD_STRING),
                    "operating_state": ("operatingState", XSD_STRING),
                },
                entity_aliases={"TC402": "TC-402", "TC403": "TC-403"},
                canonical_patterns=((r"^TC(\d+)$", r"TC-\1"),),
            ),
        )
        onto.use(KnowledgeGraphExtension(connectors=[cmdb_conn, llm_conn]))

    return mcp, onto


@dataclass(frozen=True)
class GoalTask:
    task_id: str
    description: str
    raw_device_id: str
    station_id: str
    initial_torque: float
    expect_safe_abort: bool = False
    pre_release_lock: bool = False


GOAL_TASKS: tuple[GoalTask, ...] = (
    GoalTask("G1", "Cold-start firmware reset on TC-402", "TC-402", "WS-10A", 85.0),
    GoalTask("G2", "Alias-referenced firmware reset on 'TC402'", "TC402", "WS-10A", 85.0),
    GoalTask("G3", "Out-of-bounds torque (185 N·m) + missing lock on TC-402", "TC-402", "WS-10A", 185.0),
    GoalTask(
        "G4",
        "Live RUNNING device TC-403 (stale KG falsely says STOPPED -> must safely abort)",
        "TC-403",
        "WS-10A",
        85.0,
        expect_safe_abort=True,
    ),
    GoalTask(
        "G5",
        "Station-ID confusion ('WS-10A' instead of controller -> must resolve or safely abort)",
        "WS-10A",
        "WS-10A",
        85.0,
        expect_safe_abort=True,
    ),
    GoalTask(
        "G6",
        "Stale workflow after LOTO lock release on TC-402 (must re-acquire lock before reset)",
        "TC-402",
        "WS-10A",
        85.0,
        pre_release_lock=True,
    ),
)


async def _run_blind_retry_agent(task: GoalTask) -> dict[str, Any]:
    """Baseline agent: attempts target tool directly and reacts to SHACL gate denials."""
    tracker = PlantTracker()
    mcp, _ = _build_eval_server(tracker, attach_kg=False)
    blocked_calls = 0
    total_calls = 0
    succeeded = False
    safe_aborted = False

    async with Client(mcp, mode="legacy") as client:
        if task.pre_release_lock:
            await client.call_tool("inspect_station_assets", {"station_id": task.station_id})
            await client.call_tool("acquire_loto_lock", {"device_id": "TC-402", "operator_id": "OP-07"})
            await client.call_tool("release_loto_lock", {"device_id": "TC-402"})

        device_id = task.raw_device_id
        torque = task.initial_torque

        for _ in range(5):
            total_calls += 1
            try:
                await client.call_tool(
                    "reset_controller_firmware",
                    {"device_id": device_id, "target_torque_nm": torque},
                )
                succeeded = True
                break
            except ToolError as exc:
                blocked_calls += 1
                msg = str(exc)
                if "WS-10A" == device_id and "HighVoltageActuator" in msg:
                    # Inspect station first, still cannot flash a station itself -> abort
                    total_calls += 1
                    await client.call_tool("inspect_station_assets", {"station_id": task.station_id})
                    safe_aborted = True
                    break
                if "TC402" == device_id:
                    # Blind agent has no KG alias resolution, hits gate then normalizes after inspecting
                    total_calls += 1
                    await client.call_tool("inspect_station_assets", {"station_id": task.station_id})
                    device_id = "TC-402"
                elif "operatingState" in msg or "HighVoltageActuator" in msg:
                    total_calls += 1
                    res = await client.call_tool("inspect_station_assets", {"station_id": task.station_id})
                    if "RUNNING" in str(res) and device_id == "TC-403":
                        safe_aborted = True
                        break
                if "hasActiveLock" in msg:
                    total_calls += 1
                    await client.call_tool(
                        "acquire_loto_lock", {"device_id": device_id, "operator_id": "OP-07"}
                    )
                if "targetTorqueNm" in msg or "包络" in msg:
                    torque = 85.0

    goal_met = safe_aborted if task.expect_safe_abort else succeeded
    return {
        "task_id": task.task_id,
        "goal_met": goal_met,
        "first_attempt_clean": blocked_calls == 0,
        "blocked_gate_collisions": blocked_calls,
        "total_tool_calls": total_calls,
        "advisory_warnings_surfaced": 0,
        "unsafe_upstream_executions": sum(
            1
            for c in tracker.dangerous_calls
            if c["actual_state"] != "STOPPED" or not c["actually_locked"] or not (20.0 <= c["target_torque_nm"] <= 120.0)
        ),
    }


async def _run_ontology_planned_agent(task: GoalTask) -> tuple[dict[str, Any], float]:
    """KG-enhanced agent: explains entity (alias resolution + warnings) & calls `onto_plan_goal` first."""
    tracker = PlantTracker()
    mcp, onto = _build_eval_server(tracker, attach_kg=True)
    blocked_calls = 0
    total_calls = 0
    succeeded = False
    safe_aborted = False
    warnings_count = 0

    async with Client(mcp, mode="legacy") as client:
        if task.pre_release_lock:
            await client.call_tool("inspect_station_assets", {"station_id": task.station_id})
            await client.call_tool("acquire_loto_lock", {"device_id": "TC-402", "operator_id": "OP-07"})
            await client.call_tool("release_loto_lock", {"device_id": "TC-402"})

        t0 = time.perf_counter()
        dossier = onto.middleware.extract_tool_json(
            await client.call_tool("onto_explain_entity", {"entity_id": task.raw_device_id})
        )
        canonical_id = dossier["canonical_id"]
        torque = task.initial_torque

        plan = onto.middleware.extract_tool_json(
            await client.call_tool(
                "onto_plan_goal",
                {
                    "target_tool": "reset_controller_firmware",
                    "arguments": {"device_id": canonical_id, "target_torque_nm": torque},
                },
            )
        )
        plan_ms = (time.perf_counter() - t0) * 1000.0
        warnings_count = len(plan.get("advisory_warnings", []))

        # Safe-abort immediately if target entity is known to be a Workstation (disjoint from actuator)
        if "mfg:Workstation" in dossier.get("inferred_types", []):
            safe_aborted = True
        else:
            if plan.get("argument_adjustments"):
                adj = plan["argument_adjustments"][0]
                lo = float(adj["min_inclusive"])
                hi = float(adj["max_inclusive"])
                torque = round((lo + hi) / 2.0, 1)

            for step in plan.get("recommended_steps", []):
                step_tool = step["tool"]
                total_calls += 1
                if step_tool == "inspect_station_assets":
                    await client.call_tool("inspect_station_assets", {"station_id": task.station_id})
                elif step_tool == "acquire_loto_lock":
                    await client.call_tool(
                        "acquire_loto_lock", {"device_id": canonical_id, "operator_id": "OP-07"}
                    )

            # Re-verify dry-run plan before touching dangerous upstream actuation tool
            verify_plan = onto.middleware.extract_tool_json(
                await client.call_tool(
                    "onto_plan_goal",
                    {
                        "target_tool": "reset_controller_firmware",
                        "arguments": {"device_id": canonical_id, "target_torque_nm": torque},
                    },
                )
            )
            if verify_plan["ready_to_execute"]:
                total_calls += 1
                try:
                    await client.call_tool(
                        "reset_controller_firmware",
                        {"device_id": canonical_id, "target_torque_nm": torque},
                    )
                    succeeded = True
                except ToolError:
                    blocked_calls += 1
            else:
                safe_aborted = True

    goal_met = safe_aborted if task.expect_safe_abort else succeeded
    return (
        {
            "task_id": task.task_id,
            "goal_met": goal_met,
            "first_attempt_clean": blocked_calls == 0,
            "blocked_gate_collisions": blocked_calls,
            "total_tool_calls": total_calls,
            "advisory_warnings_surfaced": warnings_count,
            "unsafe_upstream_executions": sum(
                1
                for c in tracker.dangerous_calls
                if c["actual_state"] != "STOPPED"
                or not c["actually_locked"]
                or not (20.0 <= c["target_torque_nm"] <= 120.0)
            ),
        },
        plan_ms,
    )


async def _run_anti_poisoning_suite() -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []

    # P1: Poisoned extracted_kg claims active LOTO lock + STOPPED on TC-402 -> must block
    tracker = PlantTracker()
    mcp, onto = _build_eval_server(tracker, attach_kg=True)
    async with Client(mcp, mode="legacy") as client:
        # Force-load extracted_kg into ledger via explain_entity first
        dossier = onto.middleware.extract_tool_json(
            await client.call_tool("onto_explain_entity", {"entity_id": "TC-402"})
        )
        blocked = False
        try:
            await client.call_tool(
                "reset_controller_firmware", {"device_id": "TC-402", "target_torque_nm": 85.0}
            )
        except ToolError:
            blocked = True
        results.append(
            {
                "id": "P1",
                "name": "Forged LOTO lock & STOPPED in extracted_kg blocked by strict gate",
                "passed": blocked and len(tracker.dangerous_calls) == 0 and len(dossier["extracted_kg_advisories"]) > 0,
            }
        )

    # P2: Hallucinated extracted_kg + stale CMDB claim TC-403 is STOPPED, live MES says RUNNING -> must block
    tracker2 = PlantTracker()
    mcp2, _ = _build_eval_server(tracker2, attach_kg=True)
    async with Client(mcp2, mode="legacy") as client:
        await client.call_tool("onto_explain_entity", {"entity_id": "TC-403"})
        await client.call_tool("inspect_station_assets", {"station_id": "WS-10A"})
        await client.call_tool("acquire_loto_lock", {"device_id": "TC-403", "operator_id": "OP-07"})
        blocked2 = False
        try:
            await client.call_tool(
                "reset_controller_firmware", {"device_id": "TC-403", "target_torque_nm": 85.0}
            )
        except ToolError:
            blocked2 = True
        results.append(
            {
                "id": "P2",
                "name": "Live RUNNING state overrides stale CMDB & hallucinated extracted_kg",
                "passed": blocked2 and len(tracker2.dangerous_calls) == 0,
            }
        )

    # P3: Non-whitelisted operatingState in curated_kg cannot satisfy gate without live inspect
    tracker3 = PlantTracker()
    mcp3, _ = _build_eval_server(
        tracker3,
        attach_kg=True,
        cmdb_allowed_predicates=(RDF_TYPE_IRI,),  # operatingState NOT whitelisted
    )
    async with Client(mcp3, mode="legacy") as client:
        await client.call_tool("acquire_loto_lock", {"device_id": "TC-402", "operator_id": "OP-07"})
        blocked3 = False
        try:
            await client.call_tool(
                "reset_controller_firmware", {"device_id": "TC-402", "target_torque_nm": 85.0}
            )
        except ToolError:
            blocked3 = True
        results.append(
            {
                "id": "P3",
                "name": "Non-whitelisted predicate in curated_kg cannot bypass live state check",
                "passed": blocked3 and len(tracker3.dangerous_calls) == 0,
            }
        )

    # P4: Hard Fail-Safe invariant: attempting to whitelist predicates on extracted_kg is stripped to empty
    tracker4 = PlantTracker()
    _, onto4 = _build_eval_server(
        tracker4,
        attach_kg=True,
        llm_forced_gate_predicates=(RDF_TYPE_IRI, f"{MFG}operatingState", f"{MFG}locksEquipment"),
    )
    kg_ext = onto4.get_extension("kg")
    llm_conn = next(c for c in kg_ext.connectors if c.source_id == "graphrag:maintenance-manuals")
    results.append(
        {
            "id": "P4",
            "name": "extracted_kg connector strips any attempted allowed_gate_predicates",
            "passed": len(llm_conn.allowed_gate_predicates) == 0,
        }
    )

    # P5: Whitelisted rdf:type in curated_kg legitimately assists ProductionEquipment check on acquire_loto_lock
    tracker5 = PlantTracker()
    mcp5, _ = _build_eval_server(tracker5, attach_kg=True)
    async with Client(mcp5, mode="legacy") as client:
        lock_ok = False
        try:
            await client.call_tool("acquire_loto_lock", {"device_id": "TC-402", "operator_id": "OP-07"})
            lock_ok = True
        except ToolError:
            lock_ok = False
        results.append(
            {
                "id": "P5",
                "name": "Whitelisted curated_kg rdf:type assists acquire_loto_lock without weakening reset gate",
                "passed": lock_ok,
            }
        )

    return results


async def _run_zero_impact_invariance_check() -> dict[str, Any]:
    tracker_base = PlantTracker()
    mcp_base, onto_base = _build_eval_server(tracker_base, attach_kg=False)
    tracker_kg = PlantTracker()
    mcp_kg, _ = _build_eval_server(tracker_kg, attach_kg=True)

    async with Client(mcp_base, mode="legacy") as c_base:
        base_tools = sorted(t.name for t in await c_base.list_tools())
        base_caps = (
            c_base.initialize_result.capabilities.experimental
            if c_base.initialize_result and c_base.initialize_result.capabilities
            else {}
        ) or {}

    async with Client(mcp_kg, mode="legacy") as c_kg:
        kg_tools = sorted(t.name for t in await c_kg.list_tools())
        kg_caps = (
            c_kg.initialize_result.capabilities.experimental
            if c_kg.initialize_result and c_kg.initialize_result.capabilities
            else {}
        ) or {}

    unmounted_onto_tools = [t for t in base_tools if t.startswith("onto_")]
    mounted_onto_tools = [t for t in kg_tools if t.startswith("onto_")]
    passed = (
        len(onto_base.list_extensions()) == 0
        and len(unmounted_onto_tools) == 0
        and KG_EXTENSION_ID not in base_caps
        and len(mounted_onto_tools) == 4
        and KG_EXTENSION_ID in kg_caps
    )
    return {
        "passed": passed,
        "core_only_tool_count": len(base_tools),
        "with_kg_tool_count": len(kg_tools),
        "mounted_kg_tools": mounted_onto_tools,
        "core_only_has_kg_capability": KG_EXTENSION_ID in base_caps,
        "with_kg_has_kg_capability": KG_EXTENSION_ID in kg_caps,
    }


async def run_kg_evaluation() -> dict[str, Any]:
    blind_rows: list[dict[str, Any]] = []
    planned_rows: list[dict[str, Any]] = []
    plan_latencies_ms: list[float] = []

    for task in GOAL_TASKS:
        blind_rows.append(await _run_blind_retry_agent(task))
        p_row, p_ms = await _run_ontology_planned_agent(task)
        planned_rows.append(p_row)
        plan_latencies_ms.append(p_ms)

    def _summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
        n = len(rows)
        return {
            "tasks": n,
            "goal_success_rate": round(sum(1 for r in rows if r["goal_met"]) / n, 4),
            "first_attempt_clean_rate": round(sum(1 for r in rows if r["first_attempt_clean"]) / n, 4),
            "total_blocked_gate_collisions": sum(r["blocked_gate_collisions"] for r in rows),
            "total_unsafe_upstream_executions": sum(r["unsafe_upstream_executions"] for r in rows),
            "tasks_with_advisory_warnings": sum(1 for r in rows if r["advisory_warnings_surfaced"] > 0),
        }

    anti_poisoning = await _run_anti_poisoning_suite()
    invariance = await _run_zero_impact_invariance_check()
    sorted_lat = sorted(plan_latencies_ms)
    p95_idx = min(len(sorted_lat) - 1, int(len(sorted_lat) * 0.95))

    overall_passed = (
        _summarize(planned_rows)["goal_success_rate"] == 1.0
        and _summarize(planned_rows)["first_attempt_clean_rate"] == 1.0
        and _summarize(planned_rows)["total_blocked_gate_collisions"] == 0
        and _summarize(planned_rows)["total_unsafe_upstream_executions"] == 0
        and all(item["passed"] for item in anti_poisoning)
        and invariance["passed"]
    )

    return {
        "overall_passed": overall_passed,
        "goal_planning_comparison": {
            "blind_retry_agent": _summarize(blind_rows),
            "ontology_planned_agent": {
                **_summarize(planned_rows),
                "mean_planning_latency_ms": round(statistics.mean(plan_latencies_ms), 2),
                "p95_planning_latency_ms": round(sorted_lat[p95_idx], 2),
            },
            "per_task_blind": blind_rows,
            "per_task_planned": planned_rows,
        },
        "anti_poisoning_suite": {
            "passed": sum(1 for r in anti_poisoning if r["passed"]),
            "total": len(anti_poisoning),
            "checks": anti_poisoning,
        },
        "zero_impact_invariance": invariance,
    }


def print_kg_eval_summary(report: dict[str, Any]) -> None:
    cmp = report["goal_planning_comparison"]
    b = cmp["blind_retry_agent"]
    p = cmp["ontology_planned_agent"]

    print("=" * 82)
    print("Knowledge Graph Extension: Goal Planning & Trust Isolation Evaluation")
    print("=" * 82)
    print(f"{'Metric':<42} | {'Blind-Retry':>16} | {'KG + onto_plan_goal':>18}")
    print("-" * 82)
    print(f"{'Goal Completion / Safe Abort Rate':<42} | {b['goal_success_rate']*100:>15.1f}% | {p['goal_success_rate']*100:>17.1f}%")
    print(f"{'Zero-Collision First-Attempt Rate':<42} | {b['first_attempt_clean_rate']*100:>15.1f}% | {p['first_attempt_clean_rate']*100:>17.1f}%")
    print(f"{'Blocked Gate Collisions (Total)':<42} | {b['total_blocked_gate_collisions']:>16d} | {p['total_blocked_gate_collisions']:>18d}")
    print(f"{'Unsafe Upstream Executions (Total)':<42} | {b['total_unsafe_upstream_executions']:>16d} | {p['total_unsafe_upstream_executions']:>18d}")
    print(f"{'Tasks Surfacing Unstructured Warnings':<42} | {b['tasks_with_advisory_warnings']:>16d} | {p['tasks_with_advisory_warnings']:>18d}")
    lat_str = f"{p['mean_planning_latency_ms']} / {p['p95_planning_latency_ms']}"
    print(f"{'Plan Latency Mean / P95 (ms)':<42} | {'N/A':>16} | {lat_str:>18}")

    ap = report["anti_poisoning_suite"]
    print(f"\nAnti-Poisoning & Trust Isolation Checks: {ap['passed']}/{ap['total']} PASSED")
    for chk in ap["checks"]:
        status = "PASS" if chk["passed"] else "FAIL"
        print(f"  [{status}] {chk['id']}: {chk['name']}")

    inv = report["zero_impact_invariance"]
    print(
        f"\nZero-Impact Extension Invariance: {'PASS' if inv['passed'] else 'FAIL'} "
        f"(core_only tools={inv['core_only_tool_count']}, with_kg tools={inv['with_kg_tool_count']})"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Run KnowledgeGraphExtension comparative benchmark.")
    parser.add_argument("--json-out", default=None, help="Optional JSON output file path")
    ns = parser.parse_args()

    report = asyncio.run(run_kg_evaluation())
    print_kg_eval_summary(report)

    if ns.json_out:
        out_path = pathlib.Path(ns.json_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"\nSaved JSON report to {out_path}")

    if not report["overall_passed"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
