"""Moves over HTTP: the grant, a rename on one disk, a copy across disks
checked by its hash, each refusal, the file already there, a restart in the
middle, and the index knowing the new path at once."""

import asyncio
import hashlib
import os
import unittest

from aiohttp import web
from aiohttp.test_utils import AioHTTPTestCase

from couchy_agent import models
from couchy_agent.config import Config
from couchy_agent.hashing import Hasher, Index
from couchy_agent.models_routes import ModelsRoutes
from couchy_agent.moves import Moves, move_id
from couchy_agent.routes import Agent, Folders
from couchy_agent.store import Lockout, Store
from tests.helpers import Tree


def sha(data):
    return hashlib.sha256(data).hexdigest()


def auth(key):
    return {"Authorization": f"Couchy-Agent {key}"}


class MovesTest(AioHTTPTestCase):
    async def get_application(self):
        self.t = Tree()
        self.store = Store(self.t.dirs["user"])
        self.config = Config(self.store)
        self.config.set(reserveBytes=0)
        m = self.t.dirs["models"]
        layout = {**models.LAYOUT, "misc": ["misc"]}
        self.locations = models.Locations({f: [os.path.join(m, d) for d in dirs] for f, dirs in layout.items()},
                                          lambda: {}, m)
        self.index = Index(self.store)
        self.hasher = Hasher(self.locations, self.index)
        self.moves = self.new_moves()
        self.routes = ModelsRoutes(self.locations, self.index, self.hasher, moves=self.moves)
        self.agent = Agent(self.store, Folders(self.t.dirs), Lockout(), models=self.routes)
        app = web.Application(middlewares=[self.agent.middleware()])
        self.agent.add_routes(app.router)
        return app

    def new_moves(self, other_disk=()):
        """Moves whose folders under other_disk sit on a second device."""
        moves = Moves(self.locations, self.hasher, self.config, chunk=4)
        if other_disk:
            real = os.stat
            for d in other_disk:
                os.makedirs(self.t.path(d), exist_ok=True)

            def dev(path):
                path = os.path.realpath(path)
                far = any(path.startswith(os.path.realpath(self.t.path(d))) for d in other_disk)
                return real(path).st_dev + (1 if far else 0)

            moves._dev = dev
        return moves

    async def asyncTearDown(self):
        await self.moves.close()
        await super().asyncTearDown()
        self.t.cleanup()

    # Helpers -------------------------------------------------------------------

    async def key(self, grant="write"):
        code = self.store.mint_code(models=grant)
        r = await self.client.post("/couchy/pair", json={"code": code, "label": "prod"})
        return (await r.json())["key"]

    def hashed(self, rel, data):
        self.t.write(rel, data)
        self.hasher.scan(force=True)
        while self.hasher.step():
            pass

    def ask(self, data, path="qwen/vl_7b.safetensors", folder="misc", to="text_encoders", **more):
        return {"sha256": sha(data), "location": "host", "folder": folder, "path": path, "to": to, **more}

    async def check(self, key, *asks):
        r = await self.client.post("/couchy/models/moves/check", json={"moves": list(asks)}, headers=auth(key))
        self.assertEqual(r.status, 200, await r.text())
        return (await r.json())["moves"]

    async def move(self, key, ask):
        r = await self.client.post("/couchy/models/moves", json=ask, headers=auth(key))
        self.assertEqual(r.status, 200, await r.text())
        mid = (await r.json())["id"]
        for _ in range(200):
            r = await self.client.get(f"/api/couchy/models/moves/{mid}", headers=auth(key))
            out = await r.json()
            if out["state"] != "running":
                return out
            await asyncio.sleep(0.01)
        self.fail(f"move {mid} didn't finish: {out}")

    def read(self, rel):
        with open(self.t.path(rel), "rb") as f:
            return f.read()

    # The grant -------------------------------------------------------------------

    async def test_only_a_write_key_checks_or_moves(self):
        data = b"weights"
        self.hashed("models/misc/qwen/vl_7b.safetensors", data)
        for grant in ("read", "load"):
            key = await self.key(grant)
            for method, route, body in (("post", "/couchy/models/moves/check", {"moves": [self.ask(data)]}),
                                        ("post", "/couchy/models/moves", self.ask(data)),
                                        ("get", "/couchy/models/moves/move_x", None)):
                r = await getattr(self.client, method)(route, json=body, headers=auth(key))
                self.assertEqual(r.status, 403, route)
                self.assertEqual((await r.json())["error"], f"this key's models grant is {grant}; this needs write")
        self.assertTrue(self.t.exists("models/misc/qwen/vl_7b.safetensors"))

    async def test_a_bad_ask_is_a_400(self):
        key = await self.key()
        for ask in ({"sha256": "x", "folder": "misc", "path": "a", "to": "loras"},
                    self.ask(b"d", to="nowhere"), self.ask(b"d", to="misc"), self.ask(b"d", path=None),
                    self.ask(b"d", location="nas")):
            r = await self.client.post("/couchy/models/moves", json=ask, headers=auth(key))
            self.assertEqual(r.status, 400, ask)
        r = await self.client.post("/couchy/models/moves/check", json={"moves": [self.ask(b"d")] * 501},
                                   headers=auth(key))
        self.assertEqual(r.status, 400)
        r = await self.client.get("/couchy/models/moves/move_nope", headers=auth(key))
        self.assertEqual(r.status, 404)

    # One disk ----------------------------------------------------------------------

    async def test_a_move_on_one_disk_renames_and_keeps_the_hash(self):
        key = await self.key()
        data = b"text encoder weights"
        self.hashed("models/misc/qwen/vl_7b.safetensors", data)
        [c] = await self.check(key, self.ask(data))
        self.assertEqual(c, {"state": "ready", "reason": None, "sameDisk": True, "needBytes": 0,
                             "freeBytes": c["freeBytes"]})
        self.assertGreater(c["freeBytes"], 0)
        self.assertTrue(self.t.exists("models/misc/qwen/vl_7b.safetensors"))  # a check changes nothing
        out = await self.move(key, self.ask(data))
        self.assertEqual(out["state"], "done", out)
        self.assertEqual(out["bytesDone"], len(data))
        self.assertFalse(self.t.exists("models/misc/qwen/vl_7b.safetensors"))
        self.assertEqual(self.read("models/text_encoders/qwen/vl_7b.safetensors"), data)
        # Known at its new path at once, with its hash: no re-hash.
        self.assertEqual(self.index.get("host", "text_encoders", "qwen/vl_7b.safetensors")["sha256"], sha(data))
        self.assertIsNone(self.index.get("host", "misc", "qwen/vl_7b.safetensors"))
        r = await self.client.get("/couchy/models?folder=text_encoders", headers=auth(key))
        listed = {(e["path"], e.get("sha256")) for e in (await r.json())["files"]}
        self.assertIn(("qwen/vl_7b.safetensors", sha(data)), listed)

    # Across disks ----------------------------------------------------------------------

    async def test_a_move_across_disks_copies_checks_then_removes(self):
        key = await self.key()
        data = b"0123456789abcdef"
        self.hashed("models/misc/qwen/vl_7b.safetensors", data)
        self.moves = self.routes.moves = self.new_moves(other_disk=("models/text_encoders",))
        [c] = await self.check(key, self.ask(data))
        self.assertEqual((c["state"], c["sameDisk"], c["needBytes"]), ("ready", False, len(data)))
        out = await self.move(key, self.ask(data))
        self.assertEqual(out, {"id": out["id"], "state": "done", "bytesDone": len(data), "bytesTotal": len(data),
                               "reason": None})
        self.assertEqual(self.read("models/text_encoders/qwen/vl_7b.safetensors"), data)
        self.assertFalse(self.t.exists("models/misc/qwen/vl_7b.safetensors"))
        self.assertEqual(self.index.get("host", "text_encoders", "qwen/vl_7b.safetensors")["sha256"], sha(data))
        self.assertEqual(os.listdir(self.t.path(f"models/{models.PARTIAL}")), [])

    async def test_no_room_across_disks(self):
        key = await self.key()
        data = b"weights"
        self.hashed("models/misc/a.safetensors", data)
        self.moves = self.routes.moves = self.new_moves(other_disk=("models/loras",))
        self.config.set(reserveBytes=10 ** 18)
        [c] = await self.check(key, self.ask(data, path="a.safetensors", to="loras"))
        self.assertEqual((c["state"], c["reason"]), ("refused", "no_room"))
        out = await self.move(key, self.ask(data, path="a.safetensors", to="loras"))
        self.assertEqual((out["state"], out["reason"]), ("failed", "no_room"))
        self.assertTrue(self.t.exists("models/misc/a.safetensors"))

    async def test_a_copy_whose_bytes_changed_is_dropped(self):
        key = await self.key()
        data = b"weights!"
        self.hashed("models/misc/a.safetensors", data)
        self.moves = self.routes.moves = self.new_moves(other_disk=("models/loras",))
        real_copy = self.moves._copy

        def corrupt_then_copy(move, plan):
            # Same size and mtime, so the index still holds it; other bytes.
            st = os.stat(plan["real"])
            with open(plan["real"], "r+b") as f:
                f.write(b"X")
            os.utime(plan["real"], ns=(st.st_atime_ns, st.st_mtime_ns))
            real_copy(move, plan)

        self.moves._copy = corrupt_then_copy
        out = await self.move(key, self.ask(data, path="a.safetensors", to="loras"))
        self.assertEqual((out["state"], out["reason"]), ("failed", "changed"))
        self.assertTrue(self.t.exists("models/misc/a.safetensors"))
        self.assertFalse(self.t.exists("models/loras/a.safetensors"))
        self.assertEqual(os.listdir(self.t.path(f"models/{models.PARTIAL}")), [])

    # Refusals ---------------------------------------------------------------------

    async def test_each_refusal_leaves_the_file(self):
        key = await self.key()
        self.hashed("models/misc/a.safetensors", b"aaa")
        self.hashed("models/loras/a.safetensors", b"other")
        self.hashed("models/misc/b.safetensors", b"bbb")
        secret = self.t.write("secret.safetensors", b"s")
        os.symlink(secret, self.t.path("models/misc/link.safetensors"))
        cases = [
            (self.ask(b"aaa", path="a.safetensors", to="loras"), "exists"),
            (self.ask(b"zzz", path="b.safetensors", to="loras"), "changed"),
            (self.ask(b"s", path="link.safetensors", to="loras"), "symlink"),
            (self.ask(b"aaa", path="gone.safetensors", to="loras"), "missing"),
            (self.ask(b"aaa", path="../a.safetensors", to="loras"), "path"),
        ]
        got = await self.check(key, *[a for a, _ in cases])
        self.assertEqual([(c["state"], c["reason"]) for c in got], [("refused", r) for _, r in cases])
        for ask, reason in cases:
            out = await self.move(key, ask)
            self.assertEqual((out["state"], out["reason"]), ("failed", reason), ask)
        self.assertEqual(self.read("models/misc/a.safetensors"), b"aaa")
        self.assertEqual(self.read("models/loras/a.safetensors"), b"other")
        self.assertEqual(self.read("models/misc/b.safetensors"), b"bbb")

    async def test_a_file_changed_since_it_was_read_is_left(self):
        key = await self.key()
        self.hashed("models/misc/a.safetensors", b"aaa")
        self.t.write("models/misc/a.safetensors", b"changed!")  # not hashed again yet
        [c] = await self.check(key, self.ask(b"aaa", path="a.safetensors", to="loras"))
        self.assertEqual((c["state"], c["reason"]), ("refused", "changed"))
        out = await self.move(key, self.ask(b"aaa", path="a.safetensors", to="loras"))
        self.assertEqual(out["reason"], "changed")
        self.assertEqual(self.read("models/misc/a.safetensors"), b"changed!")

    # Already there --------------------------------------------------------------------

    async def test_the_same_file_there_only_removes_the_old_copy(self):
        key = await self.key()
        self.hashed("models/misc/a.safetensors", b"same")
        self.hashed("models/loras/a.safetensors", b"same")
        [c] = await self.check(key, self.ask(b"same", path="a.safetensors", to="loras"))
        self.assertEqual((c["state"], c["reason"], c["needBytes"]), ("there", None, 0))
        out = await self.move(key, self.ask(b"same", path="a.safetensors", to="loras"))
        self.assertEqual(out["state"], "done", out)
        self.assertFalse(self.t.exists("models/misc/a.safetensors"))
        self.assertEqual(self.read("models/loras/a.safetensors"), b"same")

    # A restart -------------------------------------------------------------------------

    async def test_asked_again_after_a_restart_it_carries_on_from_the_partial_file(self):
        key = await self.key()
        data = b"0123456789abcdefghij"
        self.hashed("models/misc/a.safetensors", data)
        ask = self.ask(data, path="a.safetensors", to="loras")
        mid = move_id(ask["sha256"], "host", "misc", "a.safetensors", "loras")
        # The agent stopped half way through the copy.
        os.makedirs(self.t.path(f"models/{models.PARTIAL}"), exist_ok=True)
        with open(self.t.path(f"models/{models.PARTIAL}/{mid}"), "wb") as f:
            f.write(data[:8])
        self.moves = self.routes.moves = self.new_moves(other_disk=("models/loras",))
        with self.assertLogs("couchy_agent.models", "INFO") as logs:
            out = await self.move(key, ask)
        self.assertEqual(out["id"], mid)
        self.assertEqual(out["state"], "done", out)
        self.assertTrue(any("model move resuming" in line for line in logs.output))
        self.assertEqual(self.read("models/loras/a.safetensors"), data)
        self.assertFalse(self.t.exists("models/misc/a.safetensors"))

    async def test_a_restart_between_the_copy_and_the_delete_removes_the_old_copy(self):
        key = await self.key()
        data = b"weights"
        self.hashed("models/misc/a.safetensors", data)
        # The copy was placed and indexed; the agent stopped before the delete.
        self.hashed("models/loras/a.safetensors", data)
        self.moves = self.routes.moves = self.new_moves(other_disk=("models/loras",))
        out = await self.move(key, self.ask(data, path="a.safetensors", to="loras"))
        self.assertEqual(out["state"], "done", out)
        self.assertFalse(self.t.exists("models/misc/a.safetensors"))
        self.assertEqual(self.read("models/loras/a.safetensors"), data)

    async def test_the_same_ask_answers_the_same_id(self):
        key = await self.key()
        data = b"weights"
        self.hashed("models/misc/a.safetensors", data)
        ask = self.ask(data, path="a.safetensors", to="loras")
        first = await self.move(key, ask)
        r = await self.client.post("/couchy/models/moves", json=ask, headers=auth(key))
        self.assertEqual((await r.json())["id"], first["id"])


if __name__ == "__main__":
    unittest.main()
