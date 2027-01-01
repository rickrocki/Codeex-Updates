"""Mirror official Pilot releases without forwarding credentials to asset hosts."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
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
import time
import socket
import urllib.parse
import urllib.request

SOURCE = "rickrocki/Codeex-Updates"
TARGET = "sinsimito/codeex-updates"
VERSION = r"([1-9][0-9]{0,3})\.(0|[1-9][0-9]{0,3})"
ANDROID = "codeex-update.json"
WINDOWS = "pilot-windows.json"


class GiteeRateLimit(RuntimeError):
    pass


def read_token():
    # Only the forced SSH command reads stdin. Never pass this token to curl.
    if sys.argv[1:] == ["--token-stdin"]:
        digest = sys.stdin.readline(128).strip()
        if digest != hashlib.sha256(Path(__file__).read_bytes()).hexdigest():
            raise RuntimeError("Deploy the reviewed release/gitee.py to OVE before syncing")
        token = sys.stdin.readline(512).strip()
    else:
        token = os.environ.pop("GITEE_TOKEN", "")
    if not token:
        raise RuntimeError("Missing GITEE_TOKEN")
    return token


def gitee(method, path, data=None, file=None):
    # Keep the authenticated request on the fixed HTTPS origin. Do not log the
    # query, follow redirects, or pass the credential to the download helpers.
    headers = {"User-Agent": "Pilot-Release", "Accept": "application/json"}
    body = None
    endpoint = f"/api/v5/repos/{TARGET}/releases{path}"
    if method == "GET":
        # Gitee v5 uses the access_token parameter for release reads as well.
        endpoint += "?" + urllib.parse.urlencode({"access_token": TOKEN})
    else:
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
        conn.request(method, endpoint, body, headers)
        res = conn.getresponse()
        if res.status == 404 and method == "GET":
            return None
        if res.status == 429 or (res.status == 403 and b"rate limit" in res.read(1024).lower()):
            raise GiteeRateLimit(f"Gitee rate limit ({res.status}) on {method} {path}")
        if res.status not in (200, 201):
            raise RuntimeError(f"Gitee {method} {path} returned {res.status}")
        return json.loads(res.read())
    finally:
        conn.close()


def github(path):
    # Metadata is read on the Actions runner. No GitHub credential reaches OVE.
    return json.loads(subprocess.check_output(["gh", "api", f"repos/{SOURCE}/releases{path}"]))


@contextmanager
def routes():
    root = Path(__file__).resolve().parent
    config = root / "nodes.json"
    ports = json.loads(config.read_bytes())["listeners"]
    if not 1 <= len(ports) <= 12:
        raise ValueError("Invalid proxy count")
    with tempfile.TemporaryDirectory(dir="/dev/shm") as tmp:
        process = subprocess.Popen([root / "mihomo", "-d", tmp, "-f", config],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            for _ in range(50):
                if process.poll() is not None:
                    raise RuntimeError("Mihomo exited")
                try:
                    for item in ports:
                        with socket.create_connection(("127.0.0.1", item["port"]), timeout=.2):
                            pass
                    break
                except OSError:
                    time.sleep(.1)
            else:
                raise RuntimeError("Mihomo did not start")
            yield [item["port"] for item in ports]
        finally:
            process.terminate()
            process.wait(timeout=10)


def public_url(tag, name):
    return f"https://github.com/{SOURCE}/releases/download/{tag}/{name}"


def transfer(port, url, size, dest=None):
    probe = dest is None
    args = ["curl", "-q", "--silent", "--fail", "--location", "--proto", "=https",
            "--noproxy", "", "--proxy", f"http://127.0.0.1:{port}",
            "--connect-timeout", "6", "--max-time", "10" if probe else "120",
            "--speed-limit", "16384", "--speed-time", "12", "--max-filesize", str(size),
            "--output", os.devnull if probe else str(dest),
            "--write-out", "%{response_code} %{size_download} %{time_total}"]
    if probe:
        args += ["--range", f"0-{size-1}"]
    result = subprocess.run(args + [url], capture_output=True, text=True)
    if result.returncode:
        return None
    status, received, elapsed = result.stdout.split()
    if status != ("206" if probe else "200") or int(received) != size:
        return None
    return float(elapsed)


def rank(ports, tag, installer):
    url = public_url(tag, installer["name"])
    size = min(512 * 1024, installer["size"])
    with ThreadPoolExecutor(max_workers=len(ports)) as pool:
        times = list(pool.map(lambda port: transfer(port, url, size), ports))
    valid = sorted((t, port) for port, t in zip(ports, times) if t is not None)
    print(tag, "probe seconds", [(ports.index(p)+1, t) for t, p in valid], flush=True)
    if not valid:
        raise RuntimeError("No proxy completed the release probe")
    return [port for _, port in valid]


def download(ports, tag, asset, path):
    url = public_url(tag, asset["name"])
    for port in list(ports):
        seconds = transfer(port, url, asset["size"], path)
        if (seconds is not None and path.stat().st_size == asset["size"]
                and "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest() == asset["digest"]):
            print(tag, path.name, "verified in", seconds, "seconds", flush=True)
            return
        path.unlink(missing_ok=True)
        ports.remove(port)
        ports.append(port)
        print(tag, "transfer failed, rotating proxy", flush=True)
    raise ValueError(f"No verified download: {path.name}")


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
    with routes() as ports:
        ordered = rank(ports, info["tag"], assets[0])
        for asset in assets:
            path = folder / asset["name"]
            download(ordered, info["tag"], asset, path)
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
    direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with direct.open(url, timeout=120) as response:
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
    if sys.argv[1:] == ["--metadata"]:
        print(json.dumps(list(latest())))
        sys.exit(0)
    TOKEN = read_token()
    print("Pilot release sync started", flush=True)
    errors = []
    for release in json.loads(sys.stdin.read(2097152)):
        try:
            mirror(release)
        except GiteeRateLimit as exc:
            # The same quota applies to both platforms. Back off before
            # querying the next release, even when the first is a preview.
            print(release["tag_name"], str(exc), file=sys.stderr, flush=True)
            sys.exit(75)
        except Exception as exc:
            print(release["tag_name"], "failed:", type(exc).__name__, flush=True)
            errors.append(exc)
    if errors:
        raise errors[0]
