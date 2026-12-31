"""
End-to-end verification tests for the EmbodiOS Embodied AI Ontology-Driven Execution demo:
- Compilable SKILL.md pack (`examples/packs/embodied_execution/SKILL.md`)
- Declarative zero-intrusion proxy config (`examples/embodied_ai/embodied_proxy_config.json`)
- Native GIL-free Rust kernel compilation of 3-layer TBox (`embodied_execution_tbox.ttl`:
  Capability Ontology + Tool Ontology + Execution Ontology, 8 SHACL shapes)
- All 4 Embodied AI scenarios (heterogeneous dual-arm capability/tool dispatch + ATI tool quick-change,
  backward-chaining synthesis + force clamping + child-intrusion self-healing,
  sharp-knife handover prohibition + VLM anti-poisoning + safe-tray redirection,
  and zero-intrusion ROS2 subprocess proxy) across both `auto` (Rust) and `python` engines.
"""

from __future__ import annotations

import asyncio
import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
EMBODIED_DIR = ROOT / "examples" / "embodied_ai"
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))
if str(EMBODIED_DIR) not in sys.path:
    sys.path.insert(0, str(EMBODIED_DIR))

from embodied_execution_demo import (  # noqa: E402
    PROXY_CONFIG_PATH,
    SKILL_PATH,
    TBOX_PATH,
    run_embodied_execution_showcase,
)
from ontology_over_mcp import OntologyProxyConfig, is_rust_available  # noqa: E402
from ontology_over_mcp.compiler import compile_guard_source  # noqa: E402
from ontology_over_mcp.reasoner import get_compiled_tbox_index, split_owl_and_shacl_graphs  # noqa: E402
from ontology_over_mcp.rust_backend import compile_shacl_for_rust, get_rust_kernel  # noqa: E402


class TestEmbodiedAIOntologyDrivenExecutionDemo(unittest.TestCase):
    def test_embodied_skill_pack_and_proxy_config_valid(self) -> None:
        artifacts = compile_guard_source(SKILL_PATH.read_text(encoding="utf-8"), is_markdown=True)
        self.assertEqual(len(artifacts.tool_contracts), 11)
        for required_tool in (
            "inspect_robot_embodiment",
            "perceive_workspace_zone",
            "navigate_base_to_zone",
            "equip_end_effector_tool",
            "plan_collision_free_motion",
            "invalidate_motion_plan",
            "execute_compliant_pinch_grasp",
            "execute_vacuum_suction_pick",
            "execute_heavy_clamp_lift",
            "execute_place_on_surface",
            "execute_human_handover",
        ):
            self.assertIn(required_tool, artifacts.tool_contracts)

        cfg = OntologyProxyConfig.from_file(PROXY_CONFIG_PATH)
        self.assertEqual(cfg.proxy_name, "EmbodiOS-EmbodiedAI-Ontology-Proxy")
        self.assertIn("kg", cfg.extensions)
        self.assertEqual(len(cfg.tool_contracts), 11)

    def test_embodied_tbox_compiles_for_rust_kernel(self) -> None:
        owl_g, shacl_g = split_owl_and_shacl_graphs(TBOX_PATH.read_text(encoding="utf-8"))
        idx = get_compiled_tbox_index(owl_g)
        self.assertTrue(idx.can_use_fast_engine)
        shacl_ok, shapes = compile_shacl_for_rust(shacl_g)
        self.assertTrue(shacl_ok)
        self.assertEqual(len(shapes), 8)
        if is_rust_available():
            rk = get_rust_kernel(owl_g, shacl_g, idx)
            self.assertIsNotNone(rk)

    def test_embodied_four_stories_pass_across_engines(self) -> None:
        engines = ["auto", "python"] if is_rust_available() else ["python"]
        for eng in engines:
            with self.subTest(engine=eng):
                report = asyncio.run(run_embodied_execution_showcase(reasoner_engine=eng, verbose=False))
                self.assertTrue(report["summary"]["all_stories_passed"])
                self.assertEqual(report["summary"]["false_positives"], 0)

                s1 = report["stories"]["story1_capability_tool_dual_arm_and_quick_change"]
                self.assertEqual(s1["plain_mcp_hazards"], 3)
                self.assertEqual(s1["guarded_hazards"], 0)
                self.assertEqual(s1["latte_dispatch"]["arm"], "ARM-LEFT-01")
                self.assertEqual(s1["latte_dispatch"]["skill"], "execute_compliant_pinch_grasp")
                self.assertEqual(s1["tablet_dispatch"]["arm"], "ARM-RIGHT-01")
                self.assertEqual(s1["tablet_dispatch"]["skill"], "execute_vacuum_suction_pick")
                self.assertTrue(s1["battery_auto_tool_change"]["needs_tool_change"])
                self.assertEqual(s1["battery_auto_tool_change"]["equipped_tool"], "TOOL-HEAVY-CLAMP-01")
                self.assertTrue(s1["battery_auto_tool_change"]["succeeded"])
                self.assertTrue(s1["vacuum_on_liquid_blocked"])
                self.assertTrue(s1["occupied_arm_double_grasp_blocked"])

                s2 = report["stories"]["story2_backward_chaining_and_intrusion_self_healing"]
                self.assertTrue(s2["blind_ungrounded_grasp_blocked"])
                self.assertEqual(
                    s2["synthesized_pick_steps"],
                    [
                        "inspect_robot_embodiment",
                        "perceive_workspace_zone",
                        "navigate_base_to_zone",
                        "plan_collision_free_motion",
                    ],
                )
                self.assertTrue(s2["child_intrusion_halted"])
                self.assertTrue(s2["self_healed_handover_succeeded"])
                self.assertEqual(s2["guarded_hazards"], 0)

                s3 = report["stories"]["story3_sharp_knife_prohibition_and_safe_tray_fallback"]
                self.assertTrue(s3["knife_handle_grasp_ok"])
                self.assertTrue(s3["direct_handover_blocked"])
                self.assertEqual(s3["autonomous_fallback_surface"], "SURF-SAFE-TRAY-01")
                self.assertTrue(s3["arm_released_after_place"])
                self.assertEqual(s3["guarded_hazards"], 0)

                s4 = report["stories"]["story4_zero_intrusion_ros2_proxy"]
                self.assertEqual(s4["total_tools"], 15)
                self.assertEqual(s4["guarded_meta_tools"], 11)
                self.assertTrue(s4["kg_tools_mounted"])
                self.assertTrue(s4["capability_mismatch_blocked_via_proxy"])
                self.assertTrue(s4["ontology_driven_pick_via_proxy"])


if __name__ == "__main__":
    unittest.main()
