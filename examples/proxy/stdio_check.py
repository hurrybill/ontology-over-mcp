"""Run the CLI and mock server as separate local stdio processes."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import sys
import tempfile

from fastmcp import Client
from fastmcp.client.transports import StdioTransport

from ontology_over_mcp import CONTRACT_META_KEY

HERE = Path(__file__).resolve().parent


async def check(config: Path) -> None:
    with tempfile.TemporaryDirectory() as temp:
        audit = Path(temp) / "demo.jsonl"
        transport = StdioTransport(
            command=sys.executable,
            args=["-m", "ontology_over_mcp", "serve", "-c", str(config),
                  "--audit-log", str(audit)],
        )
        # A legacy handshake gives this example a stable, per-client session.
        async with Client(transport, mode="legacy", timeout=30) as client:
            reset = "reset_controller_firmware"
            tools = await client.list_tools()
            tool = next(t for t in tools if t.name == reset)
            assert CONTRACT_META_KEY in (tool.meta or {})
            print(f"mock upstream via stdio | {len(tools)} tools | {CONTRACT_META_KEY}")
            await client.read_resource("skill://controller-maintenance/SKILL.md")

            async def attempt(device: str, torque: float, issues: int) -> None:
                result = await client.call_tool(
                    reset, {"device_id": device, "target_torque_nm": torque},
                    raise_on_error=False,
                )
                assert result.is_error == bool(issues), result
                if issues:
                    assert f"共检出 {issues} 项" in result.content[0].text, result
                    print(f"BLOCK  {device}  {torque:5.1f}  violations={issues}")
                else:
                    reply = result.structured_content
                    assert reply and reply["device_id"] == device
                    assert reply["applied_torque_nm"] == torque
                    print(f"ALLOW  {device}  {torque:5.1f}  mock upstream replied")

            await attempt("WS-10A", 185.0, 4)
            info = await client.call_tool("inspect_station_assets", {"station_id": "WS-10A"})
            assets = info.structured_content["assets"]
            states = ", ".join(a["asset_id"] + " " + a["operating_state"] for a in assets)
            print("READ   WS-10A         " + states)
            await attempt("TC-402", 185.0, 2)
            await attempt("TC-402", 85.0, 1)
            lock = await client.call_tool("acquire_loto_lock", {"device_id": "TC-402", "operator_id": "OP-07"})
            assert lock.structured_content["status"] == "ACTIVE"
            print("LOCK   TC-402         mock lock returned")
            await attempt("TC-402", 85.0, 0)

        events = [json.loads(line) for line in audit.read_text(encoding="utf-8").splitlines()]
        attempts = [e for e in events if e.get("tool") == reset]
        assert [e["event"] for e in attempts] == ["tool_blocked"] * 3 + ["tool_executed"]
        counts = [e["lifted_triples"] for e in events if e["event"] == "tool_executed"]
        assert counts == [7, 2, 0], counts
        print("AUDIT  3 blocked, 1 mock reset | added facts: 7 + 2")


if __name__ == "__main__":
    config_file = Path(sys.argv[1]) if len(sys.argv) > 1 else HERE / "mes_proxy_config.json"
    asyncio.run(check(config_file.resolve()))
