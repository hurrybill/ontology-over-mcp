# Rust 加速内核架构与使用指南 (`ontology_over_mcp_rs`)

> 本文介绍 `ontology-over-mcp` 的可选 **Rust 无 GIL 推理与 SHACL 校验内核**。该组件采用**完全可选、三档自动降级**设计：纯 Python 用户无需安装 Rust 工具链即可 `pip install` 零障碍使用；安装编译产物后，门禁推理与 SHACL 校验自动切换至 Rust 原生内核，最高提速 **`223.8×`**（相对 `owlrl`）与 **`8.4×`**（相对纯 Python 预编译引擎）。

---

## 1. 双 Crate 架构设计

Rust 扩展以独立 Cargo Workspace 位于 [`rust/`](../rust/Cargo.toml) 目录，拆分为两个职责清晰的 Crate：

```text
rust/
├── Cargo.toml                  # Workspace 根目录
├── ontology-core/              # 纯 Rust 核心库（零 Python 依赖，#![forbid(unsafe_code)]）
│   ├── Cargo.toml              # 仅依赖 regex + serde，天然支持未来 WASM / C-ABI / 原生网关复用
│   └── src/
│       ├── lib.rs              # 公共导出与纯 Rust 单元测试
│       ├── model.rs            # Term / Triple / TBoxSpec / ShaclNodeShape / KernelError
│       └── engine.rs           # 不可变 Send+Sync RustOntologyKernel（OWL 2 RL 闭包 + 一致性 + SHACL Core）
└── ontology-py/                # 薄 PyO3 / maturin 绑定层（导出 Python 模块 ontology_over_mcp_rs）
    ├── Cargo.toml              # pyo3 0.24 (extension-module) + serde_json + ontology-core
    ├── pyproject.toml          # maturin 构建配置
    └── src/lib.rs              # CompiledRustKernel (#[pyclass(frozen)], py.allow_threads 释放 GIL)
```

Python 侧通过 [`src/ontology_over_mcp/rust_backend.py`](../src/ontology_over_mcp/rust_backend.py) 进行延迟导入与桥接，并在 [`DualCoreTBoxReasoner`](../src/ontology_over_mcp/reasoner.py) 中按三档策略调度。

### 核心设计原则

1. **安全与可移植**：`ontology-core` 启用 `#![forbid(unsafe_code)]`，不依赖任何 Python/PyO3 符号；`RustOntologyKernel` 构造后完全不可变（`Send + Sync`），未来可直接编译为 WebAssembly（边缘浏览器/沙箱）或嵌入纯 Rust MCP 网关。
2. **彻底释放 GIL**：`ontology-py` 在 `expand_closure` 与 `validate_invocation` 两个热路径均调用 `py.allow_threads(...)`，多线程并发调用门禁时真正实现多核并行推理，不再争抢 Python GIL。
3. **一次性跳过三重 Python 开销**：命中 Rust 路径时，热路径直接将当前请求所需的轻量 ABox 三元组与调用参数三元组送入 Rust 内核完成 **OWL 2 RL 闭包 + 一致性检查 + SHACL Core 校验**，彻底绕开每次请求的 RDFLib `Graph()` 深拷贝、`owlrl` 和 `pyshacl`。
4. **Fail-Safe 严格语义等价**：若 TBox 或 SHACL 形状包含当前 Rust 子集之外的高级构造，编译桥接层主动返回 `None` 并无缝回退到 Python 预编译或 `owlrl` / `pyshacl` 路径，绝不悄悄跳过任何约束。

---

## 2. 三档自动降级链路与支持子集

默认 `reasoner_engine="auto"` 按以下优先级自动选择最快且语义 100% 完备的执行引擎：

| 档位 | 引擎标识 | 执行内容 | 触发条件 / 回退边界 |
| :---: | :--- | :--- | :--- |
| **Tier 1** | `rust` | `CompiledRustKernel`（OWL 2 RL 闭包 + 一致性 + SHACL Core，无 GIL） | 已安装 `ontology_over_mcp_rs`，且 TBox 与 SHACL 均落在精确支持的快速子集内 |
| **Tier 2** | `python` | 纯 Python [`CompiledTBoxIndex`](../src/ontology_over_mcp/reasoner.py) 增量闭包 + `pyshacl` | 未安装 Rust 扩展，或 SHACL 包含高级构造（如 `sh:minLength`、`sh:sparql`、`sh:targetNode`、`sh:alternativePath`） |
| **Tier 3** | `owlrl` | 完整 `owlrl.DeductiveClosure` + `pyshacl` | TBox 包含复杂 OWL 2 RL 公理（如 `owl:propertyChainAxiom`、`owl:Restriction`、`owl:sameAs`、`owl:FunctionalProperty`） |

### Rust 内核支持的精确子集

- **OWL 2 RL 增量闭包与一致性**：
  - 类与属性公理：`rdfs:subClassOf`、`owl:equivalentClass`、`rdfs:subPropertyOf`、`owl:equivalentProperty`、`owl:inverseOf`、`owl:SymmetricProperty`、`owl:TransitiveProperty`、`rdfs:domain`、`rdfs:range`
  - 逻辑冲突检测：`owl:Nothing` 实例、`owl:disjointWith`、`owl:AllDisjointClasses`、`owl:IrreflexiveProperty`
  - 安全熔断保护：增量三元组膨胀上限（`max_inferred_triples`）与墙钟超时（`timeout_ms`），超限抛出 `RustLimitError` 并由 Python 侧转换为标准 [`OntologyLimitError`](../src/ontology_over_mcp/protocol.py)
- **W3C SHACL Core 校验**：
  - 目标与路径：`sh:targetClass`、单谓词路径、RDF 序列路径（如 `sh:path ( mfg:hasTargetDevice mfg:operatingState )`）
  - 约束组件：`sh:minCount`、`sh:maxCount`、`sh:class`、`sh:hasValue`、`sh:minInclusive`、`sh:maxInclusive`、`sh:minExclusive`、`sh:maxExclusive`、`sh:in`、`sh:datatype`、`sh:nodeKind`、`sh:not [ sh:class ... ]`、`sh:or`、`sh:pattern` 及自定义 `sh:message`

---

## 3. 编译、安装与使用方式

### 3.1 环境要求（仅开发/启用 Rust 加速时需要）

- Rust 工具链（`rustc` / `cargo` 1.75+，本仓库在 `rustc 1.100.0` 验证）
- Python 虚拟环境内安装 `maturin`（`pip install maturin`）

### 3.2 编译并安装到当前虚拟环境

```bash
# 1. 运行纯 Rust 核心单元测试（零 Python 依赖）
cargo test --manifest-path rust/Cargo.toml -p ontology-core

# 2. 编译 Release 优化版 PyO3 扩展并安装到当前激活的 venv
pip install maturin
maturin develop --release --manifest-path rust/ontology-py/Cargo.toml

# 3. 验证 Python 侧已识别无 GIL Rust 后端
python -c "import ontology_over_mcp as o; print(o.rust_backend_info())"
# {'available': True, 'version': '0.2.0', 'gil_released': True}

# 4. 运行三路一致性、并发与降级测试
pytest tests/test_rust_backend.py -v
```

### 3.3 代码与 CLI 引擎选择

支持 4 种引擎模式：`auto`（默认，三档自动择优）、`rust`（强制走 Rust 内核，未安装时报错）、`python`（跳过 Rust 仅用纯 Python 预编译引擎）、`owlrl`（强制使用原始 `owlrl`）。

```python
from ontology_over_mcp import OntologyProvider, is_rust_available

onto = OntologyProvider(
    reasoner_engine="auto",  # "auto" | "rust" | "python" | "owlrl"
    reasoner_mode="thread",  # "thread" | "inline" | "process"
)
```

Proxy CLI 同样支持 `--reasoner-engine` 参数（或在 `proxy-config.json` 中声明 `reasoner_engine`）：

```bash
onto-mcp-proxy serve -c examples/proxy/mes_proxy_config.json --reasoner-engine auto
```

---

## 4. 三档性能实测对比

以下数据在同台机器（Linux `x86_64` · Python `3.12.16` · `rustc 1.100.0` · Release 构建 `ontology_over_mcp_rs 0.2.0`）实测，复现命令：

```bash
python examples/benchmark_reasoner.py --engines rust python owlrl --modes inline thread process -n 15
```

### 4.1 核心推理与 SHACL 门禁微基准

| 执行模式 | ABox 三元组数 | `owlrl` P50 (吞吐) | `python` 预编译 P50 (吞吐) | **`rust` 无 GIL P50 (吞吐)** | 相对 `owlrl` | 相对 `python` |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| `inline` | `4` | `91.77 ms` (`10.8 req/s`) | `3.44 ms` (`280.5 req/s`) | **`0.41 ms` (`2,124.8 req/s`)** | **`223.8×`** | **`8.4×`** |
| `inline` | `44` | `136.20 ms` (`7.3 req/s`) | `4.81 ms` (`201.9 req/s`) | **`0.71 ms` (`1,330.0 req/s`)** | **`191.8×`** | **`6.8×`** |
| `inline` | `164` | `266.70 ms` (`3.7 req/s`) | `8.74 ms` (`113.9 req/s`) | **`1.56 ms` (`490.3 req/s`)** | **`171.0×`** | **`5.6×`** |
| `thread`（无 GIL） | `4` | `92.28 ms` (`10.8 req/s`) | `3.91 ms` (`252.8 req/s`) | **`0.75 ms` (`1,295.2 req/s`)** | **`123.0×`** | **`5.2×`** |
| `thread`（无 GIL） | `44` | `136.84 ms` (`7.3 req/s`) | `5.25 ms` (`188.6 req/s`) | **`1.03 ms` (`924.3 req/s`)** | **`132.9×`** | **`5.1×`** |
| `thread`（无 GIL） | `164` | `264.71 ms` (`3.7 req/s`) | `9.25 ms` (`107.6 req/s`) | **`1.88 ms` (`520.4 req/s`)** | **`140.8×`** | **`4.9×`** |
| `process`（可强杀） | `4` | `102.38 ms` (`9.8 req/s`) | `9.98 ms` (`95.4 req/s`) | **`6.04 ms` (`162.8 req/s`)** | **`17.0×`** | **`1.7×`** |

### 4.2 端到端 FastMCP 收益总览

完整数据见 [`docs/EVALUATION.md`](EVALUATION.md) 与 [`docs/eval-results.json`](eval-results.json)：

- **FastMCP 单次工具调用端到端延迟**：从原始 `owlrl` 的 `100.86 ms / 126.28 ms`（P50/P95）经纯 Python 预编译降至 `7.81 / 11.26 ms`，启用 Rust 内核后进一步压降至 **`3.98 ms / 5.21 ms`**（相对 Plain MCP 的 `2.19 / 3.42 ms` 仅增加 **`+1.8 ms`** 确定性安全门禁开销）。
- **16 并发 SQLite WAL 无状态压测**：门禁延迟 P50 从原始 `1,756.7 ms` 降至 **`163.26 ms`**（P95 `293.9 ms`），提速 **`10.8×`**，此时主要瓶颈已从推理本身转移至 SQLite WAL 磁盘事务与 FastMCP 异步调度。
- **KG 扩展目标规划 (`onto_plan_goal`)**：借助 Rust 闭包加速，双图谱冷启动 + 状态感知干跑平均耗时从原始 `357.57 ms` 降至 **`41.04 ms`**（P95 `49.98 ms`，提速 **`8.7×`**）。
