"""GitHub Releases backend. API writes are restricted to a new, verified draft."""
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


def plan(*, verify_latest=False):
    """Pin a public source commit and refuse stale workflow revisions and rollbacks."""
    env = os.environ
    require(api(f"repos/{REPO}/git/ref/heads/main")["object"]["sha"] == env["GITHUB_SHA"],
            "Workflow revision changed, dispatch again")
    require(api(f"repos/{SOURCE}")["id"] == 1506470914, "Wrong source repository")
    commit = api(f"repos/{SOURCE}/git/ref/heads/main")["object"]["sha"]
    require(re.fullmatch("[0-9a-f]{40}", commit) and env["REQUESTED_SHA"] in ("", commit),
            "Reviewed source must match Codeex main")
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
                and 0 < members[0].file_size <= (128 if filename == "check.txt" else MAX_APK),
                "Expected a single regular file of the requested type")
        with archive.open(members[0]) as source, target.open("xb") as out:
            shutil.copyfileobj(source, out)


def receive(kind):
    """Accept one immutable artifact ID from this run, bound to the protected workflow SHA."""
    env = os.environ
    number = env["ARTIFACT_ID"]
    require(re.fullmatch(r"[1-9][0-9]{0,19}", number), "Invalid artifact ID")
    path = f"repos/{REPO}/actions/artifacts/{number}"
    meta = api(path)
    run = meta["workflow_run"]
    require(meta["name"] == f"codeex-{kind}" and not meta["expired"]
            and str(run["id"]) == env["GITHUB_RUN_ID"] and run["head_sha"] == env["GITHUB_SHA"]
            and 0 < meta["size_in_bytes"] <= MAX_APK + 1048576, "Artifact origin mismatch")
    result = subprocess.run(["gh", "api", path + "/zip"], capture_output=True, timeout=180)
    require(result.returncode == 0 and len(result.stdout) == meta["size_in_bytes"]
            and "sha256:" + hashlib.sha256(result.stdout).hexdigest() == meta["digest"],
            "Artifact download mismatch")
    target = Path("check.txt" if kind == "check" else f"{kind}.apk")
    unpack(result.stdout, target.name, target)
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
