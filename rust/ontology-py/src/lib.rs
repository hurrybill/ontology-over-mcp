use ontology_core::{
    KernelError, RustOntologyKernel, ShaclNodeShape, TBoxSpec, Term, Triple,
};
use pyo3::create_exception;
use pyo3::exceptions::{PyException, PyValueError};
use pyo3::prelude::*;

create_exception!(ontology_over_mcp_rs, RustLimitError, PyException);

/// Lightweight FFI tuple encoding for RDF triples across the Python/Rust boundary:
/// `(subject_kind, subject_value, predicate_iri, object_kind, object_value, object_datatype, object_lang)`
/// where `kind` is `"u"` (IRI), `"b"` (BNode), or `"l"` (Literal).
type PyTriple = (
    String,
    String,
    String,
    String,
    String,
    Option<String>,
    Option<String>,
);

type PyValidationResult = (
    bool,
    usize,
    f64,
    Vec<String>,
    Vec<(String, String, String)>,
);

fn decode_term(
    kind: &str,
    val: String,
    datatype: Option<String>,
    lang: Option<String>,
) -> PyResult<Term> {
    match kind {
        "u" => Ok(Term::Iri(val)),
        "b" => Ok(Term::BNode(val)),
        "l" => Ok(Term::Literal {
            value: val,
            datatype,
            lang,
        }),
        other => Err(PyValueError::new_err(format!(
            "Unsupported RDF term kind tag {other:?}; expected 'u', 'b', or 'l'."
        ))),
    }
}

fn encode_term(term: &Term) -> (String, String, Option<String>, Option<String>) {
    match term {
        Term::Iri(s) => ("u".to_string(), s.clone(), None, None),
        Term::BNode(b) => ("b".to_string(), b.clone(), None, None),
        Term::Literal {
            value,
            datatype,
            lang,
        } => ("l".to_string(), value.clone(), datatype.clone(), lang.clone()),
    }
}

fn decode_triples(raw: Vec<PyTriple>) -> PyResult<Vec<Triple>> {
    let mut out = Vec::with_capacity(raw.len());
    for (sk, sv, p, ok, ov, odt, olang) in raw {
        let subj = decode_term(&sk, sv, None, None)?;
        let obj = decode_term(&ok, ov, odt, olang)?;
        out.push(Triple::new(subj, p, obj));
    }
    Ok(out)
}

fn encode_triples(triples: Vec<Triple>) -> Vec<PyTriple> {
    triples
        .into_iter()
        .map(|tr| {
            let (sk, sv, _, _) = encode_term(&tr.subject);
            let (ok, ov, odt, olang) = encode_term(&tr.object);
            (sk, sv, tr.predicate, ok, ov, odt, olang)
        })
        .collect()
}

fn map_kernel_error(err: KernelError) -> PyErr {
    match err {
        KernelError::LimitExceeded(msg) => RustLimitError::new_err(msg),
        KernelError::InvalidInput(msg) => PyValueError::new_err(msg),
    }
}

#[pyclass(frozen)]
pub struct CompiledRustKernel {
    inner: RustOntologyKernel,
}

#[pymethods]
impl CompiledRustKernel {
    #[new]
    fn from_json(tbox_json: &str, shapes_json: &str) -> PyResult<Self> {
        let tbox: TBoxSpec = serde_json::from_str(tbox_json)
            .map_err(|e| PyValueError::new_err(format!("Invalid tbox_json: {e}")))?;
        let shapes: Vec<ShaclNodeShape> = serde_json::from_str(shapes_json)
            .map_err(|e| PyValueError::new_err(format!("Invalid shapes_json: {e}")))?;
        let inner = RustOntologyKernel::new(tbox, shapes).map_err(map_kernel_error)?;
        Ok(Self { inner })
    }

    fn expand_closure(
        &self,
        py: Python<'_>,
        abox_triples: Vec<PyTriple>,
        max_inferred_triples: usize,
        max_timeout_ms: u64,
    ) -> PyResult<Vec<PyTriple>> {
        let decoded = decode_triples(abox_triples)?;
        let res = py.allow_threads(|| {
            self.inner
                .expand_closure(&decoded, max_inferred_triples, max_timeout_ms)
        });
        let inferred = res.map_err(map_kernel_error)?;
        Ok(encode_triples(inferred))
    }

    #[allow(clippy::too_many_arguments)]
    fn validate_invocation(
        &self,
        py: Python<'_>,
        abox_triples: Vec<PyTriple>,
        invocation_triples: Vec<PyTriple>,
        invocation_class: &str,
        target_shape_iri: &str,
        entity_prefix: &str,
        locale: &str,
        max_inferred_triples: usize,
        max_timeout_ms: u64,
    ) -> PyResult<PyValidationResult> {
        let abox = decode_triples(abox_triples)?;
        let inv = decode_triples(invocation_triples)?;
        let inv_cls = invocation_class.to_string();
        let shape_iri = target_shape_iri.to_string();
        let ent_pfx = entity_prefix.to_string();
        let loc = locale.to_string();

        let outcome = py
            .allow_threads(|| {
                self.inner.validate_invocation(
                    &abox,
                    &inv,
                    &inv_cls,
                    &shape_iri,
                    &ent_pfx,
                    &loc,
                    max_inferred_triples,
                    max_timeout_ms,
                )
            })
            .map_err(map_kernel_error)?;

        let violations = outcome
            .violations
            .into_iter()
            .map(|v| (v.path, v.offending_value, v.message))
            .collect();

        Ok((
            outcome.conforms,
            outcome.owl_inferred_triples,
            outcome.elapsed_ms,
            outcome.inconsistent_entities,
            violations,
        ))
    }

    fn kernel_info(&self) -> (String, bool, usize, usize) {
        (
            env!("CARGO_PKG_VERSION").to_string(),
            true,
            self.inner.superclass_count(),
            self.inner.shape_count(),
        )
    }
}

#[pyfunction]
fn backend_version() -> &'static str {
    env!("CARGO_PKG_VERSION")
}

#[pymodule]
fn ontology_over_mcp_rs(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<CompiledRustKernel>()?;
    m.add("RustLimitError", m.py().get_type::<RustLimitError>())?;
    m.add_function(wrap_pyfunction!(backend_version, m)?)?;
    Ok(())
}
