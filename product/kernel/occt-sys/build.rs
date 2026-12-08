#![forbid(unsafe_code)]
use std::{env, path::PathBuf};

fn main() {
    println!("cargo:rerun-if-env-changed=OPUS_OCCT_SDK");
    println!("cargo:rerun-if-changed=../occt-shim/box.cpp");
    println!("cargo:rerun-if-changed=../occt-shim/box.h");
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
        .compile("opus_occt_shim");
    println!(
        "cargo:rustc-link-search=native={}",
        sdk.join("lib").display()
    );
    for name in ["TKPrim", "TKTopAlgo", "TKBRep", "TKMath", "TKernel"] {
        println!("cargo:rustc-link-lib=dylib={name}");
    }
}
