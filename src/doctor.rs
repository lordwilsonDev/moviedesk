// Doctor preflight: checks external FFmpeg/ffprobe and the required encoders.
// FFmpeg is intentionally not bundled. See THIRD-PARTY-NOTICES.md.
use crate::process::run_simple;
use std::env;
use std::fs;
use std::path::{Path, PathBuf};
use std::time::Duration;

#[derive(Debug, Clone)]
pub struct Tools {
    pub ffmpeg: String,
    pub ffprobe: String,
}

#[derive(Debug, Clone)]
pub struct Report {
    pub host_os: String,
    pub host_arch: String,
    pub ffmpeg_path: String,
    pub ffmpeg_version: String,
    pub ffprobe_path: String,
    pub ffprobe_version: String,
    pub libsvtav1: bool,
    pub aac: bool,
    pub ready: bool,
}

pub fn resolve_tools() -> Tools {
    let ffmpeg = match env::var("MOVIEDESK_FFMPEG") {
        Ok(v) if !v.trim().is_empty() => v,
        _ => "ffmpeg".to_string(),
    };
    let ffprobe = match env::var("MOVIEDESK_FFPROBE") {
        Ok(v) if !v.trim().is_empty() => v,
        _ => {
            if ffmpeg == "ffmpeg" {
                "ffprobe".to_string()
            } else {
                let p = Path::new(&ffmpeg);
                match p.parent() {
                    Some(dir) => {
                        let sibling = dir.join("ffprobe");
                        if sibling.is_file() {
                            sibling.to_string_lossy().into_owned()
                        } else {
                            "ffprobe".to_string()
                        }
                    }
                    None => "ffprobe".to_string(),
                }
            }
        }
    };
    Tools { ffmpeg, ffprobe }
}

pub fn scratch_dir(prefix: &str) -> PathBuf {
    let pid = std::process::id();
    let nanos = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_nanos())
        .unwrap_or(0);
    env::temp_dir().join(format!("{prefix}-{pid}-{nanos}"))
}

fn parse_version(text: &str, prefix: &str) -> Option<String> {
    text.lines()
        .find(|l| l.starts_with(prefix))
        .map(|l| l[prefix.len()..].split_whitespace().next().unwrap_or("").to_string())
        .filter(|v| !v.is_empty())
}

fn has_encoder(encoders_text: &str, name: &str) -> bool {
    encoders_text.lines().any(|line| {
        let mut parts = line.split_whitespace();
        match (parts.next(), parts.next()) {
            (Some(_flags), Some(enc)) => enc == name,
            _ => false,
        }
    })
}

pub fn check(tools: &Tools, timeout: Duration) -> Result<Report, String> {
    let scratch = scratch_dir("moviedesk-doctor");
    fs::create_dir_all(&scratch).map_err(|e| format!("create scratch: {e}"))?;
    let result = check_inner(tools, timeout, &scratch);
    let _ = fs::remove_dir_all(&scratch);
    result
}

fn check_inner(tools: &Tools, timeout: Duration, scratch: &Path) -> Result<Report, String> {
    let ver = run_simple(
        &tools.ffmpeg,
        &["-hide_banner".into(), "-version".into()],
        timeout,
        scratch,
        "ffmpeg-version",
    )?;
    if ver.timed_out {
        return Err("ffmpeg -version timed out".into());
    }
    if !ver.success {
        return Err(format!("ffmpeg -version failed: {}", ver.stderr.trim()));
    }
    let ffmpeg_version = parse_version(&ver.stdout, "ffmpeg version ")
        .ok_or_else(|| "cannot parse ffmpeg version".to_string())?;

    let enc = run_simple(
        &tools.ffmpeg,
        &["-hide_banner".into(), "-encoders".into()],
        timeout,
        scratch,
        "ffmpeg-encoders",
    )?;
    if enc.timed_out {
        return Err("ffmpeg -encoders timed out".into());
    }
    if !enc.success {
        return Err(format!("ffmpeg -encoders failed: {}", enc.stderr.trim()));
    }
    let libsvtav1 = has_encoder(&enc.stdout, "libsvtav1");
    let aac = has_encoder(&enc.stdout, "aac");

    let pver = run_simple(
        &tools.ffprobe,
        &["-hide_banner".into(), "-version".into()],
        timeout,
        scratch,
        "ffprobe-version",
    )?;
    if pver.timed_out {
        return Err("ffprobe -version timed out".into());
    }
    if !pver.success {
        return Err(format!("ffprobe -version failed: {}", pver.stderr.trim()));
    }
    let ffprobe_version = parse_version(&pver.stdout, "ffprobe version ")
        .ok_or_else(|| "cannot parse ffprobe version".to_string())?;

    Ok(Report {
        host_os: env::consts::OS.to_string(),
        host_arch: env::consts::ARCH.to_string(),
        ffmpeg_path: tools.ffmpeg.clone(),
        ffmpeg_version,
        ffprobe_path: tools.ffprobe.clone(),
        ffprobe_version,
        libsvtav1,
        aac,
        ready: libsvtav1 && aac,
    })
}
