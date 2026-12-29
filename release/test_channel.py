"""Offline channel tests with synthetic metadata. No key access, signing or network."""
from contextlib import chdir
import io
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
import apk
import channel
import run


class Guards(unittest.TestCase):
    def test_build_uses_only_pinned_checkout_and_sdk(self):
        with TemporaryDirectory() as tmp, chdir(tmp), patch.dict(os.environ, ANDROID_HOME=tmp, MODE="check"):
            platform = Path(tmp) / "platforms/android-36/android.jar"
            platform.parent.mkdir(parents=True)
            platform.touch()
            digest = "a" * 64
            with (patch.object(run.subprocess, "run") as compile_client,
                  patch.object(apk, "fetch", side_effect=AssertionError("Unexpected APK download")),
                  patch.object(apk, "inspect", return_value=digest) as inspect,
                  patch.object(run, "report")):
                run.build(632)
            compile_client.assert_called_once_with(
                [sys.executable, "-B", "client/android/build_codeex.py", "--unsigned",
                 "--build", "632", "--output", "unsigned.apk", "--fetch-tools",
                 "--build-tools", apk.TOOLS, "--android-jar", platform], check=True)
            inspect.assert_called_once_with(Path("unsigned.apk"), 632, signed=False)
            self.assertEqual(Path("check.txt").read_text(), f"632 {digest}\n")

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
        for name in ("v1.1", "v1.42"):
            with self.assertRaises(ValueError):
                channel.check_tags([{"ref": "refs/tags/" + name}], 613)

    def test_pilot_transition(self):
        for code, tag, label, file in [
            (622, "v1.10", "Codeex", "Codeex-v1.10.apk"),
            (623, "v2.0", "Pilot", "Codeex-Pilot-v2.0.apk"),
            (624, "v2.1", "Pilot", "Codeex-Pilot-v2.1.apk"),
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
