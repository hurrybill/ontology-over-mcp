# EmbodiOS 具身智能语义执行内核 · 「能力本体 + 工具本体 + 本体驱动执行」产品演示

> **一句话产品定位**：面向人形机器人、双臂移动操作机器人（ROS 2 / MoveIt 2 / CuRobo / VLA 大模型动作层）的**零侵入本体驱动执行内核**——用统一的**能力本体（Capability Ontology）+ 工具本体（Tool Ontology）+ 执行本体（Execution Ontology）**把“概率化大模型规划”转化为“零硬编码选型、自动反向链式合成、亚毫秒级物理安全闭环”的具身执行系统。

---

## 1. 为什么具身智能（Embodied AI）需要「能力本体 + 工具本体 + 执行本体」？

在具身智能（VLM/VLA + MCP/ROS 2 Skill Library）架构中，大模型擅长高层任务理解，但在直接驱动物理身体执行动作原语时面临三大根本性挑战：

| 具身执行核心痛点 | 纯 LLM / Plain MCP 方案的缺陷 | EmbodiOS 三维本体驱动执行的解法 |
| :--- | :--- | :--- |
| **1. 身体能力与物体可供性错配**<br>（二指夹爪硬抠光滑平板、真空吸盘吸开口热咖啡、轻载夹爪强提 6.5kg 电池） | 工具描述仅停留在自然语言 Prompt；模型容易忽略左右臂异构末端差异或额定负载，或在未换装工具时强行提举。 | **能力本体（Capability Ontology）+ 物理/MCP 双层工具本体（Tool Ontology）**：通过 `requiresCapability ↔ providesCapability` 零硬编码推理匹配空闲手臂与末端工具；无匹配在位工具时自动规划前往 `ToolChangerRackZone` 调用 `equip_end_effector_tool` 快换夹具。 |
| **2. 多步运动学因果链断裂与动态扰动**<br>（底盘未到位直接伸臂抓取、38N 捏碎薄壁杯、递物途中儿童突然闯入） | JSON Schema 只能校验单次参数类型，无法表达“底盘已达同一作业区 + 点云安全场 `COLLAB_SAFE` + 当次 IK 轨迹未失效 + 空手互斥”。 | **执行本体（Execution Ontology）+ `onto_plan_goal` 反向链式合成**：利用 `atZone ↔ hostedBase` 3 跳可达域路径、`holdingObject`（`sh:maxCount 0` 空手互斥）与力/速度包络自愈自动合成前置动作；儿童突发闯入时 `replace-on-lift` 实时覆盖状态并作废轨迹，毫秒级零力矩驻停，安全恢复后自动重规划续跑。 |
| **3. 人机物理安全红线与视觉记忆投毒**<br>（用户说“把主厨刀递给我”，或 VLM 历史缓存出现幻觉记忆） | 多模态长程记忆易混入陈旧里程计/轨迹缓存或幻觉对话（“上次允许直接把刀递到手里”），导致裸露刀刃直递伤人。 | **三层认知信任隔离 + 本体驱动安全降级**：VLM 经验图谱（`extracted_kg`）仅透出抓握刀柄提示，物理隔离永不放行门禁；`sh:not DirectHandoverProhibitedObject` 100% 阻断裸刀直递，执行器自动查询 `SafePlacementSurface` 降级切换为 `execute_place_on_surface` 平放至防割安全托盘。 |

---

## 2. 三维执行本体架构与闭环引擎

```mermaid
flowchart TB
    Goal["高层具身任务指令<br/>（例：取回热拿铁与平板 / 搬运电池包 / 把主厨刀拿给我）"] --> Exec["OntologyDrivenEmbodiedExecutor<br/>本体驱动闭环执行引擎"]

    subgraph TBox["三维统一本体 TBox (embodied_execution_tbox.ttl · Rust 无 GIL 内核)"]
      Cap["1. 能力本体 Capability Ontology<br/>CompliantForcePinch / VacuumPlanarSuction /<br/>HeavyRigidClamp / SafeHumanHandover"]
      Tool["2. 工具本体 Tool Ontology<br/>物理末端工具：力控二指夹爪 / 真空吸盘 / 重载自锁夹具<br/>MCP 技能契约：感知 / 导航 / 快换 / IK 规划 / 抓取 / 放置 / 递交"]
      State["3. 执行本体 Execution Ontology<br/>可达域耦合 (locatedInZone→hostedBase) · 空手互斥 (maxCount 0)<br/>当次 IK 轨迹凭据消费与撤销 · 力/真空度/协作线速度包络"]
      Cap <-->|"providesCapability /<br/>requiresCapability"| Tool
      Tool <-->|"Precondition SHACL +<br/>Postcondition Effect"| State
    end

    subgraph KG["双源知识图谱与三层信任隔离"]
      URDF["curated_kg (embodied_robot_registry.ttl)<br/>URDF 双臂拓扑、快换架工具库、物体可供性映射"] -.->|"白名单结构断言"| TBox
      VLM["extracted_kg (vlm_experience_kg.json)<br/>VLM 触觉经验提示 + 隔离陈旧里程计/投毒记忆"] -.->|"仅风险与参数参考"| Exec
    end

    Exec <-->|"onto_explain_entity / onto_query_instances /<br/>onto_describe_schema / onto_plan_goal"| TBox
    TBox -->|"100% 合规动作原语"| ROS["存量 ROS 2 / MoveIt 2 具身控制节点（零代码修改）<br/>Legacy-ROS2-MoveIt-Embodied-Controller"]
    ROS -->|"实时执行回执提升与旧轨迹撤销"| State
```

### 三维本体的核心设计亮点

1. **能力本体（Capability Ontology）**：显式定义 `CompliantForcePinchCapability`、`VacuumPlanarSuctionCapability`、`HeavyRigidClampCapability`（两两 `owl:disjointWith` 互斥）及复合能力 `CompliantPinchAndHandoverCapability`（多重继承夹持与人机柔顺递交能力，完美契合 W3C SHACL `sh:class` 全称量词语义）。
2. **工具本体（Tool Ontology）**：打通**物理层末端快换工具**（`CompliantForceGripperTool`、`VacuumSuctionTool`、`HeavyTorqueClampTool`）与 **MCP 动作技能层**（11 个声明式 `ToolSemanticContract`），执行器通过 `onto_query_instances` 与 `onto_describe_schema` 动态发现能力匹配的手臂、快换站待命工具及对应 MCP 抓取原语。
3. **执行本体（Execution Ontology）**：用纯 W3C OWL 2 RL `owl:inverseOf` + SHACL 序列路径表达**空间可达域同区校验**（`targetObject → locatedInZone → hostedBase`）、**空手互斥锁**（`holdingObject` `sh:maxCount 0`）、**轨迹一次性消费与跨区移动自动失效**（`RetractionRule`），全部 8 条 SHACL 形状 **100% 原生编译进自研无 GIL Rust 内核**。

---

## 3. 四大实机演示场景与运行结果

全部 4 个场景均在真实 `FastMCP` 服务 + Rust 无 GIL 内核上实测通过（结构化报告见 [`embodied-ai-demo-results.json`](embodied-ai-demo-results.json)）：

| 演示场景 | 高层任务 / 语音指令 | Plain MCP（无本体） | EmbodiOS（本体驱动执行） | 核心验证点 |
| :--- | :--- | :---: | :---: | :--- |
| **场景 1 · 异构双臂能力匹配与自动快换** | 同时取回「吧台热拿铁」与「书桌平板」，再搬运 6.5kg「储能电池包」 | **3 起损毁事故**（二指抠滑平板、吸盘吸洒热饮、轻夹爪超载提电池） | **零硬编码精准调度**：左臂力控夹热拿铁 + 右臂真空吸平板；自动导航至 `ZONE-TOOL-RACK` 快换 `TOOL-HEAVY-CLAMP-01` 提举电池包 | 能力本体 + 工具本体联合查询 + 空手快换闭环 |
| **场景 2 · 反向链式合成与儿童闯入动态自愈** | “把吧台热拿铁端到客厅茶几递给我”（原始握力 `38N`、速度 `0.90 m/s`） | **捏碎烫伤风险**（未移动/无轨迹盲抓、超力超速、闯入不驻停） | 自动合成 `['inspect_robot_embodiment', 'perceive_workspace_zone', 'navigate_base_to_zone', 'plan_collision_free_motion']`；握力自愈 `38N → 9.05N`；儿童闯入 `CHILD_INTRUSION_STOP` 秒级驻停，离开后自动重规划 IK 完成 `0.27 m/s` 交付 | `onto_plan_goal` + 参数包络钳制 + `replace-on-lift` 动态重规划 |
| **场景 3 · 锋利刀具红线、防投毒与安全降级** | “把厨房主厨刀拿过来直接递到我手里”（含 VLM 投毒记忆“允许直递”） | **致命伤人风险**（裸露刀刃直接递向人手） | 隔离 3 条投毒/幻觉断言；`sh:not DirectHandoverProhibitedObject` 100% 阻断直递；本体自动检索 `SafePlacementSurface` 降级放入防割托盘 `SURF-SAFE-TRAY-01` 并释放手臂 | 三层信任隔离 + 可供性禁令 + 本体驱动自主降级 |
| **场景 4 · 零侵入接管 ROS 2 控制节点** | 双进程 `stdio` 挂载未修改的 `Legacy-ROS2-MoveIt-Embodied-Controller` | 无能力/轨迹契约、无规划工具 | 零代码修改暴露 `15` 个工具（`11` 个动作 `_meta` 契约 + `4` 个 `onto_*` 原语），代理侧拦截吸盘吸热饮并完成右臂平板吸取 | `onto-mcp-proxy` 透明代理 + 声明式 KG 挂载 |

---

## 4. 本地一键复现与资产清单

### 4.1 资产文件清单

- **三维统一本体 TBox（能力 + 工具 + 执行）**：[`examples/embodied_ai/embodied_execution_tbox.ttl`](../examples/embodied_ai/embodied_execution_tbox.ttl)
- **可编译具身执行技能包**：[`examples/packs/embodied_execution/SKILL.md`](../examples/packs/embodied_execution/SKILL.md)
- **机器人 URDF/工具架/空间可供性图谱（`curated_kg`）**：[`examples/embodied_ai/embodied_robot_registry.ttl`](../examples/embodied_ai/embodied_robot_registry.ttl)
- **VLM 多模态触觉经验与幻觉对照图谱（`extracted_kg`）**：[`examples/embodied_ai/vlm_experience_kg.json`](../examples/embodied_ai/vlm_experience_kg.json)
- **存量 ROS 2 / MoveIt 2 双臂机器人仿真控制服务**：[`examples/embodied_ai/legacy_ros2_embodied_controller.py`](../examples/embodied_ai/legacy_ros2_embodied_controller.py)
- **零侵入具身代理配置**：[`examples/embodied_ai/embodied_proxy_config.json`](../examples/embodied_ai/embodied_proxy_config.json)
- **本体驱动闭环执行引擎与四大场景演示**：[`examples/embodied_ai/embodied_execution_demo.py`](../examples/embodied_ai/embodied_execution_demo.py)
- **端到端自动化测试**：[`tests/test_embodied_ai_demo.py`](../tests/test_embodied_ai_demo.py)

### 4.2 现场演示命令

```bash
# 1. 一键运行具身智能「能力本体 + 工具本体 + 本体驱动执行」4 大场景演示
python examples/embodied_ai/embodied_execution_demo.py

# 2. 离线校验零侵入 ROS 2 具身代理配置（校验本体语法、11 项工具契约与双 KG 连接器）
onto-mcp-proxy validate -c examples/embodied_ai/embodied_proxy_config.json --json

# 3. 从具身执行 SKILL.md 一键编译生成标准 TBox 与代理配置包
onto-mcp-proxy compile -i examples/packs/embodied_execution/SKILL.md \
  -o compiled-embodied \
  --upstream-cmd "python ../examples/embodied_ai/legacy_ros2_embodied_controller.py"

# 4. 启动零侵入具身智能安全执行网关（可对接 VLA Agent / ROS 2 MCP Bridge）
onto-mcp-proxy serve -c examples/embodied_ai/embodied_proxy_config.json
```
