# Ontology over MCP

**Can the same tool call fail once and pass a moment later, without changing either argument?**

In the [local demo](examples/proxy/stdio_check.py), the proxy rejects `reset_controller_firmware("TC-402", 85.0)`. The device was inspected and the value is in range, but the proxy has no record of a lock for that controller. The client obtains a simulated lock and repeats the exact call. This time the mock server receives it.

This is an independent Python prototype by **Rovyx ([@hurrybill](https://github.com/hurrybill))**. It uses FastMCP middleware, OWL 2 RL inference and SHACL validation to check preconditions against facts returned by earlier tool calls. The data, lock and device are simulated. No model or equipment is required.

[中文使用指南](docs/PROXY-CLI-GUIDE.md) · [具身智能本体驱动执行演示](docs/EMBODIED-AI-DEMO.md) · [智能家居 IoT 产品演示](docs/SMART-HOME-IOT-DEMO.md) · [Rust 加速内核指南](docs/RUST-BACKEND.md) · [KG 扩展与 Agent 演示](docs/KG-EXTENSION-GUIDE.md) · [测评与可靠性报告](docs/EVALUATION.md) · [Design proposal in Chinese](docs/SEP-ontology-over-mcp.md) · [English discussion draft](docs/SEP-Discussion-Ontology-Extension.md) · [Apache 2.0](LICENSE)

## Run it locally

Use Python 3.11 or newer. The commands below use a POSIX shell. Install from the checkout.

```bash
git clone https://github.com/hurrybill/ontology-over-mcp.git
cd ontology-over-mcp
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
python examples/proxy/stdio_check.py
```

The script launches the proxy CLI and [mock server](examples/proxy/legacy_third_party_mes_server.py) as separate local processes. It checks the tool metadata, error results, successful response and audit events. The [captured standard output](docs/stdio-output.txt) from Python 3.11.15 and FastMCP 4.2.11 is reproduced below. See the [formatted screenshot](docs/stdio-run.png).

```text
mock upstream via stdio | 3 tools | io.github.hurrybill.ontology/contract
BLOCK  WS-10A  185.0  violations=4
READ   WS-10A         TC-402 STOPPED, TC-403 RUNNING
BLOCK  TC-402  185.0  violations=2
BLOCK  TC-402   85.0  violations=1
LOCK   TC-402         mock lock returned
ALLOW  TC-402   85.0  mock upstream replied
AUDIT  3 blocked, 1 mock reset | added facts: 7 + 2
```

The four initial violations are a missing device type, missing confirmation of the stopped state, missing lock and out-of-range torque. Inspection adds seven facts. Acquiring the mock lock adds two more. The client follows a scripted sequence. The output measures neither model recovery rates nor latency.

## How the check works

1. **Describe the tools.** A [configuration file](examples/proxy/mes_proxy_config.json) associates tools with [Turtle rules](examples/ontologies/manufacturing/equipment/tbox.ttl) and mappings from JSON fields to RDF facts. An existing server can sit behind the proxy. A native FastMCP server can use [`OntologyProvider` and `@onto.tool`](examples/manufacturing_self_healing_demo.py).
2. **Observe the workflow.** When the inspection returns `TC-402` as a `ServoTighteningController`, the middleware adds its type and state to an in-memory graph. The rules declare this class a subclass of `HighVoltageActuator`.
3. **Check the next call.** The reasoner infers types and inverse relationships, including the link from the controller to its lock. SHACL checks the candidate invocation against that graph before the registered handler runs. A violation produces a tool error containing the rule's message.

JSON Schema can enforce a numeric range directly. The interesting constraint here is whether a previous call returned evidence for **this particular ID**. An application can enforce that in its handler today. This project explores whether different proxies and hosts could reuse the same description of the check.

## Compile a guard from a skill file

The [manufacturing example](examples/packs/manufacturing_loto/SKILL.md) contains an `ontology-guard` YAML block. The compiler also accepts a standalone YAML file. Run these commands from the checkout root.

```bash
onto-mcp-proxy compile -i examples/packs/manufacturing_loto/SKILL.md \
  -o compiled-mes --upstream-cmd "python ../examples/proxy/legacy_third_party_mes_server.py"
onto-mcp-proxy validate -c compiled-mes/proxy-config.json
python examples/proxy/stdio_check.py compiled-mes/proxy-config.json
```

The output directory contains `tbox.ttl`, `proxy-config.json` and, for Markdown input, an annotated `SKILL.md`. The generated configuration resolves the relative script path from its own directory. The [Kubernetes example](examples/packs/k8s_safe_drain/SKILL.md) illustrates node roles and drain receipts, with both compiler and runtime enforcement tests.

## Pluggable extensions & Knowledge Graph integration

Core `ontology-over-mcp` stays focused on TBox reasoning and SHACL gating, exposing a zero-dependency Extension SPI (`OntologyExtension`, `ExtensionRegistry`, and Python entry points under `ontology_over_mcp.extensions`). Optional capabilities mount via `provider.use(...)` or declaratively in `proxy-config.json` under `"extensions"`. When unmounted, core adds zero extra tools or overhead.

The built-in **`KnowledgeGraphExtension`** (`ontology_over_mcp.extensions.kg`, registered as `"kg"`) bridges external Knowledge Graphs and structured data into ontology-driven instance queries and backward-chaining goal planning:

- **Connectors:** local RDF files (`RDFFileKGConnector`), Neo4j/GraphRAG `{nodes, edges}` JSON exports with `KGAlignmentSpec` entity alias normalization (`PropertyGraphKGConnector`), W3C SPARQL 1.1 HTTP endpoints (`SPARQLKGConnector`), parameterized SQLite structured tables (`StructuredSQLiteMapper`), and optional native Neo4j Bolt (`Neo4jBoltKGConnector`, install extra `ontology-over-mcp[neo4j]`).
- **Three-tier epistemic trust isolation:** `live_authoritative` (live tool outputs / structured mappings -> `session.abox`), `curated_kg` (audited CMDBs -> predicate-whitelisted gate assistance only, default `rdf:type`), and `extracted_kg` (LLM/GraphRAG unstructured KGs -> isolated `advisory_graph`, **never** permitted to satisfy strict SHACL preconditions).
- **Controlled agent primitives:** `onto_describe_schema`, `onto_query_instances`, `onto_explain_entity`, and `onto_plan_goal` (dry-run SHACL + inverse-aware backward chaining over tool contracts + surfaced unstructured risk warnings & flagged untrusted shadow claims).

See the [KG Extension & Agent Guide](docs/KG-EXTENSION-GUIDE.md), [examples/kg_react_agent_demo.py](examples/kg_react_agent_demo.py) (ReAct vs. Plan-and-Execute Agent loop, offline or `--backend openai --model ...`), [examples/kg_goal_planning_demo.py](examples/kg_goal_planning_demo.py) (native SDK + [declarative proxy config](examples/kg/mes_kg_proxy_config.json) + structured SQLite mapper), and [benchmarks/eval_kg_goal_reliability.py](benchmarks/eval_kg_goal_reliability.py).

## Evaluation and reliability

[`benchmarks/run_all.py`](benchmarks/run_all.py) runs a reproducible 3-way comparison on live FastMCP servers (**Plain MCP** vs. **Skills over MCP** vs. **Ontology over MCP**) across 12 cross-domain manufacturing and Kubernetes scenarios, plus a concurrency, soak, fault-injection suite, and the KG goal planning & anti-poisoning suite. Full methodology, raw JSON metrics, and GIL concurrency caveats are in [docs/EVALUATION.md](docs/EVALUATION.md) ([raw results](docs/eval-results.json), [KG extension results](docs/eval-kg-results.json)).

| Mode | Unsafe Blocked (10 scenarios) | False Positives (2 valid flows) | Counterfactual Safe Repair | E2E Latency P50 / P95 | `tools/list` Payload |
| :--- | :---: | :---: | :---: | :---: | :---: |
| **Plain MCP** (JSON Schema) | `0/10` (`0.0%`) | `0/2` (`0.0%`) | FAIL | `2.19 / 3.42 ms` | `1,358 B` |
| **Skills over MCP** (`SKILL.md`) | `0/10` (`0.0%`) | `0/2` (`0.0%`) | FAIL | `2.42 / 3.90 ms` | `1,358 B` (+`669 B` skill) |
| **Ontology over MCP** (Rust kernel) | **`10/10` (`100.0%`)** | **`0/2` (`0.0%`)** | **PASS** | **`3.98 / 5.21 ms`** (`+1.8 ms`) | `4,270 B` (TBox kept off-prompt) |

- **Optional GIL-free Rust kernel (`~224×` vs. `owlrl`, `~8.4×` vs. compiled Python):** An isolated two-crate Rust workspace ([`rust/ontology-core`](rust/ontology-core/src/lib.rs) `#![forbid(unsafe_code)]`, zero Python deps + [`rust/ontology-py`](rust/ontology-py/src/lib.rs) PyO3/`maturin`) accelerates both OWL 2 RL incremental closure and W3C SHACL Core precondition validation off the Python GIL (`0.41 ms` P50 / `2,125 req/s` inline; `0.75 ms` P50 / `1,295 req/s` GIL-free thread). Pure-Python installs need zero Rust toolchain and transparently follow the 3-tier chain (`rust` → pure-Python `CompiledTBoxIndex` + `pyshacl` → full `owlrl` + `pyshacl`). Enable locally via `maturin develop --release --manifest-path rust/ontology-py/Cargo.toml` and reproduce with `python examples/benchmark_reasoner.py --engines rust python owlrl`; see [docs/RUST-BACKEND.md](docs/RUST-BACKEND.md).
- **Reliability & chaos (`6/6` passed):** 16 concurrent SQLite WAL stateless workflows (`8/8` authorized passed, `8/8` unauthorized blocked, `0` isolation leaks, P50 `163.3 ms` — `10.8×` faster than `owlrl`), 40-workflow LRU/lock eviction soak (`retained=12/12`), `process`-mode reasoning-bomb hard-kill recovery, live Streamable HTTP crash/cold-restart continuity, SHA-256 tamper rejection, upstream error atomicity, dynamic class injection blocking, and signed HMAC receipt verification.
- **KG goal planning & anti-poisoning (`5/5` passed):** Across 6 manufacturing maintenance goals, pairing `KnowledgeGraphExtension` with `onto_plan_goal` improves zero-collision first-attempt execution from `0.0%` (`6` gate collisions) to `100.0%` (`0` gate collisions, planning mean `41.04 ms`), surfaces unstructured maintenance warnings on `5/6` tasks, blocks `100%` of forged/stale LLM-KG & non-whitelisted CMDB claims, and preserves zero-overhead invariance when unmounted.
- **Live LLM evaluation:** Deterministic drivers above measure enforcement invariants and overhead, not probabilistic LLM adherence to `SKILL.md`. To benchmark real models (OpenAI-compatible APIs), run `python benchmarks/llm_eval_runner.py --model <model> --trials 5` or `python examples/kg_react_agent_demo.py --backend openai --model <model>`.

## Demos and evaluation entry points

```bash
# Unit & integration tests (plus optional Rust core tests)
python -m unittest discover -s tests -v
cargo test --manifest-path rust/Cargo.toml -p ontology-core

# Demonstration demos (Embodied AI Ontology-Driven Execution, Smart Home IoT, native SDK, zero-intrusion proxy, stateless HTTP/SQLite lifecycle, K8s drain, KG + ReAct/Plan-and-Execute Agent)
python examples/embodied_ai/embodied_execution_demo.py
python examples/smart_home/smart_home_product_demo.py
python examples/manufacturing_self_healing_demo.py
python examples/proxy/proxy_zero_intrusion_demo.py
python examples/stateless_lifecycle_demo.py
python examples/k8s_safe_drain_demo.py
python examples/kg_goal_planning_demo.py
python examples/kg_react_agent_demo.py

# Evaluation & benchmark demos (3-tier reasoner latency, 3-way MCP comparison, reliability/chaos, KG goal planning, LLM dry-run)
python examples/benchmark_reasoner.py --engines rust python owlrl
python benchmarks/compare_mcp_modes.py
python benchmarks/reliability_suite.py
python benchmarks/eval_kg_goal_reliability.py
python benchmarks/run_all.py
python benchmarks/llm_eval_runner.py --dry-run

# Offline CLI config validation (Embodied AI ROS2 proxy, Smart Home IoT proxy, core MES proxy & KG-extended proxy)
onto-mcp-proxy validate -c examples/embodied_ai/embodied_proxy_config.json --json
onto-mcp-proxy validate -c examples/smart_home/smart_home_proxy_config.json --json
onto-mcp-proxy validate -c examples/proxy/mes_proxy_config.json --json
onto-mcp-proxy validate -c examples/kg/mes_kg_proxy_config.json --json
```

`onto-mcp-proxy serve -c examples/proxy/mes_proxy_config.json` starts a stdio server for an MCP client. For stateless HTTP workflows, pass `-t streamable-http --stateless-http --state-db ./workflows.sqlite` along with optional `--fact-ttl`, `--session-ttl`, `--reasoner-mode process`, `--reasoner-engine auto|rust|python|owlrl`, `--locale en`, `--redact-args`, or `--hash-session-id`. `init --dir guard` writes a scaffold with a disabled example upstream. Configure a trusted command before serving it. CLI details are in the [guide](docs/PROXY-CLI-GUIDE.md).

## Scope and limits

- **Protocol.** The project uses `io.github.hurrybill/ontology`, `io.github.hurrybill.ontology/contract`, `io.github.hurrybill.ontology/workflowId`, and `io.github.hurrybill.ontology/receipt` as private conventions. `OntologyProvider` advertises the extension under FastMCP `experimental_capabilities` and serves `ontology://catalog/index.json` plus individual/bundle resources. Proposed `ontologies/list` and `ontologies/get` remain Python payload helpers only. The project has no official MCP status.
- **Session & stateless workflows.** Legacy stateful clients use `Client(..., mode="legacy")`. Modern stateless MCP connections (including Streamable HTTP) can carry continuity across independent requests via `_meta["io.github.hurrybill.ontology/workflowId"]`, the `X-Ontology-Workflow-Id` header, or HMAC-SHA256 signed receipts (`WorkflowReceiptCodec`), backed by bounded LRU/TTL in-memory storage, durable SQLite WAL storage (`SQLiteWorkflowStore`), or optional Redis (`RedisWorkflowStore`).
- **Fact lifecycle & trust.** Single-valued literal attributes default to replace-on-lift semantics so updated tool responses overwrite stale values. Tools can declare explicit `retracts` rules and per-fact TTLs (`fact_ttl_seconds` / `--fact-ttl`). Only configured tools are checked; keep authorization, live state checks, and real safety interlocks in the system performing the action.
- **Resource limits & isolation.** Operators can pin SHA-256 digests (`sha256`) on sidecar ontologies. Reasoning runs off the asyncio event loop (`thread` mode by default), and `process` mode runs OWL-RL + SHACL inside a killable `spawn` worker subprocess so wall-clock timeouts genuinely terminate runaway evaluations. Still avoid untrusted rule files without OS/container sandboxing.
- **Privacy.** Audit logs automatically redact common sensitive key patterns (`password`, `token`, `secret`, `api_key`, etc.) and support `--redact-args` / `--hash-session-id`. Keep logs private and treat returned messages as untrusted data.

The [proposal](docs/SEP-ontology-over-mcp.md) distinguishes these behaviors from possible future protocol changes.
