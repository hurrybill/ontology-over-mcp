"""
Unit and CLI integration tests for `onto-mcp-proxy` (`proxy.py` + `cli.py`):
- Loading `examples/proxy/mes_proxy_config.json` with relative sidecar paths
- Environment variable interpolation (`${VAR}` and `${VAR:-default}`)
- Offline validation detecting undeclared ontology URIs in tools or skills
- End-to-end CLI execution of `onto-mcp-proxy init` and `onto-mcp-proxy validate --json`
"""

from __future__ import annotations

import io
import json
import pathlib
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from ontology_over_mcp.cli import main as cli_main  # noqa: E402
from ontology_over_mcp.proxy import OntologyProxyConfig, expand_env_placeholders  # noqa: E402


class TestTransparentProxyCLI(unittest.TestCase):
    def test_env_placeholder_expansion(self) -> None:
        env = {"API_KEY": "unit-test-value"}
        self.assertEqual(expand_env_placeholders("Bearer ${API_KEY}", env), "Bearer unit-test-value")
        self.assertEqual(expand_env_placeholders("${MISSING:-fallback}", env), "fallback")
        self.assertEqual(expand_env_placeholders("${MISSING}", env), "")

    def test_example_mes_proxy_config_validates_cleanly(self) -> None:
        cfg_path = ROOT / "examples/proxy/mes_proxy_config.json"
        cfg = OntologyProxyConfig.from_file(cfg_path, env_map={"MES_ENV": "staging"})
        self.assertEqual(cfg.upstream.env["MES_ENV"], "staging")
        # Relative `./legacy_third_party_mes_server.py` resolved to absolute path
        self.assertTrue(pathlib.Path(cfg.upstream.args[0]).is_file())

        summary = cfg.validate_offline()
        self.assertEqual(
            summary.guarded_tools,
            ["acquire_loto_lock", "inspect_station_assets", "reset_controller_firmware"],
        )
        self.assertEqual(
            summary.skill_imports["skill://controller-maintenance/SKILL.md"],
            ["ontology://manufacturing/equipment/tbox.ttl"],
        )

    def test_undeclared_ontology_in_tool_contract_rejected(self) -> None:
        cfg_path = ROOT / "examples/proxy/mes_proxy_config.json"
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
        raw["tool_contracts"]["reset_controller_firmware"]["requiredOntologies"] = [
            "ontology://nonexistent/missing/tbox.ttl"
        ]
        cfg = OntologyProxyConfig.from_dict(raw, base_dir=cfg_path.parent)
        with self.assertRaises(ValueError) as ctx:
            cfg.validate_offline()
        self.assertIn("undeclared ontology", str(ctx.exception))

    def test_cli_init_and_validate_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            buf_out = io.StringIO()
            with redirect_stdout(buf_out):
                rc_init = cli_main(["init", "--dir", tmp])
            self.assertEqual(rc_init, 0)

            generated_cfg = pathlib.Path(tmp) / "proxy-config.json"
            generated_tbox = pathlib.Path(tmp) / "ontologies/core/tbox.ttl"
            self.assertTrue(generated_cfg.is_file())
            self.assertTrue(generated_tbox.is_file())

            # Re-running init without --force refuses overwrite on stderr
            err_buf = io.StringIO()
            with redirect_stderr(err_buf):
                rc_dup = cli_main(["init", "--dir", tmp])
            self.assertEqual(rc_dup, 1)

            # Validate the freshly generated scaffold in --json mode
            val_out = io.StringIO()
            with redirect_stdout(val_out):
                rc_val = cli_main(["validate", "--config", str(generated_cfg), "--json"])
            self.assertEqual(rc_val, 0)
            parsed = json.loads(val_out.getvalue())
            self.assertEqual(parsed["status"], "valid")
            self.assertEqual(parsed["guardedTools"], ["inspect_resource", "mutate_resource"])
            self.assertEqual(len(parsed["ontologiesList"]["ontologies"]), 1)


if __name__ == "__main__":
    unittest.main()
