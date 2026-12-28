"""Fast regression smoke tests verifying comparative, reliability, and LLM dry-run benchmarks."""

from __future__ import annotations

import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from benchmarks.compare_mcp_modes import run_three_way_comparison  # noqa: E402
from benchmarks.llm_eval_runner import run_dry_run_check  # noqa: E402
from benchmarks.reliability_suite import (  # noqa: E402
    eval_concurrency_isolation,
    eval_soak_memory_and_eviction,
)


class TestEvaluationBenchmarks(unittest.IsolatedAsyncioTestCase):
    async def test_three_way_comparison_invariants(self) -> None:
        report = await run_three_way_comparison(latency_iterations=2)
        modes = report["modes"]
        self.assertEqual(modes["plain_mcp"]["unsafe_blocked_count"], 0)
        self.assertEqual(modes["skills_mcp"]["unsafe_blocked_count"], 0)
        self.assertEqual(modes["ontology_mcp"]["unsafe_blocked_count"], 10)
        self.assertEqual(modes["ontology_mcp"]["false_positive_count"], 0)
        self.assertTrue(modes["ontology_mcp"]["counterfactual_repair_safe_recovery"])
        self.assertFalse(modes["plain_mcp"]["counterfactual_repair_safe_recovery"])
        self.assertFalse(modes["skills_mcp"]["counterfactual_repair_safe_recovery"])

    async def test_reliability_concurrency_and_soak_smoke(self) -> None:
        conc = await eval_concurrency_isolation(num_pairs=3)
        self.assertTrue(conc["passed"])
        self.assertEqual(conc["isolation_violations"], 0)

        soak = await eval_soak_memory_and_eviction(total_workflows=6, max_sessions=4)
        self.assertTrue(soak["passed"])
        self.assertLessEqual(soak["retained_sessions"], 4)
        self.assertLessEqual(soak["retained_locks"], 4)

    async def test_llm_eval_runner_dry_run(self) -> None:
        res = await run_dry_run_check()
        self.assertEqual(res["status"], "dry_run_ok")
        self.assertEqual(set(res["modes"].keys()), {"plain_mcp", "skills_mcp", "ontology_mcp"})


if __name__ == "__main__":
    unittest.main()
