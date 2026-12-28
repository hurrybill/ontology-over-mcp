"""
Integration tests for:
- Fact lifecycle: replace-on-lift preventing stale state bypass, explicit `RetractionRule` revocation,
  and per-fact TTL expiration
- Session eviction: LRU max_sessions, idle TTL expiration, bounded audit_trace
- Stateless MCP workflows: `_meta["io.github.hurrybill.ontology/workflowId"]`, `SQLiteWorkflowStore`
  across independent server instances, optional `RedisWorkflowStore`, HMAC-SHA256 `WorkflowReceiptCodec`
- Live Streamable HTTP (`stateless_http=True`) end-to-end verification with `X-Ontology-Workflow-Id`
- Runtime verification of the compiled `k8s_safe_drain` skill pack (`sh:not`, subclass inference)
- `skill://` `on_read_resource` lazy loading & concurrent workflow calls
"""

from __future__ import annotations

import asyncio
import pathlib
import socket
import sys
import tempfile
import time
import unittest
from typing import Any

import uvicorn
from fastmcp import Client, FastMCP
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.exceptions import ToolError

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "examples" / "proxy"))

from legacy_third_party_mes_server import legacy_mcp  # noqa: E402
from ontology_over_mcp import (  # noqa: E402
    ArgBinding,
    CollectionLiftingRule,
    DeclarativeEffectSpec,
    FieldTripleRule,
    InMemoryWorkflowStore,
    OntologyProvider,
    OntologyProxyConfig,
    RECEIPT_META_KEY,
    RedisWorkflowStore,
    RetractionRule,
    SQLiteWorkflowStore,
    ToolSemanticContract,
    WORKFLOW_ID_META_KEY,
    WorkflowReceiptCodec,
    build_proxy_server,
    compile_guard_source,
)
from ontology_over_mcp.contracts import XSD_DECIMAL, XSD_STRING  # noqa: E402

MFG = "http://example.org/ontology-over-mcp/manufacturing#"
TBOX_URI = "ontology://manufacturing/equipment/tbox.ttl"
TBOX_FILE = ROOT / "examples/ontologies/manufacturing/equipment/tbox.ttl"


def _create_mutable_mes_server(
    *,
    store: Any = None,
    default_fact_ttl_seconds: float | None = None,
    receipt_codec: WorkflowReceiptCodec | None = None,
    require_signed_receipt: bool = False,
    locale: str = "en",
) -> tuple[FastMCP, OntologyProvider, dict[str, str]]:
    """Build a demo server whose device operating state can change dynamically between calls."""
    device_states = {"TC-402": "STOPPED", "TC-403": "RUNNING"}
    mcp = FastMCP("MutableMES")
    onto = OntologyProvider(
        mcp,
        origin_id="mutable-mes-01",
        store=store,
        default_fact_ttl_seconds=default_fact_ttl_seconds,
        receipt_codec=receipt_codec,
        require_signed_receipt=require_signed_receipt,
        locale=locale,
    )
    onto.register_tbox_file(
        uri=TBOX_URI,
        file_path=TBOX_FILE,
        ontology_iri=MFG,
        description="Mutable MES TBox",
    )
    onto.register_skill_file(
        uri="skill://controller-maintenance/SKILL.md",
        file_path=ROOT / "examples/skills/controller-maintenance/SKILL.md",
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
                {
                    "asset_id": dev,
                    "rdf_class": "ServoTighteningController",
                    "operating_state": state,
                }
                for dev, state in device_states.items()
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
        return {"device_id": device_id, "applied_torque_nm": target_torque_nm, "status": "OK"}

    return mcp, onto, device_states


class _FakeAsyncRedis:
    """Minimal async Redis stub testing `RedisWorkflowStore` without an external Redis server."""

    def __init__(self) -> None:
        self.data: dict[str, tuple[str, int | None]] = {}

    async def get(self, key: str) -> str | None:
        item = self.data.get(key)
        return item[0] if item else None

    async def set(self, key: str, value: str, ex: int | None = None) -> None:
        self.data[key] = (value, ex)

    async def delete(self, key: str) -> None:
        self.data.pop(key, None)


class TestLifecycleAndStatelessWorkflows(unittest.IsolatedAsyncioTestCase):
    async def test_replace_on_lift_blocks_stale_stopped_state_and_retraction_revokes_lock(self) -> None:
        mcp, onto, states = _create_mutable_mes_server()
        async with Client(mcp, mode="legacy") as client:
            # Verify skill:// lazy loading triggers ontology load before any tool call
            await client.read_resource("skill://controller-maintenance/SKILL.md")
            session_state = next(iter(onto.middleware.sessions.values()))
            self.assertIn(TBOX_URI, session_state.loaded_ontologies)

            await client.call_tool("inspect_station_assets", {"station_id": "WS-10A"})
            await client.call_tool("acquire_loto_lock", {"device_id": "TC-402", "operator_id": "OP-1"})
            ok1 = await client.call_tool(
                "reset_controller_firmware", {"device_id": "TC-402", "target_torque_nm": 85.0}
            )
            self.assertEqual(ok1.structured_content["status"], "OK")

            # 1. Device transitions STOPPED -> RUNNING; re-inspection MUST replace old STOPPED triple
            states["TC-402"] = "RUNNING"
            await client.call_tool("inspect_station_assets", {"station_id": "WS-10A"})
            with self.assertRaisesRegex(ToolError, "STOPPED"):
                await client.call_tool(
                    "reset_controller_firmware", {"device_id": "TC-402", "target_torque_nm": 85.0}
                )

            # Transition back to STOPPED -> passes again while lock is active
            states["TC-402"] = "STOPPED"
            await client.call_tool("inspect_station_assets", {"station_id": "WS-10A"})
            ok2 = await client.call_tool(
                "reset_controller_firmware", {"device_id": "TC-402", "target_torque_nm": 85.0}
            )
            self.assertEqual(ok2.structured_content["status"], "OK")

            # 2. Explicit retraction via release_loto_lock revokes active lock immediately
            await client.call_tool("release_loto_lock", {"device_id": "TC-402"})
            with self.assertRaisesRegex(ToolError, "hasActiveLock"):
                await client.call_tool(
                    "reset_controller_firmware", {"device_id": "TC-402", "target_torque_nm": 85.0}
                )

    async def test_per_fact_ttl_expiration(self) -> None:
        mcp, onto, _ = _create_mutable_mes_server(default_fact_ttl_seconds=0.45)
        async with Client(mcp, mode="legacy") as client:
            await client.call_tool("inspect_station_assets", {"station_id": "WS-10A"})
            await client.call_tool("acquire_loto_lock", {"device_id": "TC-402", "operator_id": "OP-1"})
            res = await client.call_tool(
                "reset_controller_firmware", {"device_id": "TC-402", "target_torque_nm": 85.0}
            )
            self.assertEqual(res.structured_content["status"], "OK")

            await asyncio.sleep(0.55)
            with self.assertRaisesRegex(ToolError, "HighVoltageActuator|hasActiveLock|STOPPED"):
                await client.call_tool(
                    "reset_controller_firmware", {"device_id": "TC-402", "target_torque_nm": 85.0}
                )
            st = next(iter(onto.middleware.sessions.values()))
            self.assertIn("facts_expired", [e["event"] for e in st.audit_trace])

    async def test_memory_store_lru_ttl_and_bounded_audit(self) -> None:
        store = InMemoryWorkflowStore(session_ttl_seconds=10.0, max_sessions=2, max_audit_entries=3)
        t0 = 1000.0
        s1 = await store.get_or_create(("o", "p", "w1"), now=t0)
        for i in range(5):
            s1.append_audit({"seq": i}, max_entries=store.max_audit_entries)
        self.assertEqual([e["seq"] for e in s1.audit_trace], [2, 3, 4])

        await store.get_or_create(("o", "p", "w2"), now=t0 + 1)
        await store.get_or_create(("o", "p", "w3"), now=t0 + 2)
        # w1 evicted by LRU
        keys = set(store.snapshot_legacy_sessions().keys())
        self.assertEqual(keys, {("o", "w2"), ("o", "w3")})

        # Idle TTL eviction removes both after t0 + 20
        removed = await store.prune_expired(now=t0 + 20)
        self.assertEqual(removed, 2)
        self.assertEqual(len(store.snapshot_legacy_sessions()), 0)

    async def test_sqlite_stateless_workflow_survives_server_restart(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = pathlib.Path(tmp) / "workflows.sqlite"

            # Server instance 1 handles inspect + lock under modern stateless Client (no mode="legacy")
            store1 = SQLiteWorkflowStore(db_path=db_path)
            mcp1, _, _ = _create_mutable_mes_server(store=store1)
            meta_wf = {WORKFLOW_ID_META_KEY: "wf-restart-01"}
            async with Client(mcp1) as c1:
                await c1.call_tool("inspect_station_assets", {"station_id": "WS-10A"}, meta=meta_wf)
                await c1.call_tool(
                    "acquire_loto_lock",
                    {"device_id": "TC-402", "operator_id": "OP-7"},
                    meta=meta_wf,
                )

            # Brand new server instance 2 pointing at the same SQLite DB executes reset cleanly
            store2 = SQLiteWorkflowStore(db_path=db_path)
            mcp2, _, _ = _create_mutable_mes_server(store=store2)
            async with Client(mcp2) as c2:
                res = await c2.call_tool(
                    "reset_controller_firmware",
                    {"device_id": "TC-402", "target_torque_nm": 85.0},
                    meta=meta_wf,
                )
                self.assertEqual(res.structured_content["status"], "OK")

                # Unrelated workflow ID is strictly isolated
                with self.assertRaisesRegex(ToolError, "hasActiveLock"):
                    await c2.call_tool(
                        "reset_controller_firmware",
                        {"device_id": "TC-402", "target_torque_nm": 85.0},
                        meta={WORKFLOW_ID_META_KEY: "wf-other"},
                    )

    async def test_redis_workflow_store_adapter(self) -> None:
        fake_redis = _FakeAsyncRedis()
        store = RedisWorkflowStore(client=fake_redis, session_ttl_seconds=120.0)
        mcp, _, _ = _create_mutable_mes_server(store=store)
        meta_wf = {WORKFLOW_ID_META_KEY: "wf-redis-1"}
        async with Client(mcp) as client:
            await client.call_tool("inspect_station_assets", {"station_id": "WS-10A"}, meta=meta_wf)
            await client.call_tool(
                "acquire_loto_lock", {"device_id": "TC-402", "operator_id": "OP-9"}, meta=meta_wf
            )
            res = await client.call_tool(
                "reset_controller_firmware",
                {"device_id": "TC-402", "target_torque_nm": 85.0},
                meta=meta_wf,
            )
            self.assertEqual(res.structured_content["status"], "OK")
        self.assertEqual(len(fake_redis.data), 1)
        stored_val, ex = next(iter(fake_redis.data.values()))
        self.assertEqual(ex, 120)
        self.assertIn("TC-402", stored_val)

    async def test_signed_workflow_receipt_enforcement(self) -> None:
        codec = WorkflowReceiptCodec("super-secret-signing-key-32-bytes!!")
        mcp, _, _ = _create_mutable_mes_server(receipt_codec=codec, require_signed_receipt=True)

        valid_token = codec.issue(origin_id="mutable-mes-01", workflow_id="wf-signed-1", ttl_seconds=60)
        wrong_origin = codec.issue(origin_id="other-origin", workflow_id="wf-signed-1", ttl_seconds=60)
        expired_token = codec.issue(
            origin_id="mutable-mes-01", workflow_id="wf-signed-1", ttl_seconds=1, now=time.time() - 10
        )

        async with Client(mcp) as client:
            # Missing receipt rejected
            with self.assertRaisesRegex(ToolError, "signed workflow receipt is required"):
                await client.call_tool("inspect_station_assets", {"station_id": "WS-10A"})

            # Tampered receipt rejected
            with self.assertRaisesRegex(ToolError, "Invalid workflow receipt"):
                await client.call_tool(
                    "inspect_station_assets",
                    {"station_id": "WS-10A"},
                    meta={RECEIPT_META_KEY: valid_token[:-4] + "AAAA"},
                )

            # Wrong origin rejected
            with self.assertRaisesRegex(ToolError, "origin mismatch"):
                await client.call_tool(
                    "inspect_station_assets",
                    {"station_id": "WS-10A"},
                    meta={RECEIPT_META_KEY: wrong_origin},
                )

            # Expired receipt rejected
            with self.assertRaisesRegex(ToolError, "expired"):
                await client.call_tool(
                    "inspect_station_assets",
                    {"station_id": "WS-10A"},
                    meta={RECEIPT_META_KEY: expired_token},
                )

            # Valid receipt carries stateless workflow end-to-end
            meta_ok = {RECEIPT_META_KEY: valid_token}
            await client.call_tool("inspect_station_assets", {"station_id": "WS-10A"}, meta=meta_ok)
            await client.call_tool(
                "acquire_loto_lock", {"device_id": "TC-402", "operator_id": "OP-1"}, meta=meta_ok
            )
            res = await client.call_tool(
                "reset_controller_firmware",
                {"device_id": "TC-402", "target_torque_nm": 85.0},
                meta=meta_ok,
            )
            self.assertEqual(res.structured_content["status"], "OK")

    async def test_stateless_streamable_http_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = pathlib.Path(tmp) / "http_workflows.sqlite"
            cfg = OntologyProxyConfig.from_file(ROOT / "examples/proxy/mes_proxy_config.json")
            proxy_mcp, _ = build_proxy_server(
                cfg,
                upstream_override=legacy_mcp,
                state_db_path=db_path,
                locale="en",
            )
            app = proxy_mcp.http_app(stateless_http=True, transport="streamable-http")

            # Bind an ephemeral localhost port
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
            sock.close()

            uvi_cfg = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
            server = uvicorn.Server(uvi_cfg)
            serve_task = asyncio.create_task(server.serve())
            try:
                # Wait for server startup
                for _ in range(50):
                    if server.started:
                        break
                    await asyncio.sleep(0.05)
                self.assertTrue(server.started)

                url = f"http://127.0.0.1:{port}/mcp"
                transport_a = StreamableHttpTransport(
                    url=url, headers={"X-Ontology-Workflow-Id": "http-wf-alpha"}
                )
                async with Client(transport_a) as client_a:
                    with self.assertRaisesRegex(ToolError, "HighVoltageActuator|hasActiveLock"):
                        await client_a.call_tool(
                            "reset_controller_firmware",
                            {"device_id": "TC-402", "target_torque_nm": 85.0},
                        )
                    await client_a.call_tool("inspect_station_assets", {"station_id": "WS-10A"})
                    await client_a.call_tool(
                        "acquire_loto_lock", {"device_id": "TC-402", "operator_id": "OP-7"}
                    )
                    ok = await client_a.call_tool(
                        "reset_controller_firmware",
                        {"device_id": "TC-402", "target_torque_nm": 85.0},
                    )
                    self.assertEqual(ok.structured_content["applied_torque_nm"], 85.0)

                # Separate stateless HTTP client with a different workflow header cannot reuse alpha's facts
                transport_b = StreamableHttpTransport(
                    url=url, headers={"X-Ontology-Workflow-Id": "http-wf-beta"}
                )
                async with Client(transport_b) as client_b:
                    with self.assertRaisesRegex(ToolError, "hasActiveLock"):
                        await client_b.call_tool(
                            "reset_controller_firmware",
                            {"device_id": "TC-402", "target_torque_nm": 85.0},
                        )
            finally:
                server.should_exit = True
                await serve_task

    async def test_compiled_k8s_safe_drain_pack_runtime_enforcement(self) -> None:
        k8s_md = (ROOT / "examples/packs/k8s_safe_drain/SKILL.md").read_text(encoding="utf-8")
        artifacts = compile_guard_source(k8s_md, is_markdown=True)

        upstream = FastMCP("MockK8s")

        @upstream.tool
        def inspect_cluster_nodes(cluster_id: str) -> dict[str, Any]:
            return {
                "cluster_id": cluster_id,
                "nodes": [
                    {"node_id": "cp-1", "node_role": "ControlPlaneNode", "env": "prod"},
                    {"node_id": "gpu-w1", "node_role": "DedicatedGPUWorker", "env": "prod"},
                ],
            }

        @upstream.tool
        def cordon_and_drain_node(node_id: str) -> dict[str, Any]:
            return {"receipt_id": f"drain-{node_id}", "drained_node_id": node_id}

        @upstream.tool
        def terminate_k8s_node(node_id: str, grace_period_sec: int) -> dict[str, Any]:
            return {"terminated": node_id, "grace_period_sec": grace_period_sec}

        with tempfile.TemporaryDirectory() as tmp:
            p = pathlib.Path(tmp)
            (p / "tbox.ttl").write_text(artifacts.turtle_tbox, encoding="utf-8")
            cfg_dict = artifacts.build_proxy_config_dict(
                tbox_rel_path="./tbox.ttl",
                upstream_cmd="python -V",
            )
            cfg = OntologyProxyConfig.from_dict(cfg_dict, base_dir=p)
            proxy_mcp, _ = build_proxy_server(cfg, upstream_override=upstream, locale="en")

            async with Client(proxy_mcp, mode="legacy") as client:
                await client.call_tool("inspect_cluster_nodes", {"cluster_id": "prod-us-1"})

                # ControlPlaneNode MUST be blocked from both drain and terminate
                with self.assertRaisesRegex(ToolError, "WorkerNode|Role Violation"):
                    await client.call_tool("cordon_and_drain_node", {"node_id": "cp-1"})
                with self.assertRaisesRegex(ToolError, "Control-Plane Guard|ControlPlaneNode"):
                    await client.call_tool(
                        "terminate_k8s_node", {"node_id": "cp-1", "grace_period_sec": 60}
                    )

                # DedicatedGPUWorker (subclass of WorkerNode) requires drain receipt first
                with self.assertRaisesRegex(ToolError, "DrainReceipt"):
                    await client.call_tool(
                        "terminate_k8s_node", {"node_id": "gpu-w1", "grace_period_sec": 60}
                    )

                await client.call_tool("cordon_and_drain_node", {"node_id": "gpu-w1"})

                # Out-of-bounds grace period blocked
                with self.assertRaisesRegex(ToolError, "Bounds Violation"):
                    await client.call_tool(
                        "terminate_k8s_node", {"node_id": "gpu-w1", "grace_period_sec": 5}
                    )

                # Valid termination succeeds
                ok = await client.call_tool(
                    "terminate_k8s_node", {"node_id": "gpu-w1", "grace_period_sec": 120}
                )
                self.assertEqual(ok.structured_content["terminated"], "gpu-w1")

    async def test_concurrent_calls_same_workflow_serialized_safely(self) -> None:
        mcp, _, _ = _create_mutable_mes_server()
        meta_wf = {WORKFLOW_ID_META_KEY: "wf-concurrent"}
        async with Client(mcp) as client:
            await client.call_tool("inspect_station_assets", {"station_id": "WS-10A"}, meta=meta_wf)
            await client.call_tool(
                "acquire_loto_lock", {"device_id": "TC-402", "operator_id": "OP-1"}, meta=meta_wf
            )
            results = await asyncio.gather(
                *[
                    client.call_tool(
                        "reset_controller_firmware",
                        {"device_id": "TC-402", "target_torque_nm": 85.0},
                        meta=meta_wf,
                    )
                    for _ in range(6)
                ]
            )
            self.assertEqual(len(results), 6)
            for res in results:
                self.assertEqual(res.structured_content["status"], "OK")


if __name__ == "__main__":
    unittest.main()
