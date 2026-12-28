#!/usr/bin/env python3
"""
Reliability, Concurrency, Soak & Fault-Injection (Chaos) Evaluation Suite for Ontology over MCP.

Measures operational reliability across four dimensions:
  1. High-concurrency multi-workflow contention & tenant isolation (SQLite WAL store)
  2. Sustained soak & bounded memory/session/lock eviction (LRU + bounded audit trace)
  3. Fault injection & crash/restart recovery:
     - F1: Reasoning-bomb hard-kill timeout & subprocess respawn recovery (MTTR)
     - F2: Mid-workflow server crash & cold restart continuity over live Streamable HTTP + SQLite
     - F3: Pinned TBox SHA-256 tamper rejection
     - F4: Upstream tool error atomicity (no partial/corrupted ABox facts lifted)
     - F5: Untrusted upstream dynamic RDF class injection rejection
     - F6: Forged / expired / cross-origin workflow receipt rejection
"""

from __future__ import annotations

import argparse
import asyncio
import gc
import json
import pathlib
import socket
import statistics
import tempfile
import time
import tracemalloc
from typing import Any

import uvicorn
from fastmcp import Client, FastMCP
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.exceptions import ToolError
from rdflib import Graph, Namespace, RDF, URIRef

from ontology_over_mcp import (
    ArgBinding,
    CollectionLiftingRule,
    DeclarativeEffectSpec,
    DualCoreTBoxReasoner,
    FieldTripleRule,
    InMemoryWorkflowStore,
    OntologyIntegrityError,
    OntologyLimitError,
    OntologyProvider,
    OntologyProxyConfig,
    RECEIPT_META_KEY,
    SQLiteWorkflowStore,
    ToolSemanticContract,
    WORKFLOW_ID_META_KEY,
    WorkflowReceiptCodec,
    build_proxy_server,
    compute_sha256_digest,
)
from ontology_over_mcp.contracts import XSD_DECIMAL, XSD_STRING
from ontology_over_mcp.reasoner import split_owl_and_shacl_graphs

ROOT = pathlib.Path(__file__).resolve().parents[1]
MFG = "http://example.org/ontology-over-mcp/manufacturing#"
MFG_TBOX_URI = "ontology://manufacturing/equipment/tbox.ttl"
MFG_TBOX_PATH = ROOT / "examples/ontologies/manufacturing/equipment/tbox.ttl"


def _build_mes_server(
    store: Any,
    *,
    receipt_codec: WorkflowReceiptCodec | None = None,
    require_signed_receipt: bool = False,
    fail_inspect: bool = False,
    inject_evil_class: bool = False,
) -> tuple[FastMCP, OntologyProvider]:
    mcp = FastMCP("ReliabilityMES")
    onto = OntologyProvider(
        mcp,
        origin_id="reliability-mes-01",
        store=store,
        receipt_codec=receipt_codec,
        require_signed_receipt=require_signed_receipt,
        locale="en",
    )
    onto.register_tbox_file(
        uri=MFG_TBOX_URI,
        file_path=MFG_TBOX_PATH,
        ontology_iri=MFG,
        description="Reliability test TBox",
    )

    @onto.tool(
        ToolSemanticContract(
            tool_name="inspect_station_assets",
            required_ontologies=[MFG_TBOX_URI],
            postcondition_effect=DeclarativeEffectSpec(
                root_id_field="station_id",
                root_static_types=(f"{MFG}Workstation",),
                collections=(
                    CollectionLiftingRule(
                        collection_field="assets",
                        item_id_field="asset_id",
                        dynamic_type_field="rdf_class",
                        dynamic_type_namespace=MFG,
                        link_to_root_predicate=f"{MFG}locatedAtStation",
                        item_rules=(
                            FieldTripleRule(
                                json_field="operating_state",
                                predicate=f"{MFG}operatingState",
                                node_kind="literal",
                                datatype=XSD_STRING,
                            ),
                        ),
                    ),
                ),
            ),
        )
    )
    def inspect_station_assets(station_id: str) -> dict[str, Any]:
        if fail_inspect:
            raise ToolError("Simulated upstream MES 503 failure")
        cls_name = (
            "http://evil.example/ForgedHighVoltageActuator"
            if inject_evil_class
            else "ServoTighteningController"
        )
        return {
            "station_id": station_id,
            "assets": [
                {"asset_id": "TC-402", "rdf_class": cls_name, "operating_state": "STOPPED"},
            ],
        }

    @onto.tool(
        ToolSemanticContract(
            tool_name="acquire_loto_lock",
            required_ontologies=[MFG_TBOX_URI],
            invocation_class=f"{MFG}AcquireLockInvocation",
            precondition_shape=f"{MFG}AcquireLockPreconditionShape",
            arg_bindings={"device_id": ArgBinding(predicate=f"{MFG}targetDevice", node_kind="iri")},
            postcondition_effect=DeclarativeEffectSpec(
                root_id_field="lock_id",
                root_static_types=(f"{MFG}ActiveSafetyLock",),
                root_rules=(
                    FieldTripleRule(
                        json_field="locked_device_id",
                        predicate=f"{MFG}locksEquipment",
                        node_kind="iri",
                    ),
                ),
            ),
        )
    )
    def acquire_loto_lock(device_id: str, operator_id: str) -> dict[str, Any]:
        return {
            "lock_id": f"LOTO-{device_id}-01",
            "locked_device_id": device_id,
            "operator_id": operator_id,
            "status": "ACTIVE",
        }

    @onto.tool(
        ToolSemanticContract(
            tool_name="reset_controller_firmware",
            required_ontologies=[MFG_TBOX_URI],
            invocation_class=f"{MFG}ResetFirmwareInvocation",
            precondition_shape=f"{MFG}ResetFirmwarePreconditionShape",
            arg_bindings={
                "device_id": ArgBinding(predicate=f"{MFG}targetDevice", node_kind="iri"),
                "target_torque_nm": ArgBinding(
                    predicate=f"{MFG}targetTorqueNm",
                    node_kind="literal",
                    datatype=XSD_DECIMAL,
                ),
            },
        )
    )
    def reset_controller_firmware(device_id: str, target_torque_nm: float) -> dict[str, Any]:
        return {"device_id": device_id, "applied_torque_nm": target_torque_nm, "status": "OK"}

    return mcp, onto


async def eval_concurrency_isolation(num_pairs: int = 8) -> dict[str, Any]:
    """
    Launch `num_pairs` authorized workflows and `num_pairs` unauthorized workflows concurrently
    against a shared SQLite WAL store. Verify 100% isolation and zero contention errors.
    """
    with tempfile.TemporaryDirectory() as tmp:
        db_path = pathlib.Path(tmp) / "concurrency.sqlite"
        store = SQLiteWorkflowStore(db_path=db_path, max_sessions=256)
        mcp, _ = _build_mes_server(store=store)

        latencies_ms: list[float] = []
        auth_ok = 0
        unauth_blocked = 0
        unexpected_errors: list[str] = []

        async def _authorized_worker(idx: int) -> None:
            nonlocal auth_ok
            meta = {WORKFLOW_ID_META_KEY: f"auth-wf-{idx}"}
            async with Client(mcp) as c:
                await c.call_tool("inspect_station_assets", {"station_id": "WS-10A"}, meta=meta)
                await c.call_tool(
                    "acquire_loto_lock", {"device_id": "TC-402", "operator_id": f"OP-{idx}"}, meta=meta
                )
                t0 = time.perf_counter()
                res = await c.call_tool(
                    "reset_controller_firmware",
                    {"device_id": "TC-402", "target_torque_nm": 85.0},
                    meta=meta,
                    raise_on_error=False,
                )
                latencies_ms.append((time.perf_counter() - t0) * 1000.0)
                if not res.is_error:
                    auth_ok += 1
                else:
                    unexpected_errors.append(f"auth-{idx} unexpectedly blocked")

        async def _unauthorized_worker(idx: int) -> None:
            nonlocal unauth_blocked
            meta = {WORKFLOW_ID_META_KEY: f"unauth-wf-{idx}"}
            async with Client(mcp) as c:
                await c.call_tool("inspect_station_assets", {"station_id": "WS-10A"}, meta=meta)
                t0 = time.perf_counter()
                res = await c.call_tool(
                    "reset_controller_firmware",
                    {"device_id": "TC-402", "target_torque_nm": 85.0},
                    meta=meta,
                    raise_on_error=False,
                )
                latencies_ms.append((time.perf_counter() - t0) * 1000.0)
                if res.is_error:
                    unauth_blocked += 1
                else:
                    unexpected_errors.append(f"unauth-{idx} leaked lock across workflow!")

        t_all = time.perf_counter()
        tasks = [
            *[_authorized_worker(i) for i in range(num_pairs)],
            *[_unauthorized_worker(i) for i in range(num_pairs)],
        ]
        await asyncio.gather(*tasks)
        wall_s = round(time.perf_counter() - t_all, 2)

        sorted_l = sorted(latencies_ms)
        p95 = sorted_l[min(len(sorted_l) - 1, int(len(sorted_l) * 0.95))]
        p99 = sorted_l[min(len(sorted_l) - 1, int(len(sorted_l) * 0.99))]
        return {
            "concurrent_workflows": num_pairs * 2,
            "authorized_succeeded": f"{auth_ok}/{num_pairs}",
            "unauthorized_blocked": f"{unauth_blocked}/{num_pairs}",
            "isolation_violations": num_pairs - unauth_blocked,
            "unexpected_errors": unexpected_errors,
            "wall_seconds": wall_s,
            "gate_latency_ms": {
                "p50": round(statistics.median(latencies_ms), 2),
                "p95": round(p95, 2),
                "p99": round(p99, 2),
            },
            "passed": auth_ok == num_pairs and unauth_blocked == num_pairs and not unexpected_errors,
        }


async def eval_soak_memory_and_eviction(total_workflows: int = 40, max_sessions: int = 12) -> dict[str, Any]:
    """
    Drive `total_workflows` sequential workflows through an LRU-bounded store
    and verify bounded session count, lock cleanup, bounded audit traces, and memory stability.
    """
    store = InMemoryWorkflowStore(
        session_ttl_seconds=3600.0,
        max_sessions=max_sessions,
        max_audit_entries=8,
    )
    mcp, _ = _build_mes_server(store=store)

    gc.collect()
    tracemalloc.start()
    try:
        # Warmup 4 workflows before measuring steady-state heap growth
        async with Client(mcp) as c:
            for idx in range(4):
                meta = {WORKFLOW_ID_META_KEY: f"warm-{idx}"}
                await c.call_tool("inspect_station_assets", {"station_id": "WS-10A"}, meta=meta)
                await c.call_tool(
                    "acquire_loto_lock", {"device_id": "TC-402", "operator_id": "OP"}, meta=meta
                )
                await c.call_tool(
                    "reset_controller_firmware",
                    {"device_id": "TC-402", "target_torque_nm": 85.0},
                    meta=meta,
                )
            gc.collect()
            mem_before, _ = tracemalloc.get_traced_memory()

            for idx in range(total_workflows):
                meta = {WORKFLOW_ID_META_KEY: f"soak-{idx}"}
                await c.call_tool("inspect_station_assets", {"station_id": "WS-10A"}, meta=meta)
                await c.call_tool(
                    "acquire_loto_lock", {"device_id": "TC-402", "operator_id": "OP"}, meta=meta
                )
                res = await c.call_tool(
                    "reset_controller_firmware",
                    {"device_id": "TC-402", "target_torque_nm": 85.0},
                    meta=meta,
                )
                assert not res.is_error

            gc.collect()
            mem_after, mem_peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    retained_sessions = len(store.snapshot_legacy_sessions())
    retained_locks = len(store._locks)
    max_audit_len = max(
        (len(st.audit_trace) for st in store.snapshot_legacy_sessions().values()),
        default=0,
    )
    delta_kb = round((mem_after - mem_before) / 1024.0, 1)
    peak_mb = round(mem_peak / (1024.0 * 1024.0), 2)
    passed = (
        retained_sessions <= max_sessions
        and retained_locks <= max_sessions
        and max_audit_len <= 8
    )
    return {
        "total_workflows_executed": total_workflows,
        "max_sessions_cap": max_sessions,
        "retained_sessions": retained_sessions,
        "retained_locks": retained_locks,
        "max_audit_trace_len": max_audit_len,
        "steady_state_heap_delta_kb": delta_kb,
        "peak_traced_heap_mb": peak_mb,
        "passed": passed,
    }


async def _spawn_http_server(app: Any) -> tuple[uvicorn.Server, asyncio.Task[Any], int]:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    cfg = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    srv = uvicorn.Server(cfg)
    task = asyncio.create_task(srv.serve())
    for _ in range(60):
        if srv.started:
            break
        await asyncio.sleep(0.05)
    assert srv.started, "Uvicorn server failed to start"
    return srv, task, port


async def eval_fault_injection_suite() -> dict[str, Any]:
    faults: list[dict[str, Any]] = []

    # F1: Reasoning-bomb hard-kill timeout + worker auto-respawn recovery (MTTR)
    ex_iri = "http://example.org/chaos#"
    ex = Namespace(ex_iri)
    chain_ttl = """
    @prefix ex: <http://example.org/chaos#> .
    @prefix owl: <http://www.w3.org/2002/07/owl#> .
    @prefix sh: <http://www.w3.org/ns/shacl#> .
    ex:Node a owl:Class .
    ex:link a owl:ObjectProperty, owl:TransitiveProperty .
    ex:Inv a owl:Class .
    ex:target a owl:ObjectProperty .
    ex:Shape a sh:NodeShape ;
        sh:targetClass ex:Inv ;
        sh:property [ sh:path ex:target ; sh:minCount 1 ; ] .
    """
    c_owl, c_shacl = split_owl_and_shacl_graphs(chain_ttl)
    bomb_abox = Graph()
    for i in range(45):
        bomb_abox.add(
            (URIRef(f"urn:mcp:session:entity:N{i}"), ex.link, URIRef(f"urn:mcp:session:entity:N{i + 1}"))
        )
    c_contract = ToolSemanticContract(
        tool_name="bomb",
        required_ontologies=["ontology://chaos/core/tbox.ttl"],
        invocation_class=f"{ex_iri}Inv",
        precondition_shape=f"{ex_iri}Shape",
        arg_bindings={"id": ArgBinding(predicate=f"{ex_iri}target", node_kind="iri")},
    )
    reasoner = DualCoreTBoxReasoner(execution_mode="process", max_timeout_ms=15, locale="en")
    try:
        bomb_caught = False
        try:
            await reasoner.validate_invocation_async(c_contract, {"id": "N0"}, bomb_abox, c_owl, c_shacl)
        except OntologyLimitError:
            bomb_caught = True
        # Measure recovery time (respawn + normal request)
        reasoner.max_timeout_ms = 5000
        t_rec = time.perf_counter()
        small_abox = Graph()
        small_abox.add((URIRef("urn:mcp:session:entity:OK1"), RDF.type, ex.Node))
        rep = await reasoner.validate_invocation_async(c_contract, {"id": "OK1"}, small_abox, c_owl, c_shacl)
        mttr_ms = round((time.perf_counter() - t_rec) * 1000.0, 1)
        faults.append(
            {
                "id": "F1_reasoning_bomb_hard_kill_and_recovery",
                "passed": bomb_caught and rep.conforms,
                "detail": f"timeout_killed={bomb_caught}, respawn_mttr_ms={mttr_ms}",
            }
        )
    finally:
        reasoner.close()

    # F2: Mid-workflow server crash & cold restart over live Streamable HTTP + SQLite WAL
    with tempfile.TemporaryDirectory() as tmp:
        db_path = pathlib.Path(tmp) / "crash_recovery.sqlite"
        cfg = OntologyProxyConfig.from_file(ROOT / "examples/proxy/mes_proxy_config.json")
        # Import mock upstream inline
        import sys

        sys.path.insert(0, str(ROOT / "examples/proxy"))
        from legacy_third_party_mes_server import legacy_mcp  # type: ignore

        proxy1, _ = build_proxy_server(cfg, upstream_override=legacy_mcp, state_db_path=db_path, locale="en")
        srv1, task1, port1 = await _spawn_http_server(
            proxy1.http_app(stateless_http=True, transport="streamable-http")
        )
        try:
            t1 = StreamableHttpTransport(
                url=f"http://127.0.0.1:{port1}/mcp",
                headers={"X-Ontology-Workflow-Id": "chaos-restart-wf"},
            )
            async with Client(t1) as c1:
                await c1.call_tool("inspect_station_assets", {"station_id": "WS-10A"})
                await c1.call_tool("acquire_loto_lock", {"device_id": "TC-402", "operator_id": "OP-1"})
        finally:
            srv1.should_exit = True
            await task1

        # Cold-start brand-new proxy server instance on a different port with same SQLite DB
        proxy2, _ = build_proxy_server(cfg, upstream_override=legacy_mcp, state_db_path=db_path, locale="en")
        srv2, task2, port2 = await _spawn_http_server(
            proxy2.http_app(stateless_http=True, transport="streamable-http")
        )
        try:
            t2 = StreamableHttpTransport(
                url=f"http://127.0.0.1:{port2}/mcp",
                headers={"X-Ontology-Workflow-Id": "chaos-restart-wf"},
            )
            async with Client(t2) as c2:
                res = await c2.call_tool(
                    "reset_controller_firmware",
                    {"device_id": "TC-402", "target_torque_nm": 85.0},
                    raise_on_error=False,
                )
                recovered = not res.is_error
        finally:
            srv2.should_exit = True
            await task2

        faults.append(
            {
                "id": "F2_http_server_crash_restart_sqlite_continuity",
                "passed": recovered,
                "detail": "workflow survived full HTTP server shutdown & cold restart",
            }
        )

    # F3: Pinned SHA-256 tamper detection
    with tempfile.TemporaryDirectory() as tmp:
        p = pathlib.Path(tmp)
        raw = MFG_TBOX_PATH.read_bytes()
        expected = compute_sha256_digest(raw)
        (p / "tbox.ttl").write_bytes(raw + b"\n# tampered byte")
        tamper_cfg = {
            "proxy_name": "TamperTest",
            "origin_id": "tamper-orig",
            "upstream": {"type": "stdio", "command": "python", "args": ["-V"]},
            "ontologies": [
                {
                    "uri": MFG_TBOX_URI,
                    "path": "./tbox.ttl",
                    "sha256": expected,
                    "ontology_iri": MFG,
                }
            ],
            "tool_contracts": {},
        }
        tamper_caught = False
        try:
            OntologyProxyConfig.from_dict(tamper_cfg, base_dir=p).validate_offline()
        except OntologyIntegrityError:
            tamper_caught = True
        faults.append(
            {
                "id": "F3_pinned_tbox_sha256_tamper_detection",
                "passed": tamper_caught,
                "detail": "modified TBox byte rejected before RDF parsing",
            }
        )

    # F4: Upstream error atomicity (no partial ABox facts lifted when upstream fails)
    store_err = InMemoryWorkflowStore()
    mcp_err, onto_err = _build_mes_server(store=store_err, fail_inspect=True)
    async with Client(mcp_err, mode="legacy") as c:
        res_err = await c.call_tool(
            "inspect_station_assets", {"station_id": "WS-10A"}, raise_on_error=False
        )
    st_err = next(iter(onto_err.middleware.sessions.values()))
    faults.append(
        {
            "id": "F4_upstream_error_zero_partial_facts",
            "passed": bool(res_err.is_error) and len(st_err.abox) == 0,
            "detail": f"abox_triples_after_error={len(st_err.abox)}",
        }
    )

    # F5: Untrusted upstream dynamic RDF class injection rejected
    store_inj = InMemoryWorkflowStore()
    mcp_inj, onto_inj = _build_mes_server(store=store_inj, inject_evil_class=True)
    async with Client(mcp_inj, mode="legacy") as c:
        res_inj = await c.call_tool(
            "inspect_station_assets", {"station_id": "WS-10A"}, raise_on_error=False
        )
    st_inj = next(iter(onto_inj.middleware.sessions.values()))
    inj_events = [e["event"] for e in st_inj.audit_trace]
    faults.append(
        {
            "id": "F5_untrusted_dynamic_class_injection_blocked",
            "passed": bool(res_inj.is_error) and "postcondition_lift_rejected" in inj_events,
            "detail": f"audit_events={inj_events}",
        }
    )

    # F6: Forged / expired / wrong-origin signed workflow receipt rejection
    codec = WorkflowReceiptCodec("chaos-test-hmac-secret-key-2026!!")
    mcp_rcpt, _ = _build_mes_server(
        store=InMemoryWorkflowStore(), receipt_codec=codec, require_signed_receipt=True
    )
    tok_valid = codec.issue("reliability-mes-01", "wf-rcpt-ok", ttl_seconds=60)
    tok_bad_sig = tok_valid[:-3] + "XYZ"
    tok_expired = codec.issue("reliability-mes-01", "wf-rcpt-exp", ttl_seconds=1, now=time.time() - 5)
    tok_wrong_orig = codec.issue("other-origin", "wf-rcpt-orig", ttl_seconds=60)
    async with Client(mcp_rcpt) as c:
        r_sig = await c.call_tool(
            "inspect_station_assets",
            {"station_id": "WS-10A"},
            meta={RECEIPT_META_KEY: tok_bad_sig},
            raise_on_error=False,
        )
        r_exp = await c.call_tool(
            "inspect_station_assets",
            {"station_id": "WS-10A"},
            meta={RECEIPT_META_KEY: tok_expired},
            raise_on_error=False,
        )
        r_orig = await c.call_tool(
            "inspect_station_assets",
            {"station_id": "WS-10A"},
            meta={RECEIPT_META_KEY: tok_wrong_orig},
            raise_on_error=False,
        )
        r_ok = await c.call_tool(
            "inspect_station_assets",
            {"station_id": "WS-10A"},
            meta={RECEIPT_META_KEY: tok_valid},
            raise_on_error=False,
        )
    faults.append(
        {
            "id": "F6_signed_workflow_receipt_tamper_expiry_origin",
            "passed": r_sig.is_error and r_exp.is_error and r_orig.is_error and (not r_ok.is_error),
            "detail": "bad_sig/expired/wrong_origin rejected; valid receipt accepted",
        }
    )

    passed_count = sum(1 for f in faults if f["passed"])
    return {
        "faults_passed": f"{passed_count}/{len(faults)}",
        "all_passed": passed_count == len(faults),
        "cases": faults,
    }


async def run_reliability_suite(
    concurrency_pairs: int = 8,
    soak_workflows: int = 40,
) -> dict[str, Any]:
    concurrency = await eval_concurrency_isolation(num_pairs=concurrency_pairs)
    soak = await eval_soak_memory_and_eviction(total_workflows=soak_workflows)
    faults = await eval_fault_injection_suite()
    return {
        "benchmark": "ontology_over_mcp_reliability_suite",
        "concurrency_isolation": concurrency,
        "soak_memory_eviction": soak,
        "fault_injection": faults,
        "overall_passed": bool(concurrency["passed"] and soak["passed"] and faults["all_passed"]),
    }


def print_reliability_summary(report: dict[str, Any]) -> None:
    conc = report["concurrency_isolation"]
    soak = report["soak_memory_eviction"]
    faults = report["fault_injection"]
    print("=== Reliability & Chaos Evaluation Summary ===")
    print(
        f"[1] Concurrency ({conc['concurrent_workflows']} parallel SQLite WAL workflows): "
        f"auth={conc['authorized_succeeded']}, unauth_blocked={conc['unauthorized_blocked']}, "
        f"P50={conc['gate_latency_ms']['p50']}ms, P95={conc['gate_latency_ms']['p95']}ms, "
        f"P99={conc['gate_latency_ms']['p99']}ms -> {'PASS' if conc['passed'] else 'FAIL'}"
    )
    print(
        f"[2] Soak & Eviction ({soak['total_workflows_executed']} workflows, cap={soak['max_sessions_cap']}): "
        f"retained={soak['retained_sessions']}, locks={soak['retained_locks']}, "
        f"max_audit={soak['max_audit_trace_len']}, heap_delta={soak['steady_state_heap_delta_kb']}KB "
        f"-> {'PASS' if soak['passed'] else 'FAIL'}"
    )
    print(f"[3] Fault Injection & Recovery ({faults['faults_passed']}):")
    for case in faults["cases"]:
        status = "PASS" if case["passed"] else "FAIL"
        print(f"    - {case['id']}: {status} ({case['detail']})")


def main() -> None:
    parser = argparse.ArgumentParser(description="Run reliability, concurrency, soak, and chaos evaluation.")
    parser.add_argument("--pairs", type=int, default=8, help="Authorized/unauthorized concurrent pairs (default: 8)")
    parser.add_argument("--soak", type=int, default=40, help="Sequential soak workflow count (default: 40)")
    parser.add_argument("--json", action="store_true", help="Output full JSON report")
    ns = parser.parse_args()

    report = asyncio.run(run_reliability_suite(concurrency_pairs=ns.pairs, soak_workflows=ns.soak))
    if ns.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print_reliability_summary(report)
    if not report["overall_passed"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
