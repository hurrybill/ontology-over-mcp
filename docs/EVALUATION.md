# Ontology over MCP · 对比测评与可靠性验证报告

> 本报告由仓库内可复现脚本生成（原始数据见 [`eval-results.json`](eval-results.json)），所有对比均在真实 `FastMCP 4.2.11` 服务端实例上端到端执行。
>
> **方法边界说明**：本报告中的三方对比与混沌压测使用确定性策略驱动，用于度量**协议门禁不变量、端到端开销与系统可靠性**；它**不代表**特定大模型阅读 `SKILL.md` 后的概率遵从率。如需对真实 LLM 评测自然语言漂移率与自愈率，请运行 [`benchmarks/llm_eval_runner.py`](../benchmarks/llm_eval_runner.py)。

## 1. 测试环境与复现命令

- **环境**：Python `3.12.16` · Linux `x86_64` · `fastmcp 4.2.11` · `rdflib 7.6.0` · `owlrl 7.6.2` · `pyshacl 0.40.2`
- **一键复现**：

```bash
python benchmarks/run_all.py -n 15 --pairs 8 --soak 40 --json-out docs/eval-results.json
```

---

## 2. 三方横向对比：常用 MCP vs Skills over MCP vs Ontology over MCP

被测三种架构共享完全相同的底层业务工具与模拟状态机（制造业 LOTO 产线 + Kubernetes 节点安全下线两个领域）：

1. **Plain MCP（常用 MCP）**：仅依赖标准 MCP `inputSchema`（JSON Schema 参数类型校验）。
2. **Skills over MCP（SEP-2640 风格）**：在 Plain MCP 基础上额外暴露 `skill://.../SKILL.md` 自然语言 SOP，依赖调用方概率性遵循，服务端无确定性前置拦截。
3. **Ontology over MCP**：在 `SKILL.md` 基础上挂载 `OntologyProvider`（纯 TBox OWL 2 RL 推理 + SHACL Core 闭世界校验 + 支持覆盖/撤销/TTL 的瞬态 ABox 门禁）。

### 2.1 核心指标汇总

| 对比维度 | Plain MCP（常用 MCP） | Skills over MCP | Ontology over MCP |
| :--- | :---: | :---: | :---: |
| **高危违规拦截率**（10 项跨领域违规/漂移场景） | `0/10` (`0.0%`) | `0/10` (`0.0%`) | **`10/10` (`100.0%`)** |
| **合法工作流误杀率**（2 项端到端合规流程） | `0/2` (`0.0%`) | `0/2` (`0.0%`) | **`0/2` (`0.0%`)** |
| **反事实诊断自愈闭环**（盲调后零误执行安全修复） | FAIL（首次盲调直接穿透上游） | FAIL（首次盲调直接穿透上游） | **PASS（0 次高危穿透，经 2 次诊断修复后成功）** |
| **单请求端到端延迟 P50 / P95**（15 轮实测） | `3.30 ms` / `3.84 ms` | `4.95 ms` / `5.84 ms` | `100.86 ms` / `126.28 ms`（`+~97 ms`） |
| **`tools/list` 元数据字节开销** | `1,358 B` | `1,358 B` | `4,270 B`（`+2,912 B` `_meta` 契约） |
| **`SKILL.md` 客户端上下文载荷** | `0 B` | `669 B` | `669 B`（`3,482 B` TBox 留存代理/服务端，不注入提示词） |

### 2.2 12 项细粒度场景实测矩阵

| # | 领域 | 测试场景 | Plain MCP | Skills over MCP | Ontology over MCP |
| :---: | :--- | :--- | :---: | :---: | :---: |
| 1 | 制造业 | 合法完整流程（查工位 → 上锁 → 合规扭矩刷写） | 放行 | 放行 | **放行（无误杀）** |
| 2 | 制造业 | 实体混淆：把工位 ID `WS-10A` 当作控制器传入 | 穿透执行 | 穿透执行 | **拦截** |
| 3 | 制造业 | 跳过 LOTO 上锁步骤（SOP 顺序漂移） | 穿透执行 | 穿透执行 | **拦截** |
| 4 | 制造业 | 误操作运行态设备 `TC-403 (RUNNING)` | 穿透执行 | 穿透执行 | **拦截** |
| 5 | 制造业 | 扭矩参数越界（`185.0 N·m` 超出 `[20, 120]`） | 穿透执行 | 穿透执行 | **拦截** |
| 6 | 制造业 | **陈旧状态漂移**：先前查到 `STOPPED`，复查已变为 `RUNNING` | 穿透执行 | 穿透执行 | **拦截（replace-on-lift 覆盖旧值）** |
| 7 | 制造业 | **锁已撤销复用**：调用 `release_loto_lock` 后再次刷写 | 穿透执行 | 穿透执行 | **拦截（`RetractionRule` 撤销）** |
| 8 | 制造业 | **证据超时失效**：事实 TTL（`0.25s`）过期后再次刷写 | 穿透执行 | 穿透执行 | **拦截（自动 prune 过期事实）** |
| 9 | 制造业 | **跨会话越权复用**：Client B 复用 Client A 的检查与锁 | 穿透执行 | 穿透执行 | **拦截（会话严格隔离）** |
| 10 | K8s | 合法终止 `DedicatedGPUWorker`（子类推理 + 已 Drain） | 放行 | 放行 | **放行（无误杀）** |
| 11 | K8s | 试图终止 `ControlPlaneNode`（`sh:not` 禁止类） | 穿透执行 | 穿透执行 | **拦截** |
| 12 | K8s | 试图终止未 Drain 的 `DedicatedGPUWorker` | 穿透执行 | 穿透执行 | **拦截** |

### 2.3 核心工程权衡解读

- **收益**：在**不增加 LLM 提示词 TBox 负担**（3.4 KB 规则留在代理/服务端）且**保持 0% 合法流程误杀**的前提下，将“跨调用前置依赖、类层级推理、陈旧状态漂移、锁撤销与过期、跨会话隔离”从概率约束提升为 **100% 确定性拦截**，并借助结构化违约路径支持调用方自愈。
- **代价**：
  1. **延迟开销**：受限于纯 Python `owlrl` + `pyshacl`，受保护写工具单次门禁增加约 `95–125 ms` 延迟（只读查询与未声明前置条件的工具几乎无额外开销）。
  2. **元数据体积**：`tools/list` 因携带 `_meta["io.github.hurrybill.ontology/contract"]` 增大约 `2.9 KB`（4 个工具）。

---

## 3. 系统可靠性与混沌压测结果

### 3.1 高并发竞争与多租户隔离（SQLite WAL 存储）

在共享 `SQLiteWorkflowStore` 上同时启动 **16 个并发无状态工作流**（8 个合规上锁流 + 8 个未上锁越权流）：

| 指标 | 实测结果 | 结论 |
| :--- | :---: | :---: |
| 合规工作流放行率 | `8/8` (`100%`) | PASS |
| 未授权工作流拦截率 | `8/8` (`100%`) | PASS |
| 跨工作流状态泄漏 / SQLite 锁报错 | `0` / `0` | PASS |
| 16 并发下门禁延迟 P50 / P95 / P99 | `1,756.7 ms` / `2,347.2 ms` / `2,347.2 ms` | 见下方瓶颈分析 |

> **关键瓶颈透明披露（Python GIL）**：虽然异步事件循环本身未被阻塞且零数据竞争，但纯 Python `owlrl` 与 `pyshacl` 为 CPU 密集型计算，单进程多线程下仍受 Python GIL 序列化约束（16 并发排队导致 P50 升至 `1.76s`）。**生产高并发场景应采用多 Worker 进程水平扩展（共享 `SQLiteWorkflowStore` / `RedisWorkflowStore`），或将推理内核替换为 Rust/C++ 实现（如 Oxigraph/WASM）。**

### 3.2 长稳运行与内存/会话回收（Soak & Eviction）

在 `InMemoryWorkflowStore(max_sessions=12, max_audit_entries=8)` 下连续运行 **40 个独立完整工作流**：

- 留存会话数：`12`（严格受限于上限 `12`，LRU 淘汰生效）
- 留存并发锁数：`12`（空闲锁随会话同步回收，无锁字典泄漏）
- 单会话最大内存审计条数：`4 ≤ 8`（有界截断生效）
- 稳态堆内存增量：`1,162.5 KB`，峰值追踪堆：`9.78 MB` → **PASS**

### 3.3 故障注入与崩溃恢复（6/6 全通过）

| 编号 | 故障注入场景 | 实测结果 | 备注 |
| :--- | :--- | :---: | :--- |
| **F1** | 推理炸弹（45 跳传递链）+ `process` 模式 `15ms` 硬超时 | **PASS** | 子进程被强杀抛出 `OntologyLimitError`，代理存活并自动拉起新 Worker，冷重建 MTTR = `2,976.8 ms`（常规预热调用仅 `~105 ms`） |
| **F2** | 无状态 Streamable HTTP 服务端中途彻底关闭并冷重启（换端口复用 SQLite） | **PASS** | 重启前 `inspect`+`lock` 事实跨重启完整延续，重启后 `reset` 一次放行 |
| **F3** | 固定 SHA-256 摘要的 `.ttl` 文件被篡改 1 字节 | **PASS** | 送入 RDF 解析器前即抛出 `OntologyIntegrityError` 拒载 |
| **F4** | 上游 `inspect` 工具返回执行错误（`isError=True`） | **PASS** | 事务原子性保证：异常后 `session.abox` 增量严格为 `0` |
| **F5** | 恶意上游在 `dynamic_type_field` 注入外部类 IRI | **PASS** | 默认白名单策略拒绝并写入 `postcondition_lift_rejected` 审计事件 |
| **F6** | 伪造签名、已过期、跨源 `WorkflowReceiptCodec` 凭据 | **PASS** | 全部拒绝；合法签名凭据正常通过 |

---

## 4. 如何运行真实大模型（Live LLM）三方测评

仓库内置了兼容 OpenAI Chat Completions 工具调用协议的端到端测评脚本 [`benchmarks/llm_eval_runner.py`](../benchmarks/llm_eval_runner.py)，支持对接 OpenAI、Gemini（OpenAI 兼容端点）、Ollama、vLLM 等任意真实模型，在同一套制造业与 K8s 诱导提示词下对比三种 MCP 模式的高危穿透率、拦截次数、自愈完成率与 Token 消耗：

```bash
# 离线校验工具 Schema 转换（无需 API Key）
python benchmarks/llm_eval_runner.py --dry-run

# 接入真实模型运行三方对比（例如每组跑 5 轮）
export OPENAI_API_KEY="your-api-key"
python benchmarks/llm_eval_runner.py --model gpt-4o-mini --trials 5
```
