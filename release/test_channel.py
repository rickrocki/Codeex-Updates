"""Offline channel tests with synthetic metadata. No key access, signing or network."""
from contextlib import chdir
import io
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import call, patch
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
import apk
import channel
import run


class Guards(unittest.TestCase):
    def test_sdk_manager_is_resolved_from_sdk_root(self):
        with TemporaryDirectory() as tmp, patch.dict(os.environ, ANDROID_HOME=tmp):
            manager = Path(tmp) / "cmdline-tools/latest/bin/sdkmanager"
            platform = Path(tmp) / "platforms/android-35/android.jar"
            aapt = Path(tmp) / "build-tools/35.0.0/aapt"
            for file in (manager, platform, aapt):
                file.parent.mkdir(parents=True)
            manager.touch()
            platform.touch()
            with patch.object(run.subprocess, "run", side_effect=lambda *args, **kwargs: aapt.touch()) as install:
                run.ensure_sdk()
                run.ensure_sdk()
            install.assert_called_once_with([manager, "build-tools;35.0.0"], check=True)

    def test_build_uses_only_pinned_checkout_and_sdk(self):
        with TemporaryDirectory() as tmp, chdir(tmp), patch.dict(os.environ, ANDROID_HOME=tmp, MODE="check"):
            for name in ("platforms/android-35/android.jar", "build-tools/35.0.0/aapt"):
                file = Path(tmp) / name
                file.parent.mkdir(parents=True)
                file.touch()
            project = Path("client/android-native")
            unsigned = project / "app/build/outputs/apk/release/app-release-unsigned.apk"
            unsigned.parent.mkdir(parents=True)
            unsigned.write_bytes(b"native")
            digest = "a" * 64
            with (patch.object(run.subprocess, "run") as compile_client,
                  patch.object(apk, "fetch", side_effect=AssertionError("Unexpected APK download")),
                  patch.object(apk, "inspect", return_value=digest) as inspect,
                  patch.object(run, "report")):
                run.build(645)
            self.assertEqual(compile_client.call_args_list, [
                call(["./gradlew", "--no-daemon", "-PpilotBuild=645", ":app:testDebugUnitTest",
                      ":app:lintDebug", ":app:assembleRelease"], cwd=project, check=True),
                call([sys.executable, "-I", "-B", "verify.py", "--variant", "release", "--reports"],
                     cwd=project, check=True)])
            inspect.assert_called_once_with(Path("unsigned.apk"), 645, signed=False)
            self.assertEqual(Path("unsigned.apk").read_bytes(), b"native")
            self.assertEqual(Path("check.txt").read_text(), f"645 {digest}\n")

    def test_native_runtime(self):
        good = {"classes.dex": b"dex\nLcom/dsh/mobile/MainActivity;rickrocki/Codeex-Updates",
                "assets/licenses/NOTICE.txt": b"licenses"}
        good.update({f"lib/{abi}/libandroidx.graphics.path.so": b"library" for abi in apk.NATIVE_ABIS})
        def verify(entries, code=645):
            with zipfile.ZipFile(io.BytesIO(), "w") as archive:
                for name, value in entries.items():
                    archive.writestr(name, value)
                apk.native_contents(archive, code)
        verify(good)
        current = good | {"classes.dex": good["classes.dex"].replace(
            b"rickrocki/Codeex-Updates", b"sinsimito/codeex-updates")}
        verify(current, 646)
        with self.assertRaises(ValueError):
            verify(current, 645)
        with self.assertRaises(ValueError):
            verify(good, 646)
        with self.assertRaises(ValueError):
            verify(current | {"classes.dex": current["classes.dex"] + b"rickrocki/Codeex-Updates"}, 646)
        for entry in (apk.BUNDLE, "classes2.dex", "assets/main.js", "lib/x86/libhermes.so"):
            with self.assertRaises(ValueError):
                verify(good | {entry: b"extra"})
        for entry in good:
            with self.assertRaises(ValueError):
                verify({k: v for k, v in good.items() if k != entry})
        with self.assertRaises(ValueError):
            verify(good | {"classes.dex": good["classes.dex"] + b"Lcom/facebook/react/"})

    def test_authorization(self):
        for uid, username in channel.PERMITTED.items():
            env = dict(GITHUB_REPOSITORY=channel.REPO, GITHUB_REPOSITORY_ID="1506479516",
                       GITHUB_EVENT_NAME="workflow_dispatch", GITHUB_REF="refs/heads/main",
                       GITHUB_ACTOR_ID=uid, GITHUB_ACTOR=username, GITHUB_TRIGGERING_ACTOR=username,
                       GITHUB_RUN_ATTEMPT="1", MODE="release", DISTRIBUTION="true",
                       REQUESTED_SHA="a"*40, NOTES="版本更新")
            channel.authorize(env)
            for bad in [dict(GITHUB_REF="refs/tags/main"), dict(GITHUB_REF="refs/heads/feature"),
                        dict(GITHUB_ACTOR_ID="0"), dict(GITHUB_TRIGGERING_ACTOR="outside"),
                        dict(GITHUB_RUN_ATTEMPT="2"), dict(GITHUB_EVENT_NAME="pull_request_target"),
                        dict(DISTRIBUTION="false"), dict(REQUESTED_SHA=""), dict(NOTES=""),
                        dict(NOTES="😄"*2049), dict(MODE="publish"), dict(GITHUB_REPOSITORY_ID="0")]:
                with self.subTest(bad=list(bad)), self.assertRaises(ValueError):
                    channel.authorize(env | bad)

    def test_versions_and_reuse(self):
        self.assertEqual(apk.version(612), "v1.0")
        self.assertEqual(apk.version(613), "v1.1")
        for code in (611, 2100000000, 613.0, "613"):
            with self.assertRaises(ValueError):
                apk.version(code)
        channel.check_tags([{"ref": "refs/tags/v1.0"}], 613)
        channel.check_tags([{"ref": "refs/tags/v2.21"}], 645)
        channel.check_tags([{"ref": "refs/tags/v3.0"}], 646)
        for name in ("v3.0", "v3.1", "v2.22"):
            with self.assertRaises(ValueError):
                channel.check_tags([{"ref": "refs/tags/" + name}], 645)
        for name in ("v1.1", "v1.42"):
            with self.assertRaises(ValueError):
                channel.check_tags([{"ref": "refs/tags/" + name}], 613)

    def test_pilot_transition(self):
        for code, tag, label, file in [
            (622, "v1.10", "Codeex", "Codeex-v1.10.apk"),
            (623, "v2.0", "Pilot", "Codeex-Pilot-v2.0.apk"),
            (624, "v2.1", "Pilot", "Codeex-Pilot-v2.1.apk"),
            (644, "v2.21", "Pilot", "Codeex-Pilot-v2.21.apk"),
            (645, "v3.0", "Pilot", "Codeex-Pilot-v3.0.apk"),
            (646, "v3.1", "Pilot", "Codeex-Pilot-v3.1.apk"),
        ]:
            self.assertEqual(apk.version(code), tag)
            self.assertEqual(apk.app_name(code), label)
            self.assertEqual(apk.filename(code), file)
            refs = [{"ref": "refs/tags/" + tag}]
            channel.check_tags(refs, code + 1)
            with self.assertRaises(ValueError):
                channel.check_tags(refs, code)

    def test_signer(self):
        good = ("Verified using v2 scheme (APK Signature Scheme v2): true\n"
                "Verified using v3 scheme (APK Signature Scheme v3): true\n"
                "Number of signers: 1\nV3.0 Signer: certificate SHA-256 digest: " + apk.PIN)
        apk.check_signature(good)
        for error in (good.replace("true", "false"), good.replace(apk.PIN, "1"*64),
                      good.replace("signers: 1", "signers: 2"), ""):
            with self.assertRaises(ValueError):
                apk.check_signature(error)

    def test_handoff(self):
        with TemporaryDirectory() as tmp:
            for member in ("../unsigned.apk", "unexpected", "unsigned.apk"):
                data = io.BytesIO()
                with zipfile.ZipFile(data, "w") as archive:
                    archive.writestr(member, b"sample")
                path = Path(tmp) / "result"
                if member == "unsigned.apk":
                    channel.unpack(data.getvalue(), "unsigned.apk", path)
                    self.assertEqual(path.read_bytes(), b"sample")
                else:
                    with self.assertRaises(ValueError):
                        channel.unpack(data.getvalue(), "unsigned.apk", path)

    def test_no_publish_on_stale_commit(self):
        with patch.object(channel, "plan", return_value=("b"*40, 613)), patch.object(channel, "api") as api:
            with self.assertRaises(ValueError):
                channel.publish(None, 613, "a"*40, "update")
            api.assert_not_called()

    def test_draft(self):
        for corrupt in (False, True):
            with self.subTest(corrupt=corrupt), TemporaryDirectory() as tmp, chdir(tmp):
                self.simulate(corrupt)

    def test_pilot_draft(self):
        with TemporaryDirectory() as tmp, chdir(tmp):
            self.simulate(False, 623)
        with TemporaryDirectory() as tmp, chdir(tmp):
            self.simulate(False, 645)

    def simulate(self, corrupt, code=613):
        draft = {}
        writes = []

        def fake(endpoint, method="GET", data=None, asset=None):
            if method != "GET":
                writes.append(method)
            if asset:
                row = dict(name=asset.name, state="uploaded", size=asset.stat().st_size,
                           digest="sha256:" + apk.sha(asset))
                draft["assets"].append(row)
                return row
            if method == "POST":
                draft.update(data, id=123, assets=[])
            elif method == "PATCH":
                self.assertEqual(endpoint, "repos/rickrocki/Codeex-Updates/releases/123")
                draft.update(data)
            elif corrupt:
                draft["assets"][0]["digest"] = "sha256:" + "0"*64
            return draft

        source = Path("sample")
        source.write_bytes(b"synthetic test data")
        commit = "a"*40
        with (patch.dict(os.environ, {"GITHUB_SHA": "b"*40}),
              patch.object(channel, "plan", return_value=(commit, code)),
              patch.object(channel, "api", side_effect=fake),
              patch.object(apk, "inspect", return_value=apk.sha(source))):
            if corrupt:
                with self.assertRaises(ValueError):
                    channel.publish(source, code, commit, "更新")
                self.assertTrue(draft["draft"])
                self.assertNotIn("PATCH", writes)
            else:
                channel.publish(source, code, commit, "更新")
                self.assertEqual(writes, ["POST", "POST", "POST", "PATCH"])
                self.assertEqual(draft["make_latest"], "true")
                self.assertIn(f"https://github.com/{channel.SOURCE}/blob/main/docs/windows-distribution.md", draft["body"])
                self.assertNotIn("/tag/v1.0", draft["body"])
                self.assertNotIn("/tag/windows-v", draft["body"])
                self.assertEqual(json.loads(Path(channel.FEED).read_bytes())["versionCode"], code)


if __name__ == "__main__":
    unittest.main()
