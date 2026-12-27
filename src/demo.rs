// Self-contained synthetic 4K demo. It renders two 2-second shots at 3840x2160,
// 24 fps, AV1 (libsvtav1 preset 11, CRF 42, GOP 24, lp=2) plus AAC 48 kHz mono,
// then reruns with the cache and reruns with one changed shot.
use crate::cache::{
    atomic_write, cache_hit, cache_key_picture, cache_key_sound, cache_path, publish_cache,
    temp_name,
};
use crate::doctor::{self, Report, Tools};
use crate::process::{run_simple, RunResult};
use crate::sha256::{file_sha256, sha256_hex};
use std::collections::HashMap;
use std::fs;
use std::path::{Path, PathBuf};
use std::time::{Duration, Instant};

const PLATE_A: &[u8] = include_bytes!("../samples/plate-a.png");
const PLATE_B: &[u8] = include_bytes!("../samples/plate-b.png");
const FRONT_TRANSPARENT: &[u8] = include_bytes!("../samples/front-transparent.png");
const FPS: u32 = 24;
const SHOT_SECONDS: u32 = 2;
const SHOTS: usize = 2;

#[derive(Debug, Clone)]
pub struct DemoOptions {
    pub work_dir: PathBuf,
    pub fresh: bool,
    pub plate_b: Option<PathBuf>,
    pub timeout_secs: u64,
}

#[derive(Debug, Clone)]
pub struct PhaseReceipt {
    pub name: &'static str,
    pub status: &'static str,
    pub wall_s: f64,
    pub hits_picture: u32,
    pub hits_sound: u32,
    pub frames: u32,
    pub bytes: u64,
    pub sha256: String,
    pub path: String,
}

#[derive(Debug, Clone)]
pub struct DemoOutcome {
    pub receipt_json: String,
    pub human: String,
    pub passed: bool,
}

struct Prepared {
    work_dir: PathBuf,
    assets: PathBuf,
    cache: PathBuf,
    runs: PathBuf,
    plate_a_sha: String,
    plate_b_sha: String,
    front_sha: String,
    tone_sha: String,
    tools: Tools,
    tool_tag: String,
    timeout: Duration,
    scratch: PathBuf,
}

struct Shot<'a> {
    sky_file: &'a str,
    sky_sha: &'a str,
    pan: &'a str,
    seconds: u32,
}

fn json_escape(s: &str) -> String {
    let mut out = String::with_capacity(s.len() + 8);
    for c in s.chars() {
        match c {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if (c as u32) < 0x20 => out.push_str(&format!("\\u{:04x}", c as u32)),
            c => out.push(c),
        }
    }
    out
}

fn tail(text: &str) -> String {
    let trimmed = text.trim();
    let chars: Vec<char> = trimmed.chars().collect();
    let start = chars.len().saturating_sub(600);
    chars[start..].iter().collect()
}

fn validate_png_bytes(data: &[u8], label: &str) -> Result<(u32, u32), String> {
    if data.len() < 24 {
        return Err(format!("{label}: file is too short to be a PNG"));
    }
    if &data[0..8] != b"\x89PNG\r\n\x1a\n" {
        return Err(format!("{label}: bad PNG signature"));
    }
    if &data[12..16] != b"IHDR" {
        return Err(format!("{label}: missing IHDR chunk"));
    }
    let w = u32::from_be_bytes([data[16], data[17], data[18], data[19]]);
    let h = u32::from_be_bytes([data[20], data[21], data[22], data[23]]);
    if w == 0 || h == 0 || w > 20_000 || h > 20_000 {
        return Err(format!("{label}: invalid dimensions {w}x{h}"));
    }
    if w.max(h) < 3840 {
        return Err(format!(
            "{label}: image is below 4K class ({w}x{h}); long side must be at least 3840"
        ));
    }
    Ok((w, h))
}

fn validate_png_file(path: &Path) -> Result<(Vec<u8>, (u32, u32)), String> {
    let md = fs::symlink_metadata(path)
        .map_err(|e| format!("cannot stat {}: {e}", path.display()))?;
    if md.file_type().is_symlink() {
        return Err(format!("reject symlink input: {}", path.display()));
    }
    if !md.is_file() {
        return Err(format!("not a regular file: {}", path.display()));
    }
    let data = fs::read(path).map_err(|e| format!("read {}: {e}", path.display()))?;
    let dims = validate_png_bytes(&data, &path.display().to_string())?;
    Ok((data, dims))
}

fn tone_wav(seconds: u32) -> Vec<u8> {
    let n = (seconds as usize) * 48000;
    let data_len = (n * 2) as u32;
    let mut out = Vec::with_capacity(44 + n * 2);
    out.extend_from_slice(b"RIFF");
    out.extend_from_slice(&(36 + data_len).to_le_bytes());
    out.extend_from_slice(b"WAVEfmt ");
    out.extend_from_slice(&16u32.to_le_bytes());
    out.extend_from_slice(&1u16.to_le_bytes());
    out.extend_from_slice(&1u16.to_le_bytes());
    out.extend_from_slice(&48000u32.to_le_bytes());
    out.extend_from_slice(&96000u32.to_le_bytes());
    out.extend_from_slice(&2u16.to_le_bytes());
    out.extend_from_slice(&16u16.to_le_bytes());
    out.extend_from_slice(b"data");
    out.extend_from_slice(&data_len.to_le_bytes());
    let pi = std::f64::consts::PI;
    for i in 0..n {
        let v = (9000.0 * (2.0 * pi * 330.0 * (i as f64) / 48000.0).sin()) as i16;
        out.extend_from_slice(&v.to_le_bytes());
    }
    out
}

fn verify_wav(data: &[u8], seconds: u32) -> Result<(), String> {
    let expected_samples = (seconds as usize) * 48000;
    if data.len() != 44 + expected_samples * 2 {
        return Err(format!(
            "wav length mismatch: {} bytes, expected {}",
            data.len(),
            44 + expected_samples * 2
        ));
    }
    if &data[0..4] != b"RIFF" || &data[8..12] != b"WAVE" || &data[36..40] != b"data" {
        return Err("wav header mismatch".into());
    }
    let sr = u32::from_le_bytes([data[24], data[25], data[26], data[27]]);
    let channels = u16::from_le_bytes([data[22], data[23]]);
    let bits = u16::from_le_bytes([data[34], data[35]]);
    let data_len = u32::from_le_bytes([data[40], data[41], data[42], data[43]]);
    if sr != 48000 || channels != 1 || bits != 16 || data_len as usize != expected_samples * 2 {
        return Err("wav format mismatch".into());
    }
    Ok(())
}

fn subdir_exists_as_symlink(path: &Path) -> Result<bool, String> {
    match fs::symlink_metadata(path) {
        Ok(md) => Ok(md.file_type().is_symlink()),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(false),
        Err(e) => Err(format!("stat {}: {e}", path.display())),
    }
}

fn prepare(opts: &DemoOptions, tools: &Tools, doctor: &Report) -> Result<Prepared, String> {
    // Validate every input before touching the work directory or its cache.
    validate_png_bytes(PLATE_A, "embedded plate-a.png")?;
    validate_png_bytes(PLATE_B, "embedded plate-b.png")?;
    validate_png_bytes(FRONT_TRANSPARENT, "embedded front-transparent.png")?;
    let override_plate = match &opts.plate_b {
        Some(path) => Some(validate_png_file(path)?),
        None => None,
    };
    let plate_b_bytes: &[u8] = match &override_plate {
        Some((data, _)) => data.as_slice(),
        None => PLATE_B,
    };

    let wd = opts.work_dir.clone();
    if let Ok(md) = fs::symlink_metadata(&wd) {
        if md.file_type().is_symlink() {
            return Err(format!("reject symlink work directory: {}", wd.display()));
        }
        if !md.is_dir() {
            return Err(format!("work directory is not a directory: {}", wd.display()));
        }
    } else {
        fs::create_dir_all(&wd)
            .map_err(|e| format!("create work directory {}: {e}", wd.display()))?;
    }
    let assets = wd.join("assets");
    let cache = wd.join("cache");
    let runs = wd.join("runs");
    for dir in [&assets, &cache, &runs] {
        if subdir_exists_as_symlink(dir)? {
            return Err(format!("reject symlink directory: {}", dir.display()));
        }
    }
    let marker = wd.join(".moviedesk-demo");
    if opts.fresh {
        if cache.exists() && !marker.is_file() {
            return Err(format!(
                "refusing --fresh: {} has a cache but no .moviedesk-demo marker; cache left unchanged",
                wd.display()
            ));
        }
    }
    if opts.fresh {
        if cache.exists() {
            fs::remove_dir_all(&cache)
                .map_err(|e| format!("clear cache {}: {e}", cache.display()))?;
        }
        if runs.exists() {
            fs::remove_dir_all(&runs)
                .map_err(|e| format!("clear runs {}: {e}", runs.display()))?;
        }
    }
    for dir in [&assets, &cache, &runs] {
        fs::create_dir_all(dir).map_err(|e| format!("create {}: {e}", dir.display()))?;
    }
    atomic_write(&marker, b"moviedesk-demo v0.2.0\n")?;

    let tone = tone_wav(SHOT_SECONDS);
    verify_wav(&tone, SHOT_SECONDS)?;
    atomic_write(&assets.join("plate-a.png"), PLATE_A)?;
    atomic_write(&assets.join("plate-b.png"), plate_b_bytes)?;
    atomic_write(&assets.join("front-transparent.png"), FRONT_TRANSPARENT)?;
    atomic_write(&assets.join("tone-2s.wav"), &tone)?;

    let plate_a_sha = sha256_hex(PLATE_A);
    let plate_b_sha = sha256_hex(plate_b_bytes);
    let front_sha = sha256_hex(FRONT_TRANSPARENT);
    let tone_sha = sha256_hex(&tone);
    let tool_tag = format!(
        "{}|{}|{}",
        env!("CARGO_PKG_VERSION"),
        doctor.ffmpeg_version,
        doctor.ffmpeg_path
    );
    let scratch = doctor::scratch_dir("moviedesk-demo-work");
    fs::create_dir_all(&scratch).map_err(|e| format!("create scratch: {e}"))?;
    Ok(Prepared {
        work_dir: wd,
        assets,
        cache,
        runs,
        plate_a_sha,
        plate_b_sha,
        front_sha,
        tone_sha,
        tools: tools.clone(),
        tool_tag,
        timeout: Duration::from_secs(opts.timeout_secs.max(10)),
        scratch,
    })
}

fn require_ok(res: RunResult, label: &str) -> Result<RunResult, String> {
    if res.timed_out {
        return Err(format!("WATCHDOG_TIMEOUT: {label}"));
    }
    if !res.success {
        return Err(format!(
            "{label} failed (code {:?}): {}",
            res.code,
            tail(&res.stderr)
        ));
    }
    Ok(res)
}

fn probe_streams(prep: &Prepared, path: &Path, label: &str) -> Result<Vec<HashMap<String, String>>, String> {
    let path_s = path.to_string_lossy().into_owned();
    let args: Vec<String> = vec![
        "-v",
        "error",
        "-show_entries",
        "stream=codec_type,width,height,r_frame_rate,nb_frames,duration,sample_rate",
        "-of",
        "compact=p=0:nk=0",
        &path_s,
    ]
    .into_iter()
    .map(String::from)
    .collect();
    let res = require_ok(
        run_simple(&prep.tools.ffprobe, &args, prep.timeout, &prep.scratch, label)?,
        label,
    )?;
    let mut streams = Vec::new();
    for line in res.stdout.lines() {
        let line = line.trim();
        if line.is_empty() {
            continue;
        }
        let mut map = HashMap::new();
        for part in line.split('|') {
            if let Some((k, v)) = part.split_once('=') {
                map.insert(k.to_string(), v.to_string());
            }
        }
        if !map.is_empty() {
            streams.push(map);
        }
    }
    if streams.is_empty() {
        return Err(format!("{label}: ffprobe returned no streams"));
    }
    Ok(streams)
}

fn decode_check(prep: &Prepared, path: &Path, expected_frames: u32) -> Result<(), String> {
    let path_s = path.to_string_lossy().into_owned();
    let args: Vec<String> = vec![
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-xerror",
        "-progress",
        "pipe:1",
        "-threads",
        "3",
        "-i",
        &path_s,
        "-map",
        "0",
        "-fps_mode",
        "passthrough",
        "-f",
        "null",
        "-",
    ]
    .into_iter()
    .map(String::from)
    .collect();
    let res = require_ok(
        run_simple(&prep.tools.ffmpeg, &args, prep.timeout, &prep.scratch, "decode-check")?,
        "decode-check",
    )?;
    let mut last_frame: Option<u32> = None;
    let mut ended = false;
    for line in res.stdout.lines() {
        let t = line.trim();
        if let Some(v) = t.strip_prefix("frame=") {
            if let Ok(n) = v.trim().parse::<u32>() {
                last_frame = Some(n);
            }
        }
        if t == "progress=end" {
            ended = true;
        }
    }
    if last_frame != Some(expected_frames) || !ended {
        return Err(format!(
            "decode-check failed: frames={:?}, expected={expected_frames}, progress_end={ended}",
            last_frame
        ));
    }
    Ok(())
}

fn verify_video_stream(
    video: &HashMap<String, String>,
    expected_frames: u32,
    seconds: u32,
) -> Result<(), String> {
    if video.get("width").map(String::as_str) != Some("3840")
        || video.get("height").map(String::as_str) != Some("2160")
    {
        return Err(format!(
            "video dimensions mismatch: {:?}x{:?}",
            video.get("width"),
            video.get("height")
        ));
    }
    if video.get("r_frame_rate").map(String::as_str) != Some("24/1") {
        return Err(format!(
            "video frame rate mismatch: {:?}",
            video.get("r_frame_rate")
        ));
    }
    let nb: u32 = video
        .get("nb_frames")
        .ok_or_else(|| "missing nb_frames".to_string())?
        .parse()
        .map_err(|_| "bad nb_frames".to_string())?;
    if nb != expected_frames {
        return Err(format!(
            "video frame count mismatch: {nb}, expected {expected_frames}"
        ));
    }
    let dur: f64 = video
        .get("duration")
        .ok_or_else(|| "missing video duration".to_string())?
        .parse()
        .map_err(|_| "bad video duration".to_string())?;
    let expected_dur = seconds as f64;
    if (dur - expected_dur).abs() > 0.01 {
        return Err(format!(
            "video duration mismatch: {dur}, expected {expected_dur}"
        ));
    }
    Ok(())
}

fn verify_picture(prep: &Prepared, path: &Path, frames: u32) -> Result<(), String> {
    let streams = probe_streams(prep, path, "probe-picture")?;
    let video = streams
        .iter()
        .find(|s| s.get("codec_type").map(String::as_str) == Some("video"))
        .ok_or_else(|| "picture probe: no video stream".to_string())?;
    verify_video_stream(video, frames, frames / FPS)?;
    decode_check(prep, path, frames)
}

fn verify_final(prep: &Prepared, path: &Path, frames: u32, seconds: u32) -> Result<(), String> {
    let streams = probe_streams(prep, path, "probe-final")?;
    let videos: Vec<&HashMap<String, String>> = streams
        .iter()
        .filter(|s| s.get("codec_type").map(String::as_str) == Some("video"))
        .collect();
    let audios: Vec<&HashMap<String, String>> = streams
        .iter()
        .filter(|s| s.get("codec_type").map(String::as_str) == Some("audio"))
        .collect();
    if videos.len() != 1 || audios.len() != 1 {
        return Err(format!(
            "final track mismatch: {} video, {} audio",
            videos.len(),
            audios.len()
        ));
    }
    verify_video_stream(videos[0], frames, seconds)?;
    let audio = audios[0];
    if audio.get("sample_rate").map(String::as_str) != Some("48000") {
        return Err(format!(
            "audio sample rate mismatch: {:?}",
            audio.get("sample_rate")
        ));
    }
    let adur: f64 = audio
        .get("duration")
        .ok_or_else(|| "missing audio duration".to_string())?
        .parse()
        .map_err(|_| "bad audio duration".to_string())?;
    if (adur - seconds as f64).abs() > 0.05 {
        return Err(format!(
            "audio duration mismatch: {adur}, expected {}",
            seconds as f64
        ));
    }
    decode_check(prep, path, frames)
}

fn render_picture(
    prep: &Prepared,
    sky_file: &str,
    pan: &str,
    seconds: u32,
    out: &Path,
) -> Result<(), String> {
    let frames = seconds * FPS;
    let denom = frames.saturating_sub(1).max(1);
    let t = if pan == "right" {
        format!("n/{denom}")
    } else if pan == "left" {
        format!("1-n/{denom}")
    } else {
        return Err(format!("unsupported pan direction: {pan}"));
    };
    let filter = format!(
        "[0:v]scale=4320:2160,format=yuv420p,loop=loop=-1:size=1:start=0,setpts=N/24/TB,fps=24,crop=3840:2160:x=(iw-ow)*(0.35+0.3*({t})):y=0[b];[1:v]scale=4320:2160,format=yuva420p,loop=loop=-1:size=1:start=0,setpts=N/24/TB,fps=24,crop=3840:2160:x=(iw-ow)*({t}):y=0[f];[b][f]overlay,setsar=1"
    );
    let sky = prep.assets.join(sky_file).to_string_lossy().into_owned();
    let front = prep
        .assets
        .join("front-transparent.png")
        .to_string_lossy()
        .into_owned();
    let out_s = out.to_string_lossy().into_owned();
    let frames_s = frames.to_string();
    let args: Vec<String> = vec![
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-xerror",
        "-y",
        "-filter_threads",
        "2",
        "-filter_complex_threads",
        "2",
        "-i",
        &sky,
        "-i",
        &front,
        "-filter_complex",
        &filter,
        "-frames:v",
        &frames_s,
        "-an",
        "-pix_fmt",
        "yuv420p",
        "-c:v",
        "libsvtav1",
        "-preset",
        "11",
        "-crf",
        "42",
        "-g",
        "24",
        "-svtav1-params",
        "lp=2",
        "-video_track_timescale",
        "24000",
        "-fflags",
        "+bitexact",
        "-flags:v",
        "+bitexact",
        "-map_metadata",
        "-1",
        &out_s,
    ]
    .into_iter()
    .map(String::from)
    .collect();
    require_ok(
        run_simple(
            &prep.tools.ffmpeg,
            &args,
            prep.timeout,
            &prep.scratch,
            "picture-encode",
        )?,
        "picture-encode",
    )?;
    verify_picture(prep, out, frames)
}

fn ensure_picture(
    prep: &Prepared,
    key: &str,
    sky_file: &str,
    pan: &str,
    seconds: u32,
) -> Result<(PathBuf, bool), String> {
    if let Some(hit) = cache_hit(&prep.cache, key, "mp4") {
        return Ok((hit, true));
    }
    let final_path = cache_path(&prep.cache, key, "mp4");
    let tmp = temp_name(&prep.cache, key, "mp4");
    if let Err(e) = render_picture(prep, sky_file, pan, seconds, &tmp) {
        let _ = fs::remove_file(&tmp);
        return Err(e);
    }
    let sha = match file_sha256(&tmp) {
        Ok(s) => s,
        Err(e) => {
            let _ = fs::remove_file(&tmp);
            return Err(e);
        }
    };
    let receipt = prep.cache.join(format!("{key}.json"));
    publish_cache(&tmp, &final_path, &receipt, &sha)?;
    Ok((final_path, false))
}

fn ensure_sound(prep: &Prepared, key: &str, seconds: u32) -> Result<(PathBuf, bool), String> {
    if let Some(hit) = cache_hit(&prep.cache, key, "wav") {
        return Ok((hit, true));
    }
    let tone = fs::read(prep.assets.join("tone-2s.wav"))
        .map_err(|e| format!("read tone asset: {e}"))?;
    verify_wav(&tone, seconds)?;
    let final_path = cache_path(&prep.cache, key, "wav");
    let tmp = temp_name(&prep.cache, key, "wav");
    if let Err(e) = fs::write(&tmp, &tone) {
        let _ = fs::remove_file(&tmp);
        return Err(format!("write sound tmp: {e}"));
    }
    let sha = match file_sha256(&tmp) {
        Ok(s) => s,
        Err(e) => {
            let _ = fs::remove_file(&tmp);
            return Err(e);
        }
    };
    let receipt = prep.cache.join(format!("{key}.json"));
    publish_cache(&tmp, &final_path, &receipt, &sha)?;
    Ok((final_path, false))
}

fn run_phase(prep: &Prepared, phase: &'static str, shots: &[Shot]) -> Result<PhaseReceipt, String> {
    let start = Instant::now();
    let phase_dir = prep.runs.join(phase);
    fs::create_dir_all(&phase_dir).map_err(|e| format!("create {}: {e}", phase_dir.display()))?;
    let mut picture_names: Vec<String> = Vec::new();
    let mut sound_names: Vec<String> = Vec::new();
    let mut hits_picture = 0u32;
    let mut hits_sound = 0u32;
    let mut frames = 0u32;
    let mut seconds_total = 0u32;

    for shot in shots {
        let key_p = cache_key_picture(
            &prep.tool_tag,
            shot.seconds,
            shot.pan,
            shot.sky_sha,
            &prep.front_sha,
        );
        let (p_path, p_hit) =
            ensure_picture(prep, &key_p, shot.sky_file, shot.pan, shot.seconds)?;
        if p_hit {
            hits_picture += 1;
        }
        let p_name = p_path
            .file_name()
            .ok_or_else(|| "cache picture path has no file name".to_string())?
            .to_string_lossy()
            .into_owned();
        picture_names.push(p_name);

        let key_s = cache_key_sound(&prep.tool_tag, shot.seconds, &prep.tone_sha);
        let (s_path, s_hit) = ensure_sound(prep, &key_s, shot.seconds)?;
        if s_hit {
            hits_sound += 1;
        }
        let s_name = s_path
            .file_name()
            .ok_or_else(|| "cache sound path has no file name".to_string())?
            .to_string_lossy()
            .into_owned();
        sound_names.push(s_name);

        frames += shot.seconds * FPS;
        seconds_total += shot.seconds;
    }

    let mut pic_list = String::new();
    for name in &picture_names {
        pic_list.push_str(&format!("file '../../cache/{name}'\n"));
    }
    let mut snd_list = String::new();
    for name in &sound_names {
        snd_list.push_str(&format!("file '../../cache/{name}'\n"));
    }
    let pic_list_path = phase_dir.join("picture.txt");
    let snd_list_path = phase_dir.join("sound.txt");
    atomic_write(&pic_list_path, pic_list.as_bytes())?;
    atomic_write(&snd_list_path, snd_list.as_bytes())?;

    let tmp_final = prep.work_dir.join(format!(".{phase}.tmp.{}.mp4", std::process::id()));
    let final_path = prep.work_dir.join(format!("{phase}.mp4"));
    let tmp_s = tmp_final.to_string_lossy().into_owned();
    let pic_s = pic_list_path.to_string_lossy().into_owned();
    let snd_s = snd_list_path.to_string_lossy().into_owned();
    let args: Vec<String> = vec![
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-xerror",
        "-y",
        "-f",
        "concat",
        "-safe",
        "0",
        "-i",
        &pic_s,
        "-f",
        "concat",
        "-safe",
        "0",
        "-i",
        &snd_s,
        "-map",
        "0:v:0",
        "-map",
        "1:a:0",
        "-c:v",
        "copy",
        "-c:a",
        "aac",
        "-b:a",
        "128k",
        "-ar",
        "48000",
        "-ac",
        "1",
        "-movflags",
        "+faststart",
        "-fflags",
        "+bitexact",
        "-flags:v",
        "+bitexact",
        "-flags:a",
        "+bitexact",
        "-map_metadata",
        "-1",
        &tmp_s,
    ]
    .into_iter()
    .map(String::from)
    .collect();
    if let Err(e) = require_ok(
        run_simple(
            &prep.tools.ffmpeg,
            &args,
            prep.timeout,
            &prep.scratch,
            "mux-final",
        )?,
        "mux-final",
    ) {
        let _ = fs::remove_file(&tmp_final);
        return Err(e);
    }
    if let Err(e) = verify_final(prep, &tmp_final, frames, seconds_total) {
        let _ = fs::remove_file(&tmp_final);
        return Err(e);
    }
    fs::rename(&tmp_final, &final_path).map_err(|e| {
        let _ = fs::remove_file(&tmp_final);
        format!("rename final {}: {e}", final_path.display())
    })?;
    let sha256 = file_sha256(&final_path)?;
    let bytes = fs::metadata(&final_path)
        .map_err(|e| format!("stat final: {e}"))?
        .len();
    let wall_s = (start.elapsed().as_secs_f64() * 1000.0).round() / 1000.0;
    Ok(PhaseReceipt {
        name: phase,
        status: "decode_pass",
        wall_s,
        hits_picture,
        hits_sound,
        frames,
        bytes,
        sha256,
        path: final_path.to_string_lossy().into_owned(),
    })
}

fn phase_json(p: &PhaseReceipt) -> String {
    format!(
        "{{\"name\":\"{}\",\"status\":\"{}\",\"wall_s\":{:.3},\"hits_picture\":{},\"hits_sound\":{},\"frames\":{},\"bytes\":{},\"sha256\":\"{}\",\"path\":\"{}\"}}",
        json_escape(p.name),
        json_escape(p.status),
        p.wall_s,
        p.hits_picture,
        p.hits_sound,
        p.frames,
        p.bytes,
        p.sha256,
        json_escape(&p.path)
    )
}

pub fn run_demo(opts: &DemoOptions) -> Result<DemoOutcome, String> {
    let tools = doctor::resolve_tools();
    let report = doctor::check(&tools, Duration::from_secs(30))?;
    if !report.ready {
        return Err(format!(
            "doctor failed: libsvtav1={}, aac={}. Install FFmpeg with both encoders.",
            report.libsvtav1, report.aac
        ));
    }
    let prep = prepare(opts, &tools, &report)?;

    let cold_shots = [
        Shot {
            sky_file: "plate-a.png",
            sky_sha: &prep.plate_a_sha,
            pan: "right",
            seconds: SHOT_SECONDS,
        },
        Shot {
            sky_file: "plate-b.png",
            sky_sha: &prep.plate_b_sha,
            pan: "left",
            seconds: SHOT_SECONDS,
        },
    ];
    let warm_shots = [
        Shot {
            sky_file: "plate-a.png",
            sky_sha: &prep.plate_a_sha,
            pan: "right",
            seconds: SHOT_SECONDS,
        },
        Shot {
            sky_file: "plate-b.png",
            sky_sha: &prep.plate_b_sha,
            pan: "left",
            seconds: SHOT_SECONDS,
        },
    ];
    let changed_shots = [
        Shot {
            sky_file: "plate-a.png",
            sky_sha: &prep.plate_a_sha,
            pan: "right",
            seconds: SHOT_SECONDS,
        },
        Shot {
            sky_file: "plate-a.png",
            sky_sha: &prep.plate_a_sha,
            pan: "left",
            seconds: SHOT_SECONDS,
        },
    ];

    let cold = run_phase(&prep, "cold", &cold_shots)?;
    let warm = run_phase(&prep, "warm", &warm_shots)?;
    let changed = run_phase(&prep, "changed", &changed_shots)?;

    let total_frames = SHOTS as u32 * SHOT_SECONDS * FPS;
    let checks = [
        ("all_decode_pass", cold.status == "decode_pass" && warm.status == "decode_pass" && changed.status == "decode_pass"),
        ("frames_96", cold.frames == total_frames && warm.frames == total_frames && changed.frames == total_frames),
        ("cold_hits_0_1", cold.hits_picture == 0 && cold.hits_sound == 1),
        ("warm_hits_2_2", warm.hits_picture == 2 && warm.hits_sound == 2),
        ("changed_hits_1_2", changed.hits_picture == 1 && changed.hits_sound == 2),
        ("warm_byte_identical", warm.sha256 == cold.sha256),
        ("changed_output_differs", changed.sha256 != cold.sha256),
    ];
    let passed = checks.iter().all(|(_, ok)| *ok);

    let mut checks_json = String::new();
    for (i, (name, ok)) in checks.iter().enumerate() {
        if i > 0 {
            checks_json.push(',');
        }
        checks_json.push_str(&format!("\"{name}\":{ok}"));
    }

    let receipt_json = format!(
        "{{\"version\":\"{}\",\"mode\":\"SYNTHETIC\",\"note\":\"Procedural embedded plates; not user media; not an M1 benchmark.\",\"status\":\"{}\",\"passed\":{},\"ffmpeg_version\":\"{}\",\"ffprobe_version\":\"{}\",\"work_dir\":\"{}\",\"cold\":{},\"warm\":{},\"changed\":{},\"checks\":{{{}}}}}",
        env!("CARGO_PKG_VERSION"),
        if passed { "PASS" } else { "FAIL" },
        passed,
        json_escape(&report.ffmpeg_version),
        json_escape(&report.ffprobe_version),
        json_escape(&prep.work_dir.to_string_lossy()),
        phase_json(&cold),
        phase_json(&warm),
        phase_json(&changed),
        checks_json
    );

    let human = format!(
        "MovieDesk {}\nMODE: SYNTHETIC (procedural embedded plates; not user media)\nFFmpeg: {} (libsvtav1=yes, aac=yes)\nwork_dir: {}\n\n{}\ncold:    {} wall_s={:.3} hits=picture {}/2, sound {}/2 frames={} bytes={} sha256={}\nwarm:    {} wall_s={:.3} hits=picture {}/2, sound {}/2 frames={} bytes={} sha256={}\nchanged: {} wall_s={:.3} hits=picture {}/2, sound {}/2 frames={} bytes={} sha256={}\n\nchecks: cold hits 0/1={}, warm hits 2/2={}, changed hits 1/2={}, warm byte-identical={}, changed differs={}\nDEMO {}\n",
        env!("CARGO_PKG_VERSION"),
        report.ffmpeg_version,
        prep.work_dir.display(),
        if passed { "PASS" } else { "FAIL" },
        cold.status, cold.wall_s, cold.hits_picture, cold.hits_sound, cold.frames, cold.bytes, cold.sha256,
        warm.status, warm.wall_s, warm.hits_picture, warm.hits_sound, warm.frames, warm.bytes, warm.sha256,
        changed.status, changed.wall_s, changed.hits_picture, changed.hits_sound, changed.frames, changed.bytes, changed.sha256,
        checks[2].1, checks[3].1, checks[4].1, checks[5].1, checks[6].1,
        if passed { "PASS" } else { "FAIL" }
    );

    // Best-effort cleanup of the private scratch directory; outputs and cache stay in work_dir.
    let _ = fs::remove_dir_all(&prep.scratch);
    Ok(DemoOutcome {
        receipt_json,
        human,
        passed,
    })
}
