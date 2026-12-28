"""
Comprehensive unit and integration tests for:
- Core Extension SPI (`OntologyExtension`, `ExtensionRegistry`, `provider.use(...)`)
- Three-tier epistemic trust & `KGSessionLedger` isolation
- All 5 connectors (`RDFFileKGConnector`, `PropertyGraphKGConnector`, `SPARQLKGConnector`,
  `StructuredSQLiteMapper`, `Neo4jBoltKGConnector`)
- `OntologyQueryPlanner` (`onto_describe_schema`, `onto_query_instances`,
  `onto_explain_entity`, `onto_plan_goal`)
- Anti-poisoning guarantees & stateless SQLite restart continuity
- Declarative `proxy-config.json` `"extensions": {"kg": ...}` mounting & offline validation
"""

from __future__ import annotations

import asyncio
import json
import pathlib
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError
from rdflib import Graph, Literal, URIRef

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "examples") not in sys.path:
    sys.path.insert(0, str(ROOT / "examples"))
if str(ROOT / "examples" / "proxy") not in sys.path:
    sys.path.insert(0, str(ROOT / "examples" / "proxy"))

from benchmarks.eval_kg_goal_reliability import run_kg_evaluation  # noqa: E402
from legacy_third_party_mes_server import legacy_mcp  # noqa: E402
from manufacturing_self_healing_demo import MFG, SKILL_URI, TBOX_URI, create_demo_server  # noqa: E402
from ontology_over_mcp import (  # noqa: E402
    WORKFLOW_ID_META_KEY,
    ExtensionRegistry,
    FieldTripleRule,
    OntologyExtension,
    OntologyProvider,
    OntologyProxyConfig,
    SQLiteWorkflowStore,
    build_proxy_server,
)
from ontology_over_mcp.contracts import XSD_STRING  # noqa: E402
from ontology_over_mcp.extensions.kg import (  # noqa: E402
    KG_EXTENSION_ID,
    TRUST_CURATED_KG,
    TRUST_EXTRACTED_KG,
    TRUST_LIVE_AUTHORITATIVE,
    FactProvenance,
    KGAlignmentSpec,
    KGSessionLedger,
    KnowledgeGraphExtension,
    Neo4jBoltKGConnector,
    PropertyGraphKGConnector,
    ProvenancedTriple,
    RDFFileKGConnector,
    SPARQLKGConnector,
    StructuredSQLiteMapper,
)
from ontology_over_mcp.lifter import DEFAULT_ENTITY_PREFIX, RDF_TYPE_IRI  # noqa: E402

KG_DIR = ROOT / "examples" / "kg"


def _make_sample_kg_extension() -> KnowledgeGraphExtension:
    cmdb = RDFFileKGConnector(
        source_id="cmdb:plant-assets",
        path=KG_DIR / "manufacturing_curated_cmdb.ttl",
        trust_tier=TRUST_CURATED_KG,
        allowed_gate_predicates=(RDF_TYPE_IRI, f"{MFG}locatedAtStation"),
    )
    llm_kg = PropertyGraphKGConnector(
        source_id="graphrag:maintenance-manuals",
        path=KG_DIR / "manufacturing_llm_extracted_kg.json",
        trust_tier=TRUST_EXTRACTED_KG,
        alignment=KGAlignmentSpec(
            default_namespace=MFG,
            class_map={
                "Controller": "ServoTighteningController",
                "SafetyLock": "ActiveSafetyLock",
                "MaintenanceDocument": "MaintenanceDocument",
            },
            relation_map={
                "LOCKS_EQUIPMENT": "locksEquipment",
                "RELATED_DOCUMENT": "relatedDocument",
            },
            property_map={
                "maintenance_note": ("maintenanceNote", XSD_STRING),
                "known_failure_mode": ("knownFailureMode", XSD_STRING),
                "operating_state": ("operatingState", XSD_STRING),
            },
            entity_aliases={"TC402": "TC-402", "TC403": "TC-403"},
            canonical_patterns=((r"^TC(\d+)$", r"TC-\1"),),
        ),
    )
    return KnowledgeGraphExtension(connectors=[cmdb, llm_kg])


class _DummyCustomExtension(OntologyExtension):
    name = "dummy_test_ext"
    extension_id = "io.example/dummy-test-ext"

    def __init__(self, marker: str = "ok") -> None:
        self.marker = marker
        self.attached_provider: Any = None

    def capabilities(self) -> dict[str, Any]:
        return {"marker": self.marker}

    def on_attach(self, provider: Any) -> None:
        self.attached_provider = provider


class TestExtensionSPIAndTrustLedger(unittest.TestCase):
    def test_extension_spi_attach_capabilities_and_duplicate_guard(self) -> None:
        mcp, onto = create_demo_server()
        ext = _DummyCustomExtension(marker="alpha")
        self.assertIs(onto.use(ext), onto)
        self.assertIs(ext.attached_provider, onto)
        self.assertEqual(onto.list_extensions(), ["dummy_test_ext"])
        self.assertIs(onto.get_extension("dummy_test_ext"), ext)
        self.assertIn("io.example/dummy-test-ext", mcp.experimental_capabilities)
        self.assertEqual(mcp.experimental_capabilities["io.example/dummy-test-ext"]["marker"], "alpha")

        with self.assertRaises(ValueError):
            onto.use(_DummyCustomExtension(marker="dup"))

    def test_extension_registry_resolution_and_pyproject_entrypoint(self) -> None:
        resolved = ExtensionRegistry.resolve("kg")
        self.assertIs(resolved, KnowledgeGraphExtension)
        self.assertIn("kg", ExtensionRegistry.list_available())

        by_path = ExtensionRegistry.resolve("ontology_over_mcp.extensions.kg:KnowledgeGraphExtension")
        self.assertIs(by_path, KnowledgeGraphExtension)

        ExtensionRegistry.register("dummy_reg", _DummyCustomExtension)
        try:
            self.assertIs(ExtensionRegistry.resolve("dummy_reg"), _DummyCustomExtension)
        finally:
            ExtensionRegistry.unregister("dummy_reg")

        pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
        self.assertIn('[project.entry-points."ontology_over_mcp.extensions"]', pyproject)
        self.assertIn('kg = "ontology_over_mcp.extensions.kg:KnowledgeGraphExtension"', pyproject)

    def test_unmounted_core_has_zero_kg_footprint(self) -> None:
        mcp, onto = create_demo_server()

        async def _check() -> None:
            async with Client(mcp, mode="legacy") as client:
                tools = [t.name for t in await client.list_tools()]
                self.assertEqual(onto.list_extensions(), [])
                self.assertEqual([t for t in tools if t.startswith("onto_")], [])
                caps = (
                    client.initialize_result.capabilities.experimental
                    if client.initialize_result and client.initialize_result.capabilities
                    else {}
                ) or {}
                self.assertNotIn(KG_EXTENSION_ID, caps)

        asyncio.run(_check())

    def test_ledger_three_tier_routing_provenance_isolation_and_roundtrip(self) -> None:
        ledger = KGSessionLedger()
        live_abox = Graph()
        live_exp: dict[tuple[str, str, str], float] = {}
        now = time.time()

        subj = URIRef(f"{DEFAULT_ENTITY_PREFIX}TC-402")
        p_type = URIRef(RDF_TYPE_IRI)
        p_state = URIRef(f"{MFG}operatingState")
        p_loc = URIRef(f"{MFG}locatedAtStation")

        # 1. Live authoritative fact
        live_item = ProvenancedTriple(
            subj,
            p_loc,
            URIRef(f"{DEFAULT_ENTITY_PREFIX}WS-10A"),
            FactProvenance("mes:live", TRUST_LIVE_AUTHORITATIVE, observed_at=now, expires_at=now + 60.0),
        )
        # 2. Curated KG: rdf:type (whitelisted) + operatingState (NOT whitelisted)
        curated_type = ProvenancedTriple(
            subj,
            p_type,
            URIRef(f"{MFG}ServoTighteningController"),
            FactProvenance("cmdb:1", TRUST_CURATED_KG, observed_at=now, expires_at=now + 300.0),
        )
        curated_state = ProvenancedTriple(
            subj,
            p_state,
            Literal("STOPPED"),
            FactProvenance("cmdb:1", TRUST_CURATED_KG, observed_at=now, expires_at=now + 300.0),
        )
        # 3. Extracted KG: identical triple (TC-402, operatingState, "STOPPED") with shorter expiry
        advisory_state = ProvenancedTriple(
            subj,
            p_state,
            Literal("STOPPED"),
            FactProvenance(
                "llm:doc",
                TRUST_EXTRACTED_KG,
                observed_at=now,
                confidence=0.72,
                evidence="manual.md#1",
                expires_at=now + 10.0,
            ),
        )

        counts = ledger.ingest_triples(
            [live_item, curated_type, curated_state, advisory_state],
            allowed_gate_predicates=frozenset({RDF_TYPE_IRI}),
            live_abox=live_abox,
            live_fact_expiries=live_exp,
        )
        self.assertEqual(counts, {"live_authoritative": 1, "curated_kg": 2, "extracted_kg": 1})
        self.assertEqual(len(live_abox), 1)
        self.assertEqual(len(ledger.curated_graph), 2)
        self.assertEqual(len(ledger.advisory_graph), 1)

        # Only whitelisted rdf:type triple is gate-eligible
        gate_triples = ledger.gate_eligible_triples()
        self.assertEqual(len(gate_triples), 1)
        self.assertEqual(gate_triples[0][1], p_type)

        # State dict roundtrip preserves isolated advisory_provenance
        restored = KGSessionLedger.from_state_dict(ledger.to_state_dict())
        self.assertEqual(len(restored.curated_graph), 2)
        self.assertEqual(len(restored.advisory_graph), 1)
        self.assertEqual(len(restored.gate_eligible_triples()), 1)

        # Expiring advisory triple must NOT delete the identical triple in curated_graph
        removed = restored.prune_expired(now=now + 20.0)
        self.assertEqual(removed, 1)
        self.assertEqual(len(restored.advisory_graph), 0)
        self.assertEqual(len(restored.curated_graph), 2)

    def test_extracted_kg_connector_always_strips_gate_predicates(self) -> None:
        conn = RDFFileKGConnector(
            source_id="untrusted:rdf",
            path=KG_DIR / "manufacturing_curated_cmdb.ttl",
            trust_tier=TRUST_EXTRACTED_KG,
            allowed_gate_predicates=(RDF_TYPE_IRI, f"{MFG}operatingState"),
        )
        self.assertEqual(conn.allowed_gate_predicates, frozenset())


class TestKGConnectors(unittest.TestCase):
    def test_rdf_file_connector_khop_and_truncation(self) -> None:
        conn = RDFFileKGConnector(
            source_id="cmdb:test",
            path=KG_DIR / "manufacturing_curated_cmdb.ttl",
            trust_tier=TRUST_CURATED_KG,
        )
        res_full = asyncio.run(conn.fetch_subgraph(entity_ids=["TC-402"], max_hops=1))
        self.assertFalse(res_full.truncated)
        self.assertGreaterEqual(len(res_full.triples), 4)

        res_trunc = asyncio.run(conn.fetch_subgraph(entity_ids=["TC-402"], max_hops=1, limit=2))
        self.assertTrue(res_trunc.truncated)
        self.assertEqual(len(res_trunc.triples), 2)

    def test_property_graph_connector_aliases_regex_and_nested_provenance(self) -> None:
        conn = PropertyGraphKGConnector(
            source_id="graphrag:test",
            path=KG_DIR / "manufacturing_llm_extracted_kg.json",
            trust_tier=TRUST_EXTRACTED_KG,
            alignment=KGAlignmentSpec(
                default_namespace=MFG,
                class_map={"Controller": "ServoTighteningController", "SafetyLock": "ActiveSafetyLock"},
                relation_map={"LOCKS_EQUIPMENT": "locksEquipment"},
                property_map={"maintenance_note": ("maintenanceNote", XSD_STRING)},
                canonical_patterns=((r"^TC(\d+)$", r"TC-\1"),),
            ),
        )
        res = asyncio.run(conn.fetch_subgraph(entity_ids=["TC402"], max_hops=1))
        preds = {str(t.predicate) for t in res.triples}
        self.assertIn(f"{MFG}maintenanceNote", preds)
        self.assertIn(f"{MFG}locksEquipment", preds)
        note_triple = next(
            t
            for t in res.triples
            if str(t.predicate) == f"{MFG}maintenanceNote"
            and str(t.subject) == f"{DEFAULT_ENTITY_PREFIX}TC-402"
        )
        self.assertAlmostEqual(note_triple.provenance.confidence, 0.88, places=2)
        self.assertEqual(note_triple.provenance.evidence, "maintenance_manual_v3.md#section-4.2")

    def test_sparql_connector_local_http_endpoint_and_iri_injection_guard(self) -> None:
        captured_queries: list[str] = []

        class _MockSparqlHandler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length).decode("utf-8")
                captured_queries.append(body)
                payload = {
                    "head": {"vars": ["s", "p", "o"]},
                    "results": {
                        "bindings": [
                            {
                                "s": {"type": "uri", "value": f"{DEFAULT_ENTITY_PREFIX}TC-402"},
                                "p": {"type": "uri", "value": RDF_TYPE_IRI},
                                "o": {"type": "uri", "value": f"{MFG}ServoTighteningController"},
                            },
                            {
                                "s": {"type": "uri", "value": f"{DEFAULT_ENTITY_PREFIX}TC-402"},
                                "p": {"type": "uri", "value": f"{MFG}vendorModel"},
                                "o": {"type": "literal", "value": "Bosch-Nexo-2023", "datatype": XSD_STRING},
                            },
                        ]
                    },
                }
                raw = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/sparql-results+json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, format: str, *args: Any) -> None:
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), _MockSparqlHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            conn = SPARQLKGConnector(
                source_id="sparql:mock-fuseki",
                endpoint_url=f"http://127.0.0.1:{port}/sparql",
                trust_tier=TRUST_CURATED_KG,
                timeout_seconds=2.0,
            )
            res = asyncio.run(conn.fetch_subgraph(entity_ids=["TC-402"], max_hops=1, limit=50))
            self.assertEqual(len(res.triples), 2)
            self.assertEqual(len(captured_queries), 1)
            decoded_q = urllib.parse.parse_qs(captured_queries[0])["query"][0]
            self.assertIn("VALUES ?s", decoded_q)
            self.assertIn("LIMIT 50", decoded_q)

            # Unsafe IRI injection attempt in class_iris must be rejected
            with self.assertRaises(ValueError):
                asyncio.run(conn.fetch_subgraph(class_iris=["http://evil.example/> ; DROP ALL"]))
        finally:
            server.shutdown()
            server.server_close()

    def test_structured_sqlite_mapper_and_sql_injection_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = pathlib.Path(tmpdir) / "assets.sqlite"
            with sqlite3.connect(db_path) as con:
                con.execute(
                    "CREATE TABLE plant_assets (asset_id TEXT PRIMARY KEY, rdf_class TEXT, operating_state TEXT, station_id TEXT)"
                )
                con.execute(
                    "INSERT INTO plant_assets VALUES ('TC-402', 'ServoTighteningController', 'STOPPED', 'WS-10A')"
                )
                con.execute(
                    "INSERT INTO plant_assets VALUES ('TC-403', 'ServoTighteningController', 'RUNNING', 'WS-10A')"
                )
                con.commit()

            mapper = StructuredSQLiteMapper(
                source_id="sqlite:mes-assets",
                db_path=db_path,
                table_name="plant_assets",
                id_column="asset_id",
                dynamic_type_column="rdf_class",
                dynamic_type_namespace=MFG,
                column_rules=(
                    FieldTripleRule("operating_state", f"{MFG}operatingState", "literal", XSD_STRING),
                    FieldTripleRule("station_id", f"{MFG}locatedAtStation", "iri"),
                ),
                trust_tier=TRUST_LIVE_AUTHORITATIVE,
            )
            res = asyncio.run(mapper.fetch_subgraph(entity_ids=["TC-402"]))
            self.assertEqual(len(res.triples), 3)
            self.assertTrue(all(t.provenance.trust_tier == TRUST_LIVE_AUTHORITATIVE for t in res.triples))
            preds = {str(t.predicate) for t in res.triples}
            self.assertEqual(preds, {RDF_TYPE_IRI, f"{MFG}operatingState", f"{MFG}locatedAtStation"})

            # SQL identifier injection guard
            with self.assertRaises(ValueError):
                StructuredSQLiteMapper(
                    source_id="sqlite:bad",
                    db_path=db_path,
                    table_name="plant_assets; DROP TABLE plant_assets",
                    id_column="asset_id",
                )

    def test_neo4j_bolt_connector_with_mock_driver(self) -> None:
        captured: dict[str, Any] = {}

        class _MockSession:
            def __enter__(self) -> _MockSession:
                return self

            def __exit__(self, *args: Any) -> None:
                return None

            def run(self, cypher: str, **kwargs: Any) -> list[dict[str, Any]]:
                captured["cypher"] = cypher
                captured["kwargs"] = kwargs
                return [
                    {
                        "src_id": "TC402",
                        "src_labels": ["Controller"],
                        "src_props": {
                            "maintenance_note": "Discharge 5m before flash",
                            "confidence": 0.91,
                            "evidence": "neo4j:manual-402",
                        },
                        "rel_type": "RELATED_DOCUMENT",
                        "rel_props": {"confidence": 0.95, "evidence": "neo4j:edge-1"},
                        "dst_id": "DOC-SOP-402",
                    }
                ]

        class _MockDriver:
            def session(self, database: str = "neo4j") -> _MockSession:
                captured["database"] = database
                return _MockSession()

        conn = Neo4jBoltKGConnector(
            source_id="neo4j:plant-kg",
            driver=_MockDriver(),
            database="maintenance",
            trust_tier=TRUST_EXTRACTED_KG,
            alignment=KGAlignmentSpec(
                default_namespace=MFG,
                class_map={"Controller": "ServoTighteningController"},
                relation_map={"RELATED_DOCUMENT": "relatedDocument"},
                property_map={"maintenance_note": ("maintenanceNote", XSD_STRING)},
                entity_aliases={"TC402": "TC-402"},
            ),
        )
        res = asyncio.run(conn.fetch_subgraph(entity_ids=["TC402"]))
        self.assertEqual(captured["database"], "maintenance")
        self.assertEqual(captured["kwargs"]["ids"], ["TC-402"])
        preds = {str(t.predicate) for t in res.triples}
        self.assertIn(RDF_TYPE_IRI, preds)
        self.assertIn(f"{MFG}maintenanceNote", preds)
        self.assertIn(f"{MFG}relatedDocument", preds)


class TestKGPlannerAntiPoisoningAndPersistence(unittest.TestCase):
    def test_agent_tools_schema_query_explain_and_plan_goal_e2e(self) -> None:
        mcp, onto = create_demo_server()
        onto.use(_make_sample_kg_extension())

        async def _run() -> None:
            async with Client(mcp, mode="legacy") as client:
                await client.read_resource(SKILL_URI)

                schema = onto.middleware.extract_tool_json(
                    await client.call_tool("onto_describe_schema", {"concept": "ServoTighteningController"})
                )
                self.assertIn("mfg:ServoTighteningController", schema["classes"])
                self.assertIn("mfg:HighVoltageActuator", schema["classes"]["mfg:ServoTighteningController"]["sub_class_of"])

                queried = onto.middleware.extract_tool_json(
                    await client.call_tool(
                        "onto_query_instances",
                        {"class_name": "HighVoltageActuator", "filters": {"locatedAtStation": "WS-10A"}},
                    )
                )
                self.assertEqual({i["entity_id"] for i in queried["instances"]}, {"TC-402", "TC-403"})

                dossier = onto.middleware.extract_tool_json(
                    await client.call_tool("onto_explain_entity", {"entity_id": "TC402"})
                )
                self.assertEqual(dossier["canonical_id"], "TC-402")
                self.assertIn("mfg:HighVoltageActuator", dossier["inferred_types"])
                self.assertTrue(all(not f["gate_eligible"] for f in dossier["extracted_kg_advisories"]))

                plan = onto.middleware.extract_tool_json(
                    await client.call_tool(
                        "onto_plan_goal",
                        {
                            "target_tool": "reset_controller_firmware",
                            "arguments": {"device_id": "TC-402", "target_torque_nm": 185.0},
                        },
                    )
                )
                self.assertFalse(plan["ready_to_execute"])
                self.assertEqual(
                    [s["tool"] for s in plan["recommended_steps"]],
                    ["inspect_station_assets", "acquire_loto_lock"],
                )
                self.assertEqual(len(plan["argument_adjustments"]), 1)
                self.assertGreaterEqual(len(plan["advisory_warnings"]), 1)
                self.assertGreaterEqual(len(plan["untrusted_kg_claims_ignored_by_gate"]), 2)
                self.assertTrue(
                    all(
                        c["source_id"] == "graphrag:maintenance-manuals"
                        for c in plan["untrusted_kg_claims_ignored_by_gate"]
                    )
                )

                # Anti-poisoning: direct call must still be blocked
                with self.assertRaises(ToolError):
                    await client.call_tool(
                        "reset_controller_firmware", {"device_id": "TC-402", "target_torque_nm": 85.0}
                    )

                # Follow plan and verify ready_to_execute transitions to True
                await client.call_tool("inspect_station_assets", {"station_id": "WS-10A"})
                await client.call_tool("acquire_loto_lock", {"device_id": "TC-402", "operator_id": "OP-07"})

                ready = onto.middleware.extract_tool_json(
                    await client.call_tool(
                        "onto_plan_goal",
                        {
                            "target_tool": "reset_controller_firmware",
                            "arguments": {"device_id": "TC-402", "target_torque_nm": 85.0},
                        },
                    )
                )
                self.assertTrue(ready["ready_to_execute"])
                res = onto.middleware.extract_tool_json(
                    await client.call_tool(
                        "reset_controller_firmware", {"device_id": "TC-402", "target_torque_nm": 85.0}
                    )
                )
                self.assertEqual(res["firmware_status"], "FLASH_COMPLETED")

        asyncio.run(_run())

    def test_stateless_sqlite_persists_kg_extension_state_across_restart(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = pathlib.Path(tmpdir) / "kg_workflow.sqlite"
            wf_meta = {WORKFLOW_ID_META_KEY: "wf-kg-restart-01"}

            def _make_stateless_server() -> tuple[FastMCP, OntologyProvider]:
                mcp = FastMCP("Stateless-KG-Server")
                store = SQLiteWorkflowStore(db_path=db_path)
                onto = OntologyProvider(mcp, origin_id="stateless-kg-mes", store=store)
                # Copy tool registrations from create_demo_server pattern by reusing tbox + contracts
                _, ref_onto = create_demo_server()
                onto.register_tbox_file(
                    uri=TBOX_URI,
                    file_path=ROOT / "examples/ontologies/manufacturing/equipment/tbox.ttl",
                    ontology_iri=MFG,
                    description="MES TBox",
                )

                @onto.tool(contract=ref_onto.contracts["inspect_station_assets"])
                def inspect_station_assets(station_id: str) -> dict[str, Any]:
                    return {
                        "station_id": station_id,
                        "assets": [
                            {
                                "asset_id": "TC-402",
                                "rdf_class": "ServoTighteningController",
                                "operating_state": "STOPPED",
                            }
                        ],
                    }

                @onto.tool(contract=ref_onto.contracts["acquire_loto_lock"])
                def acquire_loto_lock(device_id: str, operator_id: str) -> dict[str, Any]:
                    return {
                        "lock_id": f"LOTO-{device_id}-01",
                        "locked_device_id": device_id,
                        "operator_id": operator_id,
                        "status": "ACTIVE",
                    }

                @onto.tool(contract=ref_onto.contracts["reset_controller_firmware"])
                def reset_controller_firmware(device_id: str, target_torque_nm: float) -> dict[str, Any]:
                    return {
                        "device_id": device_id,
                        "applied_torque_nm": target_torque_nm,
                        "firmware_status": "FLASH_COMPLETED",
                    }

                onto.use(_make_sample_kg_extension())
                return mcp, onto

            async def _run() -> None:
                # Server instance #1: explain entity (populates KG ledger) + inspect + acquire lock
                mcp1, onto1 = _make_stateless_server()
                async with Client(mcp1) as c1:
                    d1 = onto1.middleware.extract_tool_json(
                        await c1.call_tool("onto_explain_entity", {"entity_id": "TC402"}, meta=wf_meta)
                    )
                    self.assertEqual(d1["canonical_id"], "TC-402")
                    await c1.call_tool("inspect_station_assets", {"station_id": "WS-10A"}, meta=wf_meta)
                    await c1.call_tool(
                        "acquire_loto_lock", {"device_id": "TC-402", "operator_id": "OP-07"}, meta=wf_meta
                    )

                # Server instance #2 (cold restart on same SQLite DB):
                # KG ledger with `include_kg=False` still has persisted curated & advisory facts,
                # and reset succeeds immediately!
                mcp2, onto2 = _make_stateless_server()
                async with Client(mcp2) as c2:
                    d2 = onto2.middleware.extract_tool_json(
                        await c2.call_tool(
                            "onto_explain_entity",
                            {"entity_id": "TC402", "include_kg": False},
                            meta=wf_meta,
                        )
                    )
                    self.assertGreater(len(d2["curated_kg"]), 0)
                    self.assertGreater(len(d2["extracted_kg_advisories"]), 0)
                    self.assertGreater(len(d2["live_authoritative"]), 0)

                    ok = onto2.middleware.extract_tool_json(
                        await c2.call_tool(
                            "reset_controller_firmware",
                            {"device_id": "TC-402", "target_torque_nm": 85.0},
                            meta=wf_meta,
                        )
                    )
                    self.assertEqual(ok["firmware_status"], "FLASH_COMPLETED")

            asyncio.run(_run())

    def test_declarative_proxy_config_with_kg_extension(self) -> None:
        cfg = OntologyProxyConfig.from_file(KG_DIR / "mes_kg_proxy_config.json")
        summary = cfg.validate_offline()
        self.assertIn("kg", summary.extensions)
        self.assertEqual(
            summary.extensions["kg"]["connectors"],
            ["cmdb:plant-assets", "graphrag:maintenance-manuals"],
        )

        proxy_mcp, provider = build_proxy_server(cfg, upstream_override=legacy_mcp)
        self.assertEqual(provider.list_extensions(), ["kg"])

        async def _run() -> None:
            async with Client(proxy_mcp, mode="legacy") as client:
                tools = {t.name for t in await client.list_tools()}
                self.assertIn("onto_plan_goal", tools)
                self.assertIn("reset_controller_firmware", tools)

                plan = provider.middleware.extract_tool_json(
                    await client.call_tool(
                        "onto_plan_goal",
                        {
                            "target_tool": "reset_controller_firmware",
                            "arguments": {"device_id": "TC-402", "target_torque_nm": 85.0},
                        },
                    )
                )
                self.assertEqual(
                    [s["tool"] for s in plan["recommended_steps"]],
                    ["inspect_station_assets", "acquire_loto_lock"],
                )

                with self.assertRaises(ToolError):
                    await client.call_tool(
                        "reset_controller_firmware", {"device_id": "TC-402", "target_torque_nm": 85.0}
                    )

        asyncio.run(_run())

    def test_kg_comparative_evaluation_passes(self) -> None:
        report = asyncio.run(run_kg_evaluation())
        self.assertTrue(report["overall_passed"])
        self.assertEqual(report["anti_poisoning_suite"]["passed"], 5)
        self.assertTrue(report["zero_impact_invariance"]["passed"])

    def test_react_vs_plan_and_execute_agent_demo_passes(self) -> None:
        from kg_react_agent_demo import run_agent_demo

        rows = asyncio.run(run_agent_demo(backend="local"))
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["kg_plan_outcome"], "SUCCEEDED")
        self.assertEqual(rows[0]["kg_plan_collisions"], 0)
        self.assertEqual(rows[1]["kg_plan_outcome"], "SAFE_ABORTED")
        self.assertEqual(rows[1]["kg_plan_collisions"], 0)


if __name__ == "__main__":
    unittest.main()
