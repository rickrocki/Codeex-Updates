"""Exercise mirroring offline, including a partially uploaded Windows release."""
from contextlib import nullcontext
import hashlib
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gitee


class Mirror(unittest.TestCase):
    def setUp(self):
        routes = patch.object(gitee, "routes", side_effect=lambda: nullcontext([1000]))
        routes.start()
        self.addCleanup(routes.stop)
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
            run.return_value.returncode = 0
            run.return_value.stdout = "206 512 0.34"
            url = gitee.public_url("v3.1", "app.apk")
            self.assertEqual(url, "https://github.com/rickrocki/Codeex-Updates/releases/download/v3.1/app.apk")
            self.assertEqual(gitee.transfer(1234, url, 512), .34)
            args = run.call_args.args[0]
            self.assertIn("http://127.0.0.1:1234", args)
            self.assertIn("0-511", args)
            run.return_value.stdout = "200 512 0.3"
            self.assertIsNone(gitee.transfer(1234, url, 512))

    @patch.object(gitee, "TOKEN", "example+/=&", create=True)
    @patch.object(gitee.http.client, "HTTPSConnection")
    def test_release_and_preview_use_authenticated_reads(self, connect):
        conn = connect.return_value
        response = conn.getresponse.return_value
        for suffix, status in [("/tags/v3.7", 404), ("/123", 200)]:
            response.status = status
            response.read.return_value = b'{"id":123}'
            result = gitee.gitee("GET", suffix)
            self.assertEqual(result, None if status == 404 else {"id": 123})
            connect.assert_called_with("gitee.com", timeout=180)
            method, path, body, _ = conn.request.call_args.args
            self.assertEqual(method, "GET")
            self.assertEqual(path, f"/api/v5/repos/{gitee.TARGET}/releases{suffix}"
                             "?access_token=example%2B%2F%3D%26")
            self.assertIsNone(body)
        self.assertEqual(conn.close.call_count, 2)

    @patch.object(gitee, "TOKEN", "secret-example", create=True)
    @patch.object(gitee.http.client, "HTTPSConnection")
    def test_limit_is_not_a_missing_tag_and_errors_do_not_disclose_credentials(self, connect):
        conn = connect.return_value
        response = conn.getresponse.return_value
        for status, body, limited in [
            (403, b"403 Forbidden (Rate Limit Exceeded)", True),
            (429, b"", True), (403, b"access denied", False), (302, b"", False)
        ]:
            response.status = status
            response.read.return_value = body + b" secret-example"
            with self.assertRaises(RuntimeError) as error:
                gitee.mirror(self.release)
            self.assertEqual(isinstance(error.exception, gitee.GiteeRateLimit), limited)
            self.assertNotIn("secret-example", str(error.exception))
            self.assertNotIn("access_token", str(error.exception))
        self.assertEqual(conn.request.call_count, 4)
        self.assertTrue(all(call.args[0] == "GET" for call in conn.request.call_args_list))

    def test_rank_and_failover(self):
        ports = [1000, 1001, 1002]
        asset = self.release["assets"][0]
        with patch.object(gitee, "transfer", side_effect=lambda p, *_: {1000: 2, 1001: None, 1002: .4}[p]):
            ranked = gitee.rank(ports, "windows-v3.10", asset)
        self.assertEqual(ranked, [1002, 1000])
        def get(port, url, size, path):
            path.write_bytes(b"bad" if port == 1002 else b"win")
            return .5
        with TemporaryDirectory() as tmp, patch.object(gitee, "transfer", side_effect=get):
            target = Path(tmp) / self.exe
            gitee.download(ranked, "windows-v3.10", asset, target)
            self.assertEqual(target.read_bytes(), b"win")
            self.assertEqual(ranked, [1000, 1002])
        with patch.object(gitee, "transfer", return_value=None):
            with self.assertRaises(RuntimeError):
                gitee.rank(ports, "windows-v3.10", asset)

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
        with patch.object(gitee, "transfer", side_effect=lambda *args: args[3].write_bytes(b"bad") if len(args)>3 else 1):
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
                patch.object(gitee, "transfer", side_effect=lambda *args: args[3].write_bytes(b"win") if len(args)>3 else 1):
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
                patch.object(gitee, "transfer", side_effect=lambda *args: args[3].write_bytes(files[args[3].name]) if len(args)>3 else 1):
            with self.assertRaisesRegex(ValueError, "Mismatched"):
                gitee.mirror(release)
            self.assertEqual(api.call_count, 1)


if __name__ == "__main__":
    unittest.main()
