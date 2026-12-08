"""Offline tests for scripts/bricklink.py. Run: python3 -m unittest discover tests"""
import contextlib
import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True  # keep scripts/ free of __pycache__
SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "bricklink.py"

CRED_ENV = ("BRICKLINK_CONSUMER_KEY", "BRICKLINK_CONSUMER_SECRET", "BRICKLINK_TOKEN_VALUE", "BRICKLINK_TOKEN_SECRET")
DIR_ENV = ("BRICKLINK_SKILL_CONFIG_DIR", "OPENCLAW_STATE_DIR", "OPENCLAW_WORKSPACE", "BRICKLINK_WORKSPACE")


def load_script():
    spec = importlib.util.spec_from_file_location("bricklink_under_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses look the module up by name
    spec.loader.exec_module(module)
    return module


bl = load_script()


class FakeResponse:
    def __init__(self, payload, content_type="application/json"):
        self._raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        self.headers = {"Content-Type": content_type}

    def read(self):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class Sandbox(unittest.TestCase):
    """Each test gets its own HOME and working folder, with no BrickLink env vars."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = self.root / "home"
        self.work = self.root / "work"
        self.home.mkdir()
        self.work.mkdir()
        env = {k: v for k, v in os.environ.items() if k not in CRED_ENV + DIR_ENV}
        env.update({"HOME": str(self.home), "PWD": str(self.work)})
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        # The sandbox lives in the system temp folder, which the script allows; give the
        # script another temp folder so paths in the sandbox count as outside.
        fake_tmp = self.root / "tmp"
        fake_tmp.mkdir()
        for target in ("_temp_dir", "tempfile.gettempdir"):
            p = mock.patch.object(bl if target == "_temp_dir" else bl.tempfile, target.split(".")[-1], lambda: fake_tmp)
            p.start()
            self.addCleanup(p.stop)
        old_cwd = os.getcwd()
        os.chdir(self.work)
        self.addCleanup(os.chdir, old_cwd)

    def put(self, folder, name="config.json", content=None):
        folder.mkdir(parents=True, exist_ok=True)
        f = folder / name
        f.write_text(content if content is not None else json.dumps({"oauth": {
            "consumer_key": "ck", "consumer_secret": "cs", "token_value": "tv", "token_secret": "ts"}}))
        f.chmod(0o600)
        return f

    def run_cli(self, *argv, response=None, error=None):
        """Run main() with a faked BrickLink; returns (exit code, stdout, stderr, requests)."""
        requests = []

        def fake_urlopen(req, timeout=None):
            requests.append(req)
            if error is not None:
                raise error
            return FakeResponse(response if response is not None else {"meta": {"code": 200}, "data": {}})

        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(sys, "argv", ["bricklink.py", *argv]), \
                mock.patch("urllib.request.urlopen", fake_urlopen), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = bl.main()
            except SystemExit as e:
                code = e.code
        return code, out.getvalue(), err.getvalue(), requests


class OAuthTest(unittest.TestCase):
    def test_rfc5849_example_signature(self):
        # RFC 5849 section 1.2
        sig = bl._oauth_signature(
            "GET",
            "http://photos.example.net/photos?file=vacation.jpg&size=original",
            [("file", "vacation.jpg"), ("size", "original")],
            {
                "oauth_consumer_key": "dpf43f3p2l4k3l03",
                "oauth_token": "nnch734d00sl2jdk",
                "oauth_signature_method": "HMAC-SHA1",
                "oauth_timestamp": "137131202",
                "oauth_nonce": "chapoH",
            },
            "kd94hf93k423kf44",
            "pfkkdhi9sl3r4s00",
        )
        self.assertEqual(sig, "MdpQcU8iPSUjWoN/UDMsK2sui9I=")

    def test_nonce_is_alphanumeric(self):
        n = bl._nonce()
        self.assertEqual(len(n), 16)
        self.assertTrue(n.isalnum())


class ConfigDirTest(Sandbox):
    def test_default_folder(self):
        self.assertEqual(bl._config_dir(), self.home / ".openclaw" / "bricklink")

    def test_custom_folder_wins(self):
        self.put(self.home / ".openclaw" / "bricklink")
        os.environ["BRICKLINK_SKILL_CONFIG_DIR"] = str(self.root / "custom")
        self.assertEqual(bl._config_dir(), self.root / "custom")

    def test_state_folder_for_new_setups(self):
        os.environ["OPENCLAW_STATE_DIR"] = str(self.root / "state")
        self.assertEqual(bl._config_dir(), self.root / "state" / "bricklink")

    def test_old_default_stays_until_its_files_move(self):
        self.put(self.home / ".openclaw" / "bricklink")
        os.environ["OPENCLAW_STATE_DIR"] = str(self.root / "state")
        self.assertEqual(bl._config_dir(), self.home / ".openclaw" / "bricklink")
        self.put(self.root / "state" / "bricklink")
        self.assertEqual(bl._config_dir(), self.root / "state" / "bricklink")

    def test_pre_1_5_workspace_folder_is_still_read(self):
        legacy = self.home / "clawd" / "bricklink"
        self.put(legacy)
        self.assertEqual(bl._config_dir(), legacy)
        self.put(self.home / ".openclaw" / "bricklink")  # once moved, the new folder wins
        self.assertEqual(bl._config_dir(), self.home / ".openclaw" / "bricklink")

    def test_workspace_found_from_the_script_location(self):
        ws = self.root / "custom-ws"
        script = ws / "skills" / "bricklink" / "scripts" / "bricklink.py"
        script.parent.mkdir(parents=True)
        self.put(ws / "bricklink")
        with mock.patch.object(bl, "__file__", str(script)):
            self.assertEqual(bl._config_dir(), ws / "bricklink")

    def test_openclaw_workspace_env(self):
        ws = self.root / "ws"
        self.put(ws / "bricklink", "invoice-template.html", "<style>x</style>")
        os.environ["OPENCLAW_WORKSPACE"] = str(ws)
        self.assertEqual(bl._config_dir(), ws / "bricklink")


class CredentialsTest(Sandbox):
    def test_config_file(self):
        self.put(self.home / ".openclaw" / "bricklink")
        self.assertEqual(bl.load_creds(), bl.Creds("ck", "cs", "tv", "ts"))

    def test_flat_keys_and_env_override_per_value(self):
        self.put(self.home / ".openclaw" / "bricklink", content=json.dumps(
            {"consumerKey": "ck", "consumerSecret": "cs", "tokenValue": "tv", "tokenSecret": "ts"}))
        os.environ["BRICKLINK_TOKEN_VALUE"] = "from-env"
        self.assertEqual(bl.load_creds(), bl.Creds("ck", "cs", "from-env", "ts"))

    def test_env_only(self):
        for i, k in enumerate(CRED_ENV):
            os.environ[k] = f"v{i}"
        self.assertEqual(bl.load_creds(), bl.Creds("v0", "v1", "v2", "v3"))

    def test_missing_credentials_is_a_json_error(self):
        code, out, err, reqs = self.run_cli("get-colors")
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out)["error"]["code"], "missing_credentials")
        self.assertIn("BRICKLINK_TOKEN_SECRET", err)
        self.assertEqual(reqs, [])

    def test_broken_config_is_reported(self):
        self.put(self.home / ".openclaw" / "bricklink", content="{not json")
        code, out, _, _ = self.run_cli("get-colors")
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out)["error"]["code"], "invalid_config")

    def test_world_readable_config_warns(self):
        f = self.put(self.home / ".openclaw" / "bricklink")
        f.chmod(0o644)
        _, _, err, _ = self.run_cli("get-colors")
        self.assertIn("chmod 600", err)


class ApiTest(Sandbox):
    def setUp(self):
        super().setUp()
        self.put(self.home / ".openclaw" / "bricklink")

    def test_success_prints_response(self):
        payload = {"meta": {"code": 200, "message": "OK"}, "data": {"color_id": 11, "color_name": "Black"}}
        code, out, _, reqs = self.run_cli("get-color", "11", response=payload)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), payload)
        req = reqs[0]
        self.assertEqual(req.full_url, "https://api.bricklink.com/api/store/v1/colors/11")
        self.assertTrue(req.get_header("Authorization").startswith("OAuth "))
        self.assertIn('oauth_consumer_key="ck"', req.get_header("Authorization"))
        self.assertTrue(req.get_header("User-agent").startswith("bricklink-skill/"))

    def test_meta_error_with_http_200_fails(self):
        payload = {"meta": {"code": 401, "message": "TOKEN_IP_MISMATCHED", "description": "consumer: X IP: 1.2.3.4"}}
        code, out, err, _ = self.run_cli("get-orders", response=payload)
        self.assertEqual(code, 1)
        e = json.loads(out)
        self.assertEqual(e["error"]["code"], 401)
        self.assertEqual(e["error"]["message"], "TOKEN_IP_MISMATCHED")
        self.assertEqual(e["response"], payload)
        self.assertIn("TOKEN_IP_MISMATCHED", err)

    def test_http_error(self):
        body = io.BytesIO(json.dumps({"meta": {"code": 404, "message": "RESOURCE_NOT_FOUND"}}).encode())
        error = urllib.error.HTTPError("https://api.bricklink.com/x", 404, "Not Found", {}, body)
        code, out, _, _ = self.run_cli("get-order", "1", error=error)
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out)["error"]["message"], "RESOURCE_NOT_FOUND")

    def test_network_error(self):
        code, out, _, _ = self.run_cli("get-colors", error=urllib.error.URLError("no route"))
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out)["error"]["code"], "network_error")

    def test_status_filters(self):
        _, _, _, reqs = self.run_cli("get-orders", "--direction", "in", "--exclude-status", "purged,completed",
                                     "--include-status", "paid", "--filed", "false")
        self.assertEqual(reqs[0].full_url, "https://api.bricklink.com/api/store/v1/orders"
                         "?direction=in&status=paid%2C-purged%2C-completed&filed=false")

    def test_create_inventory_requires_fields(self):
        code, out, _, reqs = self.run_cli("create-inventory", "--item-type", "PART", "--item-no", "3001")
        self.assertEqual(code, 1)
        self.assertIn("color_id", json.loads(out)["error"]["message"])
        self.assertEqual(reqs, [])

    def test_create_inventory_body(self):
        code, _, _, reqs = self.run_cli("create-inventory", "--item-type", "PART", "--item-no", "3001",
                                        "--color-id", "11", "--quantity", "10", "--unit-price", "0.12",
                                        "--new-or-used", "N", "--is-stock-room", "true")
        self.assertEqual(code, 0)
        self.assertEqual(reqs[0].get_method(), "POST")
        self.assertEqual(json.loads(reqs[0].data), {
            "item": {"type": "PART", "no": "3001"}, "color_id": 11, "quantity": 10,
            "unit_price": "0.12", "new_or_used": "N", "is_stock_room": True})

    def test_update_order_needs_a_change(self):
        code, out, _, reqs = self.run_cli("update-order", "123")
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out)["error"]["code"], "invalid_input")
        self.assertEqual(reqs, [])


class FilesTest(Sandbox):
    def setUp(self):
        super().setUp()
        self.put(self.home / ".openclaw" / "bricklink")

    def test_batch_file_outside_allowed_folders_is_refused(self):
        outside = self.home / "lots.json"
        outside.write_text("[]")
        code, out, _, reqs = self.run_cli("create-inventory", "--file", str(outside))
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out)["error"]["code"], "path_not_allowed")
        self.assertEqual(reqs, [])

    def test_batch_file_unknown_keys(self):
        f = self.work / "lots.json"
        f.write_text(json.dumps([{"item": {"type": "PART", "no": "3001"}, "colour": 11}]))
        code, out, _, _ = self.run_cli("create-inventory", "--file", str(f))
        self.assertEqual(code, 1)
        self.assertIn("colour", json.loads(out)["error"]["message"])

    def test_batch_file_posts_array(self):
        lots = [{"item": {"type": "PART", "no": "3001"}, "color_id": 11, "quantity": 1,
                 "unit_price": "0.10", "new_or_used": "U"}]
        f = self.work / "lots.json"
        f.write_text(json.dumps(lots))
        code, _, _, reqs = self.run_cli("create-inventory", "--file", "lots.json")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(reqs[0].data), lots)

    def test_invoice_html(self):
        order = {"meta": {"code": 200}, "data": {
            "order_id": 42, "status": "PAID", "store_name": "Brick <Store>", "seller_name": "me",
            "date_ordered": "2026-03-05T10:00:00.000Z", "buyer_email": "b@example.com",
            "cost": {"currency_code": "EUR", "subtotal": "1.00", "shipping": "2.00", "final_total": "3.00"},
            "payment": {"status": "Received", "method": "PayPal"},
            "shipping": {"address": {"name": {"full": "Bea Buyer"}, "address1": "Street 1", "city": "Wien",
                                     "postal_code": "1010", "country_code": "AT"}}}}
        items = {"meta": {"code": 200}, "data": [[{
            "item": {"no": "3001", "name": "Brick 2 x 4", "type": "PART"}, "color_name": "Black",
            "new_or_used": "N", "quantity": 2, "unit_price_final": "0.50", "description": "clean"}]]}
        responses = iter([order, items])
        out_file = self.work / "invoice.html"

        def fake_urlopen(req, timeout=None):
            return FakeResponse(next(responses))

        stdout = io.StringIO()
        with mock.patch.object(sys, "argv", ["bricklink.py", "order-invoice-html", "42", "--out", str(out_file)]), \
                mock.patch("urllib.request.urlopen", fake_urlopen), contextlib.redirect_stdout(stdout):
            self.assertEqual(bl.main(), 0)
        self.assertEqual(stdout.getvalue().strip(), str(out_file))
        html = out_file.read_text()
        self.assertIn("March 5, 2026", html)
        self.assertIn("Brick &lt;Store&gt;", html)
        self.assertIn(">clean</div>", html)
        self.assertIn("€1.00", html)

    def test_html_out_outside_allowed_folders_is_refused(self):
        code, out, _, reqs = self.run_cli("order-detail-html", "42", "--out", str(self.home / "x.html"),
                                          response={"meta": {"code": 200}, "data": {}})
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out)["error"]["code"], "path_not_allowed")


if __name__ == "__main__":
    unittest.main()
