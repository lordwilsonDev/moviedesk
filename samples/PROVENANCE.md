# Sample provenance

These files are embedded in the `moviedesk` binary with `include_bytes!` for the
synthetic demo. They are procedural BlackSwanLabz project assets; no third-party
content is used.

| File | Dimensions | SHA-256 | Origin |
| --- | --- | --- | --- |
| `plate-a.png` | 3840x2160 RGBA | `c1e99ff604125fb542d6a604621404250f2a41e3fad71eead4d5c90a3c5c5484` | Procedural plate from MovieDesk v0.1.1 samples. |
| `plate-b.png` | 3840x2160 RGBA | `cc91c382bcee623f09683064c0b8e25d7cc5790555a3791b4d6fdd062ee070ce` | Procedural plate from MovieDesk v0.1.1 samples. |
| `front-transparent.png` | 3840x2160 RGBA | `2724b4126757d893b84a76d2317b1418f1839d9e9b2e8b1cd707984b4ec561c3` | Fully transparent foreground fixture from MovieDesk v0.1.1 samples. |

The demo creates a 48 kHz mono tone in memory and renders two 2-second shots
(96 frames) at 24 fps. The demo receipt labels the run `SYNTHETIC`; it is not
user media and not an M1 benchmark.
