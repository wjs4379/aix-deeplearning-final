"""Run the project's actual R1 HTTP service with a controlled delay inside infer.
Files in the temporary run directory carry test controls. There is no public control API.
"""

import json
import sys
import threading
import time
from pathlib import Path

import uvicorn

sys.path.insert(0, str(Path.cwd() / "code/api"))
import model_server as m  # noqa: E402

work, port = Path(sys.argv[1]), int(sys.argv[2])
guard = threading.Lock()
before = m.ModelService.infer
orig_prepare = m.ModelService.prepare


def record(data):
    with guard, (work / "wire.jsonl").open("a") as out:
        out.write(json.dumps(data, separators=(",", ":")) + "\n")


def prepare(self, raw):
    ans = orig_prepare(self, raw)
    record(dict(op="prepare", prior=raw.get("repo_prior_prs")))
    return ans


def infer(self, model_version, features):
    ctl = json.loads((work / "ctl.json").read_text())
    number = features["stars"] - 350
    record(dict(op="start", n=number, features=features))
    time.sleep(ctl["delay"].get(str(number), ctl["ms"]) / 1000)
    if number == ctl.get("fail"):
        raise RuntimeError("lab-only inference failure")
    ans = before(self, model_version, features)
    record(
        dict(
            op="end",
            n=number,
            features=features,
            p=ans["merge_probability"],
            model=ans["model_version"],
        )
    )
    return ans


m.ModelService.prepare = prepare
m.ModelService.infer = infer
uvicorn.run(m.app, host="127.0.0.1", port=port, access_log=False, log_level="warning")
