#![forbid(unsafe_code)]
//! One fresh A/A arm. Timed sections include the public Snapshot, not its checks.
use opus_sketch::solver::{Geometry, Relation, Session, Snapshot};
use serde_json::{Value, json};
use std::time::Instant;

fn key(i: usize) -> String {
    format!("P{i:04}")
}

fn fixture(n: usize, chain: bool) -> Geometry {
    let mut g = Geometry::default();
    for i in 0..n {
        let id = key(i);
        let x = i as f64;
        let xy = if chain {
            [
                2. * x + if i % 2 == 0 { 0.25 } else { -0.25 },
                x + if i % 2 == 0 { -0.125 } else { 0.125 },
            ]
        } else if i == 0 {
            [0., 0.]
        } else {
            // The final ray is horizontal. The remaining spokes start at distinct angles.
            let (s, c) = (std::f64::consts::TAU * (i + 1) as f64 / n as f64).sin_cos();
            [10.25 * c, 10.25 * s]
        };
        g.points.insert(id.clone(), xy);
        if i == 0 {
            if !chain {
                g.constraints.push(Relation(
                    Some("anchor".into()),
                    "fix".into(),
                    vec![id],
                    Value::Null,
                ))
            }
        } else if chain {
            for (kind, d) in [("distance_x", 2.), ("distance_y", 1.)] {
                g.constraints.push(Relation(
                    Some(format!("{kind}{i}")),
                    kind.into(),
                    vec![key(i - 1), id.clone()],
                    json!(d),
                ))
            }
        } else {
            g.constraints.push(Relation(
                Some(format!("ray{i}")),
                "distance".into(),
                vec![key(0), id],
                json!(10.),
            ))
        }
    }
    g
}
fn inspect(a: &Snapshot, n: usize, chain: bool, drag: bool) -> Value {
    let mut worst = 0_f64;
    for i in 0..n {
        let x = i as f64;
        let p = if chain {
            let (dx, dy) = if drag { (3., -4.) } else { (0., 0.) };
            [2. * x + dx, x + dy]
        } else if i == 0 {
            [0., 0.]
        } else if drag && i + 1 == n {
            [6., 8.]
        } else {
            let (s, c) = (std::f64::consts::TAU * (i + 1) as f64 / n as f64).sin_cos();
            [10. * c, 10. * s]
        };
        let [u, v] = a.positions_mm[&key(i)];
        assert!(u.is_finite() && v.is_finite());
        worst = worst.max((u - p[0]).hypot(v - p[1]));
    }
    json!({"rank":a.rank,"dof":a.dof,"redundant":a.redundant_rows,"residual":a.max_residual,
       "islands":a.executed_islands.iter().map(Vec::len).collect::<Vec<_>>(),
       "positions":a.positions_mm.len(),"max_mm":worst,"last":a.positions_mm[&key(n-1)]})
}

fn run(name: &str, n: usize) -> Value {
    let chain = match name {
        "chain" => true,
        "spokes" => false,
        _ => panic!("unknown fixture"),
    };
    let mut session = Session::new(fixture(n, chain)).unwrap();
    let last = key(n - 1);
    let cursor = if chain {
        [2. * (n - 1) as f64 + 3., (n - 1) as f64 - 4.]
    } else {
        [9., 12.]
    };
    let start = Instant::now();
    let solved = session.solve().unwrap();
    let solve_ns = start.elapsed().as_nanos();
    let start = Instant::now();
    let dragged = session.drag(&last, cursor).unwrap();
    let drag_ns = start.elapsed().as_nanos();
    json!({"shape":name,"n":n,"solve_ns":solve_ns,"drag_ns":drag_ns,
    "solve":inspect(&solved,n,chain,false),"drag":inspect(&dragged,n,chain,true)})
}
fn main() {
    let mut rows = vec![];
    for arg in std::env::args().skip(1) {
        let (name, size) = arg.split_once('/').unwrap();
        let n = size.parse().unwrap();
        let warm = run(name, n);
        let sample = run(name, n);
        rows.push(json!({"warm":warm,"sample":sample}));
    }
    println!("{}", json!({"pid":std::process::id(),"trials":rows}));
}
