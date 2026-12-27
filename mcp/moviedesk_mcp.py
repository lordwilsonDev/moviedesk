"""MovieDesk headless v2 MCP server: exactly 10 typed JSON tools, no UI.

Run over stdio:  python moviedesk_mcp.py
Env: MDH_HOME (project store, default /tmp/md-h2/projects)
"""
import json
import sys
from pathlib import Path

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE / "ingest_and_index"))
import ingest  # noqa: E402
import engine_core as ec  # noqa: E402
import production_layer as pl  # noqa: E402

mcp = FastMCP("MovieDesk-v2")


def _error_payload(e):
    if isinstance(e, ec.EngineError):
        payload = e.to_dict()
    elif isinstance(e, pl.ProductionError):
        payload = e.to_dict()
    elif isinstance(e, (ValueError, FileNotFoundError, FileExistsError, KeyError)):
        payload = {"status": "error", "error": {"code": "INVALID_INPUT", "message": str(e), "details": {}}}
    else:
        payload = {"status": "error", "error": {"code": "INTERNAL", "message": str(e), "details": {}}}
    mid = getattr(e, "mistake_id", None)
    explanation = getattr(e, "explanation", None)
    if mid:
        payload["mistake_id"] = mid
        payload["error"]["mistake_id"] = mid
    if explanation:
        payload["explanation"] = explanation
        payload["error"]["explanation"] = explanation
    return payload


def _fail(e):
    raise ToolError(json.dumps(_error_payload(e)))


def _call(tool_called, fn, *args, project_id=None, input_fingerprint=None, **kwargs):
    try:
        return fn(*args, **kwargs)
    except Exception as e:  # noqa: BLE001
        if not getattr(e, "_mistake_id", None):
            base = None
            if project_id:
                try:
                    cand = ec.project_dir(project_id)
                    if (cand / "index.sqlite").is_file():
                        base = cand
                except Exception:
                    base = None
            pl.record_failure(tool_called, project_id, e, base=base,
                              input_fingerprint=input_fingerprint)
        _fail(e)


# ---------------- Core compiler tools (6) ----------------
@mcp.tool
def ingest_video(input_path: str, project_id: str, segment_sec: int = 10) -> dict:
    """Ingest a 4K video into keyframe-aligned segments and a per-project SQLite index."""
    def go():
        if not isinstance(segment_sec, int) or isinstance(segment_sec, bool):
            raise ec.EngineError("MALFORMED_SCHEMA", "segment_sec must be an integer", {})
        res = ingest.ingest_video(input_path, project_id, segment_sec)
        base = ec.project_dir(project_id)
        ec.init_v1_from_index(base, project_id)
        return res
    return _call("ingest_video", go, project_id=project_id,
                 input_fingerprint=pl.fingerprint({"input_path": input_path, "project_id": project_id, "segment_sec": segment_sec}))


@mcp.tool
def query_index(project_id: str, search_text: str = "", start_ms: int = 0, end_ms: int = -1,
                query_type: str = "transcript") -> dict:
    """Bounded query over the SQLite index. Returns at most 50 matches."""
    def go():
        for name, val in (("start_ms", start_ms), ("end_ms", end_ms)):
            if not isinstance(val, int) or isinstance(val, bool):
                raise ec.EngineError("MALFORMED_SCHEMA", f"{name} must be an integer", {})
        if query_type not in ("transcript", "segments", "scenes"):
            raise ec.EngineError("MALFORMED_SCHEMA", "query_type must be transcript, segments or scenes", {"query_type": query_type})
        if start_ms < 0 or (end_ms != -1 and end_ms < start_ms):
            raise ec.EngineError("OUT_OF_BOUNDS", "bad time window", {"start_ms": start_ms, "end_ms": end_ms, "duration_ms": ingest_query_duration(project_id)})
        return ingest.query_index(project_id, search_text, start_ms, end_ms, query_type, limit=50)
    return _call("query_index", go, project_id=project_id,
                 input_fingerprint=pl.fingerprint({"project_id": project_id, "search_text": search_text,
                                                    "start_ms": start_ms, "end_ms": end_ms, "query_type": query_type}))


def ingest_query_duration(project_id):
    try:
        pj = ec.project_dir(project_id) / "project.json"
        if pj.is_file():
            return json.loads(pj.read_text()).get("duration_ms")
    except Exception:
        pass
    return None


@mcp.tool
def get_manifest_slice(project_id: str, from_segment: int, to_segment: int) -> dict:
    """Return a bounded manifest slice and its immutable manifest version."""
    return _call("get_manifest_slice", ec.get_manifest_slice, project_id, from_segment, to_segment,
                 project_id=project_id, input_fingerprint=pl.fingerprint({"project_id": project_id, "from_segment": from_segment, "to_segment": to_segment}))


@mcp.tool
def apply_manifest_diff(project_id: str, base_version: str, ops: list[dict]) -> dict:
    """Apply cut, swap_audio, reorder, trim_silence ops; writes a new immutable version."""
    return _call("apply_manifest_diff", ec.apply_manifest_diff, project_id, base_version, ops,
                 project_id=project_id, input_fingerprint=pl.fingerprint({"project_id": project_id, "base_version": base_version, "ops": ops}))


@mcp.tool
def compile_movie(project_id: str, manifest_version: str, output_path: str) -> dict:
    """Compile a manifest version to 4K MP4: stream-copy untouched segments, re-encode boundaries."""
    return _call("compile_movie", ec.compile_movie, project_id, manifest_version, output_path,
                 project_id=project_id, input_fingerprint=pl.fingerprint({"project_id": project_id, "manifest_version": manifest_version, "output_path": output_path}))


@mcp.tool
def verify_receipt(project_id: str, output_path: str, manifest_version: str) -> dict:
    """Verify an output against its compile receipt: hash parity, A/V drift, container scan."""
    return _call("verify_receipt", ec.verify_receipt, project_id, output_path, manifest_version,
                 project_id=project_id, input_fingerprint=pl.fingerprint({"project_id": project_id, "output_path": output_path, "manifest_version": manifest_version}))


# ---------------- Director and Bible tools (4) ----------------
@mcp.tool
def lock_production_bible(project_id: str, aspect_ratio: str, max_shot_sec: float, look_preset: str,
                          caption_mode: str, story_rule: str, never_rules: list[str]) -> dict:
    """Hash and lock the production bible for a project."""
    return _call("lock_production_bible", ec.lock_production_bible, project_id, aspect_ratio, max_shot_sec, look_preset,
                 caption_mode, story_rule, never_rules, project_id=project_id,
                 input_fingerprint=pl.fingerprint({"project_id": project_id, "aspect_ratio": aspect_ratio, "max_shot_sec": max_shot_sec,
                                                    "look_preset": look_preset, "caption_mode": caption_mode,
                                                    "story_rule": story_rule, "never_rules": never_rules}))


@mcp.tool
def audit_cut_against_bible(project_id: str, manifest_version: str) -> dict:
    """Check pacing, dead air, caption overlaps and never_rules before render."""
    return _call("audit_cut_against_bible", ec.audit_cut_against_bible, project_id, manifest_version,
                 project_id=project_id, input_fingerprint=pl.fingerprint({"project_id": project_id, "manifest_version": manifest_version}))


@mcp.tool
def mix_audio_and_captions(project_id: str, base_version: str, voice_track_path: str, bed_track_path: str = "",
                           bed_duck_db: float = -18, burn_captions: bool = True) -> dict:
    """Align captions and store a mixed audio version without re-encoding untouched video."""
    return _call("mix_audio_and_captions", ec.mix_audio_and_captions, project_id, base_version, voice_track_path, bed_track_path,
                 bed_duck_db, burn_captions, project_id=project_id,
                 input_fingerprint=pl.fingerprint({"project_id": project_id, "base_version": base_version,
                                                    "voice_track_path": voice_track_path, "bed_track_path": bed_track_path,
                                                    "bed_duck_db": bed_duck_db, "burn_captions": burn_captions}))


@mcp.tool
def flag_missing_shots(project_id: str, gaps: list) -> dict:
    """Log a structured NEED shot list for beats with no matching clip."""
    return _call("flag_missing_shots", ec.flag_missing_shots, project_id, gaps,
                 project_id=project_id, input_fingerprint=pl.fingerprint({"project_id": project_id, "gaps": gaps}))


if __name__ == "__main__":
    mcp.run()
