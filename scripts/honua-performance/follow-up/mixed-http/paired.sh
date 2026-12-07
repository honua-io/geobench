#!/usr/bin/env bash
set -euo pipefail
: "${BASELINE_URL:?Set BASELINE_URL to the baseline origin}"
: "${CANDIDATE_URL:?Set CANDIDATE_URL to the candidate origin}"
: "${OUT:?Set OUT to a new result directory}"
directory=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
mkdir "$OUT"
fixture=${FIXTURE:-$directory/fixture.json}
clients=${CLIENTS:-4}
cycles=${CYCLES:-60}
warmup=${WARMUP:-2}
pairs=${PAIRS:-3}
[[ $pairs =~ ^[1-9][0-9]*$ ]] || { echo "PAIRS must be a positive integer" >&2; exit 1; }
runner=(python3 "$directory/replay.py")
for arm in baseline candidate; do
    url=$BASELINE_URL
    [[ $arm != candidate ]] || url=$CANDIDATE_URL
    "${runner[@]}" probe --base "$url" --fixture "$fixture" --output "$OUT/$arm-oracle.json"
done
oracles=(--baseline-oracle "$OUT/baseline-oracle.json" --candidate-oracle "$OUT/candidate-oracle.json")
"${runner[@]}" check "${oracles[@]}"
runs=()
failed=0
for ((pair = 1; pair <= pairs; pair++)); do
    arms=(baseline candidate)
    if ((pair % 2 == 0)); then
        arms=(candidate baseline)
    fi
    for arm in "${arms[@]}"; do
        url=$BASELINE_URL
        [[ $arm != candidate ]] || url=$CANDIDATE_URL
        file=$OUT/$arm-$pair.json
        echo "Pair $pair/$pairs, $arm ($cycles cycles, $clients clients)"
        rc=0
        "${runner[@]}" run --base "$url" --fixture "$fixture" --arm "$arm" --pair "$pair" \
            --oracle "$OUT/$arm-oracle.json" --clients "$clients" --cycles "$cycles" --warmup "$warmup" --output "$file" || rc=$?
        if ((rc == 3)); then
            failed=1
        elif ((rc != 0)); then
            exit "$rc"
        fi
        runs+=("$file")
    done
done
"${runner[@]}" summarize "${oracles[@]}" --runs "${runs[@]}" --output "$OUT/summary.json"
exit "$failed"
