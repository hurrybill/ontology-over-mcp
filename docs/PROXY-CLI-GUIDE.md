# 在本地复现一次 MCP 工具拦截

这是独立开发者预览版。示例上游是一个返回固定数据的 Python 程序，没有连接产线、控制器或 Kubernetes 集群。

## 先看一组只改变上下文的请求

从[仓库首页](../README.md)安装后，在激活的 Python 3.11 虚拟环境中运行以下命令。

```bash
python examples/proxy/stdio_check.py
```

客户端启动独立的代理进程，代理再启动[模拟服务](../examples/proxy/legacy_third_party_mes_server.py)。[原始输出](stdio-output.txt)记录了四次调用。

| 目标与模拟参数 | 结果 | 依据 |
| --- | --- | --- |
| WS-10A · 185.0 | 拒绝，4 项 | 缺少类型、停机及锁的证据，且数值越界 |
| TC-402 · 185.0 | 拒绝，2 项 | 已查询到设备类型和停机状态，仍缺锁且越界 |
| TC-402 · 85.0 | 拒绝，1 项 | 只缺这台设备的锁 |
| TC-402 · 85.0 | 放行 | 中间调用了模拟上锁工具，代理查到了对应关系 |

![代理实测结果，三次拒绝、一次放行](stdio-run.png)

上图是本地脚本标准输出的排版截图。重试顺序写在脚本里，不能用来估算模型纠错成功率。

## 使用预置或编译后的规则

[预置配置](../examples/proxy/mes_proxy_config.json)的 `upstream` 指向模拟服务，`ontologies` 指向规则文件，`skills` 提供附带说明，`tool_contracts` 确定哪些工具要检查、从返回值提取哪些字段。检查配置时会解析 Turtle、计算摘要并核对引用，离线验证无法确认远端工具是否存在。

```bash
onto-mcp-proxy validate -c examples/proxy/mes_proxy_config.json --json
onto-mcp-proxy compile -i examples/packs/manufacturing_loto/SKILL.md \
  -o compiled-mes --upstream-cmd "python ../examples/proxy/legacy_third_party_mes_server.py"
python examples/proxy/stdio_check.py compiled-mes/proxy-config.json
```

`compile` 接受独立的 YAML 文件，或含 `ontology-guard` 代码块的 Markdown 文件。需指定 `--upstream-cmd` 或 `--upstream-url`。示例中的 `../examples` 相对生成的配置目录解析。`init --dir guard` 可生成脚手架，其中的上游命令会主动退出，需要自行配置可信服务。

## 接入边界与进阶选项

- `onto-mcp-proxy serve -c examples/proxy/mes_proxy_config.json` 默认以 `stdio` 启动，启动信息走标准错误流。`--audit-log` 将日志以非阻塞异步方式追加到 JSONL 文件，内置常见敏感键脱敏，并支持 `--redact-args`（仅记录参数键名）与 `--hash-session-id`（哈希会话标识）。
- 传统有状态客户端可用 `Client(..., mode="legacy")`。现代无状态 MCP / Streamable HTTP 可启用 `-t streamable-http --stateless-http --state-db ./workflows.sqlite`，并通过请求 `_meta["io.github.hurrybill.ontology/workflowId"]`、`X-Ontology-Workflow-Id` 请求头或服务端 HMAC-SHA256 签名凭据（`WorkflowReceiptCodec`）在跨请求/跨进程间延续工作流事实。
- 单值字面量属性默认启用覆盖更新（`cardinality="replace"`），工具契约支持声明式撤销（`retracts`）与逐事实过期（`--fact-ttl` / `emits.ttl_seconds`），会话存储内置空闲 TTL 与 LRU 淘汰（`--session-ttl`）。
- 推理默认运行在后台线程（`--reasoner-mode thread`）避免阻塞异步事件循环；需要可强制中断的超时熔断时可切换为 `--reasoner-mode process`（独立 `spawn` 子进程超时强杀），也可通过 `--reasoner-engine auto|rust|python|owlrl` 显式指定推理引擎（安装可选 Rust 无 GIL 内核后默认优先走 Rust，详见 [Rust 加速内核指南](RUST-BACKEND.md)）及 `--locale en` 切换英文诊断输出。
- 工具必须有对应契约才会被检查。上游仍需执行授权、实时状态检查及实际的设备保护。可在 `ontologies[]` 中通过 `sha256` 固定外部预期摘要以防止本地规则文件被篡改。
- **可插拔扩展组件（`extensions`）**：可在 `proxy-config.json` 中通过 `"extensions": {"kg": {...}}` 按需挂载外接知识图谱与本体规划扩展（示例见 [`examples/kg/mes_kg_proxy_config.json`](../examples/kg/mes_kg_proxy_config.json)，完整用法与 ReAct / Plan-and-Execute Agent 演示见 [知识图谱扩展指南](KG-EXTENSION-GUIDE.md)）；未配置时核心代理保持零额外工具与零额外开销。
- [中文设计稿](SEP-ontology-over-mcp.md)和[英文讨论稿](SEP-Discussion-Ontology-Extension.md)描述了可能的扩展方式，尚未进入 MCP 正式提案流程。
