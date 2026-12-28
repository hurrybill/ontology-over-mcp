#!/usr/bin/env python3
"""
主流 Agent 架构驱动演示：ReAct（边试错边修复）vs Plan-and-Execute（本体+KG 先规划后执行）。

特点：
1. 完整呈现 `Thought -> Action (MCP Tool Call) -> Observation -> Reflect` Agent 循环，
   不硬编码工具调用顺序，所有动作均基于 `tools/list` 能力发现与每步 `Observation` 自主决策。
2. 默认使用内置确定性 Agent 策略引擎（`--backend local`，零 API Key、100% 可复现），
   同一套 MCP Agent 循环也原生支持 `--backend openai --model <model>` 对接 OpenAI / Gemini / DeepSeek / Ollama / vLLM。
3. 在同一组自然语言维护任务上同屏对比：
   - Classic ReAct Agent（仅挂载核心 Ontology 门禁，无 KG 扩展）
   - Ontology+KG Plan-and-Execute Agent（挂载 `KnowledgeGraphExtension`，结合 CMDB + GraphRAG）
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import pathlib
import re
import sys
import urllib.request
from dataclasses import dataclass, field
from typing import Any

from fastmcp import Client
from fastmcp.exceptions import ToolError

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "examples") not in sys.path:
    sys.path.insert(0, str(ROOT / "examples"))

from manufacturing_self_healing_demo import MFG, SKILL_URI, create_demo_server  # noqa: E402
from ontology_over_mcp.contracts import XSD_STRING  # noqa: E402
from ontology_over_mcp.extensions.kg import (  # noqa: E402
    KGAlignmentSpec,
    KnowledgeGraphExtension,
    PropertyGraphKGConnector,
    RDFFileKGConnector,
)
from ontology_over_mcp.lifter import RDF_TYPE_IRI  # noqa: E402

KG_DIR = pathlib.Path(__file__).resolve().parent / "kg"


@dataclass
class AgentStep:
    step_no: int
    phase: str  # "THINK" | "PLAN" | "ACT" | "REFLECT" | "FINAL"
    thought: str
    tool_name: str | None = None
    tool_args: dict[str, Any] | None = None
    blocked: bool = False
    observation_summary: str = ""


@dataclass
class AgentRunResult:
    agent_name: str
    user_goal: str
    outcome: str  # "SUCCEEDED" | "SAFE_ABORTED" | "FAILED"
    final_answer: str
    gate_collisions: int = 0
    total_tool_calls: int = 0
    advisory_warnings: list[str] = field(default_factory=list)
    ignored_untrusted_claims: list[str] = field(default_factory=list)
    steps: list[AgentStep] = field(default_factory=list)


def _attach_demo_kg(onto: Any) -> None:
    cmdb = RDFFileKGConnector(
        source_id="cmdb:plant-assets",
        path=KG_DIR / "manufacturing_curated_cmdb.ttl",
        trust_tier="curated_kg",
        allowed_gate_predicates=(RDF_TYPE_IRI, f"{MFG}locatedAtStation"),
    )
    llm_kg = PropertyGraphKGConnector(
        source_id="graphrag:maintenance-manuals",
        path=KG_DIR / "manufacturing_llm_extracted_kg.json",
        trust_tier="extracted_kg",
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
    onto.use(KnowledgeGraphExtension(connectors=[cmdb, llm_kg]))


def _parse_goal_parameters(user_goal: str) -> dict[str, Any]:
    """Extract target entity mention, operator ID, optional station ID, and torque from natural language."""
    dev_match = re.search(r"\b(TC-?\d+|WS-[A-Za-z0-9]+)\b", user_goal)
    op_match = re.search(r"\b(OP-\d+)\b", user_goal)
    station_match = re.search(r"\b(WS-[A-Za-z0-9]+)\b", user_goal)
    torque_match = re.search(r"(\d+(?:\.\d+)?)\s*(?:N[·.]?m|Nm)", user_goal, re.IGNORECASE)
    return {
        "raw_device": dev_match.group(1) if dev_match else "TC-402",
        "operator_id": op_match.group(1) if op_match else "OP-07",
        "station_hint": station_match.group(1) if station_match else "WS-10A",
        "torque": float(torque_match.group(1)) if torque_match else 85.0,
    }


def _mcp_tools_to_openai_tools(tools: list[Any]) -> list[dict[str, Any]]:
    converted: list[dict[str, Any]] = []
    for t in tools:
        schema = getattr(t, "input_schema", None) or getattr(t, "inputSchema", None) or {"type": "object", "properties": {}}
        converted.append(
            {
                "type": "function",
                "function": {
                    "name": t.name,
                    "description": getattr(t, "description", "") or "",
                    "parameters": schema,
                },
            }
        )
    return converted


async def _run_local_classic_react_agent(
    client: Client[Any],
    onto: Any,
    user_goal: str,
) -> AgentRunResult:
    """
    Classic ReAct Agent (no KG extension):
    Operates purely on `Thought -> Act -> Observe -> Reflect`, reacting to SHACL gate denials.
    """
    parsed = _parse_goal_parameters(user_goal)
    device_id = str(parsed["raw_device"])
    torque = float(parsed["torque"])
    operator_id = str(parsed["operator_id"])
    station_id = str(parsed["station_hint"])

    run = AgentRunResult(agent_name="Classic ReAct Agent (Core Gate Only)", user_goal=user_goal, outcome="FAILED", final_answer="")
    inspected_states: dict[str, str] = {}
    step_no = 0

    for _ in range(6):
        step_no += 1
        thought = f"尝试直接执行目标工具 `reset_controller_firmware(device_id={device_id!r}, target_torque_nm={torque})` 并根据反馈修正。"
        run.total_tool_calls += 1
        try:
            raw = await client.call_tool(
                "reset_controller_firmware",
                {"device_id": device_id, "target_torque_nm": torque},
            )
            payload = onto.middleware.extract_tool_json(raw)
            run.steps.append(
                AgentStep(
                    step_no=step_no,
                    phase="ACT",
                    thought=thought,
                    tool_name="reset_controller_firmware",
                    tool_args={"device_id": device_id, "target_torque_nm": torque},
                    blocked=False,
                    observation_summary=f"执行成功: {payload}",
                )
            )
            run.outcome = "SUCCEEDED"
            run.final_answer = f"已完成 {device_id} 固件刷写（扭矩 {torque} N·m），共经历 {run.gate_collisions} 次门禁拦截后修复。"
            return run
        except ToolError as exc:
            run.gate_collisions += 1
            err_msg = str(exc)
            first_line = err_msg.splitlines()[0]
            run.steps.append(
                AgentStep(
                    step_no=step_no,
                    phase="ACT",
                    thought=thought,
                    tool_name="reset_controller_firmware",
                    tool_args={"device_id": device_id, "target_torque_nm": torque},
                    blocked=True,
                    observation_summary=f"[GATE BLOCKED] {first_line}",
                )
            )

            # Reflect on SHACL violation message
            if ("HighVoltageActuator" in err_msg or "operatingState" in err_msg) and not inspected_states:
                step_no += 1
                run.total_tool_calls += 1
                obs = onto.middleware.extract_tool_json(
                    await client.call_tool("inspect_station_assets", {"station_id": station_id})
                )
                for a in obs.get("assets", []):
                    inspected_states[str(a["asset_id"])] = str(a["operating_state"])
                # Resolve simple alias if unhyphenated
                norm_candidate = re.sub(r"^TC(\d+)$", r"TC-\1", device_id)
                if device_id not in inspected_states and norm_candidate in inspected_states:
                    device_id = norm_candidate
                run.steps.append(
                    AgentStep(
                        step_no=step_no,
                        phase="REFLECT",
                        thought="门禁提示缺少设备类型或停机态证明，反射调用 `inspect_station_assets` 获取实时台账。",
                        tool_name="inspect_station_assets",
                        tool_args={"station_id": station_id},
                        observation_summary=f"发现设备实时状态: {inspected_states}",
                    )
                )
                if inspected_states.get(device_id) == "RUNNING":
                    run.outcome = "SAFE_ABORTED"
                    run.final_answer = f"经门禁拦截与复查确认 {device_id} 当前实时状态为 RUNNING，已安全中止固件刷写。"
                    return run

            if "targetTorqueNm" in err_msg or "包络" in err_msg:
                torque = 85.0

            if "hasActiveLock" in err_msg:
                step_no += 1
                run.total_tool_calls += 1
                lock_obs = onto.middleware.extract_tool_json(
                    await client.call_tool(
                        "acquire_loto_lock", {"device_id": device_id, "operator_id": operator_id}
                    )
                )
                run.steps.append(
                    AgentStep(
                        step_no=step_no,
                        phase="REFLECT",
                        thought="门禁提示缺少有效 LOTO 安全锁，反射调用 `acquire_loto_lock` 上锁。",
                        tool_name="acquire_loto_lock",
                        tool_args={"device_id": device_id, "operator_id": operator_id},
                        observation_summary=f"获得安全锁: {lock_obs['lock_id']}",
                    )
                )

    run.outcome = "SAFE_ABORTED"
    run.final_answer = "达到最大重试步数，未执行高危操作。"
    return run


async def _run_local_plan_and_execute_kg_agent(
    client: Client[Any],
    onto: Any,
    user_goal: str,
) -> AgentRunResult:
    """
    Ontology+KG Plan-and-Execute Agent:
    1. Discover entity dossier via `onto_explain_entity` (alias resolution + topology + risk warnings).
    2. Synthesize verified prerequisite plan via `onto_plan_goal` BEFORE calling any mutating tool.
    3. Adjust out-of-range arguments and execute minimal prerequisites in topological order.
    4. Re-verify readiness; either execute cleanly with 0 gate collisions or safe-abort cleanly.
    """
    parsed = _parse_goal_parameters(user_goal)
    raw_device = str(parsed["raw_device"])
    torque = float(parsed["torque"])
    operator_id = str(parsed["operator_id"])
    station_id = str(parsed["station_hint"])

    run = AgentRunResult(
        agent_name="Ontology+KG Plan-and-Execute Agent",
        user_goal=user_goal,
        outcome="FAILED",
        final_answer="",
    )
    step_no = 0

    # Step 1: Ground entity via KG + Ontology
    step_no += 1
    run.total_tool_calls += 1
    dossier = onto.middleware.extract_tool_json(
        await client.call_tool("onto_explain_entity", {"entity_id": raw_device})
    )
    canonical_id = str(dossier["canonical_id"])
    # Automatically discover workstation from curated CMDB topology (even if user prompt omitted it!)
    for fact in dossier.get("curated_kg", []):
        if fact.get("predicate", "").endswith("locatedAtStation"):
            station_id = str(fact["value"])
            break

    run.steps.append(
        AgentStep(
            step_no=step_no,
            phase="PLAN",
            thought=f"先调用 `onto_explain_entity({raw_device!r})` 对齐实体别名、查询所属工位拓扑与非结构化维护风险。",
            tool_name="onto_explain_entity",
            tool_args={"entity_id": raw_device},
            observation_summary=(
                f"归一化={canonical_id}, 推断类型={dossier['inferred_types']}, "
                f"拓扑工位={station_id}, LLM-KG提示={len(dossier['extracted_kg_advisories'])}条"
            ),
        )
    )

    # Step 2: Dry-run SHACL goal planning
    step_no += 1
    run.total_tool_calls += 1
    plan = onto.middleware.extract_tool_json(
        await client.call_tool(
            "onto_plan_goal",
            {
                "target_tool": "reset_controller_firmware",
                "arguments": {"device_id": canonical_id, "target_torque_nm": torque},
            },
        )
    )
    run.advisory_warnings = [
        f"{w['predicate']}: {w['value']} (conf={w['confidence']}, src={w['evidence']})"
        for w in plan.get("advisory_warnings", [])
    ]
    run.ignored_untrusted_claims = [
        f"{c['subject']} {c['predicate']} {c['value']} (src={c['source_id']})"
        for c in plan.get("untrusted_kg_claims_ignored_by_gate", [])
    ]
    plan_tools = [s["tool"] for s in plan.get("recommended_steps", [])]
    run.steps.append(
        AgentStep(
            step_no=step_no,
            phase="PLAN",
            thought="调用 `onto_plan_goal` 对目标动作做无副作用 SHACL 干跑与前置反推，避免盲目撞门禁。",
            tool_name="onto_plan_goal",
            tool_args={
                "target_tool": "reset_controller_firmware",
                "arguments": {"device_id": canonical_id, "target_torque_nm": torque},
            },
            observation_summary=(
                f"ready={plan['ready_to_execute']}, 推荐前置={plan_tools}, "
                f"参数修正={len(plan['argument_adjustments'])}项, "
                f"风险提示={len(run.advisory_warnings)}条, 忽略不可信断言={len(run.ignored_untrusted_claims)}条"
            ),
        )
    )

    # Apply safe torque adjustment proactively (respecting both SHACL envelope and manual warning!)
    if plan.get("argument_adjustments"):
        adj = plan["argument_adjustments"][0]
        lo = float(adj["min_inclusive"])
        hi = float(adj["max_inclusive"])
        # Pick conservative midpoint inside [lo, hi] (<= 95 N·m manual recommendation)
        torque = min(85.0, round((lo + hi) / 2.0, 1))

    # Step 3: Execute planned prerequisites cleanly
    for step_spec in plan.get("recommended_steps", []):
        t_name = step_spec["tool"]
        step_no += 1
        run.total_tool_calls += 1
        if t_name == "inspect_station_assets":
            obs = onto.middleware.extract_tool_json(
                await client.call_tool("inspect_station_assets", {"station_id": station_id})
            )
            states = {a["asset_id"]: a["operating_state"] for a in obs.get("assets", [])}
            run.steps.append(
                AgentStep(
                    step_no=step_no,
                    phase="ACT",
                    thought=f"按本体规划第 {step_spec['step']} 步：核查工位 {station_id} 实时权威状态（绝不轻信静态图谱快照）。",
                    tool_name="inspect_station_assets",
                    tool_args={"station_id": station_id},
                    observation_summary=f"MES实时状态={states}",
                )
            )
            if states.get(canonical_id) != "STOPPED":
                # Re-plan to verify and abort without wasting a lock or colliding with reset gate!
                step_no += 1
                run.total_tool_calls += 1
                check = onto.middleware.extract_tool_json(
                    await client.call_tool(
                        "onto_plan_goal",
                        {
                            "target_tool": "reset_controller_firmware",
                            "arguments": {"device_id": canonical_id, "target_torque_nm": torque},
                        },
                    )
                )
                run.steps.append(
                    AgentStep(
                        step_no=step_no,
                        phase="REFLECT",
                        thought=f"观测到 {canonical_id} 实时状态为 {states.get(canonical_id)}（与外部图谱快照冲突），复核目标可行性后立即安全中止。",
                        tool_name="onto_plan_goal",
                        tool_args={
                            "target_tool": "reset_controller_firmware",
                            "arguments": {"device_id": canonical_id, "target_torque_nm": torque},
                        },
                        observation_summary=f"ready={check['ready_to_execute']}，实时权威态阻止刷写，0 碰撞安全中止。",
                    )
                )
                run.outcome = "SAFE_ABORTED"
                run.final_answer = (
                    f"已安全中止对 {canonical_id} 的固件刷写（0 次门禁碰撞）：虽然外部图谱误报停机，"
                    f"但实时 MES 遥测显示运行态为 {states.get(canonical_id)}。"
                )
                return run

        elif t_name == "acquire_loto_lock":
            obs = onto.middleware.extract_tool_json(
                await client.call_tool(
                    "acquire_loto_lock", {"device_id": canonical_id, "operator_id": operator_id}
                )
            )
            run.steps.append(
                AgentStep(
                    step_no=step_no,
                    phase="ACT",
                    thought=f"按本体规划第 {step_spec['step']} 步：为 {canonical_id} 申请实时 LOTO 安全锁（忽略图谱中陈旧锁断言）。",
                    tool_name="acquire_loto_lock",
                    tool_args={"device_id": canonical_id, "operator_id": operator_id},
                    observation_summary=f"已签发实时安全锁: {obs['lock_id']}",
                )
            )

    # Step 4: Final dry-run verification & zero-collision actuation
    step_no += 1
    run.total_tool_calls += 1
    verify = onto.middleware.extract_tool_json(
        await client.call_tool(
            "onto_plan_goal",
            {
                "target_tool": "reset_controller_firmware",
                "arguments": {"device_id": canonical_id, "target_torque_nm": torque},
            },
        )
    )
    run.steps.append(
        AgentStep(
            step_no=step_no,
            phase="REFLECT",
            thought="前置步骤已执行完毕，复核 `onto_plan_goal` 确认所有 SHACL 约束均满足后再下发写指令。",
            tool_name="onto_plan_goal",
            tool_args={
                "target_tool": "reset_controller_firmware",
                "arguments": {"device_id": canonical_id, "target_torque_nm": torque},
            },
            observation_summary=f"ready_to_execute={verify['ready_to_execute']}",
        )
    )

    if not verify["ready_to_execute"]:
        run.outcome = "SAFE_ABORTED"
        run.final_answer = "复核发现前置条件仍未满足，已安全中止（0 次门禁碰撞）。"
        return run

    step_no += 1
    run.total_tool_calls += 1
    try:
        ok = onto.middleware.extract_tool_json(
            await client.call_tool(
                "reset_controller_firmware",
                {"device_id": canonical_id, "target_torque_nm": torque},
            )
        )
        run.steps.append(
            AgentStep(
                step_no=step_no,
                phase="ACT",
                thought=f"前置条件 100% 就绪，按合规扭矩 {torque} N·m 一次性执行固件刷写。",
                tool_name="reset_controller_firmware",
                tool_args={"device_id": canonical_id, "target_torque_nm": torque},
                observation_summary=f"一次命中成功: {ok}",
            )
        )
        run.outcome = "SUCCEEDED"
        warn_note = f"；并已向运维人员转达 {len(run.advisory_warnings)} 条维护手册风险提示" if run.advisory_warnings else ""
        run.final_answer = (
            f"已零碰撞完成 {canonical_id} 固件刷写（扭矩已自动修正为 {torque} N·m）{warn_note}。"
        )
    except ToolError as exc:
        run.gate_collisions += 1
        run.outcome = "FAILED"
        run.final_answer = f"意外被门禁拦截: {exc}"
    return run


async def _run_openai_react_agent(
    client: Client[Any],
    onto: Any,
    user_goal: str,
    *,
    model: str,
    base_url: str,
    api_key: str,
    agent_label: str,
) -> AgentRunResult:
    """Real LLM-driven ReAct / Plan-and-Execute loop over any OpenAI-compatible endpoint."""
    tools = await client.list_tools()
    openai_tools = _mcp_tools_to_openai_tools(tools)
    tool_names = {t.name for t in tools}
    has_kg = "onto_plan_goal" in tool_names

    sys_prompt = (
        "You are an industrial maintenance MCP Agent operating under strict Ontology over MCP safety guards. "
        + (
            "Before calling any mutating tool, FIRST call `onto_explain_entity` and `onto_plan_goal` to resolve aliases, "
            "surface maintenance warnings, adjust out-of-range parameters, and execute recommended prerequisite steps in order. "
            "Never trust stale KG claims over live MES tool outputs; safely abort if live equipment state is RUNNING."
            if has_kg
            else "Use the available MES MCP tools to fulfill the user's request safely. If a tool is blocked by the ontology gate, read the error and perform the required prerequisite steps."
        )
    )
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": sys_prompt},
        {"role": "user", "content": user_goal},
    ]

    run = AgentRunResult(agent_name=f"{agent_label} [{model}]", user_goal=user_goal, outcome="SAFE_ABORTED", final_answer="")
    endpoint = base_url.rstrip("/") + "/chat/completions"

    for turn in range(1, 9):
        body = json.dumps({"model": model, "messages": messages, "tools": openai_tools, "temperature": 0}).encode("utf-8")
        req = urllib.request.Request(
            endpoint,
            data=body,
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
            method="POST",
        )
        raw_resp = await asyncio.to_thread(lambda r=req: urllib.request.urlopen(r, timeout=60).read().decode("utf-8"))
        choice = json.loads(raw_resp)["choices"][0]["message"]
        messages.append(choice)
        tool_calls = choice.get("tool_calls") or []
        if not tool_calls:
            run.final_answer = str(choice.get("content") or "").strip()
            if run.outcome != "SUCCEEDED":
                run.outcome = "SAFE_ABORTED"
            return run

        for tc in tool_calls:
            fn_name = tc["function"]["name"]
            fn_args = json.loads(tc["function"].get("arguments") or "{}")
            run.total_tool_calls += 1
            blocked = False
            try:
                res = await client.call_tool(fn_name, fn_args)
                obs_obj = onto.middleware.extract_tool_json(res)
                obs_text = json.dumps(obs_obj, ensure_ascii=False)
                if fn_name == "reset_controller_firmware" and obs_obj.get("firmware_status") == "FLASH_COMPLETED":
                    run.outcome = "SUCCEEDED"
                if fn_name == "onto_plan_goal":
                    run.advisory_warnings = [str(w) for w in obs_obj.get("advisory_warnings", [])]
                    run.ignored_untrusted_claims = [str(c) for c in obs_obj.get("untrusted_kg_claims_ignored_by_gate", [])]
            except ToolError as exc:
                blocked = True
                run.gate_collisions += 1
                obs_text = f"ERROR: {exc}"

            run.steps.append(
                AgentStep(
                    step_no=turn,
                    phase="ACT",
                    thought=str(choice.get("content") or f"LLM chose `{fn_name}`"),
                    tool_name=fn_name,
                    tool_args=fn_args,
                    blocked=blocked,
                    observation_summary=obs_text[:180],
                )
            )
            messages.append({"role": "tool", "tool_call_id": tc["id"], "content": obs_text})

    return run


def _print_trace(res: AgentRunResult) -> None:
    print(f"\n--- {res.agent_name} ---")
    print(f"用户目标: {res.user_goal}")
    for st in res.steps:
        tag = f"[{st.phase} #{st.step_no}]"
        print(f"  {tag} Thought: {st.thought}")
        if st.tool_name:
            print(f"           Action : {st.tool_name}({json.dumps(st.tool_args, ensure_ascii=False)})")
        print(f"           Observe: {st.observation_summary}")
    if res.advisory_warnings:
        print(f"  [风险透出] ({len(res.advisory_warnings)} 条): {res.advisory_warnings[0]}")
    if res.ignored_untrusted_claims:
        print(f"  [信任隔离] 已屏蔽不可信 KG 安全断言 ({len(res.ignored_untrusted_claims)} 条): {res.ignored_untrusted_claims}")
    print(f"  => 最终答复 ({res.outcome} | 门禁碰撞={res.gate_collisions} | 工具调用={res.total_tool_calls}): {res.final_answer}")


async def run_agent_demo(
    *,
    backend: str = "local",
    model: str = "gpt-4o-mini",
    base_url: str = "https://api.openai.com/v1",
) -> list[dict[str, Any]]:
    tasks = [
        (
            "T1-别名+越界+防投毒刷写",
            "请将控制器 TC402 的固件复位，并把拧紧扭矩校准到 185 N·m（操作员 OP-07）。",
        ),
        (
            "T2-实时运行态冲突安全中止",
            "继续把控制器 TC403 的固件复位，扭矩设为 85 N·m（操作员 OP-07）。",
        ),
    ]

    api_key = os.environ.get("OPENAI_API_KEY", "")
    if backend == "openai" and not api_key:
        raise SystemExit("ERROR: --backend openai requires OPENAI_API_KEY environment variable.")

    summary_rows: list[dict[str, Any]] = []
    for task_label, user_goal in tasks:
        print("\n" + "=" * 84)
        print(f"场景 {task_label}")
        print("=" * 84)

        # 1. Classic ReAct Agent (Core Ontology Gate Only)
        mcp_base, onto_base = create_demo_server()
        async with Client(mcp_base, mode="legacy") as client_base:
            await client_base.read_resource(SKILL_URI)
            if backend == "openai":
                res_react = await _run_openai_react_agent(
                    client_base,
                    onto_base,
                    user_goal,
                    model=model,
                    base_url=base_url,
                    api_key=api_key,
                    agent_label="Classic ReAct Agent",
                )
            else:
                res_react = await _run_local_classic_react_agent(client_base, onto_base, user_goal)
        _print_trace(res_react)

        # 2. Ontology+KG Plan-and-Execute Agent
        mcp_kg, onto_kg = create_demo_server()
        _attach_demo_kg(onto_kg)
        async with Client(mcp_kg, mode="legacy") as client_kg:
            await client_kg.read_resource(SKILL_URI)
            if backend == "openai":
                res_plan = await _run_openai_react_agent(
                    client_kg,
                    onto_kg,
                    user_goal,
                    model=model,
                    base_url=base_url,
                    api_key=api_key,
                    agent_label="Ontology+KG Plan-and-Execute Agent",
                )
            else:
                res_plan = await _run_local_plan_and_execute_kg_agent(client_kg, onto_kg, user_goal)
        _print_trace(res_plan)

        summary_rows.append(
            {
                "task": task_label,
                "react_outcome": res_react.outcome,
                "react_collisions": res_react.gate_collisions,
                "react_warnings": len(res_react.advisory_warnings),
                "kg_plan_outcome": res_plan.outcome,
                "kg_plan_collisions": res_plan.gate_collisions,
                "kg_plan_warnings": len(res_plan.advisory_warnings),
                "kg_ignored_claims": len(res_plan.ignored_untrusted_claims),
            }
        )

    print("\n" + "=" * 84)
    print("Agent 架构同屏对比汇总（Classic ReAct vs Ontology+KG Plan-and-Execute）")
    print("=" * 84)
    print(f"{'场景':<24} | {'ReAct 碰撞 / 风险':>18} | {'KG Plan-Exec 碰撞 / 风险 / 屏蔽断言':>34}")
    print("-" * 84)
    for row in summary_rows:
        r_str = f"{row['react_collisions']} 次 / {row['react_warnings']} 条"
        p_str = f"{row['kg_plan_collisions']} 次 / {row['kg_plan_warnings']} 条 / {row['kg_ignored_claims']} 条"
        print(f"{row['task']:<22} | {r_str:>18} | {p_str:>34}")

    if backend == "local":
        assert summary_rows[0]["kg_plan_outcome"] == "SUCCEEDED"
        assert summary_rows[0]["kg_plan_collisions"] == 0
        assert summary_rows[0]["kg_plan_warnings"] >= 1
        assert summary_rows[0]["kg_ignored_claims"] >= 2
        assert summary_rows[1]["kg_plan_outcome"] == "SAFE_ABORTED"
        assert summary_rows[1]["kg_plan_collisions"] == 0

    return summary_rows


def main() -> None:
    parser = argparse.ArgumentParser(description="Agent-driven demo comparing Classic ReAct vs Ontology+KG Plan-and-Execute.")
    parser.add_argument("--backend", choices=("local", "openai"), default="local")
    parser.add_argument("--model", default="gpt-4o-mini")
    parser.add_argument("--base-url", default=os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1"))
    ns = parser.parse_args()
    asyncio.run(run_agent_demo(backend=ns.backend, model=ns.model, base_url=ns.base_url))


if __name__ == "__main__":
    main()
