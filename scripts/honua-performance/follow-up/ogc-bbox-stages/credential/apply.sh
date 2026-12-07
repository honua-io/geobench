#!/usr/bin/env bash
# Apply the isolated equality probes to the pinned, clean server revision.
set -euo pipefail
dir=$(cd "$(dirname "$0")" && pwd)
reader=src/Honua.Db/Postgres/Features/FeatureStore/Services/PostgresStorageMappedFeatureReader.cs
git diff --quiet && git diff --cached --quiet || { echo 'Use a clean checkout' >&2; exit 1; }
case "$(git rev-parse HEAD)" in
  99531f8e44a309934fee865534e728f8b60ea769)
    git apply "$dir/../diagnostics.patch" ;;
  3a8f725a7c767f39dca13f882325ae469244764f)
    git apply --exclude="$reader" "$dir/../diagnostics.patch"
    git apply "$dir/candidate-reader.patch" "$dir/batch.patch" ;;
  *) echo 'Unrecognized source revision' >&2; exit 1 ;;
esac
git apply "$dir/unwrap.patch"
