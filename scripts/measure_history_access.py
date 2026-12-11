"""Time the two lossless history strategies on this host. Run via ./run_python.sh.

Input: a completed compare_history_storage.py result directory with C.jsonl + summary.json.
Output: raw paired timings and a per-run summary under code/backend/artifacts/history-access.
"""
import argparse
import csv
from datetime import datetime
import hashlib
import json
import math
import os
from pathlib import Path
import platform
import socket
import statistics
import subprocess
import tempfile
import time
import urllib.request
import uuid
import zipfile

ROOT = Path(__file__).resolve().parents[1]
API = ROOT / "code/api"
JAVA_SOURCE = Path(__file__).with_suffix(".java")
BOOT = ROOT / "code/backend/build/libs/pr-merge-backend-0.0.1-SNAPSHOT.jar"


def checksum(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def prepare_java(work):
    with zipfile.ZipFile(BOOT) as jar:
        deps = [name for name in jar.namelist() if name.startswith("BOOT-INF/lib/")
                and Path(name).name.startswith(("h2-", "jackson-annotations-", "jackson-core-3.", "jackson-databind-3."))]
        for entry in deps:
            (work / Path(entry).name).write_bytes(jar.read(entry))
    home = os.environ.get("JAVA_HOME")
    if not home and Path("/usr/libexec/java_home").is_file():
        home = subprocess.check_output(["/usr/libexec/java_home", "-v", "21"], text=True).strip()
    java = str(Path(home) / "bin/java") if home else "java"
    javac = str(Path(home) / "bin/javac") if home else "javac"
    cp = str(work) + os.pathsep + str(work / "*")
    subprocess.run([javac, "-cp", cp, "-d", str(work), JAVA_SOURCE], check=True)
    return java, cp, deps


def run_one(java, cp, directory, fixtures, outfile, repetition, warmup, measured):
    directory.mkdir()
    with socket.socket() as sock, tempfile.TemporaryFile() as model_log:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        port = sock.getsockname()[1]
        url = f"http://127.0.0.1:{port}"
        cmd = [ROOT / "run_python.sh", "-m", "uvicorn", "--app-dir", API, "model_server:app",
               "--fd", str(sock.fileno()), "--no-access-log", "--log-level", "warning"]
        env = {k:v for k,v in os.environ.items() if not k.startswith("MODEL_")}
        env["PR_API_MODEL_DIR"] = str(API)
        model = subprocess.Popen(cmd, stdout=model_log, stderr=subprocess.STDOUT, pass_fds=(sock.fileno(),), env=env)
        try:
            deadline = time.monotonic() + 35
            while time.monotonic() < deadline and model.poll() is None:
                try:
                    with urllib.request.urlopen(url + "/health", timeout=.25) as resp:
                        if resp.status == 200:
                            break
                except OSError:
                    time.sleep(.1)
            else:
                model_log.seek(0)
                raise RuntimeError("Model did not start: " + model_log.read().decode(errors="replace")[-1500:])
            subprocess.run([java, "-cp", cp, "HistoryAccessBenchmark", directory, fixtures, url,
                            str(12026 + repetition), outfile, str(warmup), str(measured)], check=True, timeout=300)
        finally:
            if model.poll() is None:
                model.terminate()
                try:
                    model.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    model.kill()
                    model.wait()


def analyze(path, expected):
    groups = {op: {"B": [], "C": []} for op in ("read", "write")}
    with path.open(newline="") as f:
        for row in csv.DictReader(f):
            bucket = groups[row["operation"]][row["scheme"]]
            assert int(row["pair"]) == len(bucket)
            bucket.append(int(row["elapsed_ns"]) / 1e6)
    result = {}
    for op, schemes in groups.items():
        result[op] = {}
        for scheme, values in schemes.items():
            assert len(values) == expected
            ordered = sorted(values)
            result[op][scheme] = {"n": len(values), "mean_ms": statistics.mean(values),
                                  "p50_ms": statistics.median(values),
                                  "p95_ms": ordered[math.ceil(.95*len(values))-1]}
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("record_dir", type=Path)
    parser.add_argument("--repetitions", type=int, default=5)
    parser.add_argument("--warmup", type=int, default=400)
    parser.add_argument("--measured", type=int, default=1000)
    a = parser.parse_args()
    if min(a.repetitions,a.warmup,a.measured) <= 0:
        parser.error("Counts must be positive")
    source = a.record_dir.resolve()
    fixtures = source / "C.jsonl"
    previous = json.loads((source / "summary.json").read_text())
    for path in (API/"model_r1.json", API/"model_meta.json", API/"pr_features.py", BOOT):
        if checksum(path) != previous["sha256"][path.name]:
            raise ValueError(f"Pinned input differs: {path.name}")
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
    output = ROOT / "code/backend/artifacts/history-access" / stamp
    output.mkdir(parents=True)
    with tempfile.TemporaryDirectory(prefix="history-access-") as temp:
        work = Path(temp)
        java, cp, deps = prepare_java(work)
        summary = {"source_run": source.name, "fixture_sha256": checksum(fixtures),
                   "benchmark_sources_sha256": {p.name:checksum(p) for p in (Path(__file__),JAVA_SOURCE)},
                   "host": platform.platform(), "java": subprocess.check_output([java, "--version"], text=True).splitlines()[0],
                   "libraries": [Path(dep).name for dep in deps], "warmup_per_method": a.warmup,
                   "measured_per_method": a.measured, "runs": []}
        print(output,flush=True)
        for k in range(1, a.repetitions+1):
            raw = output / f"run-{k}.csv"
            run_one(java, cp, work/f"run-{k}", fixtures, raw, k, a.warmup, a.measured)
            report = analyze(raw,a.measured)
            summary["runs"].append(report)
            (output / "summary.json").write_text(json.dumps(summary,indent=2)+"\n")
            print(k, json.dumps(report),flush=True)


if __name__ == "__main__":
    main()
