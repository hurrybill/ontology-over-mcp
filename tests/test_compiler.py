"""
Unit & CLI tests for the YAML / `SKILL.md` -> OWL 2 RL + SHACL (`.ttl`) compiler:
- Compiling `examples/packs/manufacturing_loto/SKILL.md`
- Compiling `examples/packs/k8s_safe_drain/SKILL.md`
- Verifying generated Turtle axioms, SHACL sequence paths, `sh:not`, numeric envelopes,
  custom frontmatter auto-injection, declarative lifter execution, and `onto-mcp-proxy compile` CLI!
"""

from __future__ import annotations

import io
import json
import pathlib
import sys
import tempfile
import unittest
from contextlib import redirect_stdout

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from ontology_over_mcp.cli import main as cli_main  # noqa: E402
from ontology_over_mcp.compiler import compile_guard_source  # noqa: E402
from ontology_over_mcp.lifter import DeclarativeJSONLifter  # noqa: E402
from ontology_over_mcp.protocol import parse_skill_ontology_imports  # noqa: E402
from ontology_over_mcp.proxy import OntologyProxyConfig  # noqa: E402


class TestTBoxSpecCompiler(unittest.TestCase):
    def test_compile_manufacturing_loto_skill_pack(self) -> None:
        md_path = ROOT / "examples/packs/manufacturing_loto/SKILL.md"
        artifacts = compile_guard_source(md_path.read_text(encoding="utf-8"), is_markdown=True)

        self.assertEqual(artifacts.ontology_uri, "ontology://manufacturing/equipment/tbox.ttl")
        self.assertEqual(artifacts.skill_name, "controller-maintenance")

        # Check OWL 2 RL axioms & SHACL sequence path in generated Turtle bytecode
        ttl = artifacts.turtle_tbox
        self.assertIn("mfg:ServoTighteningController a owl:Class ;\n    rdfs:subClassOf mfg:HighVoltageActuator .", ttl)
        self.assertIn("owl:disjointWith mfg:SpatialLocation", ttl)
        self.assertIn("owl:inverseOf mfg:hasActiveLock", ttl)
        self.assertIn("sh:path ( mfg:targetDevice mfg:hasActiveLock ) ;", ttl)
        self.assertIn('sh:hasValue "STOPPED"^^xsd:string ;', ttl)
        self.assertIn("sh:minInclusive 20.0 ;", ttl)
        self.assertIn("sh:maxInclusive 120.0 ;", ttl)

        # Verify compiled DeclarativeEffectSpec works directly with DeclarativeJSONLifter
        inspect_contract = artifacts.tool_contracts["inspect_station_assets"]
        self.assertIsNotNone(inspect_contract.postcondition_effect)
        assert inspect_contract.postcondition_effect is not None
        sink: set[tuple[object, object, object]] = set()
        lifter = DeclarativeJSONLifter(use_rdflib=False)
        count = lifter.lift(
            {
                "station_id": "WS-10A",
                "assets": [{"asset_id": "TC-402", "rdf_class": "ServoTighteningController", "operating_state": "STOPPED"}],
            },
            inspect_contract.postcondition_effect,
            sink,
        )
        self.assertEqual(count, 4)

        # Verify annotated SKILL.md now carries project-specific extension metadata
        assert artifacts.annotated_skill_md is not None
        imports = parse_skill_ontology_imports(artifacts.annotated_skill_md)
        self.assertEqual(imports, ["ontology://manufacturing/equipment/tbox.ttl"])

    def test_cli_compile_k8s_pack_and_offline_validate(self) -> None:
        k8s_skill = ROOT / "examples/packs/k8s_safe_drain/SKILL.md"
        with tempfile.TemporaryDirectory() as tmp:
            out_buf = io.StringIO()
            with redirect_stdout(out_buf):
                rc = cli_main(
                    [
                        "compile",
                        "--input",
                        str(k8s_skill),
                        "--out-dir",
                        tmp,
                        "--upstream-cmd",
                        "python -V",
                        "--strip-fence",
                    ]
                )
            self.assertEqual(rc, 0)

            tbox_path = pathlib.Path(tmp) / "tbox.ttl"
            skill_out = pathlib.Path(tmp) / "SKILL.md"
            cfg_out = pathlib.Path(tmp) / "proxy-config.json"

            self.assertTrue(tbox_path.is_file())
            self.assertTrue(skill_out.is_file())
            self.assertTrue(cfg_out.is_file())

            # Fence was stripped from emitted SKILL.md while project import metadata remains intact
            emitted_md = skill_out.read_text(encoding="utf-8")
            self.assertNotIn("```ontology-guard", emitted_md)
            self.assertEqual(
                parse_skill_ontology_imports(emitted_md),
                ["ontology://infra/k8s-node-safety/tbox.ttl"],
            )

            # sh:not [ sh:class k8s:ControlPlaneNode ] generated cleanly
            self.assertIn("sh:not [ sh:class k8s:ControlPlaneNode ] ;", tbox_path.read_text(encoding="utf-8"))

            # Compiled proxy-config.json passes full offline validation
            cfg = OntologyProxyConfig.from_file(cfg_out)
            summary = cfg.validate_offline()
            self.assertEqual(
                summary.guarded_tools,
                ["cordon_and_drain_node", "inspect_cluster_nodes", "terminate_k8s_node"],
            )
            parsed_cfg = json.loads(cfg_out.read_text(encoding="utf-8"))
            self.assertEqual(parsed_cfg["upstream"]["command"], "python")
            self.assertEqual(parsed_cfg["upstream"]["args"], ["-V"])


if __name__ == "__main__":
    unittest.main()
