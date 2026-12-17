"""The ComfyUI proxy's signed assertion (getcouchy/couchy-design,
features/comfy-permission-layer, "The signed assertion").

Behind the proxy, the proxy holds the keys and signs an X-Couchy-Assertion
header on every request it forwards. When the environment names the
assertion secret (COUCHY_AGENT_ASSERTION_SECRET, a file the proxy writes
afresh each time it starts), couchy-agent checks that header on every
route ComfyUI serves, in a middleware that stands where lockdown's would,
and takes who is calling from it rather than from keys.json.

The header is base64(json) + "." + hex(HMAC-SHA256(secret, json)), the
secret being the bytes the file's hex decodes to. The HMAC covers the JSON
bytes as they came, so nothing here rebuilds the canonical form. The proxy's
side is api/internal/comfyproxy/assert in getcouchy/couchy; the tests read
a copy of its vectors (tests/data/assertion_vectors.json).

COUCHY_AGENT_ASSERTION=enforce (the default once the secret is set) refuses
a request with no good assertion with 401; =log lets it on and logs one
line, for the weeks the proxy runs beside ComfyUI's own port.
"""

import base64
import binascii
import hashlib
import hmac
import json
import logging
import os
import re
import threading
import time

from aiohttp import web

log = logging.getLogger("couchy_agent")

HEADER = "X-Couchy-Assertion"
NONCE_HEADER = "X-Couchy-Nonce"

SECRET_ENV = "COUCHY_AGENT_ASSERTION_SECRET"
MODE_ENV = "COUCHY_AGENT_ASSERTION"
ENFORCE = "enforce"
LOG = "log"

HEALTH = "/couchy/health"
TICKET = "ticket"
# The one route the profile ticket is good for: the models blob, exactly
# one more segment, a SHA-256 (as lockdown has it).
TICKET_ROUTE = re.compile(r"^/couchy/models/blob/[0-9a-f]{64}$")

_STRINGS = ("kid", "profile", "namespace", "mode", "models", "rid", "method", "path")

# Where the middleware leaves the claims it verified, for Agent.grant.
CLAIMS = web.RequestKey("couchy_agent_assertion", dict) if hasattr(web, "RequestKey") else "couchy_agent_assertion"


class Bad(Exception):
    """An assertion that doesn't verify. str() is why, in a word or two."""


def _strip_api(path):
    return path[4:] if path.startswith("/api/") else path


def mac(secret, data):
    return hmac.new(secret, data, hashlib.sha256).hexdigest()


def health_answer(secret, nonce):
    """hex(HMAC-SHA256(secret, nonce)), the nonce as the hex text the probe
    sends: what GET /couchy/health answers."""
    return mac(secret, nonce.encode())


def verify(secret, header, now):
    """The claims a header carries, after checking its HMAC under secret
    and that now (unix seconds) is not past its exp. Raises Bad."""
    if not isinstance(header, str) or "." not in header:
        raise Bad("malformed")
    data, _, sig = header.rpartition(".")
    try:
        payload = base64.b64decode(data, validate=True)
        got = bytes.fromhex(sig)
    except (binascii.Error, ValueError):
        raise Bad("malformed")
    if not hmac.compare_digest(got, bytes.fromhex(mac(secret, payload))):
        raise Bad("signature")
    try:
        claims = json.loads(payload)
    except ValueError:
        raise Bad("malformed")
    if not isinstance(claims, dict):
        raise Bad("malformed")
    exp = claims.get("exp")
    if not isinstance(exp, int) or isinstance(exp, bool):
        raise Bad("malformed")
    if any(not isinstance(claims.get(k, ""), str) for k in _STRINGS + ("body",)):
        raise Bad("malformed")
    if int(now) > exp:
        raise Bad("expired")
    return claims


def read_secret(path):
    """The bytes the file's hex decodes to. Raises OSError or ValueError."""
    with open(path, encoding="ascii") as f:
        secret = bytes.fromhex(f.read().strip())
    if not secret:
        raise ValueError(f"{path} is empty")
    return secret


class Verifier:
    """Verifies headers under the secret in a file. On a bad signature it
    reads the file once more and tries again, since the proxy writes a
    fresh secret when it restarts and ComfyUI doesn't."""

    def __init__(self, path, clock=time.time):
        self.path = path
        self.clock = clock
        self._lock = threading.Lock()
        self._secret = None

    def secret(self, fresh=False):
        """The secret, read from the file the first time or when fresh.
        None while the file is missing or unreadable."""
        with self._lock:
            if fresh or self._secret is None:
                try:
                    self._secret = read_secret(self.path)
                except (OSError, ValueError) as e:
                    log.warning("couchy-agent: can't read the assertion secret: %s", e)
                    self._secret = None
            return self._secret

    def verify(self, header):
        secret = self.secret()
        if secret is None:
            raise Bad("no secret")
        try:
            return verify(secret, header, self.clock())
        except Bad as e:
            if str(e) != "signature":
                raise
        fresh = self.secret(fresh=True)
        if fresh is None or fresh == secret:
            raise Bad("signature")
        return verify(fresh, header, self.clock())


def mode_from(env=None):
    """The mode the environment asks for, or None when it names no secret.
    Anything but log enforces, so a mistyped setting fails closed."""
    env = env if env is not None else os.environ
    if not env.get(SECRET_ENV, "").strip():
        return None
    mode = env.get(MODE_ENV, "").strip().lower()
    if mode == LOG:
        return LOG
    if mode not in ("", ENFORCE):
        log.warning("couchy-agent: %s=%s is neither log nor enforce; enforcing", MODE_ENV, mode)
    return ENFORCE


def secret_path(env=None):
    return (env if env is not None else os.environ).get(SECRET_ENV, "").strip()


async def check(request, verifier):
    """The claims of the request's assertion. Raises Bad when there is
    none, it doesn't verify, its profile doesn't fit the route, or, for a
    prompt, the body it signed isn't the one that came."""
    header = request.headers.get(HEADER)
    if not header:
        raise Bad("missing")
    claims = verifier.verify(header)
    path = _strip_api(request.path)
    if claims.get("profile") == TICKET and not (request.method == "GET" and TICKET_ROUTE.match(path)):
        raise Bad("ticket off its route")
    if request.method == "POST" and path == "/prompt":
        raw = await request.read()  # aiohttp keeps it for the guard and the handler
        want = claims.get("body", "")
        if not hmac.compare_digest(hashlib.sha256(raw).hexdigest(), want):
            raise Bad("body hash")
    return claims


def middleware(verifier, mode):
    """Refuses (enforce) or logs (log) a request with no good assertion,
    on every route but GET /couchy/health, and leaves the claims of a good
    one on the request."""

    @web.middleware
    async def couchy_agent_assertion(request, handler):
        if request.method == "GET" and _strip_api(request.path) == HEALTH:
            return await handler(request)
        try:
            request[CLAIMS] = await check(request, verifier)
        except Bad as e:
            if mode == LOG:
                log.warning("couchy-agent: assertion would refuse %s %s (%s)", request.method, request.path, e)
                return await handler(request)
            log.warning("couchy-agent: assertion refused %s %s (%s)", request.method, request.path, e)
            return web.json_response({"error": "this server takes requests only through its Couchy proxy"},
                                     status=401)
        return await handler(request)

    return couchy_agent_assertion


def grant(claims):
    """The grant an assertion carries, in the shape Store.authenticate
    answers plus its profile; None when it names no key (the port for the
    Comfy UI, a ticket), which holds no namespace."""
    if not claims.get("kid") or not claims.get("namespace"):
        return None
    return {"id": claims["kid"], "namespace": claims["namespace"], "mode": claims.get("mode", ""),
            "models": claims.get("models", ""), "profile": claims.get("profile", "")}


# What the proxy's probe sends in NONCE_HEADER: hex of 16 random bytes.
NONCE_FORMAT = re.compile(r"[0-9a-f]{32}")


def health_handler(verifier):
    async def health(request):
        nonce = request.headers.get(NONCE_HEADER, "").strip()
        if not nonce:
            return web.json_response({"error": f"send {NONCE_HEADER}"}, status=400)
        # The answer is an HMAC under the assertions' own secret, so a nonce
        # that could be an assertion's claims would sign them for whoever
        # asks. Only the probe's nonce, 16 random bytes as lower-case hex,
        # is answered: a JSON object never matches it.
        if not NONCE_FORMAT.fullmatch(nonce):
            return web.json_response({"error": f"{NONCE_HEADER} is 32 lower-case hex characters"}, status=400)
        # Read the file each time: a restarted proxy probes with its new
        # secret before any request has made the verifier read it again.
        secret = verifier.secret(fresh=True)
        if secret is None:
            return web.json_response({"error": "the assertion secret can't be read"}, status=503)
        return web.Response(text=health_answer(secret, nonce))

    return health
