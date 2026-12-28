# Ontology over MCP

**Can the same tool call fail once and pass a moment later, without changing either argument?**

In the [local demo](examples/proxy/stdio_check.py), the proxy rejects `reset_controller_firmware("TC-402", 85.0)`. The device was inspected and the value is in range, but the proxy has no record of a lock for that controller. The client obtains a simulated lock and repeats the exact call. This time the mock server receives it.

This is an independent Python prototype by **Rovyx ([@hurrybill](https://github.com/hurrybill))**. It uses FastMCP middleware, OWL 2 RL inference and SHACL validation to check preconditions against facts returned by earlier tool calls. The data, lock and device are simulated. No model or equipment is required.

[中文使用指南](docs/PROXY-CLI-GUIDE.md) · [测评与可靠性报告](docs/EVALUATION.md) · [Design proposal in Chinese](docs/SEP-ontology-over-mcp.md) · [English discussion draft](docs/SEP-Discussion-Ontology-Extension.md) · [Apache 2.0](LICENSE)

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

## Evaluation and reliability

[`benchmarks/run_all.py`](benchmarks/run_all.py) runs a reproducible 3-way comparison on live FastMCP servers (**Plain MCP** vs. **Skills over MCP** vs. **Ontology over MCP**) across 12 cross-domain manufacturing and Kubernetes scenarios, plus a concurrency, soak, and fault-injection suite. Full methodology, raw JSON metrics, and GIL concurrency caveats are in [docs/EVALUATION.md](docs/EVALUATION.md) ([raw results](docs/eval-results.json)).

| Mode | Unsafe Blocked (10 scenarios) | False Positives (2 valid flows) | Counterfactual Safe Repair | E2E Latency P50 / P95 | `tools/list` Payload |
| :--- | :---: | :---: | :---: | :---: | :---: |
| **Plain MCP** (JSON Schema) | `0/10` (`0.0%`) | `0/2` (`0.0%`) | FAIL | `3.30 / 3.84 ms` | `1,358 B` |
| **Skills over MCP** (`SKILL.md`) | `0/10` (`0.0%`) | `0/2` (`0.0%`) | FAIL | `4.95 / 5.84 ms` | `1,358 B` (+`669 B` skill) |
| **Ontology over MCP** | **`10/10` (`100.0%`)** | **`0/2` (`0.0%`)** | **PASS** | `100.86 / 126.28 ms` | `4,270 B` (TBox kept off-prompt) |

- **Reliability & chaos (`6/6` passed):** 16 concurrent SQLite WAL stateless workflows (`8/8` authorized passed, `8/8` unauthorized blocked, `0` isolation leaks), 40-workflow LRU/lock eviction soak (`retained=12/12`), `process`-mode reasoning-bomb hard-kill recovery, live Streamable HTTP crash/cold-restart continuity, SHA-256 tamper rejection, upstream error atomicity, dynamic class injection blocking, and signed HMAC receipt verification.
- **Live LLM evaluation:** Deterministic drivers above measure enforcement invariants and overhead, not probabilistic LLM adherence to `SKILL.md`. To benchmark real models (OpenAI-compatible APIs), run `python benchmarks/llm_eval_runner.py --model <model> --trials 5`.

## Demos and evaluation entry points

```bash
# Unit & integration tests
python -m unittest discover -s tests -v

# Demonstration demos (native SDK, zero-intrusion proxy, stateless HTTP/SQLite lifecycle, K8s drain)
python examples/manufacturing_self_healing_demo.py
python examples/proxy/proxy_zero_intrusion_demo.py
python examples/stateless_lifecycle_demo.py
python examples/k8s_safe_drain_demo.py

# Evaluation & benchmark demos (reasoner latency, 3-way MCP comparison, reliability/chaos, LLM dry-run)
python examples/benchmark_reasoner.py
python benchmarks/compare_mcp_modes.py
python benchmarks/reliability_suite.py
python benchmarks/run_all.py
python benchmarks/llm_eval_runner.py --dry-run

# Offline CLI config validation
onto-mcp-proxy validate -c examples/proxy/mes_proxy_config.json --json
```

`onto-mcp-proxy serve -c examples/proxy/mes_proxy_config.json` starts a stdio server for an MCP client. For stateless HTTP workflows, pass `-t streamable-http --stateless-http --state-db ./workflows.sqlite` along with optional `--fact-ttl`, `--session-ttl`, `--reasoner-mode process`, `--locale en`, `--redact-args`, or `--hash-session-id`. `init --dir guard` writes a scaffold with a disabled example upstream. Configure a trusted command before serving it. CLI details are in the [guide](docs/PROXY-CLI-GUIDE.md).

## Scope and limits

- **Protocol.** The project uses `io.github.hurrybill/ontology`, `io.github.hurrybill.ontology/contract`, `io.github.hurrybill.ontology/workflowId`, and `io.github.hurrybill.ontology/receipt` as private conventions. `OntologyProvider` advertises the extension under FastMCP `experimental_capabilities` and serves `ontology://catalog/index.json` plus individual/bundle resources. Proposed `ontologies/list` and `ontologies/get` remain Python payload helpers only. The project has no official MCP status.
- **Session & stateless workflows.** Legacy stateful clients use `Client(..., mode="legacy")`. Modern stateless MCP connections (including Streamable HTTP) can carry continuity across independent requests via `_meta["io.github.hurrybill.ontology/workflowId"]`, the `X-Ontology-Workflow-Id` header, or HMAC-SHA256 signed receipts (`WorkflowReceiptCodec`), backed by bounded LRU/TTL in-memory storage, durable SQLite WAL storage (`SQLiteWorkflowStore`), or optional Redis (`RedisWorkflowStore`).
- **Fact lifecycle & trust.** Single-valued literal attributes default to replace-on-lift semantics so updated tool responses overwrite stale values. Tools can declare explicit `retracts` rules and per-fact TTLs (`fact_ttl_seconds` / `--fact-ttl`). Only configured tools are checked; keep authorization, live state checks, and real safety interlocks in the system performing the action.
- **Resource limits & isolation.** Operators can pin SHA-256 digests (`sha256`) on sidecar ontologies. Reasoning runs off the asyncio event loop (`thread` mode by default), and `process` mode runs OWL-RL + SHACL inside a killable `spawn` worker subprocess so wall-clock timeouts genuinely terminate runaway evaluations. Still avoid untrusted rule files without OS/container sandboxing.
- **Privacy.** Audit logs automatically redact common sensitive key patterns (`password`, `token`, `secret`, `api_key`, etc.) and support `--redact-args` / `--hash-session-id`. Keep logs private and treat returned messages as untrusted data.

The [proposal](docs/SEP-ontology-over-mcp.md) distinguishes these behaviors from possible future protocol changes.
