"""Isolated burst, request-budget, lost-response, SIGTERM and SIGKILL HTTP checks."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import signal
import socket
import threading
import time
import uuid
from zoneinfo import ZoneInfo

import httpx

from verify_failures import Children, FaultProxy, available_port, require
from predict_resilient import predict as retry_prediction
from model_parity import check_model_parity

ROOT = Path(__file__).resolve().parents[1]
REPORT = ROOT / "code/backend/artifacts/traffic_verification.json"


CONTRACT_CASES = {
    "baseline_and_durable_key_replay",
    "direct_python_spring_model_parity",
    "idempotency_key_payload_conflict",
    "concurrent_retries_share_one_committed_prediction",
    "lost_response_after_commit_and_SIGKILL_replays_without_model",
}


def main(contract_only=False):
    report_path = REPORT.with_name("api_contract_verification.json") if contract_only else REPORT
    directory = ROOT / ".runtime" / ("traffic-audit-" + uuid.uuid4().hex[:10])
    directory.mkdir(parents=True)
    children = Children(directory)
    report = {"result": "RUNNING", "started_at": datetime.now(ZoneInfo("Asia/Seoul")).isoformat(),
              "scope": "isolated native R1/Java/H2, loopback bursts and owned process termination; not production capacity",
              "runtime_directory": str(directory.relative_to(ROOT)), "cases": []}
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("SPRING_", "APP_", "SERVER_", "MODEL_", "CACHE_", "REDIS_"))
           and k not in {"DB_URL", "JAVA_TOOL_OPTIONS", "JDK_JAVA_OPTIONS", "_JAVA_OPTIONS", "PR_API_MODEL_DIR", "MAX_IN_FLIGHT", "MAX_REQUEST_BYTES", "REQUEST_BUDGET_MS"}}
    env["PR_API_MODEL_DIR"] = str(ROOT / "code/api")
    if not env.get("JAVA_HOME") and Path("/usr/libexec/java_home").exists():
        import subprocess
        env["JAVA_HOME"] = subprocess.check_output(["/usr/libexec/java_home", "-v", "21"], text=True).strip()
    java = str(Path(env["JAVA_HOME"]) / "bin/java") if env.get("JAVA_HOME") else "java"
    jar = ROOT / "code/backend/build/libs/pr-merge-backend-0.0.1-SNAPSHOT.jar"
    sample = json.loads((ROOT / "code/api/example_request.json").read_text())
    ports = [available_port(), available_port()]
    require(len(set(ports)) == 2, "ephemeral port collision; retry")
    java_port, model_port = ports
    api = f"http://127.0.0.1:{java_port}"
    client = httpx.Client(base_url=api, timeout=6, trust_env=False)
    proxy = None

    def case(name, action):
        if contract_only and name not in CONTRACT_CASES:
            return
        record = {"name": name, "result": "RUNNING"}; report["cases"].append(record)
        start = time.monotonic()
        try:
            record["evidence"] = action()
            record["result"] = "PASS"
            print("PASS " + name, flush=True)
        except Exception as ex:
            record.update(result="FAIL", error=str(ex)); raise
        finally:
            record["seconds"] = round(time.monotonic() - start, 3)

    def wait_ready(port, child):
        deadline = time.monotonic() + 35
        while time.monotonic() < deadline:
            require(child.poll() is None, "owned server exited during startup")
            try:
                r = httpx.get(f"http://127.0.0.1:{port}/health", timeout=.4, trust_env=False)
                text = children.logs[child.pid].read_text(errors="replace")
                owned = f"Tomcat started on port {port}" in text or f"Uvicorn running on http://127.0.0.1:{port}" in text
                if r.status_code == 200 and owned: return
            except httpx.HTTPError:
                pass
            time.sleep(.05)
        raise RuntimeError("owned server startup timeout")

    def start_java(budget=3000):
        children.stop("java")
        process = children.start("java", [java, "-jar", jar,
            "--server.address=127.0.0.1", f"--server.port={java_port}",
            f"--spring.datasource.url=jdbc:h2:file:{directory}/prmerge;DB_CLOSE_ON_EXIT=FALSE;LOCK_TIMEOUT=500;WRITE_DELAY=0",
            "--spring.datasource.username=sa", "--spring.datasource.password=",
            f"--app.model.base-url=http://127.0.0.1:{proxy.server.server_port}",
            "--app.model.request-timeout-ms=2000", "--app.cache.enabled=false",
            "--app.traffic.max-in-flight=2", f"--app.traffic.request-budget-ms={budget}",
            "--spring.lifecycle.timeout-per-shutdown-phase=5s"], env)
        wait_ready(java_port, process)
        return process

    def post(key, payload=sample, timeout=6):
        return client.post("/predict", json=payload, headers={"Idempotency-Key": key}, timeout=timeout)

    def success(response):
        require(response.status_code == 200, f"expected 200: {response.status_code} {response.text}")
        require(set(response.json()) == {"merge_probability", "model_version", "elapsed_ms"}, "public response changed")
        return response.headers["x-request-id"]

    def verify_replay(first, replay):
        require(success(replay) == success(first), "replay changed X-Request-ID")
        for field, value in first.json().items():
            actual = replay.json()[field]
            require(actual == value, f"replay changed {field}: {value!r} -> {actual!r}")
        require(replay.headers["x-cache"] == first.headers["x-cache"], "replay changed X-Cache")
        # X-Processing-Time-Ms measures the current HTTP request.

    def history():
        response = client.get("/predictions?limit=100")
        require(response.status_code == 200, "history unavailable")
        return {row["request_id"]: row for row in response.json()["items"]}

    def wait_infer(count):
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            with proxy.lock: actual = proxy.calls.get("/internal/infer", 0)
            if actual >= count: return
            time.sleep(.01)
        raise AssertionError("in-flight request did not reach model inference")

    try:
        require(jar.is_file(), "build bootJar before verification")
        model = children.start("model", [ROOT / "run_python.sh", "-m", "uvicorn", "--app-dir", ROOT / "code/api",
                                        "model_server:app", "--host", "127.0.0.1", "--port", str(model_port)], env)
        wait_ready(model_port, model)
        proxy = FaultProxy(f"http://127.0.0.1:{model_port}")
        start_java()
        report["ports"] = {"java": java_port, "model": model_port}

        def baseline():
            first = post("baseline"); request_id = success(first)
            require(first.json()["merge_probability"] == .9165, "R1 sample changed")
            require(client.get("/ready").status_code == 200, "dependencies not ready")
            second = post("baseline")
            require(success(second) == request_id, "idempotency did not replay ID")
            return {"status": 200, "probability": .9165, "request_id": request_id}
        case("baseline_and_durable_key_replay", baseline)

        if contract_only:
            def model_parity():
                cases = check_model_parity(client, f"http://127.0.0.1:{model_port}", api, sample)
                return {"inputs": len(cases), "matches": cases}
            case("direct_python_spring_model_parity", model_parity)

        def burst():
            proxy.set_mode("hold_infer")
            before = history()
            with ThreadPoolExecutor(max_workers=24) as pool:
                held = []
                for n in range(2):
                    payload = deepcopy(sample)
                    payload["repo"]["full_name"] = f"traffic/burst-{n}"
                    held.append(pool.submit(post, f"burst-held-{n}", payload))
                try:
                    wait_infer(2)
                    started = time.monotonic()
                    excess = list(pool.map(lambda n: post(f"burst-overflow-{n}"), range(20)))
                    require(all(r.status_code == 429 and r.headers.get("Retry-After") == "1" for r in excess),
                            "burst was queued or reached inference instead of being rejected")
                    require(time.monotonic() - started < 1.5, "overflow rejection was not prompt")
                    require(client.get("/health").status_code == 200, "liveness starved during burst")
                    with proxy.lock:
                        require(proxy.calls.get("/internal/infer") == 2, "overflow consumed model work")
                finally:
                    proxy.release.set()
                for future in held: success(future.result(timeout=5))
            proxy.set_mode("normal")
            require(len(history()) == len(before) + 2, "overflow requests were saved")
            success(post("burst-overflow-0"))
            return {"held_succeeded": 2, "rejected": 20, "overflow_status": 429, "recovered": 200}
        case("22_request_burst_bounded_to_two_active", burst)

        def oversized():
            before = history()
            data = b"x" * (1024 * 1024 + 1)
            for body in (data, iter((data[:400000], data[400000:]))):
                response = client.post("/predict", content=body, headers={"Content-Type": "application/json"})
                require(response.status_code == 413, f"oversized request: {response.status_code}")
            require(history() == before, "oversized payload was saved")
            success(post("after-oversized"))
            return {"content_length_status": 413, "chunked_status": 413, "recovered": 200}
        case("bounded_known_and_chunked_request_bodies", oversized)

        def incomplete_body():
            before = history()
            started = time.monotonic()
            with socket.create_connection(("127.0.0.1", java_port), timeout=4) as connection:
                connection.settimeout(4)
                connection.sendall(b"POST /predict HTTP/1.1\r\nHost: localhost\r\nContent-Type: application/json\r\nContent-Length: 100\r\nConnection: close\r\n\r\n{")
                response = bytearray()
                while part := connection.recv(8192):
                    response.extend(part)
            elapsed = time.monotonic() - started
            # Tomcat can commit/close the connection itself when its socket read times out,
            # before the filter can write our JSON envelope. Verify rejection, not its body.
            status = int(bytes(response).split(b"\r\n", 1)[0].split()[1])
            # Input timeout plus Tomcat's bounded discard/close can take two 2s reads.
            require(status >= 400 and elapsed < 5, "incomplete body held an admission slot too long or succeeded")
            require(history() == before, "incomplete request was recorded")
            success(post("after-incomplete-body"))
            return {"container_rejection_status": status, "http_ms": round(elapsed * 1000, 3), "recovered": 200}
        case("incomplete_body_read_timeout_releases_slot", incomplete_body)

        def conflict():
            original = post("conflict-original")
            success(original)
            before = history()
            proxy.set_mode("normal")
            changed = deepcopy(sample)
            changed["title"] += " changed"
            response = post("conflict-original", changed)
            require(response.status_code == 409 and response.json()["error"]["code"] == "idempotency_conflict",
                    "conflicting key was reused")
            verify_replay(original, post("conflict-original"))
            require(history() == before and not proxy.calls, "conflict/replay changed history or called the model")
            return {"status": 409, "original_replay_preserved": True, "additional_model_calls": 0}
        case("idempotency_key_payload_conflict", conflict)

        def lost_client_timeout():
            before = history(); proxy.set_mode("hold_infer")
            with ThreadPoolExecutor(max_workers=1) as pool:
                pending = pool.submit(post, "client-timeout", sample, .08)
                try:
                    wait_infer(1)
                    try: pending.result(timeout=2); raise AssertionError("client did not time out")
                    except httpx.ReadTimeout: pass
                finally: proxy.release.set()
            proxy.set_mode("normal")
            deadline = time.monotonic() + 3
            while len(history()) == len(before) and time.monotonic() < deadline: time.sleep(.03)
            retry = post("client-timeout"); request_id = success(retry)
            require(len(history()) == len(before) + 1 and request_id in history(), "lost response caused duplicate log")
            return {"client": "ReadTimeout", "retry_status": 200, "committed_logs": 1, "request_id": request_id}
        case("client_timeout_then_same_key_recovers_one_result", lost_client_timeout)

        def duplicate_burst():
            before = history(); proxy.set_mode("normal")
            def duplicate(_):
                with httpx.Client(base_url=api, timeout=6, trust_env=False) as c:
                    return success(retry_prediction(c, sample, "duplicate-burst", jitter=lambda: .2))
            with ThreadPoolExecutor(max_workers=6) as pool: ids = list(pool.map(duplicate, range(6)))
            require(len(set(ids)) == 1 and len(history()) == len(before) + 1, "concurrent duplicates were computed/stored twice")
            require(proxy.calls == {"/internal/prepare": 1, "/internal/infer": 1}, "duplicate requests repeated inference")
            return {"clients": 6, "distinct_request_ids": 1, "model_calls": dict(proxy.calls)}
        case("concurrent_retries_share_one_committed_prediction", duplicate_burst)

        def whole_budget():
            start_java(900); before = history(); proxy.set_mode("delay_both")
            started = time.monotonic(); response = post("total-budget")
            elapsed = time.monotonic() - started
            require(response.status_code == 504 and response.json()["error"]["code"] == "request_timeout", response.text)
            require(elapsed < 1.2, "separate prepare/infer waits exceeded the total budget")
            require(history() == before, "expired request committed")
            proxy.set_mode("normal"); success(post("total-budget"))
            start_java()
            return {"status": 504, "budget_ms": 900, "http_ms": round(elapsed * 1000, 3), "recovered": 200}
        case("prepare_plus_infer_share_one_deadline_and_rollback", whole_budget)

        def circuit(mode, path):
            before = history(); proxy.set_mode(mode)
            responses = [post(f"{mode}-{n}") for n in range(4)]
            require([r.status_code for r in responses] == [500, 500, 500, 503], "circuit did not reject repeated dependency failures")
            require(proxy.calls[path] == 3 and responses[-1].headers.get("Retry-After") == "1", "open circuit still sent model work")
            require(client.get("/ready").status_code == 503 and client.get("/health").status_code == 200, "readiness/liveness not distinguished")
            require(history() == before, "failed circuit requests were saved")
            proxy.set_mode("normal"); time.sleep(2.15); success(post(mode + "-recovered"))
            return {"statuses": [r.status_code for r in responses], "upstream_failure_calls": 3, "recovered": 200}
        case("prepare_dependency_circuit_and_recovery", lambda: circuit("internal_500", "/internal/prepare"))
        case("inference_dependency_circuit_and_recovery", lambda: circuit("infer_500", "/internal/infer"))

        def model_capacity(mode, path):
            before = history(); proxy.set_mode(mode)
            responses = [post(f"{mode}-{n}") for n in range(4)]
            require(all(r.status_code == 503 and r.json()["error"]["code"] == "model_busy"
                        and r.headers.get("Retry-After") == "1" for r in responses),
                    "healthy model capacity rejection lost its retryable 503 contract")
            require(proxy.calls[path] == 4 and client.get("/ready").status_code == 200,
                    "healthy overload incorrectly opened the dependency circuit")
            require(history() == before, "busy prediction was committed")
            proxy.set_mode("normal"); success(post(mode + "-recovered"))
            return {"statuses": [503] * 4, "circuit_opened": False, "recovered": 200}
        case("prepare_capacity_rejection_is_retryable_without_circuit_failure",
             lambda: model_capacity("prepare_busy", "/internal/prepare"))
        case("inference_capacity_rejection_is_retryable_without_circuit_failure",
             lambda: model_capacity("infer_busy", "/internal/infer"))

        def graceful_shutdown():
            proxy.set_mode("hold_infer")
            child = children.processes["java"]
            with ThreadPoolExecutor(max_workers=1) as pool:
                pending = pool.submit(post, "graceful-shutdown")
                try:
                    wait_infer(1); child.send_signal(signal.SIGTERM)
                    deadline = time.monotonic() + 2
                    while "Commencing graceful shutdown" not in children.logs[child.pid].read_text(errors="replace"):
                        require(child.poll() is None and time.monotonic() < deadline, "shutdown did not enter graceful drain")
                        time.sleep(.02)
                    try:
                        with httpx.Client(base_url=api, timeout=.5, trust_env=False) as c: rejected = c.post("/predict", json=sample)
                        require(rejected.status_code == 503, "draining server accepted new work")
                        rejection = "HTTP 503"
                    except httpx.TransportError: rejection = "connection refused/closed"
                finally: proxy.release.set()
                request_id = success(pending.result(timeout=5))
            exit_code = child.wait(timeout=6)
            require(exit_code in (0, 143, -signal.SIGTERM), "unexpected Java termination status: " + str(exit_code))
            require("Graceful shutdown complete" in children.logs[child.pid].read_text(errors="replace"),
                    "Java exited before graceful drain completed")
            proxy.set_mode("normal"); start_java()
            require(success(post("graceful-shutdown")) == request_id, "graceful result did not survive restart")
            return {"in_flight_status": 200, "new_work": rejection, "exit_code": exit_code,
                    "replay_after_restart": request_id}
        case("SIGTERM_drains_inflight_and_refuses_new_work", graceful_shutdown)

        def killed_before_commit():
            before = history(); payload = deepcopy(sample)
            payload["repo"]["full_name"] = "traffic/killed-before-commit"; payload["pr_number"] = 1
            payload.pop("repo_prior_prs", None)
            proxy.set_mode("hold_infer"); child = children.processes["java"]
            with ThreadPoolExecutor(max_workers=1) as pool:
                pending = pool.submit(post, "kill-before-commit", payload)
                try:
                    wait_infer(1); child.kill(); child.wait(timeout=3)
                    try: pending.result(timeout=2); raise AssertionError("dead server returned an HTTP success")
                    except httpx.TransportError: pass
                finally: proxy.release.set()
            proxy.set_mode("normal"); start_java()
            require(history() == before, "uncommitted crash request survived rollback")
            retry = post("kill-before-commit", payload); request_id = success(retry)
            require(history()[request_id]["repo_prior_prs"] == 0, "crashed request was counted as an observed PR")
            require(success(post("kill-before-commit", payload)) == request_id, "retry repeated the crash request")
            return {"interrupted_client": "transport error", "retry_status": 200, "prior": 0, "distinct_request_ids": 1}
        case("SIGKILL_before_commit_rolls_back_and_retry_is_safe", killed_before_commit)

        def committed_but_reply_lost():
            before = history(); captured = {}; child = children.processes["java"]
            class DropReply(BaseHTTPRequestHandler):
                def log_message(self, *_): pass
                def do_POST(self):
                    raw = self.rfile.read(int(self.headers["Content-Length"]))
                    with httpx.Client(timeout=5, trust_env=False) as c:
                        r = c.post(api + "/predict", content=raw, headers={"Content-Type": "application/json", "Idempotency-Key": "lost-commit-reply"})
                    success(r)
                    captured["response"] = r
                    child.kill(); child.wait(timeout=3)
                    self.close_connection = True
                    self.connection.shutdown(socket.SHUT_RDWR)
            front = ThreadingHTTPServer(("127.0.0.1", 0), DropReply)
            front.daemon_threads = True
            thread = threading.Thread(target=front.serve_forever, daemon=True); thread.start()
            try:
                try:
                    httpx.post(f"http://127.0.0.1:{front.server_port}/predict", json=sample, timeout=5, trust_env=False)
                    raise AssertionError("fixture did not lose the response")
                except httpx.TransportError: pass
            finally:
                front.shutdown(); front.server_close()
            require("response" in captured, "backend had not committed before reply loss")
            original = captured["response"]
            request_id = success(original)
            proxy.set_mode("internal_500"); start_java()
            replay = post("lost-commit-reply")
            verify_replay(original, replay)
            after = history()
            require(after.keys() - before.keys() == {request_id} and len(after) == len(before) + 1,
                    "lost reply changed the committed prediction history")
            saved = after[request_id]
            require(all(saved[field] == value for field, value in original.json().items()),
                    "saved prediction differs from the original HTTP response")
            require(saved["cache_status"] == original.headers["x-cache"] and not proxy.calls,
                    "lost reply changed cache status or called the model")
            proxy.set_mode("normal")
            return {"client": "reply lost", "killed_after_commit": True, "same_request_id": request_id,
                    "original_body": original.json(), "replay_body": replay.json(), "same_cache_status": True,
                    "additional_history_rows_on_replay": 0, "model_calls_on_replay": 0}
        case("lost_response_after_commit_and_SIGKILL_replays_without_model", committed_but_reply_lost)
        if contract_only:
            require({row["name"] for row in report["cases"]} == CONTRACT_CASES, "contract cases missing")
        report["result"] = "PASS"
    except Exception as ex:
        report.update(result="FAIL", error=str(ex))
    finally:
        if proxy is not None: proxy.release.set()
        children.close()
        if proxy is not None: proxy.close()
        client.close()
        report["finished_at"] = datetime.now(ZoneInfo("Asia/Seoul")).isoformat()
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2))
    print(json.dumps({"result": report["result"], "cases": len(report["cases"]), "error": report.get("error")}), flush=True)
    return 0 if report["result"] == "PASS" else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--contract-only", action="store_true", help="run the staged API contract checks")
    raise SystemExit(main(parser.parse_args().contract_only))
