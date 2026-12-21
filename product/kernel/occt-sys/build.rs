#![forbid(unsafe_code)]
use std::{env, path::PathBuf};

fn main() {
    println!("cargo:rerun-if-env-changed=OPUS_OCCT_SDK");
    println!("cargo:rerun-if-changed=../occt-shim/box.cpp");
    println!("cargo:rerun-if-changed=../occt-shim/box.h");
    println!("cargo:rerun-if-changed=../occt-shim/part.cpp");
    println!("cargo:rerun-if-changed=../occt-shim/isolated.hxx");
    println!("cargo:rerun-if-changed=../occt-shim/transport.hxx");
    println!("cargo:rerun-if-changed=../occt-shim/topology.hxx");
    println!("cargo:rerun-if-changed=../occt-shim/path.hxx");
    println!("cargo:rerun-if-changed=../occt-shim/loft.hxx");
    println!("cargo:rerun-if-changed=../occt-shim/hollow.hxx");
    println!("cargo:rerun-if-changed=../occt-shim/draft.hxx");
    println!("cargo:rerun-if-changed=../occt-shim/offset.hxx");
    println!("cargo:rerun-if-changed=../occt-shim/face_hole.hxx");
    println!("cargo:rerun-if-changed=../occt-shim/finish_edges.hxx");
    println!("cargo:rerun-if-changed=../occt-shim/volume.hxx");
    println!("cargo:rerun-if-changed=../occt-shim/part.h");
    println!("cargo:rerun-if-changed=../occt-shim/worker.h");
    println!("cargo:rerun-if-changed=../occt-shim/worker.cpp");
    let sdk = PathBuf::from(
        env::var_os("OPUS_OCCT_SDK").expect("Set OPUS_OCCT_SDK to the OCCT 8.0.1 SDK"),
    );
    let include = sdk.join("include");
    println!(
        "cargo:rerun-if-changed={}",
        include.join("Standard_Version.hxx").display()
    );
    cc::Build::new()
        .cpp(true)
        .std("c++20")
        .flag_if_supported("/EHsc")
        .include(include)
        .file("../occt-shim/box.cpp")
        .file("../occt-shim/part.cpp")
        .file("../occt-shim/worker.cpp")
        .compile("opus_occt_shim");
    println!(
        "cargo:rustc-link-search=native={}",
        sdk.join("lib").display()
    );
    for name in [
        "TKOffset",
        "TKFillet",
        "TKBool",
        "TKBO",
        "TKPrim",
        "TKTopAlgo",
        "TKGeomAlgo",
        "TKBRep",
        "TKGeomBase",
        "TKG3d",
        "TKG2d",
        "TKMath",
        "TKernel",
    ] {
        println!("cargo:rustc-link-lib=dylib={name}");
    }
}
