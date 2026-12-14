"""A/B over loopback HTTP. Run from the disposable copy prepared by run.sh."""

import argparse
import itertools
import json
import os
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path

import httpx

if not __debug__:
    raise SystemExit("Run with Python assertions enabled.")

root = Path.cwd()
sys.path[:0] = [str(root / "scripts"), str(root / "code/api")]
from pr_features import build_features  # noqa: E402
from verify_failures import Children, available_port  # noqa: E402

parser = argparse.ArgumentParser()
parser.add_argument("out", type=Path)
parser.add_argument("--rounds", type=int, default=6)
parser.add_argument("--extra", action="store_true")
parser.add_argument("--checks-only", action="store_true")
args = parser.parse_args()
assert args.rounds > 0 and root.joinpath("code/api/example_request.json").exists()
out = args.out.resolve()
out.mkdir(exist_ok=False, parents=True)
wire = out / "wire.jsonl"
wire.touch()
sample = json.loads(Path("code/api/example_request.json").read_text())
sample.pop("repo_prior_prs")
urls = {}
seq = itertools.count()
timer = time.perf_counter


def ready(url, process):
    for _ in range(360):
        assert process.poll() is None, "child exited, check local logs"
        try:
            if http.get(url + "/health", timeout=0.7).is_success:
                return
        except httpx.RequestError:
            pass
        time.sleep(0.1)
    raise RuntimeError("not ready " + url)


def start(stack):
    global http, pool
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(
            (
                "APP_",
                "SERVER_",
                "SPRING_",
                "CACHE_",
                "MODEL_",
                "REDIS_",
                "PR_API_",
                "JAVA_TOOL",
                "_JAVA_",
                "JDK_JAVA",
            )
        )
        and k not in ("DB_URL", "REQUEST_BUDGET_MS", "MAX_IN_FLIGHT", "MAX_REQUEST_BYTES")
    }
    env.update(
        PR_API_MODEL_DIR=str(root / "code/api"), OMP_NUM_THREADS="1", OPENBLAS_NUM_THREADS="1"
    )
    http = stack.enter_context(
        httpx.Client(timeout=15, trust_env=False, limits=httpx.Limits(max_connections=24))
    )
    ch = Children(out)
    stack.callback(ch.close)
    pool = stack.enter_context(ThreadPoolExecutor(max_workers=8))
    port = available_port()
    py = f"http://127.0.0.1:{port}"
    proc = ch.start(
        "python",
        [root / "run_python.sh", Path(__file__).with_name("probe.py").resolve(), out, port],
        env,
    )
    ready(py, proc)
    jar = next((root / "code/backend/build/libs").glob("*SNAPSHOT.jar"))
    for mode in ["B", "C"] if args.extra else ["A", "B"]:
        port = available_port()
        urls[mode] = f"http://127.0.0.1:{port}"
        db = f"jdbc:h2:file:{out}/lab{mode};DB_CLOSE_ON_EXIT=FALSE;LOCK_TIMEOUT=1000;WRITE_DELAY=0"
        cmd = [
            "java",
            "-Xmx384m",
            "-Dlab.mode=" + mode,
            "-jar",
            jar,
            "--lab.enabled=true",
            "--server.address=127.0.0.1",
            f"--server.port={port}",
            f"--spring.datasource.url={db}",
            "--app.cache.enabled=false",
            f"--app.model.base-url={py}",
        ]
        proc = ch.start("spring" + mode, cmd, env)
        ready(urls[mode], proc)


def control(ms=0, delay=None, fail=None):
    t = out / "ctl.tmp"
    t.write_text(json.dumps(dict(ms=ms, delay=delay or {}, fail=fail)))
    t.replace(out / "ctl.json")


def events(pos):
    with wire.open() as fp:
        fp.seek(pos)
        return [json.loads(s) for s in fp if s.endswith("\n")]


def req(repo, n, **extra):
    # Independent per-PR marker in a real model input, identical on both arms.
    return {
        **sample,
        "pr_number": n,
        "repo": {**sample["repo"], "full_name": repo, "stars": 350 + n},
        **extra,
    }


def post(mode, body, barrier=None, key=None):
    if barrier:
        barrier.wait(timeout=8)
    start = timer()
    response = http.post(
        urls[mode] + "/predict", json=body, headers={"Idempotency-Key": key} if key else {}
    )
    stop = timer()
    content = response.json()
    if response.is_success:
        assert response.headers["x-cache"] == "BYPASS"
    return dict(
        n=body["pr_number"],
        status=response.status_code,
        code=content.get("error", {}).get("code", ""),
        id=response.headers.get("x-request-id"),
        p=content.get("merge_probability"),
        model=content.get("model_version"),
        ms=round((stop - start) * 1000, 3),
        start=start,
        end=stop,
    )


def history(mode, row, body, trace):
    assert row["status"] == 200, row
    h = http.get(urls[mode] + "/predictions/" + row["id"]).raise_for_status().json()
    prior = h["repo_prior_prs"]
    expected = build_features({**body, "repo_prior_prs": prior})
    sent = [t for t in trace if t["op"] == "end" and t["n"] == row["n"]]
    assert h["request"] == body and h["request_id"] == row["id"]
    assert len(expected) == 17 and h["features"] == expected == sent[-1]["features"], (h, sent)
    assert row["p"] == h["merge_probability"] == sent[-1]["p"]
    assert row["model"] == h["model_version"] == sent[-1]["model"]
    return prior


def pair(mode, a, b, delay):
    pos = wire.stat().st_size
    control(delay={str(a["pr_number"]): delay})
    f = pool.submit(post, mode, a)
    until = timer() + 3
    while not any(t["op"] == "start" for t in events(pos)):
        assert timer() < until and not f.done(), "first inference did not enter"
        time.sleep(0.002)
    second = post(mode, b)
    return [f.result(), second], events(pos)


def snap(mode):
    ans = http.get(urls[mode] + "/lab-sample").raise_for_status().json()
    assert ans["timeoutMs"] == 1000 and ans["mode"] == mode, ans
    return ans


def diff(old, new):
    return {k: new[k] - old[k] for k in old if k not in ("mode", "timeoutMs")}


def check_one(mode, body, expected, key=None):
    pos = wire.stat().st_size
    r = post(mode, body, key=key)
    assert history(mode, r, body, events(pos)) == expected
    return r


def checks(mode):
    control()
    check_one(mode, req("warm/up", 1), 0)
    a, b = req("lab/hold", 1), req("lab/hold", 2)
    rows, trace = pair(mode, a, b, 350)
    order = [history(mode, r, body, trace) for r, body in zip(rows, [a, b])]
    assert order == ([0, 1] if mode == "A" else [1, 0]), (
        "slow owner and fast follower",
        mode,
        order,
    )
    assert sum(t["op"] == "start" for t in trace) == (2 if mode == "A" else 3)
    control()
    repo = "Lab/Stamp"

    def stamp(d):
        return f"2026-01-{d:02d}T00:00:00Z"

    check_one(mode, req(repo, 1), 0)
    check_one(mode, req(repo, 2, created_at=stamp(3)), 0)
    check_one(mode, req(repo, 3, created_at=stamp(4)), 1)
    # A known PR with NULL created_at now gets an earlier time. Row count is unchanged.
    a, b = req(repo, 4, created_at=stamp(3)), req(repo.lower(), 1, created_at=stamp(1))
    rows, trace = pair(mode, a, b, 350)
    assert [history(mode, r, body, trace) for r, body in zip(rows, [a, b])] == (
        [0, 0] if mode == "A" else [1, 0]
    )
    control()
    check_one(mode, req(repo, 4, created_at=stamp(3)), 1)
    check_one(mode, req(repo, 4, repo_prior_prs=0), 0)
    check_one(mode, req(repo, 5), 4)
    control(fail=1)
    bad = post(mode, req("lab/fail", 1))
    assert bad["status"] >= 500, bad
    control()
    check_one(mode, req("lab/fail", 2), 0)
    # The keyed branch is deliberately identical to main, even in the B jar.
    pos = wire.stat().st_size
    body = req("lab/key", 1)
    barrier = threading.Barrier(2)
    control(ms=45)
    dup = [pool.submit(post, mode, body, barrier, "same") for _ in range(2)]
    duplicates = [x.result() for x in dup]
    assert duplicates[0]["id"] and duplicates[0]["id"] == duplicates[1]["id"]
    assert sum(t["op"] == "start" for t in events(pos)) == 1
    assert post(mode, req("lab/key", 2), key="same")["status"] == 409
    control()
    check_one(mode, req("lab/key", 2), 1)
    print(
        "PASS",
        mode,
        "stale input, timestamp enrichment, duplicate PR, explicit zero, failed prediction, keyed replay/conflict",
        flush=True,
    )


# (name, requests, fixed extra inference latency ms, shape)
SCENARIOS = [
    ("solo", 1, 0, "same"),
    ("same4", 4, 0, "same"),
    ("same8", 8, 0, "same"),
    ("four100", 4, 100, "same"),
    ("eight100", 8, 100, "same"),
    ("spread100", 8, 100, "spread"),
    ("explicit100", 4, 100, "explicit"),
    ("equal100", 4, 100, "equal"),
    ("slowFirst", 2, 0, "slow"),
    ("four400", 4, 400, "same"),
    ("two1200", 2, 1200, "same"),
    ("keyed100", 4, 100, "keyed"),
]


def batch(mode, scenario, run):
    name, n, ms, shape = scenario
    repo = "test/r" + str(next(seq))
    bodies = [req(repo + "/" + str(i) if shape == "spread" else repo, i) for i in range(1, n + 1)]
    if shape == "explicit":
        for r in bodies:
            r["repo_prior_prs"] = 0
    if shape == "equal":
        for r in bodies:
            r["created_at"] = "2026-01-01T00:00:00Z"
    before = snap(mode)
    keyed = shape == "keyed"
    if shape in ("older", "newer"):
        bodies[0]["created_at"] = "2026-01-04T00:00:00Z"
        bodies[1]["created_at"] = (
            "2026-01-03T00:00:00Z" if shape == "older" else "2026-01-05T00:00:00Z"
        )
    if shape in ("older", "newer", "slow"):
        rows, trace = pair(mode, *bodies, 1250 if shape == "slow" else ms)
    else:
        control(ms=ms)
        pos = wire.stat().st_size
        barrier = threading.Barrier(n)
        tasks = [
            pool.submit(
                post, mode, b, barrier, repo.replace("/", "-") + "-" + str(i) if keyed else None
            )
            for i, b in enumerate(bodies)
        ]
        rows = [f.result() for f in tasks]
        trace = events(pos)
    d = diff(before, snap(mode))
    good = []
    for row, b in zip(rows, bodies):
        if row["status"] == 200:
            row["prior"] = history(mode, row, b, trace)
            good.append(row)
    assert d["logs"] == d["obs"] == len(good), (mode, name, d, rows)
    assert len(set(r["id"] for r in good)) == len(good)
    expected = (
        [0] * len(good) if shape in ("spread", "explicit", "equal") else list(range(len(good)))
    )
    if shape == "slow" and rows[1]["status"] == 503:
        assert rows[1]["code"] == "storage_unavailable" and d["lockTimeout"] == 1, (rows, d)
    if shape == "older":
        assert [r["prior"] for r in rows] == [1, 0]
    if shape == "newer":
        expected = [0, 0]
        assert sum(e["op"] == "start" for e in trace) == (2 if mode == "C" else 3)
    assert sorted(r["prior"] for r in good) == expected, (mode, name, rows, d, expected)
    started = Counter(t["n"] for t in trace if t["op"] == "start")
    calls = sum(started.values())
    prepared = sum(t["op"] == "prepare" for t in trace)
    assert calls == prepared == d["inside"] + d["outside"], (name, d, prepared, calls)
    assert d["txs"] >= len(good) and d["txNs"] > 0, (mode, name, d)
    assert (d["outside"] if mode == "A" or keyed else d["inside"]) == 0, (mode, name, d)
    for row in rows:
        row["calls"] = started[row["n"]]
    start = min(r["start"] for r in rows)
    batch_ms = (max(r["end"] for r in rows) - start) * 1000
    skew = (max(r["start"] for r in rows) - start) * 1000
    for row in rows:
        row["offset_ms"] = round((row.pop("start") - start) * 1000, 3)
        del row["end"]
    summary = dict(
        mode=mode,
        case=name,
        run=run,
        n=n,
        delay=1250 if shape == "slow" else ms,
        ok=len(good),
        calls=calls,
        prepares=prepared,
        batch_ms=round(batch_ms, 3),
        spread_ms=round(skew, 3),
        tx_ms=round(d.pop("txNs") / 1e6, 3),
        **d,
        requests=rows,
    )
    return summary


def benchmark():
    for mode in urls:
        for i in range(4):
            batch(mode, ("warm", 4, 0, "spread"), -1)
        batch(mode, ("warm", 4, 20, "same"), -1)
    cases = (
        SCENARIOS
        if not args.extra
        else [
            ("older", 2, 200, "older"),
            ("newer", 2, 200, "newer"),
            ("equal100", 4, 100, "equal"),
            ("four100", 4, 100, "same"),
        ]
    )
    with (out / "bursts.jsonl").open("w") as log:
        for run in range(args.rounds):
            for idx, s in enumerate(cases):
                modes = "BC" if args.extra else "AB"
                if (run + idx) % 2:
                    modes = modes[::-1]
                for mode in modes:
                    v = batch(mode, s, run + 1)
                    print(
                        run + 1,
                        s[0],
                        mode,
                        v["ok"],
                        v["calls"],
                        v["lockTimeout"],
                        v["batch_ms"],
                        v["tx_ms"],
                        flush=True,
                    )
                    print(json.dumps(v, separators=(",", ":")), file=log, flush=True)


if __name__ == "__main__":
    with ExitStack() as stack:
        start(stack)
        for mode in urls:
            checks(mode)
        if not args.checks_only:
            benchmark()
