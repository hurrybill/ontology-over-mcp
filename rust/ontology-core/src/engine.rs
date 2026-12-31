use std::collections::{HashMap, HashSet, VecDeque};
use std::time::Instant;

use regex::Regex;

use crate::model::{
    KernelError, ShaclNodeShape, ShaclPropertyConstraint, TBoxSpec, Term, Triple,
    ValidationOutcome, ViolationItem, CALL_NS_PREFIX, OWL_NOTHING, RDF_TYPE, XSD_STRING,
};

const TBOX_SKIP_PREDICATES: &[&str] = &[
    "http://www.w3.org/2000/01/rdf-schema#subClassOf",
    "http://www.w3.org/2000/01/rdf-schema#subPropertyOf",
    "http://www.w3.org/2000/01/rdf-schema#domain",
    "http://www.w3.org/2000/01/rdf-schema#range",
    "http://www.w3.org/2000/01/rdf-schema#label",
    "http://www.w3.org/2000/01/rdf-schema#comment",
    "http://www.w3.org/2002/07/owl#inverseOf",
    "http://www.w3.org/2002/07/owl#equivalentClass",
    "http://www.w3.org/2002/07/owl#equivalentProperty",
    "http://www.w3.org/2002/07/owl#disjointWith",
    "http://www.w3.org/2002/07/owl#members",
    "http://www.w3.org/2002/07/owl#imports",
    "http://www.w3.org/1999/02/22-rdf-syntax-ns#first",
    "http://www.w3.org/1999/02/22-rdf-syntax-ns#rest",
];

fn transitive_closure(edges: &[(String, String)]) -> HashMap<String, Vec<String>> {
    let mut adj: HashMap<String, HashSet<String>> = HashMap::new();
    for (a, b) in edges {
        adj.entry(a.clone()).or_default().insert(b.clone());
    }
    let mut out: HashMap<String, Vec<String>> = HashMap::new();
    for node in adj.keys() {
        let mut visited: HashSet<String> = HashSet::new();
        let mut stack: Vec<String> = adj
            .get(node)
            .map(|s| s.iter().cloned().collect())
            .unwrap_or_default();
        while let Some(curr) = stack.pop() {
            if &curr == node || !visited.insert(curr.clone()) {
                continue;
            }
            if let Some(nexts) = adj.get(&curr) {
                for nxt in nexts {
                    if !visited.contains(nxt) {
                        stack.push(nxt.clone());
                    }
                }
            }
        }
        if !visited.is_empty() {
            let mut list: Vec<String> = visited.into_iter().collect();
            list.sort();
            out.insert(node.clone(), list);
        }
    }
    out
}

#[derive(Debug, Clone)]
struct CompiledConstraint {
    spec: ShaclPropertyConstraint,
    compiled_pattern: Option<Regex>,
    or_branches: Option<Vec<CompiledConstraint>>,
}

impl CompiledConstraint {
    fn compile(spec: ShaclPropertyConstraint) -> Result<Self, KernelError> {
        let compiled_pattern = match &spec.pattern {
            Some(pat) => Some(Regex::new(pat).map_err(|e| {
                KernelError::InvalidInput(format!("Invalid sh:pattern regex {pat:?}: {e}"))
            })?),
            None => None,
        };
        let or_branches = match &spec.or_branches {
            Some(branches) => {
                let mut compiled = Vec::with_capacity(branches.len());
                for b in branches {
                    compiled.push(Self::compile(b.clone())?);
                }
                Some(compiled)
            }
            None => None,
        };
        Ok(Self {
            spec,
            compiled_pattern,
            or_branches,
        })
    }
}

#[derive(Debug, Clone)]
struct CompiledNodeShape {
    shape_iri: String,
    target_classes: Vec<String>,
    properties: Vec<CompiledConstraint>,
}

/// Immutable, `Send + Sync` compiled OWL 2 RL + SHACL Core engine.
/// Designed to run completely free of the Python GIL (via PyO3 `py.detach`)
/// and equally reusable from Rust services, WASM, or C-ABI bindings.
#[derive(Debug, Clone)]
pub struct RustOntologyKernel {
    tbox_triple_count: usize,
    superclasses: HashMap<String, Vec<String>>,
    superproperties: HashMap<String, Vec<String>>,
    inverses: HashMap<String, Vec<String>>,
    symmetric_props: HashSet<String>,
    transitive_props: HashSet<String>,
    domains: HashMap<String, Vec<String>>,
    ranges: HashMap<String, Vec<String>>,
    disjoint_pairs: Vec<(String, String)>,
    irreflexive_props: HashSet<String>,
    shapes: Vec<CompiledNodeShape>,
    /// Sorted longest-URI-first so prefix compaction matches the most specific namespace.
    namespaces: Vec<(String, String)>,
}

impl RustOntologyKernel {
    pub fn new(tbox: TBoxSpec, shapes: Vec<ShaclNodeShape>) -> Result<Self, KernelError> {
        let superclasses = transitive_closure(&tbox.sub_class_edges);
        let superproperties = transitive_closure(&tbox.sub_property_edges);

        let mut inv_map: HashMap<String, HashSet<String>> = HashMap::new();
        for (a, b) in &tbox.inverse_pairs {
            inv_map.entry(a.clone()).or_default().insert(b.clone());
            inv_map.entry(b.clone()).or_default().insert(a.clone());
        }
        let inverses: HashMap<String, Vec<String>> = inv_map
            .into_iter()
            .map(|(k, v)| {
                let mut sorted: Vec<String> = v.into_iter().collect();
                sorted.sort();
                (k, sorted)
            })
            .collect();

        let mut raw_domains: HashMap<String, HashSet<String>> = HashMap::new();
        for (prop, cls) in &tbox.domains {
            let entry = raw_domains.entry(prop.clone()).or_default();
            entry.insert(cls.clone());
            if let Some(sups) = superclasses.get(cls) {
                for sup in sups {
                    entry.insert(sup.clone());
                }
            }
        }
        let domains: HashMap<String, Vec<String>> = raw_domains
            .into_iter()
            .map(|(k, v)| (k, v.into_iter().collect()))
            .collect();

        let mut raw_ranges: HashMap<String, HashSet<String>> = HashMap::new();
        for (prop, cls) in &tbox.ranges {
            let entry = raw_ranges.entry(prop.clone()).or_default();
            entry.insert(cls.clone());
            if let Some(sups) = superclasses.get(cls) {
                for sup in sups {
                    entry.insert(sup.clone());
                }
            }
        }
        let ranges: HashMap<String, Vec<String>> = raw_ranges
            .into_iter()
            .map(|(k, v)| (k, v.into_iter().collect()))
            .collect();

        let mut compiled_shapes = Vec::with_capacity(shapes.len());
        for s in shapes {
            let mut props = Vec::with_capacity(s.properties.len());
            for p in s.properties {
                props.push(CompiledConstraint::compile(p)?);
            }
            compiled_shapes.push(CompiledNodeShape {
                shape_iri: s.shape_iri,
                target_classes: s.target_classes,
                properties: props,
            });
        }

        let mut namespaces = tbox.namespaces;
        namespaces.sort_by(|a, b| b.1.len().cmp(&a.1.len()));

        let mut disjoint_pairs = tbox.disjoint_pairs;
        disjoint_pairs.sort();
        disjoint_pairs.dedup();

        Ok(Self {
            tbox_triple_count: tbox.tbox_triple_count,
            superclasses,
            superproperties,
            inverses,
            symmetric_props: tbox.symmetric_props.into_iter().collect(),
            transitive_props: tbox.transitive_props.into_iter().collect(),
            domains,
            ranges,
            disjoint_pairs,
            irreflexive_props: tbox.irreflexive_props.into_iter().collect(),
            shapes: compiled_shapes,
            namespaces,
        })
    }

    pub fn shape_count(&self) -> usize {
        self.shapes.len()
    }

    pub fn superclass_count(&self) -> usize {
        self.superclasses.len()
    }

    pub fn compact_term(&self, term: &Term, entity_prefix: &str) -> String {
        match term {
            Term::Iri(s) => {
                if let Some(rest) = s.strip_prefix(entity_prefix) {
                    return format!("inst:{rest}");
                }
                if let Some(rest) = s.strip_prefix(CALL_NS_PREFIX) {
                    return format!("call:{rest}");
                }
                for (pfx, uri) in &self.namespaces {
                    if let Some(local) = s.strip_prefix(uri.as_str()) {
                        if !local.is_empty() && !local.contains('/') && !local.contains('#') {
                            return format!("{pfx}:{local}");
                        }
                    }
                }
                s.clone()
            }
            Term::BNode(b) => format!("_:{b}"),
            Term::Literal { value, .. } => value.clone(),
        }
    }

    /// Expand OWL 2 RL incremental closure over `abox_triples`, returning only the newly
    /// inferred triples while enforcing triple-count and wall-clock timeout safety limits.
    pub fn expand_closure(
        &self,
        abox_triples: &[Triple],
        max_inferred_triples: usize,
        max_timeout_ms: u64,
    ) -> Result<Vec<Triple>, KernelError> {
        let start = Instant::now();
        let state = self.run_closure_internal(
            abox_triples,
            &[],
            max_inferred_triples,
            max_timeout_ms,
            start,
        )?;
        Ok(state.inferred)
    }

    fn run_closure_internal(
        &self,
        abox_triples: &[Triple],
        extra_triples: &[Triple],
        max_inferred_triples: usize,
        max_timeout_ms: u64,
        start: Instant,
    ) -> Result<ClosureState, KernelError> {
        let mut existing: HashSet<Triple> =
            HashSet::with_capacity(abox_triples.len() + extra_triples.len() + 16);
        for t in abox_triples.iter().chain(extra_triples.iter()) {
            existing.insert(t.clone());
        }

        let base_total = self.tbox_triple_count + existing.len();
        if base_total > max_inferred_triples {
            return Err(KernelError::LimitExceeded(format!(
                "OWL 2 RL closure expanded to {base_total} triples, exceeding safety cap {max_inferred_triples}."
            )));
        }

        let mut inferred: HashSet<Triple> = HashSet::new();
        let mut prop_queue: VecDeque<(Term, String, Term)> = VecDeque::new();
        let mut prop_seen: HashSet<(Term, String, Term)> = HashSet::new();
        let mut out_trans: HashMap<String, HashMap<Term, HashSet<Term>>> = HashMap::new();
        let mut in_trans: HashMap<String, HashMap<Term, HashSet<Term>>> = HashMap::new();
        let mut type_seeds: Vec<(Term, String)> = Vec::new();

        for t in &existing {
            if t.predicate == RDF_TYPE {
                if let Some(cls_iri) = t.object.as_iri() {
                    type_seeds.push((t.subject.clone(), cls_iri.to_string()));
                }
            } else if !TBOX_SKIP_PREDICATES.contains(&t.predicate.as_str()) {
                let edge = (t.subject.clone(), t.predicate.clone(), t.object.clone());
                if prop_seen.insert(edge.clone()) {
                    if self.transitive_props.contains(&t.predicate) {
                        out_trans
                            .entry(t.predicate.clone())
                            .or_default()
                            .entry(t.subject.clone())
                            .or_default()
                            .insert(t.object.clone());
                        in_trans
                            .entry(t.predicate.clone())
                            .or_default()
                            .entry(t.object.clone())
                            .or_default()
                            .insert(t.subject.clone());
                    }
                    prop_queue.push_back(edge);
                }
            }
        }

        // Phase 1: Property fixpoint (subPropertyOf, inverseOf, SymmetricProperty, TransitiveProperty)
        let mut iters: usize = 0;
        while let Some((s_node, p_iri, o_node)) = prop_queue.pop_front() {
            iters += 1;
            if (iters & 255) == 0 {
                let elapsed_ms = start.elapsed().as_secs_f64() * 1000.0;
                if elapsed_ms > max_timeout_ms as f64 {
                    return Err(KernelError::LimitExceeded(format!(
                        "OWL 2 RL closure exceeded timeout budget ({elapsed_ms:.1}ms > {max_timeout_ms}ms)."
                    )));
                }
            }

            let mut candidates: Vec<(Term, String, Term)> = Vec::new();

            if let Some(sup_props) = self.superproperties.get(&p_iri) {
                for sp in sup_props {
                    candidates.push((s_node.clone(), sp.clone(), o_node.clone()));
                }
            }

            if o_node.is_resource() {
                if let Some(inv_props) = self.inverses.get(&p_iri) {
                    for inv_p in inv_props {
                        candidates.push((o_node.clone(), inv_p.clone(), s_node.clone()));
                    }
                }
                if self.symmetric_props.contains(&p_iri) {
                    candidates.push((o_node.clone(), p_iri.clone(), s_node.clone()));
                }
            }

            if self.transitive_props.contains(&p_iri) {
                if let Some(preds_of_s) = in_trans.get(&p_iri).and_then(|m| m.get(&s_node)) {
                    for u in preds_of_s {
                        candidates.push((u.clone(), p_iri.clone(), o_node.clone()));
                    }
                }
                if let Some(succs_of_o) = out_trans.get(&p_iri).and_then(|m| m.get(&o_node)) {
                    for v in succs_of_o {
                        candidates.push((s_node.clone(), p_iri.clone(), v.clone()));
                    }
                }
            }

            for (ns, np, no) in candidates {
                let edge = (ns.clone(), np.clone(), no.clone());
                if !prop_seen.insert(edge.clone()) {
                    continue;
                }
                let tr = Triple::new(ns.clone(), np.clone(), no.clone());
                if !existing.contains(&tr) {
                    inferred.insert(tr);
                    if base_total + inferred.len() > max_inferred_triples {
                        return Err(KernelError::LimitExceeded(format!(
                            "OWL 2 RL closure expanded to {} triples, exceeding safety cap {max_inferred_triples}.",
                            base_total + inferred.len()
                        )));
                    }
                }
                if self.transitive_props.contains(&np) {
                    out_trans
                        .entry(np.clone())
                        .or_default()
                        .entry(ns)
                        .or_default()
                        .insert(no.clone());
                    in_trans
                        .entry(np)
                        .or_default()
                        .entry(no)
                        .or_default()
                        .insert(edge.0.clone());
                }
                prop_queue.push_back(edge);
            }
        }

        // Phase 2: Domain / Range + Class hierarchy transitive closure
        let mut add_type = |subj: &Term, cls_iri: &str| -> Result<(), KernelError> {
            let tr = Triple::new(subj.clone(), RDF_TYPE, Term::iri(cls_iri));
            if !existing.contains(&tr) && inferred.insert(tr) {
                if base_total + inferred.len() > max_inferred_triples {
                    return Err(KernelError::LimitExceeded(format!(
                        "OWL 2 RL closure expanded to {} triples, exceeding safety cap {max_inferred_triples}.",
                        base_total + inferred.len()
                    )));
                }
            }
            Ok(())
        };

        if !self.domains.is_empty() || !self.ranges.is_empty() {
            for (s_node, p_iri, o_node) in &prop_seen {
                if let Some(dom_clss) = self.domains.get(p_iri) {
                    for c in dom_clss {
                        add_type(s_node, c)?;
                    }
                }
                if o_node.is_resource() {
                    if let Some(rng_clss) = self.ranges.get(p_iri) {
                        for c in rng_clss {
                            add_type(o_node, c)?;
                        }
                    }
                }
            }
        }

        for (subj, cls_iri) in &type_seeds {
            if let Some(sups) = self.superclasses.get(cls_iri) {
                for sup in sups {
                    add_type(subj, sup)?;
                }
            }
        }

        let elapsed_ms = start.elapsed().as_secs_f64() * 1000.0;
        if elapsed_ms > max_timeout_ms as f64 {
            return Err(KernelError::LimitExceeded(format!(
                "OWL 2 RL closure exceeded timeout budget ({elapsed_ms:.1}ms > {max_timeout_ms}ms)."
            )));
        }

        // Build fast indexed views over existing + inferred for O(1) inconsistency + SHACL lookup
        let mut types_by_subject: HashMap<Term, HashSet<String>> = HashMap::new();
        let mut subjects_by_type: HashMap<String, Vec<Term>> = HashMap::new();
        let mut out_adj: HashMap<Term, HashMap<String, Vec<Term>>> = HashMap::new();
        let mut irreflexive_conflicts: HashSet<Term> = HashSet::new();

        for tr in existing.iter().chain(inferred.iter()) {
            if tr.predicate == RDF_TYPE {
                if let Some(cls_iri) = tr.object.as_iri() {
                    let cls_str = cls_iri.to_string();
                    if types_by_subject
                        .entry(tr.subject.clone())
                        .or_default()
                        .insert(cls_str.clone())
                    {
                        subjects_by_type
                            .entry(cls_str)
                            .or_default()
                            .push(tr.subject.clone());
                    }
                }
            } else {
                if self.irreflexive_props.contains(&tr.predicate) && tr.subject == tr.object {
                    irreflexive_conflicts.insert(tr.subject.clone());
                }
                out_adj
                    .entry(tr.subject.clone())
                    .or_default()
                    .entry(tr.predicate.clone())
                    .or_default()
                    .push(tr.object.clone());
            }
        }

        Ok(ClosureState {
            inferred: inferred.into_iter().collect(),
            types_by_subject,
            subjects_by_type,
            out_adj,
            irreflexive_conflicts,
        })
    }

    pub fn validate_invocation(
        &self,
        abox_triples: &[Triple],
        invocation_triples: &[Triple],
        invocation_class: &str,
        target_shape_iri: &str,
        entity_prefix: &str,
        locale: &str,
        max_inferred_triples: usize,
        max_timeout_ms: u64,
    ) -> Result<ValidationOutcome, KernelError> {
        let shape_bound = self.shapes.iter().any(|s| {
            s.shape_iri == target_shape_iri
                && s.target_classes.iter().any(|c| c == invocation_class)
        });
        if !shape_bound {
            return Err(KernelError::InvalidInput(format!(
                "Missing sh:targetClass binding for shape {target_shape_iri}"
            )));
        }

        let start = Instant::now();
        let state = self.run_closure_internal(
            abox_triples,
            invocation_triples,
            max_inferred_triples,
            max_timeout_ms,
            start,
        )?;
        let inferred_count = state.inferred.len();

        // 1. OWL consistency detection (owl:Nothing, owl:disjointWith / AllDisjointClasses, owl:IrreflexiveProperty)
        let mut inconsistent_set: HashSet<String> = HashSet::new();
        if let Some(nothing_insts) = state.subjects_by_type.get(OWL_NOTHING) {
            for s in nothing_insts {
                if matches!(s, Term::Iri(_)) {
                    inconsistent_set.insert(self.compact_term(s, entity_prefix));
                }
            }
        }
        for (c1, c2) in &self.disjoint_pairs {
            if let (Some(insts1), Some(insts2)) = (
                state.subjects_by_type.get(c1),
                state.subjects_by_type.get(c2),
            ) {
                let set2: HashSet<&Term> = insts2.iter().collect();
                for s in insts1 {
                    if matches!(s, Term::Iri(_)) && set2.contains(s) {
                        inconsistent_set.insert(self.compact_term(s, entity_prefix));
                    }
                }
            }
        }
        for s in &state.irreflexive_conflicts {
            if matches!(s, Term::Iri(_)) {
                inconsistent_set.insert(self.compact_term(s, entity_prefix));
            }
        }
        let mut inconsistent_entities: Vec<String> = inconsistent_set.into_iter().collect();
        inconsistent_entities.sort();

        // 2. W3C SHACL Core evaluation across all compiled NodeShapes targeting active focus nodes
        let missing_label = if locale == "en" {
            "Missing"
        } else {
            "缺失 (Missing)"
        };
        let default_msg = if locale == "en" {
            "SHACL closed-world precondition not satisfied"
        } else {
            "未满足 SHACL 闭世界契约"
        };

        let mut violations: Vec<ViolationItem> = Vec::new();
        for shape in &self.shapes {
            let mut focus_nodes: Vec<Term> = Vec::new();
            let mut seen_focus: HashSet<Term> = HashSet::new();
            for tc in &shape.target_classes {
                if let Some(nodes) = state.subjects_by_type.get(tc) {
                    for n in nodes {
                        if seen_focus.insert(n.clone()) {
                            focus_nodes.push(n.clone());
                        }
                    }
                }
            }
            if focus_nodes.is_empty() {
                continue;
            }
            for focus in &focus_nodes {
                for prop_c in &shape.properties {
                    self.eval_property_constraint(
                        focus,
                        prop_c,
                        &state,
                        entity_prefix,
                        missing_label,
                        default_msg,
                        &mut violations,
                    );
                }
            }
        }

        let elapsed_total_ms = start.elapsed().as_secs_f64() * 1000.0;
        if elapsed_total_ms > max_timeout_ms as f64 {
            return Err(KernelError::LimitExceeded(format!(
                "Total reasoning and SHACL validation exceeded timeout budget ({elapsed_total_ms:.1}ms > {max_timeout_ms}ms)."
            )));
        }

        violations.sort_by(|a, b| a.message.cmp(&b.message).then(a.path.cmp(&b.path)));
        let conforms = violations.is_empty() && inconsistent_entities.is_empty();

        Ok(ValidationOutcome {
            conforms,
            owl_inferred_triples: inferred_count,
            elapsed_ms: (elapsed_total_ms * 100.0).round() / 100.0,
            inconsistent_entities,
            violations,
        })
    }

    fn traverse_path(&self, focus: &Term, path: &[String], state: &ClosureState) -> Vec<Term> {
        let mut frontier: Vec<Term> = vec![focus.clone()];
        for pred in path {
            let mut next_frontier: Vec<Term> = Vec::new();
            let mut seen: HashSet<Term> = HashSet::new();
            for node in &frontier {
                if pred == RDF_TYPE {
                    if let Some(clss) = state.types_by_subject.get(node) {
                        for c in clss {
                            let t = Term::iri(c.clone());
                            if seen.insert(t.clone()) {
                                next_frontier.push(t);
                            }
                        }
                    }
                } else if let Some(objs) = state.out_adj.get(node).and_then(|m| m.get(pred)) {
                    for o in objs {
                        if seen.insert(o.clone()) {
                            next_frontier.push(o.clone());
                        }
                    }
                }
            }
            frontier = next_frontier;
            if frontier.is_empty() {
                break;
            }
        }
        frontier
    }

    fn value_matches_branch(&self, val: &Term, branch: &CompiledConstraint, state: &ClosureState) -> bool {
        let c = &branch.spec;
        if let Some(req_cls) = &c.required_class {
            let has_type = state
                .types_by_subject
                .get(val)
                .map(|s| s.contains(req_cls))
                .unwrap_or(false);
            if !has_type {
                return false;
            }
        }
        for forbidden_cls in &c.not_classes {
            let has_forbidden = state
                .types_by_subject
                .get(val)
                .map(|s| s.contains(forbidden_cls))
                .unwrap_or(false);
            if has_forbidden {
                return false;
            }
        }
        if let Some(nk) = &c.node_kind {
            if !nk.matches(val) {
                return false;
            }
        }
        if let Some(dt) = &c.datatype {
            match val {
                Term::Literal { datatype, .. } => {
                    if datatype.as_deref().unwrap_or(XSD_STRING) != dt.as_str() {
                        return false;
                    }
                }
                _ => return false,
            }
        }
        if let Some(in_vals) = &c.in_values {
            if !in_vals.iter().any(|allowed| val.shacl_equals(allowed)) {
                return false;
            }
        }
        if let Some(re) = &branch.compiled_pattern {
            let text = match val {
                Term::Literal { value, .. } => value.as_str(),
                Term::Iri(s) => s.as_str(),
                Term::BNode(_) => return false,
            };
            if !re.is_match(text) {
                return false;
            }
        }
        if c.min_inclusive.is_some()
            || c.max_inclusive.is_some()
            || c.min_exclusive.is_some()
            || c.max_exclusive.is_some()
        {
            let Some(num) = val.numeric_value() else {
                return false;
            };
            if let Some(lo) = c.min_inclusive {
                if num < lo {
                    return false;
                }
            }
            if let Some(hi) = c.max_inclusive {
                if num > hi {
                    return false;
                }
            }
            if let Some(lo) = c.min_exclusive {
                if num <= lo {
                    return false;
                }
            }
            if let Some(hi) = c.max_exclusive {
                if num >= hi {
                    return false;
                }
            }
        }
        true
    }

    #[allow(clippy::too_many_arguments)]
    fn eval_property_constraint(
        &self,
        focus: &Term,
        constraint: &CompiledConstraint,
        state: &ClosureState,
        entity_prefix: &str,
        missing_label: &str,
        default_msg: &str,
        out_violations: &mut Vec<ViolationItem>,
    ) {
        let c = &constraint.spec;
        let values = self.traverse_path(focus, &c.path, state);
        let msg = c.message.as_deref().unwrap_or(default_msg);
        let path_str = if c.compact_path.is_empty() {
            "(root)"
        } else {
            c.compact_path.as_str()
        };

        // 1. Cardinality: sh:minCount / sh:maxCount
        if let Some(min_c) = c.min_count {
            if values.len() < min_c {
                out_violations.push(ViolationItem {
                    path: path_str.to_string(),
                    offending_value: missing_label.to_string(),
                    message: msg.to_string(),
                });
            }
        }
        if let Some(max_c) = c.max_count {
            if values.len() > max_c {
                out_violations.push(ViolationItem {
                    path: path_str.to_string(),
                    offending_value: self.compact_term(focus, entity_prefix),
                    message: msg.to_string(),
                });
            }
        }

        // 2. Existential value check: sh:hasValue (requires >= 1 matching value)
        if let Some(expected) = &c.has_value {
            let matched = values.iter().any(|v| v.shacl_equals(expected));
            if !matched {
                let offending = values
                    .first()
                    .map(|v| self.compact_term(v, entity_prefix))
                    .unwrap_or_else(|| missing_label.to_string());
                out_violations.push(ViolationItem {
                    path: path_str.to_string(),
                    offending_value: offending,
                    message: msg.to_string(),
                });
            }
        }

        // 3. Per-value constraints (only fire on actual value nodes per W3C SHACL Core)
        for val in &values {
            if let Some(req_cls) = &c.required_class {
                let ok = state
                    .types_by_subject
                    .get(val)
                    .map(|s| s.contains(req_cls))
                    .unwrap_or(false);
                if !ok {
                    out_violations.push(ViolationItem {
                        path: path_str.to_string(),
                        offending_value: self.compact_term(val, entity_prefix),
                        message: msg.to_string(),
                    });
                }
            }

            for forbidden_cls in &c.not_classes {
                let has_forbidden = state
                    .types_by_subject
                    .get(val)
                    .map(|s| s.contains(forbidden_cls))
                    .unwrap_or(false);
                if has_forbidden {
                    out_violations.push(ViolationItem {
                        path: path_str.to_string(),
                        offending_value: self.compact_term(val, entity_prefix),
                        message: msg.to_string(),
                    });
                }
            }

            if let Some(nk) = &c.node_kind {
                if !nk.matches(val) {
                    out_violations.push(ViolationItem {
                        path: path_str.to_string(),
                        offending_value: self.compact_term(val, entity_prefix),
                        message: msg.to_string(),
                    });
                }
            }

            if let Some(dt) = &c.datatype {
                let ok = match val {
                    Term::Literal { datatype, .. } => {
                        datatype.as_deref().unwrap_or(XSD_STRING) == dt.as_str()
                    }
                    _ => false,
                };
                if !ok {
                    out_violations.push(ViolationItem {
                        path: path_str.to_string(),
                        offending_value: self.compact_term(val, entity_prefix),
                        message: msg.to_string(),
                    });
                }
            }

            if let Some(in_vals) = &c.in_values {
                if !in_vals.iter().any(|allowed| val.shacl_equals(allowed)) {
                    out_violations.push(ViolationItem {
                        path: path_str.to_string(),
                        offending_value: self.compact_term(val, entity_prefix),
                        message: msg.to_string(),
                    });
                }
            }

            if let Some(re) = &constraint.compiled_pattern {
                let ok = match val {
                    Term::Literal { value, .. } => re.is_match(value),
                    Term::Iri(s) => re.is_match(s),
                    Term::BNode(_) => false,
                };
                if !ok {
                    out_violations.push(ViolationItem {
                        path: path_str.to_string(),
                        offending_value: self.compact_term(val, entity_prefix),
                        message: msg.to_string(),
                    });
                }
            }

            if c.min_inclusive.is_some()
                || c.max_inclusive.is_some()
                || c.min_exclusive.is_some()
                || c.max_exclusive.is_some()
            {
                let mut range_ok = true;
                match val.numeric_value() {
                    None => range_ok = false,
                    Some(num) => {
                        if let Some(lo) = c.min_inclusive {
                            if num < lo {
                                range_ok = false;
                            }
                        }
                        if let Some(hi) = c.max_inclusive {
                            if num > hi {
                                range_ok = false;
                            }
                        }
                        if let Some(lo) = c.min_exclusive {
                            if num <= lo {
                                range_ok = false;
                            }
                        }
                        if let Some(hi) = c.max_exclusive {
                            if num >= hi {
                                range_ok = false;
                            }
                        }
                    }
                }
                if !range_ok {
                    out_violations.push(ViolationItem {
                        path: path_str.to_string(),
                        offending_value: self.compact_term(val, entity_prefix),
                        message: msg.to_string(),
                    });
                }
            }

            if let Some(branches) = &constraint.or_branches {
                if !branches
                    .iter()
                    .any(|b| self.value_matches_branch(val, b, state))
                {
                    out_violations.push(ViolationItem {
                        path: path_str.to_string(),
                        offending_value: self.compact_term(val, entity_prefix),
                        message: msg.to_string(),
                    });
                }
            }
        }
    }
}

struct ClosureState {
    inferred: Vec<Triple>,
    types_by_subject: HashMap<Term, HashSet<String>>,
    subjects_by_type: HashMap<String, Vec<Term>>,
    out_adj: HashMap<Term, HashMap<String, Vec<Term>>>,
    irreflexive_conflicts: HashSet<Term>,
}
