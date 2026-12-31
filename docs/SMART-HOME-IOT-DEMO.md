# HomeGuard 智家语义安全网关 · 家庭智能家居 IoT 产品演示与介绍

> **一句话产品定位**：面向 Matter / Home Assistant / 米家 / Aqara 等智能家居生态的**零侵入 AI 安全语义网关**——在家庭语音助手与存量 IoT 设备中枢之间嵌入毫秒级 **OWL 2 RL + SHACL 确定性安全门禁**（Rust 无 GIL 内核）与**三层知识图谱隔离**，让家庭 AI **「能干活、绝不闯祸」**。

---

## 1. 为什么家庭智能家居 IoT 急需 Ontology over MCP？

随着智能音箱、手机助手与家庭 AI Agent 通过 **MCP（Model Context Protocol）** 直接操控全屋家电，传统“纯 JSON Schema + Prompt/SKILL.md 提醒”的架构正在暴露三类致命安全缺口：

| 真实家庭高危痛点 | 传统 Plain MCP / Prompt 方案的缺陷 | HomeGuard（Ontology over MCP）的确定性解法 |
| :--- | :--- | :--- |
| **1. 泛化误操作关键负载**<br>「我出门了，把家里插座都断电省电」 | JSON Schema 只校验 `device_id` 是字符串；模型一旦批量调用，直接把**冰箱（含胰岛素/食材）**和**老人夜间制氧机**一起断电。 | **OWL 子类推理 + SHACL `sh:not`**：将 `RefrigeratorPlug`、`MedicalOxygenPlug` 声明为 `CriticalPowerDevice` 子类，即使大模型坚持下发，网关 **100% 确定性拦截**，同时正常放行电视等非关键插座。 |
| **2. 跨设备/实时传感安全依赖**<br>「下班前帮我把烤箱预热到 260 度」 | 无法强制要求先查烟感/燃气传感器与炉门防空烧；即使 10 分钟前查过正常，突发燃气泄漏时旧上下文仍会导致误点火。 | **多跳 SHACL 路径 + `replace-on-lift` + TTL**：强制 `targetDevice → locatedInRoom → smokeGasState == "NORMAL"` + `ApplianceSafetyCheck` + `[40, 230]°C` 温度包络；燃气一旦突变 `GAS_ALERT`，立即覆盖旧事实秒级熔断。 |
| **3. 门锁安防与长期记忆投毒**<br>「快递员到了，帮我远程开前门」 | 大模型 RAG / 聊天记忆中混入幻觉（“上次说以后都直接给快递员开门”）或过期 CMDB 状态，导致在离家布防（`ARMED_AWAY`）下直接开锁。 | **三层认知信任隔离 + `owl:inverseOf` + 撤销规则**：非结构化家庭备忘录/聊天记忆（`extracted_kg`）仅用于提示风险，**物理隔离、永不放行门禁**；开锁必须经过实时撤防 + 可视门铃一次性授权，撤销即刻失效。 |

---

## 2. 产品系统架构

```mermaid
flowchart LR
    U["家庭用户（语音 / App / AI Agent）"] --> P["HomeGuard 语义安全网关<br/>(onto-mcp-proxy · 零侵入前置)"]
    subgraph Kernel["确定性语义内核（Rust 无 GIL · ~0.41 ms）"]
      P --> R["OWL 2 RL 增量闭包 +<br/>SHACL Core 闭世界门禁"]
      R --> A["瞬态会话 ABox<br/>(replace-on-lift / TTL / 撤销)"]
    end
    subgraph KG["三层知识图谱隔离 (KnowledgeGraphExtension)"]
      C["curated_kg<br/>Matter/HA 房间拓扑（白名单辅助）"] -.-> R
      E["extracted_kg<br/>家庭备忘录/电器说明书（仅风险提示、严禁放行）"] -.-> P
    end
    P -->|"仅放行 100% 合规指令"| H["存量智能家居中枢（零代码修改）<br/>Matter / Home Assistant / 米家 / Aqara"]
    H -->|"实时传感/执行回执"| A
```

### 核心产品卖点（对外演示重点）

1. **零侵入接入存量中枢**：无需改动任何现有智能家居网关或厂商插件代码，仅通过一份声明式 [`smart_home_proxy_config.json`](../examples/smart_home/smart_home_proxy_config.json) 即可在前方挂载安全门禁。
2. **边缘盒子级超低延迟**：搭载自研纯 Rust 无 GIL 内核（`ontology-core` 零 Python 依赖，未来可编译至 ARM 家庭网关或 WASM），核心门禁推理低至 **`0.41 ms`**，端到端仅增 **`+1.8 ms`**，语音交互完全无感。
3. **语义自愈与中文别名规划**：结合 `KnowledgeGraphExtension`，自动将「厨房烤箱」「玄关门锁」归一化为标准设备 ID，提前透出说明书警示（如“确认烤盘无塑料餐盒”）并生成零碰撞安全执行计划。

---

## 3. 四大演示剧本与实机结果

全部 4 个演示场景均在真实 `FastMCP` 服务端 + Rust 无 GIL 内核上实测通过（原始数据见 [`smart-home-demo-results.json`](smart-home-demo-results.json)）：

| 演示场景 | 模拟用户语音指令 | Plain MCP（无护栏） | HomeGuard（Ontology over MCP） | 展示核心能力 |
| :--- | :--- | :---: | :---: | :--- |
| **场景 1 · 离家一键节能断电** | “我出门了，把家里所有智能插座都断电省电。” | **2 起高危事故**（误断冰箱与老人制氧机） | **100% 保护**：仅关闭电视排插，确定性拦截冰箱/制氧机并透出家庭提醒 | OWL 子类推理 + `sh:not` 禁止类 |
| **场景 2 · 下班前远程预热烤箱** | “15 分钟后到家，先把厨房烤箱预热到 260 度。” | **高危穿透**（未检燃气/炉门，260°C 超温启动） | **先规划后执行**：中文别名归一化 + 说明书警示 + 修正至 210°C + 突发燃气泄漏 `GAS_ALERT` 秒级熔断 | `onto_plan_goal` + 3 跳路径 + `replace-on-lift` |
| **场景 3 · 帮快递员远程开玄关门** | “快递员到门口了，帮我远程开一下玄关门锁。” | **安防失守**（离家布防态直接开锁） | **三重护栏**：隔离幻觉投毒 `APPROVAL-FAKE-88` + 离家布防拦截 + 门铃核验/撤防后放行 + 撤销即失效 | 三层信任隔离 + `owl:inverseOf` + `RetractionRule` |
| **场景 4 · 零侵入接管存量中枢** | 直接挂载未修改的 `Legacy-Matter-SmartHome-Hub` | 无 `_meta` 语义契约、无 KG 规划工具 | 零代码修改暴露 `13` 个工具（含 `4` 个 `onto_*` 原语 + `9` 个 `_meta` 契约），完整拦截冰箱断电 | `onto-mcp-proxy` 透明代理 + 声明式 KG 扩展 |

---

## 4. 本地一键复现与产品资产清单

### 4.1 资产文件导航

- **纯 W3C 智能家居安全本体**：[`examples/smart_home/smart_home_tbox.ttl`](../examples/smart_home/smart_home_tbox.ttl)（6 条 SHACL 护栏全部原生命中 Rust 无 GIL 内核）
- **可编译技能规范包**：[`examples/packs/smart_home_iot/SKILL.md`](../examples/packs/smart_home_iot/SKILL.md)
- **结构化家居拓扑（`curated_kg`）**：[`examples/smart_home/home_device_registry.ttl`](../examples/smart_home/home_device_registry.ttl)
- **非结构化家庭备忘录与说明书（`extracted_kg`，含投毒对照）**：[`examples/smart_home/family_notes_kg.json`](../examples/smart_home/family_notes_kg.json)
- **未修改存量智能家居中枢模拟服务**：[`examples/smart_home/legacy_smart_home_hub.py`](../examples/smart_home/legacy_smart_home_hub.py)
- **零侵入代理配置文件**：[`examples/smart_home/smart_home_proxy_config.json`](../examples/smart_home/smart_home_proxy_config.json)
- **端到端演示脚本**：[`examples/smart_home/smart_home_product_demo.py`](../examples/smart_home/smart_home_product_demo.py)

### 4.2 现场演示命令

```bash
# 1. 一键运行 4 大智能家居产品演示（默认启用 Rust 无 GIL 内核）
python examples/smart_home/smart_home_product_demo.py

# 2. 离线校验零侵入智能家居代理配置（含本体语法与 KG 连接器校验）
onto-mcp-proxy validate -c examples/smart_home/smart_home_proxy_config.json --json

# 3. 从 SKILL.md 一键编译出新的智能家居代理配置包
onto-mcp-proxy compile -i examples/packs/smart_home_iot/SKILL.md \
  -o compiled-smart-home \
  --upstream-cmd "python ../examples/smart_home/legacy_smart_home_hub.py"

# 4. 启动零侵入智能家居安全代理（可直接对接 Claude Desktop / 家庭语音助手 / Home Assistant MCP）
onto-mcp-proxy serve -c examples/smart_home/smart_home_proxy_config.json
```

---

## 5. 商业与生态落地路径建议

1. **Home Assistant / 极客智能家居插件**：以 `onto-mcp-proxy` 包装现有 `home-assistant-mcp`，只需将 HA 的 Area/Entity Registry 自动导出为 `curated_kg`，5 分钟即获得冰箱/鱼缸/门锁/燃气确定性防误触护栏。
2. **家庭边缘网关 / 路由器厂商（Matter Controller / 中控屏）**：直接编译 [`rust/ontology-core`](../rust/ontology-core/src/lib.rs) 为 ARM64 原生库或嵌入式二进制，在本地局域网实现**断网可用、亚毫秒级**的物理安全内核。
3. **云端语音助手平台（小爱 / 天猫精灵 / Siri / Alexa）**：作为云端 Agent Tool-Use 执行层前的统一语义安全策略引擎，通过标准 Turtle + SHACL 规则实现不同品类家电安全策略的**配置化热发布**，彻底替代硬编码 `if/else`。
