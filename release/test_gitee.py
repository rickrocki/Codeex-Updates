"""Exercise mirroring offline, including a partially uploaded Windows release."""
import hashlib
import io
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gitee


class Mirror(unittest.TestCase):
    def setUp(self):
        self.exe = "Pilot-Windows-v3.10-x64.exe"
        self.digest = hashlib.sha256(b"win").hexdigest()
        self.release = dict(tag_name="windows-v3.10", name="Pilot", body="Notes",
                            draft=False, prerelease=False, assets=[
                                dict(name=self.exe, state="uploaded", id=1,
                                     size=3, digest="sha256:" + self.digest)])

    def test_ssh_input_requires_pinned_script(self):
        digest = hashlib.sha256(Path(gitee.__file__).read_bytes()).hexdigest()
        with patch.object(sys, "argv", ["gitee.py", "--token-stdin"]):
            with patch.object(sys, "stdin", io.StringIO(digest + "\nexample\n")):
                self.assertEqual(gitee.read_token(), "example")
            for text in ("wrong\nexample\n", digest + "\n"):
                with patch.object(sys, "stdin", io.StringIO(text)), self.assertRaises(RuntimeError):
                    gitee.read_token()

    def test_public_download(self):
        with patch.object(gitee.subprocess, "run") as run:
            gitee.github("/assets/123", Path("Pilot.apk"))
            args = run.call_args.args[0]
            self.assertIn("https://api.github.com/repos/rickrocki/Codeex-Updates/releases/assets/123", args)
            self.assertIn("Accept: application/octet-stream", args)
            self.assertIn("--retry", args)

    def test_latest_per_platform(self):
        android = dict(self.release, tag_name="v3.0")
        with patch.object(gitee, "github", side_effect=[android, [
                android, dict(self.release, tag_name="windows-v4.0", prerelease=True),
                dict(self.release, tag_name="windows-v5.0", draft=True),
                self.release, dict(self.release, tag_name="windows-v3.9")]]):
            self.assertEqual(list(gitee.latest()), [android, self.release])

    def test_invalid_metadata(self):
        for change in [dict(draft=True), dict(prerelease=True), dict(tag_name="../exe")]:
            with self.assertRaises(ValueError):
                gitee.plan(dict(self.release, **change))
        self.release["assets"][0]["digest"] = None
        with self.assertRaises(ValueError):
            gitee.plan(self.release)

    @patch.object(gitee, "gitee", return_value=None)
    def test_no_writes_on_hash_mismatch(self, api):
        with patch.object(gitee, "github", side_effect=lambda _, dest: dest.write_bytes(b"bad")):
            with self.assertRaises(ValueError):
                gitee.mirror(self.release)
        api.assert_called_once_with("GET", "/tags/windows-v3.10")

    def test_preview_resume_and_repeat(self):
        uploaded = {}
        state = None

        def api(method, path, data=None, file=None):
            nonlocal state
            if method == "GET":
                return state
            if method == "POST" and file:
                self.assertTrue(state["prerelease"])
                self.assertNotIn(file.name, uploaded)
                if file.name == gitee.WINDOWS and not verify.called:
                    raise TimeoutError()
                uploaded[file.name] = file.read_bytes()
                state["assets"].append(dict(name=file.name))
            elif method == "POST":
                self.assertIsNone(state)
                state = dict(data, assets=[], id=1)
            elif method == "PATCH":
                self.assertEqual(set(uploaded), {self.exe, gitee.WINDOWS})
                state.update(data)
            else:
                self.fail(method)
            return state

        with patch.object(gitee, "gitee", side_effect=api), \
                patch.object(gitee, "verify_partial") as verify, \
                patch.object(gitee, "github", side_effect=lambda _, dest: dest.write_bytes(b"win")):
            with self.assertRaises(TimeoutError):
                gitee.mirror(self.release)
            self.assertTrue(state["prerelease"])
            gitee.mirror(self.release)
            self.assertFalse(state["prerelease"])
            gitee.mirror(self.release)
            self.assertEqual(verify.call_count, 1)
        self.assertEqual(json.loads(uploaded[gitee.WINDOWS]), dict(
            schema=1, tag="windows-v3.10", name=self.exe, size=3, sha256=self.digest))

    def test_android_manifest_is_bound_to_apk(self):
        apk = "Codeex-Pilot-v3.0.apk"
        manifest = dict(schema=1, packageId="app.codeex.mobile", versionName="v3.0",
                        apk=apk, size=3, sha256="0"*64)
        files = {apk: b"apk", gitee.ANDROID: json.dumps(manifest).encode()}
        release = dict(self.release, tag_name="v3.0", assets=[
            dict(name=n, state="uploaded", id=i, size=len(b),
                 digest="sha256:" + hashlib.sha256(b).hexdigest())
            for i, (n, b) in enumerate(files.items())])
        with patch.object(gitee, "gitee", return_value=None) as api, \
                patch.object(gitee, "github", side_effect=lambda _, dest: dest.write_bytes(files[dest.name])):
            with self.assertRaisesRegex(ValueError, "Mismatched"):
                gitee.mirror(release)
            self.assertEqual(api.call_count, 1)


if __name__ == "__main__":
    unittest.main()
