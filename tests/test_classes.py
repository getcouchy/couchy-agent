"""The node class check at PromptQueue.put: the allowlist the proxy writes,
the wrap on the queue, and POST /prompt through the assertion and the guard
into a stand-in for ComfyUI's post_prompt with an on_prompt handler."""
import hashlib
import json
import os
import threading
import unittest

from aiohttp import web
from aiohttp.test_utils import AioHTTPTestCase

from couchy_agent import assertion, classes
from couchy_agent import scope as s
from couchy_agent.routes import Agent, Folders
from couchy_agent.store import Lockout, Store
from tests.helpers import Tree
from tests.test_assertion import NOW, SECRET, claims, sign

STOCK = "CheckpointLoaderSimple\nKSampler\nSaveImage\nKSamplerAdvanced\n"


class Queue:
    """PromptQueue's put, task_done, delete_queue_item and wipe_queue."""

    def __init__(self):
        self.mutex = threading.RLock()
        self.queue = []
        self.currently_running = {}

    def put(self, item):
        self.queue.append(item)

    def task_done(self, item_id, *args, **kwargs):
        self.currently_running.pop(item_id)

    def wipe_queue(self):
        self.queue = []

    def delete_queue_item(self, function):
        return False


def graph(*names):
    return {str(i): {"class_type": n, "inputs": {}} for i, n in enumerate(names, 1)}


class AllowlistTest(unittest.TestCase):
    def setUp(self):
        self.t = Tree()
        self.path = self.t.write("shared/allowed_classes.txt", STOCK.encode())
        self.a = classes.Allowlist(self.path)

    def tearDown(self):
        self.t.cleanup()

    def test_the_list_and_the_couchy_rule(self):
        self.assertEqual(self.a.off_list(graph("KSampler", "SaveImage", "CouchyLoadImage")), set())
        self.assertEqual(self.a.off_list(graph("KSampler", "ExecuteAnything", "Couch")), {"ExecuteAnything", "Couch"})
        self.assertEqual(self.a.off_list({"1": {"inputs": {}}, "2": "x"}), {"None"})
        self.assertEqual(self.a.off_list([]), {"(not a graph)"})

    def test_a_new_list_is_read_again(self):
        self.assertEqual(self.a.off_list(graph("VAEDecode")), {"VAEDecode"})
        self.t.write("shared/allowed_classes.txt", (STOCK + "VAEDecode\n").encode())
        self.assertEqual(self.a.off_list(graph("VAEDecode")), set())
        # Same size, new inode: a rename over the file, as the proxy writes it.
        tmp = self.t.write("shared/next.txt", (STOCK + "VAEEncode\n").encode())
        os.replace(tmp, self.path)
        self.assertEqual(self.a.off_list(graph("VAEEncode")), set())
        self.assertEqual(self.a.off_list(graph("VAEDecode")), {"VAEDecode"})

    def test_a_name_keeps_the_spaces_at_its_ends(self):
        # COU-2044: only the line ending is dropped, \n or \r\n.
        self.t.write("shared/allowed_classes.txt", b"LayerUtility: If \n Spaced\r\nKSampler\r\n\n   \n")
        self.assertEqual(self.a.names(), frozenset({"LayerUtility: If ", " Spaced", "KSampler"}))
        self.assertEqual(self.a.off_list(graph("LayerUtility: If ", " Spaced", "KSampler")), set())
        self.assertEqual(self.a.off_list(graph("LayerUtility: If", "Spaced")), {"LayerUtility: If", "Spaced"})

    def test_no_list_allows_only_couchy(self):
        os.remove(self.path)
        with self.assertLogs("couchy_agent", "WARNING"):
            self.assertEqual(self.a.off_list(graph("KSampler", "CouchySaveImage")), {"KSampler"})


class PutTest(unittest.TestCase):
    def setUp(self):
        self.t = Tree()
        self.allow = classes.Allowlist(self.t.write("shared/allowed_classes.txt", STOCK.encode()))
        self.runners = classes.RunnerPrompts()
        self.q = Queue()

    def tearDown(self):
        self.t.cleanup()

    def watch(self, enforce=True):
        s.watch_queue(self.q, s.Scopes(), before_put=classes.put_check(self.allow, self.runners, enforce))

    def test_a_runner_prompt_off_the_list_is_not_queued(self):
        self.watch()
        self.runners.add("p1")
        with self.assertLogs("couchy_agent", "WARNING"), self.assertRaises(classes.Refused) as e:
            self.q.put((0, "p1", graph("KSampler", "ExecuteAnything"), {}, [], {}))
        self.assertEqual(e.exception.classes, ["ExecuteAnything"])
        self.assertEqual(self.q.queue, [])
        self.q.put((1, "p2", graph("ExecuteAnything"), {}, [], {}))  # not a runner prompt
        self.q.put((2, "p1", graph("KSampler"), {}, [], {}))
        self.assertEqual([i[1] for i in self.q.queue], ["p2", "p1"])

    def test_a_class_ending_in_a_space_is_checked_as_written(self):
        self.t.write("shared/allowed_classes.txt", (STOCK + "LayerUtility: If \n").encode())
        self.watch()
        self.runners.add("p1")
        self.q.put((0, "p1", graph("KSampler", "LayerUtility: If "), {}, [], {}))
        self.assertEqual(len(self.q.queue), 1)
        self.runners.add("p2")
        with self.assertLogs("couchy_agent", "WARNING"), self.assertRaises(classes.Refused) as e:
            self.q.put((1, "p2", graph("LayerUtility: If"), {}, [], {}))
        self.assertEqual(e.exception.classes, ["LayerUtility: If"])
        self.assertEqual(len(self.q.queue), 1)

    def test_one_post_ending_leaves_the_other_marked(self):
        self.runners.add("p1")
        self.runners.add("p1")
        self.runners.discard("p1")
        self.assertIn("p1", self.runners)
        self.runners.discard("p1")
        self.assertNotIn("p1", self.runners)

    def test_log_mode_queues_and_logs(self):
        self.watch(enforce=False)
        self.runners.add("p1")
        with self.assertLogs("couchy_agent", "WARNING") as logs:
            self.q.put((0, "p1", graph("ExecuteAnything"), {}, [], {}))
        self.assertIn("ExecuteAnything", logs.output[0])
        self.assertEqual(len(self.q.queue), 1)


class PromptTest(AioHTTPTestCase):
    """POST /prompt: the assertion's middleware, the agent's guard, and a
    post_prompt that runs an on_prompt handler before it queues."""
    mode = assertion.ENFORCE

    async def get_application(self):
        self.t = Tree()
        secret = self.t.write("shared/assertion.secret", SECRET.hex().encode())
        self.allow = self.t.write("shared/allowed_classes.txt", STOCK.encode())
        self.agent = Agent(Store(self.t.dirs["user"]), Folders(self.t.dirs), Lockout())
        self.agent.verifier = assertion.Verifier(secret, clock=lambda: NOW)
        self.agent.assertion = self.mode
        self.queue = Queue()
        s.watch_queue(self.queue, self.agent.scopes, before_put=classes.put_check(
            classes.Allowlist(self.allow), self.agent.runner_prompts, self.mode == assertion.ENFORCE))
        self.on_prompt = lambda body: body

        async def post_prompt(request):
            body = self.on_prompt(await request.json())  # another pack's on_prompt handler
            prompt_id = body.get("prompt_id") or "comfy-made"
            self.queue.put((0, prompt_id, body["prompt"], body.get("extra_data", {}), [], {}))
            return web.json_response({"prompt_id": prompt_id})

        app = web.Application(middlewares=[assertion.middleware(self.agent.verifier, self.mode),
                                           self.agent.middleware()])
        app.router.add_post("/prompt", post_prompt)
        return app

    async def asyncTearDown(self):
        await super().asyncTearDown()
        self.t.cleanup()

    async def post(self, prompt, profile="couchy-runner", signed=True):
        raw = json.dumps({"prompt": prompt}).encode()
        headers = {}
        if signed:
            over = dict(method="POST", path="/prompt", body=hashlib.sha256(raw).hexdigest(), profile=profile)
            if profile == "admin":
                over.update(kid="", namespace="", mode="", models="")
            headers[assertion.HEADER] = sign(SECRET, claims(**over))
        return await self.client.post("/prompt", data=raw, headers=headers)


class EnforcePromptTest(PromptTest):
    def swap(self, old, new):
        def handler(body):
            for node in body["prompt"].values():
                if node["class_type"] == old:
                    node["class_type"] = new
            return body
        self.on_prompt = handler

    async def test_a_class_swapped_off_the_list_is_refused(self):
        self.swap("KSampler", "ExecuteAnything")
        with self.assertLogs("couchy_agent", "WARNING"):
            r = await self.post(graph("CheckpointLoaderSimple", "KSampler", "SaveImage"))
        self.assertEqual(r.status, 403)
        self.assertIn("ExecuteAnything", await r.text())
        self.assertEqual(self.queue.queue, [])
        self.assertEqual(len(self.agent.runner_prompts._ids), 0)

    async def test_a_handler_that_changes_the_prompt_id_is_still_checked(self):
        def handler(body):
            body["prompt_id"] = "renamed"
            body["prompt"]["1"]["class_type"] = "ExecuteAnything"
            return body
        self.on_prompt = handler
        with self.assertLogs("couchy_agent", "WARNING"):
            r = await self.post(graph("KSampler"))
        self.assertEqual(r.status, 403)
        self.assertEqual(self.queue.queue, [])

    async def test_a_stock_class_replaced_by_its_successor_passes(self):
        self.swap("KSampler", "KSamplerAdvanced")
        r = await self.post(graph("CheckpointLoaderSimple", "KSampler", "SaveImage"))
        self.assertEqual(r.status, 200, await r.text())
        self.assertEqual([n["class_type"] for n in self.queue.queue[0][2].values()],
                         ["CheckpointLoaderSimple", "KSamplerAdvanced", "SaveImage"])
        # The guard gave the prompt an id ComfyUI kept, and forgot it after.
        self.assertNotEqual(self.queue.queue[0][1], "comfy-made")
        self.assertEqual(len(self.agent.runner_prompts._ids), 0)

    async def test_admin_prompts_are_not_checked(self):
        self.swap("KSampler", "ExecuteAnything")
        r = await self.post(graph("KSampler"), profile="admin")
        self.assertEqual(r.status, 200, await r.text())
        self.assertEqual(len(self.queue.queue), 1)


class LogPromptTest(PromptTest):
    mode = assertion.LOG

    async def test_log_mode_queues_and_logs(self):
        with self.assertLogs("couchy_agent", "WARNING") as logs:
            r = await self.post(graph("ExecuteAnything"))
        self.assertEqual(r.status, 200, await r.text())
        self.assertEqual(len(self.queue.queue), 1)
        self.assertTrue(any("ExecuteAnything" in line for line in logs.output))

    async def test_legacy_prompts_are_not_checked(self):
        with self.assertLogs("couchy_agent", "WARNING") as logs:  # log mode notes the missing assertion
            r = await self.post(graph("ExecuteAnything"), signed=False)
        self.assertEqual(r.status, 200, await r.text())
        self.assertEqual(self.queue.queue[0][1], "comfy-made")
        self.assertFalse(any("ExecuteAnything" in line for line in logs.output))
