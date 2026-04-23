#!/bin/bash
# Download the 9 TTF font files required by the infographic.
# Source: jsDelivr CDN mirror of Fontsource (Google Fonts upstream).

set -e
cd "$(dirname "$0")"
mkdir -p fonts
cd fonts

BASE="https://cdn.jsdelivr.net/fontsource/fonts"

echo "Downloading DM Sans…"
curl -sSL "$BASE/dm-sans@latest/latin-400-normal.ttf"        -o dm-sans-400.ttf
curl -sSL "$BASE/dm-sans@latest/latin-500-normal.ttf"        -o dm-sans-500.ttf
curl -sSL "$BASE/dm-sans@latest/latin-700-normal.ttf"        -o dm-sans-700.ttf

echo "Downloading Inter…"
curl -sSL "$BASE/inter@latest/latin-400-normal.ttf"          -o inter-400.ttf
curl -sSL "$BASE/inter@latest/latin-500-normal.ttf"          -o inter-500.ttf
curl -sSL "$BASE/inter@latest/latin-600-normal.ttf"          -o inter-600.ttf

echo "Downloading Source Serif 4…"
curl -sSL "$BASE/source-serif-4@latest/latin-400-normal.ttf" -o source-serif-4-400.ttf
curl -sSL "$BASE/source-serif-4@latest/latin-400-italic.ttf" -o source-serif-4-400-italic.ttf
curl -sSL "$BASE/source-serif-4@latest/latin-600-normal.ttf" -o source-serif-4-600.ttf

echo
echo "Done. $(ls *.ttf | wc -l) font files in $(pwd):"
ls -la *.ttf
