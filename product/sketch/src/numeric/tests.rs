use super::*;
use crate::constraints::Point;

fn linear(id: impl Into<String>, terms: &[(usize, f64)], target: f64) -> Row {
    Row {
        id: id.into(),
        eq: Equation::Linear(terms.to_vec(), target),
    }
}

#[test]
fn scaled_pivots_coalesce_duplicates_and_keep_independent_directions() {
    let rows = [
        linear("a", &[(0, 1e-14), (1, 2e-14)], 0.),
        linear("b", &[(0, 2.), (1, 5.), (1, -1.)], 0.),
        linear("c", &[(0, -1.), (0, 1.)], 0.),
        linear("d", &[(0, 3e8), (1, -6e8)], 0.),
    ];
    let answer = solve(&rows, &[0., 0., 1.], None).unwrap();
    assert_eq!(answer.rank, 2);
}

#[test]
fn sparse_projection_preserves_the_centroid_and_minimum_motion() {
    let rows = [
        linear("x", &[(0, -1.), (2, 1.)], 2.),
        linear("y", &[(1, -1.), (3, 1.)], 1.),
        linear("k", &[(3, -1.), (4, 1.)], 1.),
    ];
    let answer = solve(&rows, &[0.; 5], None).unwrap();
    assert_eq!(answer.rank, 3);
    for (a, b) in answer.values.iter().zip([-1., -1., 1., 0., 1.]) {
        assert!((a - b).abs() < 1e-10);
    }
}

#[test]
fn drag_translates_every_point_of_a_long_free_chain() {
    let n = 2000;
    let mut rows = vec![];
    for i in 1..n {
        let j = 2 * i;
        rows.push(linear(format!("x{i}"), &[(j - 2, -1.), (j, 1.)], 2.));
        rows.push(linear(format!("y{i}"), &[(j - 1, -1.), (j + 1, 1.)], 1.));
    }
    let seed = vec![0.; 2 * n];
    let start = solve(&rows, &seed, None).unwrap();
    assert_eq!(start.rank, 2 * n - 2);
    let at = 2 * n - 2;
    let target = [start.values[at] + 12.5, start.values[at + 1] - 7.75];
    let answer = solve(&rows, &start.values, Some((at, target))).unwrap();
    assert_eq!(answer.rank, 2 * n - 2);
    for (point, original) in answer
        .values
        .chunks_exact(2)
        .zip(start.values.chunks_exact(2))
    {
        assert!((point[0] - original[0] - 12.5).abs() < 1e-6);
        assert!((point[1] - original[1] + 7.75).abs() < 1e-6);
    }
}

#[test]
fn contradiction_requires_every_coordinate_even_at_a_zero_partial() {
    let mut rows = vec![
        linear("origin", &[(0, 1.)], 0.),
        linear("origin", &[(1, 1.)], 0.),
        linear("x", &[(2, 1.)], 4.),
        Row {
            id: "distance".into(),
            eq: Equation::Distance([Point(0), Point(2)], 5.),
        },
    ];
    let seed = [0., 0., 4., 0.];
    // ∂distance/∂y is zero at the seed, but (4,±3) are feasible.
    assert!(!contradiction(&rows.iter().collect::<Rows>(), &seed).unwrap());
    rows.push(linear("y", &[(3, 1.)], 0.));
    let failure = solve(&rows, &seed, None).err().unwrap();
    assert_eq!(failure.code, "inconsistent");
    assert_eq!(failure.ids, ["distance", "origin", "x", "y"]);
}

#[test]
fn projecting_a_circle_handles_stationary_antipodes() {
    let rows = [
        linear("origin", &[(0, 1.)], 0.),
        linear("origin", &[(1, 1.)], 0.),
        Row {
            id: "distance".into(),
            eq: Equation::Distance([Point(0), Point(2)], 10.),
        },
    ];
    for target in [
        [-14., 0.],
        [6., 9.],
        [-5., 11.],
        [-9., -7.],
        [2., -14.],
        [16., 9.],
    ] {
        let answer = solve(&rows, &[0., 0., 10., 0.], Some((2, target))).unwrap();
        let d = target[0].hypot(target[1]);
        for (&point, t) in answer.values[2..].iter().zip(target) {
            assert!(
                (point - 10. * t / d).abs() <= 1e-6,
                "{point} vs {}",
                10. * t / d
            );
        }
    }
}

#[test]
fn dragging_one_of_many_spokes_preserves_all_other_radii() {
    let count = 500;
    let mut rows = vec![
        linear("origin", &[(0, 1.)], 0.),
        linear("origin", &[(1, 1.)], 0.),
    ];
    let mut seed = vec![0., 0.];
    for i in 1..count {
        let angle = std::f64::consts::TAU * (i as f64) / (count - 1) as f64;
        seed.extend([10.01 * angle.cos(), 10.01 * angle.sin()]);
        rows.push(Row {
            id: format!("r{i}"),
            eq: Equation::Distance([Point(0), Point(2 * i)], 10.),
        });
    }
    let solved = solve(&rows, &seed, None).unwrap();
    let at = 2 * (count - 1);
    for cursor in [[6., 8.], [9., 12.]] {
        let dragged = solve(&rows, &solved.values, Some((at, cursor))).unwrap();
        assert_eq!(dragged.rank, count + 1);
        assert!((dragged.values[at] - 6.).abs() <= 1e-6);
        assert!((dragged.values[at + 1] - 8.).abs() <= 1e-6);
        for (&a, &b) in dragged.values[..at].iter().zip(&solved.values) {
            assert!((a - b).abs() <= 1e-6);
        }
        assert!(dragged.residual <= 1e-10);
    }
}
