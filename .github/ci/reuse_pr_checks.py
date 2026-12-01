"""Find a successful CI run for the same Git tree pair on a merged pull request."""

import json
import os
import re
import subprocess
from pathlib import Path

WORKFLOW = ".github/workflows/reusable-checks.yml"
VERDICTS = {"checks / uv", "checks / stack"}


def api(path):
    endpoint = f"repos/{os.environ['GITHUB_REPOSITORY']}/{path}"
    return json.loads(subprocess.check_output(["gh", "api", endpoint], timeout=15))


def commit(sha):
    if not re.fullmatch(r"[0-9a-f]{40}", sha) or sha == "0" * 40:
        raise ValueError("No exact Git commit to compare")
    return api(f"git/commits/{sha}")


def verified_run(repository, before, head):
    for pr in api(f"commits/{head}/pulls"):
        if (
            not pr["merged_at"]
            or pr["merge_commit_sha"] != head
            or pr["base"]["ref"] != "main"
            or pr["head"]["repo"]["full_name"] != repository
        ):
            continue
        pr_head = pr["head"]["sha"]
        runs = api(f"actions/workflows/ci.yml/runs?event=pull_request&status=success&head_sha={pr_head}")
        for run in runs["workflow_runs"]:
            if (
                run["head_repository"]["full_name"] != repository
                or run["head_sha"] != pr_head
                or run["event"] != "pull_request"
                or run["conclusion"] != "success"
            ):
                continue
            for workflow in run.get("referenced_workflows", []):
                checkout_sha = workflow["sha"]
                if (
                    workflow["ref"] != f"refs/pull/{pr['number']}/merge"
                    or workflow["path"] != f"{repository}/{WORKFLOW}@{checkout_sha}"
                ):
                    continue
                checkout = commit(checkout_sha)
                parents = checkout["parents"]
                # GitHub builds the checked merge from the PR comparison base
                # and the recorded PR head in that order.
                if len(parents) != 2 or parents[1]["sha"] != pr_head:
                    continue
                if checkout["tree"]["sha"] != commit(head)["tree"]["sha"]:
                    continue
                base = parents[0]["sha"]
                if base != before and commit(base)["tree"]["sha"] != commit(before)["tree"]["sha"]:
                    continue
                jobs = api(f"actions/runs/{run['id']}/attempts/{run['run_attempt']}/jobs?per_page=100")["jobs"]
                successful = {
                    job["name"]
                    for job in jobs
                    if job["conclusion"] == "success"
                    and job["labels"] == ["ubuntu-latest"]
                    and job["runner_group_name"] == "GitHub Actions"
                }
                if VERDICTS <= successful:
                    return run["id"]
    return None


def main():
    try:
        run = verified_run(os.environ["GITHUB_REPOSITORY"], os.environ["PUSH_BEFORE"], os.environ["GITHUB_SHA"])
    except (KeyError, TypeError, ValueError, subprocess.SubprocessError) as error:
        print(f"Could not verify a prior PR run ({type(error).__name__}). Running checks.")
        return
    if run is None:
        print("No equivalent successful PR run. Running checks.")
        return
    summary = Path(os.environ["GITHUB_STEP_SUMMARY"])
    with summary.open("a") as output:
        print(
            f"Reusing [PR checks]({os.environ['GITHUB_SERVER_URL']}/{os.environ['GITHUB_REPOSITORY']}"
            f"/actions/runs/{run}) for identical comparison trees.",
            file=output,
        )
    with Path(os.environ["GITHUB_OUTPUT"]).open("a") as output:
        print(f"run={run}", file=output)


if __name__ == "__main__":
    main()
