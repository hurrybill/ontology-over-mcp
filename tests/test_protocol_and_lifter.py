"""
Unit tests for `ontology_over_mcp` protocol manifests, SHA-256 verification,
project limits, custom SKILL.md frontmatter parsing, Tool `_meta`
round-trip serialization, and zero-callback declarative JSON-to-RDF lifting.
"""

from __future__ import annotations

import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from ontology_over_mcp.contracts import (  # noqa: E402
    ArgBinding,
    CollectionLiftingRule,
    DeclarativeEffectSpec,
    FieldTripleRule,
    ToolSemanticContract,
    XSD_DECIMAL,
    XSD_STRING,
)
from ontology_over_mcp.lifter import DeclarativeJSONLifter  # noqa: E402
from ontology_over_mcp.protocol import (  # noqa: E402
    MAX_FILES_PER_ONTOLOGY,
    OntologyEntry,
    OntologyIntegrityError,
    OntologyLimitError,
    OntologyMetadata,
    ResourceDigestEntry,
    parse_skill_ontology_imports,
    verify_resource_bytes,
)


class TestProtocolAndManifests(unittest.TestCase):
    def test_manifest_digest_and_tamper_detection(self) -> None:
        uri = "ontology://manufacturing/equipment/tbox.ttl"
        payload = b"@prefix owl: <http://www.w3.org/2002/07/owl#> .\n"
        res = ResourceDigestEntry.from_bytes(uri=uri, raw_bytes=payload)
        self.assertTrue(res.digest.startswith("sha256:"))
        self.assertEqual(res.size, len(payload))

        verify_resource_bytes(payload, res.digest, res.size, uri=uri)

        with self.assertRaises(OntologyIntegrityError):
            verify_resource_bytes(payload + b" ", res.digest, res.size, uri=uri)
        with self.assertRaises(OntologyIntegrityError):
            verify_resource_bytes(
                b"@prefix owl: <http://www.w3.org/2002/07/OWL#> .\n",
                res.digest,
                res.size,
                uri=uri,
            )

    def test_normative_file_count_limit(self) -> None:
        root_uri = "ontology://test/pkg/tbox.ttl"
        files = [
            ResourceDigestEntry.from_bytes(f"ontology://test/pkg/part_{i}.ttl", b"x")
            for i in range(MAX_FILES_PER_ONTOLOGY + 1)
        ]
        files[0] = ResourceDigestEntry.from_bytes(root_uri, b"x")
        entry = OntologyEntry(
            uri=root_uri,
            metadata=OntologyMetadata(
                name="pkg",
                ontology_iri="http://example.org/test#",
                description="Limit test",
            ),
            resources=files,
        )
        with self.assertRaises(OntologyLimitError):
            entry.validate_limits()

    def test_skill_frontmatter_ontology_parsing(self) -> None:
        skill_md = """---
name: controller-maintenance
description: Reset controller firmware safely.
metadata:
  version: "1.0.0"
  io.github.hurrybill/ontology:
    imports:
      - ontology://manufacturing/equipment/tbox.ttl
      - ontology://manufacturing/safety/tbox.ttl
    reasoningProfile: owl2-rl+shacl-core
---
# Steps
"""
        uris = parse_skill_ontology_imports(skill_md)
        self.assertEqual(
            uris,
            [
                "ontology://manufacturing/equipment/tbox.ttl",
                "ontology://manufacturing/safety/tbox.ttl",
            ],
        )

    def test_tool_contract_meta_roundtrip(self) -> None:
        mfg = "http://example.org/ontology-over-mcp/manufacturing#"
        contract = ToolSemanticContract(
            tool_name="reset_controller_firmware",
            required_ontologies=["ontology://manufacturing/equipment/tbox.ttl"],
            invocation_class=f"{mfg}ResetFirmwareInvocation",
            precondition_shape=f"{mfg}ResetFirmwarePreconditionShape",
            arg_bindings={
                "device_id": ArgBinding(predicate=f"{mfg}targetDevice", node_kind="iri"),
                "target_torque_nm": ArgBinding(
                    predicate=f"{mfg}targetTorqueNm",
                    node_kind="literal",
                    datatype=XSD_DECIMAL,
                ),
            },
            postcondition_effect=DeclarativeEffectSpec(
                root_id_field="device_id",
                root_static_types=(f"{mfg}HighVoltageActuator",),
            ),
        )
        meta = contract.to_tool_meta()
        restored = ToolSemanticContract.from_tool_meta("reset_controller_firmware", meta)
        self.assertIsNotNone(restored)
        assert restored is not None
        self.assertEqual(restored.invocation_class, contract.invocation_class)
        self.assertEqual(restored.arg_bindings["target_torque_nm"].datatype, XSD_DECIMAL)
        self.assertIsNotNone(restored.postcondition_effect)

    def test_declarative_json_lifter_nested_collections(self) -> None:
        mfg = "http://example.org/ontology-over-mcp/manufacturing#"
        spec = DeclarativeEffectSpec(
            root_id_field="station_id",
            root_static_types=(f"{mfg}Workstation",),
            collections=(
                CollectionLiftingRule(
                    collection_field="assets",
                    item_id_field="asset_id",
                    dynamic_type_field="rdf_class",
                    dynamic_type_namespace=mfg,
                    link_to_root_predicate=f"{mfg}locatedAtStation",
                    item_rules=(
                        FieldTripleRule(
                            json_field="operating_state",
                            predicate=f"{mfg}operatingState",
                            node_kind="literal",
                            datatype=XSD_STRING,
                        ),
                    ),
                ),
            ),
        )
        payload = {
            "station_id": "WS-10A",
            "assets": [
                {"asset_id": "TC-402", "rdf_class": "ServoTighteningController", "operating_state": "STOPPED"},
                {"asset_id": "TC-403", "rdf_class": "ServoTighteningController", "operating_state": "RUNNING"},
            ],
        }
        sink: set[tuple[object, object, object]] = set()
        lifter = DeclarativeJSONLifter(use_rdflib=False)
        added = lifter.lift(payload, spec, sink)
        self.assertEqual(added, 7)
        self.assertEqual(len(sink), 7)


if __name__ == "__main__":
    unittest.main()
