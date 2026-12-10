"""Check prediction parity between the Python model and Java HTTP APIs."""
from copy import deepcopy


def check_model_parity(client, model_url, api_url, sample):
    """Run the parity fixtures and return their probabilities and feature matches."""
    cases = []
    for agent in ("Claude_Code", "Copilot", "OpenAI_Codex", "Cursor", "Devin", "Google_Jules"):
        payload = deepcopy(sample)
        payload["agent"] = agent
        cases.append(("agent_" + agent, payload))
    nullable = {"agent": "Copilot", "title": None, "body": None,
                "files": [{"filename": None, "additions": None, "deletions": None}]}
    cases.append(("all_nullable_file_values", nullable))
    fallback = deepcopy(sample)
    fallback["files"] = fallback["commits"][0]["files"]
    fallback["commits"] = []
    cases.append(("empty_commits_files_fallback", fallback))
    multiple = deepcopy(sample)
    multiple["commits"].append(deepcopy(multiple["commits"][0]))
    cases.append(("multiple_commits_repeated_files", multiple))
    precedence = deepcopy(sample)
    precedence["files"] = [{"filename": "ignored.md", "additions": 999, "deletions": 999}]
    cases.append(("nonempty_commits_precedence", precedence))

    parity = []
    for name, payload in cases:
        # Sample cases supply their own prior. The nullable case has no repo or PR
        # identity, so Java also resolves its prior to zero regardless of history.
        effective_payload = {**payload, "repo_prior_prs": payload.get("repo_prior_prs", 0)}
        reference = client.post(f"{model_url}/predict", json=effective_payload)
        preparation = client.post(f"{model_url}/internal/prepare", json=effective_payload)
        actual = client.post(f"{api_url}/predict", json=payload)
        if reference.status_code != 200 or preparation.status_code != 200 or actual.status_code != 200:
            raise RuntimeError(f"{name} failed direct/prepare/Java HTTP")

        reference_body = reference.json()
        prepared = preparation.json()
        actual_body = actual.json()
        for field in ("merge_probability", "model_version"):
            if actual_body[field] != reference_body[field]:
                raise RuntimeError(f"{name} model parity failed for {field}")

        request_id = actual.headers["x-request-id"]
        stored = client.get(f"{api_url}/predictions/{request_id}")
        if stored.status_code != 200:
            raise RuntimeError(f"{name} persisted prediction unavailable")
        saved = stored.json()
        if saved["request_id"] != request_id or saved["request"] != payload:
            raise RuntimeError(f"{name} persisted request changed")
        if len(saved["features"]) != 17 or saved["features"] != prepared["features"]:
            raise RuntimeError(f"{name} persisted features changed")
        if saved["repo_prior_prs"] != effective_payload["repo_prior_prs"]:
            raise RuntimeError(f"{name} persisted prior changed")
        for field in ("merge_probability", "model_version", "elapsed_ms"):
            if saved[field] != actual_body[field]:
                raise RuntimeError(f"{name} persisted result changed for {field}")
        if saved["cache_status"] != actual.headers["x-cache"]:
            raise RuntimeError(f"{name} persisted cache status changed")

        parity.append({"name": name, "probability": actual_body["merge_probability"], "features_match": True})
    return parity
