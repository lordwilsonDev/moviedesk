// Process-group watchdog: every child runs in its own process group. On timeout,
// interrupt, or error, the whole group is terminated and reaped.
use std::fs::{self, OpenOptions};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::thread;
use std::time::{Duration, Instant};

#[cfg(unix)]
use std::os::unix::process::CommandExt;

#[cfg(unix)]
const SIGINT: i32 = 2;
#[cfg(unix)]
const SIGTERM: i32 = 15;
#[cfg(unix)]
const SIGKILL: i32 = 9;

#[cfg(unix)]
extern "C" {
    fn kill(pid: i32, sig: i32) -> i32;
    fn signal(sig: i32, handler: usize) -> usize;
}

static STOP: AtomicBool = AtomicBool::new(false);
static COUNTER: AtomicU64 = AtomicU64::new(0);

#[cfg(unix)]
extern "C" fn on_signal(_sig: i32) {
    STOP.store(true, Ordering::SeqCst);
}

pub fn install_signal_handlers() {
    #[cfg(unix)]
    unsafe {
        let handler = on_signal as *const () as usize;
        signal(SIGINT, handler);
        signal(SIGTERM, handler);
    }
}


#[derive(Debug, Clone)]
pub struct RunResult {
    pub timed_out: bool,
    pub success: bool,
    pub code: Option<i32>,
    pub stdout: String,
    pub stderr: String,
}

#[cfg(unix)]
fn kill_group(pid: u32, sig: i32) {
    unsafe {
        kill(-(pid as i32), sig);
    }
}

#[cfg(not(unix))]
fn kill_group(_pid: u32, _sig: i32) {}

#[cfg(unix)]
pub fn process_alive(pid: u32) -> bool {
    unsafe { kill(pid as i32, 0) == 0 }
}

#[cfg(not(unix))]
pub fn process_alive(_pid: u32) -> bool {
    false
}

fn unique_scratch(scratch: &Path, label: &str) -> (PathBuf, PathBuf) {
    let n = COUNTER.fetch_add(1, Ordering::SeqCst);
    let pid = std::process::id();
    (
        scratch.join(format!("{label}.{pid}.{n}.out")),
        scratch.join(format!("{label}.{pid}.{n}.err")),
    )
}

fn read_and_remove(path: &Path) -> String {
    let text = fs::read(path)
        .map(|b| String::from_utf8_lossy(&b).into_owned())
        .unwrap_or_default();
    let _ = fs::remove_file(path);
    text
}

pub fn run_with_watchdog(
    mut cmd: Command,
    timeout: Duration,
    scratch: &Path,
    label: &str,
) -> Result<RunResult, String> {
    fs::create_dir_all(scratch).map_err(|e| format!("create scratch {}: {e}", scratch.display()))?;
    let (out_path, err_path) = unique_scratch(scratch, label);
    let out_file = OpenOptions::new()
        .create_new(true)
        .write(true)
        .open(&out_path)
        .map_err(|e| format!("open {}: {e}", out_path.display()))?;
    let err_file = OpenOptions::new()
        .create_new(true)
        .write(true)
        .open(&err_path)
        .map_err(|e| format!("open {}: {e}", err_path.display()))?;

    cmd.stdin(Stdio::null())
        .stdout(Stdio::from(out_file))
        .stderr(Stdio::from(err_file));
    #[cfg(unix)]
    {
        cmd.process_group(0);
    }

    let mut child: Child = cmd
        .spawn()
        .map_err(|e| format!("spawn {label}: {e}"))?;
    let pid = child.id();
    let start = Instant::now();
    let mut timed_out = false;

    loop {
        if STOP.load(Ordering::SeqCst) {
            terminate_group(&mut child, pid);
            let _ = read_and_remove(&out_path);
            let _ = read_and_remove(&err_path);
            return Err("INTERRUPTED: signal received; child process group stopped".into());
        }
        match child.try_wait() {
            Ok(Some(_)) => break,
            Ok(None) => {
                if start.elapsed() >= timeout {
                    timed_out = true;
                    break;
                }
                thread::sleep(Duration::from_millis(20));
            }
            Err(e) => {
                terminate_group(&mut child, pid);
                let _ = read_and_remove(&out_path);
                let _ = read_and_remove(&err_path);
                return Err(format!("wait {label}: {e}"));
            }
        }
    }

    if timed_out {
        terminate_group(&mut child, pid);
        let stdout = read_and_remove(&out_path);
        let stderr = read_and_remove(&err_path);
        return Ok(RunResult {
            timed_out: true,
            success: false,
            code: None,
            stdout,
            stderr,
        });
    }

    let code = match child.try_wait() {
        Ok(Some(status)) => status.code(),
        _ => None,
    };
    // Clean any surviving member of the group after the leader is reaped.
    kill_group(pid, SIGKILL);
    let stdout = read_and_remove(&out_path);
    let stderr = read_and_remove(&err_path);
    Ok(RunResult {
        timed_out: false,
        success: code == Some(0),
        code,
        stdout,
        stderr,
    })
}

fn terminate_group(child: &mut Child, pid: u32) {
    kill_group(pid, SIGTERM);
    let grace = Instant::now();
    while grace.elapsed() < Duration::from_millis(500) {
        match child.try_wait() {
            Ok(Some(_)) => break,
            Ok(None) => thread::sleep(Duration::from_millis(20)),
            Err(_) => break,
        }
    }
    kill_group(pid, SIGKILL);
    let _ = child.wait();
    // Clear any child that survived the leader inside the process group.
    kill_group(pid, SIGKILL);
}

pub fn run_simple(
    program: &str,
    args: &[String],
    timeout: Duration,
    scratch: &Path,
    label: &str,
) -> Result<RunResult, String> {
    let mut cmd = Command::new(program);
    cmd.args(args);
    run_with_watchdog(cmd, timeout, scratch, label)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn timeout_returns_structured_result() {
        let scratch = std::env::temp_dir().join(format!("moviedesk-wd-test-{}", std::process::id()));
        let result = run_simple(
            "sleep",
            &["5".to_string()],
            Duration::from_millis(200),
            &scratch,
            "sleep",
        );
        let _ = fs::remove_dir_all(&scratch);
        match result {
            Ok(r) => assert!(r.timed_out),
            Err(e) => panic!("unexpected error: {e}"),
        }
    }
}
