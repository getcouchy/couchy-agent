"""Moves: one model file taken from one ComfyUI models folder to another
in the same location (host or a share), keeping its name and the folders
above it: misc/qwen/vl_7b.safetensors becomes text_encoders/qwen/vl_7b.safetensors.

Mechanism only: the API says what to move and where, and waits for a
server's runs itself. The agent refuses what isn't safe, with a reason:

- It never writes over a file (rename_noreplace, as a pull places one).
- It moves only the file Couchy last read there: the index must still hold
  the asked SHA-256 for the file's size and mtime, else "changed".
- On one disk it is a rename. Across disks it is copied into the target
  disk's .couchy-partial/<id> (as a pull streams), hashed as it goes,
  checked against the SHA-256, placed, and only then is the old copy removed.
- A target folder that already holds this same file means the old copy is
  only removed, as a delete would.
- Its id is derived from what it moves and where, so the API asking again
  after a restart of the agent answers the same id and carries on from the
  partial file, or finds the file already placed and removes the old copy.
- The index learns the new path with the old hash at once (Hasher.landed),
  so the moved file is listed without waiting for the hasher.
"""

import asyncio
import hashlib
import logging
import os
import shutil
import time

from . import models
from .obs import sha12
from .pulls import CHUNK, KEEP_FINISHED, _remove, rename_noreplace, valid_sha

log = logging.getLogger("couchy_agent.models")

MAX_CHECKS = 500

REASONS = ("exists", "no_room", "symlink", "changed", "missing", "path")


class BadMove(ValueError):
    """An ask the route answers 400."""


class Refused(Exception):
    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def move_id(sha256, location, folder, path, to):
    h = hashlib.sha256("\0".join((sha256, location, folder, path, to)).encode()).hexdigest()
    return "move_" + h[:24]


def parse_ask(ask, locs):
    """(sha256, location, folder, path, to) from a MoveAsk, or BadMove. A
    path split_path refuses is the check's "path", not a 400."""
    if not isinstance(ask, dict):
        raise BadMove("a move must be an object")
    sha = ask.get("sha256")
    if not valid_sha(sha):
        raise BadMove("sha256 must be 64 lowercase hex characters")
    location = ask.get("location", models.HOST)
    if location not in locs:
        raise BadMove(f"location must be one of {', '.join(locs)}")
    folder, to = ask.get("folder"), ask.get("to")
    for name, value in (("folder", folder), ("to", to)):
        if value not in locs[location]:
            raise BadMove(f"{name} must be a ComfyUI models folder, such as checkpoints or loras")
    if folder == to:
        raise BadMove("to must be another folder than folder")
    path = ask.get("path")
    if not isinstance(path, str):
        raise BadMove("path must be a plain relative path, with /")
    return sha, location, folder, path, to


class Move:
    def __init__(self, id, sha256, location, folder, path, to):
        self.id = id
        self.sha256 = sha256
        self.location = location
        self.folder = folder
        self.path = path
        self.to = to
        self.state = "running"
        self.bytes_done = 0
        self.bytes_total = 0
        self.reason = None
        self.task = None
        self.finished_at = None

    @property
    def active(self):
        return self.state == "running"

    def view(self):
        return {"id": self.id, "state": self.state, "bytesDone": self.bytes_done, "bytesTotal": self.bytes_total,
                "reason": self.reason}

    def _fields(self, **more):
        return {"move": self.id, "location": self.location, "folder": self.folder, "to": self.to,
                "sha": sha12(self.sha256), **more}


class Moves:
    def __init__(self, locations, hasher, config, chunk=CHUNK, clock=time.time):
        self.locations = locations  # models.Locations
        self.hasher = hasher  # hashing.Hasher: its index, landed() and removed()
        self.config = config  # config.Config: reserve_bytes()
        self.chunk = chunk
        self.clock = clock
        self._moves = {}

    # Asking ------------------------------------------------------------------------

    def check(self, ask, locs):
        """A MoveCheck for one ask, without changing anything. Run in a
        thread."""
        sha, location, folder, path, to = parse_ask(ask, locs)
        try:
            plan = self._plan(locs, sha, location, folder, path, to)
        except Refused as e:
            return {"state": "refused", "reason": e.reason, "sameDisk": False, "needBytes": 0,
                    "freeBytes": self._free(locs, location, to)}
        return {"state": plan["state"], "reason": None, "sameDisk": plan["same_disk"],
                "needBytes": 0 if plan["same_disk"] or plan["state"] == "there" else plan["size"],
                "freeBytes": plan["free"]}

    def start(self, ask, locs):
        """Start a move, or answer the one already running or done for
        the same ask. Raises BadMove."""
        sha, location, folder, path, to = parse_ask(ask, locs)
        mid = move_id(sha, location, folder, path, to)
        old = self._moves.get(mid)
        if old is not None and old.state != "failed":
            return old
        self._prune()
        move = self._moves[mid] = Move(mid, sha, location, folder, path, to)
        move.task = asyncio.get_running_loop().create_task(self._run(move))
        return move

    def get(self, mid):
        return self._moves.get(mid)

    def _prune(self):
        now = self.clock()
        for mid, m in list(self._moves.items()):
            if not m.active and m.finished_at is not None and now - m.finished_at > KEEP_FINISHED:
                del self._moves[mid]

    async def close(self):
        for m in list(self._moves.values()):
            if m.task is not None and not m.task.done():
                m.task.cancel()

    # Running ----------------------------------------------------------------------

    async def _run(self, move):
        started = time.monotonic()
        try:
            await asyncio.to_thread(self._move, move)
        except Refused as e:
            self._finish(move, "failed", e.reason, started)
        except OSError as e:
            log.warning("model move io error", extra=move._fields(errno=e.errno))
            self._finish(move, "failed", "io", started)
        else:
            self._finish(move, "done", None, started)

    def _finish(self, move, state, reason, started):
        move.state, move.reason = state, reason
        move.finished_at = self.clock()
        ms = int((time.monotonic() - started) * 1000)
        if state == "done":
            log.info("model move done", extra=move._fields(bytes=move.bytes_done, ms=ms))
        else:
            log.warning("model move failed", extra=move._fields(reason=reason, bytes=move.bytes_done, ms=ms))

    def _move(self, move):
        locs = self.locations.all()
        plan = self._plan(locs, move.sha256, move.location, move.folder, move.path, move.to)
        move.bytes_total = plan["size"]
        if plan["state"] == "there":
            self._remove_old(move, plan["real"])
        elif plan["same_disk"]:
            target = self._make_parents(plan["to_dir"], move.path)
            try:
                rename_noreplace(plan["real"], target)
            except FileExistsError:
                raise Refused("exists")
            self.hasher.landed(move.location, move.to, move.path, os.lstat(target), move.sha256)
            self.hasher.removed(move.location, move.folder, move.path)
        else:
            self._copy(move, plan)
            self._remove_old(move, plan["real"])
        move.bytes_done = move.bytes_total

    # On disk (run in a thread) ------------------------------------------------------

    def _plan(self, locs, sha, location, folder, path, to):
        """What a move would do now: {state: ready | there, same_disk,
        size, free, real, to_dir}, or Refused."""
        parts = models.split_path(path)
        if parts is None:
            raise Refused("path")
        dirs = locs[location][folder]
        real = models.resolve(dirs, path)
        if real is None:
            if any(os.path.lexists(os.path.join(d, *parts)) for d in dirs):
                raise Refused("symlink")  # or outside its folder
            raise Refused("missing")
        st = os.lstat(real)
        known = self.hasher.index.lookup(location, folder, path, st.st_size, st.st_mtime)
        if not known or known.get("sha256") != sha:
            raise Refused("changed")
        to_dirs = locs[location][to]
        if not to_dirs:
            raise Refused("path")
        to_dir = to_dirs[0]
        free = self._free(locs, location, to)
        there = models.resolve(to_dirs, path)
        if there is not None:
            if os.path.realpath(there) == os.path.realpath(real):
                raise Refused("exists")  # the two folders share a directory
            tst = os.lstat(there)
            held = self.hasher.index.lookup(location, to, path, tst.st_size, tst.st_mtime)
            if held and held.get("sha256") == sha:
                return {"state": "there", "same_disk": True, "size": st.st_size, "free": free, "real": real,
                        "to_dir": to_dir}
            raise Refused("exists")
        if any(os.path.lexists(os.path.join(d, *parts)) for d in to_dirs):
            raise Refused("exists")  # a link, or something outside the folder, holds the name
        same_disk = self._dev(os.path.dirname(real)) == self._dev(_existing(to_dir))
        if not same_disk and free - self.config.reserve_bytes() < st.st_size:
            raise Refused("no_room")
        return {"state": "ready", "same_disk": same_disk, "size": st.st_size, "free": free, "real": real,
                "to_dir": to_dir}

    def _dev(self, path):
        """The device path is on: the same for two folders on one disk."""
        return os.stat(path).st_dev

    def _free(self, locs, location, to):
        dirs = locs.get(location, {}).get(to) or []
        if not dirs:
            return 0
        try:
            return shutil.disk_usage(_existing(dirs[0])).free
        except OSError:
            return 0

    def _make_parents(self, to_dir, path):
        """The target path, with the folder and the folders above the name
        made. Refused exists when a link or a file is in the way."""
        os.makedirs(to_dir, mode=0o755, exist_ok=True)
        parent = os.path.realpath(to_dir)
        parts = models.split_path(path)
        for p in parts[:-1]:
            parent = os.path.join(parent, p)
            try:
                os.mkdir(parent, 0o755)
            except FileExistsError:
                pass
            if os.path.islink(parent) or not os.path.isdir(parent):
                raise Refused("exists")
        return os.path.join(parent, parts[-1])

    def _partial_dir(self, location, to_dir):
        """.couchy-partial under the location's root when it's on the
        target's disk, else under the target folder, as a pull's."""
        real_dir = os.path.realpath(to_dir)
        pdir = os.path.join(real_dir, models.PARTIAL)
        root = self.locations.root(location)
        if root is not None and os.path.isdir(root):
            real_root = os.path.realpath(root)
            if os.stat(real_root).st_dev == os.stat(real_dir).st_dev:
                pdir = os.path.join(real_root, models.PARTIAL)
        try:
            os.mkdir(pdir, 0o700)
        except FileExistsError:
            pass
        if os.path.islink(pdir) or not os.path.isdir(pdir):
            raise OSError("the partial-file folder is not a folder")
        return pdir

    def _copy(self, move, plan):
        target = self._make_parents(plan["to_dir"], move.path)
        partial = os.path.join(self._partial_dir(move.location, plan["to_dir"]), move.id)
        sha = hashlib.sha256()
        have = 0
        try:
            st = os.lstat(partial)
        except FileNotFoundError:
            st = None
        if st is not None:
            if os.path.islink(partial) or not os.path.isfile(partial) or st.st_size > move.bytes_total:
                _remove(partial)
            else:
                have = st.st_size  # carried on after a restart
                with open(partial, "rb") as f:
                    while chunk := f.read(self.chunk):
                        sha.update(chunk)
                log.info("model move resuming", extra=move._fields(bytes=have))
        move.bytes_done = have
        with open(plan["real"], "rb") as src, open(partial, "ab") as dst:
            src.seek(have)
            while chunk := src.read(self.chunk):
                dst.write(chunk)
                sha.update(chunk)
                move.bytes_done += len(chunk)
            dst.flush()
            os.fsync(dst.fileno())
        if sha.hexdigest() != move.sha256:
            _remove(partial)
            raise Refused("changed")
        try:
            rename_noreplace(partial, target)
        except FileExistsError:
            _remove(partial)
            raise Refused("exists")
        self.hasher.landed(move.location, move.to, move.path, os.lstat(target), move.sha256)

    def _remove_old(self, move, real):
        """Remove the old copy, only while the index still holds the
        moved hash for it, as a delete checks."""
        st = os.lstat(real)
        known = self.hasher.index.lookup(move.location, move.folder, move.path, st.st_size, st.st_mtime)
        if not known or known.get("sha256") != move.sha256:
            raise Refused("changed")
        os.remove(real)
        self.hasher.removed(move.location, move.folder, move.path)


def _existing(path):
    """path, or its nearest parent that exists."""
    while not os.path.exists(path):
        parent = os.path.dirname(path)
        if parent == path:
            break
        path = parent
    return path
