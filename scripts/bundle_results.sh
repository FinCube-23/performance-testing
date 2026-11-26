#!/usr/bin/env bash
# Pack results/ into one archive for the Zenodo version (raw data is not kept in git).
#   scripts/bundle_results.sh v2.0.0
set -euo pipefail
TAG="${1:?usage: bundle_results.sh <tag>}"
OUT="dist/results-$TAG.tar.gz"; mkdir -p dist
# Re-verify every run before packing.
for s in results/*/*/run-*/SHA256SUMS; do
  ( cd "$(dirname "$s")" && $(command -v shasum >/dev/null && echo "shasum -a 256" || echo sha256sum) -c --quiet SHA256SUMS ) \
    || { echo "checksum mismatch in $(dirname "$s")"; exit 1; }
done
find results -path '*/run-*' -name manifest.json | sort > dist/run-index-$TAG.txt
tar -czf "$OUT" results
( cd dist && $(command -v shasum >/dev/null && echo "shasum -a 256" || echo sha256sum) "$(basename "$OUT")" > "$(basename "$OUT").sha256" )
echo "$OUT ($(du -h "$OUT" | cut -f1)), $(wc -l < dist/run-index-$TAG.txt) runs"
