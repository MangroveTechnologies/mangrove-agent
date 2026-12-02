"""Publish an exact, tested dev-to-main merge; never execute candidate code."""
from __future__ import annotations

import argparse
import base64
import json
import os
import re
import subprocess
import tomllib
from pathlib import Path

REPOSITORY = "MangroveTechnologies/mangrove-agent"
VERSION = re.compile(r"(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)\Z")
SHA = re.compile(r"[0-9a-f]{40}\Z")
MANIFESTS = (".claude-plugin/plugin.json", ".codex-plugin/plugin.json",
             ".cursor-plugin/plugin.json", "gemini-extension.json")


def api(path, payload=None, missing=False):
    command = ["gh", "api", "--method", "GET" if payload is None else "POST",
               f"repos/{REPOSITORY}/{path}"]
    if payload is not None:
        command.extend(["--input", "-"])
    result = subprocess.run(command, input=None if payload is None else json.dumps(payload),
                            capture_output=True, text=True, timeout=60)
    data = json.loads(result.stdout or "null")
    if result.returncode:
        if missing and isinstance(data, dict) and str(data.get("status")) == "404":
            return None
        raise RuntimeError(f"GitHub request failed for {path}; inspect remote state before retrying.")
    return data


def content(path, source):
    data = api(f"contents/{path}?ref={source}")
    if data.get("encoding") != "base64":
        raise ValueError(f"Unsupported contents response: {path}")
    return base64.b64decode(data["content"]).decode()


def require_main(source):
    if not SHA.fullmatch(source):
        raise ValueError("A full source commit is required.")
    if api("git/ref/heads/main")["object"]["sha"] != source:
        raise ValueError("Source is no longer main's head; wait for current main CI.")


def tag_commit(tag):
    reference = api(f"git/ref/tags/{tag}", missing=True)
    if reference is None:
        return None
    obj = reference["object"]
    for _ in range(5):
        if obj["type"] == "commit":
            return obj["sha"]
        if obj["type"] != "tag":
            break
        obj = api(f"git/tags/{obj['sha']}")["object"]
    raise ValueError("Release tag does not resolve to a commit.")


def read_version(read):
    version = tomllib.loads(read("server/pyproject.toml"))["project"]["version"]
    if not VERSION.fullmatch(version):
        raise ValueError("Release version must be a stable major.minor.patch.")
    for path in MANIFESTS:
        if json.loads(read(path))["version"] != version:
            raise ValueError(f"Version differs from server/pyproject.toml: {path}")
    runtime = read("server/src/__init__.py")
    if not re.search(rf'^__version__\s*=\s*[\'"]{re.escape(version)}[\'"]\s*$', runtime, re.MULTILINE):
        raise ValueError("Runtime version differs from package version.")
    notes = read(f"release-notes/{version}.md").strip()
    if not notes:
        raise ValueError("Release notes are required.")
    return version, notes


def require_newer_version(version):
    latest = api("releases/latest", missing=True)
    if latest and latest["tag_name"] != "v" + version:
        previous = VERSION.fullmatch(latest["tag_name"].removeprefix("v"))
        if not previous or tuple(map(int, version.split("."))) <= tuple(map(int, previous.groups())):
            raise ValueError("New release version must be greater than the latest stable release.")


def check_candidate(root):
    version, _ = read_version(lambda path: (root / path).read_text())
    if tag_commit("v" + version) is not None or api(f"releases/tags/v{version}", missing=True):
        raise ValueError("Release version is already published; bump the version in dev.")
    require_newer_version(version)
    return {"status": "candidate-version-valid", "version": version}


def prepare(source, run_id):
    require_main(source)
    run = api(f"actions/runs/{int(run_id)}")
    if (run.get("head_sha") != source or run.get("event") != "push"
            or run.get("head_branch") != "main" or run.get("conclusion") != "success"
            or run.get("status") != "completed" or run.get("path") != ".github/workflows/ci.yml"
            or run.get("head_repository", {}).get("full_name") != REPOSITORY):
        raise ValueError("Release requires successful upstream main push CI for the exact source.")
    jobs = api(f"actions/runs/{int(run_id)}/jobs?filter=latest&per_page=100")
    if jobs["total_count"] > 100:
        raise ValueError("Unexpected CI job count.")
    for name in ("lint-and-test", "custody-security"):
        matching = [job for job in jobs["jobs"] if job["name"] == name]
        if len(matching) != 1 or matching[0]["conclusion"] != "success":
            raise ValueError(f"Required CI job did not pass: {name}")
    commit = api(f"commits/{source}")
    pulls = api(f"commits/{source}/pulls?per_page=100")
    candidates = [pr for pr in pulls if pr.get("merged_at") and pr.get("merge_commit_sha") == source
                  and pr["base"]["ref"] == "main" and pr["head"]["ref"] == "dev"
                  and pr["base"]["repo"]["full_name"] == REPOSITORY
                  and pr["head"].get("repo", {}).get("full_name") == REPOSITORY]
    if len(candidates) != 1:
        raise ValueError("Source must be the merge of one reviewed upstream dev-to-main PR.")
    pr = candidates[0]
    parents = commit["parents"]
    if len(parents) != 2 or parents[1]["sha"] != pr["head"]["sha"]:
        raise ValueError("Release promotion must retain dev history with a merge commit.")
    version, notes = read_version(lambda path: content(path, source))
    tag = "v" + version
    existing_tag = tag_commit(tag)
    if existing_tag is not None and existing_tag != source:
        raise ValueError("Version tag already belongs to another source; bump the version in dev.")
    existing = api(f"releases/tags/{tag}", missing=True)
    if existing and (existing_tag != source or existing["draft"] or existing["prerelease"]):
        raise ValueError("Existing release is inconsistent; inspect without replacing it.")
    require_newer_version(version)
    body = (notes + f"\n\nSource: `{source}`\n\nPromotion: {pr['html_url']}"
            f"\n\nVerified CI: {run['html_url']}\n\n"
            "Existing installations update separately; this release does not restart services or trade.\n")
    return {"source": source, "tag": tag, "body": body,
            "existing_release": existing["html_url"] if existing else None}


def publish(plan):
    require_main(plan["source"])
    current_tag = tag_commit(plan["tag"])
    current = api(f"releases/tags/{plan['tag']}", missing=True)
    if current_tag is not None and current_tag != plan["source"]:
        raise ValueError("Release tag changed after qualification; refusing publication.")
    if current:
        if current_tag != plan["source"] or current["draft"] or current["prerelease"]:
            raise ValueError("Release changed after qualification; inspect without replacing it.")
        return {"status": "already-published", "url": current["html_url"]}
    # A failed/uncertain POST is never automatically retried. A subsequent run
    # requalifies source and existing tag/release before attempting recovery.
    result = api("releases", {"tag_name": plan["tag"], "target_commitish": plan["source"],
                              "name": plan["tag"], "body": plan["body"],
                              "draft": False, "prerelease": False, "make_latest": "true"})
    actual = api(f"releases/tags/{plan['tag']}")
    if (tag_commit(plan["tag"]) != plan["source"] or actual["id"] != result["id"]
            or actual["draft"] or actual["prerelease"]):
        raise ValueError("Published state differs from the plan; inspect before any recovery.")
    return {"status": "published", "url": actual["html_url"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source")
    parser.add_argument("--run-id", type=int)
    parser.add_argument("--publish", action="store_true")
    parser.add_argument("--check-candidate", action="store_true")
    args = parser.parse_args()
    if args.check_candidate:
        if args.publish or args.source or args.run_id:
            parser.error("--check-candidate is a separate read-only operation.")
        print(json.dumps(check_candidate(Path(__file__).resolve().parents[1]), indent=2))
        return
    if args.publish:
        if (os.environ.get("GITHUB_EVENT_NAME") != "workflow_run"
                or os.environ.get("GITHUB_REF") != "refs/heads/main"
                or os.environ.get("GITHUB_REPOSITORY") != REPOSITORY):
            raise ValueError("Publication is restricted to the native main workflow_run.")
        event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
        if event.get("action") != "completed":
            raise ValueError("Expected completed workflow_run event.")
        source, run_id = event["workflow_run"]["head_sha"], event["workflow_run"]["id"]
    else:
        if not args.source or not args.run_id:
            parser.error("Read-only qualification requires --source and --run-id.")
        source, run_id = args.source, args.run_id
    plan = prepare(source, run_id)
    result = publish(plan) if args.publish else {**plan, "status": "qualified-not-published"}
    print(json.dumps(result, indent=2))
    if args.publish and os.environ.get("GITHUB_STEP_SUMMARY"):
        Path(os.environ["GITHUB_STEP_SUMMARY"]).write_text(f"{result['status']}: {result['url']}\n")


if __name__ == "__main__":
    main()
