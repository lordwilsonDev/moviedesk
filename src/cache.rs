// Cache keys, receipt parsing, and atomic publication helpers.
use crate::sha256::{file_sha256, sha256_hex};
use std::fs;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};

static TEMP_COUNTER: AtomicU64 = AtomicU64::new(0);

pub fn cache_key_picture(
    tool_tag: &str,
    seconds: u32,
    pan: &str,
    sky_sha256: &str,
    front_sha256: &str,
) -> String {
    let material = format!(
        "picture|v0.2.0|height=2160|fps=24|codec=libsvtav1|preset=11|crf=42|gop=24|lp=2|seconds={seconds}|pan={pan}|sky={sky_sha256}|front={front_sha256}|tool={tool_tag}"
    );
    sha256_hex(material.as_bytes())
}

pub fn cache_key_sound(tool_tag: &str, seconds: u32, tone_sha256: &str) -> String {
    let material = format!(
        "sound|v0.2.0|seconds={seconds}|sample_rate=48000|channels=1|tone={tone_sha256}|tool={tool_tag}"
    );
    sha256_hex(material.as_bytes())
}

pub fn temp_name(dir: &Path, key: &str, ext: &str) -> PathBuf {
    let n = TEMP_COUNTER.fetch_add(1, Ordering::SeqCst);
    let pid = std::process::id();
    dir.join(format!("{key}.tmp.{pid}.{n}.{ext}"))
}

pub fn atomic_write(path: &Path, bytes: &[u8]) -> Result<(), String> {
    let parent = path
        .parent()
        .ok_or_else(|| format!("path has no parent: {}", path.display()))?;
    fs::create_dir_all(parent).map_err(|e| format!("create {}: {e}", parent.display()))?;
    let name = path
        .file_name()
        .ok_or_else(|| format!("path has no file name: {}", path.display()))?
        .to_string_lossy();
    let n = TEMP_COUNTER.fetch_add(1, Ordering::SeqCst);
    let tmp = parent.join(format!(".{name}.tmp.{}.{n}", std::process::id()));
    fs::write(&tmp, bytes).map_err(|e| format!("write {}: {e}", tmp.display()))?;
    fs::rename(&tmp, path).map_err(|e| {
        let _ = fs::remove_file(&tmp);
        format!("rename {} -> {}: {e}", tmp.display(), path.display())
    })
}

fn receipt_sha(receipt_path: &Path) -> Option<String> {
    let text = fs::read_to_string(receipt_path).ok()?;
    let marker = "\"sha256\":\"";
    let start = text.find(marker)? + marker.len();
    let rest = text.get(start..)?;
    let end = rest.find('"')?;
    let sha = &rest[..end];
    if sha.len() == 64 && sha.bytes().all(|b| b.is_ascii_hexdigit() && !b.is_ascii_uppercase()) {
        Some(sha.to_string())
    } else {
        None
    }
}

fn not_symlink(path: &Path) -> bool {
    match fs::symlink_metadata(path) {
        Ok(md) => !md.file_type().is_symlink() && md.is_file(),
        Err(_) => false,
    }
}

pub fn cache_hit(cache_dir: &Path, key: &str, ext: &str) -> Option<PathBuf> {
    let data = cache_dir.join(format!("{key}.{ext}"));
    let receipt = cache_dir.join(format!("{key}.json"));
    if !not_symlink(&data) || !not_symlink(&receipt) {
        return None;
    }
    let expected = receipt_sha(&receipt)?;
    let actual = file_sha256(&data).ok()?;
    if actual == expected {
        Some(data)
    } else {
        None
    }
}

pub fn cache_path(cache_dir: &Path, key: &str, ext: &str) -> PathBuf {
    cache_dir.join(format!("{key}.{ext}"))
}

pub fn publish_cache(
    tmp: &Path,
    final_path: &Path,
    receipt_path: &Path,
    sha256: &str,
) -> Result<(), String> {
    fs::rename(tmp, final_path).map_err(|e| {
        let _ = fs::remove_file(tmp);
        format!(
            "publish cache {} -> {}: {e}",
            tmp.display(),
            final_path.display()
        )
    })?;
    let receipt = format!("{{\"sha256\":\"{sha256}\"}}\n");
    atomic_write(receipt_path, receipt.as_bytes())
}
