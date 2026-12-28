"""One worker event loop per application and one Tk-thread completion queue."""

import asyncio
import tkinter as tk
from collections.abc import Awaitable, Callable
from concurrent.futures import CancelledError
from queue import Empty, SimpleQueue
from threading import Event, Thread

from aiohttp import ClientSession, ClientTimeout, DummyCookieJar, WSServerHandshakeError

from clinic_management.domain.shared.errors import AuthenticationError, PermissionDeniedError


class DesktopJobs:
    """Own the async HTTP session. Only the Tk timer may touch widgets."""

    def __init__(self, root: tk.Misc) -> None:
        """Start a bounded worker and register a single UI queue pump."""
        self.root = root
        self.closed = False
        self.queue: SimpleQueue[Callable[[], None]] = SimpleQueue()
        self.loop = asyncio.new_event_loop()
        self.ready = Event()
        self.thread = Thread(target=self._worker, name="clinic-http", daemon=True)
        self.thread.start()
        if not self.ready.wait(5):
            self.loop.call_soon_threadsafe(self.loop.stop)
            raise RuntimeError("Desktop worker did not start. Restart the application.")
        self.timer = root.after(16, self._drain)

    def _worker(self) -> None:
        """Run asyncio independently of Tcl and release resources on this thread."""
        asyncio.set_event_loop(self.loop)
        self.loop.call_soon(self.ready.set)
        try:
            self.loop.run_forever()
        finally:
            self.loop.run_until_complete(self._release())
            self.loop.close()

    async def _release(self) -> None:
        """Cancel in-flight subscriptions before closing the HTTP pool."""
        tasks = asyncio.all_tasks() - {asyncio.current_task()}
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.wait(tasks, timeout=1)
        if hasattr(self, "http"):
            await self.http.close()
        await self.loop.shutdown_asyncgens()

    async def connect(self) -> ClientSession:
        """Create a cookie-free transport on its owning loop."""
        if not hasattr(self, "http"):
            self.http = ClientSession(cookie_jar=DummyCookieJar(), timeout=ClientTimeout(total=15))
        return self.http

    def post(self, callback: Callable[[], None]) -> None:
        """Queue Tk work without calling Tcl on a worker thread."""
        if not self.closed:
            self.queue.put(callback)

    def _drain(self) -> None:
        """Limit dispatch per tick to leave time for keyboard and redraw events."""
        try:
            for _ in range(64):
                if self.closed:
                    return
                self.queue.get_nowait()()
        except Empty, tk.TclError:
            pass
        finally:
            if not self.closed:
                self.timer = self.root.after(16, self._drain)

    def submit[T](
        self,
        work: Callable[[], Awaitable[T]],
        done: Callable[[T], None],
        failed: Callable[[str], None],
    ) -> Callable[[], None]:
        """Dispatch once unless cancellation or shutdown wins the delivery race."""
        if self.closed:
            return lambda: None
        stopped = Event()

        async def run() -> None:
            """Never forward exception bodies, URLs or credentials to the UI."""
            try:
                value = await work()
            except asyncio.CancelledError, CancelledError:
                return
            except PermissionDeniedError:
                code = "ACCESS_DENIED"
            except AuthenticationError:
                code = "UNAUTHENTICATED"
            except WSServerHandshakeError as exc:
                code = "UNAUTHENTICATED" if exc.status in (401, 403) else "UNAVAILABLE"
            except Exception:  # noqa: BLE001
                code = "UNAVAILABLE"
            else:
                self.post(lambda: None if stopped.is_set() else done(value))
                return
            self.post(lambda: None if stopped.is_set() else failed(code))

        future = asyncio.run_coroutine_threadsafe(run(), self.loop)

        def cancel() -> None:
            """Suppress delivery even after a worker result has been posted."""
            stopped.set()
            future.cancel()

        return cancel

    def shutdown(self) -> None:
        """Detach the timer and bound the worker join on repeated window closes."""
        if self.closed:
            return
        self.closed = True
        try:
            self.root.after_cancel(self.timer)
        except tk.TclError:
            pass
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(timeout=3)
        while not self.queue.empty():
            self.queue.get_nowait()
