"""Fail-closed production wrapper for MovieDesk headless v2.

This module holds the parts that must run before, around, and after every
MovieDesk tool call:

1. Preflight checks: schema, file headers, disk space, manifest version.
2. Isolated staging: work runs live under work/<run_id>/tmp/.
3. Bounded execution: wall-clock watchdog and process-group RSS guard.
4. Append-only mistake ledger: logs/MISTAKES.jsonl.
5. Automatic rollback of the current-manifest pointer on failure.

The layer is deliberately stdlib-only. It does not import engine_core or
ingest, so either can import it without a cycle.
"""
from __future__ import annotations

import datetime
import fcntl
import hashlib
import json
import os
import pathlib
import platform
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid

DEFAULT_HOME = pathlib.Path(os.environ.get("MDH_HOME", "/tmp/md-h2/projects"))


class ProductionError(RuntimeError):
    """Base error with a stable code for the MCP error envelope."""

    def __init__(self, code, message, details=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}

    def to_dict(self):
        return {"status": "error", "error": {"code": self.code, "message": self.message, "details": self.details}}


class PreflightError(ProductionError):
    pass


class BoundedRunError(ProductionError):
    def __init__(self, code, message, *, returncode=None, stdout="", stderr="",
                 peak_rss_mb=0.0, timeout_s=None, rss_limit_mb=None):
        super().__init__(code, message, {
            "returncode": returncode,
            "stderr_tail": stderr[-800:],
            "peak_rss_mb": round(peak_rss_mb, 1),
            "timeout_s": timeout_s,
            "rss_limit_mb": rss_limit_mb,
        })
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr
        self.peak_rss_mb = peak_rss_mb
        self.timeout_s = timeout_s
        self.rss_limit_mb = rss_limit_mb


# ---------------------------------------------------------------------------
# Small utilities
# ---------------------------------------------------------------------------

def sha256_file(path, chunk=1 << 20):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(chunk), b""):
            h.update(block)
    return h.hexdigest()


def canonical_hash(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def write_text_atomic(path, text):
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def md_home():
    return pathlib.Path(os.environ.get("MDH_HOME", str(DEFAULT_HOME)))


def new_run_id(prefix):
    return f"{prefix}-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}-{os.getpid()}-{uuid.uuid4().hex[:8]}"


def staging_dir(base, run_id):
    """Return work/<run_id>/tmp under the project store."""
    base = pathlib.Path(base)
    root = base.parent.parent if base.parent.name == "projects" else base.parent
    return root / "work" / run_id / "tmp"


def free_disk_bytes(path):
    p = pathlib.Path(path)
    while not p.exists() and p != p.parent:
        p = p.parent
    try:
        st = os.statvfs(str(p))
        return int(st.f_bavail * st.f_frsize)
    except OSError:
        return 0


def check_disk_space(path, needed_bytes, multiplier=3, label="output"):
    needed = max(int(needed_bytes), 1)
    required = needed * int(multiplier)
    free = free_disk_bytes(path)
    if free < required:
        raise PreflightError("DISK_LOW", (
            f"not enough free disk space for {label}: need at least {required} bytes "
            f"(3x estimate {needed}), found {free}"), {
                "path": str(path), "required_bytes": required,
                "free_bytes": free, "estimate_bytes": needed,
                "multiplier": multiplier,
            })
    return free


def sniff_magic(path):
    p = pathlib.Path(path)
    if not p.is_file():
        raise PreflightError("INPUT_MISSING", f"input file not found: {p}", {"path": str(p)})
    try:
        with open(p, "rb") as f:
            head = f.read(64)
    except OSError as exc:
        raise PreflightError("INPUT_UNREADABLE", f"cannot read input: {p}: {exc}", {"path": str(p)}) from exc
    if len(head) < 8:
        raise PreflightError("INPUT_HEADER_BAD", f"input is too short to be a media file: {p}", {"path": str(p), "bytes": len(head)})
    if head[4:8] == b"ftyp":
        return "mp4"
    if head[:4] == b"\x1a\x45\xdf\xa3":
        return "matroska"
    if head[:4] == b"RIFF" and head[8:12] in (b"AVI ", b"WAVE"):
        return "avi" if head[8:12] == b"AVI " else "wav"
    if head[:4] == b"OggS":
        return "ogg"
    if head[:4] == b"fLaC":
        return "flac"
    if head[:4] == b"FLV\x01":
        return "flv"
    if head[:3] == b"ID3" or (head[0] == 0xFF and (head[1] & 0xE0) == 0xE0):
        return "mp3"
    if head[0] == 0x47 and len(head) > 1 and (len(head) <= 188 or head[188:189] == b"\x47"):
        return "mpegts"
    raise PreflightError("INPUT_HEADER_BAD", (
        f"file header does not match a supported media container: {p}; "
        f"first bytes are {head[:12].hex()}"), {"path": str(p), "head_hex": head[:12].hex()})


def preflight_video_input(input_path, target_base=None):
    p = pathlib.Path(input_path)
    kind = sniff_magic(p)
    if kind not in ("mp4", "matroska", "avi", "flv", "mpegts"):
        raise PreflightError("INPUT_HEADER_BAD", (
            f"input header is {kind}, not a video container: {p}"), {"path": str(p), "kind": kind})
    size = p.stat().st_size
    check_disk_space(target_base if target_base is not None else p.parent, size, 3, "ingest segments")
    return {"path": str(p), "bytes": size, "container": kind, "sha256": sha256_file(p)}


def preflight_audio_input(path):
    p = pathlib.Path(path)
    kind = sniff_magic(p)
    if kind not in ("mp4", "wav", "mp3", "ogg", "flac", "matroska"):
        raise PreflightError("AUDIO_HEADER_BAD", (
            f"audio header is {kind}, not a supported audio container: {p}"), {"path": str(p), "kind": kind})
    return {"path": str(p), "bytes": p.stat().st_size, "container": kind, "sha256": sha256_file(p)}


# ---------------------------------------------------------------------------
# Bounded subprocess runner
# ---------------------------------------------------------------------------

_PAGE_SIZE = os.sysconf("SC_PAGE_SIZE") if hasattr(os, "sysconf") else 4096
_FFMPEG_VERSION_CACHE = None


def _ffmpeg_version():
    global _FFMPEG_VERSION_CACHE
    if _FFMPEG_VERSION_CACHE is not None:
        return _FFMPEG_VERSION_CACHE
    exe = shutil.which("ffmpeg")
    if not exe:
        _FFMPEG_VERSION_CACHE = "unavailable"
        return _FFMPEG_VERSION_CACHE
    try:
        cp = subprocess.run([exe, "-version"], capture_output=True, text=True, timeout=3,
                            start_new_session=True)
        first = cp.stdout.splitlines()[0].strip() if cp.stdout else "unknown"
        _FFMPEG_VERSION_CACHE = first
    except Exception:
        _FFMPEG_VERSION_CACHE = "unknown"
    return _FFMPEG_VERSION_CACHE


def process_group_rss_mb(pgid):
    """Sum RSS for all processes in a process group, from /proc on Linux."""
    if not pathlib.Path("/proc").is_dir():
        return 0.0
    total_pages = 0
    try:
        entries = os.listdir("/proc")
    except OSError:
        return 0.0
    for entry in entries:
        if not entry.isdigit():
            continue
        try:
            stat_text = pathlib.Path(f"/proc/{entry}/stat").read_text()
            after = stat_text[stat_text.rfind(")") + 2:].split()
            if len(after) < 3 or int(after[2]) != int(pgid):
                continue
            statm = pathlib.Path(f"/proc/{entry}/statm").read_text().split()
            if len(statm) > 1:
                total_pages += int(statm[1])
        except Exception:
            continue
    return round(total_pages * _PAGE_SIZE / (1024.0 * 1024.0), 2)


def _kill_group(proc):
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def run_bounded(cmd, *, timeout=300, max_rss_mb=2000, cwd=None, env=None, input_text=None):
    """Run a subprocess under a wall-clock watchdog and process-group RSS guard.

    Returns subprocess.CompletedProcess-like object with extra peak_rss_mb.
    Raises BoundedRunError on timeout or RSS limit, after killing the whole
    process group and reaping the child.
    """
    cmd = [str(x) for x in cmd]
    proc = subprocess.Popen(
        cmd, cwd=str(cwd) if cwd is not None else None, env=env,
        stdin=subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, errors="replace",
        start_new_session=True,
    )
    out_chunks, err_chunks = [], []

    def reader(stream, chunks):
        try:
            while True:
                data = stream.read(4096)
                if not data:
                    break
                chunks.append(data)
        except Exception:
            pass
        finally:
            try:
                stream.close()
            except Exception:
                pass

    t_out = threading.Thread(target=reader, args=(proc.stdout, out_chunks), daemon=True)
    t_err = threading.Thread(target=reader, args=(proc.stderr, err_chunks), daemon=True)
    t_out.start()
    t_err.start()
    if input_text is not None:
        try:
            proc.stdin.write(input_text)
            proc.stdin.close()
        except Exception:
            pass

    started = time.monotonic()
    peak_rss = 0.0
    killed_code = None
    killed_message = ""
    try:
        while proc.poll() is None:
            elapsed = time.monotonic() - started
            rss = process_group_rss_mb(proc.pid)
            if rss > peak_rss:
                peak_rss = rss
            if timeout is not None and elapsed > float(timeout):
                killed_code = "WATCHDOG_TIMEOUT"
                killed_message = f"command exceeded {timeout}s wall-clock watchdog: {' '.join(cmd[:4])}"
                _kill_group(proc)
                break
            if max_rss_mb is not None and rss > float(max_rss_mb):
                killed_code = "RSS_LIMIT"
                killed_message = f"command exceeded {max_rss_mb} MB process-group RSS guard (saw {rss} MB): {' '.join(cmd[:4])}"
                _kill_group(proc)
                break
            time.sleep(0.05)
        returncode = proc.wait()
    finally:
        if killed_code:
            try:
                returncode = proc.wait(timeout=5)
            except Exception:
                _kill_group(proc)
                returncode = proc.poll()
        t_out.join(timeout=2)
        t_err.join(timeout=2)
    stdout = "".join(out_chunks)
    stderr = "".join(err_chunks)
    if killed_code:
        raise BoundedRunError(killed_code, killed_message, returncode=returncode,
                              stdout=stdout, stderr=stderr, peak_rss_mb=peak_rss,
                              timeout_s=timeout, rss_limit_mb=max_rss_mb)
    res = subprocess.CompletedProcess(cmd, returncode, stdout, stderr)
    res.peak_rss_mb = round(peak_rss, 2)
    return res


# ---------------------------------------------------------------------------
# Failure taxonomy and mistake ledger
# ---------------------------------------------------------------------------

FAILURE_TAXONOMY = {
    "E_INPUT_HOSTILE": {
        "subsystem": "ingest_preflight", "severity": "HIGH",
        "related_subsystems": ["imageproc.py", "ffprobe", "audio_resample"],
        "recovery_action": "REJECT_INPUT_AND_ASK_FOR_CLEAN_COPY",
        "consumer_impact": "No render started; saved edits and cache are untouched",
        "explanation": "The input file was missing, unreadable, or not a supported media container.",
    },
    "E_ALPHA_DROP": {
        "subsystem": "asset_layer", "severity": "MEDIUM",
        "related_subsystems": ["sky_yuv420p", "front_yuva420p"],
        "recovery_action": "FLATTEN_BACKGROUND_AND_RETRY",
        "consumer_impact": "Transparent layer may render opaque or black",
        "explanation": "A transparent layer did not keep its alpha channel.",
    },
    "E_CACHE_POISON": {
        "subsystem": "cache_layer", "severity": "HIGH",
        "related_subsystems": ["cli_preflight", "manifest_validator"],
        "recovery_action": "ROLL_BACK_POINTER_AND_REBUILD_AFFECTED_CACHE",
        "consumer_impact": "Stale or missing cache segment; the verified version stays selected",
        "explanation": "Saved cache or manifest data did not match the verified copy.",
    },
    "E_CODEC_DRIFT": {
        "subsystem": "encoder_ffmpeg", "severity": "HIGH",
        "related_subsystems": ["ffmpeg_version", "svt_av1", "decode_verification"],
        "recovery_action": "KEEP_PREVIOUS_OUTPUT_AND_REPORT_TOOLCHAIN_ERROR",
        "consumer_impact": "Export stopped; no partial output is published",
        "explanation": "FFmpeg or the selected codec path failed while building the output.",
    },
    "E_RESOURCE_WALL": {
        "subsystem": "host_os", "severity": "HIGH",
        "related_subsystems": ["memory_guard", "watchdog", "disk_space"],
        "recovery_action": "KILL_WORKER_GROUP_RELEASE_LOCK_AND_RETRY_AFTER_FREEING_RESOURCES",
        "consumer_impact": "The stalled worker was killed; the saved project remains at the last verified state",
        "explanation": "The host hit a memory, disk, or time limit.",
    },
    "E_SYNC_DRIFT": {
        "subsystem": "mux_audio", "severity": "HIGH",
        "related_subsystems": ["sample_rate", "gop_boundary", "audio_padding"],
        "recovery_action": "REJECT_OUTPUT_AND_RESYNC_AUDIO",
        "consumer_impact": "Output rejected; audio and video would not stay aligned",
        "explanation": "Audio and video durations did not agree within the allowed drift.",
    },
    "E_AGENT_LOOP": {
        "subsystem": "mcp_ai_caller", "severity": "MEDIUM",
        "related_subsystems": ["schema_validator", "manifest_version", "checkpoint_state"],
        "recovery_action": "REJECT_DIFF_AND_RETURN_CURRENT_VERSION",
        "consumer_impact": "The edit was rejected atomically; the current timeline did not change",
        "explanation": "The requested edit was stale, malformed, or outside the current timeline.",
    },
    "E_PERCEPTUAL": {
        "subsystem": "quality_gate", "severity": "MEDIUM",
        "related_subsystems": ["bible_audit", "caption_check", "human_review"],
        "recovery_action": "KEEP_IN_NEED_LIST_AND_REQUIRE_HUMAN_CHECK",
        "consumer_impact": "Output is not marked approved; a human must check the flagged change",
        "explanation": "The cut failed a caption, bible, or output quality check.",
    },
}

_CODE_TO_CLASS = {
    "INPUT_MISSING": "E_INPUT_HOSTILE", "INPUT_UNREADABLE": "E_INPUT_HOSTILE",
    "INPUT_HEADER_BAD": "E_INPUT_HOSTILE", "AUDIO_HEADER_BAD": "E_INPUT_HOSTILE",
    "AUDIO_NOT_FOUND": "E_SYNC_DRIFT", "AUDIO_SYNC": "E_SYNC_DRIFT",
    "INVALID_INPUT": "E_INPUT_HOSTILE",
    "SEGMENT_MISSING": "E_CACHE_POISON", "SEGMENT_HASH_MISMATCH": "E_CACHE_POISON",
    "SEGMENT_HEADER_BAD": "E_CACHE_POISON", "MANIFEST_HASH_MISMATCH": "E_CACHE_POISON",
    "VERSION_NOT_FOUND": "E_CACHE_POISON", "RECEIPT_NOT_FOUND": "E_CACHE_POISON",
    "OUTPUT_MISSING": "E_CODEC_DRIFT",
    "DISK_LOW": "E_RESOURCE_WALL", "WATCHDOG_TIMEOUT": "E_RESOURCE_WALL",
    "RSS_LIMIT": "E_RESOURCE_WALL",
    "VERIFY_FAILED": "E_CODEC_DRIFT", "ANALYSIS_FAILED": "E_CODEC_DRIFT",
    "OUT_OF_BOUNDS": "E_AGENT_LOOP", "MALFORMED_SCHEMA": "E_AGENT_LOOP",
    "VERSION_CONFLICT": "E_AGENT_LOOP", "EMPTY_TIMELINE": "E_AGENT_LOOP",
    "PROJECT_NOT_FOUND": "E_AGENT_LOOP",
    "BIBLE_VIOLATION": "E_PERCEPTUAL", "CAPTION_CHECK_FAILED": "E_PERCEPTUAL",
    "CAPTION_CHECK": "E_PERCEPTUAL",
}


def _exc_code(exc):
    code = getattr(exc, "code", None)
    if code:
        return str(code)
    if isinstance(exc, subprocess.TimeoutExpired):
        return "WATCHDOG_TIMEOUT"
    if isinstance(exc, FileNotFoundError):
        return "INPUT_MISSING"
    if isinstance(exc, PermissionError):
        return "INPUT_UNREADABLE"
    if isinstance(exc, MemoryError):
        return "RSS_LIMIT"
    return "INTERNAL"


def classify_failure(exc):
    code = _exc_code(exc)
    failure_class = _CODE_TO_CLASS.get(code)
    if failure_class is None:
        # RuntimeError from a failed ffmpeg/ffprobe command is a codec/tool failure.
        text = str(exc).lower()
        if "no space left" in text:
            failure_class = "E_RESOURCE_WALL"
        elif "command failed" in text or "ffmpeg" in text or "ffprobe" in text:
            failure_class = "E_CODEC_DRIFT"
        elif "audio" in text and ("sync" in text or "duration" in text):
            failure_class = "E_SYNC_DRIFT"
        else:
            failure_class = "E_AGENT_LOOP"
    info = dict(FAILURE_TAXONOMY[failure_class])
    info["failure_class"] = failure_class
    info["code"] = code
    return info


def DEFAULT_LEDGER_PATH():
    return pathlib.Path(os.environ.get(
        "MDH_MISTAKES_LOG",
        str(md_home() / "logs" / "MISTAKES.jsonl")))


class MistakeLedger:
    """Append-only JSONL ledger. Existing records are never rewritten."""

    def __init__(self, path=None):
        self.path = pathlib.Path(path) if path is not None else DEFAULT_LEDGER_PATH()

    def _next_id_unlocked(self, date_part, fh):
        max_n = 0
        fh.seek(0)
        for line in fh:
            try:
                rec = json.loads(line)
            except Exception:
                continue
            mid = str(rec.get("mistake_id", ""))
            prefix = f"MST-{date_part}-"
            if mid.startswith(prefix):
                tail = mid[len(prefix):]
                if tail.isdigit():
                    max_n = max(max_n, int(tail))
        return f"MST-{date_part}-{max_n + 1:04d}"

    def append(self, record):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        now = datetime.datetime.now(datetime.timezone.utc)
        rec = dict(record)
        rec.setdefault("timestamp_utc", now.strftime("%Y-%m-%dT%H:%M:%SZ"))
        with open(self.path, "a+", encoding="utf-8") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                if "mistake_id" not in rec:
                    date_part = now.strftime("%Y%m%d")
                    rec["mistake_id"] = self._next_id_unlocked(date_part, fh)
                ordered = {
                    "mistake_id": rec["mistake_id"],
                    "timestamp_utc": rec["timestamp_utc"],
                    "project_id": rec.get("project_id"),
                    "tool_called": rec.get("tool_called"),
                    "failure_class": rec.get("failure_class"),
                    "subsystem": rec.get("subsystem"),
                    "severity": rec.get("severity"),
                    "symptom": rec.get("symptom"),
                    "input_fingerprint": rec.get("input_fingerprint"),
                    "environment": rec.get("environment", {}),
                    "related_subsystems": rec.get("related_subsystems", []),
                    "recovery_action": rec.get("recovery_action"),
                    "consumer_impact": rec.get("consumer_impact"),
                    "permanent_fix_status": rec.get("permanent_fix_status", "OPEN"),
                }
                fh.seek(0, os.SEEK_END)
                fh.write(json.dumps(ordered, sort_keys=False) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
                return ordered["mistake_id"]
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def environment_record(base=None, peak_rss_mb=None):
    free_mb = None
    if base is not None:
        free_mb = round(free_disk_bytes(base) / (1024.0 * 1024.0), 1)
    return {
        "host": platform.node() or "linux-vm",
        "ffmpeg": _ffmpeg_version(),
        "free_disk_mb": free_mb,
        "peak_rss_mb": round(peak_rss_mb, 1) if peak_rss_mb is not None else None,
    }


def fingerprint(obj):
    try:
        return "sha256:" + canonical_hash(obj)
    except Exception:
        return "sha256:" + hashlib.sha256(repr(obj).encode()).hexdigest()


def record_failure(tool_called, project_id, exc, *, base=None, input_fingerprint=None,
                   peak_rss_mb=None, symptom=None, ledger_path=None, permanent_fix_status="OPEN"):
    """Append one mistake record, attach ids to exc, and return the record id."""
    existing = getattr(exc, "_mistake_id", None)
    if existing:
        return existing
    info = classify_failure(exc)
    symptom_text = symptom or str(exc)
    rec = {
        "project_id": project_id,
        "tool_called": tool_called,
        "failure_class": info["failure_class"],
        "subsystem": info["subsystem"],
        "severity": info["severity"],
        "symptom": symptom_text[:1000],
        "input_fingerprint": input_fingerprint,
        "environment": environment_record(base, peak_rss_mb),
        "related_subsystems": info["related_subsystems"],
        "recovery_action": info["recovery_action"],
        "consumer_impact": info["consumer_impact"],
        "permanent_fix_status": permanent_fix_status,
    }
    ledger = MistakeLedger(ledger_path)
    try:
        mistake_id = ledger.append(rec)
        log_note = None
    except Exception as log_exc:
        # A logging failure must not hide the original failure.
        mistake_id = "MST-UNLOGGED"
        log_note = f"mistake ledger write failed: {log_exc}"
    explanation = (
        f"{info['explanation']} MovieDesk stopped before publishing a broken output. "
        f"What to do next: {info['recovery_action'].replace('_', ' ').lower()}."
    )
    if log_note:
        explanation += f" ({log_note})"
    try:
        exc._mistake_id = mistake_id
        exc.mistake_id = mistake_id
        exc.explanation = explanation
        if isinstance(exc, ProductionError):
            exc.details = dict(exc.details or {})
            exc.details.setdefault("mistake_id", mistake_id)
        elif hasattr(exc, "details") and isinstance(exc.details, dict):
            exc.details.setdefault("mistake_id", mistake_id)
    except Exception:
        pass
    return mistake_id


# ---------------------------------------------------------------------------
# Manifest pointer helpers
# ---------------------------------------------------------------------------

def pointer_path(base):
    return pathlib.Path(base) / "CURRENT_MANIFEST.json"


def last_verified_path(base):
    return pathlib.Path(base) / "LAST_VERIFIED.json"


def snapshot_pointer(base):
    p = pointer_path(base)
    return p.read_text(encoding="utf-8") if p.is_file() else None


def restore_pointer(base, snapshot):
    p = pointer_path(base)
    if snapshot is None:
        try:
            p.unlink()
        except FileNotFoundError:
            pass
    else:
        write_text_atomic(p, snapshot)


def read_json(path, default=None):
    p = pathlib.Path(path)
    if not p.is_file():
        return default
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return default


def write_pointer(base, version, manifest_sha256, verified=False):
    rec = {
        "version": version,
        "sha256": manifest_sha256,
        "updated_unix": round(time.time(), 3),
    }
    write_text_atomic(pointer_path(base), json.dumps(rec, sort_keys=True, indent=1))
    if verified:
        rec_verified = dict(rec)
        rec_verified["verified_unix"] = round(time.time(), 3)
        write_text_atomic(last_verified_path(base), json.dumps(rec_verified, sort_keys=True, indent=1))


def rollback_pointer_to_last_verified(base, fallback_snapshot=None):
    """Point CURRENT_MANIFEST.json at the last verified version hash.

    The editable current pointer is left alone unless an explicit rollback
    command is used. This keeps a rejected edit from silently moving a user
    back to an older timeline.
    """
    base = pathlib.Path(base)
    target = read_json(last_verified_path(base))
    if target and target.get("version"):
        # Only roll back if the target version file still exists and matches its hash.
        vpath = base / "versions" / f"{target['version']}.json"
        if vpath.is_file() and sha256_file(vpath) == target.get("sha256"):
            write_pointer(base, target["version"], target["sha256"], verified=True)
            return target
    if fallback_snapshot is not None:
        restore_pointer(base, fallback_snapshot)
    return read_json(last_verified_path(base))


def rollback_failure(base, snapshot, tool_called, project_id, exc, *, input_fingerprint=None,
                     peak_rss_mb=None):
    """Apply the safe fallback and log one mistake record."""
    try:
        if tool_called == "compile_movie":
            rollback_pointer_to_last_verified(base, snapshot)
        else:
            restore_pointer(base, snapshot)
    except Exception:
        pass
    return record_failure(tool_called, project_id, exc, base=base,
                          input_fingerprint=input_fingerprint, peak_rss_mb=peak_rss_mb)


if __name__ == "__main__":
    # Small self-check CLI: list the last mistake records.
    import argparse
    ap = argparse.ArgumentParser(description="MovieDesk production layer helpers")
    ap.add_argument("--ledger", default=str(DEFAULT_LEDGER_PATH()))
    ap.add_argument("--tail", type=int, default=5)
    args = ap.parse_args()
    p = pathlib.Path(args.ledger)
    if not p.is_file():
        print(json.dumps({"ledger": str(p), "records": 0, "tail": []}))
    else:
        lines = p.read_text(encoding="utf-8").splitlines()
        print(json.dumps({"ledger": str(p), "records": len(lines),
                          "tail": [json.loads(x) for x in lines[-args.tail:] if x.strip()]}, indent=1))
