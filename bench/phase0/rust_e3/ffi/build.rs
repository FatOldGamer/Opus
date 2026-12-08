use std::{env, path::PathBuf};

fn main() {
    let path = PathBuf::from(env::var_os("OPUS_E3_KERNEL").expect("Provide the E3 native shim directory"));
    assert!(path.is_absolute() && path.join("opus_e3_kernel.lib").is_file());
    println!("cargo::rerun-if-env-changed=OPUS_E3_KERNEL");
    println!("cargo::rerun-if-changed={}", path.join("opus_e3_kernel.lib").display());
    println!("cargo::rustc-link-search=native={}", path.display());
    println!("cargo::rustc-link-lib=dylib=opus_e3_kernel");
}
