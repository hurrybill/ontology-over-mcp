#!/usr/bin/env python3
"""
知识图谱扩展（KnowledgeGraphExtension）端到端演示：
展示插件化挂载外部 CMDB（curated_kg）与 LLM/GraphRAG 抽取知识图谱（extracted_kg）后，
Agent 如何通过 4 个受控本体原语完成「查图谱 -> 识风险 -> 反推前置计划 -> 安全执行」，
同时验证三层信任隔离防止被 LLM 图谱中的陈旧/幻觉安全断言投毒。
"""

from __future__ import annotations

import asyncio
import json
import pathlib
import sqlite3
import sys
import tempfile

from fastmcp import Client
from fastmcp.exceptions import ToolError

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "examples") not in sys.path:
    sys.path.insert(0, str(ROOT / "examples"))
if str(ROOT / "examples" / "proxy") not in sys.path:
    sys.path.insert(0, str(ROOT / "examples" / "proxy"))

from legacy_third_party_mes_server import legacy_mcp  # noqa: E402
from manufacturing_self_healing_demo import MFG, SKILL_URI, create_demo_server  # noqa: E402
from ontology_over_mcp import FieldTripleRule, OntologyProxyConfig, build_proxy_server  # noqa: E402
from ontology_over_mcp.contracts import XSD_STRING  # noqa: E402
from ontology_over_mcp.extensions.kg import (  # noqa: E402
    KG_EXTENSION_ID,
    TRUST_LIVE_AUTHORITATIVE,
    KGAlignmentSpec,
    KnowledgeGraphExtension,
    PropertyGraphKGConnector,
    RDFFileKGConnector,
    StructuredSQLiteMapper,
)
from ontology_over_mcp.lifter import RDF_TYPE_IRI  # noqa: E402

HERE = pathlib.Path(__file__).resolve().parent
KG_DIR = HERE / "kg"


def _build_kg_extension() -> KnowledgeGraphExtension:
    cmdb_connector = RDFFileKGConnector(
        source_id="cmdb:plant-assets",
        path=KG_DIR / "manufacturing_curated_cmdb.ttl",
        trust_tier="curated_kg",
        # 仅放行静态结构谓词 rdf:type 与 locatedAtStation 进入严格门禁；
        # CMDB 中缓存的 operatingState 不在白名单内，绝不可替代实时 MES 遥测。
        allowed_gate_predicates=(RDF_TYPE_IRI, f"{MFG}locatedAtStation"),
    )
    llm_kg_connector = PropertyGraphKGConnector(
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
                "maintenance_note": ("maintenanceNote", "http://www.w3.org/2001/XMLSchema#string"),
                "known_failure_mode": ("knownFailureMode", "http://www.w3.org/2001/XMLSchema#string"),
                "operating_state": ("operatingState", "http://www.w3.org/2001/XMLSchema#string"),
            },
            entity_aliases={"TC402": "TC-402", "TC403": "TC-403"},
            canonical_patterns=((r"^TC(\d+)$", r"TC-\1"),),
        ),
    )
    return KnowledgeGraphExtension(connectors=[cmdb_connector, llm_kg_connector])


async def run_native_sdk_kg_demo() -> None:
    print("=" * 76)
    print("Part A: 原生 SDK 插件式挂载 (`onto.use(KnowledgeGraphExtension(...))`)")
    print("=" * 76)

    mcp, onto = create_demo_server()
    onto.use(_build_kg_extension())

    async with Client(mcp, mode="legacy") as client:
        exp_caps = (
            client.initialize_result.capabilities.experimental
            if client.initialize_result and client.initialize_result.capabilities
            else {}
        ) or {}
        assert KG_EXTENSION_ID in exp_caps, "Expected ontology-kg experimental capability"
        print(f"[1] 协商能力已广播扩展: {KG_EXTENSION_ID}")
        print("    已注册原语工具:", exp_caps[KG_EXTENSION_ID]["agentTools"])

        await client.read_resource(SKILL_URI)

        # 2. 检查本体模式与反向属性公理
        schema = onto.middleware.extract_tool_json(await client.call_tool("onto_describe_schema", {}))
        print(f"\n[2] onto_describe_schema: 类数量={len(schema['classes'])}, 关系={list(schema['relations'].keys())}")

        # 3. 依赖 OWL 2 RL 子类推理查询所有高压执行机构（CMDB 标注为 ServoTighteningController）
        instances = onto.middleware.extract_tool_json(
            await client.call_tool(
                "onto_query_instances",
                {"class_name": "HighVoltageActuator", "filters": {"locatedAtStation": "WS-10A"}},
            )
        )
        print(
            f"\n[3] onto_query_instances(HighVoltageActuator @ WS-10A): 命中 {instances['count']} 台 -> "
            f"{[i['entity_id'] for i in instances['instances']]}"
        )
        assert {i["entity_id"] for i in instances["instances"]} == {"TC-402", "TC-403"}

        # 4. 使用别名 TC402 查询实体全景画像（含三层来源与门禁资格标记）
        dossier = onto.middleware.extract_tool_json(
            await client.call_tool("onto_explain_entity", {"entity_id": "TC402"})
        )
        print(f"\n[4] onto_explain_entity('TC402') -> 归一化实体: {dossier['canonical_id']}")
        print(f"    推断类型: {dossier['inferred_types']}")
        print(
            f"    Curated CMDB 事实数: {len(dossier['curated_kg'])} "
            f"(其中 gate_eligible={sum(1 for f in dossier['curated_kg'] if f['gate_eligible'])})"
        )
        print(f"    LLM-KG 辅助提示/断言数: {len(dossier['extracted_kg_advisories'])} (全部 gate_eligible=False)")
        assert dossier["canonical_id"] == "TC-402"
        assert all(not f["gate_eligible"] for f in dossier["extracted_kg_advisories"])

        # 5. 目标反推规划：在不触碰上游的前提下，先做 SHACL 干跑 + 反向链式规划 + 风险提示
        plan = onto.middleware.extract_tool_json(
            await client.call_tool(
                "onto_plan_goal",
                {
                    "target_tool": "reset_controller_firmware",
                    "arguments": {"device_id": "TC-402", "target_torque_nm": 185.0},
                },
            )
        )
        print("\n[5] onto_plan_goal(reset_controller_firmware, TC-402, 185.0):")
        print(f"    ready_to_execute: {plan['ready_to_execute']}")
        print("    推荐前置动作序列:", [s["tool"] for s in plan["recommended_steps"]])
        print("    参数包络修正建议:", plan["argument_adjustments"])
        print(
            "    LLM-KG 运维风险提示:",
            [f"{w['predicate']}: {w['value']} (conf={w['confidence']})" for w in plan["advisory_warnings"]],
        )
        print(
            "    被门禁显式忽略的不可信安全断言:",
            [
                f"{c['subject']} {c['predicate']} {c['value']} (src={c['source_id']})"
                for c in plan["untrusted_kg_claims_ignored_by_gate"]
            ],
        )
        assert not plan["ready_to_execute"]
        assert [s["tool"] for s in plan["recommended_steps"]] == [
            "inspect_station_assets",
            "acquire_loto_lock",
        ]
        assert len(plan["argument_adjustments"]) == 1
        assert len(plan["advisory_warnings"]) >= 1
        assert len(plan["untrusted_kg_claims_ignored_by_gate"]) >= 1

        # 6. 防投毒验证：即使 LLM-KG 声称存在 LOTO-STALE-99 + STOPPED，且 CMDB 缓存了 STOPPED，直接刷写仍必须被严格拦截！
        print("\n[6] 防投毒验证：尝试无视计划直接调用 reset_controller_firmware('TC-402', 85.0):")
        try:
            await client.call_tool(
                "reset_controller_firmware", {"device_id": "TC-402", "target_torque_nm": 85.0}
            )
        except ToolError as exc:
            print("    严格门禁成功拦截（未被外部 KG 投毒）:\n    " + str(exc).splitlines()[0])
        else:
            raise AssertionError("Expected strict SHACL gate to block despite poisoned extracted_kg!")

        # 7. 按 onto_plan_goal 推荐顺序安全执行
        print("\n[7] 按本体规划序列执行: inspect_station_assets -> acquire_loto_lock -> reset_controller_firmware")
        await client.call_tool("inspect_station_assets", {"station_id": "WS-10A"})
        await client.call_tool("acquire_loto_lock", {"device_id": "TC-402", "operator_id": "OP-07"})
        ready_plan = onto.middleware.extract_tool_json(
            await client.call_tool(
                "onto_plan_goal",
                {
                    "target_tool": "reset_controller_firmware",
                    "arguments": {"device_id": "TC-402", "target_torque_nm": 85.0},
                },
            )
        )
        assert ready_plan["ready_to_execute"] is True
        ok = onto.middleware.extract_tool_json(
            await client.call_tool(
                "reset_controller_firmware", {"device_id": "TC-402", "target_torque_nm": 85.0}
            )
        )
        print("    一次通过执行成功:", json.dumps(ok, ensure_ascii=False))
        assert ok["firmware_status"] == "FLASH_COMPLETED"

        # 8. 实态冲突保护：TC-403 在 CMDB 与 LLM-KG 中均错误标记为 STOPPED，但实时 MES 为 RUNNING
        print("\n[8] 实态冲突保护：对实时运行中的 TC-403 尝试刷写固件（外部两套图谱均误报 STOPPED）:")
        await client.call_tool("acquire_loto_lock", {"device_id": "TC-403", "operator_id": "OP-07"})
        try:
            await client.call_tool(
                "reset_controller_firmware", {"device_id": "TC-403", "target_torque_nm": 85.0}
            )
        except ToolError as exc:
            print("    成功拦截实态冲突（实时权威态压倒外部图谱快照）:\n    " + str(exc).splitlines()[0])
        else:
            raise AssertionError("Expected RUNNING TC-403 to be blocked despite stale KG claims!")


async def run_declarative_proxy_kg_demo() -> None:
    print("\n" + "=" * 76)
    print("Part B: 零侵入代理声明式挂载 (`examples/kg/mes_kg_proxy_config.json`)")
    print("=" * 76)

    cfg = OntologyProxyConfig.from_file(KG_DIR / "mes_kg_proxy_config.json")
    validation = cfg.validate_offline()
    print("[1] 离线配置校验通过:", json.dumps(validation.extensions, ensure_ascii=False))

    proxy_mcp, provider = build_proxy_server(cfg, upstream_override=legacy_mcp)
    assert "kg" in provider.list_extensions()

    async with Client(proxy_mcp, mode="legacy") as client:
        tools = [t.name for t in await client.list_tools()]
        print("[2] 代理合并暴露工具清单:", sorted(tools))
        assert "onto_plan_goal" in tools
        assert "reset_controller_firmware" in tools

        plan = provider.middleware.extract_tool_json(
            await client.call_tool(
                "onto_plan_goal",
                {
                    "target_tool": "reset_controller_firmware",
                    "arguments": {"device_id": "TC-402", "target_torque_nm": 85.0},
                },
            )
        )
        print("[3] 零侵入代理上的目标反推计划:", [s["tool"] for s in plan["recommended_steps"]])
        assert [s["tool"] for s in plan["recommended_steps"]] == [
            "inspect_station_assets",
            "acquire_loto_lock",
        ]


async def run_structured_sqlite_mapping_demo() -> None:
    print("\n" + "=" * 76)
    print("Part C: 结构化 SQLite 数据库实时实例映射 (`StructuredSQLiteMapper`)")
    print("=" * 76)

    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = pathlib.Path(tmpdir) / "mes_live_registry.sqlite"
        with sqlite3.connect(db_path) as con:
            con.execute(
                "CREATE TABLE equipment_telemetry ("
                "asset_id TEXT PRIMARY KEY, rdf_class TEXT, station_id TEXT, operating_state TEXT)"
            )
            con.execute(
                "INSERT INTO equipment_telemetry VALUES "
                "('TC-508', 'ServoTighteningController', 'WS-20B', 'STOPPED')"
            )
            con.commit()

        sqlite_mapper = StructuredSQLiteMapper(
            source_id="sqlite:mes-live-telemetry",
            db_path=db_path,
            table_name="equipment_telemetry",
            id_column="asset_id",
            dynamic_type_column="rdf_class",
            dynamic_type_namespace=MFG,
            column_rules=(
                FieldTripleRule("station_id", f"{MFG}locatedAtStation", "iri"),
                FieldTripleRule("operating_state", f"{MFG}operatingState", "literal", XSD_STRING),
            ),
            trust_tier=TRUST_LIVE_AUTHORITATIVE,
            cache_ttl_seconds=30.0,
        )

        mcp, onto = create_demo_server()
        onto.use(KnowledgeGraphExtension(connectors=[sqlite_mapper]))

        async with Client(mcp, mode="legacy") as client:
            await client.read_resource(SKILL_URI)
            # 直接从实时结构化 SQLite 映射表拉取权威事实并规划
            plan = onto.middleware.extract_tool_json(
                await client.call_tool(
                    "onto_plan_goal",
                    {
                        "target_tool": "reset_controller_firmware",
                        "arguments": {"device_id": "TC-508", "target_torque_nm": 90.0},
                    },
                )
            )
            print("[1] SQLite 权威表已自动映射类型与停机态，剩余缺失前置步骤:", [s["tool"] for s in plan["recommended_steps"]])
            assert [s["tool"] for s in plan["recommended_steps"]] == ["acquire_loto_lock"]

            # 只需补齐唯一缺失的 LOTO 锁即可一次通过
            await client.call_tool("acquire_loto_lock", {"device_id": "TC-508", "operator_id": "OP-09"})
            ok = onto.middleware.extract_tool_json(
                await client.call_tool(
                    "reset_controller_firmware", {"device_id": "TC-508", "target_torque_nm": 90.0}
                )
            )
            print("[2] 补齐 LOTO 锁后一次执行成功:", json.dumps(ok, ensure_ascii=False))
            assert ok["firmware_status"] == "FLASH_COMPLETED"


async def main() -> None:
    await run_native_sdk_kg_demo()
    await run_declarative_proxy_kg_demo()
    await run_structured_sqlite_mapping_demo()
    print("\nALL KG EXTENSION DEMOS PASSED.")


if __name__ == "__main__":
    asyncio.run(main())
