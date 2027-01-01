"""Android release invariants owned by the update channel, independent of client code."""
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import zipfile

PACKAGE = "app.codeex.mobile"
PIN = "de8966ce873c358d37122c179218cf6c6722219a4abce3b2859991462554e309"
MAX_APK = 300 * 1024 * 1024
FIRST_APK = "a8dfc1d0a232e82dc6530b9a7dfed24bf81e9609d0c5696341a54ba442bb9155"
TOOLS_SHA = "01af179347cbcd9c208b7f8171f7b21f6dd1d2f85bcd15e88caa51d5d7b86060"
SIGNER_SHA = "2defad215d7ff52968a409cde528cdaef7918b115e276b8e3378ca7a178e4180"
TOOLS = Path("sdk/android-37.0")
EXE = ".exe" if os.name == "nt" else ""
BUNDLE = "assets/index.android.bundle"
FIRST_NATIVE = 645
NATIVE_ABIS = ("arm64-v8a", "armeabi-v7a", "x86", "x86_64")


def require(value, reason):
    if not value:
        raise ValueError(reason)


def sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def version(code):
    require(type(code) is int and 612 <= code < 2100000000, "Invalid Android version code")
    if code >= FIRST_NATIVE:
        return f"v3.{code - FIRST_NATIVE}"
    return f"v1.{code - 612}" if code < 623 else f"v2.{code - 623}"


def app_name(code):
    return "Pilot" if code >= 623 else "Codeex"


def filename(code):
    # Codeex 1.x only accepts assets starting with Codeex-.
    prefix = "Codeex-Pilot" if code >= 623 else "Codeex"
    return f"{prefix}-{version(code)}.apk"


def fetch(url, path, digest):
    require(not path.exists(), "Refusing to overwrite a download")
    subprocess.run(["curl", "--fail", "--silent", "--show-error", "--location", "--proto", "=https",
                    "--retry", "3", "--max-time", "180", "-o", path, url], check=True)
    require(sha(path) == digest, "Download failed SHA-256 verification")


def sdk():
    archive = Path("build-tools.zip")
    fetch("https://dl.google.com/android/repository/build-tools_r37_linux.zip", archive, TOOLS_SHA)
    with zipfile.ZipFile(archive) as sdk_zip:
        for item in ("aapt2", "zipalign", "lib/apksigner.jar", "lib/d8.jar",
                     "lib64/libc++.so", "lib64/libc++.so.1"):
            sdk_zip.extract(f"android-37.0/{item}", "sdk")
    for binary in ("aapt2", "zipalign"):
        (TOOLS / binary).chmod(0o755)
    signer()


def signer():
    jar = TOOLS / "lib/apksigner.jar"
    require(sha(jar) == SIGNER_SHA, "Unexpected signing tool")
    return jar


def tool(*args):
    result = subprocess.run(args, capture_output=True, timeout=120, stdin=subprocess.DEVNULL)
    require(result.returncode == 0, f"{Path(args[0]).stem} rejected the APK")
    return result.stdout.decode("utf-8", "replace")


def check_signature(output):
    for scheme in (2, 3):
        require(re.search(rf"^Verified using v{scheme} scheme .*: true\r?$", output, re.M),
                "Expected v2 and v3 signatures")
    fingerprints = re.findall(r"^(?:Signer #\d+|V\d+\.\d+ Signer:) certificate SHA-256 digest: "
                              r"([a-fA-F0-9]{64})\r?$", output, re.M)
    require(re.search(r"^Number of signers: 1\r?$", output, re.M)
            and {fp.lower() for fp in fingerprints} == {PIN}, "Unexpected signing certificate")


def native_contents(z, code):
    names = z.namelist()
    require(not any(n.lower().endswith((".bundle", ".js", ".jsbundle", ".hbc", ".smali", ".apk"))
                    or n == "assets/dsh-build.json" for n in names), "Unexpected legacy app payload")
    require({n for n in names if n.endswith(".so")} ==
            {f"lib/{abi}/libandroidx.graphics.path.so" for abi in NATIVE_ABIS},
            "Unexpected native libraries")
    require({n for n in names if n.endswith(".dex")} == {"classes.dex"}, "Expected one DEX")
    dex = z.read("classes.dex")
    legacy = b"rickrocki/Codeex-Updates"
    current = b"sinsimito/codeex-updates"
    expected, other = (legacy, current) if code == FIRST_NATIVE else (current, legacy)
    require(dex.startswith(b"dex\n") and b"Lcom/dsh/mobile/MainActivity;" in dex
            and expected in dex and other not in dex, "Missing native launcher or update channel")
    require(not any(prefix in dex for prefix in (b"Lcom/facebook/react/", b"Lcom/facebook/hermes/",
                                                b"Lexpo/modules/", b"Lio/flutter/")),
            "Unexpected app runtime")
    require("assets/licenses/NOTICE.txt" in names, "Missing notices")


def inspect(path, code, signed):
    name = version(code)
    require(path.is_file() and not path.is_symlink() and 0 < path.stat().st_size <= MAX_APK,
            "APK size or file type is invalid")
    if signed:
        check_signature(tool("java", "-jar", signer(), "verify", "--verbose", "--print-certs", path))
    with zipfile.ZipFile(path) as z:
        require(len(set(z.namelist())) == len(z.infolist())
                and sum(i.file_size for i in z.infolist()) <= 1024**3, "Invalid ZIP contents")
        if not signed:
            with path.open("rb") as stream:
                stream.seek(z.start_dir - 16)
                require(stream.read(16) != b"APK Sig Block 42", "Signing block in unsigned input")
            require(not any(re.fullmatch(r"META-INF/(MANIFEST\.MF|[^/]+\.(SF|RSA|DSA|EC))", i, re.I)
                            for i in z.namelist()), "JAR signature in unsigned input")
        require(z.testzip() is None, "ZIP CRC failure")
        if code >= FIRST_NATIVE:
            native_contents(z, code)
        else:
            meta = json.loads(z.read("assets/dsh-build.json"))
            require((meta["packageId"], meta["nativeBuild"], meta["versionName"], meta["embeddedJsBuild"])
                    == (PACKAGE, code, name, code)
                    and meta["embeddedJsSha256"] == hashlib.sha256(z.read(BUNDLE)).hexdigest(),
                    "Embedded build metadata mismatch")
            require(b"rickrocki/Codeex-Updates" in z.read("classes3.dex"), "Missing default update channel")
    tool(TOOLS / ("zipalign" + EXE), "-c", "-P", "16", "4", path)
    report = tool(TOOLS / ("aapt2" + EXE), "dump", "badging", path).splitlines()
    identity = f"package: name='{PACKAGE}' versionCode='{code}' versionName='{name}'"
    require(len([line for line in report if line.startswith("package:")]) == 1
            and (report[0] + " ").startswith(identity + " ") and "versionCodeMajor=" not in report[0],
            "Package name, version or build number mismatch")
    abis, sdk_level = (NATIVE_ABIS, 35) if code >= FIRST_NATIVE else (("arm64-v8a",), 37)
    if code >= FIRST_NATIVE:
        require(any(line.startswith("launchable-activity: name='com.dsh.mobile.MainActivity' ")
                    for line in report), "Unexpected launcher")
    require({f"application-label:'{app_name(code)}'", "minSdkVersion:'24'", f"targetSdkVersion:'{sdk_level}'",
             "native-code: " + " ".join(f"'{abi}'" for abi in abis)}.issubset(report)
            and not any(line.startswith("application-debuggable") for line in report),
            "Unexpected Android compatibility or debug flags")
    digest = sha(path)
    if code == 612 and signed:
        require(digest == FIRST_APK, "Original release has changed")
    return digest


def sign(source, target, digest):
    """This is the only step that receives signing credentials. Never run client code here."""
    require(os.environ["GITHUB_JOB"] == "sign" and os.environ["MODE"] == "release"
            and os.environ["GITHUB_REF"] == "refs/heads/main", "Refusing to sign")
    require(not target.exists() and not source.is_symlink() and sha(source) == digest, "Stale signing input")
    jar = signer()
    store = base64.b64decode(os.environ.pop("STORE_B64"), validate=True)
    password = os.environ.pop("STORE_PASSWORD")
    require(store and password, "Missing environment secrets")
    with tempfile.TemporaryDirectory(dir=os.environ["RUNNER_TEMP"]) as root:
        key = Path(root) / "key.p12"
        with os.fdopen(os.open(key, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as out:
            out.write(store)
        java = Path(os.environ["JAVA_HOME_21_X64"]) / "bin/java"
        env = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "STORE_PASSWORD": password}
        cmd = [java, "-jar", jar, "sign", "--ks", key, "--ks-type", "PKCS12", "--ks-key-alias", "codeex",
               "--ks-pass", "env:STORE_PASSWORD", "--key-pass", "env:STORE_PASSWORD",
               "--min-sdk-version", "24", "--v1-signing-enabled", "false", "--v2-signing-enabled", "true",
               "--v3-signing-enabled", "true", "--v4-signing-enabled", "false", "--out", target, source]
        result = subprocess.run(cmd, env=env, capture_output=True, timeout=120, stdin=subprocess.DEVNULL)
        require(result.returncode == 0, "Android signing failed")


def manifest(path, code, notes):
    require(path.name == filename(code), "Wrong update filename")
    digest = inspect(path, code, signed=True)
    data = dict(schema=1, packageId=PACKAGE, versionCode=code, versionName=version(code),
                apk=path.name, size=path.stat().st_size, sha256=digest, notes=notes.strip())
    raw = (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode()
    require(len(notes.encode("utf-16le")) <= 8192 and len(raw) <= 32768, "Release notes exceed app limits")
    return raw
