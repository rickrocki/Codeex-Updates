"""Mirror official Pilot releases without forwarding credentials to asset hosts."""
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import tempfile
import urllib.request

SOURCE = "rickrocki/Codeex-Updates"
TARGET = "sinsimito/codeex-updates"
VERSION = r"([1-9][0-9]{0,3})\.(0|[1-9][0-9]{0,3})"
ANDROID = "codeex-update.json"
WINDOWS = "pilot-windows.json"


def read_token():
    # Only the forced SSH command reads stdin. Never pass this token to curl.
    if sys.argv[1:] == ["--token-stdin"]:
        digest = sys.stdin.readline(128).strip()
        if digest != hashlib.sha256(Path(__file__).read_bytes()).hexdigest():
            raise RuntimeError("Deploy the reviewed release/gitee.py to Aliyun before syncing")
        token = sys.stdin.readline(512).strip()
    else:
        token = os.environ.pop("GITEE_TOKEN", "")
    if not token:
        raise RuntimeError("Missing GITEE_TOKEN")
    return token


def gitee(method, path, data=None, file=None):
    # Use the API origin directly. Never follow a redirect with write credentials.
    headers = {"User-Agent": "Pilot-Release", "Accept": "application/json"}
    body = None
    if method != "GET":
        token = TOKEN
        if file:
            boundary = secrets.token_hex(24)
            headers["Content-Type"] = "multipart/form-data; boundary=" + boundary
            body = (f'--{boundary}\r\nContent-Disposition: form-data; name="access_token"\r\n\r\n'
                    f'{token}\r\n--{boundary}\r\nContent-Disposition: form-data; name="file"; '
                    f'filename="{file.name}"\r\nContent-Type: application/octet-stream\r\n\r\n'
                    ).encode() + file.read_bytes() + f"\r\n--{boundary}--\r\n".encode()
        else:
            headers["Content-Type"] = "application/json"
            body = json.dumps(dict(data, access_token=token)).encode()
    conn = http.client.HTTPSConnection("gitee.com", timeout=180)
    try:
        conn.request(method, f"/api/v5/repos/{TARGET}/releases{path}", body, headers)
        res = conn.getresponse()
        if res.status == 404 and method == "GET":
            return None
        if res.status not in (200, 201):
            raise RuntimeError(f"Gitee {method} {path} returned {res.status}")
        return json.loads(res.read())
    finally:
        conn.close()


def github(path, dest=None):
    # Public GitHub reads only. Retry transient network errors and bound each transfer.
    args = ["curl", "-q", "--fail", "--silent", "--show-error", "--location",
            "--proto", "=https", "--connect-timeout", "15", "--max-time", "240",
            "--retry", "2", "--retry-delay", "3", "--retry-max-time", "300",
            f"https://api.github.com/repos/{SOURCE}/releases{path}"]
    if dest is None:
        return json.loads(subprocess.check_output(args))
    subprocess.run(args + ["-H", "Accept: application/octet-stream",
                           "--max-filesize", str(100 * 1024**2), "--output", str(dest)], check=True)


def latest():
    # The Android workflow keeps GitHub Latest on Android even after a Windows release.
    android = github("/latest")
    if not re.fullmatch("v" + VERSION, android["tag_name"]):
        raise ValueError("Latest must be Android")
    yield android
    page = 1
    while True:
        releases = github(f"?per_page=100&page={page}")
        candidates = {}
        for item in releases:
            match = re.fullmatch("windows-v" + VERSION, item["tag_name"])
            if match and not item["draft"] and not item["prerelease"]:
                candidates[tuple(map(int, match.groups()))] = item
        if candidates:
            yield candidates[max(candidates)]
            return
        if len(releases) < 100:
            raise ValueError("No Windows release")
        page += 1


def plan(release):
    tag = release["tag_name"]
    if release["draft"] or release["prerelease"] or not re.fullmatch(r"(?:windows-)?v" + VERSION, tag):
        raise ValueError("Not a stable Pilot release")
    win = tag.startswith("windows-")
    version = tag.removeprefix("windows-")
    installer = f"Pilot-Windows-{version}-x64.exe" if win else f"Codeex-Pilot-{version}.apk"
    files = {a["name"]: a for a in release["assets"]}
    names = [installer]
    if win:
        names.extend(n for n in (installer.replace("Pilot-", "Codeex-"), "README.md") if n in files)
    else:
        names.append(ANDROID)
    for name in names:
        a = files[name]
        if (a["state"] != "uploaded" or not 0 < a["size"] <= 100 * 1024**2
                or not re.fullmatch("sha256:[0-9a-f]{64}", a.get("digest") or "")):
            raise ValueError(f"Invalid asset: {name}")
    exe = files[installer]
    return [files[n] for n in names], dict(schema=1, tag=tag, name=installer,
                                           size=exe["size"], sha256=exe["digest"][7:])


def stage(folder, assets, info):
    files = []
    for asset in assets:
        path = folder / asset["name"]
        github(f'/assets/{int(asset["id"])}', path)
        if (path.stat().st_size != asset["size"]
                or "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest() != asset["digest"]):
            raise ValueError(f"Corrupt download: {path.name}")
        files.append(path)
    if info["tag"].startswith("windows-"):
        manifest = folder / WINDOWS
        manifest.write_text(json.dumps(info), encoding="utf-8")
        files.append(manifest)
    else:
        data = json.loads((folder / ANDROID).read_bytes())
        if (data["schema"] != 1 or data["packageId"] != "app.codeex.mobile"
                or data["versionName"] != info["tag"] or data["apk"] != info["name"]
                or data["sha256"] != info["sha256"] or data["size"] != info["size"]):
            raise ValueError("Mismatched Android manifest")
    return files


def verify_partial(tag, file):
    # Only needed when resuming a preview left by an interrupted job.
    url = f"https://gitee.com/{TARGET}/releases/download/{tag}/{file.name}"
    with urllib.request.urlopen(url, timeout=120) as response:
        data = response.read(file.stat().st_size + 1)
    if data != file.read_bytes():
        raise ValueError(f"Conflicting Gitee preview asset: {file.name}")


def mirror(release):
    assets, info = plan(release)
    tag = info["tag"]
    existing = gitee("GET", "/tags/" + tag)
    expected = {a["name"] for a in assets}
    if tag.startswith("windows-"):
        expected.add(WINDOWS)
    if existing and not existing["prerelease"]:
        if not expected.issubset(a["name"] for a in existing["assets"]):
            raise ValueError(f"Incomplete existing stable release: {tag}")
        print(tag, "already published")
        return

    body = release["body"].replace(f"https://github.com/{SOURCE}/releases/download/",
                                   f"https://gitee.com/{TARGET}/releases/download/")
    fields = dict(tag_name=tag, name=release["name"], body=body, target_commitish="master")
    with tempfile.TemporaryDirectory() as tmp:
        files = stage(Path(tmp), assets, info)
        if not existing:
            existing = gitee("POST", "", dict(fields, prerelease=True))
        path = "/" + str(int(existing["id"]))
        uploaded = {a["name"] for a in existing["assets"]}
        # Resume only a preview created for this exact release. Never replace a stable tag.
        if existing["name"] != fields["name"] or existing["tag_name"] != tag or not existing["prerelease"]:
            raise ValueError("Unexpected Gitee preview")
        for file in files:
            if file.name in uploaded:
                verify_partial(tag, file)
            else:
                print(tag, "upload", file.name, flush=True)
                gitee("POST", path + "/attach_files", file=file)
        preview = gitee("GET", path)
        if not preview["prerelease"] or not expected.issubset(a["name"] for a in preview["assets"]):
            raise ValueError("Gitee preview is incomplete")
        result = gitee("PATCH", path, dict(fields, prerelease=False))
        if result["prerelease"] or result["tag_name"] != tag:
            raise ValueError("Gitee did not publish the release")
        print(tag, "published")


if __name__ == "__main__":
    TOKEN = read_token()
    print("Pilot release sync started", flush=True)
    errors = []
    for release in latest():
        try:
            mirror(release)
        except Exception as exc:
            print(release["tag_name"], "failed:", type(exc).__name__, flush=True)
            errors.append(exc)
    if errors:
        raise errors[0]
