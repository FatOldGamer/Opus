use std::{env, path::PathBuf};

fn main() {
    let directory = PathBuf::from(env::var_os("OPUS_OWNER_KERNEL_DIR").expect("Provide the compiled OCCT shim directory"));
    assert!(directory.is_absolute() && directory.join("opus_owner_kernel.lib").is_file());
    println!("cargo::rerun-if-env-changed=OPUS_OWNER_KERNEL_DIR");
    println!("cargo::rerun-if-changed={}", directory.join("opus_owner_kernel.lib").display());
    println!("cargo::rustc-link-search=native={}", directory.display());
    println!("cargo::rustc-link-lib=dylib=opus_owner_kernel");
}
