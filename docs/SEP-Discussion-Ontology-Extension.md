# How should MCP tools describe preconditions that depend on earlier calls?

I’m Rovyx ([@hurrybill](https://github.com/hurrybill)). I’m looking for feedback on [Ontology over MCP](https://github.com/hurrybill/ontology-over-mcp), an independent prototype. I’m especially interested in whether existing tool metadata and resources are enough for this use case.

In a local simulation, two requests have identical arguments.

```json
{"name":"reset_controller_firmware","arguments":{"device_id":"TC-402","target_torque_nm":85.0}}
```

The first request fails. An inspection identified the controller and reported it stopped, but the proxy has no evidence of a lock for that controller. The client calls a mock lock tool. Now the same request passes. A numeric bound belongs in the input schema. The missing information here is a relationship between the current argument and the result of a previous call.

### What the prototype does

- A trusted operator supplies an [external contract](https://github.com/hurrybill/ontology-over-mcp/blob/main/examples/proxy/mes_proxy_config.json). The proxy exposes it on the tool under `_meta["io.github.hurrybill.ontology/contract"]`. Rules are also available as ordinary MCP resources. A YAML block in [a sample skill](https://github.com/hurrybill/ontology-over-mcp/blob/main/examples/packs/manufacturing_loto/SKILL.md) can generate the same kind of configuration.
- Selected JSON fields become temporary RDF facts. OWL 2 RL infers that a servo controller is an actuator, and that a lock pointing to the device means the device has that lock. SHACL checks for the required evidence before forwarding the call.
- A rejection returns a tool execution error with a message from the rule. This follows the error handling rationale of [SEP-1303](https://github.com/modelcontextprotocol/modelcontextprotocol/blob/main/seps/1303-input-validation-errors-as-tool-execution-errors.md). The [stdio test](https://github.com/hurrybill/ontology-over-mcp/blob/main/examples/proxy/stdio_check.py) uses a scripted client and a mock upstream. Here is its [captured output](https://github.com/hurrybill/ontology-over-mcp/blob/main/docs/stdio-output.txt).

### Where the design is incomplete

The demo uses a legacy FastMCP handshake for a stable session. With [stateless MCP](https://github.com/modelcontextprotocol/modelcontextprotocol/blob/main/seps/2575-stateless-mcp.md), the host would need an explicit workflow scope or a server-issued handle bound to the caller. The current graph only accumulates facts. It cannot establish that a previously observed lock is still valid. The system performing the action must enforce authorization and recheck live state.

The [design note in Chinese](https://github.com/hurrybill/ontology-over-mcp/blob/main/docs/SEP-ontology-over-mcp.md) explores optional manifest discovery methods. The running prototype uses `ontology://catalog/index.json` via `resources/read`. The extra methods remain an open design choice. All ontology metadata here is project-specific. [SEP-2640](https://github.com/modelcontextprotocol/modelcontextprotocol/blob/main/seps/2640-skills-extension.md) provides a useful precedent for resource packaging without defining these keys.

### Questions for implementers

1. Would a small convention for publishing the evidence a tool needs be useful to hosts, or should the entire policy stay inside a validator such as those explored by the [Interceptors Working Group](https://github.com/modelcontextprotocol/modelcontextprotocol/blob/main/docs/community/working-groups/interceptors.mdx)?
2. How do you scope and invalidate evidence when a workflow spans multiple requests, retries or concurrent callers? Would a short-lived server-issued receipt be preferable to a host-maintained graph?
3. Can a resource URI plus a digest in tool metadata cover discovery? What concrete case would justify separate list/get methods?

I’d welcome examples of workflows where a simpler handler check or a receipt-based design works better. This is an early request for design feedback. No SEP has been submitted.
