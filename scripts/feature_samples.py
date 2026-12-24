"""Read the k6 samples of one measured window and summarize them."""
import gzip
import hashlib
import math
import zlib
from collections import Counter
from pathlib import Path

from evidence_json import unique_json
from feature_error_budget import (
    INVALID_RESPONSES,
    LATENCY_MISMATCH,
    NO_VALID_COMPLETIONS,
    ErrorClasses,
    tolerate_explicit_errors,
)
from feature_scores import bounded_throughput

WINDOW_METRICS = {"feature_started", "feature_completed", "feature_invalid", "feature_latency"}
COUNTED_METRICS = {"dropped_iterations": "dropped", "feature_started": "started",
                   "feature_completed": "completed", "feature_invalid": "invalid"}


def distribution(values):
    values = sorted(values)
    if not values:
        return None
    # Nearest-rank quantiles of actual samples, never averages of quantiles.
    return {name: values[max(0, math.ceil(len(values) * quantile) - 1)]
            for name, quantile in (("p50", .50), ("p95", .95), ("p99", .99))}


def open_artifact(path):
    """Receipts hash the original bytes, including when replaying compressed archives."""
    path = Path(path)
    if path.suffix == ".jsonl" and not path.exists():
        archive = path.with_suffix(".jsonl.gz")
        if archive.is_symlink():
            raise ValueError("Expected a regular compressed artifact")
        return gzip.open(archive, "rb")
    return path.open("rb")


def artifact_matches(path, digest):
    try:
        with open_artifact(path) as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest() == digest
    except (OSError, EOFError, zlib.error, ValueError):
        return False


def point_records(path):
    with open_artifact(path) as stream:
        for line in stream:
            if line.strip():
                yield unique_json(line, "k6 point")


def charged_errors(row, latencies, duration):
    """Return the throughput and percentiles if each explicit error had taken the longest latency of the row."""
    charges = [row["longest_ms"]] * row["explicit_errors"]["errors"]
    return {"throughput": bounded_throughput(row, duration), **distribution([*latencies, *charges])}


def load_json(path):
    return unique_json(path.read_text(encoding="utf-8"), path.name)


class FeatureSamples:
    """Tally the feature metrics of one k6 window. Reject samples that cannot belong to it."""

    def __init__(self, phase, *, window_requests, check_validations, wms, verify_http, optional_http):
        self.phase, self.window_requests, self.check_validations = phase, window_requests, check_validations
        self.wms, self.verify_http, self.optional_http = wms, verify_http, optional_http
        self.counts, self.requests, self.http_requests = Counter(), Counter(), Counter()
        self.starts, self.ends, self.outcomes, self.samples = (Counter() for _ in range(4))
        self.validations, self.http_samples = Counter(), Counter()
        self.latencies, self.http_durations = [], []
        self.longest = 0
        self.seen = set()
        self.http_tags_ok = True
        self.error_classes = ErrorClasses()

    def add(self, metric, value, tags):
        self.seen.add(metric)
        if (metric == "feature_latency" or metric == "http_req_duration" and tags.get("scenario") == "feature") and (
                type(value) in (int, float) and math.isfinite(value)):
            self.longest = max(self.longest, value)
        if not metric.startswith("feature_") and metric != "dropped_iterations":
            if metric.startswith("http_req_") and isinstance(value, (int, float)) and value < 0:
                self.counts["clock_anomalies"] += 1
            return
        if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
            raise ValueError("Invalid sample")
        if (self.wms or self.verify_http) and metric.startswith("feature_"):
            if tags.get("scenario") != "feature":
                raise ValueError("Invalid feature metric" if self.verify_http else "Invalid WMS metric")
            if metric == "feature_http_req_duration":
                self.http_samples[(tags["request"], tags["phase"], tags["valid"])] += 1
        if self.window_requests is not None and metric in WINDOW_METRICS:
            self.add_to_window(metric, value, tags)
        self.error_classes.add(metric, value, tags)
        self.count(metric, value, tags)
        if self.check_validations and metric == "feature_validated_full":
            if (value != 1 or tags.get("phase") not in (self.phase, "drain")
                    or tags.get("valid") not in ("true", "false")):
                raise ValueError("Invalid full validation metric")
            self.validations[(tags["request"], tags["phase"], tags["valid"])] += 1
        if (metric in ("feature_latency", "feature_http_req_duration")
                and tags.get("phase") == self.phase and tags.get("valid") == "true"):
            self.add_duration(metric, value, tags)

    def add_to_window(self, metric, value, tags):
        request, when, valid = tags["request"], tags["phase"], tags.get("valid")
        if (request not in self.window_requests or when not in (self.phase, "drain")
                or (metric != "feature_started" and valid not in ("true", "false"))):
            raise ValueError("Invalid window metric tags")
        if metric == "feature_started":
            if value != 1 or when != self.phase:
                raise ValueError("Unexpected request start")
            self.starts[request] += 1
        elif metric == "feature_completed":
            if value != 1:
                raise ValueError("Invalid completion counter")
            self.ends[(request, when, valid)] += 1
        elif metric == "feature_invalid":
            if value != int(valid == "false"):
                raise ValueError("Invalid semantic counter")
            self.outcomes[(request, when, valid)] += 1
        else:
            self.samples[(request, when, valid)] += 1

    def count(self, metric, value, tags):
        if name := COUNTED_METRICS.get(metric):
            self.counts[name] += value
        if metric == "feature_completed":
            self.counts[tags.get("phase", "unknown")] += value
        if metric == "feature_validated_full" and tags.get("phase") == self.phase:
            self.counts["validated_full"] += value

    def add_duration(self, metric, value, tags):
        if self.optional_http and tags.get("scenario") != "feature":
            self.http_tags_ok = False
        if metric == "feature_latency":
            self.latencies.append(value)
            self.requests[tags["request"]] += 1
            return
        self.http_durations.append(value)
        if self.optional_http:
            request = tags.get("request")
            if isinstance(request, str) and (self.window_requests is None or request in self.window_requests):
                self.http_requests[request] += 1
            else:
                self.http_tags_ok = False

    def require_drained_window(self):
        completed = totals_by_request(self.ends)
        if (self.starts != completed or self.ends != self.outcomes
                or self.samples != {k: v for k, v in self.ends.items() if k[1] == self.phase}):
            raise ValueError("Inconsistent or undrained window evidence")
        if (self.wms or self.verify_http) and self.http_samples != self.samples:
            kind = "feature" if self.verify_http else "WMS"
            raise ValueError(f"Missing or mismatched {kind} HTTP durations")

    def require_scheduled_validations(self, slots, offset, wms_sample_rate):
        """Include drain completions. Sampling uses the iteration at request start."""
        total = sum(self.starts.values())
        cycles, tail = divmod(total, len(slots))
        expected = Counter({key: cycles * count for key, count in Counter(slots).items()})
        expected.update(slots[:tail])
        if wms_sample_rate is None:
            selected = validations_per_block(slots, total, offset)
        else:
            selected = wms_validations(slots, total, wms_sample_rate)
        if (self.starts != expected or self.validations - self.ends
                or totals_by_request(self.validations) != selected):
            raise ValueError("Request mix or full validation sample differs from schedule")

    def failures(self):
        failures = []
        required = {"feature_started", "feature_completed", "feature_invalid"}
        if self.counts[self.phase]:  # A request that ends in the drain has no latency sample.
            required.add("feature_latency")
        if not required <= self.seen:
            failures.append("missing custom completion/semantic metrics")
        if self.counts["unknown"]:
            failures.append("unclassified completions")
        if not self.latencies:
            failures.append(NO_VALID_COMPLETIONS)
        if self.counts["invalid"] or self.counts["cancelled"]:
            failures.append(INVALID_RESPONSES)
        if self.counts[self.phase] != len(self.latencies):
            failures.append(LATENCY_MISMATCH)
        return failures

    def summary(self, duration, *, with_validation_counts):
        self.counts["cancelled"] = self.counts["started"] - self.counts["completed"]
        failures = self.failures()
        summary = {"counts": dict(self.counts), "requests": dict(self.requests),
                   "throughput": len(self.latencies) / duration,
                   "latency_ms": distribution(self.latencies), "failures": failures,
                   **self.error_classes.summary(self.counts, self.phase)}
        if "explicit_errors" in summary:
            summary.update(latency_sum_ms=sum(self.latencies), longest_ms=self.longest)
            if summary["explicit_errors"]["errors"] and self.latencies:
                summary["error_bound"] = charged_errors(summary, self.latencies, duration)
        if with_validation_counts:
            summary["full_validation_counts"] = {
                request: count for (request, when, valid), count in self.validations.items()
                if when == self.phase and valid == "true"
            }
        # OGC v2 allows missing HTTP timings. Only report percentiles for the same valid mix as latency.
        if self.http_durations and (not self.optional_http or (self.http_tags_ok and self.http_requests == self.requests)):
            summary["http_req_duration_ms"] = distribution(self.http_durations)
        return summary


def totals_by_request(counts):
    totals = Counter()
    for (request, _, _), count in counts.items():
        totals[request] += count
    return totals


def validations_per_block(slots, total, offset):
    """One full validation per 100 starts. The last block may end before its selected slot."""
    selected = Counter()
    for block in range((total + 99) // 100):
        slot = (block + (offset or 0)) % len(slots)
        if block * 100 + slot < total:
            selected[slots[slot]] += 1
    return selected


def wms_validations(slots, total, sample_rate):
    """raster-campaign.js selects (cycle + slot) % sample_rate == 0."""
    cycles, tail = divmod(total, len(slots))
    selected = Counter()
    for slot, request in enumerate(slots):
        count = cycles + int(slot < tail)
        selected[request] += len(range((-slot) % sample_rate, count, sample_rate))
    return selected


def summarize(path, duration, phase="measurement", *, window_requests=None, validation_slots=None,
              validation_offset=None, wms_sample_rate=None, verify_feature_http=False, optional_feature_http=False):
    samples = FeatureSamples(phase, window_requests=window_requests, check_validations=validation_slots is not None,
                             wms=wms_sample_rate is not None, verify_http=verify_feature_http,
                             optional_http=optional_feature_http)
    for entry in point_records(path):
        if entry.get("type") == "Point":
            data = entry["data"]
            samples.add(entry["metric"], data["value"], data.get("tags", {}))
    if window_requests is not None:
        samples.require_drained_window()
    if validation_slots is not None:
        samples.require_scheduled_validations(validation_slots, validation_offset, wms_sample_rate)
    return samples.summary(duration, with_validation_counts=validation_offset is not None)


def summarize_phase(path, manifest, scenario, phase):
    """Use the same evidence checks at collection and replay, including for legacy runs."""
    if "diagnostic_mixed_evidence" not in manifest or not scenario.startswith("mixed:vus:"):
        return tolerate_explicit_errors(summarize(path, manifest[phase], phase), manifest, phase)
    slots = manifest["corpus"]["mixed"]
    if (manifest["diagnostic_mixed_evidence"] is not True or manifest.get("smoke") is not True
            or manifest["mode"] != "diagnostic" or manifest["protocol"] != "ogc"
            or manifest["corpus_key"] != "v2" or manifest["validation_sample_rate"] != 100 or len(slots) != 10):
        raise ValueError("Unexpected mixed smoke configuration")
    # A single smoke repetition starts at slot zero. A short phase may legitimately
    # finish before every distinct request receives a full check within the phase.
    row = summarize(path, manifest[phase], phase, window_requests=set(slots), validation_slots=slots,
                    validation_offset=0, optional_feature_http=True)
    row = tolerate_explicit_errors(row, manifest, phase)
    row["missing_full_validation"] = sorted(set(slots) - row["full_validation_counts"].keys())
    return row
