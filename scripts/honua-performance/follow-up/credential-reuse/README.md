# Credential unwrap sharing and reuse window

Diagnostic comparison for honua-server #10826 (share pending credential unwraps),
#10827 (optional reuse window) and #10822 (page and exact total in one statement),
all in honua-server PR #10837.

## Method

`run.sh HONUA_IMAGE OUTPUT_DIR PROFILE` runs the OGC feature campaign against a
disposable LocalStack KMS: 100K points, 10 clients, exact `numberMatched`, no
compression, scenarios small viewport, medium viewport, equality and mixed. Each
server and its database get 4 CPUs and 4 GiB; the generator gets 8 CPUs.
Diagnostic mode: three repetitions, 30 s warm-up, 30 s measurement. The script
records host load, container count and running CI jobs before and after each run.

Profiles: `baseline` leaves the reuse window off (the default);
`credential-reuse-5s` sets `Limits__Connections__CredentialUnwrapReuseSeconds=5`.

## Result

Build host (64 cores), 9 Dec 2026, 12:00 to 13:06 UTC, CI held: 0 CI jobs before
and after every run, load average 2 to 9. All repetitions were within 1% of
their median. Raw output stays local under `results/quiet/window-*`.

| Image | Revision | Digest |
|---|---|---|
| Honua trunk | de242ba | `sha256:1a1895b0dd42356bccd94fa76540cf080ac4b133c01633598b3f5729d44da1b0` |
| Honua PR #10837 | 19481cc | `sha256:4051221093eb34aa5febec9b4ed17a2ca87d016231aa8ae7e00561c1f30ecb96` |

The trunk image is three commits behind the PR's base (04d8d97); the only source
difference is in proposal actor names. The PR image predates the change of the
default to 5 s, so the 5 s column was set by profile. GeoServer 3.0.2 ran in the same campaign as the 5 s column.

Median requests per second:

| Scenario | Trunk | PR, window off | PR, 5 s window | GeoServer 3.0.2 |
|---|---:|---:|---:|---:|
| Small viewport | 521 | 1,063 | 1,266 | 1,344 |
| Medium viewport | 164 | 163 | 166 | 96 |
| Equality | 405 | 484 | 487 | 504 |
| Mixed | 317 | 320 | 323 | 202 |

Median HTTP response time, ms (the request alone, without the generator's
response validation):

| Scenario | Trunk | PR, window off | PR, 5 s window | GeoServer 3.0.2 |
|---|---:|---:|---:|---:|
| Small viewport | 16.3 | 6.1 | 2.7 | 3.1 |
| Equality | 16.4 | 8.9 | 5.4 | 6.2 |

## Reading it

- With the window off, the small viewport doubles and equality gains 19%.
  Medium viewport and mixed do not change.
- The 5 s window adds 19% on the small viewport and puts response times below
  GeoServer's on both small scenarios.
- More than half of each small-viewport and equality iteration is spent in the
  generator validating the response, so requests per second understate the
  response-time difference there.

## Limits

Not publication evidence: diagnostic mode, a JIT image, and no calibration from
an isolated load generator. The trunk and window-off columns ran without
GeoServer alongside; GeoServer's figures come from the 5 s run.
