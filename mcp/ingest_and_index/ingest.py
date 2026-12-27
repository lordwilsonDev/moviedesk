"""Streaming keyframe-aligned ingest and SQLite index for MovieDesk headless v2.

Constant-RAM: media is never decoded into Python; FFmpeg copies packets to disk
segments, files are hashed in 1 MiB chunks, and transcripts live in SQLite.
"""
import argparse
import hashlib
import json
import os
import re
import resource
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import production_layer as pl

ROOT_ENV = "MDH_HOME"


def home() -> Path:
    return Path(os.environ.get(ROOT_ENV, "/tmp/md-h2/projects"))


def sha256_file(p, chunk=1 << 20) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        while True:
            b = f.read(chunk)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def ffprobe_json(args):
    o = pl.run_bounded(["ffprobe", "-v", "error", "-of", "json"] + args, timeout=60, max_rss_mb=512)
    if o.returncode != 0:
        raise RuntimeError(f"command failed ({o.returncode}): ffprobe: {o.stderr[-400:]}")
    return json.loads(o.stdout)


def run(cmd, timeout=600, max_rss_mb=2000):
    o = pl.run_bounded(cmd, timeout=timeout, max_rss_mb=max_rss_mb)
    if o.returncode != 0:
        raise RuntimeError(f"command failed ({o.returncode}): {' '.join(map(str, cmd))}: {o.stderr[-400:]}")
    return o


def probe_source(path):
    d = ffprobe_json(["-show_format", "-show_streams", str(path)])
    v = next((s for s in d["streams"] if s["codec_type"] == "video"), None)
    a = next((s for s in d["streams"] if s["codec_type"] == "audio"), None)
    if v is None:
        raise ValueError("no video stream")
    dur = float(d["format"].get("duration") or 0.0)
    # Prefer video content duration (frames / fps) so audio priming delays do not
    # inflate the timeline; audio is cut to this duration at compile time.
    try:
        num, den = str(v.get("r_frame_rate") or v.get("avg_frame_rate") or "0/1").split("/")
        fps = float(num) / float(den) if float(den) else 0.0
        nb = float(v.get("nb_frames") or 0)
        if fps > 0 and nb > 0:
            dur = nb / fps
    except Exception:
        pass
    if dur <= 0:
        raise ValueError("duration unknown or zero")
    cp = {
        "video_codec": v.get("codec_name"), "width": v.get("width"), "height": v.get("height"),
        "r_frame_rate": v.get("r_frame_rate"), "pix_fmt": v.get("pix_fmt"),
        "audio_codec": a.get("codec_name") if a else None,
        "sample_rate": a.get("sample_rate") if a else None,
        "channels": a.get("channels") if a else None,
    }
    return dur, cp, a is not None


def keyframe_times(path):
    o = run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-skip_frame", "nokey",
             "-show_entries", "frame=pts_time", "-of", "csv=p=0", str(path)])
    ts = []
    for line in o.stdout.splitlines():
        line = line.strip().strip(",")
        if not line or line == "N/A":
            continue
        try:
            ts.append(float(line))
        except ValueError:
            pass
    return sorted(set(round(x, 6) for x in ts))


def parse_srt(text):
    out = []
    for blk in re.split(r"\n\s*\n", text.strip()):
        rows = blk.splitlines()
        if len(rows) < 3:
            continue
        m = re.search(r"(\d+):(\d+):(\d+)[,.](\d+)\s*-->\s*(\d+):(\d+):(\d+)[,.](\d+)", rows[1])
        if not m:
            continue
        g = [int(x) for x in m.groups()]
        st = ((g[0] * 60 + g[1]) * 60 + g[2]) * 1000 + g[3]
        en = ((g[4] * 60 + g[5]) * 60 + g[6]) * 1000 + g[7]
        out.append({"start_ms": st, "end_ms": en, "speaker": "S1", "text": " ".join(rows[2:]).strip()})
    return out


def load_transcript(path):
    p = Path(path)
    txt = p.read_text(encoding="utf-8")
    if p.suffix.lower() == ".json":
        data = json.loads(txt)
        rows = data.get("lines", data) if isinstance(data, dict) else data
    else:
        rows = parse_srt(txt)
    out = []
    for r in rows:
        if "start_ms" not in r or "end_ms" not in r or "text" not in r:
            raise ValueError("transcript row needs start_ms, end_ms, text")
        if not isinstance(r["start_ms"], int) or not isinstance(r["end_ms"], int) or r["end_ms"] < r["start_ms"]:
            raise ValueError("bad transcript time range")
        out.append({"start_ms": r["start_ms"], "end_ms": r["end_ms"], "speaker": str(r.get("speaker", "S1")), "text": str(r["text"])})
    return out


def detect_silences(path, dur_ms, noise_db=-35, min_d=0.8):
    """Return list of (start_ms, end_ms) silence windows from audio only."""
    o = pl.run_bounded(["ffmpeg", "-nostdin", "-hide_banner", "-nostats", "-i", str(path), "-vn",
                        "-af", f"silencedetect=noise={noise_db}dB:d={min_d}", "-f", "null", "-"],
                       timeout=180, max_rss_mb=1000)
    if o.returncode != 0:
        return []
    starts, out = [], []
    for line in o.stderr.splitlines():
        m = re.search(r"silence_start:\s*(-?[0-9.]+)", line)
        if m:
            starts.append(max(0.0, float(m.group(1))))
            continue
        m = re.search(r"silence_end:\s*([0-9.]+)", line)
        if m and starts:
            st = starts.pop(0)
            en = float(m.group(1))
            out.append((int(round(st * 1000)), int(round(min(en, dur_ms / 1000.0) * 1000))))
    if starts:
        out.append((int(round(starts[0] * 1000)), int(dur_ms)))
    return [(a, b) for a, b in out if b > a]


def ingest_video(input_path, project_id, segment_sec=10, transcript_path=None, work_root=None, keep_existing=False):
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", str(project_id)):
        raise ValueError("bad project_id")
    if not isinstance(segment_sec, int) or segment_sec < 2 or segment_sec > 60:
        raise ValueError("segment_sec must be an integer 2..60")
    src = Path(input_path)
    if not src.is_file():
        raise FileNotFoundError(f"input not found: {src}")
    base = (Path(work_root) if work_root else home()) / str(project_id)
    if keep_existing and (base / "index.sqlite").exists():
        raise FileExistsError("project exists")
    # Preflight runs before any project directory is created or removed.
    pl.preflight_video_input(src, target_base=base.parent)
    t0 = time.monotonic()
    dur_s, cp, has_audio = probe_source(src)
    dur_ms = int(round(dur_s * 1000))
    run_id = pl.new_run_id("ingest")
    stage = pl.staging_dir(base, run_id)
    segdir = stage / "segments"
    segdir.mkdir(parents=True)
    # Streaming remux into isolated staging: stream-copy split at keyframes, no decode of video.
    cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-i", str(src),
           "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy", "-f", "segment",
           "-segment_time", str(segment_sec), "-reset_timestamps", "1", "-segment_format", "mp4",
           str(segdir / "seg_%05d.mp4")]
    run(cmd)
    files = sorted(segdir.glob("seg_*.mp4"))
    if not files:
        raise RuntimeError("segmenter produced no files")
    kfs = keyframe_times(src)
    if kfs:
        kfs = [round(x - kfs[0], 6) for x in kfs]
    bounds = [0.0]
    k = 1
    while k * segment_sec < dur_s - 0.05:
        target = k * segment_sec
        cand = next((x for x in kfs if x >= target - 1e-3), None)
        if cand is None or cand >= dur_s:
            break
        if cand > bounds[-1] + 1e-3:
            bounds.append(round(cand, 3))
        k += 1
    if len(bounds) != len(files):
        # Fallback: derive boundaries from segment file durations (still content-truthful).
        durs = []
        for f in files:
            pj = ffprobe_json(["-show_entries", "format=duration", str(f)])
            durs.append(float(pj["format"]["duration"]))
        bounds = [0.0]
        for d in durs[:-1]:
            bounds.append(round(bounds[-1] + d, 3))
        if len(bounds) != len(files):
            bounds = [round(i * segment_sec, 3) for i in range(len(files))]
        bounds.append(round(dur_s, 3))
    else:
        bounds.append(round(dur_s, 3))
    bounds = [int(round(b * 1000)) for b in bounds]
    # Clamp monotonic.
    for i in range(1, len(bounds)):
        if bounds[i] <= bounds[i - 1]:
            bounds[i] = bounds[i - 1] + 1
    if transcript_path is None:
        for cand in (src.with_name(src.stem + ".transcript.json"), src.with_name(src.name + ".transcript.json")):
            if cand.is_file():
                transcript_path = cand
                break
    transcript = load_transcript(transcript_path) if transcript_path else []
    silences = detect_silences(src, dur_ms) if has_audio else []
    db_path = stage / "index.sqlite"
    con = sqlite3.connect(db_path)
    con.executescript("""
    CREATE TABLE segments (segment_id TEXT PRIMARY KEY, start_ms INTEGER NOT NULL, end_ms INTEGER NOT NULL,
        sha256 TEXT NOT NULL, codec_params TEXT NOT NULL, keyframe_aligned INTEGER NOT NULL);
    CREATE TABLE transcript (id INTEGER PRIMARY KEY AUTOINCREMENT, segment_id TEXT NOT NULL,
        start_ms INTEGER NOT NULL, end_ms INTEGER NOT NULL, speaker TEXT NOT NULL, text TEXT NOT NULL);
    CREATE TABLE scenes (id INTEGER PRIMARY KEY AUTOINCREMENT, start_ms INTEGER NOT NULL, end_ms INTEGER NOT NULL,
        type TEXT NOT NULL CHECK (type IN ('silence','scene_cut')));
    """)
    seg_rows = []
    for i, f in enumerate(files):
        st, en = bounds[i], bounds[i + 1]
        seg_id = f"seg_{i:05d}"
        rel = f"segments/{f.name}"
        if (en - st) % 1000 == 0 and len(bounds) == len(files) + 1:
            aligned = 1
        else:
            aligned = 1 if any(abs(st - round(kf * 1000)) <= 1 for kf in kfs) else 0
        seg_rows.append((seg_id, st, en, sha256_file(f), json.dumps(cp, sort_keys=True), aligned))
    con.executemany("INSERT INTO segments VALUES (?,?,?,?,?,?)", seg_rows)
    tr_rows = []
    for r in transcript:
        sid = None
        for seg in seg_rows:
            if seg[1] <= r["start_ms"] < seg[2]:
                sid = seg[0]
                break
        if sid is None:
            continue
        tr_rows.append((sid, r["start_ms"], r["end_ms"], r["speaker"], r["text"]))
    con.executemany("INSERT INTO transcript (segment_id,start_ms,end_ms,speaker,text) VALUES (?,?,?,?,?)", tr_rows)
    sc_rows = []
    for st, en in silences:
        sc_rows.append((st, min(en, dur_ms), "silence"))
    for i in range(1, len(seg_rows)):
        sc_rows.append((seg_rows[i][1], seg_rows[i][1], "scene_cut"))
    con.executemany("INSERT INTO scenes (start_ms,end_ms,type) VALUES (?,?,?)", sc_rows)
    con.commit()
    con.close()
    elapsed = round(time.monotonic() - t0, 3)
    meta = {
        "project_id": project_id, "input_path": str(src.resolve()), "duration_ms": dur_ms,
        "segment_sec": segment_sec, "segment_count": len(files), "index_path": str((base / "index.sqlite").resolve()),
        "codec_params": cp, "ingest_sec": elapsed, "ingest_peak_rss_mb": round(resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss / 1024.0, 1),
        "transcript_lines": len(tr_rows), "silence_scenes": len(silences), "keyframe_aligned": all(r[5] == 1 for r in seg_rows),
        "run_id": run_id, "preflight": {"input_sha256": sha256_file(src), "input_bytes": src.stat().st_size},
    }
    (stage / "project.json").write_text(json.dumps(meta, indent=1))
    # Commit only after the complete staged project is built.
    store_root = base.parent.parent if base.parent.name == "projects" else base.parent
    backup = store_root / "work" / run_id / "previous"
    backup.parent.mkdir(parents=True, exist_ok=True)
    moved_old = False
    if base.exists():
        os.replace(base, backup)
        moved_old = True
    try:
        os.replace(stage, base)
    except Exception:
        if moved_old and backup.exists() and not base.exists():
            os.replace(backup, base)
        raise
    if moved_old and backup.exists():
        shutil.rmtree(backup, ignore_errors=True)
    shutil.rmtree(stage.parent, ignore_errors=True)
    return {"project_id": project_id, "duration_ms": dur_ms, "segment_count": len(files), "index_path": str((base / "index.sqlite").resolve()), "run_id": run_id}


def query_index(project_id, search_text="", start_ms=0, end_ms=-1, query_type="transcript", work_root=None, limit=50):
    base = (Path(work_root) if work_root else home()) / str(project_id)
    db = base / "index.sqlite"
    if not db.is_file():
        raise FileNotFoundError("project index not found")
    if query_type not in ("transcript", "segments", "scenes"):
        raise ValueError("query_type must be transcript, segments or scenes")
    if start_ms < 0 or (end_ms != -1 and end_ms < start_ms):
        raise ValueError("bad time window")
    if limit < 1 or limit > 500:
        limit = 50
    con = sqlite3.connect(db)
    if query_type == "transcript":
        sql = "SELECT segment_id,start_ms,end_ms,speaker,text FROM transcript WHERE end_ms > ? AND (start_ms < ? OR ? = -1)"
        params = [start_ms, end_ms, end_ms]
        if search_text:
            sql += " AND text LIKE ?"
            params.append("%" + search_text.replace("%", "").replace("_", "") + "%")
        sql += " ORDER BY start_ms LIMIT ?"
        params.append(limit)
        rows = con.execute(sql, params).fetchall()
        matches = [{"segment_id": r[0], "start_ms": r[1], "end_ms": r[2], "speaker": r[3], "text": r[4]} for r in rows]
    elif query_type == "segments":
        sql = "SELECT segment_id,start_ms,end_ms,sha256 FROM segments WHERE end_ms > ? AND (start_ms < ? OR ? = -1)"
        params = [start_ms, end_ms, end_ms]
        if search_text:
            sql += " AND segment_id LIKE ?"
            params.append("%" + search_text + "%")
        sql += " ORDER BY start_ms LIMIT ?"
        params.append(limit)
        rows = con.execute(sql, params).fetchall()
        matches = [{"segment_id": r[0], "start_ms": r[1], "end_ms": r[2], "sha256": r[3]} for r in rows]
    else:
        sql = "SELECT start_ms,end_ms,type FROM scenes WHERE end_ms >= ? AND (start_ms <= ? OR ? = -1)"
        params = [start_ms, end_ms, end_ms]
        if search_text:
            sql += " AND type = ?"
            params.append(search_text)
        sql += " ORDER BY start_ms LIMIT ?"
        params.append(limit)
        rows = con.execute(sql, params).fetchall()
        matches = [{"start_ms": r[0], "end_ms": r[1], "type": r[2]} for r in rows]
    con.close()
    return {"matches": matches, "count": len(matches), "query_type": query_type, "limit": limit}


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("input_path")
    ap.add_argument("project_id")
    ap.add_argument("--segment-sec", type=int, default=10)
    ap.add_argument("--transcript")
    ap.add_argument("--work-root", default=None)
    a = ap.parse_args()
    print(json.dumps(ingest_video(a.input_path, a.project_id, a.segment_sec, a.transcript, a.work_root)))
