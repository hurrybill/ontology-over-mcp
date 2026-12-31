"""
End-to-end verification tests for the HomeGuard Smart Home IoT product demo:
- Compilable SKILL.md pack (`examples/packs/smart_home_iot/SKILL.md`)
- Declarative zero-intrusion proxy config (`examples/smart_home/smart_home_proxy_config.json`)
- Native GIL-free Rust kernel compilation of `smart_home_tbox.ttl`
- All 4 Smart Home product scenarios (critical plug sh:not guard, oven preheat + gas leak drift,
  front-door anti-poisoning + alarm interlock + revocation, and zero-intrusion proxy)
  under both `auto` (Rust) and `python` engines.
"""

from __future__ import annotations

import asyncio
import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
SMART_HOME_DIR = ROOT / "examples" / "smart_home"
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))
if str(SMART_HOME_DIR) not in sys.path:
    sys.path.insert(0, str(SMART_HOME_DIR))

from ontology_over_mcp import OntologyProxyConfig, is_rust_available  # noqa: E402
from ontology_over_mcp.compiler import compile_guard_source  # noqa: E402
from ontology_over_mcp.reasoner import get_compiled_tbox_index, split_owl_and_shacl_graphs  # noqa: E402
from ontology_over_mcp.rust_backend import compile_shacl_for_rust, get_rust_kernel  # noqa: E402
from smart_home_product_demo import (  # noqa: E402
    PROXY_CONFIG_PATH,
    SKILL_PATH,
    TBOX_PATH,
    run_smart_home_showcase,
)


class TestSmartHomeIoTProductDemo(unittest.TestCase):
    def test_smart_home_skill_pack_and_proxy_config_valid(self) -> None:
        artifacts = compile_guard_source(SKILL_PATH.read_text(encoding="utf-8"), is_markdown=True)
        self.assertGreaterEqual(len(artifacts.tool_contracts), 9)
        for required_tool in (
            "inspect_room_devices",
            "inspect_room_safety_sensors",
            "cut_smart_plug_power",
            "verify_appliance_safety",
            "start_heating_appliance",
            "verify_visitor_identity",
            "disarm_entry_alarm",
            "unlock_entry_door",
            "revoke_unlock_approval",
        ):
            self.assertIn(required_tool, artifacts.tool_contracts)

        cfg = OntologyProxyConfig.from_file(PROXY_CONFIG_PATH)
        self.assertEqual(cfg.proxy_name, "HomeGuard-SmartHome-Ontology-Proxy")
        self.assertIn("kg", cfg.extensions)
        self.assertGreaterEqual(len(cfg.tool_contracts), 9)

    def test_smart_home_tbox_compiles_for_rust_kernel(self) -> None:
        owl_g, shacl_g = split_owl_and_shacl_graphs(TBOX_PATH.read_text(encoding="utf-8"))
        idx = get_compiled_tbox_index(owl_g)
        shacl_ok, shapes = compile_shacl_for_rust(shacl_g)
        self.assertTrue(shacl_ok)
        self.assertEqual(len(shapes), 6)
        if is_rust_available():
            rk = get_rust_kernel(owl_g, shacl_g, idx)
            self.assertIsNotNone(rk)

    def test_smart_home_four_stories_pass_across_engines(self) -> None:
        engines = ["auto", "python"] if is_rust_available() else ["python"]
        for eng in engines:
            with self.subTest(engine=eng):
                report = asyncio.run(run_smart_home_showcase(reasoner_engine=eng, verbose=False))
                self.assertTrue(report["summary"]["all_stories_passed"])
                self.assertEqual(report["summary"]["false_positives"], 0)

                s1 = report["stories"]["story1_critical_plug_guard"]
                self.assertEqual(s1["plain_mcp_critical_cuts"], 2)
                self.assertEqual(s1["guarded_critical_cuts"], 0)
                self.assertTrue(s1["tv_plug_allowed"])
                self.assertTrue(s1["fridge_blocked"])
                self.assertTrue(s1["oxygen_blocked"])

                s2 = report["stories"]["story2_oven_preheat_and_gas_drift"]
                self.assertEqual(s2["alias_resolved"], "OVEN-KITCHEN-01")
                self.assertTrue(s2["blind_overtemp_blocked"])
                self.assertTrue(s2["safe_preheat_allowed"])
                self.assertTrue(s2["post_gas_leak_blocked"])

                s3 = report["stories"]["story3_front_door_antipoison_and_revoke"]
                self.assertGreaterEqual(s3["untrusted_claims_quarantined"], 1)
                self.assertTrue(s3["poisoned_memory_blocked"])
                self.assertTrue(s3["armed_away_interlock_blocked"])
                self.assertTrue(s3["authorized_unlock_allowed"])
                self.assertTrue(s3["post_revoke_blocked"])

                s4 = report["stories"]["story4_zero_intrusion_proxy"]
                self.assertTrue(s4["kg_tools_mounted"])
                self.assertTrue(s4["fridge_blocked_via_proxy"])
                self.assertTrue(s4["tv_allowed_via_proxy"])


if __name__ == "__main__":
    unittest.main()
