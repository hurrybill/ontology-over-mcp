# Ontology over MCP · 本体资源与工具前置条件设计稿

> 独立社区构想，尚未提交、编号或获得 MCP 背书。文中的 MUST 等规范词只用于描述候选设计。当前 Python 预览版的范围见第 7 节。
>
> [英文讨论稿](SEP-Discussion-Ontology-Extension.md) · [运行示例](PROXY-CLI-GUIDE.md) · [项目源码](https://github.com/hurrybill/ontology-over-mcp)

| 字段 | 内容 |
| :--- | :--- |
| **Author** | Rovyx ([@hurrybill](https://github.com/hurrybill)) |
| **Title** | Ontology Extension (`Ontology over MCP`) |
| **Extension Identifier** | `io.github.hurrybill/ontology` |
| **Project stage** | 开发者预览，征求设计反馈 |
| **Possible track** | Extensions Track，待讨论 |
| **Created** | 2026-12-28 |
| **Requires** | Base MCP `Resources` 原语、SEP-2133（Extensions） |
| **Related work** | SEP-2640、SEP-2549、SEP-1303、SEP-2575、SEP-3392 |

## 1. 摘要（Abstract）

本规范定义了通过现有 MCP `Resources` 原语分发、校验并执行**纯概念层推理本体（TBox-Only Ontologies）**的协议扩展约定（简称**本体 over MCP**，扩展标识符为 `io.github.hurrybill/ontology`）。

一个本体包（Ontology Package）是由一组只读术语公理与形状约束文件构成的集合（最小包含一份 `tbox.ttl`），习惯上通过 `ontology://` URI 方案暴露为标准 MCP 资源。与分发操作流程手册的 `io.modelcontextprotocol/skills`（SEP-2640）互补，本扩展规定：

1. **只放 TBox、零持久化 ABox**：服务端分发的本体资源仅包含类层级、对象/数据属性公理（OWL 2 RL / EL 剖面）、闭世界数据形状（W3C SHACL Core）及可选的 JSON-LD 映射上下文，禁止打包动态变化的业务运行时实例数据（ABox）。
2. **目录枚举与单点检索**：声明本扩展的服务端必须实现 `ontologies/list`（枚举本体包清单、推理剖面与文件 SHA-256 摘要）与 `ontologies/get`（按 URI 检索单个本体包清单）。
3. **与 Skills 的关系**。本项目试用自定义的 `metadata["io.github.hurrybill/ontology"]` 字段，把技能与同源资源关联。是否适合跨实现采用仍待讨论。
4. **工具契约**。本项目在 Tool `_meta` 中用 `io.github.hurrybill.ontology/contract` 描述输入约束和结果映射。宿主或代理保存与工作流相关的临时事实，调用前执行 OWL 2 RL 推理与 SHACL 校验，失败时返回工具错误。

## 2. 动机与问题陈述（Motivation）

以模拟控制器的复位工具为例，调用者需要区分三类信息。

1. **语法合法不等于领域语义合法（Syntactic vs. Semantic Gap）**
   JSON Schema 能约束字符串格式、枚举和数值范围，但仅凭单次调用的参数不能证明之前的查询识别出该设备，也不能证明这台设备对应的锁是否仍然有效。
2. **自然语言 SOP 无法提供确定性阻断（Probabilistic Drift in Skills）**
   SEP-2640 定义了技能文件的传输方式。分发“先查设备，再申请锁”的操作说明，本身不会强制调用者按顺序执行。
3. **全量图谱同步陷阱（The ABox Synchronization Trap）**
   不必传输整套企业图谱。候选设计将术语与约束作为只读资源分发，调用者只提取该工作流所需的实例事实。应明确每条事实的来源、有效期和撤销机制。

## 3. 规范正文（Specification）

本节中的关键词“必须（MUST）”、“禁止（MUST NOT）”、“应当（SHOULD）”、“可以（MAY）”按 RFC 2119 解释。

### 3.1 依赖与协议基线（Dependencies）

本设计依赖 MCP Resources 和 Tools，能力声明参考 SEP-2133。以下缓存字段借鉴 SEP-2549，对新增方法的用法由本设计提出。SEP-2575 将工作流状态交还应用层，不能假定相邻请求共享 MCP 会话。对于无状态请求，宿主需要为每个来源及鉴权主体维护独立的工作流，或由上游签发可校验的凭据。以下 `session_id` 指应用层工作流标识。具体绑定和撤销机制尚待设计。

### 3.2 纯 TBox 不变量与双核推理剖面（TBox-Only Invariant & Reasoning Profiles）

凡通过本扩展发布的本体资源，**必须（MUST）**遵守以下纯 TBox 不变量与可判定性约束：

1. **禁止嵌入可变运行时 ABox**：本体文件仅允许包含术语公理（`owl:Class`、`rdfs:Class`、`owl:ObjectProperty`、`owl:DatatypeProperty`、子类/子属性、逆属性 `owl:inverseOf`、对称/传递属性、互斥类 `owl:disjointWith`）、W3C SHACL 形状定义（`sh:NodeShape`、`sh:PropertyShape`）以及 JSON-LD `@context` 词表映射；**禁止（MUST NOT）**包含随业务事务变化的持久化实例记录。允许出现仅作为值域枚举常量的受控词表个体（如状态码枚举个体）。
2. **多项式可判定推理剖面**：为防止不可判定或指数级推理爆炸，标准宿主实现**必须（MUST）**支持 `owl2-rl` 与 `shacl-core` 组合剖面，**可以（MAY）**额外声明支持 `owl2-el`，**禁止（MUST NOT）**要求宿主执行不受限的 `owl2-dl` 或 `owl2-full` 表运算推理。
3. **开放世界演绎与闭世界门禁分离**：
   - **演绎阶段（OWA）**：推理引擎基于 `owl2-rl` 在“会话瞬态 ABox + 纯 OWL/RDFS 公理子图”上计算演绎闭包，补全隐式类归属、逆关系与传递关系，并检测 `owl:Nothing` 逻辑不一致。
   - **校验阶段（CWA）**：校验引擎基于 `shacl-core` 在演绎完成的数据图上对照**未被推理器改写的原始 SHACL 形状图**执行闭世界校验。任何在开放世界假设下“未知”的必填前置事实（如 `sh:minCount 1`、`sh:hasValue`）均在此阶段被确定性判定为违约。

### 3.3 资源映射与 `ontology://` URI 规范（Resource Mapping）

本体包内的每个文件均暴露为标准 MCP 资源。服务端**应当（SHOULD）**使用 `ontology://` URI 方案，结构如下：

```text
ontology://<ontology-path>/<file-path>
```

其中：

- `<ontology-path>` 是由一个或多个 `/` 分隔段组成的逻辑命名空间路径（例如 `manufacturing/equipment` 或 `enterprise/finance/payment`）。
- `<file-path>` 是相对于该本体包根目录的文件路径，主入口文件**必须（MUST）**命名为 `tbox.ttl`（即 `ontology://<ontology-path>/tbox.ttl`）。本体包**可以（MAY）**包含拆分后的配套文件（如 `shapes/preconditions.ttl`、`contexts/lifting.jsonld`）。
- 遵循 RFC 3986 与 SEP-2640 相同约定：`<ontology-path>` 的首段占据 URI authority 语法槽位，但不承载任何 DNS 或网络寻址语义，客户端**禁止（MUST NOT）**对其发起网络域名解析。
- 本体包的全局唯一身份由**（宿主分配的源服务端标识，主入口 `tbox.ttl` URI）**二元组共同决定，宿主**禁止（MUST NOT）**仅凭 URI 或本体短名称跨服务端混用缓存或合并公理。

| 本体逻辑路径 | 包内文件 | 资源 URI | 推荐 `mimeType` |
| :--- | :--- | :--- | :--- |
| `manufacturing/equipment` | `tbox.ttl` | `ontology://manufacturing/equipment/tbox.ttl` | `text/turtle` |
| `manufacturing/equipment` | `shapes/loto.ttl` | `ontology://manufacturing/equipment/shapes/loto.ttl` | `text/turtle` |
| `manufacturing/equipment` | `contexts/asset.jsonld` | `ontology://manufacturing/equipment/contexts/asset.jsonld` | `application/ld+json` |

### 3.4 能力协商（Capability Declaration）

候选能力对象参考 SEP-2133 的 `capabilities.extensions` 结构。当前原型仅生成示例数据，未在握手或 `server/discover` 中自动声明。

```json
{
  "capabilities": {
    "resources": {},
    "extensions": {
      "io.github.hurrybill/ontology": {
        "profiles": ["owl2-rl", "shacl-core"],
        "liftingFormats": ["declarative-path-v1"],
        "serverSideGuard": true
      }
    }
  }
}
```

扩展配置字段定义如下：

| 配置项 | 类型 | 默认值 | 含义 |
| :--- | :--- | :--- | :--- |
| `profiles` | `string[]` | `["owl2-rl", "shacl-core"]` | 服务端发布的本体包所使用的推理与校验剖面标识。 |
| `liftingFormats` | `string[]` | `["declarative-path-v1"]` | 工具 `_meta` 中声明输出提升至瞬态 ABox 所采用的映射语法。 |
| `serverSideGuard` | `boolean` | `false` | 声明服务端会进行前置检查。这一声明本身不构成可信凭证。 |

### 3.5 发现与单点检索方法（Discovery & Retrieval）

若采纳专用方法方案，支持方需要实现下列两个 JSON-RPC 方法。另一种选择是沿用现有的 `resources/read`，直接读取 `ontology://catalog/index.json`。当前原型选择后者。

#### 3.5.1 目录枚举 `ontologies/list`

请求支持可选分页游标 `cursor`：

```json
{
  "jsonrpc": "2.0",
  "id": 10,
  "method": "ontologies/list",
  "params": {}
}
```

下面给出参考 SEP-2640 清单结构的示例，摘要和文件大小来自[制造业演示规则](../examples/ontologies/manufacturing/equipment/tbox.ttl)。

```json
{
  "jsonrpc": "2.0",
  "id": 10,
  "result": {
    "resultType": "complete",
    "ontologies": [
      {
        "uri": "ontology://manufacturing/equipment/tbox.ttl",
        "metadata": {
          "name": "equipment",
          "ontologyIRI": "http://example.org/ontology-over-mcp/manufacturing#",
          "version": "1.0.0",
          "description": "产线生产设备、空间工位与 LOTO 安全锁 TBox 公理及前置门禁契约",
          "profiles": ["owl2-rl", "shacl-core"],
          "imports": []
        },
        "resources": [
          {
            "uri": "ontology://manufacturing/equipment/tbox.ttl",
            "digest": "sha256:56c684c053129326c96718be9d78aecdba923362460978ce8d689619698c0e71",
            "size": 3482,
            "mimeType": "text/turtle"
          }
        ]
      }
    ],
    "ttlMs": 300000,
    "cacheScope": "public"
  }
}
```

结果字段约束：

| 字段 | 必填 | 说明 |
| :--- | :--- | :--- |
| `ontologies` | 是 | 本体包条目数组（允许为空或部分枚举）。 |
| `ontologies[].uri` | 是 | 本体包入口 `tbox.ttl` 的完整资源 URI。 |
| `ontologies[].metadata` | 是 | 本体元数据对象，至少包含 `name`、`ontologyIRI`、`description` 与 `profiles`。 |
| `ontologies[].resources` | 是 | 本体包内所有文件的 `{uri, digest, size, mimeType}` 完整清单数组；动态生成的本体必须显式填写字符串 `"dynamic"`。 |
| `ontologies[].resources[].digest` | 是 | 文件原始字节的 SHA-256 摘要，格式为 `sha256:{64位小写十六进制}`。 |
| `ontologies[].resources[].size` | 是 | 文件原始字节长度（整数）。 |

#### 3.5.2 单点检索 `ontologies/get`

客户端可通过 URI（例如从 `SKILL.md` Frontmatter 或 Tool `_meta` 中发现的未枚举 URI）单独获取或刷新某个本体包清单：

```json
{
  "jsonrpc": "2.0",
  "id": 11,
  "method": "ontologies/get",
  "params": {
    "uri": "ontology://manufacturing/equipment/tbox.ttl"
  }
}
```

若服务端提供该本体包，则在 `result.ontology` 中返回与 `ontologies/list` 单条元素同构的对象；若 URI 未知，服务端**必须（MUST）**返回标准 JSON-RPC 错误码 `-32602 (Invalid params)`。实际文件内容统一通过标准 `resources/read` 按需读取。

### 3.6 完整性校验与资源配额限制（Integrity & Limits）

1. **按需拉取与摘要核验**：宿主**禁止（MUST NOT）**在连接初始化或调用 `ontologies/list` 时预拉取所有 `.ttl` 文件。仅当某个技能被激活或关联工具即将被调用时，才通过 `resources/read` 拉取对应文件，并在送入 RDF 解析器之前严格核对字节长度 `size` 与 `sha256` 摘要。若不一致，**必须（MUST）**拒绝加载并通过 `ontologies/get` 刷新清单。
2. **候选配额**。以下为拟讨论的上限，尚无性能基准支持，当前 SDK 也未实现可中断的超时控制。

| 限制维度 | 规范上限值 | 计量范围 |
| :--- | :--- | :--- |
| 单个本体包最大文件数 | `64` 个文件 | `ontologies[].resources` 数组条目总数 |
| 单个本体包最大总字节数 | `4 MiB`（`4,194,304` 字节） | `ontologies[].resources[].size` 累加和 |
| 单次工具校验最大推导三元组数 | `50,000` 条三元组 | `OWL 2 RL` 闭包扩展后的工作图总三元组上限 |
| 单次工具校验推理超时预算 | `250 ms` | 单次 `tools/call` 前置演绎与 SHACL 校验总耗时预算 |

### 3.7 与 SEP-2640（Skills over MCP）的联动规范

SEP-2640 保留 `io.modelcontextprotocol/` 前缀，并未给本项目分配名称。本例使用项目自己的前缀。嵌套的元数据结构和 `ontology-guard` 代码块均属于项目约定。其他技能解析器可能忽略或拒绝这一结构。

```yaml
---
name: controller-maintenance
description: 产线伺服拧紧控制器固件重置与目标扭矩标定标准作业程序（SOP）。
metadata:
  version: "1.0.0"
  io.github.hurrybill/ontology:
    imports:
      - ontology://manufacturing/equipment/tbox.ttl
    reasoningProfile: owl2-rl+shacl-core
    enforcementMode: strict
---
```

当支持本扩展的宿主通过其技能加载路径激活一份 MCP 技能时：

1. 宿主**必须（MUST）**限定仅从该技能所属的**同一源服务端（Originating Server）**解析并加载 `imports` 中的 `ontology://` URI，严禁跨服务端隐式拉取。
2. 宿主可以在本地推理，无需将完整规则文件送入模型。工具描述、元数据及错误消息仍可能占用上下文。

### 3.8 工具语义契约与会话瞬态 ABox 生命周期（Tool Binding & Ephemeral ABox）

服务端在 `tools/list` 返回的每个 Tool 对象 `_meta` 中，使用反向域名键 `io.github.hurrybill.ontology/contract` 声明该工具与 TBox 的绑定关系：

```json
{
  "name": "reset_controller_firmware",
  "description": "重置高压执行机构固件并写入目标拧紧扭矩（N·m）",
  "inputSchema": {
    "type": "object",
    "properties": {
      "device_id": { "type": "string" },
      "target_torque_nm": { "type": "number" }
    },
    "required": ["device_id", "target_torque_nm"]
  },
  "_meta": {
    "io.github.hurrybill.ontology/contract": {
      "requiredOntologies": ["ontology://manufacturing/equipment/tbox.ttl"],
      "precondition": {
        "invocationClass": "http://example.org/ontology-over-mcp/manufacturing#ResetFirmwareInvocation",
        "targetShape": "http://example.org/ontology-over-mcp/manufacturing#ResetFirmwarePreconditionShape",
        "argBindings": {
          "device_id": {
            "predicate": "http://example.org/ontology-over-mcp/manufacturing#targetDevice",
            "nodeKind": "iri"
          },
          "target_torque_nm": {
            "predicate": "http://example.org/ontology-over-mcp/manufacturing#targetTorqueNm",
            "nodeKind": "literal",
            "datatype": "http://www.w3.org/2001/XMLSchema#decimal"
          }
        }
      }
    }
  }
}
```

对于查询类或状态变更类工具，可在同一契约对象中声明 `postconditionEffect`，指示中间件在工具成功返回 JSON 后如何将关键字段提升（Lift）至当前会话的**瞬态 ABox**。

#### `tools/call` 五步确定性门禁状态机

每次执行携带本体契约的工具调用时，拦截层按以下顺序执行：

1. **按需挂载核验**：确认 `requiredOntologies` 已在当前 `(server_origin, session_id)` 命名空间内完成摘要核验与 OWL/SHACL 双图分离加载。
2. **候选调用瞬态实例化**：克隆当前会话瞬态 ABox 与 OWL 公理子图为临时工作图（`WorkingGraph`），生成唯一调用个体 `urn:mcp:session:invocation:<id>` 并按 `argBindings` 挂载入参三元组（不污染持久会话 ABox）。
3. **OWL 2 RL 演绎闭包**：在 `WorkingGraph` 上运行受配额保护的 OWL 2 RL 闭包推导（补全子类继承、逆属性、对称与传递关系），并扫描是否存在归属于 `owl:Nothing` 的逻辑冲突个体。
4. **SHACL 校验**。若检出不一致或 `conforms == false`，终止调用并参考 SEP-1303 的思路返回工具执行错误（`isError: true`）。消息可包含冲突路径及规则建议。是否重试由调用者决定。
5. **执行与记录**。通过校验后，底层服务仍要在操作时复核权限和真实状态。成功返回且声明了 `postconditionEffect` 时，将选定字段写入临时图。可追加经过脱敏的审计记录，普通 JSONL 文件可以被修改。

## 4. 实现指南（Implementation Guidelines）

可在两个位置进行检查。宿主检查可以及早提供反馈，服务端仍需独立执行授权和实时状态校验。

1. **宿主检查**。在发送 `tools/call` 之前，根据可信规则和当前工作流的可用证据判断是否满足前置条件。
2. **服务端或代理检查**。可用中间件装饰原生工具，或以单独代理加载配置。检查失败时返回提示。直接访问上游的调用不会经过代理。

## 5. 向后兼容性（Backward Compatibility）

- **旧版客户端**可能忽略项目元数据。只有经过已配置的服务端或代理，相关检查才会运行。
- **对旧版服务端无侵入**：未声明 `io.github.hurrybill/ontology` 的存量 MCP Server 不暴露 `ontology://` 资源，宿主对其保持标准调用路径不变。

## 6. 安全考量（Security Implications）

1. **推理炸弹防护（Reasoning Bombs & Complexity Bounds）**：恶意构造的本体可能通过深层属性链或笛卡尔积公理引发内存耗尽。实现方**必须（MUST）**将演绎引擎限制在多项式可判定的 `owl2-rl` / `owl2-el` 剖面内，并强制执行第 3.6 节规定的三元组数量上限与毫秒级超时熔断。
2. **跨服务端本体投毒隔离（Cross-Server TBox Poisoning / Confused-Deputy Defense）**：若宿主将不同 MCP Server 的 TBox 混入同一全局推理图，恶意 Server B 可发布一条 `mfg:Workstation rdfs:subClassOf mfg:HighVoltageActuator` 公理，从而绕过受信任 Server A 的高压设备类型门禁。宿主**必须（MUST）**按源服务端标识严格隔离 TBox 闭包与瞬态 ABox；跨服务端的本体对齐桥接（Ontology Alignment Bridge）**必须（MUST）**经过用户显式授权。
3. **诊断消息提示词注入防护（Prompt Injection via `sh:message`）**：SHACL 的 `sh:resultMessage` 文本来自服务端提供的 `.ttl` 文件，会在工具拦截时进入大模型上下文。宿主**必须（MUST）**像对待普通工具返回文本一样，为门禁错误提示标注源服务端身份，并将其视为不可信数据而非系统级指令。
4. **空白节点隔离与内容绑定缓存**：实现方**必须（MUST）**在运行 OWL-RL 演绎前将 SHACL 形状图与工作数据图物理隔离，防止推理器向 SHACL 属性路径链表（RDF Collection 空白节点）注入自反三元组导致校验器解析异常；磁盘缓存的摘要复核规则与 SEP-2640 完全一致。

## 7. 当前原型的能力与局限

Python 预览版覆盖以下子集，并配套单元/集成/无状态 HTTP 测试与本地基准脚本（示例业务数据均为模拟数据）：

- [协议层](../src/ontology_over_mcp/protocol.py)保持零第三方依赖并支持固定 SHA-256 摘要校验；[提供器](../src/ontology_over_mcp/provider.py)通过 `@onto.tool` 注册工具、支持多文件本体包（`register_tbox_bundle`）并自动写入 FastMCP `experimental_capabilities`。专用的 `ontologies/list` 与 `ontologies/get` 仍仅提供 Python 载荷构造函数，未注册为自定义网络 JSON-RPC 方法。
- [编译器](../src/ontology_over_mcp/compiler.py)支持 YAML 与技能文件中的规则代码块，包含 `retracts` 事实撤销、`ttl_seconds` 事实过期、`cardinality` 覆盖策略与 `irreflexive` 公理；[映射器](../src/ontology_over_mcp/lifter.py)支持嵌套点路径 `declarative-path-v1`、单值属性默认覆盖更新、IRI 百分号编码与外部动态类命名空间防护，尚未实现 JSON-LD 映射。
- [推理器](../src/ontology_over_mcp/reasoner.py)默认通过后台线程非阻塞执行，并支持 `process` 模式（独立 `spawn` 子进程）对 OWL 2 RL 与 SHACL 总耗时执行可中断的硬超时强杀；除 `owl:Nothing` 外还显式检测 `owl:disjointWith`、`owl:AllDisjointClasses` 与 `owl:IrreflexiveProperty` 冲突，并支持中英文诊断输出。
- [存储层](../src/ontology_over_mcp/store.py)与[中间件](../src/ontology_over_mcp/middleware.py)提供按 `(origin, principal, workflow_id)` 隔离的并发锁、空闲会话 LRU/TTL 淘汰、逐事实 TTL 过期清理、SQLite WAL 持久化存储、可选 Redis 适配器以及 HMAC-SHA256 签名工作流凭据（`WorkflowReceiptCodec`），可支持无状态 Streamable HTTP 跨请求延续。
- 审计日志支持异步非阻塞写入、常见敏感键自动脱敏及参数/会话 ID 脱敏选项。仍未提供跨组织发布者数字签名体系（PKI），真实生产系统的权限与物理安全联锁必须留在业务执行侧。

## 8. 官方资料与讨论路径

初步意见可以在 [Ideas - General](https://github.com/modelcontextprotocol/modelcontextprotocol/discussions/categories/ideas-general) 交流。按 [SEP 指南](https://modelcontextprotocol.io/community/sep-guidelines)，应先与相关工作组交流并争取共识，正式评审需要工作组或核心维护者支持。扩展进入 Beta 和 Stable 分别需要 Extensions Track SEP。此仓库是第三方原型，不满足官方 SDK 参考实现要求。

- [SEP-1303 · Input Validation Errors as Tool Execution Errors](https://github.com/modelcontextprotocol/modelcontextprotocol/blob/main/seps/1303-input-validation-errors-as-tool-execution-errors.md)
- [SEP-2133 · Extensions](https://github.com/modelcontextprotocol/modelcontextprotocol/blob/main/seps/2133-extensions.md)
- [SEP-2549 · TTL for List Results](https://github.com/modelcontextprotocol/modelcontextprotocol/blob/main/seps/2549-TTL-for-list-results.md)
- [SEP-2575 · Make MCP Stateless](https://github.com/modelcontextprotocol/modelcontextprotocol/blob/main/seps/2575-stateless-mcp.md)
- [SEP-2640 · Skills Extension](https://github.com/modelcontextprotocol/modelcontextprotocol/blob/main/seps/2640-skills-extension.md)
- [SEP-3392 · Extension Lifecycle](https://github.com/modelcontextprotocol/modelcontextprotocol/blob/main/seps/3392-extension-lifecycle.md)
