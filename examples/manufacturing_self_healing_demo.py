#!/usr/bin/env python3
"""
原生 SDK 接入演示：使用 `OntologyProvider` 与 `@onto.tool` 构建原生支持「本体 over MCP」的服务端。
"""

from __future__ import annotations

import asyncio
import json
import pathlib
from typing import Any

from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError

from ontology_over_mcp import (
    ArgBinding,
    CollectionLiftingRule,
    DeclarativeEffectSpec,
    FieldTripleRule,
    OntologyProvider,
    ToolSemanticContract,
)
from ontology_over_mcp.contracts import XSD_DECIMAL, XSD_STRING

HERE = pathlib.Path(__file__).resolve().parent
MFG = "http://example.org/ontology-over-mcp/manufacturing#"
SKILL_URI = "skill://controller-maintenance/SKILL.md"
TBOX_URI = "ontology://manufacturing/equipment/tbox.ttl"

MOCK_PLANT_DB: dict[str, dict[str, Any]] = {
    "WS-10A": {
        "station_id": "WS-10A",
        "station_name": "前副车架总装拧紧工位",
        "assets": [
            {"asset_id": "TC-402", "rdf_class": "ServoTighteningController", "operating_state": "STOPPED"},
            {"asset_id": "TC-403", "rdf_class": "ServoTighteningController", "operating_state": "RUNNING"},
        ],
    }
}


def create_demo_server() -> tuple[FastMCP, OntologyProvider]:
    mcp = FastMCP("Ontology-over-MCP-SDK-Demo")
    onto = OntologyProvider(mcp, origin_id="demo-plant-mes-01")

    onto.register_tbox_file(
        uri=TBOX_URI,
        file_path=HERE / "ontologies/manufacturing/equipment/tbox.ttl",
        ontology_iri=MFG,
        description="产线设备、工位与 LOTO 安全锁纯 TBox 契约",
    )
    onto.register_skill_file(
        uri=SKILL_URI,
        file_path=HERE / "skills/controller-maintenance/SKILL.md",
    )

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
        if station_id not in MOCK_PLANT_DB:
            raise ToolError(f"Unknown station_id: {station_id}")
        return MOCK_PLANT_DB[station_id]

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
        return {
            "lock_id": f"LOTO-{device_id}-01",
            "locked_device_id": device_id,
            "operator_id": operator_id,
            "status": "ACTIVE",
        }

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
        return {
            "device_id": device_id,
            "applied_torque_nm": target_torque_nm,
            "firmware_status": "FLASH_COMPLETED",
        }

    return mcp, onto


async def main() -> None:
    mcp, onto = create_demo_server()
    print("ontology://catalog/index.json 本地清单摘要:")
    print(json.dumps(onto.list_ontologies_payload(), ensure_ascii=False, indent=2))

    async with Client(mcp, mode="legacy") as client:
        await client.read_resource(SKILL_URI)

        for label, call in [
            ("盲调工位编码", ("reset_controller_firmware", {"device_id": "WS-10A", "target_torque_nm": 185.0})),
            ("补齐拓扑查询", ("inspect_station_assets", {"station_id": "WS-10A"})),
            ("未上锁调控制器", ("reset_controller_firmware", {"device_id": "TC-402", "target_torque_nm": 185.0})),
            ("申请 LOTO 安全锁", ("acquire_loto_lock", {"device_id": "TC-402", "operator_id": "OP-07"})),
            ("合规刷写固件", ("reset_controller_firmware", {"device_id": "TC-402", "target_torque_nm": 85.0})),
        ]:
            print(f"\n--- {label}: {call[0]}({call[1]}) ---")
            try:
                res = await client.call_tool(call[0], call[1])
                if call[1].get("target_torque_nm") == 185.0:
                    raise AssertionError("Expected an out-of-range reset to be blocked")
                print("执行成功:", onto.middleware.extract_tool_json(res))
            except ToolError as exc:
                if call[0] != "reset_controller_firmware" or call[1]["target_torque_nm"] != 185.0:
                    raise
                print("被门禁拦截:\n" + str(exc))


if __name__ == "__main__":
    asyncio.run(main())
