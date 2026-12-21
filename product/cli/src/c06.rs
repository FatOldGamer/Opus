//! C06 records live bindings, including *all* candidates on refusal.
//! The analytical oracle below belongs only to the test adapter.
use opus_features::{History, Part, Steps, build};
use opus_kernel::{NamedPorts, Occt, Operation, RefId, Status};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::collections::BTreeMap;

type Result<T> = std::result::Result<T, Box<dyn std::error::Error>>;
type Witness = [f64; 5];

#[derive(Deserialize)]
struct Simple {
    stock: Vec<[f64; 2]>,
    height: f64,
    edited: Vec<[f64; 2]>,
    operation: String,
    anchor: String,
    hole: [f64; 3],
}

#[derive(Deserialize)]
struct Corpus {
    documents: Vec<Value>,
    mutations: Vec<Mutation>,
}

#[derive(Deserialize)]
struct Mutation {
    document_index: usize,
    edited_document: Value,
    cut: Option<Cut>,
    references: Vec<String>,
    primary_reference: String,
}

#[derive(Deserialize)]
struct Cut {
    x: f64,
    y: f64,
    diameter: f64,
}

fn cut(steps: &mut Steps, [x, y, diameter]: [f64; 3]) {
    steps.push((
        "Cut".into(),
        Operation::Holes {
            centers: vec![[x, y]],
            diameter,
            depth: None,
        },
    ));
}

fn document(input: &Value) -> Result<Steps> {
    serde_json::from_value::<Part>(input.clone())?
        .steps()?
        .into_linear()
}

fn ports(history: &History) -> Result<NamedPorts> {
    Ok(history.output().ok_or("c06.missing_output")?.ports()?)
}

#[derive(Serialize)]
struct Check {
    mutation: usize,
    reference: String,
    primary: bool,
    status: &'static str,
    indices: Vec<[usize; 2]>,
    witness: Vec<Witness>,
    cached_witness: Vec<Witness>,
    expected_status: &'static str,
    expected_witness: Vec<Witness>,
}

impl Check {
    fn observe(
        mutation: usize,
        key: &str,
        primary: bool,
        old: &NamedPorts,
        new: &History,
        expected: oracle::Expected,
    ) -> Result<Self> {
        let captured = RefId::capture(key, old).ok_or("c06.initial_binding")?;
        let actual = captured.resolve(&ports(new)?);
        // Read from the actual output indices: a wrong index paired with a
        // plausible descriptor must not pass the geometric oracle.
        let stage = new.output().ok_or("c06.missing_output")?;
        let witness = actual
            .indices
            .iter()
            .map(|&index| stage.witness(index))
            .collect::<std::result::Result<Vec<_>, _>>()?;
        let status = match actual.status {
            Status::Resolved => "resolved",
            Status::Missing => "missing",
            Status::Ambiguous => "ambiguous",
            Status::ProvenanceChanged => "provenance changed",
        };
        Ok(Self {
            mutation,
            reference: key.into(),
            primary,
            status,
            indices: actual.indices,
            witness,
            cached_witness: actual.witness,
            expected_status: expected.0,
            expected_witness: expected.1,
        })
    }

    fn mismatch(&self) -> bool {
        // Order of independent split descendants is not an identity guarantee.
        let mut got = self.witness.clone();
        let mut want = self.expected_witness.clone();
        for list in [&mut got, &mut want] {
            list.sort_by(|a, b| a[2].total_cmp(&b[2]));
        }
        self.status != self.expected_status
            || self.indices.len() != got.len()
            || self.witness != self.cached_witness
            || got.len() != want.len()
            || got
                .iter()
                .flatten()
                .zip(want.iter().flatten())
                .any(|(a, b)| !a.is_finite() || (a - b).abs() > 1e-8)
    }
}

fn simple(case: Simple) -> Result<Value> {
    if case.stock.len() != case.edited.len() || case.stock.len() > 26 {
        return Err("c06.unlabelled_vertices".into());
    }
    let names = (b'A'..=b'Z')
        .take(case.stock.len())
        .map(|n| char::from(n).to_string())
        .collect::<Vec<_>>();
    let stock = |profile: &[[f64; 2]]| {
        vec![(
            "Stock".into(),
            Operation::Extrude {
                entities: names.clone(),
                profile: profile.to_vec(),
                height: case.height,
            },
        )]
    };
    let before = build(&Occt, stock(&case.stock), None)?;
    let captured = ports(&before)?;
    let mut steps = stock(&case.edited);
    let cutter = match case.operation.as_str() {
        "hole" => {
            cut(&mut steps, case.hole);
            Some(case.hole)
        }
        "resize" => None,
        _ => return Err("c06.unsupported_edit".into()),
    };
    let after = build(&Occt, steps, Some(&before))?;
    let expected = oracle::edge((&names, &case.stock), (&names, &case.edited), cutter)?;
    let check = Check::observe(0, &case.anchor, true, &captured, &after, expected)?;
    if check.witness != check.cached_witness {
        return Err("c06.inconsistent_geometry".into());
    }
    let mut lengths = check.witness.iter().map(|w| w[1]).collect::<Vec<_>>();
    lengths.sort_by(f64::total_cmp);
    Ok(json!({"status":check.status, "lengths":lengths, "checks":[check]}))
}

pub fn run(input: Value) -> Result<Value> {
    if input.get("stock").is_some() {
        return simple(serde_json::from_value(input)?);
    }
    let corpus: Corpus = serde_json::from_value(input)?;
    let bases = corpus
        .documents
        .iter()
        .map(|d| build(&Occt, document(d)?, None))
        .collect::<Result<Vec<_>>>()?;
    let original_ports = bases.iter().map(ports).collect::<Result<Vec<_>>>()?;
    let mut checks = vec![];
    let mut statuses = BTreeMap::new();
    for (i, event) in corpus.mutations.iter().enumerate() {
        let before = bases.get(event.document_index).ok_or("c06.index")?;
        let mut steps = document(&event.edited_document)?;
        let cutter = event.cut.as_ref().map(|c| [c.x, c.y, c.diameter]);
        if let Some(hole) = cutter {
            cut(&mut steps, hole);
        }
        let after = build(&Occt, steps, Some(before))?;
        for key in &event.references {
            let expected = oracle::derive(
                &corpus.documents[event.document_index],
                &event.edited_document,
                key,
                cutter,
            )?;
            let check = Check::observe(
                i,
                key,
                *key == event.primary_reference,
                &original_ports[event.document_index],
                &after,
                expected,
            )?;
            if check.primary {
                *statuses.entry(check.status).or_insert(0usize) += 1;
            }
            checks.push(check);
        }
    }
    let violations = checks.iter().filter(|c| c.mismatch()).collect::<Vec<_>>();
    let silent = violations.iter().filter(|c| c.status == "resolved").count();
    Ok(
        json!({"statuses":statuses,"checks":checks,"reference_checks":checks.len(),
              "violations":violations,"oracle_mismatches":violations.len(),"silent_wrong_bindings":silent}),
    )
}

// Derive targets exclusively from the supplied vertices and cutter dimensions.
// No kernel, numbering, name table or contract expectation enters this module.
mod oracle {
    use super::{Result, Value, Witness};
    pub type Expected = (&'static str, Vec<Witness>);
    type Profile<'a> = (&'a [String], &'a [[f64; 2]]);

    fn corners(input: &Value) -> Result<(Vec<String>, Vec<[f64; 2]>)> {
        let names = serde_json::from_value::<Vec<String>>(input["profile"].clone())?;
        let points = input["sketch"]["points"].as_array().ok_or("c06.points")?;
        let coords = names
            .iter()
            .map(|name| -> Result<_> {
                let pt = points
                    .iter()
                    .find(|p| p["id"].as_str() == Some(name.as_str()))
                    .ok_or("c06.point")?;
                Ok([
                    pt["x"].as_f64().ok_or("c06.x")?,
                    pt["y"].as_f64().ok_or("c06.y")?,
                ])
            })
            .collect::<Result<_>>()?;
        Ok((names, coords))
    }

    fn front((ids, points): Profile<'_>) -> Result<([&str; 2], f64, f64, f64)> {
        let mut sides = (0..points.len())
            .filter_map(|i| {
                let j = (i + 1) % points.len();
                let [x, y] = points[i];
                let [z, h] = points[j];
                if y != h {
                    return None;
                }
                let mut pair = [ids[i].as_str(), ids[j].as_str()];
                pair.sort_unstable();
                Some((pair, x.min(z), x.max(z), y))
            })
            .collect::<Vec<_>>();
        sides.sort_by(|a, b| a.3.total_cmp(&b.3));
        sides
            .first()
            .copied()
            .ok_or_else(|| "c06.non_horizontal".into())
    }

    pub fn edge(
        before: Profile<'_>,
        edited: Profile<'_>,
        cut: Option<[f64; 3]>,
    ) -> Result<Expected> {
        let (pair, left, right, y) = front(edited)?;
        let witness = |a: f64, b: f64| [6., b - a, (a + b) * 0.5, y, 0.];
        if let Some([x, cy, d]) = cut {
            let (a, b) = (x - d * 0.5, x + d * 0.5);
            if !(cy == y && left < a && a < b && b < right) {
                return Err("c06.unsupported_cut".into());
            }
            return Ok(("ambiguous", vec![witness(left, a), witness(b, right)]));
        }
        let status = if pair == front(before)?.0 {
            "resolved"
        } else {
            "provenance changed"
        };
        Ok((status, vec![witness(left, right)]))
    }

    pub fn derive(
        before: &Value,
        edited: &Value,
        key: &str,
        cut: Option<[f64; 3]>,
    ) -> Result<Expected> {
        let (names, p) = corners(edited)?;
        let feature = &edited["features"][0];
        if feature["kind"] == "extrude" {
            let (ids, q) = corners(before)?;
            return edge((&ids, &q), (&names, &p), cut);
        }
        let angle = feature["values"]
            .as_array()
            .ok_or("c06.values")?
            .iter()
            .find(|kv| kv[0] == "angle_degrees")
            .and_then(|kv| kv[1].as_f64())
            .ok_or("c06.angle")?;
        let theta = angle.to_radians();
        let (sin, cos) = theta.sin_cos();
        if key == "end" {
            if angle == 360. {
                return Ok(("missing", vec![]));
            }
            // Signed polygon area and centroid, rotated around +Y.
            let (mut twice_area, mut mx, mut my) = (0., 0., 0.);
            for (a, b) in p.iter().zip(p.iter().cycle().skip(1)) {
                let w = a[0] * b[1] - b[0] * a[1];
                twice_area += w;
                mx += (a[0] + b[0]) * w;
                my += (a[1] + b[1]) * w;
            }
            let r = mx / (3. * twice_area);
            return Ok((
                "resolved",
                vec![[
                    4.,
                    twice_area.abs() / 2.,
                    r * cos,
                    my / (3. * twice_area),
                    -r * sin,
                ]],
            ));
        }
        let (first, last) = key
            .strip_prefix("swept:")
            .and_then(|s| s.split_once('→'))
            .ok_or("c06.sweep")?;
        let point = |s: &str| {
            names
                .iter()
                .position(|v| v == s)
                .map(|i| p[i])
                .ok_or("c06.vertex")
        };
        let [r, lo] = point(first)?;
        let [outer, hi] = point(last)?;
        if r != outer || r <= 0. {
            return Err("c06.non_cylindrical".into());
        }
        // Integrate the swept vertical segment over the supplied angle.
        Ok((
            "resolved",
            vec![[
                4.,
                r * theta * (hi - lo).abs(),
                r * sin / theta,
                (lo + hi) / 2.,
                r * (cos - 1.) / theta,
            ]],
        ))
    }
}
