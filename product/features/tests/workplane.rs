#![forbid(unsafe_code)]
use opus_core::{Expression, evaluate};
use opus_features::placement::{PlacementError, Support};
use opus_kernel::{Finish, Kernel, Occt, Operation, RefId, Status};
use serde_json::{Value, json};

#[test]
fn registered_support_rechecks_identity_units_and_direction() {
    let mut stock = Occt
        .apply(
            None,
            &Operation::Extrude {
                profile: vec![[0., 0.], [40., 0.], [40., 24.], [0., 24.]],
                entities: ["A", "B", "C", "D"].map(String::from).to_vec(),
                height: 20.,
            },
        )
        .unwrap();
    stock.identify_source("block");
    let original = Occt.serialize(&stock).unwrap();
    let ports = stock.ports().unwrap();
    let pin = stock.pin(&RefId::from("top")).unwrap();
    let plane = json!({
        "kind":"registered","name":"opus.work-plane","version":1,"id":"datum",
        "reference":pin,"datum_mm":[2.,3.,7.],"x_direction":[3.,4.,18.],
        "distance":"-D/2","reverse":false
    });
    let convert = |v: &Value| serde_json::from_value::<Support>(v.clone()).unwrap();
    let values = evaluate(&[("D".into(), Expression::Text("6 mm".into()))]).unwrap();
    let frame = convert(&plane)
        .frame_with_values(Some(&stock), &values)
        .unwrap();
    assert_eq!(frame.world([0.; 2]), [2., 3., 17.]);
    let x = frame.world([5., 0.]);
    assert!(
        x.into_iter()
            .zip([5., 7., 17.])
            .all(|(a, b)| (a - b).abs() <= 1e-10)
    );
    assert!(
        matches!(convert(&plane).frame(Some(&stock)),Err(PlacementError::Parameter(e)) if e.code=="parameter.unknown")
    );
    for (field, wrong) in [
        ("version", json!(2)),
        ("name", json!("vendor.other")),
        ("id", json!("")),
        ("x_direction", json!([0, 0, 1])),
        ("distance", json!("3 deg")),
        ("reference", json!("top")),
    ] {
        let mut v = plane.clone();
        v[field] = wrong;
        if let Ok(p) = serde_json::from_value::<Support>(v.clone()) {
            assert!(p.frame_with_values(Some(&stock), &values).is_err(), "{v}");
        }
    }
    let split = Occt
        .apply(Some(&stock), &Operation::Bisect { x: 14. })
        .unwrap();
    assert!(matches!(
        convert(&plane).frame_with_values(Some(&split), &values),
        Err(PlacementError::Reference(Status::Ambiguous))
    ));
    let edge = stock.pin(&RefId::from("front_bottom")).unwrap();
    let after = Occt
        .apply(
            Some(&stock),
            &Operation::Finish {
                edge,
                kind: Finish::Chamfer,
                size: 0.5,
            },
        )
        .unwrap();
    assert_eq!(
        convert(&plane)
            .frame_with_values(Some(&after), &values)
            .unwrap()
            .world([0.; 2]),
        [2., 3., 17.]
    );
    assert_eq!(Occt.serialize(&stock).unwrap(), original);
    assert_eq!(stock.ports().unwrap(), ports);
}
