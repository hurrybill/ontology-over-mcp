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

## 接入边界

- `onto-mcp-proxy serve -c examples/proxy/mes_proxy_config.json` 等待 MCP 客户端通过标准输入输出通信。启动信息走标准错误流。`--audit-log` 可将日志追加到 JSONL 文件，可能包含参数和会话标识，演示只用模拟数据。
- 示例用 `Client(..., mode="legacy")` 建立有状态握手。新版无状态协议的请求之间没有这条会话关联。当前版本不会自动过期、撤销或清理旧事实，不适合长时间多租户部署。
- 工具必须有对应契约才会被检查。上游仍需执行授权、实时状态检查及实际的设备保护。只使用经过审查的配置和规则。摘要用于核对字节，无法判断发布者是否可信。
- [中文设计稿](SEP-ontology-over-mcp.md)和[英文讨论稿](SEP-Discussion-Ontology-Extension.md)描述了可能的扩展方式，尚未进入 MCP 正式提案流程。
