"""Measure wall time of mixed sequential history writes and reads using the same Store as the microbenchmark.

./run_python.sh scripts/measure_history_access_mixed.py code/backend/artifacts/history-strategies/<run-id>
"""
import argparse
import csv
from datetime import datetime
import json
import os
from pathlib import Path
import socket
import statistics
import subprocess
import tempfile
import time
from urllib.request import urlopen
import uuid
from measure_history_access import API, BOOT, JAVA_SOURCE, ROOT, checksum, prepare_java


def run_mixed(java, cp, work, records, csv_output, number, warmup, rounds):
    work.mkdir()
    with socket.socket() as listener, tempfile.TemporaryFile() as log:
        listener.bind(("127.0.0.1",0))
        listener.listen()
        url = f"http://127.0.0.1:{listener.getsockname()[1]}"
        env = {k:v for k,v in os.environ.items() if not k.startswith("MODEL_")}
        env["PR_API_MODEL_DIR"] = str(API)
        model = subprocess.Popen([ROOT/"run_python.sh", "-m", "uvicorn", "--app-dir",API,"model_server:app",
                                  "--fd",str(listener.fileno()),"--no-access-log","--log-level","warning"],
                                 pass_fds=(listener.fileno(),),env=env,stdout=log,stderr=subprocess.STDOUT)
        try:
            limit = time.monotonic()+35
            while time.monotonic() < limit and model.poll() is None:
                try:
                    with urlopen(url+"/health",timeout=.25) as response:
                        if response.status == 200: break
                except OSError:
                    time.sleep(.1)
            else:
                log.seek(0)
                raise RuntimeError(log.read().decode(errors="replace")[-1500:])
            subprocess.run([java, "-cp", cp, "HistoryMixBenchmark",work,records,url,str(7970+number),
                            csv_output,str(warmup),str(rounds)],check=True,timeout=300)
        finally:
            model.terminate()
            try: model.wait(timeout=5)
            except subprocess.TimeoutExpired:
                model.kill()
                model.wait()


def summarize(path, rounds):
    groups = {r:{"B":[], "C":[]} for r in ("1","10","100")}
    with path.open() as f:
        for row in csv.DictReader(f):
            items = groups[row["reads_per_100_writes"]][row["scheme"]]
            assert int(row["round"]) == len(items)
            items.append(int(row["elapsed_ns"])/1e6)
    result = {}
    for r, schemes in groups.items():
        assert len(schemes["B"]) == len(schemes["C"]) == rounds
        result[r] = {s:{"mean_ms":statistics.mean(v),"p50_ms":statistics.median(v)} for s,v in schemes.items()}
        result[r]["C_faster_pairs"] = sum(c < b for b,c in zip(schemes["B"],schemes["C"]))
    return result


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("records",type=Path)
    a=p.parse_args()
    records=a.records.resolve()
    orig=json.loads((records/"summary.json").read_text())
    for file in (API/"model_r1.json",API/"model_meta.json",API/"pr_features.py",BOOT):
        if checksum(file)!=orig["sha256"][file.name]:
            raise ValueError(f"Version mismatch: {file}")
    out=ROOT/"code/backend/artifacts/history-mixed-access"/(datetime.now().strftime("%Y%m%d-%H%M%S")+"-"+uuid.uuid4().hex[:6])
    out.mkdir(parents=True)
    warmup=4
    rounds=12
    with tempfile.TemporaryDirectory(prefix="mixed-history-") as t:
        work=Path(t)
        java,cp,deps=prepare_java(work)
        javac=Path(java).with_name("javac")
        mixed_java=Path(__file__).with_suffix(".java")
        subprocess.run([str(javac),"-cp",cp,"-d",work,mixed_java],check=True)
        fixtures=records/"C.jsonl"
        summary={"fixtures_sha256":checksum(fixtures),"source":records.name,
                 "sources_sha256":{p.name:checksum(p) for p in (Path(__file__), mixed_java, JAVA_SOURCE,Path(__file__).with_name("measure_history_access.py"))},
                 "warmup_batches_per_rate_and_scheme":warmup,"batches_per_rate_and_scheme_per_run":rounds,
                 "new_jvm_python_and_h2_each_run":True,"results":[]}
        print(out,flush=True)
        for rep in range(1,6):
            raw=out/f"run-{rep}.csv"
            run_mixed(java,cp,work/f"run-{rep}",fixtures,raw,rep,warmup,rounds)
            summary["results"].append(summarize(raw,rounds))
            (out/"summary.json").write_text(json.dumps(summary,indent=2)+"\n")
            print(rep,json.dumps(summary["results"][-1]),flush=True)

if __name__=="__main__":
    main()
