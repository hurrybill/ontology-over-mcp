#!/usr/bin/env python3
"""
零侵入透明代理网关端到端演示：
在不修改 `legacy_third_party_mes_server.py` 任何一行源码的前提下，
加载 `mes_proxy_config.json`，通过 `build_proxy_server` 为第三方服务加上：
1. `tools/list` 动态 `_meta` 契约注入；
2. 外部伴生 `skill://` 与 `ontology://` 资源挂载；
3. `tools/call` 瞬态 ABox + OWL 2 RL + SHACL 拦截与 `.jsonl` 审计日志输出。
"""

from __future__ import annotations

import asyncio
import pathlib
import tempfile

from fastmcp import Client
from fastmcp.exceptions import ToolError

from legacy_third_party_mes_server import legacy_mcp
from ontology_over_mcp import CONTRACT_META_KEY, OntologyProxyConfig, build_proxy_server

HERE = pathlib.Path(__file__).resolve().parent
CONFIG_PATH = HERE / "mes_proxy_config.json"


async def run_zero_intrusion_proxy_demo() -> None:
    cfg = OntologyProxyConfig.from_file(CONFIG_PATH)

    with tempfile.TemporaryDirectory() as tmpdir:
        audit_file = pathlib.Path(tmpdir) / "proxy_audit.jsonl"
        # 此处可直接走 stdio 子进程 (不传 upstream_override)，也可直接挂载内存实例做毫秒级测试
        proxy_mcp, provider = build_proxy_server(
            cfg,
            audit_log_path=audit_file,
            upstream_override=legacy_mcp,
        )

        async with Client(proxy_mcp, mode="legacy") as client:
            # 1. 验证下游客户端通过 tools/list 能看到代理动态注入的 _meta 本体契约
            tools = await client.list_tools()
            reset_tool = next(t for t in tools if t.name == "reset_controller_firmware")
            injected_meta = getattr(reset_tool, "meta", None) or {}
            print("[1] 下游可见的动态注入 _meta 契约键:", list(injected_meta.keys()))
            assert CONTRACT_META_KEY in injected_meta

            # 2. 读取代理外挂的 示例技能，自动激活 TBox
            await client.read_resource("skill://controller-maintenance/SKILL.md")

            # 3. 拦截对第三方无保护接口的违规调用（上游危险函数根本不会被触发！）
            print("\n[2] 尝试直接刷写工位编码 WS-10A（上游原接口无保护，由透明代理网关拦截）:")
            try:
                await client.call_tool(
                    "reset_controller_firmware",
                    {"device_id": "WS-10A", "target_torque_nm": 185.0},
                )
            except ToolError as exc:
                print(str(exc))
            else:
                raise AssertionError("Expected the invalid reset to be blocked")

            # 4. 依次执行查询拓扑 -> 上锁 -> 合规刷写，验证转发成功
            await client.call_tool("inspect_station_assets", {"station_id": "WS-10A"})
            await client.call_tool("acquire_loto_lock", {"device_id": "TC-402", "operator_id": "OP-07"})
            ok_res = await client.call_tool(
                "reset_controller_firmware",
                {"device_id": "TC-402", "target_torque_nm": 85.0},
            )
            print("\n[3] 前置契约全部满足后，透明转发至第三方服务成功:")
            print("   ", provider.middleware.extract_tool_json(ok_res))

            print("\n[4] 落盘的 JSONL 神经符号审计轨迹:")
            for line in audit_file.read_text(encoding="utf-8").splitlines():
                print("   ", line)


if __name__ == "__main__":
    asyncio.run(run_zero_intrusion_proxy_demo())
