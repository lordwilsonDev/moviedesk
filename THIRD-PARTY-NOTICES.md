# Third-party notices

MovieDesk CLI v0.2.0 is written in Rust with the standard library only. It does
**not** bundle FFmpeg, ffprobe, SVT-AV1, Python, or any other third-party binary.

| Component | Role | Distribution status | License note |
| --- | --- | --- | --- |
| FFmpeg and ffprobe | Decode, filter, encode, mux, verify | External; installed by the user | License depends on the build. The tested Ubuntu 24.04 build (`6.1.1-3ubuntu5`) enables GPL options; other builds are LGPL. Check your build and comply with its terms. |
| SVT-AV1 (`libsvtav1`) | AV1 encoder | Inside the external FFmpeg build | BSD-style; not bundled here. |
| Rust standard library / toolchain | Build and runtime library | Not bundled as source | Rust is dual-licensed MIT / Apache-2.0. |
| fastmcp | Optional Python MCP companion only | Not bundled; see `mcp/requirements.txt` | See the installed package license. |

## Why FFmpeg is external

Bundling an FFmpeg binary would require shipping its license notices and source
offer, and would tie the release to one build's codec options. MovieDesk instead
runs `moviedesk doctor` and stops early if FFmpeg, `libsvtav1`, or AAC is
missing. This avoids a hidden GPL/LGPL compliance trap in the release archive.

## Demo assets

`samples/plate-a.png`, `samples/plate-b.png`, and `samples/front-transparent.png`
are procedural BlackSwanLabz project assets. No third-party photographs, AI
images, or licensed media are included. The demo videos are generated locally
from those embedded assets.

## Optional companion and proofs

`mcp/` contains selected project Python source from the MovieDesk headless v2
work. `proofs/` contains Lean source copied from the MovieDesk v3 evidence. Both
are provided as source; their external dependencies are not bundled.
