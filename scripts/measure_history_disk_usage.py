"""Measure isolated H2 file sizes for the experiment's A/B/C JSON records."""
import argparse
import csv
import json
from pathlib import Path
import subprocess
import tempfile
import uuid
import zipfile


def sql_string(path):
    return "'" + str(path).replace("'", "''") + "'"


def measure(driver, temp, name, lines, copies):
    db = temp / name
    source = temp / (name + ".csv")
    audit = temp / (name + "-audit.csv")
    with source.open("w", encoding="utf-8", newline="") as target:
        table = csv.writer(target)
        table.writerow(["ID", "BODY"])
        for cycle in range(copies):
            for index, line in enumerate(lines):
                row_number = cycle * len(lines) + index
                if cycle:
                    # Distinct, same-width IDs avoid repeating identical CLOBs.
                    record = json.loads(line)
                    record["request_id"] = str(uuid.uuid5(uuid.NAMESPACE_OID, str(row_number)))
                    line = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
                table.writerow([row_number, line])
    script = temp / (name + ".sql")
    script.write_text(
        "CREATE TABLE history (id INTEGER PRIMARY KEY, body CLOB NOT NULL);\n"
        f"INSERT INTO history SELECT id, body FROM CSVREAD({sql_string(source)});\n"
        f"CALL CSVWRITE({sql_string(audit)}, 'SELECT COUNT(*) AS N FROM history');\n"
        "SHUTDOWN COMPACT;\n",
        encoding="utf-8",
    )
    subprocess.run(["java", "-cp", str(driver), "org.h2.tools.RunScript",
                    "-url", "jdbc:h2:file:" + str(db), "-user", "sa",
                    "-script", str(script)], check=True)
    with audit.open(encoding="utf-8") as file:
        assert int(next(csv.DictReader(file))["N"]) == len(lines) * copies
    return db.with_suffix(".mv.db").stat().st_size


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_dir", type=Path, help="Contains A.jsonl, B.jsonl and C.jsonl")
    args = parser.parse_args()
    directory = args.run_dir.resolve()
    records = {}
    for scheme in "ABC":
        lines = (directory / (scheme + ".jsonl")).read_text(encoding="utf-8").splitlines()
        records[scheme] = lines
    ids = [[json.loads(line)["request_id"] for line in lines] for lines in records.values()]
    if not ids[0] or ids[0] != ids[1] or ids[0] != ids[2]:
        raise ValueError("A, B, C must contain the same requests in the same order")
    jars = (Path(__file__).resolve().parents[1] / "code/backend/build/libs").glob("*.jar")
    boot = next(jar for jar in jars if not jar.name.endswith("-plain.jar"))
    with tempfile.TemporaryDirectory(prefix="history-h2-") as workspace:
        temp = Path(workspace)
        with zipfile.ZipFile(boot) as archive:
            entry, = [p for p in archive.namelist()
                      if p.startswith("BOOT-INF/lib/h2-") and p.endswith(".jar")]
            driver = temp / Path(entry).name
            driver.write_bytes(archive.read(entry))
        sizes = {}
        for copies in (1, 1000):
            count = len(ids[0]) * copies
            sizes[count] = {scheme: measure(driver, temp, f"{scheme}-{count}", lines, copies)
                            for scheme, lines in records.items()}
        result = {
            "driver": driver.name,
            "method": "H2 MVStore file length after SHUTDOWN COMPACT. One CLOB per JSON and one integer PK. Same table for all schemes; separate databases.",
            "amplification": "First cycle is the original records. Later cycles copy the same records with new deterministic UUIDs. Not additional predictions or the production schema.",
            "bytes_by_record_count": sizes,
        }
    print(json.dumps(result, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
