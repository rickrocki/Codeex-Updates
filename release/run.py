"""Trusted Actions entry points. Invoke with python3 -I -B from the repository root."""
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import apk
import channel

env = os.environ


def report(message):
    print(message)
    with open(env["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as out:
        print(message, file=out)


def output(key, value):
    with open(env["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
        print(f"{key}={value}", file=out)


def ensure_sdk():
    root = Path(env["ANDROID_HOME"])
    required = {"platforms;android-35": root / "platforms/android-35/android.jar",
                "build-tools;35.0.0": root / "build-tools/35.0.0/aapt"}
    missing = [name for name, file in required.items() if not file.is_file()]
    if not missing:
        return
    manager = root / "cmdline-tools/latest/bin/sdkmanager"
    apk.require(manager.is_file(), "Missing Android command-line tools")
    subprocess.run([manager, *missing], check=True)
    apk.require(all(file.is_file() for file in required.values()), "Android SDK installation incomplete")


def build(code):
    apk.require(code >= apk.FIRST_NATIVE, "Only native releases can be built")
    project = Path("client/android-native")
    ensure_sdk()
    subprocess.run(["./gradlew", "--no-daemon", f"-PpilotBuild={code}", ":app:testDebugUnitTest",
                    ":app:lintDebug", ":app:assembleRelease"], cwd=project, check=True)
    subprocess.run([sys.executable, "-I", "-B", "verify.py", "--variant", "release", "--reports"],
                   cwd=project, check=True)
    source = project / "app/build/outputs/apk/release/app-release-unsigned.apk"
    apk.require(source.is_file() and not source.is_symlink(), "Expected unsigned Gradle release")
    with source.open("rb") as src, Path("unsigned.apk").open("xb") as dest:
        shutil.copyfileobj(src, dest)
    digest = apk.inspect(Path("unsigned.apk"), code, signed=False)
    if env["MODE"] == "check":
        Path("check.txt").write_text(f"{code} {digest}\n", encoding="ascii")
    report(f"Unsigned {apk.version(code)} ({code}) · SHA-256 \x60{digest}\x60")


def main(action):
    channel.authorize(env)
    if action == "sdk":
        apk.sdk()
        return
    if action == "plan":
        commit, code = channel.plan(verify_latest=True)
        output("sha", commit)
        output("code", code)
        report(f"### {apk.app_name(code)} {apk.version(code)} ({code}) · {env['MODE']}\n\n"
               f"[Reviewed source](https://github.com/{channel.SOURCE}/commit/{commit}) · \x60{commit}\x60\n\n"
               f"Latest {apk.version(code - 1)} verified against the original certificate.")
        return
    code = int(env["BUILD_CODE"])
    apk.require(code > 612, "Cannot replace v1.0")
    if action == "build":
        build(code)
        return
    if action == "inspect" and env["MODE"] == "check":
        record = channel.receive("check").read_text(encoding="ascii")
        apk.require(re.fullmatch(rf"{code} [0-9a-f]{{64}}\n", record), "Invalid build receipt")
        report("Dry run complete. Only the build number and unsigned SHA-256 crossed runners.")
        return
    apk.require(env["MODE"] == "release", "No release operation allowed during a check")
    if action == "inspect":
        path = channel.receive("unsigned")
        digest = apk.inspect(path, code, signed=False)
        output("digest", digest)
        report(f"### Approve only after reviewing {apk.version(code)} ({code})\n\n"
               f"Source \x60{env['REQUESTED_SHA']}\x60\n\nUnsigned SHA-256 \x60{digest}\x60")
    elif action == "receive":
        apk.require(channel.plan() == (env["REQUESTED_SHA"], code), "Review is stale")
        path = channel.receive("unsigned")
        apk.require(apk.sha(path) == env["APPROVED_DIGEST"], "Reviewed artifact changed")
    elif action == "sign":
        apk.sign(Path("unsigned.apk"), Path("signed.apk"), env["APPROVED_DIGEST"])
    elif action == "verify":
        digest = apk.inspect(Path("signed.apk"), code, signed=True)
        output("digest", digest)
        report(f"Signed {apk.version(code)} ({code}) · SHA-256 \x60{digest}\x60")
    elif action == "publish":
        path = channel.receive("signed")
        apk.require(apk.sha(path) == env["SIGNED_DIGEST"], "Signed artifact changed")
        channel.publish(path, code, env["REQUESTED_SHA"], env["NOTES"].strip())
        report(f"[Verified Latest release]({channel.URL}/tag/{apk.version(code)})")
    else:
        raise ValueError("Unknown command")


if __name__ == "__main__":
    try:
        main(sys.argv[1])
    except Exception:
        if sys.argv[1] == "sign":
            sys.exit("Signing failed. Verify the environment, tool digest and input.")
        raise
