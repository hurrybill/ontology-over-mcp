#!/usr/bin/env python3
"""
Local latency and throughput micro-benchmark for `DualCoreTBoxReasoner`
across execution modes (`inline`, `thread`, `process`) and ABox sizes.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import pathlib
import statistics
import time
from typing import Any

from rdflib import Graph, Literal, RDF, URIRef, XSD

from ontology_over_mcp import ArgBinding, DualCoreTBoxReasoner, ToolSemanticContract
from ontology_over_mcp.reasoner import split_owl_and_shacl_graphs

ROOT = pathlib.Path(__file__).resolve().parents[1]
TBOX_PATH = ROOT / "examples/ontologies/manufacturing/equipment/tbox.ttl"
MFG = "http://example.org/ontology-over-mcp/manufacturing#"


def build_synthetic_abox(extra_devices: int) -> Graph:
    g = Graph()
    base_dev = URIRef("urn:mcp:session:entity:TC-402")
    base_lock = URIRef("urn:mcp:session:entity:LOTO-TC-402-01")
    g.add((base_dev, RDF.type, URIRef(f"{MFG}ServoTighteningController")))
    g.add((base_dev, URIRef(f"{MFG}operatingState"), Literal("STOPPED", datatype=XSD.string)))
    g.add((base_lock, RDF.type, URIRef(f"{MFG}ActiveSafetyLock")))
    g.add((base_lock, URIRef(f"{MFG}locksEquipment"), base_dev))
    for idx in range(extra_devices):
        d = URIRef(f"urn:mcp:session:entity:DEV-{idx}")
        g.add((d, RDF.type, URIRef(f"{MFG}ServoTighteningController")))
        g.add((d, URIRef(f"{MFG}operatingState"), Literal("RUNNING", datatype=XSD.string)))
    return g


async def run_benchmark(
    iterations: int,
    modes: list[str],
    extra_counts: list[int],
    engines: list[str] | None = None,
) -> list[dict[str, Any]]:
    owl_g, shacl_g = split_owl_and_shacl_graphs(TBOX_PATH.read_text(encoding="utf-8"))
    contract = ToolSemanticContract(
        tool_name="reset_controller_firmware",
        required_ontologies=["ontology://manufacturing/equipment/tbox.ttl"],
        invocation_class=f"{MFG}ResetFirmwareInvocation",
        precondition_shape=f"{MFG}ResetFirmwarePreconditionShape",
        arg_bindings={
            "device_id": ArgBinding(predicate=f"{MFG}targetDevice", node_kind="iri"),
            "target_torque_nm": ArgBinding(
                predicate=f"{MFG}targetTorqueNm",
                node_kind="literal",
                datatype=str(XSD.decimal),
            ),
        },
    )
    args = {"device_id": "TC-402", "target_torque_nm": 85.0}

    rows: list[dict[str, Any]] = []
    for engine in (engines or ["auto"]):
        for mode in modes:
            reasoner = DualCoreTBoxReasoner(
                max_timeout_ms=5000,
                execution_mode=mode,
                reasoner_engine=engine,
            )
            try:
                # Warmup (also spawns worker once for `process` mode)
                warm_abox = build_synthetic_abox(0)
                rep = await reasoner.validate_invocation_async(contract, args, warm_abox, owl_g, shacl_g)
                assert rep.conforms

                for extra in extra_counts:
                    abox = build_synthetic_abox(extra)
                    samples_ms: list[float] = []
                    t_start = time.perf_counter()
                    for _ in range(iterations):
                        t0 = time.perf_counter()
                        rep = await reasoner.validate_invocation_async(contract, args, abox, owl_g, shacl_g)
                        assert rep.conforms
                        samples_ms.append((time.perf_counter() - t0) * 1000.0)
                    total_s = time.perf_counter() - t_start
                    sorted_s = sorted(samples_ms)
                    p95_idx = min(len(sorted_s) - 1, int(len(sorted_s) * 0.95))
                    rows.append(
                        {
                            "engine": engine,
                            "mode": mode,
                            "abox_triples": len(abox),
                            "iterations": iterations,
                            "mean_ms": round(statistics.mean(samples_ms), 2),
                            "p50_ms": round(statistics.median(samples_ms), 2),
                            "p95_ms": round(sorted_s[p95_idx], 2),
                            "throughput_rps": round(iterations / total_s, 1),
                        }
                    )
            finally:
                reasoner.close()
    return rows


def main() -> None:
    parser = argparse.ArgumentParser(description="Benchmark DualCoreTBoxReasoner latency and throughput.")
    parser.add_argument("-n", "--iterations", type=int, default=15, help="Iterations per scenario (default: 15)")
    parser.add_argument(
        "--modes",
        nargs="+",
        default=["inline", "thread", "process"],
        choices=["inline", "thread", "process"],
    )
    parser.add_argument(
        "--engines",
        nargs="+",
        default=["auto"],
        choices=["auto", "owlrl"],
        help="Reasoner engines to benchmark (pass `--engines auto owlrl` to compare compiled vs legacy owlrl)",
    )
    parser.add_argument("--json", action="store_true", help="Output JSON instead of table")
    ns = parser.parse_args()

    rows = asyncio.run(run_benchmark(ns.iterations, ns.modes, [0, 20, 80], engines=ns.engines))
    if ns.json:
        print(json.dumps(rows, indent=2))
        return

    print(f"{'Engine':<7} {'Mode':<8} {'ABox':>6} {'Mean(ms)':>10} {'P50(ms)':>9} {'P95(ms)':>9} {'Req/s':>8}")
    print("-" * 64)
    for r in rows:
        print(
            f"{r['engine']:<7} {r['mode']:<8} {r['abox_triples']:>6} {r['mean_ms']:>10.2f} "
            f"{r['p50_ms']:>9.2f} {r['p95_ms']:>9.2f} {r['throughput_rps']:>8.1f}"
        )


if __name__ == "__main__":
    main()
