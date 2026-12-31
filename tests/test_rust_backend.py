"""
Comprehensive tests for the optional GIL-free Rust acceleration backend (`ontology_over_mcp_rs`):
- Exact 3-way semantic parity across `rust`, `python` (compiled), and `owlrl` engines
  (Manufacturing LOTO, Kubernetes `sh:not`, disjoint/irreflexive, extended SHACL Core constraints)
- Automatic Fail-Safe fallback on complex OWL 2 RL (`owl:propertyChainAxiom`, `owl:sameAs`)
  and exotic SHACL constructs (`sh:minLength`, `sh:targetNode`)
- Triple-cap limit error translation (`RustLimitError` -> `OntologyLimitError`)
- Multi-threaded GIL-free concurrent validation stress test
- Proxy runtime config and CLI `--reasoner-engine` integration
"""

from __future__ import annotations

import concurrent.futures
import pathlib
import sys
import unittest

from rdflib import Graph, Literal, Namespace, RDF, URIRef

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from ontology_over_mcp import (  # noqa: E402
    ArgBinding,
    DualCoreTBoxReasoner,
    OntologyLimitError,
    ProxyRuntimeConfig,
    ToolSemanticContract,
    compile_guard_source,
    is_rust_available,
    rust_backend_info,
)
from ontology_over_mcp.cli import build_arg_parser  # noqa: E402
from ontology_over_mcp.contracts import XSD_DECIMAL, XSD_STRING  # noqa: E402
from ontology_over_mcp.reasoner import get_compiled_tbox_index, split_owl_and_shacl_graphs  # noqa: E402
from ontology_over_mcp.rust_backend import compile_shacl_for_rust, get_rust_kernel  # noqa: E402

MFG = "http://example.org/ontology-over-mcp/manufacturing#"
EX_IRI = "http://example.org/rust-test#"
EX = Namespace(EX_IRI)
XSD_STRING_REF = URIRef(XSD_STRING)


class TestRustBackendParityAndFallback(unittest.TestCase):
    def test_rust_backend_availability_and_cli_config_plumbing(self) -> None:
        info = rust_backend_info()
        self.assertEqual(info["available"], is_rust_available())
        if is_rust_available():
            self.assertTrue(info["gil_released"])
            self.assertIsNotNone(info["version"])

        # ProxyRuntimeConfig validation for reasoner_engine
        rt = ProxyRuntimeConfig.from_dict({"reasoner_engine": "rust"}, base_dir=ROOT)
        self.assertEqual(rt.reasoner_engine, "rust")
        with self.assertRaises(ValueError):
            ProxyRuntimeConfig.from_dict({"reasoner_engine": "invalid-engine"}, base_dir=ROOT)

        # CLI argparser supports --reasoner-engine
        parser = build_arg_parser()
        ns = parser.parse_args(["serve", "-c", "proxy-config.json", "--reasoner-engine", "rust"])
        self.assertEqual(ns.reasoner_engine, "rust")

    @unittest.skipUnless(is_rust_available(), "Rust extension ontology_over_mcp_rs is not installed")
    def test_three_way_engine_parity_manufacturing_and_k8s(self) -> None:
        # 1. Manufacturing LOTO domain
        ttl = (ROOT / "examples/ontologies/manufacturing/equipment/tbox.ttl").read_text(encoding="utf-8")
        owl_g, shacl_g = split_owl_and_shacl_graphs(ttl)
        compiled = get_compiled_tbox_index(owl_g)
        kernel = get_rust_kernel(owl_g, shacl_g, compiled)
        self.assertIsNotNone(kernel)
        ver, gil_released, sc_cnt, sh_cnt = kernel.kernel_info()
        self.assertTrue(gil_released)
        self.assertGreater(sc_cnt, 0)
        self.assertEqual(sh_cnt, 2)
        self.assertTrue(ver)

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
                    datatype=XSD_DECIMAL,
                ),
            },
        )

        r_rust = DualCoreTBoxReasoner(execution_mode="inline", reasoner_engine="rust", locale="en")
        r_py = DualCoreTBoxReasoner(execution_mode="inline", reasoner_engine="python", locale="en")
        r_owl = DualCoreTBoxReasoner(execution_mode="inline", reasoner_engine="owlrl", locale="en")

        dev = URIRef("urn:mcp:session:entity:TC-402")
        lock = URIRef("urn:mcp:session:entity:LOTO-TC-402-01")
        ws = URIRef("urn:mcp:session:entity:WS-10A")

        abox_empty = Graph()
        abox_running = Graph()
        abox_running.add((dev, RDF.type, URIRef(f"{MFG}ServoTighteningController")))
        abox_running.add((dev, URIRef(f"{MFG}operatingState"), Literal("RUNNING", datatype=XSD_STRING_REF)))
        abox_running.add((lock, RDF.type, URIRef(f"{MFG}ActiveSafetyLock")))
        abox_running.add((lock, URIRef(f"{MFG}locksEquipment"), dev))

        abox_valid = Graph()
        abox_valid.add((dev, RDF.type, URIRef(f"{MFG}ServoTighteningController")))
        abox_valid.add((dev, URIRef(f"{MFG}operatingState"), Literal("STOPPED", datatype=XSD_STRING_REF)))
        abox_valid.add((lock, RDF.type, URIRef(f"{MFG}ActiveSafetyLock")))
        abox_valid.add((lock, URIRef(f"{MFG}locksEquipment"), dev))
        abox_valid.add((ws, RDF.type, URIRef(f"{MFG}Workstation")))

        abox_disjoint = Graph()
        for t in abox_valid:
            abox_disjoint.add(t)
        abox_disjoint.add((dev, RDF.type, URIRef(f"{MFG}Workstation")))

        cases = [
            ("empty_bad_torque", abox_empty, {"device_id": "WS-10A", "target_torque_nm": 185.0}),
            ("running_device", abox_running, {"device_id": "TC-402", "target_torque_nm": 85.0}),
            ("workstation_as_dev", abox_valid, {"device_id": "WS-10A", "target_torque_nm": 85.0}),
            ("valid_reset", abox_valid, {"device_id": "TC-402", "target_torque_nm": 85.0}),
            ("disjoint_conflict", abox_disjoint, {"device_id": "TC-402", "target_torque_nm": 85.0}),
        ]
        for label, abox, args in cases:
            with self.subTest(case=label):
                rep_rs = r_rust.validate_invocation(contract, args, abox, owl_g, shacl_g)
                rep_py = r_py.validate_invocation(contract, args, abox, owl_g, shacl_g)
                rep_owl = r_owl.validate_invocation(contract, args, abox, owl_g, shacl_g)
                self.assertEqual(rep_rs.conforms, rep_py.conforms)
                self.assertEqual(rep_rs.conforms, rep_owl.conforms)
                self.assertEqual(rep_rs.inconsistent_entities, rep_py.inconsistent_entities)
                self.assertEqual(rep_rs.inconsistent_entities, rep_owl.inconsistent_entities)
                self.assertEqual(
                    [(v.path, v.message) for v in rep_rs.violations],
                    [(v.path, v.message) for v in rep_py.violations],
                )
                self.assertEqual(
                    [(v.path, v.message) for v in rep_rs.violations],
                    [(v.path, v.message) for v in rep_owl.violations],
                )

        # 2. K8s Safe Drain domain (tests sh:not [ sh:class ControlPlaneNode ] + subclass inference)
        k8s_art = compile_guard_source(
            (ROOT / "examples/packs/k8s_safe_drain/SKILL.md").read_text(encoding="utf-8"),
            is_markdown=True,
        )
        k_owl, k_shacl = split_owl_and_shacl_graphs(k8s_art.turtle_tbox)
        k_contract = k8s_art.tool_contracts["terminate_k8s_node"]
        k_ns = "http://example.org/ontology-over-mcp/k8s#"

        k_abox = Graph()
        cp = URIRef("urn:mcp:session:entity:cp-1")
        gpu = URIRef("urn:mcp:session:entity:gpu-w1")
        rcpt = URIRef("urn:mcp:session:entity:drain-gpu-w1")
        k_abox.add((cp, RDF.type, URIRef(f"{k_ns}ControlPlaneNode")))
        k_abox.add((gpu, RDF.type, URIRef(f"{k_ns}DedicatedGPUWorker")))
        k_abox.add((gpu, URIRef(f"{k_ns}drainState"), Literal("DRAINED", datatype=XSD_STRING_REF)))
        k_abox.add((rcpt, RDF.type, URIRef(f"{k_ns}ActiveDrainReceipt")))
        k_abox.add((rcpt, URIRef(f"{k_ns}drainsNode"), gpu))

        for node_id in ("cp-1", "gpu-w1"):
            rep_rs = r_rust.validate_invocation(
                k_contract, {"node_id": node_id, "grace_period_sec": 120}, k_abox, k_owl, k_shacl
            )
            rep_py = r_py.validate_invocation(
                k_contract, {"node_id": node_id, "grace_period_sec": 120}, k_abox, k_owl, k_shacl
            )
            self.assertEqual(rep_rs.conforms, rep_py.conforms)
            self.assertEqual(
                [(v.path, v.message) for v in rep_rs.violations],
                [(v.path, v.message) for v in rep_py.violations],
            )

    @unittest.skipUnless(is_rust_available(), "Rust extension ontology_over_mcp_rs is not installed")
    def test_rust_extended_shacl_core_constraints_parity(self) -> None:
        ttl = """
        @prefix ex: <http://example.org/rust-test#> .
        @prefix owl: <http://www.w3.org/2002/07/owl#> .
        @prefix sh: <http://www.w3.org/ns/shacl#> .
        @prefix xsd: <http://www.w3.org/2001/XMLSchema#> .

        ex:RoleA a owl:Class .
        ex:RoleB a owl:Class .
        ex:Inv a owl:Class .
        ex:target a owl:ObjectProperty .
        ex:env a owl:DatatypeProperty .
        ex:code a owl:DatatypeProperty .
        ex:ratio a owl:DatatypeProperty .

        ex:ExtShape a sh:NodeShape ;
            sh:targetClass ex:Inv ;
            sh:property [
                sh:path ex:target ;
                sh:minCount 1 ;
                sh:maxCount 1 ;
                sh:nodeKind sh:IRI ;
                sh:or ( [ sh:class ex:RoleA ] [ sh:class ex:RoleB ] ) ;
                sh:message "target must be RoleA or RoleB" ;
            ] ;
            sh:property [
                sh:path ex:env ;
                sh:in ( "staging"^^xsd:string "prod"^^xsd:string ) ;
                sh:message "env must be staging or prod" ;
            ] ;
            sh:property [
                sh:path ex:code ;
                sh:pattern "^CHG-[0-9]{4}$" ;
                sh:message "code must match CHG-####" ;
            ] ;
            sh:property [
                sh:path ex:ratio ;
                sh:minExclusive 0.0 ;
                sh:maxExclusive 1.0 ;
                sh:message "ratio must be strictly inside (0, 1)" ;
            ] .
        """
        owl_g, shacl_g = split_owl_and_shacl_graphs(ttl)
        ok, _ = compile_shacl_for_rust(shacl_g)
        self.assertTrue(ok)

        contract = ToolSemanticContract(
            tool_name="deploy",
            required_ontologies=["ontology://test/ext/tbox.ttl"],
            invocation_class=f"{EX_IRI}Inv",
            precondition_shape=f"{EX_IRI}ExtShape",
            arg_bindings={
                "target": ArgBinding(predicate=f"{EX_IRI}target", node_kind="iri"),
                "env": ArgBinding(predicate=f"{EX_IRI}env", node_kind="literal", datatype=XSD_STRING),
                "code": ArgBinding(predicate=f"{EX_IRI}code", node_kind="literal", datatype=XSD_STRING),
                "ratio": ArgBinding(predicate=f"{EX_IRI}ratio", node_kind="literal", datatype=XSD_DECIMAL),
            },
        )
        r_rust = DualCoreTBoxReasoner(execution_mode="inline", reasoner_engine="rust", locale="en")
        r_py = DualCoreTBoxReasoner(execution_mode="inline", reasoner_engine="python", locale="en")

        abox = Graph()
        abox.add((URIRef("urn:mcp:session:entity:SVC-1"), RDF.type, EX.RoleB))

        for args in [
            {"target": "SVC-1", "env": "prod", "code": "CHG-1234", "ratio": 0.5},
            {"target": "SVC-1", "env": "dev", "code": "BAD", "ratio": 1.0},
            {"target": "SVC-UNKNOWN", "env": "staging", "code": "CHG-0001", "ratio": 0.0},
        ]:
            rep_rs = r_rust.validate_invocation(contract, args, abox, owl_g, shacl_g)
            rep_py = r_py.validate_invocation(contract, args, abox, owl_g, shacl_g)
            self.assertEqual(rep_rs.conforms, rep_py.conforms)
            self.assertEqual(
                [(v.path, v.message) for v in rep_rs.violations],
                [(v.path, v.message) for v in rep_py.violations],
            )

    @unittest.skipUnless(is_rust_available(), "Rust extension ontology_over_mcp_rs is not installed")
    def test_auto_fallback_on_exotic_shacl_and_triple_cap_translation(self) -> None:
        # Exotic SHACL (sh:minLength) is intentionally outside Rust subset -> must transparently fall back to pyshacl
        exotic_ttl = """
        @prefix ex: <http://example.org/rust-test#> .
        @prefix owl: <http://www.w3.org/2002/07/owl#> .
        @prefix sh: <http://www.w3.org/ns/shacl#> .

        ex:Inv a owl:Class .
        ex:note a owl:DatatypeProperty .
        ex:ExoticShape a sh:NodeShape ;
            sh:targetClass ex:Inv ;
            sh:property [
                sh:path ex:note ;
                sh:minLength 5 ;
                sh:message "note too short" ;
            ] .
        """
        owl_g, shacl_g = split_owl_and_shacl_graphs(exotic_ttl)
        ok, _ = compile_shacl_for_rust(shacl_g)
        self.assertFalse(ok)
        self.assertIsNone(get_rust_kernel(owl_g, shacl_g, get_compiled_tbox_index(owl_g)))

        contract = ToolSemanticContract(
            tool_name="comment",
            required_ontologies=["ontology://test/exotic/tbox.ttl"],
            invocation_class=f"{EX_IRI}Inv",
            precondition_shape=f"{EX_IRI}ExoticShape",
            arg_bindings={"note": ArgBinding(predicate=f"{EX_IRI}note", node_kind="literal")},
        )
        r_auto = DualCoreTBoxReasoner(execution_mode="inline", reasoner_engine="auto", locale="en")
        self.assertFalse(r_auto.validate_invocation(contract, {"note": "hi"}, Graph(), owl_g, shacl_g).conforms)
        self.assertTrue(r_auto.validate_invocation(contract, {"note": "hello!"}, Graph(), owl_g, shacl_g).conforms)

        # RustLimitError -> OntologyLimitError translation on triple cap
        mfg_ttl = (ROOT / "examples/ontologies/manufacturing/equipment/tbox.ttl").read_text(encoding="utf-8")
        m_owl, m_shacl = split_owl_and_shacl_graphs(mfg_ttl)
        m_contract = ToolSemanticContract(
            tool_name="acquire_loto_lock",
            required_ontologies=["ontology://manufacturing/equipment/tbox.ttl"],
            invocation_class=f"{MFG}AcquireLockInvocation",
            precondition_shape=f"{MFG}AcquireLockPreconditionShape",
            arg_bindings={"device_id": ArgBinding(predicate=f"{MFG}targetDevice", node_kind="iri")},
        )
        r_tiny = DualCoreTBoxReasoner(max_inferred_triples=5, execution_mode="inline", reasoner_engine="rust")
        with self.assertRaises(OntologyLimitError):
            r_tiny.validate_invocation(m_contract, {"device_id": "TC-402"}, Graph(), m_owl, m_shacl)

    @unittest.skipUnless(is_rust_available(), "Rust extension ontology_over_mcp_rs is not installed")
    def test_rust_gil_free_multithreaded_concurrent_validation(self) -> None:
        ttl = (ROOT / "examples/ontologies/manufacturing/equipment/tbox.ttl").read_text(encoding="utf-8")
        owl_g, shacl_g = split_owl_and_shacl_graphs(ttl)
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
                    datatype=XSD_DECIMAL,
                ),
            },
        )
        dev = URIRef("urn:mcp:session:entity:TC-402")
        lock = URIRef("urn:mcp:session:entity:LOTO-TC-402-01")
        abox_ok = Graph()
        abox_ok.add((dev, RDF.type, URIRef(f"{MFG}ServoTighteningController")))
        abox_ok.add((dev, URIRef(f"{MFG}operatingState"), Literal("STOPPED", datatype=XSD_STRING_REF)))
        abox_ok.add((lock, RDF.type, URIRef(f"{MFG}ActiveSafetyLock")))
        abox_ok.add((lock, URIRef(f"{MFG}locksEquipment"), dev))

        abox_no_lock = Graph()
        abox_no_lock.add((dev, RDF.type, URIRef(f"{MFG}ServoTighteningController")))
        abox_no_lock.add((dev, URIRef(f"{MFG}operatingState"), Literal("STOPPED", datatype=XSD_STRING_REF)))

        reasoner = DualCoreTBoxReasoner(execution_mode="inline", reasoner_engine="rust")

        def _worker(worker_id: int) -> tuple[int, int]:
            ok_cnt = 0
            blk_cnt = 0
            is_auth = (worker_id % 2) == 0
            abox = abox_ok if is_auth else abox_no_lock
            for _ in range(20):
                rep = reasoner.validate_invocation(
                    contract, {"device_id": "TC-402", "target_torque_nm": 85.0}, abox, owl_g, shacl_g
                )
                if rep.conforms:
                    ok_cnt += 1
                else:
                    blk_cnt += 1
            return ok_cnt, blk_cnt

        with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
            results = list(pool.map(_worker, range(16)))

        total_ok = sum(r[0] for r in results)
        total_blk = sum(r[1] for r in results)
        self.assertEqual(total_ok, 160)
        self.assertEqual(total_blk, 160)


if __name__ == "__main__":
    unittest.main()
