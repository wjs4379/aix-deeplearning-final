# Local prediction load harness

`predict.js` sends one new prediction per iteration at a fixed arrival rate. It does not retry, warm up, start servers, or change production settings. The operator must provide a fresh `RUN_ID` for every invocation and control the isolated DB, server limits, and cache settings separately.

```sh
k6 run --summary-export code/backend/artifacts/load-example.json \
  -e BASE_URL=http://127.0.0.1:8080 -e RUN_ID=example-unique-001 \
  -e RATE=10 -e DURATION=15 -e MAX_VUS=256 -e PR_OFFSET=0 scripts/load/predict.js
```

Keep summary outputs inside this repository. `BASE_URL` accepts only an HTTP(S) origin with literal `127.0.0.1` or `[::1]`; redirects are disabled. `DURATION` is an integer number of seconds. `RATE` is 1–10,000, `MAX_VUS` is 1–512 (default 256), `PRE_ALLOCATED_VUS` defaults to `min(MAX_VUS, max(16, RATE))`, and `REPO_COUNT` defaults to 128. `RATE * DURATION` must be less than 1,000,000. VU exhaustion is visible as k6 `dropped_iterations` and must not be interpreted as server capacity.

Each request has a unique run/scenario/iteration/VU idempotency key and PR number `PR_OFFSET + iteration + 1`. Assign `PR_OFFSET=phaseIndex * 1000000` for disjoint number ranges across phases (default offset 0). The run-specific repository namespace also prevents durable identity overlap across runs; repositories rotate over `REPO_COUNT` names to avoid putting every request behind one repository row lock. `repo_prior_prs=5` keeps feature values and the expected probability `0.9165` constant. This tests the sample feature distribution, not arbitrary PR workloads.

Primary metrics:

- `prediction_started` counts attempts immediately before HTTP dispatch; compare it with completed `prediction_requests`. Their difference is unfinished started work, distinct from k6's native interrupted-iteration metadata, which this k6 version does not export explicitly.
- `prediction_requests`, `prediction_http_200/429/503/504`, `prediction_http_other`, `prediction_transport_errors`: completed attempts split by result.
- `prediction_valid_200` and `prediction_valid_200_rate`: good prediction count and good predictions / all completed attempts. Validation includes the exact three JSON fields, expected probability/version, request ID, cache status, and processing-time header. A 429 is never successful goodput. Divide the count by the scenario observation window separately when reporting goodput per second.
- `prediction_wall_200_ms`, `prediction_wall_429_ms`: client wall time for each status, kept separate. Standard `http_req_duration` includes mixed statuses and is not the successful-request latency.
- `prediction_processing_200_ms`, `prediction_model_200_ms`: server processing header and `elapsed_ms`, respectively; neither replaces client wall time.
- `prediction_unexpected_errors`: every transport failure, 503, 504, other HTTP result, invalid 200, or malformed 429. `prediction_invalid_200` and `prediction_contract_errors` identify response-contract problems. `prediction_error_model_busy/storage_unavailable/dependency_unavailable/model_error/request_timeout/other` are explicit counters available in the summary JSON. `prediction_error_responses` additionally carries bounded `error_code` and `status` tags for granular output; ordinary summary JSON does not preserve every tag combination.
- `prediction_cache_hit/miss/bypass/unknown`: successful-HTTP response cache states. Cache HIT still calls Python prepare; only inference is skipped. Unique idempotency keys prevent durable response replay from masquerading as prediction throughput.

No thresholds are configured in k6. For exploration, the analyzer classifies a rate as within the chosen normal range only when valid-200 ratio is at least 99%, successful wall-time p95 is at most 500ms, no iterations were dropped, started and completed attempts match, and no contract/unexpected errors occurred. Native interrupted iterations remain unknown when no explicit field is exported. These are experimental criteria, not a production SLA. A zero k6 exit code or runner `PASS` means that measurement/auditing completed, not that an overload phase passed the normal criteria. Stress and recovery must be reported separately, with offered rate, delivered requests, valid goodput, latency, rejection/error counts, VU allocation, DB/cache/model configuration, and observation time.

## Isolated, reproducible local run

The recorded run used macOS. The isolated runner reads macOS hardware counters with `sysctl`. Follow the [backend setup](../../code/backend/README.md#환경-준비) for JDK 21, the Python environment and project-local Redis. From the repository root, build the application with `(cd code/backend && ./gradlew bootJar)`, place the k6 2.4.0 executable at `.runtime/k6/k6`, and run the commands below. The runner checks the JAR and production source hashes against the committed verification summary before sending traffic.

```sh
./run_python.sh scripts/run_k6_load.py --label confirm-example \
  --rates 50,200,400,1200,50 --duration 30 --warmup 100 \
  --cache disabled --repos 128 --preallocated-vus 32 --max-vus 64
./run_python.sh scripts/analyze_k6_load.py code/backend/artifacts/k6 \
  --output code/backend/artifacts/k6/aggregate.json
```

The runner creates its own Java, real R1 Python, Redis and H2 files on random loopback ports. It checks the existing runtime/source hashes, freezes the harness and runner in the output, warms up with 100 new requests, and keeps the same application/model processes and DB across phases. Each phase starts a separate k6 process; this is not a continuous ramp. It records process IDs, health, raw events, summaries, configuration, versions and hashes, then reconciles the three DB table counts with confirmed and ambiguous responses. Model prepare/infer counts are recorded for a separate cross-check. It stops only processes it created and checks that the default stack's process-state file is unchanged. Outputs are ignored under `code/backend/artifacts/k6/`.

The runner defaults to fixed **32 preallocated / 64 maximum VUs**, unlike the standalone harness defaults above. A k6 VU can retain an idle HTTP connection; VU count is not the application's in-flight request count. Raising VUs beyond the server's connection limit can turn an admission-control test into a connection-pressure test. See the measured [2026-12-10 results](../../code/backend/docs/K6_LOAD_TESTS.md).

The executor/identity/metric APIs follow the primary [constant-arrival-rate](https://grafana.com/docs/k6/latest/using-k6/scenarios/executors/constant-arrival-rate/), [k6/execution](https://grafana.com/docs/k6/latest/javascript-api/k6-execution/), and [custom metrics](https://grafana.com/docs/k6/latest/using-k6/metrics/create-custom-metrics/) documentation. This harness contains no measured results.
