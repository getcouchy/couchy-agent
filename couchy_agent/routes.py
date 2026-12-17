"""The agent's HTTP side: /couchy/* routes and the middleware that guards
ComfyUI's own routes. Needs aiohttp (ComfyUI ships it) but not ComfyUI: the
caller passes a Folders, which comfy.py fills from folder_paths.
"""

import asyncio
import functools
import json
import logging
import os
import uuid

from aiohttp import web

from . import __version__, assertion, classes, files, guard, perms
from . import scope as scope_mod
from .store import DEFAULT_MODELS, MODELS_GRANTS, Lockout, models_rank

log = logging.getLogger("couchy_agent")

AUTH_SCHEME = "Couchy-Agent"
# For deployments where a token proxy in front of ComfyUI already uses
# Authorization: the key may come in this header instead.
KEY_HEADER = "X-Couchy-Agent-Key"

# couchyforms-helper's file routes, switched off once this server is paired.
OLD_FILE_ROUTES = ("/comfyform/files", "/comfyform/files/delete")

UPLOAD_ROUTES = ("/upload/image", "/upload/mask")

# A prompt sent with an rw key but no extra_data.couchy gets a namespace
# scope (scope.py), so the API's runs keep working until it sends scopes.
NAMESPACE_SCOPES = True

# Where the /prompt guard leaves the prompt id it bound a scope to.
_BOUND = web.RequestKey("couchy_agent_prompt_id", str) if hasattr(web, "RequestKey") else "couchy_agent_prompt_id"
_RUNNER = web.RequestKey("couchy_agent_runner_prompt", str) if hasattr(web, "RequestKey") else "couchy_agent_runner_prompt"


class Folders:
    """Where ComfyUI keeps things. dirs: name -> path for input, output,
    temp, user and models. annotated(name) -> (name, dir or None) as
    folder_paths.annotated_filepath does."""

    def __init__(self, dirs, annotated=None):
        self._dirs = dirs
        self.annotated = annotated or (lambda name: (name, None))

    def all(self):
        """The folders now; read each time, since ComfyUI can change them."""
        return self._dirs() if callable(self._dirs) else self._dirs

    def by_type(self, kind, default):
        if kind not in ("input", "output", "temp"):
            kind = default
        return self.all()[kind]


def _error(status, text):
    return web.json_response({"error": text}, status=status)


def _strip_api(path):
    return path[4:] if path.startswith("/api/") else path


def request_key(request):
    auth = request.headers.get("Authorization", "")
    scheme, _, value = auth.partition(" ")
    if scheme == AUTH_SCHEME and value.strip():
        return value.strip()
    return request.headers.get(KEY_HEADER, "").strip() or None


def _client(request):
    return request.remote or "unknown"


class Agent:
    def __init__(self, store, folders, lockout=None, models=None):
        self.store = store
        self.folders = folders
        self.lockout = lockout or Lockout()
        self.models = models  # models_routes.ModelsRoutes, or None

    # Set by comfy.py: "on" once the scope hook is installed, the nodes'
    # version once they're registered, and what to call once paired.
    scope_hook = "off"
    lockdown = "off"
    node_version = None
    on_paired = None
    # Set by comfy.py when the environment names the proxy's assertion
    # secret: an assertion.Verifier, and "enforce" or "log".
    verifier = None
    assertion = None

    @property
    def enforced(self):
        """True behind the proxy with its assertion enforced: keys.json is
        not read, and pair and keys are not served."""
        return self.assertion == assertion.ENFORCE

    @functools.cached_property
    def runner_prompts(self):
        """Ids of the couchy-runner prompts being posted (classes.py)."""
        return classes.RunnerPrompts()

    @functools.cached_property
    def scopes(self):
        """Run scopes by prompt id (scope.py)."""
        return scope_mod.Scopes()

    def grant(self, request):
        """The caller's grant: from the assertion the proxy signed when the
        middleware verified one, else from keys.json, unless the assertion
        is enforced, when keys.json is not read."""
        claims = request.get(assertion.CLAIMS)
        if claims is not None:
            return assertion.grant(claims)
        if self.enforced:
            return None
        return self.store.authenticate(request_key(request))

    def paired(self):
        """Behind an enforcing proxy the server is paired through it."""
        return self.enforced or self.store.paired()

    # Routes ----------------------------------------------------------------

    def add_routes(self, router, files=True):
        """files=False (store mode) leaves out the namespaced file routes.
        Behind an enforcing proxy, pair and keys are the proxy's."""
        keys = not self.enforced
        for prefix in ("", "/api"):
            if keys:
                router.add_post(prefix + "/couchy/pair", self.pair)
            if self.verifier is not None:
                router.add_get(prefix + assertion.HEALTH, assertion.health_handler(self.verifier))
            router.add_get(prefix + "/couchy/version", self.version)
            if files:
                router.add_get(prefix + "/couchy/usage", self.usage)
                router.add_get(prefix + "/couchy/files", self.list_files)
                router.add_post(prefix + "/couchy/files/delete", self.delete)
                router.add_post(prefix + "/couchy/files/adopt", self.adopt)
                router.add_post(prefix + "/couchy/files/move-owner", self.move_owner)
            if keys:
                router.add_get(prefix + "/couchy/keys", self.list_keys)
                router.add_post(prefix + "/couchy/keys", self.mint_key)
                router.add_post(prefix + "/couchy/keys/revoke", self.revoke_key)
        if self.models is not None:
            self.models.add_routes(router, self._need)

    def _need(self, request, write=False):
        g = self.grant(request)
        if g is None:
            raise web.HTTPUnauthorized(
                text=json.dumps({"error": "send Authorization: Couchy-Agent <key>"}),
                content_type="application/json",
                headers={"WWW-Authenticate": AUTH_SCHEME},
            )
        if write and g["mode"] != "rw":
            log.warning("couchy-agent: refused a write with read-only key %s (%s %s)", g["id"], request.method, request.path)
            raise web.HTTPForbidden(text=json.dumps({"error": "this key is read-only"}), content_type="application/json")
        return g

    async def _body(self, request):
        try:
            body = await request.json()
        except ValueError:
            raise web.HTTPBadRequest(text="the body must be JSON")
        if not isinstance(body, dict):
            raise web.HTTPBadRequest(text="the body must be an object")
        return body

    def _folder(self, kind):
        if kind not in files.NS_FOLDERS:
            raise web.HTTPBadRequest(text=f"folder must be one of {', '.join(files.NS_FOLDERS)}")
        return self.folders.all()[kind]

    def _owner(self, owner, name="owner"):
        if not files.valid_id(owner):
            raise web.HTTPBadRequest(text=f"{name} must be a Couchy user id or lab")
        return owner

    async def pair(self, request):
        client = _client(request)
        wait = self.lockout.check(client)
        if wait is not None:
            return _error(429, f"too many tries; wait {wait} seconds")
        body = await self._body(request)
        result = await asyncio.to_thread(self.store.redeem, body.get("code"), body.get("label", ""))
        if result is None:
            self.lockout.fail(client)
            return _error(403, "that code is wrong, used or expired")
        self.lockout.succeed(client)
        log.info("couchy-agent: paired namespace %s (%s)", result["namespace"], body.get("label", ""))
        if self.on_paired is not None:
            self.on_paired()
        return web.json_response(result)

    async def version(self, request):
        # Any paired key, ro and models: none included. Cheap on purpose (no
        # folder walks): the API reads it on every runtime check. Keyed even
        # outside lockdown, so an open network doesn't learn the version.
        # models is the calling key's models grant (none, read or write), so
        # Couchy can say a key can't fetch models before it tries one.
        g = self._need(request)
        return web.json_response({"version": __version__, "nodes": self.node_version,
                                  "lockdown": self.lockdown, "scope_hook": self.scope_hook,
                                  "models": g["models"]})

    async def usage(self, request):
        g = self._need(request)
        dirs = self.folders.all()
        out = await asyncio.to_thread(files.usage, dirs, g["namespace"])
        out = {"namespace": g["namespace"], "folders": out, "permissions": perms.permissions(dirs),
               "scope_hook": self.scope_hook, "nodes": self.node_version, "lockdown": self.lockdown,
               "models": g["models"]}
        return web.json_response(out)

    async def list_files(self, request):
        g = self._need(request)
        q = request.query
        root = self._folder(q.get("folder", ""))
        owner = self._owner(q.get("owner", ""))
        try:
            limit = int(q.get("limit", str(files.MAX_LIMIT)))
        except ValueError:
            raise web.HTTPBadRequest(text="limit must be a number")
        out = await asyncio.to_thread(files.list_files, root, g["namespace"], owner, q.get("after", ""), limit)
        return web.json_response(out)

    async def delete(self, request):
        g = self._need(request, write=True)
        body = await self._body(request)
        root = self._folder(body.get("folder", ""))
        ns = g["namespace"]
        if "olderThan" in body:
            older = body["olderThan"]
            if not isinstance(older, (int, float)) or isinstance(older, bool) or older < 0:
                raise web.HTTPBadRequest(text="olderThan is seconds, 0 or more")
            return web.json_response(await asyncio.to_thread(files.delete_older, root, ns, older))
        if "owner" in body:
            owner = self._owner(body["owner"])
            return web.json_response(await asyncio.to_thread(files.delete_owner, root, ns, owner))
        listed = body.get("files")
        if not isinstance(listed, list) or not all(isinstance(f, dict) for f in listed):
            raise web.HTTPBadRequest(text="send files, a list of {subfolder, filename}; owner; or olderThan")
        return web.json_response(await asyncio.to_thread(files.delete_files, root, ns, listed))

    async def adopt(self, request):
        g = self._need(request, write=True)
        body = await self._body(request)
        out = await asyncio.to_thread(
            files.adopt, self.folders.all(), g["namespace"], body.get("from"), body.get("owner"), body.get("runId"))
        return web.json_response(out)

    async def move_owner(self, request):
        g = self._need(request, write=True)
        body = await self._body(request)
        src = self._owner(body.get("from"), "from")
        dst = self._owner(body.get("to"), "to")
        if src == dst:
            raise web.HTTPBadRequest(text="from and to are the same owner")
        out = await asyncio.to_thread(files.move_owner, self.folders.all(), g["namespace"], src, dst)
        return web.json_response(out)

    async def list_keys(self, request):
        g = self._need(request)
        return web.json_response({"keys": self.store.list_keys(g["namespace"])})

    async def mint_key(self, request):
        g = self._need(request, write=True)
        body = await self._body(request)
        mode = body.get("mode", "ro")
        if mode not in ("rw", "ro"):
            raise web.HTTPBadRequest(text="mode must be rw or ro")
        # The models grant is no higher than the minter's: by default read,
        # or the minter's own when that is lower.
        mine = g.get("models", DEFAULT_MODELS)
        models = body.get("models", min(DEFAULT_MODELS, mine, key=models_rank))
        if models not in MODELS_GRANTS:
            raise web.HTTPBadRequest(text="models must be none, read, load or write")
        if models_rank(models) > models_rank(mine):
            log.warning("couchy-agent: refused minting a models %s key with key %s (models %s)", models, g["id"], mine)
            raise web.HTTPForbidden(text=json.dumps({"error": f"this key's models grant is {mine}; a key it mints can't have more"}),
                                    content_type="application/json")
        out = await asyncio.to_thread(self.store.mint_key, g["namespace"], mode, body.get("label", ""), models)
        log.info("couchy-agent: minted %s key %s (models %s) for %s", mode, out["id"], models, g["namespace"])
        return web.json_response(out)

    async def revoke_key(self, request):
        g = self._need(request, write=True)
        body = await self._body(request)
        kid = body.get("id")
        if kid == g["id"]:
            raise web.HTTPBadRequest(text="a key can't revoke itself")
        ok = await asyncio.to_thread(self.store.revoke_key, g["namespace"], kid)
        return web.json_response({"revoked": ok})

    # The guard on ComfyUI's routes ------------------------------------------

    def middleware(self):
        @web.middleware
        async def couchy_agent_guard(request, handler):
            refusal = await self.check(request)
            if refusal is not None:
                return refusal
            prompt_id = request.get(_BOUND)
            runner = request.get(_RUNNER)
            if prompt_id is None and runner is None:
                return await handler(request)
            queued = False
            mark = classes.RUNNER_POST.set(True) if runner is not None else None
            try:
                response = await handler(request)
                queued = response.status == 200
                return response
            except classes.Refused as e:  # at PromptQueue.put (scope.watch_queue)
                return _error(403, str(e))
            finally:
                if runner is not None:
                    classes.RUNNER_POST.reset(mark)
                    self.runner_prompts.discard(runner)
                if prompt_id is not None and not queued:  # ComfyUI refused the prompt: it will never run
                    self.scopes.drop(prompt_id)

        return couchy_agent_guard

    def _refuse(self, request, status, text):
        g = self.grant(request)
        log.warning("couchy-agent: refused %s %s (%s, key %s)", request.method, request.path, text,
                    g["id"] if g else "none")
        return _error(status, text)

    async def check(self, request):
        """None to let the request through, else the response refusing it."""
        path = _strip_api(request.path)
        method = request.method
        if method == "GET" and path == "/view":
            return self._check_view(request)
        if method == "POST" and path in UPLOAD_ROUTES:
            return await self._check_upload(request, path)
        if method == "POST" and path == "/prompt":
            return await self._check_prompt(request)
        if path in OLD_FILE_ROUTES and self.paired():
            return _error(410, "this server is paired with Couchy: its files are reached through /couchy/ now")
        return None

    def _read_target(self, filename, subfolder, kind):
        """The namespace a /view-style reference lands in, or None."""
        name, base = self.folders.annotated(filename or "")
        root = base or self.folders.by_type(kind, "output")
        return guard.target_namespace(root, subfolder or "")

    def _profile(self, request):
        """The profile the proxy's assertion names; "" without one."""
        claims = request.get(assertion.CLAIMS)
        return claims.get("profile", "") if claims is not None else ""

    def _resolved_read(self, filename, subfolder, kind):
        """The namespace the file a /view-style reference names really is
        in, or None outside couchy/."""
        name, base = self.folders.annotated(filename or "")
        root = base or self.folders.by_type(kind, "output")
        return guard.resolved_namespace(root, subfolder or "", os.path.basename(name or ""), roots=self._roots())

    def _roots(self):
        """Every type root: a resolved path in any root's couchy/ is in a
        namespace, whichever root the request named."""
        dirs = self.folders.all()
        return tuple(dirs[k] for k in ("input", "output", "temp") if dirs.get(k))

    def _check_view(self, request):
        q = request.rel_url.query
        profile = self._profile(request)
        if profile in guard.RESOLVED:
            ns = self._resolved_read(q.get("filename", ""), q.get("subfolder", ""), q.get("type", "output"))
            if not guard.allows_resolved(profile, self.grant(request), ns):
                return self._refuse(request, 403, "that file is outside what this key can read")
            return None
        if files.TOP not in q.get("subfolder", "").lower():
            return None  # the fast path: nothing outside couchy/ is slowed
        ns = self._read_target(q.get("filename", ""), q.get("subfolder", ""), q.get("type", "output"))
        if ns is None:
            return None
        if not guard.allows_read(self.grant(request), ns):
            return self._refuse(request, 403, "that file is in a Couchy namespace this key can't read")
        return None

    async def _check_upload(self, request, path):
        try:
            post = await request.post()  # aiohttp keeps it for the handler
        except Exception:
            return None  # let ComfyUI answer a bad body itself
        image = post.get("image")
        filename = getattr(image, "filename", "") or ""
        subfolder = post.get("subfolder", "")
        if not isinstance(subfolder, str):
            subfolder = ""
        target = os.path.dirname(os.path.join(os.path.normpath(subfolder) if subfolder else "", filename))
        profile = self._profile(request)
        if profile in guard.RESOLVED:
            root = self.folders.by_type(post.get("type"), "input")
            if not guard.allows_resolved(profile, self.grant(request), guard.resolved_namespace(root, target, roots=self._roots()), write=True):
                return self._refuse(request, 403, "uploads outside what this key can write are refused")
        elif files.TOP in (subfolder + filename).lower():
            root = self.folders.by_type(post.get("type"), "input")
            ns = guard.target_namespace(root, target)
            if ns is not None and not guard.allows_write(self.grant(request), ns):
                return self._refuse(request, 403, "uploads into a Couchy namespace need its read-write key")
        if path == "/upload/mask":
            try:
                ref = json.loads(post.get("original_ref") or "{}")
            except (TypeError, ValueError):
                return None
            if isinstance(ref, dict) and profile in guard.RESOLVED:
                ns = self._resolved_read(ref.get("filename", ""), ref.get("subfolder", ""), ref.get("type", "output"))
                if not guard.allows_resolved(profile, self.grant(request), ns):
                    return self._refuse(request, 403, "that file is outside what this key can read")
            elif isinstance(ref, dict):
                ns = self._read_target(ref.get("filename", ""), ref.get("subfolder", ""), ref.get("type", "output"))
                if ns is not None and not guard.allows_read(self.grant(request), ns):
                    return self._refuse(request, 403, "that file is in a Couchy namespace this key can't read")
        return None

    async def _check_prompt(self, request):
        try:
            body = await request.json()  # aiohttp keeps the body for the handler
        except Exception:
            return None
        if not isinstance(body, dict):
            return None
        g = self.grant(request)
        prompt = body.get("prompt")
        refused = guard.prompt_refusal(prompt, g)
        if refused:
            return self._refuse(request, 403, "this graph names a Couchy namespace this key can't reach: " + ", ".join(refused))
        refusal = self._bind_scope(request, body, g)
        claims = request.get(assertion.CLAIMS)
        if refusal is None and claims is not None and claims.get("profile") == classes.RUNNER:
            self._mark_runner(request, body)
        return refusal

    def _mark_runner(self, request, body):
        """Note a couchy-runner prompt by its id, so the check at
        PromptQueue.put knows to compare its classes with the allowlist."""
        prompt_id = body.get("prompt_id")
        if not isinstance(prompt_id, str):
            prompt_id = body["prompt_id"] = str(uuid.uuid4())
            request._read_bytes = json.dumps(body).encode()
        self.runner_prompts.add(prompt_id)
        request[_RUNNER] = prompt_id

    def _bind_scope(self, request, body, g):
        """Bind the prompt's run scope to its prompt id and take
        extra_data.couchy out of the body ComfyUI reads. None to let the
        request through, else the response refusing it."""
        prompt_id = body.get("prompt_id")
        if prompt_id is not None and not isinstance(prompt_id, str):
            return _error(400, "prompt_id must be a string")
        if prompt_id is not None and self.scopes.has(prompt_id):
            # A second prompt under a scoped prompt's id would run with its scope.
            return self._refuse(request, 409, "that prompt id is already queued")
        extra = body.get("extra_data")
        sent = isinstance(extra, dict) and "couchy" in extra
        rw = g is not None and g["mode"] == "rw"
        if not sent:
            if not (rw and NAMESPACE_SCOPES):
                return None  # unscoped: nothing inside couchy/ through folder_paths
            scope = scope_mod.namespace_scope(g["namespace"], body.get("prompt"))
        else:
            if not rw:
                return self._refuse(request, 403, "a run scope needs the namespace's read-write key")
            try:
                scope = scope_mod.parse(extra["couchy"], g["namespace"], body.get("prompt"))
            except scope_mod.BadScope as e:
                return _error(400, str(e))
            del extra["couchy"]
        if prompt_id is None:
            prompt_id = body["prompt_id"] = str(uuid.uuid4())
        if not self.scopes.bind(prompt_id, scope):
            return self._refuse(request, 409, "that prompt id is already queued")
        request[_BOUND] = prompt_id
        # ComfyUI's handler reads the body aiohttp keeps here.
        request._read_bytes = json.dumps(body).encode()
        if scope.is_run:
            log.info("couchy-agent: prompt %s runs %s with %d inputs", prompt_id, scope.run_id, len(scope.inputs))
        return None
