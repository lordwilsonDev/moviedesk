#!/usr/bin/env python3
"""Package one MovieDesk CLI release archive and write checksums/provenance."""
import argparse
import datetime
import hashlib
import json
import os
import shutil
import stat
import tarfile
import zipfile
from pathlib import Path

DOCS = ["README.md", "LICENSE", "INSTALL.md", "CHANGELOG.md", "THIRD-PARTY-NOTICES.md"]


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--binary", required=True)
    ap.add_argument("--label", required=True, choices=["linux-x86_64", "macos-arm64"])
    ap.add_argument("--version", required=True)
    ap.add_argument("--commit", required=True)
    ap.add_argument("--rustc", required=True)
    ap.add_argument("--runner", required=True)
    ap.add_argument("--test-status", required=True)
    ap.add_argument("--outdir", default="dist")
    args = ap.parse_args()

    repo = Path(__file__).resolve().parent.parent
    outdir = Path(args.outdir).resolve()
    outdir.mkdir(parents=True, exist_ok=True)
    stage_name = f"moviedesk-v{args.version}-{args.label}"
    stage = outdir / stage_name
    if stage.exists():
        shutil.rmtree(stage)
    stage.mkdir(parents=True)

    binary = Path(args.binary).resolve()
    if not binary.is_file():
        raise SystemExit(f"missing binary: {binary}")
    shutil.copy2(binary, stage / "moviedesk")
    os.chmod(stage / "moviedesk", 0o755)

    for name in DOCS:
        src = repo / name
        if not src.is_file():
            raise SystemExit(f"missing release doc: {src}")
        shutil.copy2(src, stage / name)

    files = {}
    for p in sorted(stage.rglob("*")):
        if p.is_file() and p.name != "PROVENANCE.json" and p.name != "SHA256SUMS.txt":
            files[p.relative_to(stage).as_posix()] = sha256(p)

    provenance = {
        "package": "moviedesk",
        "release": stage_name,
        "version": args.version,
        "source_repository": "https://github.com/lordwilsonDev/moviedesk",
        "git_commit": args.commit,
        "built_at_utc": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "rustc": args.rustc,
        "runner_os": args.runner,
        "target_label": args.label,
        "ffmpeg_bundled": False,
        "ffmpeg_required": ["ffmpeg", "ffprobe", "libsvtav1", "aac"],
        "signed": False,
        "notarized": False,
        "test_status": args.test_status,
        "files": files,
    }
    (stage / "PROVENANCE.json").write_text(json.dumps(provenance, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    inner_hashes = []
    for p in sorted(stage.rglob("*")):
        if p.is_file() and p.name != "SHA256SUMS.txt":
            inner_hashes.append(f"{sha256(p)}  {p.relative_to(stage).as_posix()}")
    (stage / "SHA256SUMS.txt").write_text("\n".join(inner_hashes) + "\n", encoding="utf-8")

    tar_path = outdir / f"{stage_name}.tar.gz"
    with tarfile.open(tar_path, "w:gz") as tf:
        tf.add(stage, arcname=stage_name)

    zip_path = outdir / f"{stage_name}.zip"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for p in sorted(stage.rglob("*")):
            if not p.is_file():
                continue
            rel = f"{stage_name}/{p.relative_to(stage).as_posix()}"
            zi = zipfile.ZipInfo(rel, date_time=(2026, 12, 27, 0, 0, 0))
            zi.external_attr = (stat.S_IMODE(p.stat().st_mode) & 0xFFFF) << 16
            zi.compress_type = zipfile.ZIP_DEFLATED
            zf.writestr(zi, p.read_bytes())

    outer = [(sha256(tar_path), tar_path.name), (sha256(zip_path), zip_path.name)]
    outer.sort(key=lambda row: row[1])
    sums_path = outdir / "SHA256SUMS.txt"
    sums_path.write_text("\n".join(f"{h}  {name}" for h, name in outer) + "\n", encoding="utf-8")

    print(json.dumps({
        "status": "ok",
        "release": stage_name,
        "tar_gz": {"name": tar_path.name, "bytes": tar_path.stat().st_size, "sha256": sha256(tar_path)},
        "zip": {"name": zip_path.name, "bytes": zip_path.stat().st_size, "sha256": sha256(zip_path)},
        "sha256sums": str(sums_path),
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
