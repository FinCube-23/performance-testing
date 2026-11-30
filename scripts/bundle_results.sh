#!/usr/bin/env bash
# Pack results/ into one archive for the Zenodo version (raw data is not kept in git).
#   scripts/bundle_results.sh v2.0.0
# Database dumps (*.dump) contain account data: they are left out of the archive and only
# their SHA-256 hashes are published, in dist/forensic-dumps-<tag>.sha256.
set -euo pipefail
TAG="${1:?usage: bundle_results.sh <tag>}"
OUT="dist/results-$TAG.tar.gz"; mkdir -p dist
SHA="$(command -v shasum >/dev/null && echo "shasum -a 256" || echo sha256sum)"
# Re-verify every run before packing.
for s in results/*/*/run-*/SHA256SUMS; do
  ( cd "$(dirname "$s")" && $SHA -c --quiet SHA256SUMS ) \
    || { echo "checksum mismatch in $(dirname "$s")"; exit 1; }
done
# Re-run the secret check over every logs folder: nothing may be packed if a known secret value is found.
for d in results/*/*/run-*/logs; do
  [[ -d "$d" ]] || continue
  scripts/service_logs.sh --check "$d" > /dev/null || { echo "known secret value found in $d; refusing to pack"; exit 1; }
done
# Hashes of the private dumps (same format as `shasum -a 256`, paths relative to the repository root).
: > "dist/forensic-dumps-$TAG.sha256"
while IFS= read -r -d '' f; do $SHA "$f" >> "dist/forensic-dumps-$TAG.sha256"; done < <(find results -type f -name '*.dump' -print0 | sort -z)
find results -path '*/run-*' -name manifest.json | sort > dist/run-index-$TAG.txt
tar --exclude='*.dump' -czf "$OUT" results
( cd dist && $SHA "$(basename "$OUT")" > "$(basename "$OUT").sha256" )
echo "$OUT ($(du -h "$OUT" | cut -f1)), $(wc -l < dist/run-index-$TAG.txt) runs, $(wc -l < "dist/forensic-dumps-$TAG.sha256") dump hashes"
