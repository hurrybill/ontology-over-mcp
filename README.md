# Ontology over MCP

**Can the same tool call fail once and pass a moment later, without changing either argument?**

In the [local demo](examples/proxy/stdio_check.py), the proxy rejects `reset_controller_firmware("TC-402", 85.0)`. The device was inspected and the value is in range, but the proxy has no record of a lock for that controller. The client obtains a simulated lock and repeats the exact call. This time the mock server receives it.

This is an independent Python prototype by **Rovyx ([@hurrybill](https://github.com/hurrybill))**. It uses FastMCP middleware, OWL 2 RL inference and SHACL validation to check preconditions against facts returned by earlier tool calls. The data, lock and device are simulated. No model or equipment is required.

[中文使用指南](docs/PROXY-CLI-GUIDE.md) · [Design proposal in Chinese](docs/SEP-ontology-over-mcp.md) · [English discussion draft](docs/SEP-Discussion-Ontology-Extension.md) · [Apache 2.0](LICENSE)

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

The output directory contains `tbox.ttl`, `proxy-config.json` and, for Markdown input, an annotated `SKILL.md`. The generated configuration resolves the relative script path from its own directory. The [Kubernetes example](examples/packs/k8s_safe_drain/SKILL.md) illustrates node roles and drain receipts. It has compiler tests only.

## Other entry points

```bash
python -m unittest discover -s tests -v
python examples/manufacturing_self_healing_demo.py
python examples/proxy/proxy_zero_intrusion_demo.py
onto-mcp-proxy validate -c examples/proxy/mes_proxy_config.json --json
```

`onto-mcp-proxy serve -c examples/proxy/mes_proxy_config.json` starts a stdio server for an MCP client. `init --dir guard` writes a scaffold with a disabled example upstream. Configure a trusted command before serving it. CLI details are in the [guide](docs/PROXY-CLI-GUIDE.md).

## Scope and limits

- **Protocol.** The project uses `io.github.hurrybill/ontology` and `io.github.hurrybill.ontology/contract` as private conventions. It serves `ontology://catalog/index.json` and individual resources. Proposed `ontologies/list` and `ontologies/get` are Python payload helpers only. The project has no official MCP status. The skill metadata and YAML block are local conventions.
- **Session state.** Examples explicitly use FastMCP `Client(..., mode="legacy")` for a stable handshake session. [Modern MCP connections are stateless](https://gofastmcp.com/servers/sessions). The prototype does not carry facts across independent modern requests. It retains per-session graphs in memory until the provider is discarded. Use short-lived demo processes. HTTP and SSE workflows have not been validated here.
- **Trust and freshness.** Only configured tools are checked. An operator must trust the configuration, upstream outputs and RDF files. Graph facts accumulate without expiry or automatic revocation. A previous observation can go stale. Keep authorization, live state checks and real safety interlocks in the system performing the action.
- **Resource limits.** Size and digest checks bind bytes to a manifest. They do not authenticate its publisher. Time and graph size are checked after OWL expansion. They cannot interrupt inference or SHACL execution. Avoid untrusted rule files.
- **Privacy.** Errors and optional JSONL logs can contain tool arguments, IDs and validation text. Use synthetic inputs. Keep logs private. Treat returned messages as untrusted data.

The [proposal](docs/SEP-ontology-over-mcp.md) distinguishes these behaviors from possible future protocol changes.
