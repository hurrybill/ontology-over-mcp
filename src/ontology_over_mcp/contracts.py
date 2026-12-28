"""
Declarative Tool Semantic Contracts and `_meta` serialization models for
`io.github.hurrybill/ontology`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

from .protocol import CONTRACT_META_KEY, EXTENSION_ID

XSD_STRING = "http://www.w3.org/2001/XMLSchema#string"
XSD_DECIMAL = "http://www.w3.org/2001/XMLSchema#decimal"


@dataclass(frozen=True)
class ArgBinding:
    """Maps a tool input argument onto an RDF predicate on the ephemeral invocation node."""

    predicate: str
    node_kind: str = "iri"  # "iri" | "literal"
    datatype: str = XSD_STRING

    def __post_init__(self) -> None:
        if self.node_kind not in ("iri", "literal"):
            raise ValueError(f"ArgBinding.node_kind must be 'iri' or 'literal', got {self.node_kind!r}")

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "predicate": self.predicate,
            "nodeKind": self.node_kind,
        }
        if self.node_kind == "literal":
            out["datatype"] = self.datatype
        return out

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ArgBinding:
        return cls(
            predicate=str(data["predicate"]),
            node_kind=str(data.get("nodeKind", "iri")),
            datatype=str(data.get("datatype", XSD_STRING)),
        )


@dataclass(frozen=True)
class FieldTripleRule:
    """Maps a JSON field on an output object to a predicate-object assertion in the Session ABox."""

    json_field: str
    predicate: str
    node_kind: str = "literal"  # "iri" | "literal"
    datatype: str = XSD_STRING

    def __post_init__(self) -> None:
        if self.node_kind not in ("iri", "literal"):
            raise ValueError(
                f"FieldTripleRule.node_kind must be 'iri' or 'literal', got {self.node_kind!r}"
            )

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "jsonField": self.json_field,
            "predicate": self.predicate,
            "nodeKind": self.node_kind,
        }
        if self.node_kind == "literal":
            out["datatype"] = self.datatype
        return out

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> FieldTripleRule:
        return cls(
            json_field=str(data["jsonField"]),
            predicate=str(data["predicate"]),
            node_kind=str(data.get("nodeKind", "literal")),
            datatype=str(data.get("datatype", XSD_STRING)),
        )


@dataclass(frozen=True)
class CollectionLiftingRule:
    """Lifts each item of a nested JSON array (e.g. `assets`) into the Session ABox."""

    collection_field: str
    item_id_field: str
    static_types: tuple[str, ...] = ()
    dynamic_type_field: str | None = None
    dynamic_type_namespace: str = ""
    link_to_root_predicate: str | None = None
    item_rules: tuple[FieldTripleRule, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "collectionField": self.collection_field,
            "itemIdField": self.item_id_field,
            "staticTypes": list(self.static_types),
            "dynamicTypeField": self.dynamic_type_field,
            "dynamicTypeNamespace": self.dynamic_type_namespace,
            "linkToRootPredicate": self.link_to_root_predicate,
            "itemRules": [r.to_dict() for r in self.item_rules],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CollectionLiftingRule:
        return cls(
            collection_field=str(data["collectionField"]),
            item_id_field=str(data["itemIdField"]),
            static_types=tuple(data.get("staticTypes", ())),
            dynamic_type_field=data.get("dynamicTypeField"),
            dynamic_type_namespace=str(data.get("dynamicTypeNamespace", "")),
            link_to_root_predicate=data.get("linkToRootPredicate"),
            item_rules=tuple(FieldTripleRule.from_dict(x) for x in data.get("itemRules", ())),
        )


@dataclass(frozen=True)
class DeclarativeEffectSpec:
    """
    Zero-callback declarative specification for lifting a tool's JSON output
    into the Host/Middleware Ephemeral Session ABox.
    """

    root_id_field: str
    root_static_types: tuple[str, ...] = ()
    root_rules: tuple[FieldTripleRule, ...] = ()
    collections: tuple[CollectionLiftingRule, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "format": "declarative-path-v1",
            "rootIdField": self.root_id_field,
            "rootStaticTypes": list(self.root_static_types),
            "rootRules": [r.to_dict() for r in self.root_rules],
            "collections": [c.to_dict() for c in self.collections],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> DeclarativeEffectSpec:
        return cls(
            root_id_field=str(data["rootIdField"]),
            root_static_types=tuple(data.get("rootStaticTypes", ())),
            root_rules=tuple(FieldTripleRule.from_dict(x) for x in data.get("rootRules", ())),
            collections=tuple(CollectionLiftingRule.from_dict(x) for x in data.get("collections", ())),
        )


@dataclass
class ToolSemanticContract:
    """Complete pre- and post-condition ontology contract attached to an MCP Tool."""

    tool_name: str
    required_ontologies: list[str]
    invocation_class: str | None = None
    precondition_shape: str | None = None
    arg_bindings: dict[str, ArgBinding] = field(default_factory=dict)
    postcondition_effect: DeclarativeEffectSpec | None = None
    custom_effect_hook: Callable[[dict[str, Any], Any], int] | None = None

    def to_contract_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "extension": EXTENSION_ID,
            "requiredOntologies": list(self.required_ontologies),
        }
        if self.invocation_class and self.precondition_shape:
            payload["precondition"] = {
                "invocationClass": self.invocation_class,
                "targetShape": self.precondition_shape,
                "argBindings": {k: v.to_dict() for k, v in self.arg_bindings.items()},
            }
        if self.postcondition_effect is not None:
            payload["postconditionEffect"] = self.postcondition_effect.to_dict()
        return payload

    def to_tool_meta(self) -> dict[str, Any]:
        """Return the MCP Tool `meta` dictionary keyed under `io.github.hurrybill.ontology/contract`."""
        return {CONTRACT_META_KEY: self.to_contract_dict()}

    @classmethod
    def from_contract_dict(cls, tool_name: str, raw: dict[str, Any]) -> ToolSemanticContract:
        pre = raw.get("precondition") or {}
        if bool(pre.get("invocationClass")) != bool(pre.get("targetShape")):
            raise ValueError(
                f"Tool '{tool_name}' precondition must specify both 'invocationClass' and 'targetShape' together."
            )
        eff_raw = raw.get("postconditionEffect")
        return cls(
            tool_name=tool_name,
            required_ontologies=list(raw.get("requiredOntologies", [])),
            invocation_class=pre.get("invocationClass"),
            precondition_shape=pre.get("targetShape"),
            arg_bindings={
                k: ArgBinding.from_dict(v) for k, v in (pre.get("argBindings") or {}).items()
            },
            postcondition_effect=(
                DeclarativeEffectSpec.from_dict(eff_raw) if isinstance(eff_raw, dict) else None
            ),
        )

    @classmethod
    def from_tool_meta(cls, tool_name: str, meta: dict[str, Any]) -> ToolSemanticContract | None:
        raw = meta.get(CONTRACT_META_KEY) or meta.get(EXTENSION_ID)
        if not isinstance(raw, dict):
            return None
        return cls.from_contract_dict(tool_name, raw)
