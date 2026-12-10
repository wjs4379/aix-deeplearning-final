"""Run real k6 against a private, unchanged Java/R1/Redis stack and disposable H2.

Example: ./run_python.sh scripts/run_k6_load.py --label pilot --rates 10,25,50,100,200,400 --duration 15
No public targets or existing application database/processes are used.
"""
import argparse
from datetime import datetime
import hashlib
from importlib.metadata import version
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import threading
import time
import uuid
import zipfile
from zoneinfo import ZoneInfo

import httpx
from verify_failures import Children, available_port, require

ROOT = Path(__file__).resolve().parents[1]
ARTIFACTS = ROOT / "code/backend/artifacts/k6"


def now():
    return datetime.now(ZoneInfo("Asia/Seoul")).isoformat()


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--label", default="pilot")
    parser.add_argument("--rates", default="10,25,50,100,200,400,800")
    parser.add_argument("--duration", type=int, default=15)
    parser.add_argument("--cache", choices=("disabled", "enabled"), default="disabled")
    parser.add_argument("--repos", type=int, default=128)
    parser.add_argument("--max-vus", type=int, default=64)
    parser.add_argument("--preallocated-vus", type=int, default=32)
    parser.add_argument("--warmup", type=int, default=100)
    args = parser.parse_args()
    rates = [int(n) for n in args.rates.split(",")]
    if (not re.fullmatch(r"[a-zA-Z0-9_-]{1,32}", args.label) or not rates
            or any(not 1 <= n <= 2000 for n in rates) or not 1 <= args.duration <= 180
            or not 1 <= args.repos <= 1024 or not 8 <= args.max_vus <= 512
            or not 1 <= args.preallocated_vus <= args.max_vus or not 1 <= args.warmup <= 500):
        parser.error("invalid bounded local load options")
    run_id = datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + args.label + "-" + uuid.uuid4().hex[:6]
    directory = ROOT / ".runtime" / ("k6-audit-" + run_id)
    directory.mkdir(parents=True)
    output = ARTIFACTS / run_id
    output.mkdir(parents=True)
    children = Children(directory)
    baseline_state = ROOT / ".runtime/stack/processes.json"
    original_state = baseline_state.read_bytes() if baseline_state.exists() else None
    jar_source = ROOT / "code/backend/build/libs/pr-merge-backend-0.0.1-SNAPSHOT.jar"
    jar = directory / "application.jar"
    k6 = ROOT / ".runtime/k6/k6"
    harness = ROOT / "scripts/load/predict.js"
    report = {"result": "RUNNING", "started_at": now(), "run_id": run_id,
              "scope": "same-host loopback, actual R1, unchanged API, disposable synchronous H2; not deployed capacity",
              "configuration": vars(args) | {"rates": rates}, "phases": [],
              "runtime_directory": str(directory.relative_to(ROOT)),
              "artifacts_directory": str(output.relative_to(ROOT)),
              "normal_criteria": {"success_ratio_min": .99, "successful_wall_p95_ms_max": 500,
                                  "dropped_iterations_max": 0, "unexpected_errors_max": 0,
                                  "description": "preselected exploratory criteria, not a business SLA"}}
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("SPRING_", "APP_", "SERVER_", "MODEL_", "CACHE_", "REDIS_", "K6_"))
           and k not in {"DB_URL", "JAVA_TOOL_OPTIONS", "JDK_JAVA_OPTIONS", "_JAVA_OPTIONS", "PR_API_MODEL_DIR",
                         "MAX_IN_FLIGHT", "MAX_REQUEST_BYTES", "REQUEST_BUDGET_MS", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"}}
    if not env.get("JAVA_HOME") and Path("/usr/libexec/java_home").exists():
        env["JAVA_HOME"] = subprocess.check_output(["/usr/libexec/java_home", "-v", "21"], text=True).strip()
    java = str(Path(env["JAVA_HOME"]) / "bin/java") if env.get("JAVA_HOME") else "java"
    client = httpx.Client(timeout=12, trust_env=False)
    monitor_stop = threading.Event()
    monitored = {}
    monitor = None
    samples = []
    base_sql = f"jdbc:h2:file:{directory}/prmerge;DB_CLOSE_ON_EXIT=FALSE;LOCK_TIMEOUT=1000;WRITE_DELAY=0"

    def resource_monitor():
        while not monitor_stop.wait(1):
            pids = {k: v.pid for k, v in list(monitored.items()) if v.poll() is None}
            if not pids:
                continue
            raw = subprocess.run(["ps", "-p", ",".join(map(str, pids.values())), "-o", "pid=,%cpu=,rss="],
                                 capture_output=True, text=True, timeout=3)
            resources = {}
            for line in raw.stdout.splitlines():
                pid, cpu, rss = line.split()
                resources[next((k for k, v in pids.items() if v == int(pid)), pid)] = {
                    "ps_percent_cpu": float(cpu), "rss_kib": int(rss)}
            samples.append({"time": now(), "processes": resources})

    def wait_ready(port, child, expected):
        deadline = time.monotonic() + 40
        while time.monotonic() < deadline:
            require(child.poll() is None, "owned server exited: " + children.logs[child.pid].read_text(errors="replace")[-1500:])
            try:
                response = client.get(f"http://127.0.0.1:{port}/health", timeout=.5)
                log = children.logs[child.pid].read_text(errors="replace")
                owned = f"Tomcat started on port {port}" in log or f"Uvicorn running on http://127.0.0.1:{port}" in log
                if owned and response.status_code == 200 and response.json().get("status") == expected:
                    return
            except (httpx.HTTPError, ValueError):
                pass
            time.sleep(.05)
        raise RuntimeError("isolated server readiness timeout")

    def persist():
        (output / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2))
        (output / "resources.json").write_text(json.dumps(samples, indent=2))

    try:
        require(all(p.is_file() for p in (jar_source, k6, harness)), "build JAR and prepare official k6/harness first")
        verified = json.loads((ROOT / "code/backend/docs/verification-summary.json").read_text())
        require(all((ROOT / p).is_file() and digest(ROOT / p) == value for p, value in verified["sha256"].items()),
                "production source/JAR differs from previously verified build")
        shutil.copy2(jar_source, jar)
        with zipfile.ZipFile(jar) as archive:
            h2_entry = next(p for p in archive.namelist() if re.fullmatch(r"BOOT-INF/lib/h2-[^/]+\.jar", p))
            (directory / "h2.jar").write_bytes(archive.read(h2_entry))
        k6_version = subprocess.check_output([str(k6), "version"], text=True).strip()
        report["environment"] = {"platform": platform.platform(), "python": platform.python_version(),
            "k6": k6_version, "java": subprocess.check_output([java, "-version"], stderr=subprocess.STDOUT, text=True).strip(),
            "hardware": subprocess.check_output(["sysctl", "-n", "hw.memsize", "hw.ncpu", "hw.model"], text=True).splitlines(),
            "git_head": subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip(),
            "shared_load_generator_host": True, "source_verified_at": verified["finished_at"]}
        report["environment"]["packages"] = {p: version(p) for p in ("xgboost", "pandas", "numpy", "fastapi", "uvicorn", "httpx")}
        report["sha256"] = {"application.jar": digest(jar), "k6": digest(k6), "predict.js": digest(harness),
                            "run_k6_load.py": digest(Path(__file__)),
                            "model_r1.json": digest(ROOT / "code/api/model_r1.json")}
        shutil.copy2(harness, output / "predict.js")
        shutil.copy2(Path(__file__), output / "run_k6_load.py")
        ports = [available_port() for _ in range(3)]
        require(len(set(ports)) == 3, "temporary port collision; rerun")
        api_port, model_port, redis_port = ports
        report["ports"] = {"java": api_port, "model": model_port, "redis": redis_port}
        env["PR_API_MODEL_DIR"] = str(ROOT / "code/api")
        model = children.start("model", [ROOT / "run_python.sh", "-m", "uvicorn", "--app-dir", ROOT / "code/api",
            "model_server:app", "--host", "127.0.0.1", "--port", model_port, "--limit-concurrency", "16",
            "--timeout-keep-alive", "5", "--timeout-graceful-shutdown", "10"], env)
        wait_ready(model_port, model, "ok")
        redis = children.start("redis", [ROOT / ".runtime/redis/bin/redis-server", "--bind", "127.0.0.1", "--port", redis_port,
            "--save", "", "--appendonly", "no", "--maxmemory", "64mb", "--maxmemory-policy", "allkeys-lru"], env)
        deadline = time.monotonic() + 5
        while True:
            ping = subprocess.run([str(ROOT / ".runtime/redis/bin/redis-cli"), "-p", str(redis_port), "PING"],
                                  text=True, capture_output=True)
            if ping.returncode == 0 and ping.stdout.strip() == "PONG":
                break
            require(redis.poll() is None and time.monotonic() < deadline, "owned Redis did not start")
            time.sleep(.05)
        app = children.start("java", [java, "-jar", jar, "--server.address=127.0.0.1", f"--server.port={api_port}",
            "--spring.datasource.url=" + base_sql, "--spring.datasource.username=sa", "--spring.datasource.password=",
            f"--app.model.base-url=http://127.0.0.1:{model_port}", "--app.cache.enabled=" + str(args.cache == "enabled").lower(),
            f"--spring.data.redis.port={redis_port}"], env, ROOT / "code/backend")
        wait_ready(api_port, app, "UP")
        api = f"http://127.0.0.1:{api_port}"
        monitored.update(java=app, model=model, redis=redis)
        monitor = threading.Thread(target=resource_monitor, daemon=True)
        monitor.start()
        sample = json.loads((ROOT / "code/api/example_request.json").read_text())
        for n in range(args.warmup):
            payload = {**sample, "repo": {**sample["repo"], "full_name": f"k6-warm/{n % args.repos}"},
                       "pr_number": n + 1}
            response = client.post(api + "/predict", json=payload, headers={"Idempotency-Key": run_id + f"-warm-{n}"})
            require(response.status_code == 200 and response.json()["merge_probability"] == .9165, "warmup prediction failed")
        report["warmup_successes"] = args.warmup
        report["workload"] = {"feature_source": "example_request.json", "expected_probability": .9165,
            "explicit_prior": 5, "repositories": args.repos, "new_keys_per_request": True,
            "default_admission": 8, "default_hikari": 8, "model_workers": 8,
            "cache_ttl_seconds": 60, "synchronous_h2_write_delay": 0}
        for index, rate in enumerate(rates):
            phase = f"{index:02}-{rate}rps"
            phase_env = {**env, "BASE_URL": api, "RATE": str(rate), "DURATION": str(args.duration),
                "RUN_ID": run_id + f"-p{index}", "REPO_COUNT": str(args.repos),
                "PR_OFFSET": str((index + 1) * 1_000_000), "MAX_VUS": str(args.max_vus),
                "PRE_ALLOCATED_VUS": str(args.preallocated_vus),
                "SUMMARY_META_PATH": str((output / (phase + ".meta.json")).relative_to(ROOT)),
                "K6_NO_USAGE_REPORT": "true", "K6_NO_COLOR": "true"}
            print(f"START {run_id} phase={phase} cache={args.cache}", flush=True)
            summary = output / (phase + ".summary.json")
            command = [str(k6), "run", "--quiet", "--summary-export", str(summary),
                       "--out", "json=" + str(output / (phase + ".events.jsonl")), str(harness)]
            started = now(); timer = time.monotonic()
            with (output / (phase + ".log")).open("w") as log:
                load = subprocess.Popen(command, cwd=ROOT, env=phase_env, stdout=log, stderr=subprocess.STDOUT)
                monitored["k6"] = load
                try:
                    result = load.wait(timeout=args.duration + 35)
                except BaseException:
                    load.terminate()
                    load.wait(timeout=10)
                    raise
                finally:
                    monitored.pop("k6", None)
            require(result == 0 and summary.exists(), "k6 failed: " + (output / (phase + ".log")).read_text()[-2000:])
            metrics = json.loads(summary.read_text())["metrics"]
            row = {"name": phase, "target_rps": rate, "duration_seconds": args.duration,
                "started_at": started, "finished_at": now(), "process_seconds": round(time.monotonic() - timer, 3),
                "summary": str(summary.relative_to(ROOT)), "metrics": metrics,
                "same_java_pid": app.pid, "same_model_pid": model.pid,
                "liveness_status": client.get(api + "/health", timeout=2).status_code,
                "readiness_status": client.get(api + "/ready", timeout=2).status_code}
            report["phases"].append(row)
            persist()
            print(f"END {phase} saved {summary.name}", flush=True)
        report["model_access_counts"] = {path: children.logs[model.pid].read_text(errors="replace").count(f'"POST {path} HTTP/')
                                         for path in ("/internal/prepare", "/internal/infer")}
        children.stop("java")
        query = "SELECT 'COUNTS=' || (SELECT COUNT(*) FROM prediction_log) || ',' || (SELECT COUNT(*) FROM idempotency_results) || ',' || (SELECT COUNT(*) FROM observed_prs) AS AUDIT;"
        audit_sql = f"jdbc:h2:file:{directory}/prmerge;IFEXISTS=TRUE;ACCESS_MODE_DATA=r;DB_CLOSE_ON_EXIT=FALSE"
        db = subprocess.check_output([java, "-cp", str(directory / "h2.jar"), "org.h2.tools.Shell", "-url", audit_sql,
             "-user", "sa", "-password", "", "-sql", query], text=True, timeout=20)
        (output / "database-audit.log").write_text(db)
        match = re.search(r"COUNTS=(\d+),(\d+),(\d+)", db)
        require(match is not None, "H2 audit output missing")
        report["database_counts"] = dict(zip(("prediction_log", "idempotency_results", "observed_prs"), map(int, match.groups())))
        expected = args.warmup + sum(p["metrics"].get("prediction_http_200", {}).get("count", 0)
                                    for p in report["phases"])
        report["database_expected_successes"] = expected
        require(len(set(report["database_counts"].values())) == 1, "committed history, keyed results and observations differ")
        extra = report["database_counts"]["prediction_log"] - expected
        uncertain = sum(p["metrics"].get("prediction_unexpected_errors", {}).get("count", 0) for p in report["phases"])
        report["committed_without_confirmed_200"] = extra
        require(0 <= extra <= uncertain, "committed counts cannot be reconciled with confirmed and ambiguous responses")
        report["database_matches_confirmed_http"] = extra == 0
        report["result"] = "PASS"
    except Exception as error:
        report.update(result="FAIL", error=str(error))
    finally:
        monitor_stop.set()
        if monitor:
            monitor.join(timeout=4)
        children.close()
        client.close()
        for p in directory.glob("*.log"):
            shutil.copy2(p, output / p.name)
        report["default_stack_state_unchanged"] = (baseline_state.read_bytes() if baseline_state.exists() else None) == original_state
        if not report["default_stack_state_unchanged"]:
            report.update(result="FAIL", error="default stack process records changed")
        report["finished_at"] = now()
        persist()
    print(json.dumps({"result": report["result"], "run_id": run_id, "error": report.get("error"),
                      "report": str((output / "report.json").relative_to(ROOT))}), flush=True)
    return 0 if report["result"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
