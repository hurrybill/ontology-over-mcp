"""
Ontology over MCP Knowledge Graph Extension (`ontology_over_mcp.extensions.kg`).

Pluggable extension component built strictly on top of `OntologyExtension` SPI.
"""

from __future__ import annotations

from .connectors import (
    KGAlignmentSpec,
    KnowledgeGraphConnector,
    Neo4jBoltKGConnector,
    PropertyGraphKGConnector,
    RDFFileKGConnector,
    SPARQLKGConnector,
    StructuredSQLiteMapper,
    SubgraphPullResult,
    build_connector_from_dict,
)
from .extension import KG_EXTENSION_ID, KnowledgeGraphExtension
from .planner import OntologyQueryPlanner
from .trust import (
    DEFAULT_CURATED_GATE_PREDICATES,
    TRUST_CURATED_KG,
    TRUST_EXTRACTED_KG,
    TRUST_LIVE_AUTHORITATIVE,
    FactProvenance,
    KGSessionLedger,
    ProvenancedTriple,
)

__all__ = [
    "KG_EXTENSION_ID",
    "TRUST_LIVE_AUTHORITATIVE",
    "TRUST_CURATED_KG",
    "TRUST_EXTRACTED_KG",
    "DEFAULT_CURATED_GATE_PREDICATES",
    "FactProvenance",
    "ProvenancedTriple",
    "KGSessionLedger",
    "KGAlignmentSpec",
    "SubgraphPullResult",
    "KnowledgeGraphConnector",
    "RDFFileKGConnector",
    "PropertyGraphKGConnector",
    "SPARQLKGConnector",
    "StructuredSQLiteMapper",
    "Neo4jBoltKGConnector",
    "build_connector_from_dict",
    "OntologyQueryPlanner",
    "KnowledgeGraphExtension",
]
