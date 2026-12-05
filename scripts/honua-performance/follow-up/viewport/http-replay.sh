# shellcheck shell=bash
# Sourced through reproduce-http.sh --viewport-replay after private provisioning.
replay_here=${here:?reproduce-http.sh required}/../follow-up/viewport
replay_path=/benchmark/scripts/honua-performance/follow-up/viewport/http-replay.js
k6=(docker run --rm --user "$(id -u):$(id -g)" --network "${COMPOSE_PROJECT_NAME}_default"
  --cpus 2 --memory 768m -v "$root:/benchmark:ro" -v "$raw:/out" -e SERVER=honua)
"${k6[@]}" -e EXPORT_QUERIES=true "$K6_IMAGE" run --quiet "$replay_path" >"$raw/queries.json"

export page_repeats=1
for layout in seed geographic; do
  fixture=seed
  if [[ $layout == geographic ]]; then
    geographic_ids
    fixture=clustered
  fi
  docker compose --profile honua exec -T postgis-honua psql -X -U geobench -d geobench -c "
    SELECT version(), postgis_lib_version(), pg_total_relation_size('public.bench_points'),
        (SELECT correlation FROM pg_stats WHERE schemaname='public' AND tablename='bench_points' AND attname='id')
  " >"$raw/$layout-storage.txt"
  python3 "$replay_here/http-replay.py" oracle "$PERF_SEED" "$raw/queries.json" "$layout" "$raw/oracle-$layout.json"
  for rep in 1 2 3; do
    policies=(off on)
    levels=(8 24)
    if [[ $rep == 2 ]]; then levels=(24 8); fi
    if [[ $layout == seed && $rep == 2 || $layout == geographic && $rep != 2 ]]; then policies=(on off); fi
    for policy in "${policies[@]}"; do
      arm="$layout-$rep-$policy"
      export Database__ForceCustomPlanForPointViewports=false
      if [[ $policy == on ]]; then Database__ForceCustomPlanForPointViewports=true; fi
      run_arm candidate "$arm" "$fixture"
      for level in warm "${levels[@]}"; do
        clients=$level
        iterations=600
        if [[ $level == warm ]]; then clients=8; iterations=200; fi
        "${k6[@]}" -e LAYOUT="$layout" -e CLIENTS="$clients" -e REQUESTS="$iterations" \
          "$K6_IMAGE" run --quiet --summary-export "/out/$arm-$level.json" "$replay_path" \
          >"$raw/$arm-$level.log" 2>&1
      done
    done
  done
done
python3 "$replay_here/http-replay.py" summarize "$raw" "${out:?private output required}/viewport-http.csv"
