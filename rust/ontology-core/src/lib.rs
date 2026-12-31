#![forbid(unsafe_code)]

pub mod engine;
pub mod model;

pub use engine::RustOntologyKernel;
pub use model::{
    KernelError, NodeKind, ShaclNodeShape, ShaclPropertyConstraint, TBoxSpec, Term, Triple,
    ValidationOutcome, ViolationItem, CALL_NS_PREFIX, OWL_NOTHING, RDF_TYPE, XSD_DECIMAL,
    XSD_DOUBLE, XSD_FLOAT, XSD_INTEGER, XSD_STRING,
};

#[cfg(test)]
mod tests {
    use super::*;

    const MFG: &str = "http://example.org/ontology-over-mcp/manufacturing#";
    const ENT: &str = "urn:mcp:session:entity:";

    fn build_mfg_kernel() -> RustOntologyKernel {
        let tbox = TBoxSpec {
            tbox_triple_count: 32,
            sub_class_edges: vec![
                (
                    format!("{MFG}HighVoltageActuator"),
                    format!("{MFG}ProductionEquipment"),
                ),
                (
                    format!("{MFG}ServoTighteningController"),
                    format!("{MFG}HighVoltageActuator"),
                ),
                (
                    format!("{MFG}Workstation"),
                    format!("{MFG}SpatialLocation"),
                ),
                (
                    format!("{MFG}ActiveSafetyLock"),
                    format!("{MFG}SafetyLock"),
                ),
            ],
            inverse_pairs: vec![(
                format!("{MFG}locksEquipment"),
                format!("{MFG}hasActiveLock"),
            )],
            disjoint_pairs: vec![(
                format!("{MFG}SpatialLocation"),
                format!("{MFG}ProductionEquipment"),
            )],
            namespaces: vec![("mfg".to_string(), MFG.to_string())],
            ..Default::default()
        };

        let reset_shape = ShaclNodeShape {
            shape_iri: format!("{MFG}ResetFirmwarePreconditionShape"),
            target_classes: vec![format!("{MFG}ResetFirmwareInvocation")],
            properties: vec![
                ShaclPropertyConstraint {
                    path: vec![format!("{MFG}targetDevice")],
                    compact_path: "mfg:targetDevice".to_string(),
                    min_count: Some(1),
                    required_class: Some(format!("{MFG}HighVoltageActuator")),
                    message: Some("Target device must be HighVoltageActuator".to_string()),
                    ..Default::default()
                },
                ShaclPropertyConstraint {
                    path: vec![
                        format!("{MFG}targetDevice"),
                        format!("{MFG}operatingState"),
                    ],
                    compact_path: "mfg:targetDevice -> mfg:operatingState".to_string(),
                    has_value: Some(Term::literal("STOPPED", Some(XSD_STRING.to_string()), None)),
                    message: Some("Device must be STOPPED".to_string()),
                    ..Default::default()
                },
                ShaclPropertyConstraint {
                    path: vec![format!("{MFG}targetDevice"), format!("{MFG}hasActiveLock")],
                    compact_path: "mfg:targetDevice -> mfg:hasActiveLock".to_string(),
                    min_count: Some(1),
                    required_class: Some(format!("{MFG}ActiveSafetyLock")),
                    message: Some("Device needs ActiveSafetyLock".to_string()),
                    ..Default::default()
                },
                ShaclPropertyConstraint {
                    path: vec![format!("{MFG}targetTorqueNm")],
                    compact_path: "mfg:targetTorqueNm".to_string(),
                    min_count: Some(1),
                    min_inclusive: Some(20.0),
                    max_inclusive: Some(120.0),
                    message: Some("Torque must be in [20, 120]".to_string()),
                    ..Default::default()
                },
            ],
        };

        RustOntologyKernel::new(tbox, vec![reset_shape]).expect("valid kernel")
    }

    #[test]
    fn mfg_precondition_blocks_then_passes_with_subclass_and_inverse() {
        let kernel = build_mfg_kernel();
        let call = Term::iri(format!("{CALL_NS_PREFIX}c1"));
        let dev = Term::iri(format!("{ENT}TC-402"));
        let lock = Term::iri(format!("{ENT}LOTO-TC-402-01"));

        let inv_bad = vec![
            Triple::new(
                call.clone(),
                RDF_TYPE,
                Term::iri(format!("{MFG}ResetFirmwareInvocation")),
            ),
            Triple::new(call.clone(), format!("{MFG}targetDevice"), dev.clone()),
            Triple::new(
                call.clone(),
                format!("{MFG}targetTorqueNm"),
                Term::literal("185.0", Some(XSD_DECIMAL.to_string()), None),
            ),
        ];

        // Empty ABox -> 4 violations
        let rep_bad = kernel
            .validate_invocation(
                &[],
                &inv_bad,
                &format!("{MFG}ResetFirmwareInvocation"),
                &format!("{MFG}ResetFirmwarePreconditionShape"),
                ENT,
                "en",
                50_000,
                2_000,
            )
            .expect("validation runs");
        assert!(!rep_bad.conforms);
        assert_eq!(rep_bad.violations.len(), 4);

        // Full valid ABox (ServoTighteningController -> HighVoltageActuator, locksEquipment <-> hasActiveLock)
        let abox = vec![
            Triple::new(
                dev.clone(),
                RDF_TYPE,
                Term::iri(format!("{MFG}ServoTighteningController")),
            ),
            Triple::new(
                dev.clone(),
                format!("{MFG}operatingState"),
                Term::literal("STOPPED", Some(XSD_STRING.to_string()), None),
            ),
            Triple::new(
                lock.clone(),
                RDF_TYPE,
                Term::iri(format!("{MFG}ActiveSafetyLock")),
            ),
            Triple::new(lock, format!("{MFG}locksEquipment"), dev.clone()),
        ];
        let inv_ok = vec![
            Triple::new(
                call.clone(),
                RDF_TYPE,
                Term::iri(format!("{MFG}ResetFirmwareInvocation")),
            ),
            Triple::new(call.clone(), format!("{MFG}targetDevice"), dev),
            Triple::new(
                call,
                format!("{MFG}targetTorqueNm"),
                Term::literal("85.0", Some(XSD_DECIMAL.to_string()), None),
            ),
        ];
        let rep_ok = kernel
            .validate_invocation(
                &abox,
                &inv_ok,
                &format!("{MFG}ResetFirmwareInvocation"),
                &format!("{MFG}ResetFirmwarePreconditionShape"),
                ENT,
                "en",
                50_000,
                2_000,
            )
            .expect("validation runs");
        assert!(rep_ok.conforms, "unexpected violations: {:?}", rep_ok.violations);
        assert!(rep_ok.owl_inferred_triples >= 3);
    }

    #[test]
    fn detects_disjoint_irreflexive_not_class_and_triple_cap() {
        let kernel = build_mfg_kernel();
        let dev = Term::iri(format!("{ENT}TC-402"));
        let lock = Term::iri(format!("{ENT}LOTO-1"));
        let call = Term::iri(format!("{CALL_NS_PREFIX}c2"));

        let disjoint_abox = vec![
            Triple::new(
                dev.clone(),
                RDF_TYPE,
                Term::iri(format!("{MFG}ServoTighteningController")),
            ),
            Triple::new(
                dev.clone(),
                RDF_TYPE,
                Term::iri(format!("{MFG}Workstation")),
            ),
            Triple::new(
                dev.clone(),
                format!("{MFG}operatingState"),
                Term::literal("STOPPED", Some(XSD_STRING.to_string()), None),
            ),
            Triple::new(
                lock.clone(),
                RDF_TYPE,
                Term::iri(format!("{MFG}ActiveSafetyLock")),
            ),
            Triple::new(lock, format!("{MFG}locksEquipment"), dev.clone()),
        ];
        let inv_ok = vec![
            Triple::new(
                call.clone(),
                RDF_TYPE,
                Term::iri(format!("{MFG}ResetFirmwareInvocation")),
            ),
            Triple::new(call.clone(), format!("{MFG}targetDevice"), dev),
            Triple::new(
                call,
                format!("{MFG}targetTorqueNm"),
                Term::literal("85.0", Some(XSD_DECIMAL.to_string()), None),
            ),
        ];
        let rep = kernel
            .validate_invocation(
                &disjoint_abox,
                &inv_ok,
                &format!("{MFG}ResetFirmwareInvocation"),
                &format!("{MFG}ResetFirmwarePreconditionShape"),
                ENT,
                "en",
                50_000,
                2_000,
            )
            .expect("runs");
        assert!(!rep.conforms);
        assert_eq!(rep.inconsistent_entities, vec!["inst:TC-402"]);

        // Triple cap enforcement
        let err = kernel
            .validate_invocation(
                &disjoint_abox,
                &inv_ok,
                &format!("{MFG}ResetFirmwareInvocation"),
                &format!("{MFG}ResetFirmwarePreconditionShape"),
                ENT,
                "en",
                10,
                2_000,
            )
            .expect_err("must exceed triple cap");
        assert!(matches!(err, KernelError::LimitExceeded(_)));
    }

    #[test]
    fn shacl_not_class_and_transitive_symmetric_closure() {
        let ex = "http://example.org/k8s#";
        let tbox = TBoxSpec {
            tbox_triple_count: 10,
            sub_class_edges: vec![(format!("{ex}ControlPlaneNode"), format!("{ex}ClusterNode"))],
            symmetric_props: vec![format!("{ex}peer")],
            transitive_props: vec![format!("{ex}dependsOn")],
            irreflexive_props: vec![format!("{ex}dependsOn")],
            namespaces: vec![("k8s".to_string(), ex.to_string())],
            ..Default::default()
        };
        let shape = ShaclNodeShape {
            shape_iri: format!("{ex}DrainShape"),
            target_classes: vec![format!("{ex}DrainInv")],
            properties: vec![ShaclPropertyConstraint {
                path: vec![format!("{ex}targetNode")],
                compact_path: "k8s:targetNode".to_string(),
                min_count: Some(1),
                not_classes: vec![format!("{ex}ControlPlaneNode")],
                message: Some("Cannot drain ControlPlaneNode".to_string()),
                ..Default::default()
            }],
        };
        let kernel = RustOntologyKernel::new(tbox, vec![shape]).unwrap();
        let cp = Term::iri(format!("{ENT}cp-1"));
        let w1 = Term::iri(format!("{ENT}w-1"));
        let w2 = Term::iri(format!("{ENT}w-2"));
        let call = Term::iri(format!("{CALL_NS_PREFIX}k1"));

        let abox = vec![
            Triple::new(cp.clone(), RDF_TYPE, Term::iri(format!("{ex}ControlPlaneNode"))),
            Triple::new(w1.clone(), format!("{ex}peer"), w2.clone()),
            Triple::new(w1.clone(), format!("{ex}dependsOn"), w2.clone()),
            Triple::new(w2.clone(), format!("{ex}dependsOn"), w1.clone()), // cycle -> transitive self-loop -> irreflexive conflict!
        ];
        let inv = vec![
            Triple::new(call.clone(), RDF_TYPE, Term::iri(format!("{ex}DrainInv"))),
            Triple::new(call, format!("{ex}targetNode"), cp),
        ];
        let rep = kernel
            .validate_invocation(
                &abox,
                &inv,
                &format!("{ex}DrainInv"),
                &format!("{ex}DrainShape"),
                ENT,
                "en",
                50_000,
                2_000,
            )
            .unwrap();
        assert!(!rep.conforms);
        assert_eq!(rep.violations.len(), 1);
        assert_eq!(rep.violations[0].offending_value, "inst:cp-1");
        assert!(rep.inconsistent_entities.contains(&"inst:w-1".to_string()));
        assert!(rep.inconsistent_entities.contains(&"inst:w-2".to_string()));
    }
}
