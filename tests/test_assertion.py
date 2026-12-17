"""The proxy's signed assertion: the vectors shared with the proxy's Go side,
the re-read after a new secret, and the middleware on a stand-in for
ComfyUI's server in enforce and log."""

import base64
import hashlib
import hmac
import json
import os
import time
import unittest

from aiohttp import FormData, web
from aiohttp.test_utils import AioHTTPTestCase

import couchy_agent
from couchy_agent import assertion
from couchy_agent.routes import Agent, Folders
from couchy_agent.store import Lockout, Store
from tests.helpers import Tree

VECTORS = json.load(open(os.path.join(os.path.dirname(__file__), "data", "assertion_vectors.json")))
SECRET = bytes.fromhex(VECTORS["secret"])
NOW = 1700000000
BLOB = "/couchy/models/blob/" + "ab" * 32


def sign(secret, claims):
    """The proxy's Sign: canonical JSON, base64, hex HMAC."""
    payload = json.dumps(claims, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    return base64.b64encode(payload).decode() + "." + hmac.new(secret, payload, hashlib.sha256).hexdigest()


def claims(**over):
    c = {"kid": "k_01", "profile": "couchy-runner", "namespace": "ns_abc", "mode": "rw", "models": "load",
         "rid": "r1", "exp": NOW + 30, "method": "GET", "path": "/"}
    c.update(over)
    return c


class VectorsTest(unittest.TestCase):
    def test_signed_vectors_verify_to_their_claims(self):
        for v in VECTORS["signed"]:
            with self.subTest(v["name"]):
                self.assertEqual(assertion.verify(SECRET, v["header"], NOW), v["claims"])
                self.assertEqual(sign(SECRET, v["claims"]), v["header"])

    def test_verdicts(self):
        for v in VECTORS["verdicts"]:
            with self.subTest(v["name"]):
                if v.get("error"):
                    with self.assertRaises(assertion.Bad) as e:
                        assertion.verify(SECRET, v["header"], v["now"])
                    self.assertEqual(str(e.exception), v["error"])
                else:
                    assertion.verify(SECRET, v["header"], v["now"])

    def test_prompt_vector_body_hash(self):
        v = next(v for v in VECTORS["signed"] if "raw_body" in v)
        self.assertEqual(hashlib.sha256(v["raw_body"].encode()).hexdigest(), v["claims"]["body"])

    def test_health_answers(self):
        for h in VECTORS["health"]:
            self.assertEqual(assertion.health_answer(SECRET, h["nonce"]), h["answer"])

    def test_mode_from_the_environment(self):
        self.assertIsNone(assertion.mode_from({}))
        self.assertIsNone(assertion.mode_from({"COUCHY_AGENT_ASSERTION": "log"}))
        self.assertEqual(assertion.mode_from({"COUCHY_AGENT_ASSERTION_SECRET": "/s"}), "enforce")
        self.assertEqual(assertion.mode_from({"COUCHY_AGENT_ASSERTION_SECRET": "/s", "COUCHY_AGENT_ASSERTION": "LOG"}),
                         "log")
        with self.assertLogs("couchy_agent", "WARNING"):
            self.assertEqual(assertion.mode_from({"COUCHY_AGENT_ASSERTION_SECRET": "/s",
                                                  "COUCHY_AGENT_ASSERTION": "loggy"}), "enforce")


class VerifierTest(unittest.TestCase):
    def setUp(self):
        self.t = Tree()
        self.path = self.t.write("shared/assertion.secret", (SECRET.hex() + "\n").encode())
        self.v = assertion.Verifier(self.path, clock=lambda: NOW)

    def tearDown(self):
        self.t.cleanup()

    def test_a_rotated_secret_verifies_after_one_read(self):
        self.assertEqual(self.v.verify(sign(SECRET, claims()))["kid"], "k_01")
        fresh = os.urandom(32)
        self.t.write("shared/assertion.secret", fresh.hex().encode())
        self.assertEqual(self.v.verify(sign(fresh, claims(kid="k_02")))["kid"], "k_02")
        with self.assertRaises(assertion.Bad) as e:  # the old secret is gone
            self.v.verify(sign(SECRET, claims()))
        self.assertEqual(str(e.exception), "signature")

    def test_no_secret_file_refuses(self):
        os.remove(self.path)
        with self.assertLogs("couchy_agent", "WARNING"), self.assertRaises(assertion.Bad):
            self.v.verify(sign(SECRET, claims()))

    def test_expired_is_not_read_again(self):
        with self.assertRaises(assertion.Bad) as e:
            self.v.verify(sign(SECRET, claims(exp=NOW - 1)))
        self.assertEqual(str(e.exception), "expired")


class _App(AioHTTPTestCase):
    mode = assertion.ENFORCE

    async def get_application(self):
        self.t = Tree()
        self.secret_path = self.t.write("shared/assertion.secret", SECRET.hex().encode())
        self.store = Store(self.t.dirs["user"])
        self.agent = Agent(self.store, Folders(self.t.dirs), Lockout())
        self.agent.verifier = assertion.Verifier(self.secret_path, clock=lambda: NOW)
        self.agent.assertion = self.mode
        self.seen = []

        async def comfy(request):
            self.seen.append(self.agent.grant(request))
            if request.method == "POST":
                await request.read()
            return web.json_response({"ok": True})

        app = web.Application(middlewares=[assertion.middleware(self.agent.verifier, self.mode),
                                           self.agent.middleware()])
        self.agent.add_routes(app.router)
        for path in ("/", "/object_info", "/api/object_info", "/history/x", BLOB, "/api" + BLOB):
            app.router.add_get(path, comfy)
        for path in ("/prompt", "/api/prompt", "/manager/reboot", "/upload/image"):
            app.router.add_post(path, comfy)
        app.router.add_get("/view", comfy)
        return app

    async def asyncTearDown(self):
        await super().asyncTearDown()
        self.t.cleanup()

    def h(self, **over):
        return {assertion.HEADER: sign(SECRET, claims(**over))}


class EnforceTest(_App):
    async def test_comfyui_routes_need_an_assertion(self):
        for method, path in (("GET", "/object_info"), ("GET", "/api/object_info"), ("GET", "/history/x"),
                             ("POST", "/manager/reboot"), ("GET", "/couchy/version"), ("GET", "/")):
            with self.subTest(path):
                with self.assertLogs("couchy_agent", "WARNING"):
                    r = await self.client.request(method, path)
                self.assertEqual(r.status, 401)
        self.assertEqual(self.seen, [])

    async def test_a_bad_or_expired_assertion_is_refused(self):
        for headers in ({assertion.HEADER: "nonsense"}, {assertion.HEADER: sign(b"another secret", claims())},
                        self.h(exp=NOW - 1)):
            with self.assertLogs("couchy_agent", "WARNING"):
                r = await self.client.get("/object_info", headers=headers)
            self.assertEqual(r.status, 401)

    async def test_a_good_assertion_passes_with_its_grant(self):
        r = await self.client.get("/object_info", headers=self.h(mode="ro", models="read"))
        self.assertEqual(r.status, 200)
        self.assertEqual(self.seen, [{"id": "k_01", "namespace": "ns_abc", "mode": "ro", "models": "read",
                                      "profile": "couchy-runner"}])
        r = await self.client.get("/couchy/version", headers=self.h())
        self.assertEqual(r.status, 200)
        self.assertEqual((await r.json())["version"], couchy_agent.__version__)

    async def test_the_comfy_ui_port_has_no_key(self):
        r = await self.client.get("/", headers=self.h(kid="", namespace="", mode="", models="", profile="admin"))
        self.assertEqual(r.status, 200)
        self.assertEqual(self.seen, [None])

    async def test_view_by_profile(self):
        self.t.write("output/couchy/ns_abc/u1/a.png")
        self.t.write("output/couchy/ns_other/u1/b.png")
        self.t.write("output/ComfyUI_0001.png")
        os.symlink(self.t.path("output/couchy/ns_other"), self.t.path("output/renders"))
        self.t.write("input/couchy/ns_other/u1/c.png")
        os.symlink(self.t.path("input"), self.t.path("output/inputs"))
        across = {"filename": "c.png", "subfolder": "inputs/couchy/ns_other/u1", "type": "output"}
        mine = {"filename": "a.png", "subfolder": "couchy/ns_abc/u1", "type": "output"}
        theirs = {"filename": "b.png", "subfolder": "couchy/ns_other/u1", "type": "output"}
        linked = {"filename": "b.png", "subfolder": "renders/u1", "type": "output"}
        plain = {"filename": "ComfyUI_0001.png", "type": "output"}
        admin = dict(kid="", namespace="", mode="", models="", profile="admin")
        for profile, params, status in (
                ("couchy-runner", mine, 200), ("couchy-runner", theirs, 403), ("couchy-runner", linked, 403),
                ("couchy-runner", plain, 403), ("admin", plain, 200), ("admin", mine, 403), ("admin", linked, 403),
                ("admin", across, 403), ("couchy-runner", across, 403), ("admin-key", across, 403),
                ("admin-key", mine, 200), ("admin-key", theirs, 403), ("admin-key", plain, 200)):
            with self.subTest(profile=profile, params=params):
                over = admin if profile == "admin" else dict(profile="admin") if profile == "admin-key" else {}
                if status == 403:
                    with self.assertLogs("couchy_agent", "WARNING"):
                        r = await self.client.get("/view", params=params, headers=self.h(**over))
                else:
                    r = await self.client.get("/view", params=params, headers=self.h(**over))
                self.assertEqual(r.status, status)

    async def test_upload_by_profile(self):
        os.makedirs(self.t.path("input/couchy/ns_other"))
        os.symlink(self.t.path("input/couchy/ns_other"), self.t.path("input/pasted"))
        os.symlink(self.t.path("input"), self.t.path("temp/inputs"))

        def form(subfolder, kind="input"):
            f = FormData()
            f.add_field("image", b"png", filename="up.png", content_type="image/png")
            f.add_field("subfolder", subfolder)
            f.add_field("type", kind)
            return f

        admin = dict(kid="", namespace="", mode="", models="", profile="admin")
        for over, subfolder, status in (
                ({}, "couchy/ns_abc/u1", 200), ({}, "", 403), ({}, "couchy/ns_other", 403), ({}, "pasted", 403),
                (dict(mode="ro"), "couchy/ns_abc/u1", 403),
                (admin, "", 200), (admin, "couchy/ns_abc", 403), (admin, "pasted", 403),
                (admin, "temp:inputs/couchy/ns_other", 403), ({}, "temp:inputs/couchy/ns_other", 403)):
            kind, _, subfolder = subfolder.rpartition(":") if ":" in subfolder else ("input", "", subfolder)
            with self.subTest(over=over, subfolder=subfolder, kind=kind):
                h = self.h(method="POST", path="/upload/image", **over)
                if status == 403:
                    with self.assertLogs("couchy_agent", "WARNING"):
                        r = await self.client.post("/upload/image", data=form(subfolder, kind), headers=h)
                else:
                    r = await self.client.post("/upload/image", data=form(subfolder, kind), headers=h)
                self.assertEqual(r.status, status)

    async def test_health_needs_no_assertion(self):
        for h in VECTORS["health"]:
            r = await self.client.get("/couchy/health", headers={assertion.NONCE_HEADER: h["nonce"]})
            self.assertEqual(r.status, 200)
            self.assertEqual(await r.text(), h["answer"])
        r = await self.client.get("/couchy/health")
        self.assertEqual(r.status, 400)

    async def test_health_answers_under_a_new_secret(self):
        fresh = os.urandom(32)
        self.t.write("shared/assertion.secret", fresh.hex().encode())
        nonce = os.urandom(16).hex()
        r = await self.client.get("/couchy/health", headers={assertion.NONCE_HEADER: nonce})
        self.assertEqual(await r.text(), assertion.health_answer(fresh, nonce))

    async def test_health_refuses_a_nonce_the_probe_never_sends(self):
        # The answer is an HMAC under the assertions' secret: a nonce that is
        # an assertion's claims would come back as their signature.
        claims = json.dumps({"kid": "x", "profile": "couchy-runner", "namespace": "ns_victim", "mode": "rw", "exp": int(time.time()) + 30})
        for nonce in (claims, "00ff", "00112233445566778899AABBCCDDEEFF", "00112233445566778899aabbccddeeff00"):
            with self.subTest(nonce=nonce):
                r = await self.client.get("/couchy/health", headers={assertion.NONCE_HEADER: nonce})
                self.assertEqual(r.status, 400)

    async def test_ticket_only_on_the_model_blob_route(self):
        ticket = dict(kid="", namespace="", mode="", models="", profile="ticket")
        for path in (BLOB, "/api" + BLOB):
            r = await self.client.get(path, headers=self.h(**ticket))
            self.assertEqual(r.status, 200, path)
        with self.assertLogs("couchy_agent", "WARNING"):
            r = await self.client.get("/object_info", headers=self.h(**ticket))
        self.assertEqual(r.status, 401)
        with self.assertLogs("couchy_agent", "WARNING"):
            r = await self.client.post("/prompt", data=b"{}", headers=self.h(**ticket, body=hashlib.sha256(b"{}").hexdigest()))
        self.assertEqual(r.status, 401)

    async def test_prompt_body_hash(self):
        v = next(v for v in VECTORS["signed"] if "raw_body" in v)
        raw = v["raw_body"].encode()
        good = self.h(method="POST", path="/api/prompt", body=hashlib.sha256(raw).hexdigest())
        r = await self.client.post("/api/prompt", data=raw, headers=good)
        self.assertEqual(r.status, 200)
        with self.assertLogs("couchy_agent", "WARNING"):
            r = await self.client.post("/api/prompt", data=raw.replace(b"KSampler", b"KSamplerX"), headers=good)
        self.assertEqual(r.status, 401)
        with self.assertLogs("couchy_agent", "WARNING"):  # a prompt with no body hash
            r = await self.client.post("/prompt", data=raw, headers=self.h(method="POST", path="/prompt"))
        self.assertEqual(r.status, 401)

    async def test_prompt_keeps_couchy_by(self):
        raw = json.dumps({"prompt": {}, "extra_data": {"couchy_by": "u_1"}}).encode()
        r = await self.client.post("/prompt", data=raw, headers=self.h(body=hashlib.sha256(raw).hexdigest()))
        self.assertEqual(r.status, 200)

    async def test_keys_json_is_not_read_and_pair_and_keys_are_gone(self):
        code = self.store.mint_code_if_none()
        paired = self.store.redeem(code, "x")
        with self.assertLogs("couchy_agent", "WARNING"):
            r = await self.client.get("/couchy/version", headers={"Authorization": "Couchy-Agent " + paired["key"]})
        self.assertEqual(r.status, 401)
        for path in ("/couchy/pair", "/couchy/keys", "/api/couchy/keys/revoke"):
            r = await self.client.post(path, json={}, headers=self.h())
            self.assertIn(r.status, (404, 405), path)
        self.assertTrue(self.agent.paired())


class LogTest(_App):
    mode = assertion.LOG

    async def test_log_lets_it_on_and_logs_one_line(self):
        with self.assertLogs("couchy_agent", "WARNING") as logs:
            r = await self.client.get("/object_info")
        self.assertEqual(r.status, 200)
        self.assertEqual(len(logs.output), 1)
        self.assertIn("would refuse GET /object_info (missing)", logs.output[0])

    async def test_log_falls_back_to_keys_json(self):
        code = self.store.mint_code_if_none()
        paired = self.store.redeem(code, "x")
        with self.assertLogs("couchy_agent", "WARNING"):
            r = await self.client.get("/couchy/version", headers={"Authorization": "Couchy-Agent " + paired["key"]})
        self.assertEqual(r.status, 200)
        r = await self.client.get("/object_info", headers=self.h(kid="k_09"))
        self.assertEqual(self.seen[-1]["id"], "k_09")
        with self.assertLogs("couchy_agent", "WARNING"):
            r = await self.client.post("/couchy/pair", json={"code": "nope"})
        self.assertNotIn(r.status, (404, 405))


if __name__ == "__main__":
    unittest.main()
