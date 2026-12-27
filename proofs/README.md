# Proofs and evidence boundary

These Lean files come from the MovieDesk v3 evidence set:

- `MovieClockV2.lean`: clock and sample-count arithmetic for 24 fps and 48 kHz.
- `TimelineV2.lean` and `TimelineV2Spec.lean`: timeline specification proof
  source (the two copies had the same SHA-256 in the source evidence).
- `lean-toolchain` and `lakefile.toml`: the Lean 4.34.1 toolchain pin and the
  clock-project Lake metadata copied from the MovieDesk control. TimelineV2 was
  checked with the separate timeline target setup in the v0.1.1 evidence.

They are included so the public repository carries the specification source with
the Rust Timeline v2 codec. **This repository does not claim a new Lean replay
for v0.2.0.** The verified replay and declaration results are recorded in the
v0.1.1 evidence. A proof is valid only for its stated arithmetic or timeline
property; it does not prove artistic quality, codec output, or hardware speed.

No FCVE automation scripts are included in this first CLI release. The recorded
independent replay result from v0.1.1 remains the evidence source.
