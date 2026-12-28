"""
Focused unit & integration tests for:
- `DualCoreTBoxReasoner` (OWL disjoint/AllDisjointClasses/irreflexive detection, triple & timeout limits)
- Isolated `process` reasoning mode (normal execution + genuine killable hard timeout + respawn)
- `en` vs `zh` counterfactual repair localization
- IRI percent-encoding & dynamic RDF class namespace injection guard
- Audit log sensitive-key redaction, `--redact-args`, and session ID hashing
- Pinned SHA-256 verification and multi-file ontology bundles (`register_tbox_bundle` / `extra_files`)
- Compiler negative validation cases & YAML `retracts`/`ttl_seconds`/`cardinality`/`irreflexive`
"""

from __future__ import annotations

import json
import pathlib
import sys
import tempfile
import unittest
from typing import Any

from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError
from rdflib import Graph, Namespace, RDF, URIRef

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from ontology_over_mcp.compiler import compile_guard_source  # noqa: E402
from ontology_over_mcp.contracts import (  # noqa: E402
    ArgBinding,
    CollectionLiftingRule,
    DeclarativeEffectSpec,
    ToolSemanticContract,
)
from ontology_over_mcp.lifter import DeclarativeJSONLifter  # noqa: E402
from ontology_over_mcp.middleware import sanitize_audit_data  # noqa: E402
from ontology_over_mcp.protocol import (  # noqa: E402
    EXTENSION_ID,
    OntologyIntegrityError,
    OntologyLimitError,
    compute_sha256_digest,
    verify_pinned_digest,
)
from ontology_over_mcp.provider import OntologyProvider  # noqa: E402
from ontology_over_mcp.proxy import OntologyProxyConfig, build_proxy_server  # noqa: E402
from ontology_over_mcp.reasoner import (  # noqa: E402
    CompiledTBoxIndex,
    DualCoreTBoxReasoner,
    split_owl_and_shacl_graphs,
)

EX_IRI = "http://example.org/test-sec#"
EX = Namespace(EX_IRI)


class TestReasonerAndSecurity(unittest.IsolatedAsyncioTestCase):
    def test_split_isolates_nested_shacl_blank_nodes(self) -> None:
        ttl = """
        @prefix ex: <http://example.org/test-sec#> .
        @prefix owl: <http://www.w3.org/2002/07/owl#> .
        @prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
        @prefix sh: <http://www.w3.org/ns/shacl#> .

        ex:A a owl:Class .
        ex:B a owl:Class ; rdfs:subClassOf ex:A .
        ex:Inv a owl:Class .
        ex:target a owl:ObjectProperty .
        ex:rel a owl:ObjectProperty .

        ex:Shape a sh:NodeShape ;
            sh:targetClass ex:Inv ;
            sh:property [
                sh:path ( ex:target ex:rel ) ;
                sh:or ( [ sh:class ex:A ] [ sh:not [ sh:class ex:B ] ] ) ;
            ] .
        """
        owl_g, shacl_g = split_owl_and_shacl_graphs(ttl)
        self.assertIn((EX.B, URIRef("http://www.w3.org/2000/01/rdf-schema#subClassOf"), EX.A), owl_g)
        # Ensure zero SHACL predicates or blank-node list structures leaked into owl_g
        for _, p, o in owl_g:
            self.assertFalse(str(p).startswith("http://www.w3.org/ns/shacl#"))
            self.assertFalse(str(o).startswith("http://www.w3.org/ns/shacl#"))
        self.assertGreater(len(shacl_g), len(owl_g))

    def test_owl_disjoint_all_disjoint_and_irreflexive_detection(self) -> None:
        ttl = """
        @prefix ex: <http://example.org/test-sec#> .
        @prefix owl: <http://www.w3.org/2002/07/owl#> .
        @prefix rdf: <http://www.w3.org/1999/02/22-rdf-syntax-ns#> .
        @prefix sh: <http://www.w3.org/ns/shacl#> .

        ex:RoleA a owl:Class .
        ex:RoleB a owl:Class .
        ex:RoleC a owl:Class .
        [] a owl:AllDisjointClasses ;
           owl:members ( ex:RoleA ex:RoleB ex:RoleC ) .
        ex:dependsOn a owl:ObjectProperty, owl:IrreflexiveProperty .
        ex:CheckInv a owl:Class .
        ex:target a owl:ObjectProperty .
        ex:CheckShape a sh:NodeShape ;
            sh:targetClass ex:CheckInv ;
            sh:property [ sh:path ex:target ; sh:minCount 1 ; ] .
        """
        owl_g, shacl_g = split_owl_and_shacl_graphs(ttl)
        contract = ToolSemanticContract(
            tool_name="check",
            required_ontologies=["ontology://test/sec/tbox.ttl"],
            invocation_class=f"{EX_IRI}CheckInv",
            precondition_shape=f"{EX_IRI}CheckShape",
            arg_bindings={"id": ArgBinding(predicate=f"{EX_IRI}target", node_kind="iri")},
        )
        reasoner = DualCoreTBoxReasoner(execution_mode="inline", locale="en")

        # 1. AllDisjointClasses conflict
        abox = Graph()
        ent = URIRef("urn:mcp:session:entity:N-1")
        abox.add((ent, RDF.type, EX.RoleA))
        abox.add((ent, RDF.type, EX.RoleC))
        report = reasoner.validate_invocation(contract, {"id": "N-1"}, abox, owl_g, shacl_g)
        self.assertFalse(report.conforms)
        self.assertIn("inst:N-1", report.inconsistent_entities)
        msg = reasoner.format_counterfactual_repair("orig", "check", {"id": "N-1"}, report, [], len(abox))
        self.assertIn("Ontology over MCP Gate Blocked", msg)
        self.assertIn("OWL Disjoint/Consistency Conflict", msg)

        # 2. IrreflexiveProperty self-loop conflict
        abox2 = Graph()
        ent2 = URIRef("urn:mcp:session:entity:N-2")
        abox2.add((ent2, EX.dependsOn, ent2))
        report2 = reasoner.validate_invocation(contract, {"id": "N-2"}, abox2, owl_g, shacl_g)
        self.assertFalse(report2.conforms)
        self.assertIn("inst:N-2", report2.inconsistent_entities)

    def test_triple_cap_raises_ontology_limit_error(self) -> None:
        tbox_path = ROOT / "examples/ontologies/manufacturing/equipment/tbox.ttl"
        owl_g, shacl_g = split_owl_and_shacl_graphs(tbox_path.read_text(encoding="utf-8"))
        mfg = "http://example.org/ontology-over-mcp/manufacturing#"
        contract = ToolSemanticContract(
            tool_name="acquire_loto_lock",
            required_ontologies=["ontology://manufacturing/equipment/tbox.ttl"],
            invocation_class=f"{mfg}AcquireLockInvocation",
            precondition_shape=f"{mfg}AcquireLockPreconditionShape",
            arg_bindings={"device_id": ArgBinding(predicate=f"{mfg}targetDevice", node_kind="iri")},
        )
        reasoner = DualCoreTBoxReasoner(max_inferred_triples=5, execution_mode="inline")
        with self.assertRaises(OntologyLimitError):
            reasoner.validate_invocation(contract, {"device_id": "TC-402"}, Graph(), owl_g, shacl_g)

    async def test_process_mode_isolation_and_killable_timeout(self) -> None:
        tbox_path = ROOT / "examples/ontologies/manufacturing/equipment/tbox.ttl"
        owl_g, shacl_g = split_owl_and_shacl_graphs(tbox_path.read_text(encoding="utf-8"))
        mfg = "http://example.org/ontology-over-mcp/manufacturing#"
        contract = ToolSemanticContract(
            tool_name="acquire_loto_lock",
            required_ontologies=["ontology://manufacturing/equipment/tbox.ttl"],
            invocation_class=f"{mfg}AcquireLockInvocation",
            precondition_shape=f"{mfg}AcquireLockPreconditionShape",
            arg_bindings={"device_id": ArgBinding(predicate=f"{mfg}targetDevice", node_kind="iri")},
        )
        # First test normal pass/block inside spawn subprocess
        reasoner = DualCoreTBoxReasoner(max_timeout_ms=5000, execution_mode="process", locale="en")
        try:
            rep_block = await reasoner.validate_invocation_async(
                contract, {"device_id": "TC-402"}, Graph(), owl_g, shacl_g
            )
            self.assertFalse(rep_block.conforms)
            self.assertEqual(len(rep_block.violations), 1)

            abox = Graph()
            abox.add(
                (
                    URIRef("urn:mcp:session:entity:TC-402"),
                    RDF.type,
                    URIRef(f"{mfg}ServoTighteningController"),
                )
            )
            rep_ok = await reasoner.validate_invocation_async(
                contract, {"device_id": "TC-402"}, abox, owl_g, shacl_g
            )
            self.assertTrue(rep_ok.conforms)

            # Now test genuine hard timeout kill with an aggressive 10ms budget on a transitive chain
            chain_ttl = """
            @prefix ex: <http://example.org/test-sec#> .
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
            big_abox = Graph()
            for i in range(45):
                big_abox.add(
                    (
                        URIRef(f"urn:mcp:session:entity:N{i}"),
                        EX.link,
                        URIRef(f"urn:mcp:session:entity:N{i + 1}"),
                    )
                )
            c_contract = ToolSemanticContract(
                tool_name="heavy",
                required_ontologies=["ontology://test/heavy/tbox.ttl"],
                invocation_class=f"{EX_IRI}Inv",
                precondition_shape=f"{EX_IRI}Shape",
                arg_bindings={"id": ArgBinding(predicate=f"{EX_IRI}target", node_kind="iri")},
            )
            reasoner.max_timeout_ms = 10
            with self.assertRaises(OntologyLimitError):
                await reasoner.validate_invocation_async(
                    c_contract, {"id": "N0"}, big_abox, c_owl, c_shacl
                )

            # Worker should transparently respawn and succeed once budget is restored
            reasoner.max_timeout_ms = 5000
            rep_recovered = await reasoner.validate_invocation_async(
                contract, {"device_id": "TC-402"}, abox, owl_g, shacl_g
            )
            self.assertTrue(rep_recovered.conforms)
        finally:
            reasoner.close()

    def test_iri_percent_encoding_and_dynamic_type_injection_guard(self) -> None:
        lifter = DeclarativeJSONLifter(use_rdflib=True)
        # Spaces and angle brackets are percent-encoded safely
        node = lifter.terms.entity("TC 402 <unsafe>")
        self.assertEqual(str(node), "urn:mcp:session:entity:TC%20402%20%3Cunsafe%3E")

        # Empty IDs and malformed full URIs are rejected
        with self.assertRaises(ValueError):
            lifter.terms.entity("   ")
        with self.assertRaises(ValueError):
            lifter.terms.entity("http://evil.example/bad <uri>")

        # External full IRI in dynamic_type_field is blocked by default
        spec_strict = DeclarativeEffectSpec(
            root_id_field="station_id",
            collections=(
                CollectionLiftingRule(
                    collection_field="assets",
                    item_id_field="asset_id",
                    dynamic_type_field="rdf_class",
                    dynamic_type_namespace=EX_IRI,
                ),
            ),
        )
        g = Graph()
        with self.assertRaises(ValueError):
            lifter.lift(
                {
                    "station_id": "WS-1",
                    "assets": [{"asset_id": "TC-1", "rdf_class": "http://evil.example/InjectedClass"}],
                },
                spec_strict,
                g,
            )

        # Explicitly permitting external dynamic types allows valid URIs
        spec_allow = DeclarativeEffectSpec(
            root_id_field="station_id",
            collections=(
                CollectionLiftingRule(
                    collection_field="assets",
                    item_id_field="asset_id",
                    dynamic_type_field="rdf_class",
                    dynamic_type_namespace=EX_IRI,
                    allow_external_dynamic_types=True,
                ),
            ),
        )
        added = lifter.lift(
            {
                "station_id": "WS-1",
                "assets": [{"asset_id": "TC-1", "rdf_class": "http://trusted.example/CustomClass"}],
            },
            spec_allow,
            g,
        )
        self.assertEqual(added, 1)

    async def test_audit_redaction_and_limit_error_audit_event(self) -> None:
        cleaned = sanitize_audit_data(
            {
                "device_id": "TC-402",
                "api_key": "sk-super-secret",
                "nested": {"user_password": "pw", "safe": 1},
            }
        )
        self.assertEqual(cleaned["api_key"], "[REDACTED]")
        self.assertEqual(cleaned["nested"]["user_password"], "[REDACTED]")
        self.assertEqual(cleaned["device_id"], "TC-402")

        with tempfile.TemporaryDirectory() as tmp:
            audit_path = pathlib.Path(tmp) / "audit.jsonl"
            mcp = FastMCP("AuditTest")
            # Tight triple limit triggers OntologyLimitError
            reasoner = DualCoreTBoxReasoner(max_inferred_triples=3, execution_mode="thread", locale="en")
            onto = OntologyProvider(
                mcp,
                origin_id="audit-origin",
                audit_log_path=audit_path,
                reasoner=reasoner,
                audit_include_args=False,
                audit_hash_session_id=True,
            )
            onto.register_tbox_file(
                uri="ontology://manufacturing/equipment/tbox.ttl",
                file_path=ROOT / "examples/ontologies/manufacturing/equipment/tbox.ttl",
                ontology_iri="http://example.org/ontology-over-mcp/manufacturing#",
                description="test",
            )
            mfg = "http://example.org/ontology-over-mcp/manufacturing#"

            @onto.tool(
                ToolSemanticContract(
                    tool_name="guarded",
                    required_ontologies=["ontology://manufacturing/equipment/tbox.ttl"],
                    invocation_class=f"{mfg}AcquireLockInvocation",
                    precondition_shape=f"{mfg}AcquireLockPreconditionShape",
                    arg_bindings={"device_id": ArgBinding(predicate=f"{mfg}targetDevice", node_kind="iri")},
                )
            )
            def guarded(device_id: str, auth_token: str = "tok") -> dict[str, Any]:
                return {"ok": True}

            async with Client(mcp, mode="legacy") as client:
                with self.assertRaisesRegex(ToolError, "reasoning limit exceeded"):
                    await client.call_tool("guarded", {"device_id": "TC-402", "auth_token": "secret-123"})

            lines = [json.loads(x) for x in audit_path.read_text(encoding="utf-8").splitlines()]
            limit_evt = next(e for e in lines if e["event"] == "tool_limit_exceeded")
            self.assertTrue(limit_evt["session_id"].startswith("sha256:"))
            self.assertEqual(limit_evt["args"], {"_redacted_keys": ["auth_token", "device_id"]})

    async def test_multi_file_ontology_bundle_and_pinned_digest(self) -> None:
        core_ttl = """
        @prefix ex: <http://example.org/test-sec#> .
        @prefix owl: <http://www.w3.org/2002/07/owl#> .
        @prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
        ex:Asset a owl:Class .
        ex:SpecialAsset a owl:Class ; rdfs:subClassOf ex:Asset .
        ex:ActInv a owl:Class .
        ex:target a owl:ObjectProperty .
        """
        shapes_ttl = """
        @prefix ex: <http://example.org/test-sec#> .
        @prefix sh: <http://www.w3.org/ns/shacl#> .
        ex:ActShape a sh:NodeShape ;
            sh:targetClass ex:ActInv ;
            sh:property [
                sh:path ex:target ;
                sh:minCount 1 ;
                sh:class ex:Asset ;
                sh:message "Asset required" ;
            ] .
        """
        core_digest = compute_sha256_digest(core_ttl.encode("utf-8"))
        verify_pinned_digest(core_ttl.encode("utf-8"), core_digest, uri="ontology://sec/pkg/tbox.ttl")

        with self.assertRaises(OntologyIntegrityError):
            verify_pinned_digest(b"tampered", core_digest, uri="ontology://sec/pkg/tbox.ttl")
        with self.assertRaises(OntologyIntegrityError):
            verify_pinned_digest(b"x", "md5:1234", uri="ontology://sec/pkg/tbox.ttl")

        with tempfile.TemporaryDirectory() as tmp:
            p = pathlib.Path(tmp)
            (p / "tbox.ttl").write_text(core_ttl, encoding="utf-8")
            (p / "shapes.ttl").write_text(shapes_ttl, encoding="utf-8")
            cfg_dict = {
                "proxy_name": "BundleProxy",
                "origin_id": "bundle-origin",
                "upstream": {"type": "stdio", "command": "python", "args": ["-V"]},
                "ontologies": [
                    {
                        "uri": "ontology://sec/pkg/tbox.ttl",
                        "path": "./tbox.ttl",
                        "sha256": core_digest,
                        "ontology_iri": EX_IRI,
                        "extra_files": [
                            {
                                "uri": "ontology://sec/pkg/shapes.ttl",
                                "path": "./shapes.ttl",
                                "sha256": compute_sha256_digest(shapes_ttl.encode("utf-8")),
                            }
                        ],
                    }
                ],
                "tool_contracts": {
                    "discover": {
                        "requiredOntologies": ["ontology://sec/pkg/tbox.ttl"],
                        "postconditionEffect": {
                            "rootIdField": "id",
                            "rootStaticTypes": [f"{EX_IRI}SpecialAsset"],
                        },
                    },
                    "act": {
                        "requiredOntologies": ["ontology://sec/pkg/tbox.ttl"],
                        "precondition": {
                            "invocationClass": f"{EX_IRI}ActInv",
                            "targetShape": f"{EX_IRI}ActShape",
                            "argBindings": {
                                "id": {"predicate": f"{EX_IRI}target", "nodeKind": "iri"}
                            },
                        },
                    },
                },
            }
            cfg = OntologyProxyConfig.from_dict(cfg_dict, base_dir=p)
            summary = cfg.validate_offline()
            self.assertEqual(len(summary.ontologies_manifest["ontologies"][0]["resources"]), 2)

            # Tamper check in validate_offline
            cfg_bad = json.loads(json.dumps(cfg_dict))
            cfg_bad["ontologies"][0]["sha256"] = "sha256:" + "0" * 64
            with self.assertRaises(OntologyIntegrityError):
                OntologyProxyConfig.from_dict(cfg_bad, base_dir=p).validate_offline()

            # End-to-end runtime check across split tbox.ttl + shapes.ttl
            upstream = FastMCP("BundleUpstream")

            @upstream.tool
            def discover(id: str) -> dict[str, Any]:
                return {"id": id}

            @upstream.tool
            def act(id: str) -> dict[str, Any]:
                return {"acted": id}

            proxy_mcp, _ = build_proxy_server(cfg, upstream_override=upstream)
            async with Client(proxy_mcp, mode="legacy") as client:
                # Experimental capability is advertised automatically
                caps = client.initialize_result.capabilities
                self.assertIn(EXTENSION_ID, caps.experimental or {})

                with self.assertRaisesRegex(ToolError, "Asset required"):
                    await client.call_tool("act", {"id": "A-1"})
                await client.call_tool("discover", {"id": "A-1"})
                res = await client.call_tool("act", {"id": "A-1"})
                self.assertEqual(res.structured_content, {"acted": "A-1"})

    def test_compiler_negative_cases_and_new_directives(self) -> None:
        # Undeclared arg in requires
        bad_arg_yaml = """
        prefix: t
        tools:
          run:
            args: {}
            requires:
              - arg: missing_arg
                min: 1
        """
        with self.assertRaisesRegex(ValueError, "undeclared arg"):
            compile_guard_source(bad_arg_yaml)

        # Undeclared via property
        bad_via_yaml = """
        prefix: t
        tools:
          run:
            args:
              x: entity
            requires:
              - arg: x
                via: unknownProp
                equals: "OK"
        """
        with self.assertRaisesRegex(ValueError, "undeclared property"):
            compile_guard_source(bad_via_yaml)

        # Invalid identifier rejected
        with self.assertRaisesRegex(ValueError, "Invalid"):
            compile_guard_source("prefix: 'bad prefix!'\ntools: {}")

        # Retracts + ttl_seconds + cardinality + irreflexive compile cleanly
        rich_yaml = """
        prefix: ops
        namespace: http://example.org/ops#
        uri: ontology://ops/core/tbox.ttl
        concepts:
          Lock: {}
          Device: {}
        relations:
          locks:
            inverse_of: lockedBy
            irreflexive: true
        attributes:
          state: string
        tools:
          inspect:
            emits:
              root_id: id
              ttl_seconds: 60
              types: [Device]
              attributes:
                state:
                  attribute: state
                  cardinality: replace
          unlock:
            retracts:
              - arg: device_id
                relation: locks
                role: object
        """
        artifacts = compile_guard_source(rich_yaml)
        self.assertIn("owl:IrreflexiveProperty", artifacts.turtle_tbox)
        self.assertEqual(artifacts.tool_contracts["inspect"].postcondition_effect.fact_ttl_seconds, 60.0)
        self.assertEqual(
            artifacts.tool_contracts["inspect"].postcondition_effect.root_rules[0].cardinality,
            "replace",
        )
        unlock_eff = artifacts.tool_contracts["unlock"].postcondition_effect
        self.assertIsNotNone(unlock_eff)
        assert unlock_eff is not None
        self.assertEqual(len(unlock_eff.retractions), 1)
        self.assertEqual(unlock_eff.retractions[0].source, "args")
        self.assertEqual(unlock_eff.retractions[0].role, "object")

    def test_compiled_fast_engine_matches_owlrl_parity(self) -> None:
        ttl = """
        @prefix ex: <http://example.org/test-sec#> .
        @prefix owl: <http://www.w3.org/2002/07/owl#> .
        @prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
        @prefix sh: <http://www.w3.org/ns/shacl#> .

        ex:Asset a owl:Class .
        ex:Machine a owl:Class ; rdfs:subClassOf ex:Asset .
        ex:Robot a owl:Class ; rdfs:subClassOf ex:Machine .
        ex:BotAlias a owl:Class ; owl:equivalentClass ex:Robot .
        ex:Location a owl:Class ; owl:disjointWith ex:Asset .
        ex:Lock a owl:Class .

        ex:connectedTo a owl:ObjectProperty, owl:SymmetricProperty .
        ex:feedsInto a owl:ObjectProperty, owl:TransitiveProperty .
        ex:secures a owl:ObjectProperty ; owl:inverseOf ex:securedBy ; rdfs:domain ex:Lock ; rdfs:range ex:Asset .
        ex:securedBy a owl:ObjectProperty ; rdfs:subPropertyOf ex:guardedBy .
        ex:guardedBy a owl:ObjectProperty .

        ex:Inv a owl:Class .
        ex:target a owl:ObjectProperty .
        ex:Shape a sh:NodeShape ;
            sh:targetClass ex:Inv ;
            sh:property [
                sh:path ex:target ;
                sh:class ex:Asset ;
            ] ;
            sh:property [
                sh:path ( ex:target ex:guardedBy ) ;
                sh:minCount 1 ;
                sh:class ex:Lock ;
            ] ;
            sh:property [
                sh:path ( ex:target ex:feedsInto ) ;
                sh:hasValue <urn:mcp:session:entity:C> ;
            ] ;
            sh:property [
                sh:path ( ex:target ex:connectedTo ) ;
                sh:hasValue <urn:mcp:session:entity:PEER> ;
            ] .
        """
        owl_g, shacl_g = split_owl_and_shacl_graphs(ttl)
        compiled = CompiledTBoxIndex.compile(owl_g)
        self.assertTrue(compiled.can_use_fast_engine)

        contract = ToolSemanticContract(
            tool_name="run_robot",
            required_ontologies=["ontology://test/parity/tbox.ttl"],
            invocation_class=f"{EX_IRI}Inv",
            precondition_shape=f"{EX_IRI}Shape",
            arg_bindings={"id": ArgBinding(predicate=f"{EX_IRI}target", node_kind="iri")},
        )

        abox = Graph()
        a = URIRef("urn:mcp:session:entity:A")
        b = URIRef("urn:mcp:session:entity:B")
        c = URIRef("urn:mcp:session:entity:C")
        peer = URIRef("urn:mcp:session:entity:PEER")
        lk = URIRef("urn:mcp:session:entity:LK1")
        abox.add((a, RDF.type, EX.BotAlias))
        abox.add((lk, EX.secures, a))  # domain -> lk:Lock, inverse -> a securedBy lk -> a guardedBy lk
        abox.add((a, EX.feedsInto, b))
        abox.add((b, EX.feedsInto, c))  # transitive -> a feedsInto c
        abox.add((peer, EX.connectedTo, a))  # symmetric -> a connectedTo peer

        fast_r = DualCoreTBoxReasoner(execution_mode="inline", reasoner_engine="auto")
        owlrl_r = DualCoreTBoxReasoner(execution_mode="inline", reasoner_engine="owlrl")

        rep_fast = fast_r.validate_invocation(contract, {"id": "A"}, abox, owl_g, shacl_g)
        rep_owlrl = owlrl_r.validate_invocation(contract, {"id": "A"}, abox, owl_g, shacl_g)
        self.assertTrue(rep_fast.conforms)
        self.assertEqual(rep_fast.conforms, rep_owlrl.conforms)
        self.assertEqual(rep_fast.inconsistent_entities, rep_owlrl.inconsistent_entities)
        self.assertEqual(rep_fast.violations, rep_owlrl.violations)

        # Disjoint conflict parity check
        abox.add((a, RDF.type, EX.Location))
        rep_fast_bad = fast_r.validate_invocation(contract, {"id": "A"}, abox, owl_g, shacl_g)
        rep_owlrl_bad = owlrl_r.validate_invocation(contract, {"id": "A"}, abox, owl_g, shacl_g)
        self.assertFalse(rep_fast_bad.conforms)
        self.assertEqual(rep_fast_bad.conforms, rep_owlrl_bad.conforms)
        self.assertEqual(rep_fast_bad.inconsistent_entities, rep_owlrl_bad.inconsistent_entities)

    def test_complex_owl_constructs_automatically_fallback_to_owlrl(self) -> None:
        # Uses owl:propertyChainAxiom (outside fast subset) -> must seamlessly fall back to owlrl
        ttl = """
        @prefix ex: <http://example.org/test-sec#> .
        @prefix owl: <http://www.w3.org/2002/07/owl#> .
        @prefix sh: <http://www.w3.org/ns/shacl#> .

        ex:Device a owl:Class .
        ex:Station a owl:Class .
        ex:Zone a owl:Class .
        ex:locatedAt a owl:ObjectProperty .
        ex:inZone a owl:ObjectProperty .
        ex:effectiveZone a owl:ObjectProperty ;
            owl:propertyChainAxiom ( ex:locatedAt ex:inZone ) .
        ex:Inv a owl:Class .
        ex:target a owl:ObjectProperty .
        ex:Shape a sh:NodeShape ;
            sh:targetClass ex:Inv ;
            sh:property [
                sh:path ( ex:target ex:effectiveZone ) ;
                sh:hasValue <urn:mcp:session:entity:Z1> ;
            ] .
        """
        owl_g, shacl_g = split_owl_and_shacl_graphs(ttl)
        compiled = CompiledTBoxIndex.compile(owl_g)
        self.assertFalse(compiled.can_use_fast_engine)

        contract = ToolSemanticContract(
            tool_name="check_zone",
            required_ontologies=["ontology://test/chain/tbox.ttl"],
            invocation_class=f"{EX_IRI}Inv",
            precondition_shape=f"{EX_IRI}Shape",
            arg_bindings={"id": ArgBinding(predicate=f"{EX_IRI}target", node_kind="iri")},
        )
        abox = Graph()
        abox.add((URIRef("urn:mcp:session:entity:D1"), EX.locatedAt, URIRef("urn:mcp:session:entity:S1")))
        abox.add((URIRef("urn:mcp:session:entity:S1"), EX.inZone, URIRef("urn:mcp:session:entity:Z1")))

        reasoner = DualCoreTBoxReasoner(execution_mode="inline", reasoner_engine="auto")
        rep = reasoner.validate_invocation(contract, {"id": "D1"}, abox, owl_g, shacl_g)
        self.assertTrue(rep.conforms)

        # Also test owl:sameAs in ABox triggers automatic fallback even on fast-compatible TBox
        simple_ttl = """
        @prefix ex: <http://example.org/test-sec#> .
        @prefix owl: <http://www.w3.org/2002/07/owl#> .
        @prefix sh: <http://www.w3.org/ns/shacl#> .
        ex:Device a owl:Class .
        ex:Inv a owl:Class .
        ex:target a owl:ObjectProperty .
        ex:Shape a sh:NodeShape ;
            sh:targetClass ex:Inv ;
            sh:property [ sh:path ex:target ; sh:class ex:Device ; ] .
        """
        s_owl, s_shacl = split_owl_and_shacl_graphs(simple_ttl)
        self.assertTrue(CompiledTBoxIndex.compile(s_owl).can_use_fast_engine)
        same_abox = Graph()
        same_abox.add((URIRef("urn:mcp:session:entity:ALIAS"), URIRef("http://www.w3.org/2002/07/owl#sameAs"), URIRef("urn:mcp:session:entity:REAL")))
        same_abox.add((URIRef("urn:mcp:session:entity:REAL"), RDF.type, EX.Device))
        s_contract = ToolSemanticContract(
            tool_name="check_alias",
            required_ontologies=["ontology://test/same/tbox.ttl"],
            invocation_class=f"{EX_IRI}Inv",
            precondition_shape=f"{EX_IRI}Shape",
            arg_bindings={"id": ArgBinding(predicate=f"{EX_IRI}target", node_kind="iri")},
        )
        rep_same = reasoner.validate_invocation(s_contract, {"id": "ALIAS"}, same_abox, s_owl, s_shacl)
        self.assertTrue(rep_same.conforms)


if __name__ == "__main__":
    unittest.main()
