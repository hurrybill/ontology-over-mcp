"""Exercise state across actual FastMCP calls with the bundled simulated data."""
from __future__ import annotations

from pathlib import Path
import sys
from types import SimpleNamespace
import unittest

from fastmcp import Client
from fastmcp.exceptions import ToolError

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "examples"))
sys.path.insert(0, str(ROOT / "examples" / "proxy"))

from manufacturing_self_healing_demo import create_demo_server  # noqa: E402
from legacy_third_party_mes_server import legacy_mcp  # noqa: E402
from ontology_over_mcp import OntologyProxyConfig, build_proxy_server  # noqa: E402

RESET = "reset_controller_firmware"
ARGS = {"device_id": "TC-402", "target_torque_nm": 85.0}


class WorkflowTest(unittest.IsolatedAsyncioTestCase):
    async def test_inspect_lock_and_retry_same_arguments(self):
        server, provider = create_demo_server()
        async with Client(server, mode="legacy") as client:
            await client.call_tool("inspect_station_assets", {"station_id": "WS-10A"})
            with self.assertRaisesRegex(ToolError, "hasActiveLock"):
                await client.call_tool(RESET, ARGS)
            await client.call_tool("acquire_loto_lock", {"device_id": "TC-402", "operator_id": "OP-07"})
            result = await client.call_tool(RESET, ARGS)
            self.assertEqual(result.structured_content["firmware_status"], "FLASH_COMPLETED")
            with self.assertRaisesRegex(ToolError, "185.0"):
                await client.call_tool(RESET, dict(ARGS, target_torque_nm=185.0))
            with self.assertRaisesRegex(ToolError, "STOPPED"):
                await client.call_tool(RESET, dict(ARGS, device_id="TC-403"))
        # A fresh client cannot reuse another client's facts.
        async with Client(server, mode="legacy") as other:
            with self.assertRaisesRegex(ToolError, "hasActiveLock"):
                await other.call_tool(RESET, ARGS)
        self.assertEqual(sorted(len(s.abox) for s in provider.middleware.sessions.values()), [0, 9])

    async def test_proxy_audit_outcomes(self):
        config = OntologyProxyConfig.from_file(ROOT / "examples/proxy/mes_proxy_config.json")
        server, provider = build_proxy_server(config, upstream_override=legacy_mcp)
        async with Client(server, mode="legacy") as client:
            bad = await client.call_tool(
                RESET, {"device_id": "WS-10A", "target_torque_nm": 185.0}, raise_on_error=False
            )
            self.assertTrue(bad.is_error)
            await client.call_tool("inspect_station_assets", {"station_id": "WS-10A"})
            await client.call_tool("acquire_loto_lock", {"device_id": "TC-402", "operator_id": "OP-07"})
            result = await client.call_tool(RESET, ARGS)
            self.assertEqual(result.structured_content["applied_torque_nm"], 85.0)
        state, = provider.middleware.sessions.values()
        self.assertEqual([e["event"] for e in state.audit_trace], [
            "ontology_tbox_loaded", "tool_blocked", "tool_executed", "tool_executed", "tool_executed"
        ])
        self.assertEqual(len(state.audit_trace[1]["violations"]), 4)

    def test_missing_session_is_rejected(self):
        _, provider = create_demo_server()
        with self.assertRaises(ToolError):
            provider.middleware.get_session(SimpleNamespace(fastmcp_context=None))

    async def test_missing_shape_is_rejected(self):
        server, provider = create_demo_server()
        provider.contracts[RESET].precondition_shape = "urn:test:missing"
        async with Client(server, mode="legacy") as client:
            with self.assertRaisesRegex(ToolError, "Missing sh:targetClass"):
                await client.call_tool(RESET, ARGS)
