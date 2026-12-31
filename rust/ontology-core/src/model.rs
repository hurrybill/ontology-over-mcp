use serde::{Deserialize, Serialize};

pub const RDF_TYPE: &str = "http://www.w3.org/1999/02/22-rdf-syntax-ns#type";
pub const OWL_NOTHING: &str = "http://www.w3.org/2002/07/owl#Nothing";
pub const XSD_STRING: &str = "http://www.w3.org/2001/XMLSchema#string";
pub const XSD_DECIMAL: &str = "http://www.w3.org/2001/XMLSchema#decimal";
pub const XSD_INTEGER: &str = "http://www.w3.org/2001/XMLSchema#integer";
pub const XSD_FLOAT: &str = "http://www.w3.org/2001/XMLSchema#float";
pub const XSD_DOUBLE: &str = "http://www.w3.org/2001/XMLSchema#double";
pub const CALL_NS_PREFIX: &str = "urn:mcp:session:invocation:";

#[derive(Debug, Clone, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub enum Term {
    Iri(String),
    BNode(String),
    Literal {
        value: String,
        datatype: Option<String>,
        lang: Option<String>,
    },
}

impl Term {
    pub fn iri(v: impl Into<String>) -> Self {
        Self::Iri(v.into())
    }

    pub fn bnode(v: impl Into<String>) -> Self {
        Self::BNode(v.into())
    }

    pub fn literal(
        value: impl Into<String>,
        datatype: Option<String>,
        lang: Option<String>,
    ) -> Self {
        Self::Literal {
            value: value.into(),
            datatype,
            lang,
        }
    }

    pub fn is_resource(&self) -> bool {
        matches!(self, Self::Iri(_) | Self::BNode(_))
    }

    pub fn as_iri(&self) -> Option<&str> {
        match self {
            Self::Iri(s) => Some(s.as_str()),
            _ => None,
        }
    }

    pub fn numeric_value(&self) -> Option<f64> {
        match self {
            Self::Literal { value, datatype, .. } => {
                let is_num_dt = match datatype.as_deref() {
                    None => false,
                    Some(dt) => matches!(
                        dt,
                        XSD_DECIMAL
                            | XSD_INTEGER
                            | XSD_FLOAT
                            | XSD_DOUBLE
                            | "http://www.w3.org/2001/XMLSchema#int"
                            | "http://www.w3.org/2001/XMLSchema#long"
                            | "http://www.w3.org/2001/XMLSchema#short"
                            | "http://www.w3.org/2001/XMLSchema#nonNegativeInteger"
                            | "http://www.w3.org/2001/XMLSchema#positiveInteger"
                    ),
                };
                if is_num_dt {
                    value.trim().parse::<f64>().ok()
                } else {
                    None
                }
            }
            _ => None,
        }
    }

    /// W3C SHACL-compatible term equality (handles plain vs xsd:string and numeric equality).
    pub fn shacl_equals(&self, other: &Self) -> bool {
        if self == other {
            return true;
        }
        match (self, other) {
            (
                Self::Literal {
                    value: v1,
                    datatype: dt1,
                    lang: l1,
                },
                Self::Literal {
                    value: v2,
                    datatype: dt2,
                    lang: l2,
                },
            ) => {
                if let (Some(n1), Some(n2)) = (self.numeric_value(), other.numeric_value()) {
                    return (n1 - n2).abs() < 1e-12;
                }
                let norm_dt1 = dt1.as_deref().unwrap_or(XSD_STRING);
                let norm_dt2 = dt2.as_deref().unwrap_or(XSD_STRING);
                v1 == v2 && norm_dt1 == norm_dt2 && l1 == l2
            }
            _ => false,
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub struct Triple {
    pub subject: Term,
    pub predicate: String,
    pub object: Term,
}

impl Triple {
    pub fn new(subject: Term, predicate: impl Into<String>, object: Term) -> Self {
        Self {
            subject,
            predicate: predicate.into(),
            object,
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub enum NodeKind {
    Iri,
    BlankNode,
    Literal,
    BlankNodeOrIri,
    BlankNodeOrLiteral,
    IriOrLiteral,
}

impl NodeKind {
    pub fn matches(&self, term: &Term) -> bool {
        match self {
            Self::Iri => matches!(term, Term::Iri(_)),
            Self::BlankNode => matches!(term, Term::BNode(_)),
            Self::Literal => matches!(term, Term::Literal { .. }),
            Self::BlankNodeOrIri => matches!(term, Term::BNode(_) | Term::Iri(_)),
            Self::BlankNodeOrLiteral => matches!(term, Term::BNode(_) | Term::Literal { .. }),
            Self::IriOrLiteral => matches!(term, Term::Iri(_) | Term::Literal { .. }),
        }
    }
}

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct TBoxSpec {
    pub tbox_triple_count: usize,
    pub sub_class_edges: Vec<(String, String)>,
    pub sub_property_edges: Vec<(String, String)>,
    pub inverse_pairs: Vec<(String, String)>,
    pub symmetric_props: Vec<String>,
    pub transitive_props: Vec<String>,
    pub domains: Vec<(String, String)>,
    pub ranges: Vec<(String, String)>,
    pub disjoint_pairs: Vec<(String, String)>,
    pub irreflexive_props: Vec<String>,
    pub namespaces: Vec<(String, String)>,
}

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct ShaclPropertyConstraint {
    pub path: Vec<String>,
    pub compact_path: String,
    pub min_count: Option<usize>,
    pub max_count: Option<usize>,
    pub required_class: Option<String>,
    pub has_value: Option<Term>,
    pub min_inclusive: Option<f64>,
    pub max_inclusive: Option<f64>,
    pub min_exclusive: Option<f64>,
    pub max_exclusive: Option<f64>,
    pub in_values: Option<Vec<Term>>,
    pub datatype: Option<String>,
    pub node_kind: Option<NodeKind>,
    pub not_classes: Vec<String>,
    pub pattern: Option<String>,
    pub or_branches: Option<Vec<ShaclPropertyConstraint>>,
    pub message: Option<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ShaclNodeShape {
    pub shape_iri: String,
    pub target_classes: Vec<String>,
    pub properties: Vec<ShaclPropertyConstraint>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ViolationItem {
    pub path: String,
    pub offending_value: String,
    pub message: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ValidationOutcome {
    pub conforms: bool,
    pub owl_inferred_triples: usize,
    pub elapsed_ms: f64,
    pub inconsistent_entities: Vec<String>,
    pub violations: Vec<ViolationItem>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum KernelError {
    LimitExceeded(String),
    InvalidInput(String),
}

impl std::fmt::Display for KernelError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::LimitExceeded(msg) | Self::InvalidInput(msg) => write!(f, "{msg}"),
        }
    }
}

impl std::error::Error for KernelError {}
