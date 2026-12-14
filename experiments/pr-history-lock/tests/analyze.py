"""Aggregate paired burst results without treating errors as successful latency."""

import collections
import csv
import json
import math
import statistics as st
import sys
from pathlib import Path


def analyze(path):
    data = collections.defaultdict(list)
    for line in path.read_text().splitlines():
        s = json.loads(line)
        data[s["case"], s["mode"]].append(s)
    results = []
    for (case, mode), groups in sorted(data.items()):
        rows = [r for g in groups for r in g["requests"]]
        times = sorted(r["ms"] for r in rows if r["status"] == 200)
        error = collections.Counter(
            str(r["status"]) + "/" + r["code"] for r in rows if r["status"] != 200
        )

        def sums(key):
            return sum(g[key] for g in groups)

        def med(key):
            return round(st.median(g[key] for g in groups), 2)

        assert sums("logs") == sums("obs") == sums("ok") == len(times)
        assert sums("inside") + sums("outside") == sums("calls") == sums("prepares")
        aggregate = dict(
            case=case,
            mode=mode,
            bursts=len(groups),
            requests=len(rows),
            ok=len(times),
            errors=" ".join(k + "=" + str(v) for k, v in error.items()),
            lock_timeouts=sums("lockTimeout"),
            infer=sums("calls"),
            retries=sums("conflicts"),
            infer_per_burst=med("calls"),
            tx_ms_per_burst=med("tx_ms"),
            batch_ms=med("batch_ms"),
            p50_ms=round(st.median(times), 2) if times else None,
            p95_ms=times[math.ceil(0.95 * len(times)) - 1] if times else None,
            txs=sums("txs"),
            in_transaction=sums("inside"),
            outside_transaction=sums("outside"),
        )
        results.append(aggregate)
        print(
            case,
            mode,
            f"{len(times)}/{len(rows)}",
            sums("calls"),
            med("batch_ms"),
            med("tx_ms"),
            aggregate["p95_ms"],
            aggregate["errors"],
        )
    with path.with_suffix(".csv").open("x", newline="", encoding="utf-8-sig") as target:
        writer = csv.DictWriter(target, fieldnames=results[0].keys())
        writer.writeheader()
        writer.writerows(results)


if __name__ == "__main__":
    for file in sys.argv[1:]:
        analyze(Path(file))
