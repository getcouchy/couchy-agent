"""A model file as a response, read in worker threads.

aiohttp's FileResponse hands the file to loop.sendfile, which calls
os.sendfile on the event loop: with a file on a NAS that call waits for the
disk, and ComfyUI, whose loop this is, answers nothing meanwhile. Here every
touch of the file (open, stat, read, close) is in a thread, and the loop only
writes what was read.

It answers Range as FileResponse does (206 with Content-Range, 416 past the
end), so a copy that was cut off resumes, and If-Range with either the ETag or
the Last-Modified it sent.
"""

import asyncio
import contextlib
import logging
import os

from aiohttp import web

log = logging.getLogger("couchy_agent.models")

# One read. A share mounted with no cache has no read-ahead, so a small read
# costs a round trip each.
CHUNK = 4 * 1024 * 1024


class ModelFile(web.StreamResponse):
    """path's bytes, or the asked range of them. sending() is entered while
    the bytes go out (hashing.Hasher.sending)."""

    def __init__(self, path, sending=contextlib.nullcontext, chunk=CHUNK):
        super().__init__(headers={"Content-Type": "application/octet-stream", "Accept-Ranges": "bytes"})
        self._file_path = path
        self._sending = sending
        self._read_size = chunk

    async def prepare(self, request):
        if self.prepared:
            return await super().prepare(request)
        try:
            f, st = await asyncio.to_thread(_open, self._file_path)
        except OSError:  # gone since the route found it
            self.set_status(404)
            self.content_length = 0
            return await super().prepare(request)
        try:
            start, count = self._describe(request, st)
            writer = await super().prepare(request)
            if count and request.method != "HEAD":
                with self._sending():
                    await self._send(request, f, start, count)
            return writer
        finally:
            # close waits for a read still running in its thread, so in one too.
            await asyncio.to_thread(f.close)

    def _describe(self, request, st):
        """Set the status and headers; (offset, bytes) to send."""
        size = st.st_size
        self.etag = f"{st.st_mtime_ns:x}-{size:x}"
        self.last_modified = st.st_mtime
        start, count = 0, size
        if "Range" in request.headers and self._range_applies(request):
            try:
                asked = request.http_range
            except ValueError:
                return self._unsatisfiable(size)
            start = asked.start or 0
            if start < 0:  # the last -start bytes
                start = max(size + start, 0)
            end = size if asked.stop is None else min(asked.stop, size)
            if start >= size:
                return self._unsatisfiable(size)
            count = end - start
            self.set_status(206)
            self.headers["Content-Range"] = f"bytes {start}-{end - 1}/{size}"
        self.content_length = count
        return start, count

    def _unsatisfiable(self, size):
        self.set_status(416)
        self.headers["Content-Range"] = f"bytes */{size}"
        self.content_length = 0
        return 0, 0

    def _range_applies(self, request):
        """No If-Range, or one naming the file as it is now."""
        want = request.headers.get("If-Range", "").strip()
        return not want or want in (self.headers["ETag"], self.headers["Last-Modified"])

    async def _send(self, request, f, start, count):
        try:
            await asyncio.to_thread(f.seek, start)
            while count:
                data = await asyncio.to_thread(f.read, min(self._read_size, count))
                if not data:
                    raise EOFError("the file got shorter while it was sent")
                await self.write(data)
                count -= len(data)
        except (OSError, EOFError) as e:
            # Content-Length is already out: only closing the connection tells
            # the other side the copy is cut off.
            log.warning("model blob cut off", extra={"error": e.__class__.__name__, "bytesLeft": count})
            if request.transport is not None:
                request.transport.close()
            if isinstance(e, ConnectionError):
                raise
            raise ConnectionResetError("model blob cut off") from e


def _open(path):
    f = open(path, "rb")
    try:
        return f, os.fstat(f.fileno())
    except BaseException:
        f.close()
        raise
