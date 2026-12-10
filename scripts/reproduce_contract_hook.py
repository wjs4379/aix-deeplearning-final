"""Reproduce the original and revised HTTP replay checks on two fixed local revisions."""
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory


ROOT = Path(__file__).resolve().parents[1]
LEGACY = "535f9d6869fb05af22fdfa9f6c4ba42190bca2e9"
CONTRACT = "e38ff13f9c8e857703f2d7d15ee3f14d7421c35e"
JAVA_FILE = Path("code/backend/src/main/java/com/aix/prmerge/service/IdempotencyCoordinator.java")
ORIGINAL = 'rs.getDouble("merge_probability"), rs.getString("model_version")'
MUTATION = '0.0, rs.getString("model_version")'
EXPECTED_ERROR = "replay changed merge_probability: 0.9165 -> 0.0"


def command(directory, env, *args, check=True):
    result = subprocess.run(args, cwd=directory, env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True)
    if check and result.returncode:
        raise RuntimeError(f"{args[0]} exited {result.returncode}\n{result.stdout}")
    return result


def replace_once(source, old, new):
    if source.count(old) != 1:
        raise RuntimeError("The pinned Java fixture does not contain one matching expression.")
    return source.replace(old, new)


def suite_summary(output):
    for line in output.splitlines():
        if line.startswith('{"result":'):
            return json.loads(line)
    raise RuntimeError(f"The real HTTP suite did not report a result.\n{output}")


def reproduce(directory):
    repo = directory / "checkout"
    # A parent Git hook can export GIT_INDEX_FILE or GIT_DIR. Never use those in the copy.
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0",
               GIT_ALLOW_PROTOCOL="file", PYTHONDONTWRITEBYTECODE="1")
    if not env.get("JAVA_HOME") and Path("/usr/libexec/java_home").is_file():
        env["JAVA_HOME"] = command(directory, env, "/usr/libexec/java_home", "-v", "21").stdout.strip()
    command(directory, env, "git", "clone", "--quiet", "--no-checkout", "--no-local", ROOT.as_uri(), str(repo))

    def git(*args, check=True):
        return command(repo, env, "git", *args, check=check)

    git("config", "--local", "core.hooksPath", os.devnull)
    git("config", "--local", "commit.gpgSign", "false")
    git("config", "--local", "user.name", "Local contract exercise")
    git("config", "--local", "user.email", "contract@local.invalid")
    git("checkout", "--quiet", "--detach", LEGACY)
    (repo / ".venv").symlink_to(ROOT / ".venv", target_is_directory=True)
    java = repo / JAVA_FILE
    original = java.read_text()
    java.write_text(replace_once(original, ORIGINAL, MUTATION))

    print("1/3 Building the legacy revision and running its HTTP suite with the changed replay.", flush=True)
    command(repo, env, "./code/backend/gradlew", "--offline", "--quiet", "--no-daemon", "-p", "code/backend", "bootJar")
    legacy = command(repo, env, "./run_python.sh", "scripts/verify_traffic.py")
    legacy_result = suite_summary(legacy.stdout)
    if legacy_result != {"result": "PASS", "cases": 15, "error": None}:
        raise RuntimeError(f"Unexpected legacy result: {legacy.stdout}")
    print(legacy_result, flush=True)

    git("restore", "--", str(JAVA_FILE))
    git("checkout", "--quiet", "--detach", CONTRACT)
    git("config", "--local", "core.hooksPath", ".githooks")
    correct = java.read_text()
    java.write_text(replace_once(correct, ORIGINAL, MUTATION))
    git("add", "--", str(JAVA_FILE))
    java.write_text(correct)  # Only the index now contains the incorrect probability.
    print("2/3 Attempting a commit with the incorrect replay staged.", flush=True)
    broken_commit = git("commit", "-m", "Exercise incorrect replay", check=False)
    rejected = suite_summary(broken_commit.stdout)
    if (broken_commit.returncode == 0 or git("rev-parse", "HEAD").stdout.strip() != CONTRACT
            or rejected.get("result") != "FAIL" or rejected.get("error") != EXPECTED_ERROR):
        raise RuntimeError(f"The staged replay regression was not rejected as expected.\n{broken_commit.stdout}")
    print(rejected, flush=True)

    # Stage the original behavior with a comment, so Git really invokes the hook on a relevant edit.
    java.write_text(replace_once(correct, "                return existing.outcome();",
                                 "                // Preserve the first committed prediction on retry.\n"
                                 "                return existing.outcome();"))
    git("add", "--", str(JAVA_FILE))
    print("3/3 Attempting a commit with the original replay restored.", flush=True)
    fixed_commit = git("commit", "-m", "Exercise preserved replay")
    accepted = suite_summary(fixed_commit.stdout)
    if (accepted != {"result": "PASS", "cases": 5, "error": None}
            or git("rev-parse", "HEAD").stdout.strip() == CONTRACT):
        raise RuntimeError(f"The normal commit did not pass the five HTTP checks.\n{fixed_commit.stdout}")
    print(json.dumps({"legacy_revision": LEGACY, "contract_revision": CONTRACT,
                      "legacy_with_mutation": legacy_result, "hook_with_mutation": rejected,
                      "hook_with_original_behavior": accepted}, indent=2))


if __name__ == "__main__":
    if not (ROOT / ".venv/bin/python").is_file():
        raise SystemExit("Prepare the project .venv as described in code/backend/README.md.")
    with TemporaryDirectory(prefix="pr-replay-contract-") as temporary:
        reproduce(Path(temporary))
