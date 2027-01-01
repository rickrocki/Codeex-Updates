"""GitHub Releases backend. API writes are restricted to a new, verified draft."""
from datetime import datetime, timedelta, timezone
import hashlib
import apk as android
import http.client
import io
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile
import time
import zipfile

from apk import FIRST_APK, MAX_APK, PACKAGE, fetch, inspect, manifest, require, sha, version

REPO = "rickrocki/Codeex-Updates"
SOURCE = "rickrocki/Codeex"
FEED = "codeex-update.json"
URL = f"https://github.com/{REPO}/releases"
PERMITTED = {"142202979": "rickrocki", "53005519": "Jiaayu"}


def authorize(env):
    require(env["GITHUB_REPOSITORY"] == REPO and env["GITHUB_REPOSITORY_ID"] == "1506479516"
            and env["GITHUB_REF"] == "refs/heads/main" and env["GITHUB_EVENT_NAME"] == "workflow_dispatch"
            and env["GITHUB_RUN_ATTEMPT"] == "1" and env["GITHUB_ACTOR"] == env["GITHUB_TRIGGERING_ACTOR"]
            and PERMITTED.get(env["GITHUB_ACTOR_ID"]) == env["GITHUB_ACTOR"], "Unauthorized release context")
    require(env["MODE"] in ("check", "release"), "Invalid operation")
    if env["MODE"] == "release":
        notes = env["NOTES"].strip()
        require(env["DISTRIBUTION"] == "true" and re.fullmatch("[0-9a-f]{40}", env["REQUESTED_SHA"]),
                "Confirm distribution rights and enter the reviewed main commit SHA")
        require(notes and len(notes.encode("utf-16le")) <= 8192 and not re.search(r"[\x00-\x1f\x7f]", notes),
                "Provide single-line public release notes (up to 4096 UTF-16 units)")


def api(path, *, method="GET", data=None, asset=None):
    """Never redirect a write credential or include it in a subprocess argument."""
    host = "api.github.com"
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "Codeex-Android",
               "Authorization": "Bearer " + os.environ["GH_TOKEN"]}
    body = None
    if method != "GET":
        require(os.environ["GITHUB_JOB"] == "publish" and os.environ["MODE"] == "release"
                and path.startswith(f"repos/{REPO}/releases"), "Unexpected write")
        if asset:
            host = "uploads.github.com"
            headers["Content-Type"] = ("application/json" if asset.name == FEED
                                       else "application/vnd.android.package-archive")
            body = asset.read_bytes()
        else:
            headers["Content-Type"] = "application/json"
            body = json.dumps(data).encode()
    conn = http.client.HTTPSConnection(host, timeout=150)
    try:
        conn.request(method, "/" + path, body, headers)
        response = conn.getresponse()
        require(response.status in (200, 201), f"GitHub returned {response.status} for {method} {path}")
        return json.loads(response.read())
    finally:
        conn.close()


def asset_for(release, name):
    assets = [a for a in release["assets"] if a["name"] == name and a["state"] == "uploaded"]
    require(len(assets) == 1, "Missing or duplicate asset")
    return assets[0]


def same_asset(asset, size, digest):
    require(asset["size"] == size and asset["digest"] == "sha256:" + digest, "Unexpected release asset")


def current(release, info):
    code = info["versionCode"]
    tag = version(code)
    require(not release["prerelease"] and not release["draft"] and release["tag_name"] == tag
            and info["schema"] == 1 and info["packageId"] == PACKAGE and info["versionName"] == tag
            and info["apk"] == android.filename(code) and 0 < info["size"] <= MAX_APK
            and re.fullmatch("[a-f0-9]{64}", info["sha256"]), "Invalid Latest release")
    same_asset(asset_for(release, info["apk"]), info["size"], info["sha256"])
    if code == 612:
        require(info["sha256"] == FIRST_APK, "Unexpected v1.0 asset")
    return code


def check_tags(tags, upcoming):
    for tag in tags:
        match = re.fullmatch(r"refs/tags/v([123])\.(\d+)", tag["ref"])
        if match:
            base = {"1": 612, "2": 623, "3": android.FIRST_NATIVE}[match[1]]
            require(base + int(match[2]) < upcoming, "Tag exists or Latest has been rolled back")


def android_tree(commit):
    require(re.fullmatch("[0-9a-f]{40}", commit), "Invalid source SHA")
    root = api(f"repos/{SOURCE}/git/trees/{commit}")
    trees = [entry["sha"] for entry in root["tree"]
             if entry["path"] == "android-native" and entry["type"] == "tree"]
    require(not root.get("truncated") and len(trees) == 1 and re.fullmatch("[0-9a-f]{40}", trees[0]),
            "Missing Android source tree")
    return trees[0]


def reviewed_source(requested):
    head = api(f"repos/{SOURCE}/git/ref/heads/main")["object"]["sha"]
    require(re.fullmatch("[0-9a-f]{40}", head), "Invalid main SHA")
    if not requested or requested == head:
        return head
    # A desktop-only merge can advance main while a release waits for approval.
    require(android_tree(requested) == android_tree(head), "Android source changed, review the new revision")
    comparison = api(f"repos/{SOURCE}/compare/{requested}...{head}?per_page=1")
    require(comparison["status"] == "ahead" and comparison["merge_base_commit"]["sha"] == requested,
            "Reviewed revision is not an ancestor of main")
    return requested


def plan(*, verify_latest=False):
    """Pin a public source commit and refuse stale workflow revisions and rollbacks."""
    env = os.environ
    require(api(f"repos/{REPO}/git/ref/heads/main")["object"]["sha"] == env["GITHUB_SHA"],
            "Workflow revision changed, dispatch again")
    require(api(f"repos/{SOURCE}")["id"] == 1506470914, "Wrong source repository")
    commit = reviewed_source(env["REQUESTED_SHA"])
    latest = api(f"repos/{REPO}/releases/latest")
    feed = asset_for(latest, FEED)
    require(0 < feed["size"] <= 32768 and re.fullmatch(r"v[123]\.\d+", latest["tag_name"]), "Invalid feed")
    with tempfile.TemporaryDirectory() as folder:
        directory = Path(folder)
        target = directory / FEED
        fetch(f"{URL}/latest/download/{FEED}", target, feed["digest"].removeprefix("sha256:"))
        same_asset(feed, target.stat().st_size, sha(target))
        info = json.loads(target.read_bytes())
        code = current(latest, info)
        if verify_latest:
            apk = directory / info["apk"]
            fetch(f"{URL}/latest/download/{apk.name}", apk, info["sha256"])
            require(json.loads(manifest(apk, code, info["notes"])) == info, "Latest APK and manifest disagree")
    next_code = code + 1
    version(next_code)
    check_tags(api(f"repos/{REPO}/git/matching-refs/tags/v"), next_code)
    return commit, next_code


def unpack(data, filename, target):
    # Treat the other runner's entire archive as untrusted. Never extract by member path.
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        members = archive.infolist()
        require(len(members) == 1 and members[0].orig_filename == filename
                and stat.S_IFMT(members[0].external_attr >> 16) in (0, stat.S_IFREG)
                and 0 < members[0].file_size <= (1024 if filename == "check.json" else MAX_APK),
                "Expected a single regular file of the requested type")
        with archive.open(members[0]) as source, target.open("xb") as out:
            shutil.copyfileobj(source, out)


def successful_check(run):
    actor = run["actor"]
    return (run["repository"]["id"] == run["head_repository"]["id"] == 1506479516
            and run["path"] == ".github/workflows/android.yml" and run["event"] == "workflow_dispatch"
            and run["head_branch"] == "main" and run["head_sha"] == os.environ["GITHUB_SHA"]
            and run["run_attempt"] == 1 and run["status"] == "completed" and run["conclusion"] == "success"
            and PERMITTED.get(str(actor["id"])) == actor["login"] and run["triggering_actor"]["id"] == actor["id"]
            and run["display_title"] == f"Codeex Android · check · {actor['login']}"
            and datetime.fromisoformat(run["created_at"]) > datetime.now(timezone.utc) - timedelta(days=1))


def download(kind, number, run_id, target):
    """Accept one immutable artifact bound to the expected run and release tools."""
    require(re.fullmatch(r"[1-9][0-9]{0,19}", number), "Invalid artifact ID")
    path = f"repos/{REPO}/actions/artifacts/{number}"
    meta = api(path)
    run = meta["workflow_run"]
    limit = 65536 if kind == "check" else MAX_APK + 1048576
    require(meta["name"] == f"codeex-{kind}" and not meta["expired"]
            and str(run["id"]) == run_id and run["head_sha"] == os.environ["GITHUB_SHA"]
            and run["repository_id"] == run["head_repository_id"] == 1506479516
            and run["head_branch"] == "main" and 0 < meta["size_in_bytes"] <= limit, "Artifact origin mismatch")
    result = subprocess.run(["gh", "api", path + "/zip"], capture_output=True, timeout=180)
    require(result.returncode == 0 and len(result.stdout) == meta["size_in_bytes"]
            and "sha256:" + hashlib.sha256(result.stdout).hexdigest() == meta["digest"],
            "Artifact download mismatch")
    unpack(result.stdout, target.name, target)
    return target


def find_check(tree, code):
    """The check receipt is written by the isolated inspector, never by Gradle."""
    runs = api(f"repos/{REPO}/actions/workflows/android.yml/runs?branch=main&event=workflow_dispatch"
               f"&status=success&head_sha={os.environ['GITHUB_SHA']}&per_page=30")
    for run in runs["workflow_runs"]:
        if not successful_check(run):
            continue
        run_id = str(run["id"])
        artifacts = api(f"repos/{REPO}/actions/runs/{run_id}/artifacts")["artifacts"]
        available = {a["name"]: str(a["id"]) for a in artifacts if not a["expired"]}
        if not {"codeex-check", "codeex-unsigned"} <= available.keys():
            continue
        with tempfile.TemporaryDirectory() as folder:
            receipt = download("check", available["codeex-check"], run_id, Path(folder) / "check.json")
            info = json.loads(receipt.read_bytes())
        if info["tree"] != tree or info["code"] != code:
            continue
        require(info["artifact"] == available["codeex-unsigned"] and re.fullmatch("[a-f0-9]{64}", info["digest"])
                and android_tree(info["source"]) == tree, "Check receipt mismatch")
        return run_id, info
    return None


def receive(kind):
    env = os.environ
    owner = env["GITHUB_RUN_ID"]
    if kind == "unsigned" and env.get("CHECK_RUN"):
        owner = env["CHECK_RUN"]
        require(env["MODE"] == "release" and re.fullmatch("[1-9][0-9]{0,19}", owner)
                and successful_check(api(f"repos/{REPO}/actions/runs/{owner}")), "Check no longer eligible")
    target = download(kind, env["ARTIFACT_ID"], owner, Path(f"{kind}.apk"))
    if owner != env["GITHUB_RUN_ID"]:
        require(sha(target) == env["CHECK_DIGEST"], "Checked APK changed")
    return target


def publish(path, code, commit, notes):
    """Create only. Never edit a pre-existing tag or replace any existing assets."""
    tag = version(code)
    require(code > 612 and plan() == (commit, code), "Stale release plan")
    package = Path(android.filename(code))
    require(not package.exists(), "Target already exists")
    path.rename(package)
    feed = Path(FEED)
    with feed.open("xb") as f:
        f.write(manifest(package, code, notes))
    text = (f"{notes}\n\nAndroid {tag} · {code} · [源码提交](https://github.com/{SOURCE}/commit/{commit})\n\n"
            f"[Windows 配套与安装说明](https://github.com/{SOURCE}/blob/main/docs/windows-distribution.md)\n\n"
            f"APK SHA-256 \x60{sha(package)}\x60")
    api_path = f"repos/{REPO}/releases"
    data = dict(tag_name=tag, target_commitish=os.environ["GITHUB_SHA"], name=f"{android.app_name(code)} {tag}",
                draft=True, prerelease=False, body=text)
    draft = api(api_path, method="POST", data=data)
    require(draft["draft"] and draft["tag_name"] == tag and not draft["assets"], "Unexpected draft")
    endpoint = f"{api_path}/{int(draft['id'])}"
    files = (package, feed)
    for item in files:
        asset = api(f"{endpoint}/assets?name={item.name}", method="POST", asset=item)
        same_asset(asset, item.stat().st_size, sha(item))
    require(plan() == (commit, code), "Latest changed during upload")
    ready = api(endpoint)
    require(ready["draft"] and all(ready[k] == v for k, v in data.items())
            and len(ready["assets"]) == len(files), "Draft changed during upload")
    for item in files:
        same_asset(asset_for(ready, item.name), item.stat().st_size, sha(item))
    api(endpoint, method="PATCH", data={"draft": False, "make_latest": "true"})
    for _ in range(6):
        latest = api(api_path + "/latest")
        if latest["id"] == draft["id"]:
            current(latest, json.loads(feed.read_bytes()))
            same_asset(asset_for(latest, FEED), feed.stat().st_size, sha(feed))
            return
        time.sleep(5)
    raise ValueError("Published release is not yet Latest. Inspect it before retrying.")
