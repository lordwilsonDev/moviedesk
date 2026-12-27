"""MovieDesk headless v2 engine core: manifests, versions, locks, compile, verify, bible, captions.

All mutating calls take a per-film advisory lock and write via temp file + fsync + rename.
Validation happens before any disk write. Errors carry a JSON code.
"""
import contextlib
import copy
import fcntl
import hashlib
import json
import os
import resource
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ingest import home, sha256_file, ffprobe_json, run, query_index  # noqa: E402
import production_layer as pl  # noqa: E402

ALLOWED_OPS = ("cut", "swap_audio", "reorder", "trim_silence")


class EngineError(Exception):
    def __init__(self, code, message, details=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}
        self.mistake_id = None
        self.explanation = None

    def to_dict(self):
        err = {"code": self.code, "message": self.message, "details": self.details}
        if self.mistake_id:
            err["mistake_id"] = self.mistake_id
        if self.explanation:
            err["explanation"] = self.explanation
        return {"status": "error", "error": err}


def peak_rss_mb():
    return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0, 1)


def child_rss_mb():
    return round(resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss / 1024.0, 1)


def project_dir(project_id, work_root=None):
    return (Path(work_root) if work_root else home()) / str(project_id)


def canonical_hash(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def atomic_write_text(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp.{os.getpid()}")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    try:
        dfd = os.open(str(path.parent), os.O_DIRECTORY)
        os.fsync(dfd)
        os.close(dfd)
    except OSError:
        pass


@contextlib.contextmanager
def film_lock(base: Path, project_id="", wait=False):
    base.mkdir(parents=True, exist_ok=True)
    f = open(base / "film.lock", "a+")
    flags = fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB)
    try:
        fcntl.flock(f.fileno(), flags)
    except BlockingIOError:
        f.close()
        raise EngineError("BUSY", "one film already active", {"project_id": project_id})
    try:
        f.seek(0)
        f.truncate()
        f.write(f"pid={os.getpid()} t={time.time():.3f}\n")
        f.flush()
        yield
    finally:
        try:
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)
        finally:
            f.close()


def _req_project(project_id, work_root=None):
    base = project_dir(project_id, work_root)
    if not (base / "index.sqlite").is_file():
        raise EngineError("PROJECT_NOT_FOUND", "project index not found", {"project_id": project_id})
    return base


def _db(base):
    return sqlite3.connect(base / "index.sqlite")


def _version_num(v):
    if not isinstance(v, str) or not v.startswith("v") or not v[1:].isdigit() or int(v[1:]) < 1:
        raise EngineError("MALFORMED_SCHEMA", "bad version string", {"version": v})
    return int(v[1:])


def current_version(base):
    p = base / "current"
    if not p.is_file():
        return None
    return p.read_text().strip()


def version_path(base, v):
    _version_num(v)
    return base / "versions" / f"{v}.json"


def load_manifest(base, v):
    p = version_path(base, v)
    if not p.is_file():
        raise EngineError("VERSION_NOT_FOUND", "manifest version not found", {"version": v, "current_version": current_version(base)})
    return json.loads(p.read_text())


def save_version(base, manifest):
    v = manifest["manifest_version"]
    p = version_path(base, v)
    run_id = pl.new_run_id("manifest")
    stage = pl.staging_dir(base, run_id)
    stage.mkdir(parents=True, exist_ok=True)
    tmp = stage / f"{v}.json"
    text = json.dumps(manifest, sort_keys=True, indent=1)
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    p.parent.mkdir(parents=True, exist_ok=True)
    # The immutable version file is published first, then the pointers.
    try:
        os.replace(tmp, p)
    except OSError:
        tmp_pub = p.with_name(p.name + f".tmp.{os.getpid()}")
        shutil.copyfile(tmp, tmp_pub)
        os.replace(tmp_pub, p)
    manifest_sha = sha256_file(p)
    pl.write_pointer(base, v, manifest_sha)
    atomic_write_text(base / "current", v + "\n")
    try:
        shutil.rmtree(stage.parent, ignore_errors=True)
    except OSError:
        pass


def init_v1_from_index(base, project_id, work_root=None):
    con = _db(base)
    rows = con.execute("SELECT segment_id,start_ms,end_ms FROM segments ORDER BY start_ms").fetchall()
    con.close()
    clips = []
    for sid, st, en in rows:
        clips.append({"clip_id": sid, "segment_id": sid, "asset_id": "plate/" + project_id,
                      "source_in_ms": 0, "source_out_ms": en - st, "duration_ms": en - st})
    proj = json.loads((base / "project.json").read_text())
    manifest = {"manifest_version": "v1", "project_id": project_id, "clips": clips,
                "timeline_duration_ms": sum(c["duration_ms"] for c in clips),
                "audio": {"mode": "original"}, "captions": [],
                "aspect_ratio": "16:9" if proj["codec_params"].get("width", 16) * 9 == proj["codec_params"].get("height", 9) * 16 else "other",
                "parent_version": None, "ops": []}
    save_version(base, manifest)
    return manifest


def _seg_info(base):
    con = _db(base)
    rows = con.execute("SELECT segment_id,start_ms,end_ms,sha256 FROM segments").fetchall()
    con.close()
    return {r[0]: {"start_ms": r[1], "end_ms": r[2], "duration_ms": r[2] - r[1], "sha256": r[3]} for r in rows}


def _clip_abs_range(clip, segs):
    s = segs[clip["segment_id"]]
    return s["start_ms"] + clip["source_in_ms"], s["start_ms"] + clip["source_out_ms"]


def _cut_timeline(clips, start_ms, end_ms, segs):
    """Remove timeline range [start_ms,end_ms). Splits boundary clips."""
    out = []
    pos = 0
    for c in clips:
        d = c["duration_ms"]
        cs, ce = pos, pos + d
        pos = ce
        if ce <= start_ms or cs >= end_ms:
            out.append(c)
            continue
        # overlap; keep left and/or right parts
        left = max(0, min(d, start_ms - cs))
        right = max(0, min(d, end_ms - cs))
        if left > 0:
            n = copy.deepcopy(c)
            n["source_out_ms"] = c["source_in_ms"] + left
            n["duration_ms"] = left
            out.append(n)
        if right < d:
            n = copy.deepcopy(c)
            n["clip_id"] = c["clip_id"] + "_r"
            n["source_in_ms"] = c["source_in_ms"] + right
            n["duration_ms"] = d - right
            out.append(n)
    # ensure unique clip ids
    seen = {}
    for c in out:
        cid = c["clip_id"]
        if cid in seen:
            seen[cid] += 1
            c["clip_id"] = f"{cid}_{seen[cid]}"
        else:
            seen[cid] = 0
    return out


def _normalize_timeline_positions(clips):
    pos = 0
    for c in clips:
        c["timeline_start_ms"] = pos
        c["timeline_end_ms"] = pos + c["duration_ms"]
        pos += c["duration_ms"]
    return pos


def _preflight_diff(base, base_version, ops):
    """Validate a diff before taking a lock or writing any file."""
    _version_num(base_version)
    cur = current_version(base)
    if cur is None:
        raise EngineError("VERSION_NOT_FOUND", "project has no current version", {})
    if base_version != cur:
        raise EngineError("VERSION_CONFLICT", "stale base_version", {"base_version": base_version, "current_version": cur})
    if not isinstance(ops, list) or len(ops) == 0:
        raise EngineError("MALFORMED_SCHEMA", "ops must be a non-empty list", {})
    manifest = load_manifest(base, cur)
    dur = manifest.get("timeline_duration_ms")
    for i, op in enumerate(ops):
        if not isinstance(op, dict) or "op" not in op:
            raise EngineError("MALFORMED_SCHEMA", "op must be an object with an op field", {"index": i})
        kind = op["op"]
        if kind not in ALLOWED_OPS:
            raise EngineError("MALFORMED_SCHEMA", "invalid op", {"index": i, "op": kind, "allowed": list(ALLOWED_OPS)})
        if kind == "cut":
            st, en = op.get("start_ms"), op.get("end_ms")
            if not isinstance(st, int) or not isinstance(en, int) or isinstance(st, bool) or isinstance(en, bool):
                raise EngineError("MALFORMED_SCHEMA", "cut needs integer start_ms and end_ms", {"index": i})
            if st < 0 or en <= st or en > dur:
                raise EngineError("OUT_OF_BOUNDS", "cut is outside the timeline",
                                  {"index": i, "start_ms": st, "end_ms": en, "duration_ms": dur})
        elif kind == "swap_audio":
            ap = op.get("audio_path")
            if not isinstance(ap, str) or not ap:
                raise EngineError("MALFORMED_SCHEMA", "swap_audio needs audio_path", {"index": i})
            if not Path(ap).is_file():
                raise EngineError("AUDIO_NOT_FOUND", "audio_path does not exist", {"index": i, "audio_path": ap})
            try:
                pl.preflight_audio_input(ap)
            except pl.PreflightError as exc:
                raise EngineError(exc.code, exc.message, exc.details) from exc
        elif kind == "reorder":
            if "order" not in op and not ("from" in op and "to" in op):
                raise EngineError("MALFORMED_SCHEMA", "reorder needs order or from/to", {"index": i})


def apply_manifest_diff(project_id, base_version, ops, work_root=None):
    base = _req_project(project_id, work_root)
    snapshot = pl.snapshot_pointer(base)
    fp = pl.fingerprint({"project_id": project_id, "base_version": base_version, "ops": ops})
    try:
        _preflight_diff(base, base_version, ops)
        return _apply_manifest_diff_impl(project_id, base_version, ops, work_root)
    except Exception as exc:
        pl.rollback_failure(base, snapshot, "apply_manifest_diff", project_id, exc,
                            input_fingerprint=fp)
        raise


def _apply_manifest_diff_impl(project_id, base_version, ops, work_root=None):
    base = _req_project(project_id, work_root)
    if not isinstance(ops, list) or len(ops) == 0:
        raise EngineError("MALFORMED_SCHEMA", "ops must be a non-empty list", {})
    with film_lock(base, project_id):
        cur = current_version(base)
        if cur is None:
            raise EngineError("VERSION_NOT_FOUND", "project has no current version", {})
        if base_version != cur:
            raise EngineError("VERSION_CONFLICT", "stale base_version", {"base_version": base_version, "current_version": cur})
        manifest = load_manifest(base, cur)
        segs = _seg_info(base)
        draft = copy.deepcopy(manifest)
        for i, op in enumerate(ops):
            if not isinstance(op, dict) or "op" not in op:
                raise EngineError("MALFORMED_SCHEMA", "op must be an object with an op field", {"index": i})
            kind = op["op"]
            if kind not in ALLOWED_OPS:
                raise EngineError("MALFORMED_SCHEMA", "invalid op", {"index": i, "op": kind, "allowed": list(ALLOWED_OPS)})
            if kind == "cut":
                st, en = op.get("start_ms"), op.get("end_ms")
                if not isinstance(st, int) or not isinstance(en, int) or isinstance(st, bool) or isinstance(en, bool):
                    raise EngineError("MALFORMED_SCHEMA", "cut needs integer start_ms and end_ms", {"index": i})
                dur = draft["timeline_duration_ms"]
                if st < 0 or en <= st or en > dur:
                    raise EngineError("OUT_OF_BOUNDS", "cut is outside the timeline", {"index": i, "start_ms": st, "end_ms": en, "duration_ms": dur})
                draft["clips"] = _cut_timeline(draft["clips"], st, en, segs)
                if not draft["clips"]:
                    raise EngineError("EMPTY_TIMELINE", "cut would remove the whole film", {"duration_ms": dur})
                draft["timeline_duration_ms"] = sum(c["duration_ms"] for c in draft["clips"])
            elif kind == "swap_audio":
                ap = op.get("audio_path")
                if not isinstance(ap, str) or not ap:
                    raise EngineError("MALFORMED_SCHEMA", "swap_audio needs audio_path", {"index": i})
                if not Path(ap).is_file():
                    raise EngineError("AUDIO_NOT_FOUND", "audio_path does not exist", {"index": i, "audio_path": ap})
                draft["audio"] = {"mode": "swap", "path": str(Path(ap).resolve())}
            elif kind == "reorder":
                clips = draft["clips"]
                if "order" in op:
                    order = op["order"]
                    if not isinstance(order, list) or sorted(order) != sorted(c["clip_id"] for c in clips):
                        raise EngineError("MALFORMED_SCHEMA", "reorder order must list every clip_id once", {"index": i})
                    by = {c["clip_id"]: c for c in clips}
                    draft["clips"] = [by[k] for k in order]
                elif "from" in op and "to" in op:
                    a, b = op.get("from"), op.get("to")
                    if not isinstance(a, int) or not isinstance(b, int) or isinstance(a, bool) or isinstance(b, bool) or not (0 <= a < len(clips)) or not (0 <= b < len(clips)):
                        raise EngineError("MALFORMED_SCHEMA", "reorder from/to out of range", {"index": i, "count": len(clips)})
                    c = clips.pop(a)
                    clips.insert(b, c)
                else:
                    raise EngineError("MALFORMED_SCHEMA", "reorder needs order or from/to", {"index": i})
            elif kind == "trim_silence":
                con = _db(base)
                sil = con.execute("SELECT start_ms,end_ms FROM scenes WHERE type='silence' ORDER BY start_ms").fetchall()
                con.close()
                if not sil:
                    continue
                ranges = []
                pos = 0
                for c in draft["clips"]:
                    cs, ce = pos, pos + c["duration_ms"]
                    pos = ce
                    abs_s, abs_e = _clip_abs_range(c, segs)
                    for s0, s1 in sil:
                        ov0, ov1 = max(abs_s, s0), min(abs_e, s1)
                        if ov1 > ov0:
                            ov_ms = ov1 - ov0
                            if ov_ms >= 0.95 * c["duration_ms"]:
                                # near-total silence in this clip: snap to whole clip so no tiny fragment remains
                                ranges.append((cs, ce))
                            elif ov_ms >= max(50, 0.02 * c["duration_ms"]):
                                l0 = cs + (ov0 - abs_s)
                                l1 = cs + (ov1 - abs_s)
                                ranges.append((l0, l1))
                            # else: tiny edge bleed from detection offset; ignore
                # merge and cut in reverse timeline order
                ranges.sort()
                merged = []
                for a, b in ranges:
                    if merged and a <= merged[-1][1]:
                        merged[-1] = (merged[-1][0], max(merged[-1][1], b))
                    else:
                        merged.append((a, b))
                for a, b in reversed(merged):
                    if a == 0 and b >= draft["timeline_duration_ms"]:
                        raise EngineError("EMPTY_TIMELINE", "trim_silence would remove the whole film", {})
                    draft["clips"] = _cut_timeline(draft["clips"], a, b, segs)
                if not draft["clips"]:
                    raise EngineError("EMPTY_TIMELINE", "trim_silence removed all clips", {})
                draft["timeline_duration_ms"] = sum(c["duration_ms"] for c in draft["clips"])
        # compute dirty and cache-hit
        total = len(draft["clips"])
        dirty = []
        for c in draft["clips"]:
            s = segs[c["segment_id"]]
            if c["source_in_ms"] != 0 or c["source_out_ms"] != s["duration_ms"]:
                dirty.append(c["segment_id"])
            if any(cap.get("clip_id") == c["clip_id"] for cap in draft.get("captions", [])):
                dirty.append(c["segment_id"])
        dirty = sorted(set(dirty))
        nv = f"v{_version_num(cur) + 1}"
        draft["manifest_version"] = nv
        draft["parent_version"] = cur
        draft["ops"] = manifest.get("ops", []) + ops
        draft.setdefault("captions", [])
        _normalize_timeline_positions(draft["clips"])
        draft["timeline_duration_ms"] = sum(c["duration_ms"] for c in draft["clips"])
        draft["manifest_hash"] = canonical_hash({k: draft[k] for k in ("project_id", "clips", "audio", "captions", "manifest_version", "parent_version")})
        save_version(base, draft)
        cache_hit = round(100.0 * (total - len(dirty)) / total, 2) if total else 0.0
        return {"new_version": nv, "dirty_segments": dirty, "cache_hit_pct": cache_hit}


def rollback_version(project_id, to_version, work_root=None):
    """Atomic pointer swap to an earlier immutable version; no manifest rewrite."""
    base = _req_project(project_id, work_root)
    with film_lock(base, project_id):
        p = version_path(base, to_version)
        if not p.is_file():
            raise EngineError("VERSION_NOT_FOUND", "rollback target not found", {"version": to_version, "current_version": current_version(base)})
        old = current_version(base)
        atomic_write_text(base / "current", to_version + "\n")
        manifest_sha = sha256_file(p)
        pl.write_pointer(base, to_version, manifest_sha)
        return {"current_version": to_version, "previous_version": old, "manifest_sha256": manifest_sha}


def get_manifest_slice(project_id, from_segment, to_segment, work_root=None, version=None):
    base = _req_project(project_id, work_root)
    cur = version or current_version(base)
    if cur is None:
        raise EngineError("VERSION_NOT_FOUND", "project has no version", {})
    m = load_manifest(base, cur)
    if not isinstance(from_segment, int) or not isinstance(to_segment, int) or isinstance(from_segment, bool) or isinstance(to_segment, bool):
        raise EngineError("MALFORMED_SCHEMA", "from_segment and to_segment must be integers", {})
    n = len(m["clips"])
    if from_segment < 0 or to_segment < from_segment or from_segment >= n:
        raise EngineError("OUT_OF_BOUNDS", "segment slice out of range", {"from_segment": from_segment, "to_segment": to_segment, "segment_count": n})
    to_segment = min(to_segment, n - 1)
    segs = _seg_info(base)
    out = []
    for c in m["clips"][from_segment:to_segment + 1]:
        d = dict(c)
        d["segment_sha256"] = segs[c["segment_id"]]["sha256"]
        out.append(d)
    return {"manifest_version": cur, "segments": out, "total_segments": n, "from_segment": from_segment, "to_segment": to_segment}


# ----------------------------- Bible -----------------------------
def lock_production_bible(project_id, aspect_ratio, max_shot_sec, look_preset, caption_mode, story_rule, never_rules, work_root=None):
    base = _req_project(project_id, work_root)
    if not isinstance(aspect_ratio, str) or not aspect_ratio:
        raise EngineError("MALFORMED_SCHEMA", "aspect_ratio must be a non-empty string", {})
    if not isinstance(max_shot_sec, (int, float)) or isinstance(max_shot_sec, bool) or max_shot_sec <= 0:
        raise EngineError("MALFORMED_SCHEMA", "max_shot_sec must be a positive number", {})
    for name, val in (("look_preset", look_preset), ("caption_mode", caption_mode), ("story_rule", story_rule)):
        if not isinstance(val, str) or not val:
            raise EngineError("MALFORMED_SCHEMA", f"{name} must be a non-empty string", {})
    if not isinstance(never_rules, list) or any(not isinstance(x, str) for x in never_rules):
        raise EngineError("MALFORMED_SCHEMA", "never_rules must be a list of strings", {})
    bible = {"project_id": project_id, "aspect_ratio": aspect_ratio, "max_shot_sec": max_shot_sec,
             "look_preset": look_preset, "caption_mode": caption_mode, "story_rule": story_rule,
             "never_rules": list(never_rules), "status": "LOCKED"}
    bh = canonical_hash(bible)
    bible["bible_hash"] = bh
    with film_lock(base, project_id):
        atomic_write_text(base / "project_bible.json", json.dumps(bible, sort_keys=True, indent=1))
    return {"bible_hash": bh, "status": "LOCKED"}


def _load_bible(base):
    p = base / "project_bible.json"
    if not p.is_file():
        raise EngineError("BIBLE_NOT_LOCKED", "production bible is not locked", {})
    return json.loads(p.read_text())


def audit_cut_against_bible(project_id, manifest_version, work_root=None):
    base = _req_project(project_id, work_root)
    bible = _load_bible(base)
    m = load_manifest(base, manifest_version)
    segs = _seg_info(base)
    viol = []
    if str(m.get("aspect_ratio", "")) != str(bible["aspect_ratio"]):
        viol.append({"rule": "aspect_ratio", "severity": "FAIL", "detail": f"manifest {m.get('aspect_ratio')} != bible {bible['aspect_ratio']}"})
    for c in m["clips"]:
        if c["duration_ms"] > float(bible["max_shot_sec"]) * 1000:
            viol.append({"rule": "max_shot_sec", "severity": "FAIL", "clip_id": c["clip_id"],
                         "detail": f"{c['duration_ms']} ms > {bible['max_shot_sec']} s"})
    # dead air: silence scenes mapped into current timeline
    con = _db(base)
    sils = con.execute("SELECT start_ms,end_ms FROM scenes WHERE type='silence'").fetchall()
    trs = con.execute("SELECT segment_id,start_ms,end_ms,text FROM transcript").fetchall()
    con.close()
    pos = 0
    for c in m["clips"]:
        abs_s, abs_e = _clip_abs_range(c, segs)
        for s0, s1 in sils:
            ov0, ov1 = max(abs_s, s0), min(abs_e, s1)
            if ov1 - ov0 >= 3000:
                viol.append({"rule": "dead_air", "severity": "WARN", "clip_id": c["clip_id"],
                             "detail": f"{ov1 - ov0} ms of silence remains"})
        pos += c["duration_ms"]
    # caption overlaps
    caps = sorted(m.get("captions", []), key=lambda x: x["start_ms"])
    for a, b in zip(caps, caps[1:]):
        if b["start_ms"] < a["end_ms"]:
            viol.append({"rule": "caption_overlap", "severity": "FAIL", "detail": f"{a.get('text')} overlaps {b.get('text')}"})
    # never rules: captions, transcript text of used segments, look preset, story rule
    used_sids = {c["segment_id"] for c in m["clips"]}
    hay = []
    hay += [c.get("text", "") for c in caps]
    hay += [t[3] for t in trs if t[0] in used_sids]
    hay += [bible.get("look_preset", ""), bible.get("story_rule", "")]
    for rule in bible.get("never_rules", []):
        rl = rule.lower().strip()
        if not rl:
            continue
        for h in hay:
            if rl in (h or "").lower():
                viol.append({"rule": "never_rule", "severity": "FAIL", "detail": f"never_rule '{rule}' matched: {h[:80]}"})
                break
    if any(v["severity"] == "FAIL" for v in viol):
        status = "FAIL"
    elif viol:
        status = "WARN"
    else:
        status = "PASS"
    return {"status": status, "violations": viol, "bible_hash": bible["bible_hash"], "manifest_version": manifest_version}


# ----------------------------- Captions & audio -----------------------------
def _build_captions(m, trs):
    # trs: (segment_id,start_ms,end_ms,text) in source time
    caps = []
    pos = 0
    for c in m["clips"]:
        dur = c["duration_ms"]
        abs_s, abs_e = c.get("_abs", (0, 0))
        line_rows = [t for t in trs if t[0] == c["segment_id"] and t[1] >= abs_s and t[2] <= abs_e + 1 and t[2] > abs_s]
        # use current source abs if not provided
        if "_abs" not in c:
            # computed by caller
            pass
        for sid, s0, s1, text in line_rows:
            ts = pos + max(0, s0 - abs_s)
            te = pos + min(dur, s1 - abs_s)
            if te <= ts:
                continue
            words = text.split()
            if not words:
                continue
            chunks = [" ".join(words[i:i + 6]) for i in range(0, len(words), 6)]
            span = te - ts
            step = span // len(chunks)
            if step < 1:
                chunks = chunks[:1]
                step = span
            cur = ts
            for i, ch in enumerate(chunks):
                en = ts + (i + 1) * step if i < len(chunks) - 1 else te
                if en <= cur:
                    en = min(te, cur + 1)
                caps.append({"start_ms": cur, "end_ms": en, "text": ch, "clip_id": c["clip_id"]})
                cur = en
        pos += dur
    return caps


def _caption_checks(caps):
    overlaps = 0
    sorted_caps = sorted(caps, key=lambda x: x["start_ms"])
    for a, b in zip(sorted_caps, sorted_caps[1:]):
        if b["start_ms"] < a["end_ms"]:
            overlaps += 1
    doubled = 0
    prev_last = None
    for c in sorted_caps:
        ws = c["text"].split()
        for i, w in enumerate(ws):
            lw = w.strip(".,!?;:\"'").lower()
            pw = (ws[i - 1] if i > 0 else prev_last)
            if pw is not None and lw and lw == pw.strip(".,!?;:\"'").lower():
                doubled += 1
        if ws:
            prev_last = ws[-1]
    return {"overlaps": overlaps, "doubled_words": doubled, "captions": len(caps)}


def mix_audio_and_captions(project_id, base_version, voice_track_path, bed_track_path="", bed_duck_db=-18, burn_captions=True, work_root=None):
    base = _req_project(project_id, work_root)
    if not isinstance(burn_captions, bool):
        raise EngineError("MALFORMED_SCHEMA", "burn_captions must be boolean", {})
    if not isinstance(bed_duck_db, (int, float)) or isinstance(bed_duck_db, bool) or not (-60 <= bed_duck_db <= 0):
        raise EngineError("MALFORMED_SCHEMA", "bed_duck_db must be between -60 and 0", {})
    if not isinstance(voice_track_path, str) or not Path(voice_track_path).is_file():
        raise EngineError("AUDIO_NOT_FOUND", "voice_track_path missing", {"voice_track_path": voice_track_path})
    if bed_track_path and (not isinstance(bed_track_path, str) or not Path(bed_track_path).is_file()):
        raise EngineError("AUDIO_NOT_FOUND", "bed_track_path missing", {"bed_track_path": bed_track_path})
    with film_lock(base, project_id):
        cur = current_version(base)
        if cur is None:
            raise EngineError("VERSION_NOT_FOUND", "project has no current version", {})
        if base_version != cur:
            raise EngineError("VERSION_CONFLICT", "stale base_version", {"base_version": base_version, "current_version": cur})
        m = load_manifest(base, cur)
        segs = _seg_info(base)
        con = _db(base)
        trs = con.execute("SELECT segment_id,start_ms,end_ms,text FROM transcript ORDER BY start_ms").fetchall()
        con.close()
        # attach absolute source ranges
        tmp_clips = []
        for c in m["clips"]:
            cc = dict(c)
            cc["_abs"] = _clip_abs_range(c, segs)
            tmp_clips.append(cc)
        caps = _build_captions({"clips": tmp_clips}, trs) if burn_captions else []
        checks = _caption_checks(caps)
        if checks["overlaps"] != 0 or checks["doubled_words"] != 0:
            raise EngineError("CAPTION_CHECK_FAILED", "caption alignment failed", checks)
        draft = copy.deepcopy(m)
        draft["audio"] = {"mode": "mix", "voice_track_path": str(Path(voice_track_path).resolve()),
                          "bed_track_path": str(Path(bed_track_path).resolve()) if bed_track_path else "",
                          "bed_duck_db": bed_duck_db}
        draft["captions"] = caps if burn_captions else []
        nv = f"v{_version_num(cur) + 1}"
        draft["manifest_version"] = nv
        draft["parent_version"] = cur
        draft["ops"] = m.get("ops", []) + [{"op": "mix_audio_and_captions", "burn_captions": burn_captions, "bed_duck_db": bed_duck_db}]
        draft["manifest_hash"] = canonical_hash({k: draft[k] for k in ("project_id", "clips", "audio", "captions", "manifest_version", "parent_version")})
        save_version(base, draft)
        checks["captions_burned"] = bool(burn_captions)
        return {"new_version": nv, "caption_checks": checks}


def flag_missing_shots(project_id, gaps, work_root=None):
    base = _req_project(project_id, work_root)
    if not isinstance(gaps, list):
        raise EngineError("MALFORMED_SCHEMA", "gaps must be a list", {})
    need = []
    for i, g in enumerate(gaps):
        if isinstance(g, str) and g.strip():
            need.append({"type": "NEED", "beat": g.strip(), "status": "MISSING"})
        elif isinstance(g, dict) and isinstance(g.get("beat"), str) and g["beat"].strip():
            e = {"type": "NEED", "beat": g["beat"].strip(), "status": "MISSING"}
            for k in ("start_ms", "end_ms"):
                if k in g:
                    if not isinstance(g[k], int):
                        raise EngineError("MALFORMED_SCHEMA", "gap times must be ints", {"index": i})
                    e[k] = g[k]
            need.append(e)
        else:
            raise EngineError("MALFORMED_SCHEMA", "each gap needs a beat", {"index": i})
    with film_lock(base, project_id):
        path = base / "need_list.json"
        payload = {"project_id": project_id, "logged_at_unix": round(time.time(), 3), "gap_count": len(need), "need": need}
        atomic_write_text(path, json.dumps(payload, indent=1))
    return {"need_list_path": str(path.resolve()), "gap_count": len(need)}


# ----------------------------- Compile & verify -----------------------------
def _write_srt_for_clip(caps, clip, path):
    lines = []
    for i, cap in enumerate(caps, 1):
        st = max(0, cap["start_ms"] - clip["timeline_start_ms"])
        en = max(st + 1, cap["end_ms"] - clip["timeline_start_ms"])

        def ts_(ms):
            h = ms // 3600000
            m = (ms % 3600000) // 60000
            s = (ms % 60000) // 1000
            x = ms % 1000
            return f"{h:02d}:{m:02d}:{s:02d},{x:03d}"
        lines += [str(i), f"{ts_(st)} --> {ts_(en)}", cap["text"], ""]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _audio_mix(manifest, out_wav, duration_s):
    a = manifest.get("audio", {})
    voice = a.get("voice_track_path")
    bed = a.get("bed_track_path", "")
    duck = float(a.get("bed_duck_db", -18))
    if not voice:
        raise EngineError("AUDIO_NOT_FOUND", "mix audio has no voice track", {})
    if bed:
        fc = (f"[0:a]aresample=48000,volume=1,asplit=2[v1][v2];[1:a]aresample=48000,volume={duck}dB[b];"
              f"[b][v1]sidechaincompress=threshold=0.05:ratio=8:attack=10:release=200[bd];[v2][bd]amix=inputs=2:duration=first:dropout_transition=0[a]")
        cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-stream_loop", "-1", "-i", voice,
               "-stream_loop", "-1", "-i", bed, "-filter_complex", fc, "-map", "[a]", "-t", f"{duration_s:.3f}",
               "-ar", "48000", "-ac", "2", "-c:a", "pcm_s16le", str(out_wav)]
    else:
        cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-stream_loop", "-1", "-i", voice,
               "-t", f"{duration_s:.3f}", "-ar", "48000", "-ac", "2", "-c:a", "pcm_s16le", str(out_wav)]
    run(cmd)


def _preflight_compile(base, project_id, manifest_version, output_path, work_root=None):
    """Validate manifest, headers, hashes, and disk space before staging writes."""
    if not isinstance(output_path, str) or not output_path:
        raise EngineError("MALFORMED_SCHEMA", "output_path required", {})
    out = Path(output_path)
    if not out.is_absolute():
        out = (Path.cwd() / out)
    if out.resolve() == (base / "index.sqlite").resolve():
        raise EngineError("MALFORMED_SCHEMA", "output_path collides with index", {})
    _version_num(manifest_version)
    vp = version_path(base, manifest_version)
    if not vp.is_file():
        raise EngineError("VERSION_NOT_FOUND", "manifest version not found",
                          {"version": manifest_version, "current_version": current_version(base)})
    try:
        manifest = json.loads(vp.read_text(encoding="utf-8"))
    except Exception as exc:
        raise EngineError("MANIFEST_HASH_MISMATCH", f"manifest JSON is unreadable: {exc}",
                          {"version": manifest_version}) from exc
    if not isinstance(manifest.get("clips"), list) or not manifest["clips"]:
        raise EngineError("MALFORMED_SCHEMA", "manifest has no clips", {"version": manifest_version})
    expected_hash = manifest.get("manifest_hash")
    if expected_hash:
        h_obj = {k: manifest[k] for k in ("project_id", "clips", "audio", "captions", "manifest_version", "parent_version") if k in manifest}
        if canonical_hash(h_obj) != expected_hash:
            raise EngineError("MANIFEST_HASH_MISMATCH", "manifest hash does not match manifest bytes",
                              {"version": manifest_version})
    pointer = pl.read_json(pl.pointer_path(base))
    if pointer and pointer.get("version") == manifest_version and pointer.get("sha256") and sha256_file(vp) != pointer["sha256"]:
        raise EngineError("MANIFEST_HASH_MISMATCH", "manifest file does not match CURRENT_MANIFEST hash",
                          {"version": manifest_version})
    segs = _seg_info(base)
    estimate = 0
    for c in manifest["clips"]:
        sid = c.get("segment_id") if isinstance(c, dict) else None
        if sid not in segs:
            raise EngineError("SEGMENT_MISSING", "manifest references a missing segment", {"segment_id": sid})
        segfile = base / "segments" / f"{sid}.mp4"
        if not segfile.is_file():
            raise EngineError("SEGMENT_MISSING", "segment file missing", {"segment_id": sid})
        try:
            kind = pl.sniff_magic(segfile)
        except pl.PreflightError as exc:
            raise EngineError(exc.code, exc.message, exc.details) from exc
        if kind not in ("mp4", "matroska", "avi", "flv", "mpegts"):
            raise EngineError("SEGMENT_HEADER_BAD", "segment file is not a video container",
                              {"segment_id": sid, "kind": kind})
        if sha256_file(segfile) != segs[sid]["sha256"]:
            raise EngineError("SEGMENT_HASH_MISMATCH", "segment file sha256 changed", {"segment_id": sid})
        estimate += segfile.stat().st_size
    amode = manifest.get("audio", {}).get("mode", "original")
    if amode in ("swap", "mix"):
        if amode == "swap":
            audio_path = manifest.get("audio", {}).get("path")
            if not audio_path or not Path(audio_path).is_file():
                raise EngineError("AUDIO_NOT_FOUND", "swapped audio file missing", {"audio_path": audio_path})
            try:
                pl.preflight_audio_input(audio_path)
            except pl.PreflightError as exc:
                raise EngineError(exc.code, exc.message, exc.details) from exc
        else:
            voice = manifest.get("audio", {}).get("voice_track_path")
            if not voice or not Path(voice).is_file():
                raise EngineError("AUDIO_NOT_FOUND", "mix voice track missing", {"voice_track_path": voice})
    try:
        pl.check_disk_space(base, estimate, 3, "compile staging")
        pl.check_disk_space(out.parent, estimate, 3, "compile output")
    except pl.PreflightError as exc:
        raise EngineError(exc.code, exc.message, exc.details) from exc
    return out


def compile_movie(project_id, manifest_version, output_path, work_root=None):
    base = _req_project(project_id, work_root)
    snapshot = pl.snapshot_pointer(base)
    fp = pl.fingerprint({"project_id": project_id, "manifest_version": manifest_version,
                         "output_path": output_path})
    run_id = pl.new_run_id("compile")
    try:
        out = _preflight_compile(base, project_id, manifest_version, output_path, work_root)
        return _compile_movie_impl(project_id, manifest_version, out, work_root, run_id)
    except Exception as exc:
        pl.rollback_failure(base, snapshot, "compile_movie", project_id, exc,
                            input_fingerprint=fp, peak_rss_mb=max(peak_rss_mb(), child_rss_mb()))
        raise


def _compile_movie_impl(project_id, manifest_version, out, work_root, run_id):
    base = _req_project(project_id, work_root)
    t0 = time.monotonic()
    segs = _seg_info(base)
    with film_lock(base, project_id):
        m = load_manifest(base, manifest_version)
        if (base / "project_bible.json").is_file():
            au = audit_cut_against_bible(project_id, manifest_version, work_root)
            if au["status"] == "FAIL":
                raise EngineError("BIBLE_VIOLATION", "cut fails the locked production bible", {"violations": au["violations"]})
        _normalize_timeline_positions(m["clips"])
        stage = pl.staging_dir(base, run_id)
        w = stage / "compile"
        derived_stage = stage / "derived"
        if w.exists():
            shutil.rmtree(w)
        w.mkdir(parents=True)
        derived_stage.mkdir(parents=True, exist_ok=True)
        caps = m.get("captions", [])
        captions_on = any(cap.get("text") for cap in caps) and m.get("audio", {}).get("mode") == "mix"
        derived_dir = base / "cache" / "derived"
        concat_lines = []
        copied, reencoded, clip_log = [], [], []
        pending_derived = []
        for c in m["clips"]:
            sid = c["segment_id"]
            s = segs[sid]
            segfile = base / "segments" / f"{sid}.mp4"
            if not segfile.is_file():
                raise EngineError("SEGMENT_MISSING", "segment file missing", {"segment_id": sid})
            if sha256_file(segfile) != s["sha256"]:
                raise EngineError("SEGMENT_HASH_MISMATCH", "segment file sha256 changed", {"segment_id": sid})
            clip_caps = [x for x in caps if x.get("clip_id") == c["clip_id"]] if captions_on else []
            full = c["source_in_ms"] == 0 and c["source_out_ms"] == s["duration_ms"]
            if full and not clip_caps:
                concat_lines.append(f"file '{segfile.resolve().as_posix()}'")
                copied.append(sid)
                clip_log.append({"clip_id": c["clip_id"], "segment_id": sid, "mode": "copy", "duration_ms": c["duration_ms"]})
                continue
            # boundary or caption clip: re-encode only this segment into staging
            srt_path = None
            key_obj = {"sha": s["sha256"], "in": c["source_in_ms"], "out": c["source_out_ms"], "caps": [(x["start_ms"], x["end_ms"], x["text"]) for x in clip_caps]}
            key = canonical_hash(key_obj)[:24]
            live_derived = derived_dir / f"{key}.mp4"
            staged_derived = derived_stage / f"{key}.mp4"
            if live_derived.is_file():
                chosen = live_derived
            elif staged_derived.is_file():
                chosen = staged_derived
            else:
                cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-ss", f"{c['source_in_ms'] / 1000.0:.3f}",
                       "-t", f"{c['duration_ms'] / 1000.0:.3f}", "-i", str(segfile)]
                if clip_caps:
                    srt_path = w / f"cap_{key}.srt"
                    _write_srt_for_clip(clip_caps, c, srt_path)
                    # subtitles path needs escaping for filter
                    esc = str(srt_path).replace("\\", "/").replace(":", "\\:")
                    cmd += ["-vf", f"subtitles={esc}:force_style='FontSize=28,Outline=2'"]
                cmd += ["-c:v", "libx264", "-preset", "ultrafast", "-crf", "30", "-pix_fmt", "yuv420p", "-g", "48",
                        "-c:a", "aac", "-b:a", "96k", "-ar", "48000", "-ac", "2", "-movflags", "+faststart", str(staged_derived)]
                run(cmd)
                chosen = staged_derived
                pending_derived.append((staged_derived, live_derived))
            concat_lines.append(f"file '{chosen.resolve().as_posix()}'")
            reencoded.append(sid)
            clip_log.append({"clip_id": c["clip_id"], "segment_id": sid, "mode": "reencode", "duration_ms": c["duration_ms"], "derived_key": key})
        list_file = w / "concat.txt"
        list_file.write_text("\n".join(concat_lines) + "\n", encoding="utf-8")
        concat_out = w / "concat.mp4"
        run(["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-f", "concat", "-safe", "0", "-i", str(list_file),
             "-c", "copy", "-fps_mode", "passthrough", "-movflags", "+faststart", str(concat_out)])
        stage_out = w / out.name
        amode = m.get("audio", {}).get("mode", "original")
        # Target duration is video content duration (frames / fps); audio is cut to it.
        cj = ffprobe_json(["-show_entries", "stream=codec_type,nb_frames,avg_frame_rate,r_frame_rate,duration", str(concat_out)])
        cv = next((s for s in cj["streams"] if s["codec_type"] == "video"), {})
        dur_s = sum(c["duration_ms"] for c in m["clips"]) / 1000.0
        try:
            num, den = str(cv.get("r_frame_rate") or cv.get("avg_frame_rate") or "0/1").split("/")
            fps = float(num) / float(den) if float(den) else 0.0
            nb = float(cv.get("nb_frames") or 0)
            if fps > 0 and nb > 0:
                dur_s = nb / fps
        except Exception:
            pass
        if amode in ("swap", "mix"):
            if amode == "swap":
                audio_src = m["audio"]["path"]
                if not Path(audio_src).is_file():
                    raise EngineError("AUDIO_NOT_FOUND", "swapped audio file missing", {"audio_path": audio_src})
            else:
                audio_src = str(w / "mix.wav")
                _audio_mix(m, Path(audio_src), dur_s)
            run(["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-i", str(concat_out),
                 "-stream_loop", "-1", "-i", str(audio_src), "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy",
                 "-c:a", "aac", "-b:a", "128k", "-ar", "48000", "-ac", "2",
                 "-af", f"apad,atrim=0:{dur_s:.6f},asetpts=N/SR/TB", "-fps_mode", "passthrough",
                 "-t", f"{dur_s:.6f}", "-movflags", "+faststart", str(stage_out)])
        else:
            run(["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-i", str(concat_out),
                 "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy", "-fps_mode", "passthrough",
                 "-t", f"{dur_s:.6f}", "-movflags", "+faststart", str(stage_out)])
        # Verify the staged output before publishing it or the derived cache.
        out_sha = sha256_file(stage_out)
        pj = ffprobe_json(["-show_format", "-show_streams", str(stage_out)])
        vd = 0.0
        for s in pj["streams"]:
            if s["codec_type"] == "video":
                try:
                    num, den = str(s.get("r_frame_rate") or s.get("avg_frame_rate") or "0/1").split("/")
                    fps = float(num) / float(den) if float(den) else 0.0
                    nb = float(s.get("nb_frames") or 0)
                    vd = nb / fps if fps > 0 and nb > 0 else float(s.get("duration", 0))
                except Exception:
                    vd = float(s.get("duration", 0))
        ad = next((float(s.get("duration", 0)) for s in pj["streams"] if s["codec_type"] == "audio"), vd)
        drift_ms = round(abs(vd - ad) * 1000.0, 3)
        scan = run(["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-xerror", "-i", str(stage_out),
                    "-map", "0", "-c", "copy", "-f", "null", "-"], timeout=300, max_rss_mb=1200)
        if scan.returncode != 0 or scan.stderr.strip():
            raise EngineError("VERIFY_FAILED", "staged output failed the container scan",
                              {"stderr_tail": scan.stderr[-400:]})
        # Publish derived cache and output only after verification passes.
        if pending_derived:
            derived_dir.mkdir(parents=True, exist_ok=True)
            for src_derived, dst_derived in pending_derived:
                if not dst_derived.exists():
                    try:
                        os.replace(src_derived, dst_derived)
                    except OSError:
                        shutil.copyfile(src_derived, dst_derived)
        out.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.replace(stage_out, out)
        except OSError:
            tmp_pub = out.with_name(out.stem + f".tmp.{os.getpid()}" + out.suffix)
            shutil.copyfile(stage_out, tmp_pub)
            os.replace(tmp_pub, out)
        total_clips = len(m["clips"])
        compile_sec = round(time.monotonic() - t0, 3)
        receipt = {
            "project_id": project_id, "manifest_version": manifest_version, "output_path": str(out.resolve()),
            "output_sha256": out_sha, "output_bytes": out.stat().st_size, "duration_ms": int(round(vd * 1000)),
            "video_duration_s": vd, "audio_duration_s": ad, "av_drift_ms": drift_ms,
            "compile_sec": compile_sec, "reencoded_segments": len(reencoded), "copied_segments": len(copied),
            "reencoded_segment_ids": reencoded, "copied_segment_ids": copied,
            "cache_hit_pct": round(100.0 * len(copied) / total_clips, 2) if total_clips else 0.0,
            "audio_mode": amode, "captions_reencoded": len([c for c in clip_log if c["mode"] == "reencode"]),
            "clips": clip_log, "compile_peak_rss_mb": max(peak_rss_mb(), child_rss_mb()),
            "created_unix": round(time.time(), 3), "run_id": run_id,
            "preflight": "pass", "container_scan": "pass",
        }
        rdir = base / "receipts"
        rdir.mkdir(exist_ok=True)
        rname = f"{manifest_version}_{out.stem}_{out_sha[:12]}.json"
        rpath = rdir / rname
        atomic_write_text(rpath, json.dumps(receipt, indent=1))
        vsha = sha256_file(version_path(base, manifest_version))
        pl.write_pointer(base, manifest_version, vsha, verified=True)
        try:
            shutil.rmtree(stage.parent, ignore_errors=True)
        except OSError:
            pass
        receipt["receipt_path"] = str(rpath.resolve())
        return {"output_path": str(out.resolve()), "compile_sec": compile_sec,
                "reencoded_segments": len(reencoded), "copied_segments": len(copied),
                "receipt_path": str(rpath.resolve()), "cache_hit_pct": receipt["cache_hit_pct"],
                "av_drift_ms": drift_ms, "output_sha256": out_sha, "compile_peak_rss_mb": receipt["compile_peak_rss_mb"],
                "run_id": run_id}


def _verify_fail(base, project_id, code, message, receipt_path=None, input_fingerprint=None, extra=None):
    err = EngineError(code, message, extra or {})
    mid = pl.record_failure("verify_receipt", project_id, err, base=base, input_fingerprint=input_fingerprint)
    return {"status": "FAIL", "av_drift_ms": None, "hash_parity": False,
            "receipt_path": receipt_path, "error": err.to_dict()["error"],
            "mistake_id": mid, "explanation": getattr(err, "explanation", None)}


def verify_receipt(project_id, output_path, manifest_version, work_root=None, drift_limit_ms=15.0):
    base = _req_project(project_id, work_root)
    out = Path(output_path)
    if not out.is_absolute():
        out = (Path.cwd() / out)
    fp = pl.fingerprint({"project_id": project_id, "output_path": str(out),
                         "manifest_version": manifest_version, "drift_limit_ms": drift_limit_ms})
    receipts = []
    rdir = base / "receipts"
    if rdir.is_dir():
        for rp in sorted(rdir.glob(f"{manifest_version}_*.json"), key=lambda p: p.stat().st_mtime):
            try:
                r = json.loads(rp.read_text())
            except Exception:
                continue
            if str(Path(r.get("output_path", ""))) == str(out.resolve()):
                receipts.append((rp, r))
    if not receipts:
        return _verify_fail(base, project_id, "RECEIPT_NOT_FOUND",
                            "no compile receipt for this output and version", input_fingerprint=fp)
    rp, r = receipts[-1]
    if not out.is_file():
        return _verify_fail(base, project_id, "OUTPUT_MISSING", "output file not found",
                            str(rp.resolve()), fp)
    try:
        load_manifest(base, manifest_version)
    except EngineError as e:
        mid = pl.record_failure("verify_receipt", project_id, e, base=base, input_fingerprint=fp)
        return {"status": "FAIL", "av_drift_ms": None, "hash_parity": False,
                "receipt_path": str(rp.resolve()), "error": e.to_dict()["error"],
                "mistake_id": mid, "explanation": getattr(e, "explanation", None)}
    sha = sha256_file(out)
    hash_parity = sha == r.get("output_sha256")
    pj = ffprobe_json(["-show_format", "-show_streams", str(out)])
    vd = 0.0
    for s in pj["streams"]:
        if s["codec_type"] == "video":
            try:
                num, den = str(s.get("r_frame_rate") or s.get("avg_frame_rate") or "0/1").split("/")
                fps = float(num) / float(den) if float(den) else 0.0
                nb = float(s.get("nb_frames") or 0)
                vd = nb / fps if fps > 0 and nb > 0 else float(s.get("duration", 0))
            except Exception:
                vd = float(s.get("duration", 0))
    ad = next((float(s.get("duration", 0)) for s in pj["streams"] if s["codec_type"] == "audio"), vd)
    drift = round(abs(vd - ad) * 1000.0, 3)
    scan = run(["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-xerror", "-i", str(out),
                "-map", "0", "-c", "copy", "-f", "null", "-"], timeout=300, max_rss_mb=1200)
    scan_ok = scan.returncode == 0 and not scan.stderr.strip()
    ok = bool(hash_parity and scan_ok and drift <= drift_limit_ms)
    res = {"status": "PASS" if ok else "FAIL", "av_drift_ms": drift, "hash_parity": hash_parity,
           "receipt_path": str(rp.resolve()), "container_scan_ok": scan_ok,
           "drift_limit_ms": drift_limit_ms, "verified_sha256": sha}
    if ok:
        try:
            vp = version_path(base, manifest_version)
            if vp.is_file():
                pl.write_pointer(base, manifest_version, sha256_file(vp), verified=True)
        except Exception:
            pass
    else:
        reason = "hash mismatch" if not hash_parity else ("audio/video drift " + str(drift) + " ms" if drift > drift_limit_ms else "container scan failed")
        err = EngineError("VERIFY_FAILED", "verification failed: " + reason,
                          {"hash_parity": hash_parity, "av_drift_ms": drift,
                           "container_scan_ok": scan_ok})
        mid = pl.record_failure("verify_receipt", project_id, err, base=base, input_fingerprint=fp)
        res["mistake_id"] = mid
        res["explanation"] = getattr(err, "explanation", None)
    return res


if __name__ == "__main__":
    # Tiny CLI used by the test harness for rollback; MCP exposes exactly 10 tools.
    import argparse
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    rb = sub.add_parser("rollback"); rb.add_argument("project_id"); rb.add_argument("to_version")
    args = ap.parse_args()
    if args.cmd == "rollback":
        try:
            print(json.dumps(rollback_version(args.project_id, args.to_version)))
        except EngineError as e:
            print(json.dumps(e.to_dict()))
            sys.exit(1)
