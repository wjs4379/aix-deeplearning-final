"""Check the six-round public CSV, or derive it from two completed runs."""

import argparse
import csv
import json
import math
from collections import Counter, defaultdict
from pathlib import Path
from statistics import median

# Only the extra run compares B and C for equal100 and four100.
CASES = {"slowFirst": (2, "AB"), "eight100": (8, "AB"), "equal100": (4, "BC"), "four100": (4, "BC")}
BASE = "case mode run n ok failed calls tx_ms batch_ms".split()
DETAIL = "second_status prior_first prior_last p_first p_last changed_features".split()
FIELDS = BASE + DETAIL
PRIOR = "repo_prior_prs"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def records(path):
    with path.open(encoding="utf-8") as stream:
        return [json.loads(line) for line in stream]


def match_wire(main, bursts):
    # Warmups and integrity checks precede the recorded bursts. Bursts run
    # sequentially, but the PRs within each burst can finish in any order.
    ends = [e for e in records(main / "wire.jsonl") if e["op"] == "end"]
    pos = len(ends) - sum(b["calls"] for b in bursts)
    require(pos >= 0, "incomplete wire log")
    for b in bursts:
        traces = defaultdict(list)
        for e in ends[pos : pos + b["calls"]]:
            traces[e["n"]].append(e)
        pos += b["calls"]
        for r in b["requests"]:
            events = traces[r["n"]]
            require(len(events) == r["calls"], "wire call count mismatch")
            if r["status"] == 200:
                last = events[-1]
                require(
                    (last["features"][PRIOR], last["p"], last["model"])
                    == (r["prior"], r["p"], r["model"]),
                    "wire result mismatch",
                )
        yield b, traces


def slow_details(b, events):
    require(b["requests"][0]["status"] == 200 and events, "missing PR1 result")
    first, last = events[0], events[-1]
    before, after = first["features"], last["features"]
    require(len(before) == 17 and before.keys() == after.keys(), "expected 17 input fields")
    changed = {k for k in before if before[k] != after[k]}
    require(changed <= {PRIOR}, "another input changed")
    require(first["model"] == last["model"], "model changed")
    return dict(
        second_status=b["requests"][1]["status"],
        prior_first=before[PRIOR],
        prior_last=after[PRIOR],
        p_first=first["p"],
        p_last=last["p"],
        changed_features=len(changed),
    )


def public_rows(main, extra):
    bursts = records(main / "bursts.jsonl")
    for b, traces in match_wire(main, bursts):
        if b["case"] in ("slowFirst", "eight100"):
            yield project(b, traces)
    for b in records(extra / "bursts.jsonl"):
        if b["case"] in ("equal100", "four100"):
            yield project(b)


def project(b, traces=None):
    requests = b["requests"]
    require(b["delay"] == (1250 if b["case"] == "slowFirst" else 100), "unexpected delay")
    require([r["n"] for r in requests] == list(range(1, b["n"] + 1)), "invalid PR order")
    require(sum(r["status"] == 200 for r in requests) == b["ok"], "success count mismatch")
    require(sum(r["calls"] for r in requests) == b["calls"], "inference count mismatch")
    row = {k: b[k] for k in BASE if k != "failed"}
    row["failed"] = b["n"] - b["ok"]
    if b["case"] == "slowFirst":
        if requests[1]["status"] == 503:
            require(
                requests[1]["code"] == "storage_unavailable" and b["lockTimeout"] == 1,
                "503 without H2 lock timeout",
            )
        row.update(slow_details(b, traces[1]))
    return row


def check_slow(r, key):
    status = r["second_status"]
    changed = r["changed_features"]
    require(status in (200, 503) and r["ok"] == 1 + (status == 200), f"status mismatch {key}")
    require(
        r["prior_first"] == 0 and r["prior_last"] == changed and changed in (0, 1),
        f"invalid prior change {key}",
    )
    if changed:
        require(r["mode"] == "B" and status == 200 and r["calls"] == 3, f"invalid retry {key}")
    else:
        require(r["p_first"] == r["p_last"], f"probability changed without input change {key}")
    require(0 <= r["p_first"] <= 1 and 0 <= r["p_last"] <= 1, f"invalid probability {key}")


def validate(rows):
    expected = {(c, m, i) for c, (_, modes) in CASES.items() for m in modes for i in range(1, 7)}
    groups = defaultdict(list)
    for r in rows:
        require(None not in r and None not in r.values(), "wrong CSV column count")
        case, mode = r["case"], r["mode"]
        for k in FIELDS[2:]:
            if k in DETAIL and case != "slowFirst":
                require(r.get(k, "") == "", "unexpected slowFirst data")
                continue
            parse = float if k in ("tx_ms", "batch_ms", "p_first", "p_last") else int
            r[k] = parse(str(r[k]))
        key = case, mode, r["run"]
        require(key in expected, f"unexpected or duplicate burst {key}")
        expected.remove(key)
        n = CASES[case][0]
        require(r["n"] == n == r["ok"] + r["failed"] and 0 <= r["ok"] <= n, f"invalid counts {key}")
        limit = n if mode == "A" else 8 * n
        require(r["ok"] <= r["calls"] <= limit, f"invalid inference count {key}")
        require(all(0 < r[k] < math.inf for k in ("tx_ms", "batch_ms")), f"invalid time {key}")
        if case == "slowFirst":
            check_slow(r, key)
        groups[case, mode].append(r)
    require(not expected, f"missing {len(expected)} bursts")
    return groups


def report(groups):
    print("case mode ok failed calls_median tx_ms_median batch_ms_median")
    for case, (_, modes) in CASES.items():
        for mode in modes:
            rows = groups[case, mode]
            totals = [sum(r[k] for r in rows) for k in ("ok", "failed")]
            medians = [median(r[k] for r in rows) for k in ("calls", "tx_ms", "batch_ms")]
            print(case, mode, *totals, *(f"{x:.2f}" for x in medians))
            if case == "slowFirst":
                for values, n in Counter(tuple(r[k] for k in DETAIL) for r in rows).items():
                    status, a, z, p, q, changed = values
                    print(
                        f"  {n}x HTTP {status}, PR1 prior {a} -> {z}, p {p} -> {q}, changed {changed}/17"
                    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--export", type=Path, nargs=2, metavar=("MAIN_RESULT", "EXTRA_RESULT"))
    parser.add_argument("--csv", type=Path, help="input CSV, or new output file with --export")
    args = parser.parse_args()
    if args.export:
        if not args.csv:
            parser.error("--export requires --csv OUTPUT.csv")
        rows = list(public_rows(*args.export))
        validate(rows)
        with args.csv.open("x", newline="", encoding="utf-8") as stream:
            writer = csv.DictWriter(stream, FIELDS, lineterminator="\n")
            writer.writeheader()
            writer.writerows(sorted(rows, key=lambda r: (r["case"], r["mode"], r["run"])))
    path = args.csv or Path(__file__).with_name("bursts.csv")
    with path.open(newline="", encoding="utf-8") as stream:
        reader = csv.DictReader(stream)
        require(reader.fieldnames == FIELDS, "unexpected CSV header")
        report(validate(reader))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, csv.Error) as error:
        raise SystemExit(f"Verification failed: {error}")
