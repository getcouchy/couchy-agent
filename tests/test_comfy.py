"""Loading the pack the way ComfyUI does, with stand-ins for folder_paths and
server: it adds its middleware and routes to PromptServer.instance.app and
writes a pairing code."""

import importlib.util
import os
import sys
import types
import unittest
from unittest import mock

from aiohttp import web

from tests.helpers import Tree

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class LoadTest(unittest.TestCase):
    def setUp(self):
        self.t = Tree()
        os.chmod(self.t.dirs["models"], 0o755)
        fp = types.ModuleType("folder_paths")
        fp.get_input_directory = lambda: self.t.dirs["input"]
        fp.get_output_directory = lambda: self.t.dirs["output"]
        fp.get_temp_directory = lambda: self.t.dirs["temp"]
        fp.get_user_directory = lambda: self.t.dirs["user"]
        fp.models_dir = self.t.dirs["models"]
        m = self.t.dirs["models"]
        fp.folder_names_and_paths = {
            "checkpoints": ([os.path.join(m, "checkpoints")], {".safetensors"}),
            "custom_nodes": ([os.path.join(self.t.base, "custom_nodes")], set()),
        }
        fp.annotated_filepath = lambda name: (name, None)
        srv = types.ModuleType("server")
        self.app = web.Application(middlewares=[])
        srv.PromptServer = types.SimpleNamespace(instance=types.SimpleNamespace(app=self.app))
        self.saved = {k: sys.modules.get(k) for k in ("folder_paths", "server")}
        sys.modules.update(folder_paths=fp, server=srv)

    def tearDown(self):
        self.doCleanups()
        for k, v in self.saved.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v
        for k in [k for k in sys.modules if k.startswith("couchy_agent_pack")]:
            del sys.modules[k]
        self.t.cleanup()

    def load(self):
        spec = importlib.util.spec_from_file_location(
            "couchy_agent_pack", os.path.join(ROOT, "__init__.py"), submodule_search_locations=[ROOT])
        mod = importlib.util.module_from_spec(spec)
        sys.modules["couchy_agent_pack"] = mod
        with self.assertLogs("couchy_agent", "WARNING") as logs:
            spec.loader.exec_module(mod)
        hasher = mod._agent.hasher
        self.addCleanup(lambda: (hasher.stop(), hasher._thread.join(5)))
        return mod, "\n".join(logs.output)

    def test_behind_the_proxy_the_assertion_stands_in_for_lockdown(self):
        secret = self.t.write("shared/assertion.secret", b"00" * 32)
        env = {"COUCHY_AGENT_ASSERTION_SECRET": secret, "COUCHY_AGENT_LOCKDOWN": "1"}
        with mock.patch.dict(os.environ, env):
            mod, text = self.load()
        self.assertEqual(mod._agent.assertion, "enforce")
        self.assertEqual(mod._agent.lockdown, "off")
        self.assertEqual([m.__name__ for m in self.app.middlewares], ["couchy_agent_assertion", "couchy_agent_guard"])
        paths = {r.resource.canonical for r in self.app.router.routes()}
        self.assertIn("/couchy/health", paths)
        self.assertFalse({"/couchy/pair", "/couchy/keys", "/api/couchy/keys/revoke"} & paths)
        self.assertFalse(os.path.exists(os.path.join(self.t.dirs["user"], "couchy-agent", "pairing-code")))
        self.assertNotIn("pairing code", text)

    def test_log_keeps_lockdown_and_pairing(self):
        secret = self.t.write("shared/assertion.secret", b"00" * 32)
        env = {"COUCHY_AGENT_ASSERTION_SECRET": secret, "COUCHY_AGENT_ASSERTION": "log", "COUCHY_AGENT_LOCKDOWN": "1"}
        with mock.patch.dict(os.environ, env):
            mod, text = self.load()
        self.assertEqual([m.__name__ for m in self.app.middlewares],
                         ["couchy_agent_assertion", "couchy_agent_lockdown", "couchy_agent_guard"])
        paths = {r.resource.canonical for r in self.app.router.routes()}
        self.assertTrue({"/couchy/pair", "/couchy/keys", "/couchy/health"} <= paths)
        self.assertIn("pairing code", text)

    def test_loads_as_a_custom_node(self):
        spec = importlib.util.spec_from_file_location(
            "couchy_agent_pack", os.path.join(ROOT, "__init__.py"), submodule_search_locations=[ROOT])
        mod = importlib.util.module_from_spec(spec)
        sys.modules["couchy_agent_pack"] = mod
        with self.assertLogs("couchy_agent", "WARNING") as logs:
            spec.loader.exec_module(mod)
        hasher = mod._agent.hasher
        self.addCleanup(lambda: (hasher.stop(), hasher._thread.join(5)))  # before tearDown removes the tree
        self.assertFalse(hasattr(mod, "NODE_CLASS_MAPPINGS"))  # V3: nodes come from comfy_entrypoint
        self.assertTrue(callable(mod.comfy_entrypoint))
        self.assertEqual(mod._agent.scope_hook, "off")  # this folder_paths has none of the three functions
        self.assertEqual(len(self.app.middlewares), 1)
        paths = {r.resource.canonical for r in self.app.router.routes()}
        self.assertTrue({"/couchy/pair", "/couchy/usage", "/api/couchy/files/adopt", "/couchy/models",
                         "/api/couchy/models/header", "/couchy/models/space"} <= paths)
        self.assertTrue(mod._agent.hasher._thread.daemon)
        self.assertTrue(os.path.exists(os.path.join(self.t.dirs["user"], "couchy-agent", "pairing-code")))
        text = "\n".join(logs.output)
        self.assertIn("pairing code", text)
        self.assertIn("models folder", text)  # 0755: open to other accounts
        self.assertNotIn("output folder", text)
        self.assertIn("scope hook is off", text)


if __name__ == "__main__":
    unittest.main()
