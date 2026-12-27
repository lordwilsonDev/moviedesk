// Negative controls for the public CLI. Run with cargo test --locked.
use std::env;
use std::fs;
use std::path::{Path, PathBuf};
use std::process::{Command, Output};

fn exe() -> &'static str {
    env!("CARGO_BIN_EXE_moviedesk")
}

fn unique_dir(name: &str) -> PathBuf {
    let nanos = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_nanos())
        .unwrap_or(0);
    env::temp_dir().join(format!("moviedesk-test-{name}-{}-{nanos}", std::process::id()))
}

fn run(args: &[&str]) -> Output {
    Command::new(exe())
        .args(args)
        .output()
        .expect("run moviedesk binary")
}

fn text(bytes: &[u8]) -> String {
    String::from_utf8_lossy(bytes).into_owned()
}

fn snapshot_tree(dir: &Path) -> Vec<(String, Vec<u8>)> {
    let mut rows = Vec::new();
    let entries = match fs::read_dir(dir) {
        Ok(e) => e,
        Err(_) => return rows,
    };
    for entry in entries.flatten() {
        let path = entry.path();
        if path.is_file() {
            let name = entry.file_name().to_string_lossy().into_owned();
            let bytes = fs::read(&path).unwrap_or_default();
            rows.push((name, bytes));
        }
    }
    rows.sort_by(|a, b| a.0.cmp(&b.0));
    rows
}

#[test]
fn timeline_truncated_fails_closed() {
    let dir = unique_dir("timeline");
    fs::create_dir_all(&dir).expect("create temp dir");
    let sample = dir.join("sample.tl");
    let sample_s = sample.to_string_lossy().into_owned();
    let out = run(&["timeline", "make-sample", &sample_s]);
    assert!(out.status.success(), "make-sample failed: {}", text(&out.stderr));

    let bytes = fs::read(&sample).expect("read sample");
    let truncated = dir.join("truncated.tl");
    fs::write(&truncated, &bytes[..40]).expect("write truncated");
    let trunc_s = truncated.to_string_lossy().into_owned();
    let out = run(&["timeline", "verify", &trunc_s]);
    assert_eq!(out.status.code(), Some(3), "stdout={}", text(&out.stdout));
    assert!(text(&out.stdout).contains("\"code\":\"truncated_header\""));
    let _ = fs::remove_dir_all(&dir);
}

#[test]
fn corrupt_timeline_payload_fails_closed() {
    let dir = unique_dir("timeline-corrupt");
    fs::create_dir_all(&dir).expect("create temp dir");
    let sample = dir.join("sample.tl");
    let sample_s = sample.to_string_lossy().into_owned();
    let out = run(&["timeline", "make-sample", &sample_s]);
    assert!(out.status.success());
    let mut bytes = fs::read(&sample).expect("read sample");
    let last = bytes.len() - 1;
    bytes[last] ^= 0x01;
    let corrupt = dir.join("corrupt.tl");
    fs::write(&corrupt, bytes).expect("write corrupt");
    let corrupt_s = corrupt.to_string_lossy().into_owned();
    let out = run(&["timeline", "verify", &corrupt_s]);
    assert_eq!(out.status.code(), Some(3));
    assert!(text(&out.stdout).contains("\"code\":\"payload_hash_mismatch\""));
    let _ = fs::remove_dir_all(&dir);
}

#[test]
fn watchdog_kills_group_with_zero_orphans() {
    let out = run(&["watchdog-selftest"]);
    let stdout = text(&out.stdout);
    assert!(out.status.success(), "stdout={stdout} stderr={}", text(&out.stderr));
    assert!(stdout.contains("\"status\":\"PASS\""));
    assert!(stdout.contains("\"timed_out\":true"));
    assert!(stdout.contains("\"orphans\":0"));
}

#[test]
fn doctor_rejects_missing_ffmpeg() {
    let out = Command::new(exe())
        .args(["doctor", "--json"])
        .env("MOVIEDESK_FFMPEG", "/nonexistent/moviedesk-missing-ffmpeg")
        .env("MOVIEDESK_FFPROBE", "/nonexistent/moviedesk-missing-ffprobe")
        .output()
        .expect("run doctor");
    let stdout = text(&out.stdout);
    assert_eq!(out.status.code(), Some(1), "stdout={stdout}");
    assert!(stdout.contains("\"status\":\"FAIL\""), "stdout={stdout}");
    assert!(stdout.contains("\"ready\":false"), "stdout={stdout}");
}

#[test]
fn fresh_invalid_plate_preserves_cache() {
    let dir = unique_dir("fresh-safety");
    let work = dir.join("work");
    let work_s = work.to_string_lossy().into_owned();
    let out = run(&["demo", "--work-dir", &work_s, "--json"]);
    assert!(
        out.status.success(),
        "demo failed: stdout={} stderr={}",
        text(&out.stdout),
        text(&out.stderr)
    );
    let cache = work.join("cache");
    assert!(cache.is_dir(), "cache directory missing");
    let before = snapshot_tree(&cache);
    assert!(before.len() >= 3, "expected populated cache, got {}", before.len());

    fs::create_dir_all(&dir).expect("create temp dir");
    let bad = dir.join("bad.png");
    fs::write(&bad, b"this is not a valid png file at all").expect("write bad png");
    let bad_s = bad.to_string_lossy().into_owned();
    let out = run(&[
        "demo",
        "--work-dir",
        &work_s,
        "--fresh",
        "--plate-b",
        &bad_s,
        "--json",
    ]);
    let stderr = text(&out.stderr);
    assert!(!out.status.success(), "invalid --plate-b should fail");
    assert!(stderr.contains("bad PNG signature"), "stderr={stderr}");
    let after = snapshot_tree(&cache);
    assert_eq!(before, after, "rejected --fresh changed the cache");
    let _ = fs::remove_dir_all(&dir);
}

#[cfg(unix)]
#[test]
fn symlink_plate_is_rejected_before_touching_workdir() {
    use std::os::unix::fs::symlink;

    let dir = unique_dir("symlink");
    fs::create_dir_all(&dir).expect("create temp dir");
    let plate = Path::new(env!("CARGO_MANIFEST_DIR")).join("samples/plate-a.png");
    let link = dir.join("link.png");
    symlink(&plate, &link).expect("create symlink");
    let work = dir.join("work");
    let work_s = work.to_string_lossy().into_owned();
    let link_s = link.to_string_lossy().into_owned();
    let out = run(&[
        "demo",
        "--work-dir",
        &work_s,
        "--plate-b",
        &link_s,
        "--json",
    ]);
    let stderr = text(&out.stderr);
    assert!(!out.status.success(), "symlink input should fail");
    assert!(stderr.contains("reject symlink input"), "stderr={stderr}");
    assert!(!work.join("cache").exists(), "workdir cache must not be created");
    let _ = fs::remove_dir_all(&dir);
}
