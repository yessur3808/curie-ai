use crate::model::Store;
use std::{
    fs::{self, File},
    io::Write,
    os::unix::fs::{DirBuilderExt, OpenOptionsExt},
    path::{Path, PathBuf},
};

pub fn today() -> i32 {
    // Map the local calendar day to a stable ordinal even across DST transitions.
    unsafe {
        let now = libc::time(std::ptr::null_mut());
        let mut local = std::mem::zeroed();
        libc::localtime_r(&now, &mut local);
        (now + local.tm_gmtoff).div_euclid(86400) as i32
    }
}
pub fn directory() -> PathBuf {
    std::env::var_os("TOKENRAIL_HOME")
        .map(PathBuf::from)
        .unwrap_or_else(|| {
            PathBuf::from(std::env::var_os("HOME").expect("Missing HOME"))
                .join("Library/Application Support/TokenRail")
        })
}

pub fn read(dir: &Path) -> Result<Store, String> {
    match fs::read(dir.join("usage.json")) {
        Ok(data) => serde_json::from_slice(&data).map_err(|e| format!("Invalid usage file: {e}")),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(Store::default()),
        Err(e) => Err(e.to_string()),
    }
}

pub fn update(
    dir: &Path,
    change: impl FnOnce(&mut Store) -> Result<(), String>,
) -> Result<Store, String> {
    let err = |e: std::io::Error| e.to_string();
    fs::DirBuilder::new()
        .recursive(true)
        .mode(0o700)
        .create(dir)
        .map_err(err)?;
    let lock = File::options()
        .mode(0o600)
        .create(true)
        .append(true)
        .open(dir.join("lock"))
        .map_err(err)?;
    lock.lock().map_err(err)?;
    let mut data = read(dir)?;
    change(&mut data)?;
    let temp = dir.join("usage.tmp");
    let mut out = File::options()
        .write(true)
        .create(true)
        .truncate(true)
        .mode(0o600)
        .open(&temp)
        .map_err(err)?;
    out.write_all(&serde_json::to_vec(&data).map_err(|e| e.to_string())?)
        .map_err(err)?;
    out.sync_all().map_err(err)?;
    fs::rename(&temp, dir.join("usage.json")).map_err(err)?;
    Ok(data)
}
