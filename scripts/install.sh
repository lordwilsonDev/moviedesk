#!/bin/sh
# MovieDesk CLI installer. Verifies the release SHA-256 before installing.
# NOT yet tested against a live GitHub release (v0.2.0 is still draft).
set -eu

VERSION="${1:-v0.2.0}"
case "$VERSION" in
  v[0-9]*.[0-9]*.[0-9]*) ;;
  *) echo "usage: install.sh [vMAJOR.MINOR.PATCH]" >&2; exit 2 ;;
esac

OS="$(uname -s)"
ARCH="$(uname -m)"
case "$OS:$ARCH" in
  Linux:x86_64) LABEL="linux-x86_64" ;;
  Darwin:arm64) LABEL="macos-arm64" ;;
  *)
    echo "unsupported platform: $OS $ARCH (supported: Linux x86_64, macOS arm64)" >&2
    exit 1
    ;;
esac

ASSET="moviedesk-${VERSION}-${LABEL}.tar.gz"
BASE="https://github.com/lordwilsonDev/moviedesk/releases/download/${VERSION}"
TMP="$(mktemp -d)"
cleanup() { rm -rf "$TMP"; }
trap cleanup EXIT HUP INT TERM

echo "Downloading ${ASSET}..."
curl -fsSL "${BASE}/${ASSET}" -o "$TMP/${ASSET}"
curl -fsSL "${BASE}/SHA256SUMS.txt" -o "$TMP/SHA256SUMS.txt"
grep -F "  ${ASSET}" "$TMP/SHA256SUMS.txt" > "$TMP/our.sum"
if [ ! -s "$TMP/our.sum" ]; then
  echo "checksum entry not found for ${ASSET}" >&2
  exit 1
fi
(cd "$TMP" && if command -v sha256sum >/dev/null 2>&1; then sha256sum -c our.sum; else shasum -a 256 -c our.sum; fi)

tar -xzf "$TMP/${ASSET}" -C "$TMP"
BIN="$TMP/moviedesk-${VERSION}-${LABEL}/moviedesk"
if [ ! -f "$BIN" ]; then
  echo "archive did not contain expected binary" >&2
  exit 1
fi

DEST="${INSTALL_PREFIX:-/usr/local/bin}"
if [ ! -d "$DEST" ]; then
  mkdir -p "$DEST" 2>/dev/null || sudo mkdir -p "$DEST"
fi
if [ -w "$DEST" ]; then
  install -m 0755 "$BIN" "$DEST/moviedesk"
else
  sudo install -m 0755 "$BIN" "$DEST/moviedesk"
fi

echo "Installed $DEST/moviedesk"
if [ "$OS" = "Darwin" ]; then
  echo "The binary is unsigned. If macOS blocks it after download, verify the checksum first, then run:"
  echo "  xattr -d com.apple.quarantine $DEST/moviedesk"
fi
echo "Now run: moviedesk doctor && moviedesk demo"
