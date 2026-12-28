#!/usr/bin/env python3
"""
端到端演示：从 `examples/packs/k8s_safe_drain/SKILL.md` 编译出纯 TBox 与代理配置，
挂载到零侵入透明代理网关上，演示：
1. `sh:not [ sh:class k8s:ControlPlaneNode ]` 禁止驱逐或终止控制面节点；
2. OWL 2 RL 子类推导（`DedicatedGPUWorker -> WorkerNode`）与逆属性推导（`drainsNode -> hasDrainReceipt`）；
3. 未 Drain 前拦截终止，完成 Drain 且宽限期在 `[30, 600]` 秒内后放行。

运行方式：
    python examples/k8s_safe_drain_demo.py
"""

from __future__ import annotations

import asyncio
import pathlib
import tempfile
from typing import Any

from fastmcp import Client, FastMCP

from ontology_over_mcp import OntologyProxyConfig, build_proxy_server, compile_guard_source

ROOT = pathlib.Path(__file__).resolve().parents[1]
K8S_SKILL = ROOT / "examples/packs/k8s_safe_drain/SKILL.md"


def build_mock_k8s_upstream() -> FastMCP:
    upstream = FastMCP("Unmodified-Mock-K8s-Server")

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
        return {"receipt_id": f"drain-{node_id}-01", "drained_node_id": node_id}

    @upstream.tool
    def terminate_k8s_node(node_id: str, grace_period_sec: int) -> dict[str, Any]:
        return {"terminated": node_id, "grace_period_sec": grace_period_sec, "status": "TERMINATED"}

    return upstream


async def main() -> None:
    artifacts = compile_guard_source(K8S_SKILL.read_text(encoding="utf-8"), is_markdown=True)
    upstream = build_mock_k8s_upstream()

    with tempfile.TemporaryDirectory() as tmp:
        p = pathlib.Path(tmp)
        (p / "tbox.ttl").write_text(artifacts.turtle_tbox, encoding="utf-8")
        assert artifacts.annotated_skill_md is not None
        (p / "SKILL.md").write_text(artifacts.annotated_skill_md, encoding="utf-8")
        cfg_dict = artifacts.build_proxy_config_dict(
            tbox_rel_path="./tbox.ttl",
            skill_rel_path="./SKILL.md",
            skill_uri="skill://k8s-safe-node-termination/SKILL.md",
            upstream_cmd="python -V",
        )
        cfg = OntologyProxyConfig.from_dict(cfg_dict, base_dir=p)
        proxy_mcp, _ = build_proxy_server(cfg, upstream_override=upstream, locale="zh")

        async with Client(proxy_mcp, mode="legacy") as client:
            await client.read_resource("skill://k8s-safe-node-termination/SKILL.md")
            nodes = await client.call_tool("inspect_cluster_nodes", {"cluster_id": "prod-us-1"})
            print("[1] 集群节点拓扑:", nodes.structured_content)

            r_cp = await client.call_tool(
                "terminate_k8s_node",
                {"node_id": "cp-1", "grace_period_sec": 60},
                raise_on_error=False,
            )
            assert r_cp.is_error
            print("[2] 终止控制面节点 cp-1 被拦截 (sh:not ControlPlaneNode)。")

            r_undrained = await client.call_tool(
                "terminate_k8s_node",
                {"node_id": "gpu-w1", "grace_period_sec": 60},
                raise_on_error=False,
            )
            assert r_undrained.is_error
            print("[3] 终止未 Drain 的 GPU 节点 gpu-w1 被拦截 (缺少 DrainReceipt)。")

            drain = await client.call_tool("cordon_and_drain_node", {"node_id": "gpu-w1"})
            print("[4] 已执行节点驱逐:", drain.structured_content)

            r_ok = await client.call_tool(
                "terminate_k8s_node",
                {"node_id": "gpu-w1", "grace_period_sec": 120},
            )
            assert r_ok.structured_content["status"] == "TERMINATED"
            print("[5] OWL 子类推导 + DrainReceipt 逆属性推导通过，终止放行:", r_ok.structured_content)


if __name__ == "__main__":
    asyncio.run(main())
