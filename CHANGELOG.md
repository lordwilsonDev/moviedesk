# Changelog

All notable changes to the public MovieDesk CLI are recorded here. This follows
Semantic Versioning.

## [0.2.0] - 2026-12-27

Initial public Rust CLI release candidate (draft; not yet published).

### Added

- `moviedesk doctor`: checks external `ffmpeg`, `ffprobe`, `libsvtav1`, and AAC
  before any render.
- `moviedesk demo`: self-contained synthetic 4K test using embedded procedural
  plates. Runs cold, warm cache reuse, and a one-shot changed render. Prints a
  JSON receipt and exits non-zero on any failed check.
- `moviedesk timeline verify|decode|make-sample`: Binary Timeline v2 codec with
  fail-closed checks for bad magic, truncation, bad counts, and payload hash
  mismatch.
- SHA-256 cache receipts, atomic temp-file writes, and byte-identical warm
  reuse for the demo.
- Process-group watchdog with total timeout and zero-orphan cleanup, including
  a `watchdog-selftest` command.
- Pinned CI workflow for Linux x86-64 and macOS ARM64 using Rust 1.101.0 and
  draft-only GitHub Releases.
- Optional `mcp/` Python companion source and `proofs/` Lean source.

### Verification boundary

- Tested on Linux x86-64 in a container.
- Linux x86-64 and macOS 15 ARM64 CI builds passed unit tests, negative
  controls, doctor, the synthetic 4K demo, watchdog, and packaging (GitHub
  Actions run 52062190321).
- The M1 Mac mini cold-download test is still pending. This release does not
  claim M1 performance.
- This CLI does not yet port the full Python v0.1.1 user-media ingest, editing,
  image preparation, or compiler pipeline. It is the standalone executable
  foundation: preflight, synthetic 4K render, timeline codec, cache, and
  watchdog.
- No code signing or Apple notarization is present.
- No FFmpeg binary is bundled.

## Prior engine

The v0.1.1 media engine (Python and MovieDesk control) is a separate release and
is preserved outside this repository's history. See its closeout record and
provenance in the project storage.
