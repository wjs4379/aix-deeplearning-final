"""Read local k6 report.json files; never run a load or modify source reports.

Usage: python3 scripts/analyze_k6_load.py ARTIFACT_DIR [REPORT ...] [--output aggregate.json]
The fixed normal-band criteria are exploratory, not a business SLA. Percentiles
are phase summaries, never pooled or averaged into a claimed global percentile.
"""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import sys


CRITERIA = {"valid_200_ratio_min": 0.99, "http_200_wall_p95_ms_max": 500,
            "dropped_iterations_max": 0, "unexpected_errors_max": 0,
            "incomplete_attempts_max": 0, "invalid_200_max": 0, "contract_errors_max": 0}


def display_path(path):
    resolved = path.resolve()
    root = Path(__file__).resolve().parents[1]
    return resolved.relative_to(root).as_posix() if resolved.is_relative_to(root) else path.name


def number(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) else None


def metric(metrics, name):
    value = metrics.get(name, {})
    if not isinstance(value, dict):
        return {}
    return value.get("values", value)  # legacy --summary-export or nested values


def counter(metrics, name):
    value = metric(metrics, name)
    return {"count": number(value.get("count")), "rate_per_second": number(value.get("rate"))}


def trend(metrics, name):
    value = metric(metrics, name)
    return {key: number(value.get(key)) for key in ("avg", "med", "p(95)", "p(99)", "max")}


def ratio(numerator, denominator):
    return numerator / denominator if numerator is not None and denominator is not None and denominator > 0 else None


def total(values):
    return sum(values) if all(value is not None for value in values) else None


def interruption(metadata, phase):
    """Only explicit fields establish interrupted iterations; absence is unknown."""
    sources = [("phase", phase), ("metadata", metadata)]
    for label, obj in list(sources):
        if isinstance(obj, dict):
            for key in ("state", "summary_context", "raw_context", "data"):
                if isinstance(obj.get(key), dict):
                    sources.append((label + "." + key, obj[key]))
    for label, obj in list(sources):
        if isinstance(obj, dict) and isinstance(obj.get("state"), dict):
            sources.append((label + ".state", obj["state"]))
    for label, obj in sources:
        if not isinstance(obj, dict):
            continue
        for key in ("iterationsInterrupted", "interruptedIterations", "iterations_interrupted", "interrupted_iterations"):
            value = number(obj.get(key))
            if value is not None:
                return {"count": value, "basis": label + "." + key, "status": "reported"}
    return {"count": None, "basis": "no explicit interrupted-iteration field supplied", "status": "unknown"}


def read_metadata(directory, name):
    path = directory / (name + ".meta.json")
    if not path.is_file():
        return None, None, None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(value, dict):
            raise ValueError("metadata must be a JSON object")
        return value, display_path(path), None
    except (OSError, ValueError) as exc:
        return None, display_path(path), str(exc)


def analyze_phase(phase, report, directory):
    metrics = phase.get("metrics", {})
    if not isinstance(metrics, dict):
        raise ValueError("phase metrics must be an object")
    name = phase.get("name", "unnamed")
    metadata, metadata_path, metadata_error = read_metadata(directory, str(name))
    attempts = counter(metrics, "prediction_requests")
    started = counter(metrics, "prediction_started")
    incomplete = (started["count"] - attempts["count"]
                  if started["count"] is not None and attempts["count"] is not None else None)
    valid = counter(metrics, "prediction_valid_200")
    statuses = {str(code): counter(metrics, "prediction_http_" + str(code)) for code in (200, 429, 503, 504)}
    statuses["other"] = counter(metrics, "prediction_http_other")
    unexpected = counter(metrics, "prediction_unexpected_errors")
    invalid = counter(metrics, "prediction_invalid_200")
    contracts = counter(metrics, "prediction_contract_errors")
    wall = trend(metrics, "prediction_wall_200_ms")
    dropped = counter(metrics, "dropped_iterations")
    dropped["reported"] = "dropped_iterations" in metrics
    if not dropped["reported"] and "iterations" in metrics and "http_reqs" in metrics:
        dropped["count"] = 0
        dropped["basis"] = "not emitted in complete k6 summary; inferred zero, not an explicit zero sample"
    else:
        dropped["basis"] = "k6 dropped_iterations counter" if dropped["reported"] else "unknown"
    success_ratio = ratio(valid["count"], attempts["count"])
    checks = {
        "valid_200_ratio": None if success_ratio is None else success_ratio >= CRITERIA["valid_200_ratio_min"],
        "http_200_wall_p95": None if wall["p(95)"] is None or not valid["count"] else wall["p(95)"] <= CRITERIA["http_200_wall_p95_ms_max"],
        "zero_dropped_iterations": None if dropped["count"] is None else dropped["count"] == 0,
        "zero_unexpected_errors": None if unexpected["count"] is None else unexpected["count"] == 0,
        "zero_incomplete_attempts": None if incomplete is None else incomplete == 0,
        "zero_invalid_200": None if invalid["count"] is None else invalid["count"] == 0,
        "zero_contract_errors": None if contracts["count"] is None else contracts["count"] == 0,
    }
    criterion = "FAIL" if False in checks.values() else ("UNKNOWN" if None in checks.values() else "PASS")
    notes = []
    if not dropped["reported"]:
        notes.append("Dropped-iteration zero is inferred from absence in a complete native summary.")
    if invalid["count"]:
        notes.append("HTTP-200 wall percentiles include invalid 200s; they are not valid-response-only percentiles.")
    if metadata_error:
        notes.append("Metadata could not be read: " + metadata_error)
    interrupted = interruption(metadata, phase)
    if interrupted["status"] == "unknown":
        notes.append("Interrupted iterations are unknown; zero is not assumed.")
    if incomplete is None:
        notes.append("No paired prediction_started/completed counters; request completion is unknown.")
    elif incomplete < 0:
        notes.append("Completed requests exceed started requests; paired-counter integrity is inconsistent.")
    if report.get("configuration", {}).get("preallocated_vus") is None:
        notes.append("Effective preallocated VUs are not in run configuration; inspect the archived harness/options.")
    request_rate = attempts["rate_per_second"]
    inferred_seconds = ratio(attempts["count"], request_rate)
    return {
        "name": name, "target_rps": number(phase.get("target_rps")),
        "duration_seconds": number(phase.get("duration_seconds")),
        "started_at": phase.get("started_at"), "finished_at": phase.get("finished_at"),
        "process_seconds": number(phase.get("process_seconds")),
        "counter_inferred_seconds": inferred_seconds,
        "started_attempts": started, "attempts": attempts,
        "incomplete_attempts": {"count": incomplete,
                                "basis": "prediction_started.count - prediction_requests.count" if incomplete is not None else "unknown",
                                "scope": "started HTTP attempts not reaching the completed-request counter; distinct from native k6 interrupted iterations"},
        "valid_200": valid, "goodput_rps": valid["rate_per_second"],
        "valid_200_ratio": success_ratio,
        "http_200_ratio": ratio(statuses["200"]["count"], attempts["count"]),
        "statuses": statuses, "http_200_client_wall_ms": wall,
        "http_429_client_wall_ms": trend(metrics, "prediction_wall_429_ms"),
        "transport_errors": counter(metrics, "prediction_transport_errors"),
        "unexpected_errors": unexpected, "contract_errors": contracts, "invalid_200": invalid,
        "cache": {key: counter(metrics, "prediction_cache_" + key) for key in ("hit", "miss", "bypass", "unknown")},
        "error_codes": {key: counter(metrics, "prediction_error_" + key) for key in (
            "model_busy", "storage_unavailable", "dependency_unavailable", "model_error", "request_timeout", "other")},
        "dropped_iterations": dropped, "completed_iterations": counter(metrics, "iterations"),
        "interrupted_iterations": interrupted,
        "normal_criterion": {"result": criterion, "checks": checks,
                             "scope": "exploratory response/latency/dropped/error/completion criteria; not whole-run integrity or production capacity"},
        "same_java_pid": phase.get("same_java_pid"), "same_model_pid": phase.get("same_model_pid"),
        "liveness_status": phase.get("liveness_status"), "readiness_status": phase.get("readiness_status"),
        "metadata_path": metadata_path, "metadata": metadata, "observations": notes,
    }


def analyze_report(path):
    raw = path.read_bytes()
    report = json.loads(raw)
    if not isinstance(report, dict) or not isinstance(report.get("phases"), list):
        raise ValueError("input must be a report object with a phases array")
    phases = [analyze_phase(phase, report, path.parent) for phase in report["phases"]]
    for index, phase in enumerate(phases):
        previous = phases[index - 1] if index else None
        gap = None
        if previous and previous["finished_at"] and phase["started_at"]:
            try:
                before = datetime.fromisoformat(previous["finished_at"])
                after = datetime.fromisoformat(phase["started_at"])
                if before.utcoffset() is not None and after.utcoffset() is not None:
                    gap = (after - before).total_seconds()
            except (TypeError, ValueError):
                pass
        same_pids = {}
        for name in ("java", "model"):
            current_pid = number(phase.get("same_" + name + "_pid"))
            prior_pid = number(previous.get("same_" + name + "_pid")) if previous else None
            same_pids[name] = current_pid == prior_pid if current_pid and prior_pid else None
        same_instance = (all(same_pids.values()) if all(v is not None for v in same_pids.values()) else None)
        phase["previous_phase"] = previous["name"] if previous else None
        phase["gap_after_previous_phase_seconds"] = gap
        phase["same_recorded_pids_as_previous_phase"] = same_pids
        phase["same_recorded_java_and_model_as_previous_phase"] = same_instance
    observations = []
    attempts = total([p["attempts"]["count"] for p in phases])
    successes = total([p["valid_200"]["count"] for p in phases])
    confirmed = total([p["statuses"]["200"]["count"] for p in phases])
    warmup = number(report.get("warmup_successes"))
    counts = report.get("database_counts")
    committed = number(counts.get("prediction_log")) if isinstance(counts, dict) else None
    extra = committed - confirmed - warmup if all(n is not None for n in (committed, confirmed, warmup)) else None
    if extra:
        observations.append("Committed predictions differ from warmup plus confirmed HTTP 200s; preserve ambiguous responses and inspect transport/errors.")
    configuration = report.get("configuration", {})
    if configuration.get("label") == "pilot" and configuration.get("max_vus", 0) > 128 and "preallocated_vus" not in configuration:
        observations.append("Legacy high-fanout pilot: connection-pressure exploration; do not use as a clean admission/capacity boundary.")
    if report.get("result") != "PASS":
        observations.append("Runner did not finish PASS; phase metric criteria do not establish complete-run integrity.")
    if not phases:
        observations.append("No measured phases were recorded.")
    return {
        "report_path": display_path(path), "report_sha256": hashlib.sha256(raw).hexdigest(),
        "run_id": report.get("run_id"), "runner_result": report.get("result"), "runner_error": report.get("error"),
        "started_at": report.get("started_at"), "finished_at": report.get("finished_at"),
        "configuration": configuration, "workload": report.get("workload"),
        "environment": report.get("environment"), "sha256": report.get("sha256"),
        "phases": phases, "totals": {"attempts": attempts, "valid_200": successes,
                                       "valid_200_ratio": ratio(successes, attempts)},
        "database_counts": counts, "warmup_successes": warmup,
        "database_expected_successes": report.get("database_expected_successes"),
        "committed_without_confirmed_200": report.get("committed_without_confirmed_200", extra),
        "derived_committed_minus_warmup_and_confirmed_200": extra,
        "database_matches_confirmed_http": report.get("database_matches_confirmed_http"),
        "model_access_counts": report.get("model_access_counts"),
        "default_stack_state_unchanged": report.get("default_stack_state_unchanged"),
        "observations": observations,
    }


def group_phases(reports):
    grouped = {}
    for report in reports:
        config = report["configuration"]
        for phase in report["phases"]:
            hashes = report.get("sha256") or {}
            key = (config.get("cache"), config.get("repos"), config.get("preallocated_vus"),
                   config.get("max_vus"), phase["target_rps"], phase["duration_seconds"],
                   hashes.get("application.jar"), hashes.get("model_r1.json"), hashes.get("predict.js"))
            grouped.setdefault(key, []).append((report, phase))
    result = []
    for key, rows in grouped.items():
        p95s = [p["http_200_client_wall_ms"]["p(95)"] for _, p in rows]
        result.append({
            "labels": sorted({str(r["configuration"].get("label")) for r, _ in rows}),
            "cache": key[0], "repos": key[1], "preallocated_vus": key[2],
            "max_vus": key[3], "target_rps": key[4], "duration_seconds": key[5],
            "application_jar_sha256": key[6], "model_sha256": key[7], "harness_sha256": key[8],
            "phase_count": len(rows), "distinct_run_count": len({r["run_id"] for r, _ in rows}),
            "normal_criterion_passes": sum(p["normal_criterion"]["result"] == "PASS" for _, p in rows),
            "phase_p95_ms": p95s,
            "worst_phase_p95_ms": max((v for v in p95s if v is not None), default=None),
            "goodput_rps_each_phase": [p["goodput_rps"] for _, p in rows],
            "valid_200_ratio_each_phase": [p["valid_200_ratio"] for _, p in rows],
            "references": [{"run_id": r["run_id"], "phase": p["name"]} for r, p in rows],
        })
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inputs", nargs="+", type=Path, help="report.json files or directories searched recursively")
    parser.add_argument("--output", type=Path, help="write aggregate JSON instead of stdout; input reports remain untouched")
    args = parser.parse_args()
    paths, errors = set(), []
    for source in args.inputs:
        if source.is_dir():
            found = list(source.rglob("report.json"))
            paths.update(p.resolve() for p in found)
            if not found:
                errors.append({"path": display_path(source), "error": "no report.json found"})
        elif source.is_file():
            paths.add(source.resolve())
        else:
            errors.append({"path": display_path(source), "error": "input does not exist"})
    if args.output and (args.output.resolve() in paths or args.output.name == "report.json"
                        or args.output.name.endswith((".summary.json", ".meta.json")) or args.output.suffix != ".json"):
        parser.error("output must be an aggregate .json path, not a report/summary/metadata input")
    reports = []
    for path in sorted(paths):
        try:
            reports.append(analyze_report(path))
        except (OSError, ValueError, TypeError, KeyError) as exc:
            errors.append({"path": display_path(path), "error": str(exc)})
    result = {"generated_at": datetime.now(timezone.utc).isoformat(),
        "analysis_result": "PARTIAL" if errors else "COMPLETE", "normal_criteria": CRITERIA,
        "metrics_basis": {
            "scope": "same-host loopback observations; fixed exploratory criteria, not business SLA or maximum production capacity",
            "rates": "k6 Counter count/rate from each native summary; configured target RPS is distinct from observed attempted rate and valid-response goodput",
            "client_wall": "prediction_wall_200_ms measures POST start through response completion, including client connection wait; all HTTP 200s, with invalid-200 count reported separately",
            "percentiles": "per-phase p95/p99 only; phase percentiles are not averaged or pooled",
            "completion": "native interrupted iteration counts are unknown unless explicitly supplied; paired prediction_started minus prediction_requests counters separately establish incomplete HTTP attempts when available; scheduled counts are never used to invent completion",
            "dropped": "missing dropped_iterations in a complete native summary is recorded as inferred zero with reported=false",
            "integrity": "runner PASS, DB reconciliation and phase normal-band criteria are separate conclusions; absent started/completed evidence makes the full phase criterion UNKNOWN",
            "recovery_timing": "interphase gap uses next started_at minus previous finished_at (offset-aware timestamps only); same-instance evidence compares recorded Java/model PIDs, without assuming unknown IDs match",
        }, "reports": reports, "groups": group_phases(reports), "input_errors": errors}
    encoded = json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(encoded, encoding="utf-8")
    else:
        sys.stdout.write(encoded)
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
