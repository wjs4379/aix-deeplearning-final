"""전체 테스트·실제 모델 통신·캐시 장애·파일 DB 보존을 한 명령으로 검증한다."""
import argparse
from collections import Counter
from datetime import datetime
import fcntl
import hashlib
from importlib.metadata import version
import json
import os
from pathlib import Path
import platform
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from zoneinfo import ZoneInfo

import httpx

import local_stack
from model_parity import check_model_parity

ROOT = Path(__file__).resolve().parents[1]
ARTIFACTS = ROOT / "code/backend/artifacts"
PYTHON = ROOT / "run_python.sh"


def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def totals(elements):
    return {name: sum(int(element.attrib.get(name, 0)) for element in elements)
            for name in ("tests", "failures", "errors", "skipped")}


def communicate_and_check_persistence():
    """새 기본 스택에서 CLI/내부 API/Java와 실제 모델 접근 로그를 대조한다."""
    sample = json.loads((ROOT / "code/api/example_request.json").read_text())
    old = json.loads((ARTIFACTS / "stack_verification.json").read_text())
    old_id = next(row["headers"]["x-request-id"] for row in old["records"] if row["status"] == 200)
    model_log = local_stack.STATE / "model.log"
    with httpx.Client(timeout=10) as client:
        for port in (8080, 8001):
            require(client.get(f"http://127.0.0.1:{port}/health").status_code == 200, "health failed")
        previous = client.get(f"http://127.0.0.1:8080/predictions/{old_id}")
        require(previous.status_code == 200 and len(previous.json()["features"]) == 17,
                "H2 history did not survive stack restart")
        prepared = client.post("http://127.0.0.1:8001/internal/prepare", json=sample)
        require(prepared.status_code == 200, "direct prepare failed")
        prepared = prepared.json()
        internal = client.post("http://127.0.0.1:8001/internal/infer", json={
            "model_version": prepared["model_version"], "features": prepared["features"]})
        direct = client.post("http://127.0.0.1:8001/predict", json=sample)
        require(internal.status_code == direct.status_code == 200, "direct model HTTP failed")
        require(internal.json()["merge_probability"] == direct.json()["merge_probability"] == .9165,
                "direct and split inference disagree")
        offset = model_log.stat().st_size
        requests = []
        for expected_cache in ("MISS", "HIT"):
            started = time.perf_counter()
            response = client.post("http://127.0.0.1:8080/predict", json=sample)
            elapsed = round((time.perf_counter() - started) * 1000, 3)
            require(response.status_code == 200, "Java prediction failed: " + response.text)
            require(set(response.json()) == {"merge_probability", "model_version", "elapsed_ms"}, "response fields changed")
            require(response.json()["merge_probability"] == .9165, "Java and model probability disagree")
            require(response.headers.get("x-cache") == expected_cache, "cache transition differs")
            request_id = response.headers["x-request-id"]
            saved = client.get(f"http://127.0.0.1:8080/predictions/{request_id}").json()
            require(saved["request"] == sample, "request JSON changed")
            require(saved["features"] == prepared["features"], "Java saved different features from Python")
            requests.append({"status": response.status_code, "body": response.json(), "http_ms": elapsed,
                             "cache": expected_cache, "request_id": request_id,
                             "feature_count": len(saved["features"]), "cache_key": saved["cache_key"]})
        deadline = time.monotonic() + 2
        while True:
            with model_log.open("rb") as stream:
                stream.seek(offset)
                trace = stream.read().decode("utf-8", errors="replace")
            prepare_calls = trace.count('"POST /internal/prepare HTTP/')
            infer_calls = trace.count('"POST /internal/infer HTTP/')
            if prepare_calls >= 2 and infer_calls >= 1 or time.monotonic() >= deadline:
                break
            time.sleep(.02)
        require((prepare_calls, infer_calls) == (2, 1), "real model call trace did not show prepare twice/infer once")
        (ARTIFACTS / "communication_trace.log").write_text(trace)
        invalid = dict(sample)
        invalid["repo"] = {**sample["repo"], "language": "\ud800"}
        invalid_response = client.post("http://127.0.0.1:8080/predict",
                                       content=json.dumps(invalid, ensure_ascii=True).encode("ascii"),
                                       headers={"Content-Type": "application/json"})
        require(invalid_response.status_code == 400, "invalid Unicode was not rejected at Java boundary")
        # 정상 UTF-8은 모델 전달과 DB 보관 후에도 동일해야 한다.
        unicode_sample = json.loads(json.dumps(sample))
        unicode_sample["body"] += " 한글 😀"
        unicode_sample["추가 필드"] = {"표시": "😀"}
        unicode_response = client.post("http://127.0.0.1:8080/predict", json=unicode_sample)
        require(unicode_response.status_code == 200, "valid Unicode failed")
        saved_unicode = client.get("http://127.0.0.1:8080/predictions/" + unicode_response.headers["x-request-id"]).json()
        require(saved_unicode["request"] == unicode_sample, "valid Unicode changed in storage")
        parity = check_model_parity(client, "http://127.0.0.1:8001", "http://127.0.0.1:8080", sample)
        return {"persisted_request_after_restart": old_id, "direct_model_response": direct.json(),
                "split_model_response": internal.json(), "requests": requests,
                "real_model_calls": {"prepare": prepare_calls, "infer": infer_calls},
                "invalid_unicode_status": invalid_response.status_code, "valid_unicode_preserved": True,
                "direct_python_java_parity_cases": parity}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--skip-tests", action="store_true", help="현재 JAR와 기존 테스트 결과로 통합 동작만 재확인")
    args = parser.parse_args()
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    local_stack.STATE.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    if not env.get("JAVA_HOME") and Path("/usr/libexec/java_home").exists():
        env["JAVA_HOME"] = subprocess.check_output(["/usr/libexec/java_home", "-v", "21"], text=True).strip()
    report = {"started_at": datetime.now(ZoneInfo("Asia/Seoul")).isoformat(),
              "result": "RUNNING", "tests_reexecuted": not args.skip_tests, "steps": []}
    touched = restored = False

    def run(label, command, cwd=ROOT, timeout=300):
        logfile = ARTIFACTS / (label + ".log")
        started = time.monotonic()
        print("Checking " + label, flush=True)
        with logfile.open("w") as stream:
            result = subprocess.run([str(item) for item in command], cwd=cwd, env=env,
                                    stdout=stream, stderr=subprocess.STDOUT, timeout=timeout)
        report["steps"].append({"name": label, "exit_code": result.returncode,
                                "seconds": round(time.monotonic() - started, 3), "log": str(logfile.relative_to(ROOT))})
        if result.returncode:
            raise RuntimeError(label + " failed: " + logfile.read_text(errors="replace")[-3000:])
        return logfile

    with (local_stack.STATE / "verification.lock").open("a") as verification_lock:
        try:
            fcntl.flock(verification_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            parser.error("another full project verification is running")
        try:
            require(sys.version_info >= (3, 11), "Python 3.11+ is required")
            require((ROOT / ".runtime/redis/bin/redis-server").exists(), "Run ./run_python.sh scripts/install_redis.py first")
            if not args.skip_tests:
                run("java_tests", [ROOT / "code/backend/gradlew", "--no-daemon", "clean", "test", "bootJar"], ROOT / "code/backend")
                run("python_tests", [PYTHON, "-m", "pytest", "-q", "--junitxml=" + str(ARTIFACTS / "python-tests.xml")])
            run("pip_check", [PYTHON, "-m", "pip", "check"])
            cli_log = run("predict_cli", [PYTHON, "code/api/predict.py", "code/api/example_request.json"])
            cli = json.loads(cli_log.read_text())
            require(cli["merge_probability"] == .9165, "original CLI sample changed")
            run("fault_injection", [PYTHON, "scripts/verify_failures.py"])
            report["fault_injection"] = json.loads((ARTIFACTS / "failure_verification.json").read_text())
            require(report["fault_injection"]["result"] == "PASS", "isolated fault injection failed")
            for label, script, filename in (
                    ("traffic_and_shutdown", "verify_traffic.py", "traffic_verification.json"),
                    ("supervisor_recovery", "verify_supervisor.py", "supervisor_verification.json")):
                run(label, [PYTHON, "scripts/" + script])
                report[label] = json.loads((ARTIFACTS / filename).read_text())
                require(report[label]["result"] == "PASS", label + " failed")
            touched = True
            run("start_ttl2", [ROOT / "run_stack.sh", "--skip-build", "--ttl", "2"])
            run("cache_and_failures", [PYTHON, "scripts/verify_stack.py", "--ttl-test", "--failure-checks"])
            run("start_no_cache", [ROOT / "run_stack.sh", "--skip-build", "--no-cache"])
            run("without_cache", [PYTHON, "scripts/verify_stack.py", "--cache", "disabled",
                                   "--report", "code/backend/artifacts/stack_no_cache.json"])
            run("start_default", [ROOT / "run_stack.sh", "--skip-build"])
            restored = True
            with (local_stack.STATE / "control.lock").open("a") as control:
                fcntl.flock(control, fcntl.LOCK_EX | fcntl.LOCK_NB)
                report["communication"] = communicate_and_check_persistence()
            java_suites = [ET.parse(path).getroot() for path in (ROOT / "code/backend/build/test-results/test").glob("TEST-*.xml")]
            python_tree = ET.parse(ARTIFACTS / "python-tests.xml").getroot()
            report["java_tests"] = totals(java_suites)
            report["python_tests"] = totals(python_tree.findall("testsuite"))
            report["python_test_groups"] = dict(Counter(case.attrib.get("classname") for case in python_tree.iter("testcase")))
            require(java_suites and report["java_tests"]["failures"] == report["java_tests"]["errors"] == 0, "Java test results failed/missing")
            require(report["python_tests"]["tests"] > 0 and report["python_tests"]["failures"] == report["python_tests"]["errors"] == 0, "Python test results failed/missing")
            originals = ["code/api/" + name for name in ("predict.py", "pr_features.py", "model_r1.json", "model_meta.json")]
            report["shared_model_files_unchanged"] = {path: (ROOT / path).read_bytes() == subprocess.check_output(["git", "show", "origin/main:" + path], cwd=ROOT) for path in originals}
            require(all(report["shared_model_files_unchanged"].values()), "shared model source changed")
            runtime_files = [ROOT / path for path in originals] + [ROOT / "code/api/model_server.py", ROOT / "code/api/request_schema.py",
                ROOT / "code/backend/build/libs/pr-merge-backend-0.0.1-SNAPSHOT.jar"]
            runtime_files += list((ROOT / "code/backend/src/main").rglob("*.java")) + list((ROOT / "code/backend/src/main/resources").glob("*"))
            runtime_files += list((ROOT / "code/backend/src/test").rglob("*.java"))
            runtime_files += list((ROOT / "code/api").glob("*.py")) + list((ROOT / "tests").glob("*.py"))
            runtime_files += list((ROOT / "scripts").glob("*.py")) + list(ROOT.glob("*.sh"))
            runtime_files += [ROOT / "code/backend/build.gradle", ROOT / "code/backend/settings.gradle",
                              ROOT / "code/backend/gradlew", ROOT / "code/backend/gradlew.bat", ROOT / "pytest.ini"]
            runtime_files += list((ROOT / "code/backend/gradle/wrapper").glob("*"))
            runtime_files += list((ROOT / "code/api").glob("requirements*.txt"))
            runtime_files += list((ROOT / "code/backend/src/test/resources").rglob("*"))
            report["sha256"] = {str(path.relative_to(ROOT)): sha256(path) for path in runtime_files if path.is_file()}
            report["environment"] = {"platform": platform.platform(), "python": sys.version,
                                     "packages": {name: version(name) for name in ("xgboost", "pandas", "numpy", "scikit-learn", "fastapi", "uvicorn", "httpx", "pytest")},
                                     "git_head": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()}
            report["integration"] = {name: json.loads((ARTIFACTS / filename).read_text())["benchmark"] for name, filename in
                                     (("cached", "stack_verification.json"), ("no_cache", "stack_no_cache.json"))}
            report["result"] = "PASS"
        except Exception as exc:
            report["result"] = "FAIL"
            report["error"] = str(exc)
        finally:
            if touched and not restored:
                try:
                    run("restore_default_after_failure", [ROOT / "run_stack.sh", "--skip-build"])
                except Exception as exc:
                    report["restore_error"] = str(exc)
            report["finished_at"] = datetime.now(ZoneInfo("Asia/Seoul")).isoformat()
            target = ARTIFACTS / "project_verification.json"
            target.write_text(json.dumps(report, ensure_ascii=False, indent=2))
    print(json.dumps({"result": report["result"], "report": str(target), "error": report.get("error"),
                      "java_tests": report.get("java_tests"), "python_tests": report.get("python_tests")}, ensure_ascii=False), flush=True)
    return 0 if report["result"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
