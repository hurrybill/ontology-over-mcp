"""
Declarative YAML / `SKILL.md` -> W3C OWL 2 RL + SHACL Core (`.ttl`) & Contract Compiler.

Treats Turtle/OWL/SHACL as "verification bytecode": everyday developers author
concise YAML rules (standalone `.yaml` or an embedded ```ontology-guard fenced
block inside a companion `SKILL.md`), and `TBoxSpecCompiler` deterministically
emits:
1. A Turtle `.ttl` file (OWL 2 RL classes, disjointness,
   inverse/transitive/symmetric properties, and SHACL sequence-path NodeShapes).
2. Corresponding `ToolSemanticContract` definitions (`_meta` / proxy JSON).
3. An updated companion `SKILL.md` with `metadata["io.github.hurrybill/ontology"]`
   auto-populated and the raw ```ontology-guard source block optionally stripped or preserved.
"""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass
from typing import Any

import yaml

from .contracts import (
    ArgBinding,
    CollectionLiftingRule,
    DeclarativeEffectSpec,
    FieldTripleRule,
    RetractionRule,
    ToolSemanticContract,
)
from .protocol import EXTENSION_ID, PACKAGE_VERSION

XSD_NS = "http://www.w3.org/2001/XMLSchema#"

TYPE_ALIASES: dict[str, tuple[str, str]] = {
    "string": (f"{XSD_NS}string", "xsd:string"),
    "str": (f"{XSD_NS}string", "xsd:string"),
    "decimal": (f"{XSD_NS}decimal", "xsd:decimal"),
    "float": (f"{XSD_NS}decimal", "xsd:decimal"),
    "number": (f"{XSD_NS}decimal", "xsd:decimal"),
    "integer": (f"{XSD_NS}integer", "xsd:integer"),
    "int": (f"{XSD_NS}integer", "xsd:integer"),
    "boolean": (f"{XSD_NS}boolean", "xsd:boolean"),
    "bool": (f"{XSD_NS}boolean", "xsd:boolean"),
}

_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]*$")
_FENCE_RE = re.compile(
    r"```(?:yaml\s+ontology-guard|ontology-guard|ontology-spec)\s*\n(.*?)\n```",
    re.DOTALL,
)


def _validate_ident(name: str, role: str) -> str:
    clean = str(name).strip()
    if not _IDENT_RE.match(clean):
        raise ValueError(f"Invalid {role} identifier {clean!r}: must match [A-Za-z_][A-Za-z0-9_-]*.")
    return clean


def _to_pascal_case(snake_or_kebab: str) -> str:
    parts = re.split(r"[_-]+", snake_or_kebab.strip())
    return "".join(p[:1].upper() + p[1:] for p in parts if p)


def _escape_turtle_str(val: str) -> str:
    return (
        val.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\r", "\\r")
        .replace("\n", "\\n")
        .replace("\t", "\\t")
    )


def _format_turtle_scalar(val: Any) -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, int):
        return str(val)
    if isinstance(val, float):
        text = repr(val)
        if "e" in text or "E" in text:
            return f"{val:.6f}".rstrip("0").rstrip(".") or "0.0"
        return text if "." in text else f"{text}.0"
    return f'"{_escape_turtle_str(str(val))}"^^xsd:string'


def _as_str_list(val: Any) -> list[str]:
    if val is None:
        return []
    if isinstance(val, str):
        return [val]
    if isinstance(val, (list, tuple)):
        return [str(x) for x in val]
    raise ValueError(f"Expected string or list of strings, got {val!r}")


def extract_guard_spec_from_markdown(markdown_text: str) -> dict[str, Any]:
    """Extract and parse an ```ontology-guard YAML block (or frontmatter `ontology-guard:`) from `SKILL.md`."""
    match = _FENCE_RE.search(markdown_text)
    if match:
        parsed = yaml.safe_load(match.group(1))
        if not isinstance(parsed, dict):
            raise ValueError("Fenced ```ontology-guard block must parse to a YAML mapping object.")
        return parsed

    # Fallback: check YAML frontmatter for `ontology-guard:` key
    lines = markdown_text.lstrip().splitlines()
    if lines and lines[0].strip() == "---":
        fm_lines: list[str] = []
        for line in lines[1:]:
            if line.strip() == "---":
                break
            fm_lines.append(line)
        fm_data = yaml.safe_load("\n".join(fm_lines))
        if isinstance(fm_data, dict):
            embedded = fm_data.get("ontology-guard") or fm_data.get("x-ontology-guard")
            if isinstance(embedded, dict):
                return embedded

    raise ValueError(
        "No ```ontology-guard fenced YAML block (or frontmatter `ontology-guard:`) found in Markdown file."
    )


def inject_ontology_import_into_skill_md(
    markdown_text: str,
    ontology_uri: str,
    strip_guard_fence: bool = False,
) -> str:
    """
    Ensure a `SKILL.md` carries the project-specific extension block:
      metadata:
        io.github.hurrybill/ontology:
          imports:
            - <ontology_uri>
    """
    body_text = markdown_text
    if strip_guard_fence:
        body_text = _FENCE_RE.sub("", body_text).rstrip() + "\n"

    lines = body_text.lstrip().splitlines()
    if not lines or lines[0].strip() != "---":
        fm: dict[str, Any] = {
            "name": "compiled-skill",
            "description": "Skill compiled with Ontology over MCP guardrails.",
            "metadata": {
                EXTENSION_ID: {
                    "imports": [ontology_uri],
                    "reasoningProfile": "owl2-rl+shacl-core",
                    "enforcementMode": "strict",
                }
            },
        }
        dumped = yaml.safe_dump(fm, sort_keys=False, allow_unicode=True).strip()
        return f"---\n{dumped}\n---\n\n{body_text.lstrip()}"

    end_idx = -1
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    if end_idx == -1:
        raise ValueError("Malformed SKILL.md YAML frontmatter: missing closing '---'.")

    fm_raw = "\n".join(lines[1:end_idx])
    rest_md = "\n".join(lines[end_idx + 1 :]).lstrip("\n")
    fm_obj = yaml.safe_load(fm_raw) or {}
    if not isinstance(fm_obj, dict):
        raise ValueError("SKILL.md frontmatter must be a YAML mapping.")

    fm_obj.pop("ontology-guard", None)
    fm_obj.pop("x-ontology-guard", None)

    meta = fm_obj.setdefault("metadata", {})
    if not isinstance(meta, dict):
        meta = {}
        fm_obj["metadata"] = meta

    onto_ext = meta.setdefault(
        EXTENSION_ID,
        {
            "imports": [],
            "reasoningProfile": "owl2-rl+shacl-core",
            "enforcementMode": "strict",
        },
    )
    imports_list = onto_ext.setdefault("imports", [])
    if ontology_uri not in imports_list:
        imports_list.append(ontology_uri)

    dumped_fm = yaml.safe_dump(fm_obj, sort_keys=False, allow_unicode=True).strip()
    return f"---\n{dumped_fm}\n---\n\n{rest_md.rstrip()}\n"


@dataclass
class CompilationArtifacts:
    """Complete compiled output bundle produced from a concise YAML / `SKILL.md` spec."""

    ontology_uri: str
    ontology_iri: str
    prefix: str
    description: str
    version: str
    skill_name: str | None
    turtle_tbox: str
    tool_contracts: dict[str, ToolSemanticContract]
    annotated_skill_md: str | None = None

    def to_tool_contracts_dict(self) -> dict[str, dict[str, Any]]:
        return {name: c.to_contract_dict() for name, c in self.tool_contracts.items()}

    def build_proxy_config_dict(
        self,
        tbox_rel_path: str = "./tbox.ttl",
        skill_rel_path: str | None = None,
        skill_uri: str | None = None,
        upstream_cmd: str | None = None,
        upstream_url: str | None = None,
        proxy_name: str | None = None,
        origin_id: str | None = None,
    ) -> dict[str, Any]:
        resolved_name = proxy_name or f"OntoGuard-{_to_pascal_case(self.prefix)}-Proxy"
        resolved_origin = origin_id or f"{self.prefix}-guarded-origin"

        if upstream_url:
            upstream: dict[str, Any] = {"type": "http", "url": upstream_url, "headers": {}}
        else:
            tokens = shlex.split(upstream_cmd or "")
            if not tokens:
                raise ValueError("Specify an upstream command or URL to build a proxy configuration.")
            upstream = {
                "type": "stdio",
                "command": tokens[0],
                "args": tokens[1:],
                "env": {},
            }

        skills_block: list[dict[str, str]] = []
        if skill_rel_path and skill_uri:
            skills_block.append({"uri": skill_uri, "path": skill_rel_path})

        return {
            "proxy_name": resolved_name,
            "origin_id": resolved_origin,
            "upstream": upstream,
            "ontologies": [
                {
                    "uri": self.ontology_uri,
                    "path": tbox_rel_path,
                    "ontology_iri": self.ontology_iri,
                    "description": self.description,
                    "version": self.version,
                }
            ],
            "skills": skills_block,
            "tool_contracts": self.to_tool_contracts_dict(),
        }


class TBoxSpecCompiler:
    """Compiles human-friendly YAML ontology specs into W3C OWL 2 RL + SHACL Core & MCP Tool Contracts."""

    def compile_dict(
        self,
        spec: dict[str, Any],
        source_skill_md: str | None = None,
        strip_guard_fence: bool = False,
    ) -> CompilationArtifacts:
        prefix = _validate_ident(spec.get("prefix", "dom"), "prefix")
        raw_ns = str(spec.get("namespace", f"http://example.org/ontology-over-mcp/{prefix}#")).strip()
        if not raw_ns.endswith(("#", "/")):
            raw_ns += "#"

        onto_uri = str(spec.get("uri", f"ontology://{prefix}/core/tbox.ttl")).strip()
        if not onto_uri.startswith("ontology://"):
            raise ValueError(f"Spec 'uri' must start with 'ontology://', got {onto_uri!r}")

        description = str(spec.get("description", f"Compiled TBox contracts for {prefix}")).strip()
        version = str(spec.get("version", "1.0.0")).strip()

        classes: dict[str, dict[str, list[str]]] = {}
        object_props: dict[str, dict[str, Any]] = {}
        datatype_props: dict[str, tuple[str, str]] = {}  # prop_name -> (full_xsd_iri, qname)

        # 1. Collect concepts (OWL Classes)
        raw_concepts = spec.get("concepts") or {}
        if not isinstance(raw_concepts, dict):
            raise ValueError("'concepts' must be a mapping of ClassName -> axioms.")
        for cls_name, cls_body in raw_concepts.items():
            cname = _validate_ident(cls_name, "concept class")
            body = cls_body or {}
            if not isinstance(body, dict):
                raise ValueError(f"Concept '{cname}' definition must be a mapping.")
            parents = [_validate_ident(p, "parent class") for p in _as_str_list(body.get("sub_class_of"))]
            disjoints = [_validate_ident(d, "disjoint class") for d in _as_str_list(body.get("disjoint_with"))]
            classes[cname] = {"sub_class_of": parents, "disjoint_with": disjoints}

        # Auto-ensure referenced parent/disjoint classes are also declared
        referenced_classes: list[str] = []
        for meta in classes.values():
            referenced_classes.extend(meta["sub_class_of"])
            referenced_classes.extend(meta["disjoint_with"])
        for ref_c in referenced_classes:
            classes.setdefault(ref_c, {"sub_class_of": [], "disjoint_with": []})

        # 2. Collect relations (OWL ObjectProperties)
        raw_relations = spec.get("relations") or {}
        if not isinstance(raw_relations, dict):
            raise ValueError("'relations' must be a mapping of propName -> axioms.")
        for prop_name, prop_body in raw_relations.items():
            pname = _validate_ident(prop_name, "relation property")
            body = prop_body or {}
            if not isinstance(body, dict):
                raise ValueError(f"Relation '{pname}' definition must be a mapping.")
            inv = body.get("inverse_of")
            inv_clean = _validate_ident(inv, "inverse_of property") if inv else None
            sub_prop = body.get("sub_property_of")
            sub_clean = _validate_ident(sub_prop, "sub_property_of") if sub_prop else None
            object_props[pname] = {
                "inverse_of": inv_clean,
                "sub_property_of": sub_clean,
                "transitive": bool(body.get("transitive", False)),
                "symmetric": bool(body.get("symmetric", False)),
                "irreflexive": bool(body.get("irreflexive", False)),
            }
            if inv_clean and inv_clean not in object_props:
                object_props[inv_clean] = {
                    "inverse_of": None,
                    "sub_property_of": None,
                    "transitive": False,
                    "symmetric": False,
                    "irreflexive": False,
                }

        # 3. Collect attributes (OWL DatatypeProperties)
        raw_attrs = spec.get("attributes") or {}
        if not isinstance(raw_attrs, dict):
            raise ValueError("'attributes' must be a mapping of attrName -> type.")
        for attr_name, attr_spec in raw_attrs.items():
            aname = _validate_ident(attr_name, "attribute property")
            t_key = (
                str(attr_spec.get("type", "string")).lower()
                if isinstance(attr_spec, dict)
                else str(attr_spec or "string").lower()
            )
            if t_key not in TYPE_ALIASES:
                raise ValueError(
                    f"Unsupported attribute type {t_key!r} on '{aname}'. Supported: {sorted(TYPE_ALIASES)}"
                )
            datatype_props[aname] = TYPE_ALIASES[t_key]

        # 4. Compile tools -> Invocation classes, SHACL shapes, and ToolSemanticContracts
        raw_tools = spec.get("tools") or {}
        if not isinstance(raw_tools, dict):
            raise ValueError("'tools' must be a mapping of tool_name -> tool specification.")

        invocation_classes: list[str] = []
        shacl_blocks: list[str] = []
        contracts: dict[str, ToolSemanticContract] = {}

        for tool_name, t_spec in raw_tools.items():
            t_body = t_spec or {}
            if not isinstance(t_body, dict):
                raise ValueError(f"Tool '{tool_name}' specification must be a mapping.")

            # 4a. Parse argument bindings
            raw_args = t_body.get("args") or {}
            arg_bindings: dict[str, ArgBinding] = {}
            arg_qnames: dict[str, str] = {}  # arg_name -> local predicate name

            for arg_name, a_spec in raw_args.items():
                if isinstance(a_spec, str):
                    kind_raw = a_spec.strip().lower()
                    pred_local = None
                elif isinstance(a_spec, dict):
                    kind_raw = str(a_spec.get("kind", "entity")).strip().lower()
                    pred_local = a_spec.get("predicate")
                else:
                    raise ValueError(f"Invalid arg spec for '{tool_name}.{arg_name}': {a_spec!r}")

                chosen_pred = _validate_ident(
                    pred_local if pred_local else f"arg_{arg_name}",
                    f"argument predicate for {arg_name}",
                )
                arg_qnames[arg_name] = chosen_pred

                if kind_raw in ("entity", "iri"):
                    object_props.setdefault(
                        chosen_pred,
                        {
                            "inverse_of": None,
                            "sub_property_of": None,
                            "transitive": False,
                            "symmetric": False,
                            "irreflexive": False,
                        },
                    )
                    arg_bindings[arg_name] = ArgBinding(
                        predicate=f"{raw_ns}{chosen_pred}",
                        node_kind="iri",
                    )
                else:
                    if kind_raw not in TYPE_ALIASES:
                        raise ValueError(
                            f"Unsupported arg kind {kind_raw!r} on '{tool_name}.{arg_name}'. "
                            f"Use 'entity' or one of {sorted(TYPE_ALIASES)}."
                        )
                    dt_full, dt_qname = TYPE_ALIASES[kind_raw]
                    datatype_props.setdefault(chosen_pred, (dt_full, dt_qname))
                    arg_bindings[arg_name] = ArgBinding(
                        predicate=f"{raw_ns}{chosen_pred}",
                        node_kind="literal",
                        datatype=dt_full,
                    )

            # 4b. Compile `requires` rules into W3C SHACL NodeShape
            raw_requires = t_body.get("requires") or []
            if not isinstance(raw_requires, list):
                raise ValueError(f"'requires' on tool '{tool_name}' must be a list of rule objects.")

            inv_class_iri: str | None = None
            shape_iri: str | None = None

            if raw_requires:
                pascal = _to_pascal_case(tool_name)
                inv_local = f"{pascal}Invocation"
                shape_local = f"{pascal}PreconditionShape"
                invocation_classes.append(inv_local)
                inv_class_iri = f"{raw_ns}{inv_local}"
                shape_iri = f"{raw_ns}{shape_local}"

                prop_shapes_ttl: list[str] = []
                for idx, rule in enumerate(raw_requires, start=1):
                    if not isinstance(rule, dict) or "arg" not in rule:
                        raise ValueError(f"Rule #{idx} in '{tool_name}.requires' must specify 'arg'.")
                    arg_ref = str(rule["arg"])
                    if arg_ref not in arg_qnames:
                        raise ValueError(
                            f"Rule #{idx} in '{tool_name}.requires' references undeclared arg {arg_ref!r}. "
                            f"Declare it under '{tool_name}.args' first."
                        )
                    first_pred = f"{prefix}:{arg_qnames[arg_ref]}"
                    via_steps = [_validate_ident(v, "via property") for v in _as_str_list(rule.get("via"))]

                    for v_step in via_steps:
                        if v_step not in object_props and v_step not in datatype_props:
                            raise ValueError(
                                f"Rule #{idx} in '{tool_name}.requires' uses undeclared property {v_step!r} in 'via'. "
                                "Declare it under 'relations' or 'attributes'."
                            )

                    if via_steps:
                        seq_tokens = " ".join([first_pred] + [f"{prefix}:{v}" for v in via_steps])
                        path_expr = f"( {seq_tokens} )"
                    else:
                        path_expr = first_pred

                    constraints: list[str] = [f"sh:path {path_expr} ;"]

                    # Closed-World default: require minCount 1 unless equals (sh:hasValue) or explicit min_count is set
                    if "min_count" in rule:
                        mc = int(rule["min_count"])
                        if mc > 0:
                            constraints.append(f"sh:minCount {mc} ;")
                    elif "equals" not in rule:
                        constraints.append("sh:minCount 1 ;")

                    if "max_count" in rule:
                        constraints.append(f"sh:maxCount {int(rule['max_count'])} ;")

                    if "is_a" in rule:
                        cls_target = _validate_ident(rule["is_a"], "is_a class")
                        classes.setdefault(cls_target, {"sub_class_of": [], "disjoint_with": []})
                        constraints.append(f"sh:class {prefix}:{cls_target} ;")

                    if "not_a" in rule:
                        not_target = _validate_ident(rule["not_a"], "not_a class")
                        classes.setdefault(not_target, {"sub_class_of": [], "disjoint_with": []})
                        constraints.append(f"sh:not [ sh:class {prefix}:{not_target} ] ;")

                    if "equals" in rule:
                        constraints.append(f"sh:hasValue {_format_turtle_scalar(rule['equals'])} ;")

                    if "in" in rule:
                        allowed = rule["in"]
                        if not isinstance(allowed, list) or not allowed:
                            raise ValueError(f"'in' constraint on '{tool_name}' must be a non-empty list.")
                        items_ttl = " ".join(_format_turtle_scalar(x) for x in allowed)
                        constraints.append(f"sh:in ( {items_ttl} ) ;")

                    if "min" in rule:
                        constraints.append(f"sh:minInclusive {_format_turtle_scalar(rule['min'])} ;")

                    if "max" in rule:
                        constraints.append(f"sh:maxInclusive {_format_turtle_scalar(rule['max'])} ;")

                    if "pattern" in rule:
                        constraints.append(f'sh:pattern "{_escape_turtle_str(str(rule["pattern"]))}" ;')

                    default_msg = f"[Precondition Violation] Argument '{arg_ref}' failed ontology contract check #{idx} on `{tool_name}`."
                    msg_str = _escape_turtle_str(str(rule.get("message", default_msg)))
                    constraints.append(f'sh:message "{msg_str}" ;')

                    joined = "\n        ".join(constraints)
                    prop_shapes_ttl.append(f"    sh:property [\n        {joined}\n    ]")

                props_section = " ;\n".join(prop_shapes_ttl) + " ."
                shacl_blocks.append(
                    f"{prefix}:{shape_local}\n"
                    f"    a sh:NodeShape ;\n"
                    f"    sh:targetClass {prefix}:{inv_local} ;\n"
                    f"{props_section}"
                )

            # 4c. Compile `retracts` rules
            retractions_compiled: list[RetractionRule] = []
            raw_retracts = t_body.get("retracts") or []
            if not isinstance(raw_retracts, list):
                raise ValueError(f"'retracts' on tool '{tool_name}' must be a list of retraction objects.")
            for r_idx, r_raw in enumerate(raw_retracts, start=1):
                if not isinstance(r_raw, dict):
                    raise ValueError(f"Retraction #{r_idx} on '{tool_name}' must be a mapping.")
                id_f = r_raw.get("id_field") or r_raw.get("arg")
                if not id_f:
                    raise ValueError(
                        f"Retraction #{r_idx} on '{tool_name}' must specify 'id_field' (or 'arg')."
                    )
                source_val = str(r_raw.get("source", "args" if "arg" in r_raw and "id_field" not in r_raw else "output"))
                pred_local = r_raw.get("relation") or r_raw.get("attribute") or r_raw.get("predicate")
                pred_iri: str | None = None
                if pred_local:
                    clean_p = _validate_ident(str(pred_local), f"retraction predicate #{r_idx}")
                    pred_iri = f"{raw_ns}{clean_p}"
                match_types_tuple = tuple(
                    f"{raw_ns}{_validate_ident(c, 'retraction class')}"
                    for c in _as_str_list(r_raw.get("types"))
                )
                retractions_compiled.append(
                    RetractionRule(
                        id_field=str(id_f),
                        source=source_val,
                        predicate=pred_iri,
                        role=str(r_raw.get("role", "subject")),
                        match_types=match_types_tuple,
                    )
                )

            # 4d. Compile `emits` (and/or `retracts`) into `DeclarativeEffectSpec`
            effect_spec: DeclarativeEffectSpec | None = None
            raw_emits = t_body.get("emits")
            if isinstance(raw_emits, dict):
                root_id = str(raw_emits.get("root_id", ""))
                root_types = tuple(
                    f"{raw_ns}{_validate_ident(c, 'emits class')}"
                    for c in _as_str_list(raw_emits.get("types"))
                )
                for c_short in _as_str_list(raw_emits.get("types")):
                    classes.setdefault(_validate_ident(c_short, "emits class"), {"sub_class_of": [], "disjoint_with": []})

                root_rules = self._compile_field_rules(
                    links=raw_emits.get("links"),
                    attrs=raw_emits.get("attributes"),
                    raw_ns=raw_ns,
                    object_props=object_props,
                    datatype_props=datatype_props,
                )

                collections_compiled: list[CollectionLiftingRule] = []
                for col_raw in raw_emits.get("collections") or []:
                    col_static = tuple(
                        f"{raw_ns}{_validate_ident(c, 'collection class')}"
                        for c in _as_str_list(col_raw.get("types"))
                    )
                    link_root_local = col_raw.get("link_to_root")
                    link_root_iri: str | None = None
                    if link_root_local:
                        clean_lr = _validate_ident(link_root_local, "link_to_root relation")
                        object_props.setdefault(
                            clean_lr,
                            {
                                "inverse_of": None,
                                "sub_property_of": None,
                                "transitive": False,
                                "symmetric": False,
                                "irreflexive": False,
                            },
                        )
                        link_root_iri = f"{raw_ns}{clean_lr}"

                    item_rules = self._compile_field_rules(
                        links=col_raw.get("links"),
                        attrs=col_raw.get("attributes"),
                        raw_ns=raw_ns,
                        object_props=object_props,
                        datatype_props=datatype_props,
                    )
                    dyn_field = col_raw.get("dynamic_type_field")
                    collections_compiled.append(
                        CollectionLiftingRule(
                            collection_field=str(col_raw["field"]),
                            item_id_field=str(col_raw["item_id"]),
                            static_types=col_static,
                            dynamic_type_field=str(dyn_field) if dyn_field else None,
                            dynamic_type_namespace=raw_ns if dyn_field else "",
                            link_to_root_predicate=link_root_iri,
                            item_rules=item_rules,
                            allow_external_dynamic_types=bool(
                                col_raw.get("allow_external_dynamic_types", False)
                            ),
                        )
                    )

                raw_ttl = raw_emits.get("ttl_seconds")
                effect_spec = DeclarativeEffectSpec(
                    root_id_field=root_id,
                    root_static_types=root_types,
                    root_rules=root_rules,
                    collections=tuple(collections_compiled),
                    retractions=tuple(retractions_compiled),
                    fact_ttl_seconds=float(raw_ttl) if raw_ttl is not None else None,
                )
            elif retractions_compiled:
                effect_spec = DeclarativeEffectSpec(
                    root_id_field="",
                    retractions=tuple(retractions_compiled),
                )

            contracts[str(tool_name)] = ToolSemanticContract(
                tool_name=str(tool_name),
                required_ontologies=[onto_uri],
                invocation_class=inv_class_iri,
                precondition_shape=shape_iri,
                arg_bindings=arg_bindings,
                postcondition_effect=effect_spec,
            )

        # 5. Assemble clean, deterministic W3C Turtle TBox document
        ttl_lines: list[str] = [
            f"# Auto-compiled by ontology-over-mcp v{PACKAGE_VERSION} ({EXTENSION_ID})",
            f"# URI: {onto_uri}",
            f"# Description: {description}",
            "",
            f"@prefix {prefix}: <{raw_ns}> .",
            "@prefix owl:  <http://www.w3.org/2002/07/owl#> .",
            "@prefix rdf:  <http://www.w3.org/1999/02/22-rdf-syntax-ns#> .",
            "@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .",
            "@prefix sh:   <http://www.w3.org/ns/shacl#> .",
            "@prefix xsd:  <http://www.w3.org/2001/XMLSchema#> .",
            "",
            "# --- OWL 2 RL Domain Concepts (TBox Classes) ---",
        ]

        for cname in sorted(classes):
            c_meta = classes[cname]
            clauses = ["a owl:Class"]
            for p in c_meta["sub_class_of"]:
                clauses.append(f"rdfs:subClassOf {prefix}:{p}")
            for d in c_meta["disjoint_with"]:
                clauses.append(f"owl:disjointWith {prefix}:{d}")
            ttl_lines.append(f"{prefix}:{cname} " + " ;\n    ".join(clauses) + " .")

        if invocation_classes:
            ttl_lines.append("")
            ttl_lines.append("# --- Ephemeral Tool Invocation Classes ---")
            ttl_lines.append(f"{prefix}:ToolInvocation a owl:Class .")
            for inv_c in invocation_classes:
                ttl_lines.append(
                    f"{prefix}:{inv_c} a owl:Class ;\n    rdfs:subClassOf {prefix}:ToolInvocation ."
                )

        if object_props:
            ttl_lines.append("")
            ttl_lines.append("# --- OWL 2 RL Object Properties ---")
            for pname in sorted(object_props):
                p_meta = object_props[pname]
                rdf_types = ["owl:ObjectProperty"]
                if p_meta["transitive"]:
                    rdf_types.append("owl:TransitiveProperty")
                if p_meta["symmetric"]:
                    rdf_types.append("owl:SymmetricProperty")
                if p_meta.get("irreflexive"):
                    rdf_types.append("owl:IrreflexiveProperty")
                clauses = ["a " + ", ".join(rdf_types)]
                if p_meta["inverse_of"]:
                    clauses.append(f"owl:inverseOf {prefix}:{p_meta['inverse_of']}")
                if p_meta["sub_property_of"]:
                    clauses.append(f"rdfs:subPropertyOf {prefix}:{p_meta['sub_property_of']}")
                ttl_lines.append(f"{prefix}:{pname} " + " ;\n    ".join(clauses) + " .")

        if datatype_props:
            ttl_lines.append("")
            ttl_lines.append("# --- OWL 2 RL Datatype Properties ---")
            for aname in sorted(datatype_props):
                _, dt_qname = datatype_props[aname]
                ttl_lines.append(
                    f"{prefix}:{aname} a owl:DatatypeProperty ;\n    rdfs:range {dt_qname} ."
                )

        if shacl_blocks:
            ttl_lines.append("")
            ttl_lines.append("# --- W3C SHACL Closed-World Precondition Shapes ---")
            ttl_lines.append("\n\n".join(shacl_blocks))

        turtle_output = "\n".join(ttl_lines).rstrip() + "\n"

        annotated_md: str | None = None
        skill_name: str | None = None
        if source_skill_md is not None:
            annotated_md = inject_ontology_import_into_skill_md(
                source_skill_md,
                ontology_uri=onto_uri,
                strip_guard_fence=strip_guard_fence,
            )
            # Recover skill name from frontmatter for skill:// URI construction
            fm_lines = annotated_md.splitlines()
            if fm_lines and fm_lines[0].strip() == "---":
                end_i = next((i for i in range(1, len(fm_lines)) if fm_lines[i].strip() == "---"), -1)
                if end_i > 0:
                    fm_parsed = yaml.safe_load("\n".join(fm_lines[1:end_i])) or {}
                    if isinstance(fm_parsed, dict) and fm_parsed.get("name"):
                        skill_name = str(fm_parsed["name"]).strip()

        return CompilationArtifacts(
            ontology_uri=onto_uri,
            ontology_iri=raw_ns,
            prefix=prefix,
            description=description,
            version=version,
            skill_name=skill_name,
            turtle_tbox=turtle_output,
            tool_contracts=contracts,
            annotated_skill_md=annotated_md,
        )

    def _compile_field_rules(
        self,
        links: Any,
        attrs: Any,
        raw_ns: str,
        object_props: dict[str, dict[str, Any]],
        datatype_props: dict[str, tuple[str, str]],
    ) -> tuple[FieldTripleRule, ...]:
        rules: list[FieldTripleRule] = []
        if isinstance(links, dict):
            for jf, rel_spec in links.items():
                if isinstance(rel_spec, dict):
                    rel_local = rel_spec.get("relation") or rel_spec.get("predicate")
                    cardinality = rel_spec.get("cardinality")
                else:
                    rel_local = rel_spec
                    cardinality = None
                if not rel_local:
                    raise ValueError(f"Link mapping for field '{jf}' requires a relation name.")
                clean_rel = _validate_ident(str(rel_local), "emits link relation")
                object_props.setdefault(
                    clean_rel,
                    {
                        "inverse_of": None,
                        "sub_property_of": None,
                        "transitive": False,
                        "symmetric": False,
                        "irreflexive": False,
                    },
                )
                rules.append(
                    FieldTripleRule(
                        json_field=str(jf),
                        predicate=f"{raw_ns}{clean_rel}",
                        node_kind="iri",
                        cardinality=cardinality,
                    )
                )
        if isinstance(attrs, dict):
            for jf, attr_spec in attrs.items():
                if isinstance(attr_spec, dict):
                    attr_local = attr_spec.get("attribute") or attr_spec.get("predicate")
                    cardinality = attr_spec.get("cardinality")
                else:
                    attr_local = attr_spec
                    cardinality = None
                if not attr_local:
                    raise ValueError(f"Attribute mapping for field '{jf}' requires an attribute name.")
                clean_attr = _validate_ident(str(attr_local), "emits attribute")
                dt_full, _ = datatype_props.setdefault(clean_attr, TYPE_ALIASES["string"])
                rules.append(
                    FieldTripleRule(
                        json_field=str(jf),
                        predicate=f"{raw_ns}{clean_attr}",
                        node_kind="literal",
                        datatype=dt_full,
                        cardinality=cardinality,
                    )
                )
        return tuple(rules)


def compile_guard_source(
    source_text: str,
    is_markdown: bool = False,
    strip_guard_fence: bool = False,
) -> CompilationArtifacts:
    """Convenience entrypoint compiling either a `SKILL.md` string or a standalone `.yaml` string."""
    compiler = TBoxSpecCompiler()
    if is_markdown:
        spec_dict = extract_guard_spec_from_markdown(source_text)
        return compiler.compile_dict(
            spec_dict,
            source_skill_md=source_text,
            strip_guard_fence=strip_guard_fence,
        )
    spec_dict = yaml.safe_load(source_text)
    if not isinstance(spec_dict, dict):
        raise ValueError("YAML ontology specification must parse to a mapping object.")
    return compiler.compile_dict(spec_dict)
