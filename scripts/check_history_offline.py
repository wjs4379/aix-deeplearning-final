"""Check both history designs after a cold Spring restart with no model service."""
from contextlib import ExitStack
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile

import httpx
from compare_history_storage import API, JAR, ROOT, wait_for_health
from verify_failures import Children, available_port


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_dir", type=Path, help="One completed compare_history_storage run")
    directory = parser.parse_args().run_dir.resolve()
    summary = json.loads((directory / "summary.json").read_text())
    archive = ROOT / ".runtime" / ("history-storage-" + summary["run_id"]) / "experiment.mv.db"
    source = API / "pr_features.py"
    for artifact in (source, JAR):
        if hashlib.sha256(artifact.read_bytes()).hexdigest() != summary["sha256"][artifact.name]:
            raise ValueError(f"{artifact} does not match the archived run")
    oracle = {r["request_id"]: r["spring_to_infer"]["features"] for r in
              map(json.loads, (directory / "audit.jsonl").read_text().splitlines())}
    records_b = list(map(json.loads, (directory / "B.jsonl").read_text().splitlines()))
    with ExitStack() as cleanup:
        work = Path(cleanup.enter_context(tempfile.TemporaryDirectory(prefix="history-no-model-")))
        shutil.copyfile(archive, work / "copy.mv.db")
        # Reserve a port without starting a listening process on it.
        reserved = cleanup.enter_context(socket.socket(socket.AF_INET, socket.SOCK_STREAM))
        reserved.bind(("127.0.0.1", 0))
        model_url = f"http://127.0.0.1:{reserved.getsockname()[1]}"
        port = available_port()
        base_url = f"http://127.0.0.1:{port}"
        children = Children(work)
        cleanup.callback(children.close)
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("APP_", "SPRING_", "SERVER_", "MODEL_", "CACHE_", "REDIS_"))
               and k not in {"JAVA_TOOL_OPTIONS", "_JAVA_OPTIONS", "JDK_JAVA_OPTIONS"}}
        java = shutil.which("java")
        if not java and Path("/usr/libexec/java_home").exists():
            java = str(Path(subprocess.check_output(["/usr/libexec/java_home", "-v", "21"],
                                                    text=True).strip()) / "bin/java")
        process = children.start("spring", [java, "-jar", JAR, "--server.address=127.0.0.1",
            f"--server.port={port}", f"--spring.datasource.url=jdbc:h2:file:{work}/copy",
            "--spring.datasource.username=sa", "--spring.datasource.password=",
            f"--app.model.base-url={model_url}", "--app.cache.enabled=false"], env)
        client = cleanup.enter_context(httpx.Client(timeout=5, trust_env=False))
        wait_for_health(client, base_url, process, children, f"Tomcat started on port {port}")
        try:
            client.get(model_url + "/health", timeout=1)
        except (httpx.ConnectError, httpx.ConnectTimeout):
            pass
        else:
            raise RuntimeError("Expected the isolated model endpoint to be unavailable")
        count_c = 0
        for request_id, expected in oracle.items():
            saved = client.get(base_url + "/predictions/" + request_id).raise_for_status().json()
            if saved["request_id"] != request_id or len(expected) != 17 or saved["features"] != expected:
                raise AssertionError("The stored model input differs from the wire capture")
            count_c += 1
    # Control for design B: keep the original standalone preprocessor available.
    spec = importlib.util.spec_from_file_location("archived_r1_features", source)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    count_b = 0
    for record in records_b:
        request = {**record["request"], "repo_prior_prs": record["repo_prior_prs"]}
        if module.build_features(request) != oracle[record["request_id"]]:
            raise AssertionError("Offline reconstruction differs from the wire capture")
        count_b += 1
    if count_c != len(records_b) or count_b != len(oracle) or not count_b:
        raise AssertionError("Unpaired input records")
    print(json.dumps({"run_id": summary["run_id"], "model_service": "unavailable",
                      "C_exact_via_real_history_api": count_c,
                      "B_exact_via_pinned_preprocessor_offline": count_b,
                      "fields_checked_per_record": 17}, indent=2))


if __name__ == "__main__":
    main()
