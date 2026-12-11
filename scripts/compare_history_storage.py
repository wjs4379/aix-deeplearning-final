"""Compare three historical model-input records with real Spring/R1 and private H2.

Run ./code/backend/gradlew -p code/backend bootJar, then
./run_python.sh scripts/compare_history_storage.py from the repository root.
The output directory contains the paired JSONL records, wire observations and results.
"""
import argparse
from contextlib import ExitStack
from copy import deepcopy
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import subprocess
import time
import uuid

import httpx
from verify_failures import Children, FaultProxy, available_port, require

ROOT = Path(__file__).resolve().parents[1]
API = ROOT / "code/api"
JAR = ROOT / "code/backend/build/libs/pr-merge-backend-0.0.1-SNAPSHOT.jar"
AGENTS = ("Claude_Code", "Copilot", "OpenAI_Codex", "Cursor", "Devin", "Google_Jules")


def encode(record):
    return json.dumps(record, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False).encode("utf-8")


def inputs():
    sample = json.loads((API / "example_request.json").read_text())
    sample.pop("repo_prior_prs")
    for agent in AGENTS:
        yield agent, {**sample, "agent": agent}
    files = sample["commits"][0]["files"]
    nullable = {**sample, "title": None, "body": None, "commits": [],
                "files": [{"filename": None, "additions": None, "deletions": None}]}
    yield "nullable_fields", nullable
    yield "fallback_files", {**sample, "commits": [], "files": files}
    yield "repeated_file", {**sample, "commits": sample["commits"] + [
        {"sha": "f3e4d5c", "files": [deepcopy(files[0])]}]}
    yield "both_lists", {**sample, "files": [{"filename": "ignored.md", "additions": 999, "deletions": 999}]}


def wait_for_health(client, url, process, children, marker):
    deadline = time.monotonic() + 35
    while time.monotonic() < deadline and process.poll() is None:
        if marker in children.logs[process.pid].read_text(errors="replace"):
            try:
                if client.get(url + "/health", timeout=1).is_success:
                    return
            except httpx.RequestError:
                pass
        time.sleep(.1)
    raise RuntimeError(f"Startup failed; see {children.logs[process.pid]}")


def start_stack(directory, cleanup):
    children = Children(directory)
    cleanup.callback(children.close)
    client = cleanup.enter_context(httpx.Client(timeout=8, trust_env=False))
    env = {key: value for key, value in os.environ.items()
           if not key.startswith(("APP_", "SERVER_", "SPRING_", "MODEL_", "CACHE_", "REDIS_"))
           and key not in {"DB_URL", "JAVA_TOOL_OPTIONS", "JDK_JAVA_OPTIONS", "_JAVA_OPTIONS",
                           "MAX_IN_FLIGHT", "MAX_REQUEST_BYTES", "REQUEST_BUDGET_MS"}}
    env["PR_API_MODEL_DIR"] = str(API)
    java_home = env.get("JAVA_HOME")
    if not java_home and Path("/usr/libexec/java_home").is_file():
        java_home = subprocess.check_output(["/usr/libexec/java_home", "-v", "21"], text=True).strip()
    java = Path(java_home) / "bin/java" if java_home else "java"
    model_port = available_port()
    model_url = f"http://127.0.0.1:{model_port}"
    model = children.start("model", [ROOT / "run_python.sh", "-m", "uvicorn", "--app-dir", API,
                                     "model_server:app", "--host", "127.0.0.1", "--port", model_port], env)
    wait_for_health(client, model_url, model, children, f"Uvicorn running on {model_url}")
    proxy = FaultProxy(model_url)
    cleanup.callback(proxy.close)
    inference_requests = []

    def capture_model_input(request):
        if request.url.path == "/internal/infer":
            inference_requests.append(json.loads(request.read()))

    proxy.client.event_hooks["request"].append(capture_model_input)
    api_port = available_port()
    spring_url = f"http://127.0.0.1:{api_port}"
    jdbc = f"jdbc:h2:file:{directory}/experiment;DB_CLOSE_ON_EXIT=FALSE;WRITE_DELAY=0"
    app = children.start("spring", [java, "-jar", JAR, "--server.address=127.0.0.1",
        f"--server.port={api_port}", f"--spring.datasource.url={jdbc}",
        "--spring.datasource.username=sa", "--spring.datasource.password=",
        f"--app.model.base-url=http://127.0.0.1:{proxy.server.server_port}", "--app.cache.enabled=false"], env)
    wait_for_health(client, spring_url, app, children, f"Tomcat started on port {api_port}")
    return client, spring_url, model_url, inference_requests


def predict(client, spring_url, capture, request):
    start = len(capture)
    response = client.post(spring_url + "/predict", json=request,
                           headers={"Idempotency-Key": str(uuid.uuid4())}).raise_for_status()
    require(response.headers["x-cache"] == "BYPASS" and len(capture) == start + 1,
            "Expected one fresh, uncached R1 call")
    return response, capture[start]


def differences(oracle, candidate):
    require(len(oracle) == 17 and oracle.keys() == candidate.keys(), "Feature schema mismatch")
    return [key for key in oracle if oracle[key] != candidate[key]]


def run_case(name, index, request, stack, streams):
    client, spring, model, capture = stack
    request = {**request, "pr_number": 4, "created_at": "2026-01-04T00:00:00Z",
               "repo": {**request["repo"], "full_name": f"history-study/case-{index:02d}"}}

    def add_pr(number):
        predict(client, spring, capture, {**request, "pr_number": number,
                                         "created_at": f"2026-01-{number:02d}T00:00:00Z"})

    add_pr(1)
    add_pr(2)
    original, sent = predict(client, spring, capture, request)
    request_id = original.headers["x-request-id"]
    latest = client.get(f"{spring}/predictions/{request_id}").raise_for_status().json()
    truth = sent["features"]
    require(truth["repo_prior_prs"] == 2 and sent["model_version"] == latest["model_version"]
            and latest["features"] == truth and latest["request"] == request
            and latest["merge_probability"] == original.json()["merge_probability"], "Original readback mismatch")
    schema_a = {field: latest[field] for field in ("request_id", "request", "merge_probability", "model_version")}
    schema_b = {**schema_a, "repo_prior_prs": latest["repo_prior_prs"]}
    schema_c = {**schema_b, "features": latest["features"]}
    records = dict(A=schema_a, B=schema_b, C=schema_c)
    byte_counts = {}
    # Serialize once for both size accounting and subsequent recovery. Oracle data stays separate.
    for scheme, row in records.items():
        data = encode(row)
        streams[scheme].write(data + b"\n")
        byte_counts[scheme] = len(data)
        records[scheme] = json.loads(data)

    # For A, actually resolve the omitted prior against the live database through Spring.
    # Distinct, fresh keys prevent idempotent replay; hardware/storage latency is not measured.
    _, original_state = predict(client, spring, capture, records["A"]["request"])
    require(not differences(truth, original_state["features"]), "No-drift control failed")
    add_pr(3)  # Created before #4, but first observed only after #4's prediction.
    _, changed_state = predict(client, spring, capture, records["A"]["request"])
    require(changed_state["features"]["repo_prior_prs"] == 3, "Late history fixture failed")

    saved_b = records["B"]
    supplied = {**saved_b["request"], "repo_prior_prs": saved_b["repo_prior_prs"]}
    prepared = client.post(model + "/internal/prepare", json=supplied).raise_for_status().json()
    require(prepared["model_version"] == saved_b["model_version"], "Pinned model version changed")
    candidates = dict(A=changed_state["features"], B=prepared["features"], C=records["C"]["features"])
    diffs = {scheme: differences(truth, candidate) for scheme, candidate in candidates.items()}
    require(diffs == {"A": ["repo_prior_prs"], "B": [], "C": []}, f"Unexpected restoration: {diffs}")
    audit = {"case": name, "request_id": request_id, "spring_to_infer": sent,
             "stable_recalculation": original_state["features"], "after_late_pr": candidates}
    streams["audit"].write(encode(audit) + b"\n")
    return {"case": name, "request_id": request_id, "model_version": sent["model_version"],
            "differences": diffs, "bytes": byte_counts}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--print-run-dir", action="store_true",
                        help="Print only the completed result directory for subsequent experiments")
    args = parser.parse_args()
    require(JAR.is_file(), "Build the Spring bootJar first")
    run_id = datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
    runtime = ROOT / ".runtime" / ("history-storage-" + run_id)
    output = ROOT / "code/backend/artifacts/history-strategies" / run_id
    runtime.mkdir(parents=True)
    output.mkdir(parents=True)
    with ExitStack() as cleanup:
        stack = start_stack(runtime, cleanup)
        streams = {key: cleanup.enter_context((output / (key + ".jsonl")).open("wb"))
                   for key in ("A", "B", "C", "audit")}
        cases = [run_case(name, i, request, stack, streams) for i, (name, request) in enumerate(inputs(), 1)]
    summary = {"run_id": run_id, "cases": cases, "model_version": cases[0]["model_version"],
               "sha256": {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                          for p in (API / "model_r1.json", API / "model_meta.json", API / "pr_features.py", JAR)},
               "no_drift_control_exact": len(cases), "initial_prior": 2, "late_prior": 3,
               "scope": "10 synthetic targets, omitted prior, one late earlier-created PR in each isolated repo. "
                        "One stored record + current history; no point-in-time event replay. Fixed model/preprocessor.",
               "storage_unit": "compact sorted UTF-8 JSON bytes per record, LF excluded; no H2 physical overhead",
               "results": {}}
    for scheme in ("A", "B", "C"):
        sizes = [c["bytes"][scheme] for c in cases]
        matches = [17-len(c["differences"][scheme]) for c in cases]
        summary["results"][scheme] = {"total_bytes": sum(sizes), "mean_bytes": sum(sizes)/len(sizes),
            "min_bytes": min(sizes), "max_bytes": max(sizes), "exact_records": matches.count(17),
            "min_matching_fields": min(matches), "max_matching_fields": max(matches),
            "read_path": {"A": "resolve current prior and run pinned preprocessor", "B": "run pinned preprocessor with stored prior",
                          "C": "read features directly"}[scheme]}
        require((output / (scheme + ".jsonl")).stat().st_size == sum(sizes) + len(sizes), "Byte audit failed")
    (output / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n")
    print(output)
    if not args.print_run_dir:
        print(json.dumps(summary["results"], indent=2))


if __name__ == "__main__":
    main()
