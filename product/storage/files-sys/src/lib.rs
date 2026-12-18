//! Windows file publication. No security descriptor crosses the FFI boundary.
#![cfg(windows)]
use std::{io, os::windows::ffi::OsStrExt, path::Path};

#[link(name = "kernel32")]
unsafe extern "system" {
    fn ReplaceFileW(
        target: *const u16,
        stage: *const u16,
        backup: *const u16,
        flags: u32,
        exclude: *mut std::ffi::c_void,
        reserved: *mut std::ffi::c_void,
    ) -> i32;
}

/// Preserve the original DACL. Failure to merge it is an error.
pub fn replace(target: &Path, stage: &Path) -> io::Result<()> {
    fn wide(p: &Path) -> io::Result<Vec<u16>> {
        let mut v: Vec<_> = p.as_os_str().encode_wide().collect();
        if v.contains(&0) {
            return Err(io::ErrorKind::InvalidInput.into());
        }
        v.push(0);
        Ok(v)
    }
    let a = wide(target)?;
    let b = wide(stage)?;
    // SAFETY: both UTF-16 paths remain live and terminated during this
    // synchronous call. No backup path, optional pointers or ignore flags.
    if unsafe {
        ReplaceFileW(
            a.as_ptr(),
            b.as_ptr(),
            std::ptr::null(),
            0,
            std::ptr::null_mut(),
            std::ptr::null_mut(),
        )
    } == 0
    {
        return Err(io::Error::last_os_error());
    }
    Ok(())
}
