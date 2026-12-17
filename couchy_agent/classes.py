"""The node classes a couchy-runner prompt may queue. Plain Python, no
ComfyUI imports.

The proxy checks the classes a couchy-runner key sends, but another node
pack can change the graph after that (an on_prompt handler, node
replacement) before ComfyUI queues it. So couchy-agent checks again at
PromptQueue.put (scope.watch_queue), against the whole allowlist the proxy
writes to the shared volume:

  COUCHY_AGENT_ALLOWED_CLASSES=<shared>/allowed_classes.txt

one class per line, exactly as written (a name may end in a space), re-read
when its mtime, size or inode changes. A class
is allowed when it is on the list or starts with "Couchy" (a rule, not a
line). A list that can't be read allows only the Couchy classes: the check
fails closed.
"""

import contextvars
import logging
import os
import threading

ENV = "COUCHY_AGENT_ALLOWED_CLASSES"
RUNNER = "couchy-runner"  # the assertion profile whose prompts are checked
OWN_PREFIX = "Couchy"

log = logging.getLogger("couchy_agent")


class Refused(Exception):
    """A couchy-runner prompt names classes off the allowlist."""

    def __init__(self, prompt_id, classes):
        self.prompt_id = prompt_id
        self.classes = sorted(classes)
        super().__init__("this graph has node classes Couchy's key can't run: " + ", ".join(self.classes))


def path_from(env=None):
    return (env if env is not None else os.environ).get(ENV, "").strip()


def _names(lines):
    """Each line's class name exactly as written: a name may start or end
    with a space (some packs register "LayerUtility: If ", with one), so only
    the line ending, \\n or \\r\\n, is dropped. A line that is empty or
    only spaces names nothing."""
    for line in lines:
        name = line.removesuffix("\n").removesuffix("\r")
        if name.strip():
            yield name


class Allowlist:
    def __init__(self, path):
        self.path = path
        self._lock = threading.Lock()
        self._stamp = None
        self._names = frozenset()

    def names(self):
        """The classes on the list now, read again when the file changed."""
        try:
            st = os.stat(self.path)
        except OSError as e:
            with self._lock:
                if self._stamp != "missing":
                    log.warning("couchy-agent: can't read the allowed classes (%s): %s", self.path, e)
                self._stamp, self._names = "missing", frozenset()
            return self._names
        stamp = (st.st_mtime_ns, st.st_size, st.st_ino)
        with self._lock:
            if stamp != self._stamp:
                try:
                    with open(self.path, encoding="utf-8", newline="") as f:
                        self._names = frozenset(_names(f))
                    self._stamp = stamp
                except (OSError, UnicodeDecodeError) as e:
                    log.warning("couchy-agent: can't read the allowed classes (%s): %s", self.path, e)
                    self._stamp, self._names = None, frozenset()
            return self._names

    def off_list(self, prompt):
        """The classes in the prompt that aren't allowed. A node with no
        string class_type counts as its repr, so it can't slip through."""
        if not isinstance(prompt, dict):
            return {"(not a graph)"}
        names = self.names()
        out = set()
        for node in prompt.values():
            cls = node.get("class_type") if isinstance(node, dict) else None
            if not isinstance(cls, str):
                out.add(repr(cls))
            elif not (cls in names or cls.startswith(OWN_PREFIX)):
                out.add(cls)
        return out


# True while the /prompt guard awaits ComfyUI's handler for a couchy-runner
# post: post_prompt queues in that same task, so a pack that changes the
# prompt id in its on_prompt handler is still checked.
RUNNER_POST = contextvars.ContextVar("couchy_agent_runner_post", default=False)


class RunnerPrompts:
    """Prompt ids posted under a couchy-runner assertion, from the /prompt
    guard until ComfyUI's handler returns (it queues in between). Counted,
    so two posts under one id can't clear each other's mark early."""

    def __init__(self):
        self._lock = threading.Lock()
        self._ids = {}

    def add(self, prompt_id):
        with self._lock:
            self._ids[prompt_id] = self._ids.get(prompt_id, 0) + 1

    def discard(self, prompt_id):
        with self._lock:
            n = self._ids.pop(prompt_id, 0) - 1
            if n > 0:
                self._ids[prompt_id] = n

    def __contains__(self, prompt_id):
        return prompt_id in self._ids


def put_check(allowlist, runner_prompts, enforce=True):
    """The check scope.watch_queue runs before PromptQueue.put: raises
    Refused for a couchy-runner prompt with a class off the list (logs and
    lets it through when enforce is False). Other prompts aren't checked."""

    def check(item):
        prompt_id, prompt = item[1], item[2]
        if prompt_id not in runner_prompts and not RUNNER_POST.get():
            return
        off = allowlist.off_list(prompt)
        if not off:
            return
        refused = Refused(prompt_id, off)
        if not enforce:
            log.warning("couchy-agent: would refuse prompt %s at the queue (log mode): %s", prompt_id, refused)
            return
        log.warning("couchy-agent: refused prompt %s at the queue: %s", prompt_id, refused)
        raise refused

    return check
