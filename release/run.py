"""Trusted Actions entry points. Invoke with python3 -I -B from the repository root."""
import os
from pathlib import Path
import re
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import apk
import channel

env = os.environ
BASE = "https://github.com/WNLUO/dsh-mobile-plugin/releases/download/app-v0.5.183/ai-hub-android.apk"
BASE_SHA = "cf8d4ee06335ea65262e3f28d79d339c4b4a9c5ce4bed6d4c4bab13700a0e1d1"


def report(message):
    print(message)
    with open(env["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as out:
        print(message, file=out)


def output(key, value):
    with open(env["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
        print(f"{key}={value}", file=out)


def build(code):
    apk.fetch(BASE, Path("base.apk"), BASE_SHA)
    platform = Path(env["ANDROID_HOME"]) / "platforms/android-36/android.jar"
    if not platform.is_file():
        subprocess.run(["sdkmanager", "platforms;android-36"], check=True)
    apk.require(platform.is_file(), "Missing Android SDK Platform 36")
    subprocess.run(["python3", "-B", "client/android/build_codeex.py", "--unsigned", "--base", "base.apk",
                    "--build", str(code), "--output", "unsigned.apk", "--fetch-tools",
                    "--build-tools", apk.TOOLS, "--android-jar", platform], check=True)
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
