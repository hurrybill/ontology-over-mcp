# 知识图谱扩展组件（`extensions.kg`）使用与演示指南

> 核心 `ontology-over-mcp` 始终保持纯 TBox 推理与 SHACL 门禁极简内核（未挂载扩展时 0 额外工具、0 额外依赖）。外部知识图谱接入、结构化数据库映射与 Agent 本体查询/目标反推规划均以**可插拔扩展组件** [`KnowledgeGraphExtension`](../src/ontology_over_mcp/extensions/kg/extension.py) 提供。

## 1. 架构与三层认知信任隔离

```mermaid
flowchart TB
    subgraph Agent["MCP Agent (ReAct / Plan-and-Execute)"]
        A1["1. onto_explain_entity / onto_query_instances"]
        A2["2. onto_plan_goal (SHACL 干跑 + 反向链式规划)"]
        A3["3. 按规划顺序调用业务工具 (0 碰撞执行 / 安全中止)"]
    end

    subgraph Ext["KnowledgeGraphExtension (extensions.kg)"]
        C1["结构化表 / 实时工具\nlive_authoritative"]
        C2["企业 CMDB / RDF / SPARQL\ncurated_kg"]
        C3["LLM / GraphRAG / Neo4j 图谱\nextracted_kg"]
        L1["Core session.abox\n(门禁权威源)"]
        L2["curated_graph\n(仅白名单谓词可进门禁)"]
        L3["advisory_graph\n(严格隔离，永不进门禁)"]
        C1 --> L1
        C2 --> L2
        C3 --> L3
    end

    subgraph Gate["Core OntologyMiddleware (OWL 2 RL + SHACL)"]
        G1["build_gate_abox_async()\n= session.abox + 白名单 curated"]
        G2["严格 SHACL 前置门禁"]
        G1 --> G2
    end

    A1 --> Ext
    A2 --> Ext
    A2 --> G1
    L1 --> G1
    L2 -->|"仅 allowed_gate_predicates\n(默认 rdf:type)"| G1
    L3 -.->|"风险提示 + 屏蔽断言审计\nNEVER 满足严格门禁"| A2
    A3 --> G2
```

**Fail-Safe 核心不变量**：
1. `live_authoritative`（实时工具返回值、`StructuredSQLiteMapper` 权威映射）写入核心 `session.abox`，拥有最高裁决权。
2. `curated_kg`（经审计的 CMDB / 静态资产图谱）默认仅允许 `rdf:type` 等白名单静态结构谓词辅助门禁；即使 CMDB 缓存了陈旧的 `operatingState="STOPPED"`，不在白名单内也绝不能绕过实时检查。
3. `extracted_kg`（LLM / GraphRAG 从维修手册、工单、交接记录抽取的非结构化知识图谱）物理隔离在 `advisory_graph` 与 `advisory_provenance` 中，构造器与运行时双重禁止其进入严格 SHACL 门禁；同时会在 `onto_explain_entity` 与 `onto_plan_goal` 中以带置信度与出处的 `advisory_warnings` 与 `untrusted_kg_claims_ignored_by_gate` 透出给 Agent。

---

## 2. 一键运行演示 Demo

### 2.1 主流 Agent 架构驱动演示：Classic ReAct vs Ontology+KG Plan-and-Execute

[`examples/kg_react_agent_demo.py`](../examples/kg_react_agent_demo.py) 演示同一组自然语言维护指令下，两种 Agent 循环架构（`Thought -> MCP Tool Action -> Observation -> Reflect`）的同屏对比：

```bash
# 默认内置离线 ReAct / Plan-and-Execute 策略引擎（零 API Key，100% 可复现）
python examples/kg_react_agent_demo.py

# 切换至任意真实大模型（OpenAI / Gemini / DeepSeek / Ollama / vLLM 兼容端点）
export OPENAI_API_KEY="your-api-key"
python examples/kg_react_agent_demo.py --backend openai --model gpt-4o-mini
```

完整实测轨迹见 [`kg-agent-demo-output.txt`](kg-agent-demo-output.txt)，关键对比如下：

| 自然语言任务 | Classic ReAct（仅核心门禁） | Ontology+KG Plan-and-Execute |
| :--- | :--- | :--- |
| **T1**：将 `TC402` 固件复位并将扭矩校准到 `185 N·m`（未提及工位） | 首调即撞门禁（4 项违约），随后经 `inspect` + `lock` + 降扭矩重试成功；**未感知手册风险** | `onto_explain_entity` 自动归一化 `TC402 -> TC-402` 并从 CMDB 发现所属工位 `WS-10A`；`onto_plan_goal` 提前修正扭矩、透出 **3 条维护手册风险**、显式屏蔽 **2 条不可信图谱安全断言**（含伪造锁 `LOTO-STALE-99`），**0 碰撞一次成功** |
| **T2**：将 `TC403` 固件复位，扭矩 `85 N·m`（外部两套图谱均误报 `STOPPED`，实时 MES 为 `RUNNING`） | 首调撞门禁后复查发现 `RUNNING` 中止（**1 次碰撞**） | 按规划先核查实时 MES 发现 `RUNNING`，复核后**不申请冗余锁、0 碰撞安全中止**，并透出班次禁刷警告 |

### 2.2 三模式全栈能力演示（原生 SDK + 零侵入代理 + 结构化 SQLite 映射）

[`examples/kg_goal_planning_demo.py`](../examples/kg_goal_planning_demo.py) 依次演示 3 种生产接入形态（完整输出见 [`kg-demo-output.txt`](kg-demo-output.txt)）：

```bash
python examples/kg_goal_planning_demo.py
```

- **Part A（原生 SDK 插件挂载）**：`onto.use(KnowledgeGraphExtension(connectors=[cmdb, llm_kg]))`，演示 `onto_describe_schema`、`onto_query_instances`（OWL 2 RL 子类推理）、`onto_explain_entity("TC402")`、`onto_plan_goal` 与防投毒拦截。
- **Part B（零侵入代理声明式挂载）**：无需修改第三方上游服务，仅通过 [`examples/kg/mes_kg_proxy_config.json`](../examples/kg/mes_kg_proxy_config.json) 中的 `"extensions": {"kg": {...}}` 即自动挂载 4 个本体原语工具与外部双图谱，并支持 `onto-mcp-proxy validate -c examples/kg/mes_kg_proxy_config.json --json` 离线校验。
- **Part C（结构化 SQLite 权威映射）**：通过 `StructuredSQLiteMapper` 将实时关系表映射为 `live_authoritative` 实例；状态感知规划器识别类型与停机态已就绪，自动裁剪冗余 `inspect_station_assets`，仅规划 `['acquire_loto_lock']`。

---

## 3. 内置 5 类连接器速查

| 连接器类 | 适用数据源 | 默认信任层 | 声明式 `type` | 安全防护 |
| :--- | :--- | :---: | :---: | :--- |
| `RDFFileKGConnector` | `.ttl` / `.nt` / `.jsonld` / `.rdf` | `curated_kg` | `rdf_file` | mtime 缓存、有界 k-hop BFS 与三元组上限 |
| `PropertyGraphKGConnector` | Neo4j / GraphRAG `{nodes, edges}` JSON | `extracted_kg` | `property_graph_json` | `KGAlignmentSpec` 别名/正则归一化，永不进门禁 |
| `SPARQLKGConnector` | W3C SPARQL 1.1 HTTP（Fuseki / GraphDB / Oxigraph） | `curated_kg` | `sparql` | 严格 IRI 注入拦截、`VALUES`/`LIMIT` 与超时控制 |
| `StructuredSQLiteMapper` | SQLite 结构化业务表 | `live_authoritative` | `sqlite_table` | 严格表/列标识符正则校验 + 参数化 SQL 查询 |
| `Neo4jBoltKGConnector` | 原生 Neo4j Bolt（`pip install "ontology-over-mcp[neo4j]"`） | `extracted_kg` | `neo4j_bolt` | 参数化 Cypher、懒加载驱动、支持 Mock 注入 |

---

## 4. 评测报告与扩展开发

- 完整量化对比（6 项维护目标 + 5 项对抗防投毒 + 未挂载零影响不变性）见 [测评与可靠性验证报告（第 4 节）](EVALUATION.md#4-知识图谱扩展extensionskg目标规划与防投毒测评) 及原始数据 [`eval-kg-results.json`](eval-kg-results.json)。
- 自定义第三方扩展只需继承 `OntologyExtension`，并通过 `provider.use(...)` 或在独立 Python 包的 `pyproject.toml` 中声明 `[project.entry-points."ontology_over_mcp.extensions"]` 即可自动被 `ExtensionRegistry` 发现。
