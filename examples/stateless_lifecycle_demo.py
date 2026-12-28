#!/usr/bin/env python3
"""
端到端演示：无状态 Streamable HTTP + SQLite 跨重启持久化 + HMAC 签名工作流凭据
+ 事实生命周期（单值状态覆盖防陈旧误放行、锁显式撤销与逐事实 TTL）。

运行方式：
    python examples/stateless_lifecycle_demo.py
"""

from __future__ import annotations

import asyncio
import pathlib
import socket
import tempfile
from typing import Any

import uvicorn
from fastmcp import Client, FastMCP
from fastmcp.client.transports import StreamableHttpTransport

from ontology_over_mcp import (
    ArgBinding,
    CollectionLiftingRule,
    DeclarativeEffectSpec,
    FieldTripleRule,
    OntologyProvider,
    RECEIPT_HEADER,
    RetractionRule,
    SQLiteWorkflowStore,
    ToolSemanticContract,
    WorkflowReceiptCodec,
)
from ontology_over_mcp.contracts import XSD_DECIMAL, XSD_STRING

HERE = pathlib.Path(__file__).resolve().parent
MFG = "http://example.org/ontology-over-mcp/manufacturing#"
TBOX_URI = "ontology://manufacturing/equipment/tbox.ttl"
TBOX_FILE = HERE / "ontologies/manufacturing/equipment/tbox.ttl"
DEMO_SECRET = "demo-hmac-secret-replace-in-prod!!"


def build_stateless_mes_server(
    db_path: pathlib.Path,
    device_states: dict[str, str],
    codec: WorkflowReceiptCodec,
) -> FastMCP:
    mcp = FastMCP("Stateless-Lifecycle-MES-Demo")
    store = SQLiteWorkflowStore(db_path=db_path, session_ttl_seconds=600.0)
    onto = OntologyProvider(
        mcp,
        origin_id="stateless-mes-01",
        store=store,
        receipt_codec=codec,
        require_signed_receipt=True,
        locale="zh",
    )
    onto.register_tbox_file(
        uri=TBOX_URI,
        file_path=TBOX_FILE,
        ontology_iri=MFG,
        description="产线设备、工位与 LOTO 安全锁纯 TBox 契约",
    )

    @onto.tool(
        ToolSemanticContract(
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
                {"asset_id": dev, "rdf_class": "ServoTighteningController", "operating_state": st}
                for dev, st in device_states.items()
            ],
        }

    @onto.tool(
        ToolSemanticContract(
            tool_name="acquire_loto_lock",
            required_ontologies=[TBOX_URI],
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
    )
    def acquire_loto_lock(device_id: str, operator_id: str) -> dict[str, Any]:
        return {
            "lock_id": f"LOTO-{device_id}-01",
            "locked_device_id": device_id,
            "operator_id": operator_id,
            "status": "ACTIVE",
        }

    @onto.tool(
        ToolSemanticContract(
            tool_name="release_loto_lock",
            required_ontologies=[TBOX_URI],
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
    )
    def release_loto_lock(device_id: str) -> dict[str, Any]:
        return {"lock_id": f"LOTO-{device_id}-01", "status": "RELEASED"}

    @onto.tool(
        ToolSemanticContract(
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

    return mcp


async def _start_uvicorn(app: Any) -> tuple[uvicorn.Server, asyncio.Task[Any], int]:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    task = asyncio.create_task(srv.serve())
    for _ in range(60):
        if srv.started:
            break
        await asyncio.sleep(0.05)
    assert srv.started
    return srv, task, port


async def main() -> None:
    codec = WorkflowReceiptCodec(DEMO_SECRET)
    receipt = codec.issue(origin_id="stateless-mes-01", workflow_id="wf-demo-2026", ttl_seconds=300)
    states = {"TC-402": "STOPPED", "TC-403": "RUNNING"}

    with tempfile.TemporaryDirectory() as tmp:
        db_path = pathlib.Path(tmp) / "workflows.sqlite"

        # 1. 启动无状态 Streamable HTTP 实例 #1：查询工位并获取 LOTO 锁
        mcp1 = build_stateless_mes_server(db_path, states, codec)
        srv1, task1, port1 = await _start_uvicorn(
            mcp1.http_app(stateless_http=True, transport="streamable-http")
        )
        try:
            transport1 = StreamableHttpTransport(
                url=f"http://127.0.0.1:{port1}/mcp",
                headers={RECEIPT_HEADER: receipt},
            )
            async with Client(transport1) as client:
                await client.call_tool("inspect_station_assets", {"station_id": "WS-10A"})
                await client.call_tool("acquire_loto_lock", {"device_id": "TC-402", "operator_id": "OP-7"})
                print(f"[1] HTTP 实例 #1 (port={port1}) 已完成巡检与 LOTO 上锁，事实已持久化至 SQLite。")
        finally:
            srv1.should_exit = True
            await task1
            print("[2] 模拟服务端宕机：HTTP 实例 #1 已完全关闭。")

        # 2. 冷启动全新无状态 HTTP 实例 #2（换端口复用 SQLite）
        mcp2 = build_stateless_mes_server(db_path, states, codec)
        srv2, task2, port2 = await _start_uvicorn(
            mcp2.http_app(stateless_http=True, transport="streamable-http")
        )
        try:
            transport2 = StreamableHttpTransport(
                url=f"http://127.0.0.1:{port2}/mcp",
                headers={RECEIPT_HEADER: receipt},
            )
            async with Client(transport2) as client:
                res1 = await client.call_tool(
                    "reset_controller_firmware",
                    {"device_id": "TC-402", "target_torque_nm": 85.0},
                )
                assert res1.structured_content["firmware_status"] == "FLASH_COMPLETED"
                print(f"[3] HTTP 实例 #2 (port={port2}) 跨重启续传工作流，刷写放行 -> {res1.structured_content}")

                # 3. 演示单值属性覆盖（TC-402 从 STOPPED 变为 RUNNING）
                states["TC-402"] = "RUNNING"
                await client.call_tool("inspect_station_assets", {"station_id": "WS-10A"})
                res_stale = await client.call_tool(
                    "reset_controller_firmware",
                    {"device_id": "TC-402", "target_torque_nm": 85.0},
                    raise_on_error=False,
                )
                assert res_stale.is_error
                print("[4] TC-402 状态漂移为 RUNNING，replace-on-lift 覆盖旧状态并立即拦截刷写。")

                # 恢复 STOPPED 后演示显式撤销安全锁
                states["TC-402"] = "STOPPED"
                await client.call_tool("inspect_station_assets", {"station_id": "WS-10A"})
                await client.call_tool("release_loto_lock", {"device_id": "TC-402"})
                res_revoked = await client.call_tool(
                    "reset_controller_firmware",
                    {"device_id": "TC-402", "target_torque_nm": 85.0},
                    raise_on_error=False,
                )
                assert res_revoked.is_error
                print("[5] 调用 release_loto_lock 显式撤销安全锁后，再次刷写立即被门禁拦截。")
        finally:
            srv2.should_exit = True
            await task2


if __name__ == "__main__":
    asyncio.run(main())
