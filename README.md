# BlackSwanLabz MovieDesk CLI

Standalone Rust executable for the MovieDesk media pipeline.

Version: **0.2.0** (release candidate). This is a clean-room public repository, separate from the private v0.1.1 media engine archive.

Status: **draft; not yet published.** Linux x86-64 checks pass on the build host. GitHub Actions CI passed on Linux x86-64 and macOS 15 ARM64. The cold-download test on the Mac mini M1 is pending. The GitHub release stays in **Draft** until Wilson completes that test and approves publication.

## What this CLI does

| Command | What it proves |
| --- | --- |
| `moviedesk doctor` | External `ffmpeg` and `ffprobe` exist, and FFmpeg has `libsvtav1` and AAC. Stops before any render when a dependency is missing. |
| `moviedesk demo` | Runs a self-contained synthetic 4K test: cold render, warm byte-identical cache rerun, and a one-shot changed render. Prints a `decode_pass` receipt. |
| `moviedesk timeline verify\|decode\|make-sample` | Binary Timeline v2 codec. Fails closed on bad magic, truncation, bad counts, and payload hash mismatch. |
| `moviedesk watchdog-selftest` | Kills a hung process group and confirms zero surviving child processes. |
| `moviedesk version` | Prints the CLI version. |

The demo uses two embedded procedural plates, a transparent foreground layer, and a 48 kHz mono tone. Each shot is 2 seconds at 3840x2160, 24 fps. Video uses AV1 with `libsvtav1`, preset 11, CRF 42, GOP 24, `lp=2`. Audio uses AAC at 48 kHz mono, 128 kbps. The final file is fully decoded and checked for 96 frames, one video stream, one audio stream, and matching duration.

## What this CLI does not do yet

This first executable release is the foundation, not the full v0.1.1 engine:

- No user-media ingest, editing, image preparation, catalog editing, or full compiler pipeline yet. Those remain in the v0.1.1 Python/handoff package.
- No character generation, zoom, keyframes, or compositing engine.
- No code signing or Apple notarization.
- No bundled FFmpeg binary. FFmpeg is external; the user installs it.
- No Windows build.
- No one-hour film claim, no three-hour film claim, and no M1 benchmark claim.

The optional `mcp/` folder contains the earlier 10-tool Python MCP source as a companion. It is not invoked by this binary and is not covered by the v0.2.0 test gates. The `proofs/` folder carries Lean source from the earlier evidence; no new Lean replay is claimed for v0.2.0.

## Measured on this build host

Environment: Linux x86-64 container, Rust 1.101.0, FFmpeg `6.1.1-3ubuntu5` with `libsvtav1` and AAC. Date: 2026-12-27. This is the build container, **not an M1**.

Command:

```sh
moviedesk doctor --json
moviedesk demo --work-dir .demo-work --json
cargo test --locked
moviedesk watchdog-selftest
```

Results:

| Check | Result |
| --- | --- |
| `doctor` | PASS; `libsvtav1=true`, `aac=true` |
| Cold demo | `decode_pass`, 96 frames, 4.000 s, 345,271 bytes, 0/2 picture hits, 1/2 sound hits, wall 9.200 s |
| Warm demo | `decode_pass`, 96 frames, 4.000 s, 345,271 bytes, 2/2 picture hits, 2/2 sound hits, wall 0.752 s |
| Warm vs cold SHA-256 | Byte-identical: `b242088c7f871ed90f2c771ca8ffeac50ea479cafe4d40133be388532e5e4e29` |
| Changed demo | `decode_pass`, 96 frames, 4.000 s, 349,986 bytes, 1/2 picture hits, 2/2 sound hits, wall 4.677 s |
| Changed vs cold SHA-256 | Different: `d508fbd6792f3ba88a2f48b8a3c26f1c058d3556f43d82a1342edc12cddc9381` |
| Demo total wall | 14.629 s (under 15 s on this host) |
| Watchdog self-test | PASS; 2 process-group members, 0 orphans after kill |
| Unit tests | 3 passed |
| Negative controls | 6 passed: truncated timeline, corrupt timeline payload, missing FFmpeg, `--fresh` cache preservation, symlink rejection, watchdog zero-orphan kill |
| GitHub Actions CI, run 52062190321 | PASS on Linux x86-64 and macOS 15 ARM64: build, `cargo test`, `doctor`, demo, watchdog, packaging |

## Quick start

FFmpeg must be installed with `libsvtav1` and AAC. See [INSTALL.md](INSTALL.md).

```sh
moviedesk doctor
moviedesk demo --work-dir ./moviedesk-demo
moviedesk timeline make-sample sample.tl
moviedesk timeline verify sample.tl
moviedesk watchdog-selftest
```

The demo writes `cold.mp4`, `warm.mp4`, `changed.mp4`, a cache, and a JSON receipt. Run it again with the same `--work-dir` to see warm cache reuse. Use `--fresh` only for a deliberate clean run. A rejected input with `--fresh` leaves the existing cache unchanged.

## Build from source

```sh
rustup toolchain install 1.101.0 --profile minimal
rustup default 1.101.0
cargo build --release --locked
cargo test --locked
```

No Rust crates are used. `Cargo.lock` pins the package metadata. The binary is built for Apple Silicon (macOS ARM64) and Linux x86-64 in CI. CI pins every GitHub Action to a full commit SHA, runs the tests and demo gates on the built binary, and creates a **draft** release only.

## Security and safety design

- Rust `Command::new(...).args([...])` array arguments only. No shell is used.
- No `.unwrap()` or `.expect()` in non-test Rust source.
- Input images are checked by PNG signature and dimensions before the work directory or cache is touched.
- Symlink inputs and symlink work directories are rejected.
- `--fresh` refuses to clear a cache in a directory it did not mark with `.moviedesk-demo`.
- Cache writes use a temp file, hash verification, then atomic rename. A valid cache entry is checked against its receipt before reuse.
- Every FFmpeg and ffprobe child runs in its own process group under a total timeout. Timeout or interrupt kills the whole group and reaps it.
- The demo labels itself `SYNTHETIC`. It is not user media and not a hardware benchmark.

## Release gates

- [x] Linux x86-64 build, doctor, demo, timeline, watchdog, and negative controls pass on the build host.
- [x] Archive contains checksums and provenance; workflow pins Rust and all Actions.
- [x] README separates proven local results from unproven claims.
- [x] macOS ARM64 CI build and demo gate pass (GitHub Actions run 52062190321, macOS 15 runner).
- [ ] Cold download from GitHub Releases verified by `SHA256SUMS.txt` on the M1 Mac Mini (pending).
- [ ] Wilson approves the release and flips the draft to published (pending).

No release is published automatically. The tag workflow creates a draft only.

## License

MIT. See [LICENSE](LICENSE). External tools are not bundled; see [THIRD-PARTY-NOTICES.md](THIRD-PARTY-NOTICES.md).
