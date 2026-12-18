#![forbid(unsafe_code)]
//! A second kernel with no native shape. Its body represents just a rectangular
//! prism and the length removed by one 45-degree chamfer.
use opus_features::{History, Steps, build};
use opus_kernel::{
    Finish, Kernel, KernelError, KernelIdentity, Measurement, NamedPort, NamedPorts, Operation,
    Primitive, Provenance, RefId, ReferenceBody, Role, Status,
};
use std::rc::Rc;

const RIM: &str = "profile/service-rim";
struct Analytic;
struct Prism {
    // Deliberately neither Clone nor Send. Only the graph evidence may cross lanes.
    side: Rc<Provenance>,
    dimensions: [f64; 3],
    chamfer: f64,
}
impl ReferenceBody for Prism {
    fn identify_source(&mut self, id: &str) {
        Rc::make_mut(&mut self.side).feature = id.to_owned();
    }
    fn ports(&self) -> Result<NamedPorts, KernelError> {
        if self.chamfer > 0. {
            return Ok(NamedPorts::new());
        }
        Ok(NamedPorts::from([(
            RIM.to_owned(),
            NamedPort {
                indices: vec![[42, 0]],
                history: vec![],
                witness: vec![],
                provenance: vec![(*self.side).clone()],
                status: Status::Resolved,
            },
        )]))
    }
}
fn encode([w, d, h]: [f64; 3], chamfer: f64) -> Vec<u8> {
    [w, d, h, chamfer]
        .into_iter()
        .flat_map(f64::to_le_bytes)
        .collect()
}
impl Kernel for Analytic {
    type Body = Prism;
    fn identity(&self) -> KernelIdentity {
        KernelIdentity("analytic", "dimensions", 0)
    }
    fn box_brep(&self, d: [f64; 3]) -> Result<Vec<u8>, KernelError> {
        Ok(encode(d, 0.))
    }
    fn apply(&self, parent: Option<&Prism>, operation: &Operation) -> Result<Prism, KernelError> {
        match (parent, operation) {
            (
                None,
                Operation::Extrude {
                    entities,
                    profile,
                    height,
                },
            ) if profile.len() == 4 && entities.len() == 4 => Ok(Prism {
                side: Rc::new(Provenance {
                    feature: String::new(),
                    operation: Primitive::Extrude,
                    role: Role::Top,
                    entities: entities[..2].to_vec(),
                    lineage: Vec::new(),
                }),
                dimensions: [
                    profile[1][0] - profile[0][0],
                    profile[3][1] - profile[0][1],
                    *height,
                ],
                chamfer: 0.,
            }),
            (
                Some(p),
                Operation::Finish {
                    edge,
                    kind: Finish::Chamfer,
                    size,
                },
            ) => {
                let expected = p.pin(&RefId::from(RIM))?;
                if *edge != expected {
                    return Err(KernelError::OperationFailed);
                }
                Ok(Prism {
                    side: p.side.clone(),
                    dimensions: p.dimensions,
                    chamfer: *size,
                })
            }
            _ => Err(KernelError::OperationFailed),
        }
    }
    fn measure(&self, p: &Prism) -> Result<Measurement, KernelError> {
        let [w, d, h] = p.dimensions;
        let bevel = usize::from(p.chamfer > 0.);
        Ok(Measurement {
            volume: w * (d * h - p.chamfer.powi(2) / 2.),
            faces: 6 + bevel,
            edges: 12 + 3 * bevel,
            solids: 1,
            holes: vec![],
            valid: p.chamfer >= 0. && p.chamfer < d.min(h) && w > 0.,
        })
    }
    fn serialize(&self, p: &Prism) -> Result<Vec<u8>, KernelError> {
        Ok(encode(p.dimensions, p.chamfer))
    }
}

fn model(first: &str, size: f64) -> Steps {
    vec![
        (
            "base".into(),
            Operation::Extrude {
                entities: [first, "b", "c", "d"].map(str::to_string).to_vec(),
                profile: vec![[0., 0.], [8., 0.], [8., 4.], [0., 4.]],
                height: 3.,
            },
        ),
        (
            "bevel".into(),
            Operation::Finish {
                edge: RefId::from(RIM),
                kind: Finish::Chamfer,
                size,
            },
        ),
    ]
}

#[test]
fn foreign_body_flows_through_history_ports_and_incremental_build() {
    let old: History<Prism> = build(&Analytic, model("a", 1.), None).unwrap();
    let upstream = old.stage("base").unwrap().evidence(&Analytic).unwrap();
    assert_eq!(upstream.encoding, Analytic.identity());
    assert_eq!(upstream.names[RIM].provenance[0].feature, "base");
    assert_eq!(upstream.brep, Analytic.box_brep([8., 4., 3.]).unwrap());
    assert_eq!(Analytic.measure(old.output().unwrap()).unwrap().volume, 92.);
    let edit = build(&Analytic, model("a", 2.), Some(&old)).unwrap();
    assert_eq!(edit.recomputed, [1]);
    assert_eq!(edit.reused, [0]);
    assert_eq!(
        Analytic.measure(edit.output().unwrap()).unwrap().volume,
        80.
    );
    let same = build(&Analytic, model("a", 2.), Some(&edit)).unwrap();
    assert!(same.recomputed.is_empty());
    assert!(
        same.output()
            .unwrap()
            .evidence(&Analytic)
            .unwrap()
            .names
            .is_empty()
    );
}

#[test]
fn same_encoding_changed_provenance_blocks_a_foreign_kernel_finish() {
    let old = build(&Analytic, model("a", 1.), None).unwrap();
    let updated = model("replacement", 1.);
    let new = build(&Analytic, updated[..1].to_vec(), None).unwrap();
    let a = old.stage("base").unwrap().evidence(&Analytic).unwrap();
    let b = new.stage("base").unwrap().evidence(&Analytic).unwrap();
    assert_eq!(a.brep, b.brep);
    assert!(!a.equivalent(b));
    let err = build(&Analytic, updated, Some(&old)).err().unwrap();
    assert_eq!(err.to_string(), "kernel.Reference(ProvenanceChanged)");
    assert_eq!(Analytic.measure(old.output().unwrap()).unwrap().volume, 92.);
}
