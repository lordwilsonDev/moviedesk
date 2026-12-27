mod cache;
mod demo;
mod doctor;
mod process;
mod sha256;
mod timeline;

use crate::demo::DemoOptions;
use crate::sha256::sha256_hex;
use std::env;
use std::fs;
use std::path::PathBuf;
use std::process::Command;
use std::thread;
use std::time::Duration;

fn usage() -> &'static str {
    "MovieDesk CLI 0.2.0\n\
\n\
Usage:\n\
  moviedesk doctor [--json]\n\
  moviedesk demo [--work-dir DIR] [--fresh] [--plate-b PNG] [--json] [--timeout-sec N]\n\
  moviedesk timeline verify <file>\n\
  moviedesk timeline decode <in> <out>\n\
  moviedesk timeline make-sample <out>\n\
  moviedesk watchdog-selftest\n\
  moviedesk version\n\
\n\
FFmpeg and ffprobe must be on PATH, or set MOVIEDESK_FFMPEG and MOVIEDESK_FFPROBE.\n\
FFmpeg is not bundled. See INSTALL.md and THIRD-PARTY-NOTICES.md.\n"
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

fn main() {
    let args: Vec<String> = env::args().skip(1).collect();
    let code = run(args);
    std::process::exit(code);
}

fn run(args: Vec<String>) -> i32 {
    if args.is_empty() {
        print!("{}", usage());
        return 0;
    }
    match args[0].as_str() {
        "help" | "--help" | "-h" => {
            print!("{}", usage());
            0
        }
        "version" | "--version" | "-V" => {
            println!("moviedesk {}", env!("CARGO_PKG_VERSION"));
            0
        }
        "__sleep-loop" => loop {
            thread::sleep(Duration::from_secs(1));
        },
        "__watchdog-child" => cmd_watchdog_child(&args[1..]),
        "doctor" => cmd_doctor(&args[1..]),
        "demo" => cmd_demo(&args[1..]),
        "timeline" => cmd_timeline(&args[1..]),
        "watchdog-selftest" => cmd_watchdog_selftest(),
        other => {
            eprintln!("unknown command: {other}\n");
            eprint!("{}", usage());
            2
        }
    }
}

fn cmd_doctor(args: &[String]) -> i32 {
    let mut json = false;
    for a in args {
        match a.as_str() {
            "--json" => json = true,
            "--help" | "-h" => {
                print!("{}", usage());
                return 0;
            }
            other => {
                eprintln!("doctor: unknown argument: {other}");
                return 2;
            }
        }
    }
    process::install_signal_handlers();
    let tools = doctor::resolve_tools();
    match doctor::check(&tools, Duration::from_secs(15)) {
        Ok(r) => {
            if json {
                println!(
                    "{{\"version\":\"{}\",\"mode\":\"FIXTURE\",\"host_os\":\"{}\",\"host_arch\":\"{}\",\"ffmpeg_path\":\"{}\",\"ffmpeg_version\":\"{}\",\"ffprobe_path\":\"{}\",\"ffprobe_version\":\"{}\",\"libsvtav1\":{},\"aac\":{},\"status\":\"{}\",\"ready\":{}}}",
                    env!("CARGO_PKG_VERSION"),
                    json_escape(&r.host_os),
                    json_escape(&r.host_arch),
                    json_escape(&r.ffmpeg_path),
                    json_escape(&r.ffmpeg_version),
                    json_escape(&r.ffprobe_path),
                    json_escape(&r.ffprobe_version),
                    r.libsvtav1,
                    r.aac,
                    if r.ready { "PASS" } else { "FAIL" },
                    r.ready
                );
            } else {
                println!("MovieDesk CLI {}", env!("CARGO_PKG_VERSION"));
                println!("MODE: FIXTURE (preflight only)");
                println!("host: {} {}", r.host_os, r.host_arch);
                println!("ffmpeg_path: {}", r.ffmpeg_path);
                println!("ffmpeg_version: {}", r.ffmpeg_version);
                println!("ffprobe_path: {}", r.ffprobe_path);
                println!("ffprobe_version: {}", r.ffprobe_version);
                println!("encoder.libsvtav1: {}", if r.libsvtav1 { "yes" } else { "no" });
                println!("encoder.aac: {}", if r.aac { "yes" } else { "no" });
                println!("status: {}", if r.ready { "PASS" } else { "FAIL" });
            }
            if r.ready {
                0
            } else {
                1
            }
        }
        Err(e) => {
            if json {
                println!(
                    "{{\"version\":\"{}\",\"mode\":\"FIXTURE\",\"status\":\"FAIL\",\"ready\":false,\"error\":\"{}\"}}",
                    env!("CARGO_PKG_VERSION"),
                    json_escape(&e)
                );
            } else {
                println!("MovieDesk CLI {}", env!("CARGO_PKG_VERSION"));
                println!("MODE: FIXTURE (preflight only)");
                println!("status: FAIL");
                println!("error: {e}");
            }
            1
        }
    }
}

fn cmd_demo(args: &[String]) -> i32 {
    let mut work_dir: Option<PathBuf> = None;
    let mut fresh = false;
    let mut plate_b: Option<PathBuf> = None;
    let mut json = false;
    let mut timeout_secs: u64 = 180;
    let mut i = 0usize;
    while i < args.len() {
        match args[i].as_str() {
            "--work-dir" => {
                if i + 1 >= args.len() {
                    eprintln!("demo: missing value for --work-dir");
                    return 2;
                }
                work_dir = Some(PathBuf::from(&args[i + 1]));
                i += 2;
            }
            "--fresh" => {
                fresh = true;
                i += 1;
            }
            "--plate-b" => {
                if i + 1 >= args.len() {
                    eprintln!("demo: missing value for --plate-b");
                    return 2;
                }
                plate_b = Some(PathBuf::from(&args[i + 1]));
                i += 2;
            }
            "--json" => {
                json = true;
                i += 1;
            }
            "--timeout-sec" => {
                if i + 1 >= args.len() {
                    eprintln!("demo: missing value for --timeout-sec");
                    return 2;
                }
                match args[i + 1].parse::<u64>() {
                    Ok(v) if v > 0 => timeout_secs = v,
                    _ => {
                        eprintln!("demo: invalid --timeout-sec");
                        return 2;
                    }
                }
                i += 2;
            }
            "--help" | "-h" => {
                print!("{}", usage());
                return 0;
            }
            other => {
                eprintln!("demo: unknown argument: {other}");
                return 2;
            }
        }
    }
    process::install_signal_handlers();
    let opts = DemoOptions {
        work_dir: work_dir.unwrap_or_else(|| env::temp_dir().join("moviedesk-demo")),
        fresh,
        plate_b,
        timeout_secs,
    };
    match demo::run_demo(&opts) {
        Ok(out) => {
            if json {
                println!("{}", out.receipt_json);
            } else {
                print!("{}", out.human);
            }
            if out.passed {
                0
            } else {
                1
            }
        }
        Err(e) => {
            if json {
                eprintln!(
                    "{{\"status\":\"FAIL\",\"error\":\"{}\"}}",
                    json_escape(&e)
                );
            } else {
                eprintln!("DEMO FAIL: {e}");
            }
            1
        }
    }
}

fn timeline_ok_json(t: &timeline::Timeline, payload_sha: Option<&str>) -> String {
    match payload_sha {
        Some(sha) => format!(
            "{{\"status\":\"ok\",\"version\":2,\"segments\":{},\"instructions\":{},\"payload_sha256\":\"{sha}\"}}",
            t.segments.len(),
            t.instructions.len()
        ),
        None => format!(
            "{{\"status\":\"ok\",\"version\":2,\"segments\":{},\"instructions\":{}}}",
            t.segments.len(),
            t.instructions.len()
        ),
    }
}

fn cmd_timeline(args: &[String]) -> i32 {
    if args.is_empty() {
        eprintln!("usage: moviedesk timeline verify <file> | decode <in> <out> | make-sample <out>");
        return 2;
    }
    match args[0].as_str() {
        "make-sample" => {
            if args.len() != 2 {
                eprintln!("usage: moviedesk timeline make-sample <out>");
                return 2;
            }
            let t = timeline::sample_timeline();
            let bytes = match timeline::encode(&t) {
                Ok(b) => b,
                Err(e) => {
                    println!("{{\"status\":\"error\",\"code\":\"{e}\"}}");
                    return 3;
                }
            };
            if let Err(e) = cache::atomic_write(&PathBuf::from(&args[1]), &bytes) {
                eprintln!("timeline make-sample: {e}");
                return 1;
            }
            let payload_sha = sha256_hex(&bytes[64..]);
            println!("{}", timeline_ok_json(&t, Some(&payload_sha)));
            0
        }
        "verify" => {
            if args.len() != 2 {
                eprintln!("usage: moviedesk timeline verify <file>");
                return 2;
            }
            let data = match fs::read(&args[1]) {
                Ok(d) => d,
                Err(_) => {
                    println!("{{\"status\":\"error\",\"code\":\"io_error\"}}");
                    return 3;
                }
            };
            let t = match timeline::decode(&data) {
                Ok(t) => t,
                Err(code) => {
                    println!("{{\"status\":\"error\",\"code\":\"{code}\"}}");
                    return 3;
                }
            };
            let payload_sha = sha256_hex(&data[64..]);
            println!("{}", timeline_ok_json(&t, Some(&payload_sha)));
            0
        }
        "decode" => {
            if args.len() != 3 {
                eprintln!("usage: moviedesk timeline decode <in> <out>");
                return 2;
            }
            let data = match fs::read(&args[1]) {
                Ok(d) => d,
                Err(_) => {
                    println!("{{\"status\":\"error\",\"code\":\"io_error\"}}");
                    return 3;
                }
            };
            let t = match timeline::decode(&data) {
                Ok(t) => t,
                Err(code) => {
                    println!("{{\"status\":\"error\",\"code\":\"{code}\"}}");
                    return 3;
                }
            };
            let out = match timeline::encode(&t) {
                Ok(o) => o,
                Err(code) => {
                    println!("{{\"status\":\"error\",\"code\":\"{code}\"}}");
                    return 3;
                }
            };
            if let Err(e) = cache::atomic_write(&PathBuf::from(&args[2]), &out) {
                eprintln!("timeline decode: {e}");
                return 1;
            }
            let payload_sha = sha256_hex(&data[64..]);
            println!("{}", timeline_ok_json(&t, Some(&payload_sha)));
            0
        }
        other => {
            eprintln!("timeline: unknown subcommand: {other}");
            2
        }
    }
}

fn cmd_watchdog_child(args: &[String]) -> i32 {
    if args.len() != 1 {
        return 2;
    }
    let exe = match env::current_exe() {
        Ok(e) => e,
        Err(_) => return 2,
    };
    let mut cmd = Command::new(exe);
    cmd.arg("__sleep-loop");
    let mut child = match cmd.spawn() {
        Ok(c) => c,
        Err(_) => return 2,
    };
    let text = format!("{}\n{}\n", std::process::id(), child.id());
    if fs::write(&args[0], text).is_err() {
        let _ = child.kill();
        return 2;
    }
    let _ = child.wait();
    loop {
        thread::sleep(Duration::from_secs(1));
    }
}

fn cmd_watchdog_selftest() -> i32 {
    let scratch = doctor::scratch_dir("moviedesk-watchdog-selftest");
    if let Err(e) = fs::create_dir_all(&scratch) {
        eprintln!("watchdog-selftest: create scratch: {e}");
        return 1;
    }
    let pidfile = scratch.join("pids.txt");
    let exe = match env::current_exe() {
        Ok(e) => e,
        Err(e) => {
            let _ = fs::remove_dir_all(&scratch);
            eprintln!("watchdog-selftest: current_exe: {e}");
            return 1;
        }
    };
    let mut cmd = Command::new(exe);
    cmd.arg("__watchdog-child").arg(&pidfile);
    let res = match process::run_with_watchdog(
        cmd,
        Duration::from_secs(1),
        &scratch,
        "watchdog-selftest",
    ) {
        Ok(r) => r,
        Err(e) => {
            let _ = fs::remove_dir_all(&scratch);
            eprintln!("watchdog-selftest: {e}");
            return 1;
        }
    };
    let text = fs::read_to_string(&pidfile).unwrap_or_default();
    let pids: Vec<u32> = text
        .lines()
        .filter_map(|l| l.trim().parse::<u32>().ok())
        .collect();
    let alive: Vec<u32> = pids
        .iter()
        .copied()
        .filter(|p| process::process_alive(*p))
        .collect();
    let passed = res.timed_out && pids.len() >= 2 && alive.is_empty();
    let _ = fs::remove_dir_all(&scratch);
    println!(
        "{{\"status\":\"{}\",\"timed_out\":{},\"pids\":{},\"alive_after_kill\":{},\"orphans\":{}}}",
        if passed { "PASS" } else { "FAIL" },
        res.timed_out,
        pids.len(),
        alive.len(),
        alive.len()
    );
    if passed {
        0
    } else {
        1
    }
}
