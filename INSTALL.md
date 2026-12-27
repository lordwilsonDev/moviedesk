# Install MovieDesk CLI v0.2.0

Status: **draft release candidate.** The links below become live only after the GitHub release is published. GitHub Actions CI passed on Linux x86-64 and macOS 15 ARM64. Publication is blocked until Wilson completes the M1 cold-download test and approves it.

## Required tools

- `ffmpeg` and `ffprobe` on `PATH`, or set `MOVIEDESK_FFMPEG` and `MOVIEDESK_FFPROBE`.
- FFmpeg must include `libsvtav1` and AAC. Run `moviedesk doctor` to check.
- No Python, virtualenv, GPU, network, or database is needed for the CLI.
- FFmpeg is **not bundled**. Install it yourself and comply with its license.

## Download files for v0.2.0

- Linux x86-64: `moviedesk-v0.2.0-linux-x86_64.tar.gz`
- macOS Apple Silicon: `moviedesk-v0.2.0-macos-arm64.tar.gz`
- Checksums: `SHA256SUMS.txt`
- Release page: `https://github.com/lordwilsonDev/moviedesk/releases/tag/v0.2.0`

Each archive contains `moviedesk`, `README.md`, `LICENSE`, `INSTALL.md`, `CHANGELOG.md`, `THIRD-PARTY-NOTICES.md`, `PROVENANCE.json`, and an inner `SHA256SUMS.txt`.

## Install on Linux x86-64

```sh
mkdir -p "$HOME/moviedesk-download"
cd "$HOME/moviedesk-download"
curl -fLO https://github.com/lordwilsonDev/moviedesk/releases/download/v0.2.0/moviedesk-v0.2.0-linux-x86_64.tar.gz
curl -fLO https://github.com/lordwilsonDev/moviedesk/releases/download/v0.2.0/SHA256SUMS.txt
grep 'moviedesk-v0.2.0-linux-x86_64.tar.gz' SHA256SUMS.txt > my.sum
sha256sum -c my.sum
tar -xzf moviedesk-v0.2.0-linux-x86_64.tar.gz
sudo install -m 0755 moviedesk-v0.2.0-linux-x86_64/moviedesk /usr/local/bin/moviedesk
```

Install FFmpeg on Ubuntu 24.04:

```sh
sudo apt-get update
sudo apt-get install -y ffmpeg
ffmpeg -hide_banner -encoders 2>/dev/null | grep libsvtav1
```

If `libsvtav1` is absent, install a build that includes it. Do not swap in another encoder and claim the pinned AV1 settings were tested.

## Install on macOS Apple Silicon

```sh
mkdir -p "$HOME/moviedesk-download"
cd "$HOME/moviedesk-download"
curl -fLO https://github.com/lordwilsonDev/moviedesk/releases/download/v0.2.0/moviedesk-v0.2.0-macos-arm64.tar.gz
curl -fLO https://github.com/lordwilsonDev/moviedesk/releases/download/v0.2.0/SHA256SUMS.txt
grep 'moviedesk-v0.2.0-macos-arm64.tar.gz' SHA256SUMS.txt > my.sum
shasum -a 256 -c my.sum
tar -xzf moviedesk-v0.2.0-macos-arm64.tar.gz
sudo install -m 0755 moviedesk-v0.2.0-macos-arm64/moviedesk /usr/local/bin/moviedesk
```

Install FFmpeg:

```sh
brew install ffmpeg
ffmpeg -hide_banner -encoders 2>/dev/null | grep libsvtav1
```

### macOS Gatekeeper and code signing

The v0.2.0 binary is **unsigned and not notarized**. There is no Apple Developer ID signature. Do not treat it as signed.

A binary downloaded through a browser or some tools may get the `com.apple.quarantine` flag. macOS can then show "Apple could not verify..." and block it. After the SHA-256 check above passes, you can remove the quarantine flag for this one file:

```sh
xattr -d com.apple.quarantine ./moviedesk-v0.2.0-macos-arm64/moviedesk
```

If the attribute is absent, `xattr` prints a "No such xattr" message; that is harmless. This command does not make the binary signed. It only clears the download quarantine flag for that file. The M1 cold-download test is pending; the archive must not be published until that test passes.

## Verify

```sh
moviedesk doctor
moviedesk demo --work-dir "$HOME/moviedesk-demo"
```

Expected `doctor` last line: `status: PASS`. Expected `demo` last line: `DEMO PASS`. The demo should finish in about 15 seconds on the tested Linux host and prints paths to `cold.mp4`, `warm.mp4`, and `changed.mp4`.

If `MOVIEDESK_FFMPEG` points to a custom binary, `moviedesk` looks for `ffprobe` next to it. Set `MOVIEDESK_FFPROBE` to override that lookup.

## Optional curl installer

`scripts/install.sh` downloads the archive for the current platform, verifies the release checksum, and installs `moviedesk` to `/usr/local/bin` (or `$INSTALL_PREFIX`). It is provided for review and has not been tested against a live release yet:

```sh
curl -fsSL https://raw.githubusercontent.com/lordwilsonDev/moviedesk/main/scripts/install.sh | sh -s -- v0.2.0
```

On macOS the script does not remove the quarantine flag automatically. It prints the `xattr` instruction.

## Optional MCP companion

The Python MCP server is separate and not needed for the CLI. See [mcp/README.md](mcp/README.md).

## Uninstall

```sh
sudo rm /usr/local/bin/moviedesk
rm -rf "$HOME/moviedesk-demo"
```
