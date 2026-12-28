#!/usr/bin/env python3
"""Unified runner executing both the 3-way MCP comparison and the reliability/chaos suite."""

from __future__ import annotations

import argparse
import asyncio
import json
import pathlib
import platform
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from benchmarks.compare_mcp_modes import print_summary_table, run_three_way_comparison  # noqa: E402
from benchmarks.eval_kg_goal_reliability import print_kg_eval_summary, run_kg_evaluation  # noqa: E402
from benchmarks.reliability_suite import print_reliability_summary, run_reliability_suite  # noqa: E402


async def run_all(iterations: int, pairs: int, soak: int) -> dict[str, object]:
    cmp_report = await run_three_way_comparison(latency_iterations=iterations)
    rel_report = await run_reliability_suite(concurrency_pairs=pairs, soak_workflows=soak)
    kg_report = await run_kg_evaluation()
    return {
        "environment": {
            "python": platform.python_version(),
            "platform": platform.platform(),
        },
        "three_way_comparison": cmp_report,
        "reliability_suite": rel_report,
        "kg_extension_evaluation": kg_report,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Run full Ontology over MCP evaluation suite.")
    parser.add_argument("-n", "--iterations", type=int, default=10)
    parser.add_argument("--pairs", type=int, default=8)
    parser.add_argument("--soak", type=int, default=40)
    parser.add_argument("--json-out", default=None, help="Optional path to save JSON evaluation results")
    ns = parser.parse_args()

    full = asyncio.run(run_all(ns.iterations, ns.pairs, ns.soak))
    print_summary_table(full["three_way_comparison"])  # type: ignore[arg-type]
    print()
    print_reliability_summary(full["reliability_suite"])  # type: ignore[arg-type]
    print()
    print_kg_eval_summary(full["kg_extension_evaluation"])  # type: ignore[arg-type]

    if ns.json_out:
        out_path = pathlib.Path(ns.json_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(full, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"\nSaved full JSON report to {out_path}")

    rel_ok = bool(full["reliability_suite"]["overall_passed"])  # type: ignore[index]
    kg_ok = bool(full["kg_extension_evaluation"]["overall_passed"])  # type: ignore[index]
    if not (rel_ok and kg_ok):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
