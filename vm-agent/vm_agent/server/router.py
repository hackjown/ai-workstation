"""Dispatch one protocol Command to the matching VM capability."""
from __future__ import annotations

import asyncio
import time
from typing import Any, Awaitable, Callable

from aiw_protocols import ActionType as A, Command, CommandResult, Observation

from ..browser.browseros import BrowserOS, status as bos_status
from ..browser.playwright import Browser
from ..computer import keyboard, mouse, remote_input
from ..computer.desktop import DesktopBackend
from ..computer.screenshot import screenshot
from ..computer.ui_tree import DesktopUITree
from .. import files as files_pkg
from ..files import read as fread, transfer, write as fwrite
from ..heartbeat.heartbeat import health
from ..shell import executor

Handler = Callable[[dict], Awaitable[dict]]


class Router:
    def __init__(self, backend: DesktopBackend, screenshot_max_width: int | None = None):
        self.b = backend
        self.browser = Browser(backend)
        self.bos = BrowserOS(getattr(backend, "env", None))
        self.ui = DesktopUITree(backend)
        self.max_w = screenshot_max_width
        # GUI input must be serialized: two concurrent clicks would interleave.
        self._input_lock = asyncio.Lock()
        b = backend
        self.handlers: dict[str, Handler] = {
            A.SCREENSHOT: lambda p: screenshot(b, p.get("max_width", self.max_w)),
            A.CLICK: lambda p: mouse.click(b, p["x"], p["y"], p.get("button", "left")),
            A.DOUBLE_CLICK: lambda p: mouse.double_click(b, p["x"], p["y"]),
            A.RIGHT_CLICK: lambda p: mouse.right_click(b, p["x"], p["y"]),
            A.MOVE: lambda p: mouse.move(b, p["x"], p["y"]),
            A.DRAG: lambda p: mouse.drag(b, p["x1"], p["y1"], p["x2"], p["y2"]),
            A.SCROLL: lambda p: mouse.scroll(b, p["dx"], p["dy"], p.get("x"), p.get("y")),
            A.TYPE: lambda p: keyboard.type_text(b, p["text"]),
            A.KEYPRESS: lambda p: keyboard.keypress(b, p["key"]),
            A.HOTKEY: lambda p: keyboard.hotkey(b, p["keys"]),
            A.INPUT: lambda p: remote_input.run(b, p["ops"]),
            A.OPEN_APP: lambda p: b.open_app(p["name"]),
            A.CLOSE_APP: lambda p: b.close_app(p["name"]),
            A.CURSOR: self._cursor,
            A.SCREEN_SIZE: self._size,
            A.UI_TREE: lambda p: self.ui.read_tree(
                app=str(p.get("app") or ""),
                all_windows=bool(p.get("all_windows", False)),
                max_depth=int(p.get("max_depth") or 16),
                max_nodes=int(p.get("max_nodes") or 220),
            ),
            A.UI_TAP: lambda p: self.ui.tap(
                index=p.get("index"),
                x=p.get("x"),
                y=p.get("y"),
                double=bool(p.get("double", False)),
                right=bool(p.get("right", False)),
            ),
            A.UI_TYPE: lambda p: self.ui.type_text(
                text=str(p["text"]),
                index=p.get("index"),
                clear=bool(p.get("clear", False)),
                enter=bool(p.get("enter", False)),
                secret=bool(p.get("secret", False)),
            ),
            A.SHELL_EXEC: lambda p: executor.run(p["command"], p.get("cwd"), p.get("timeout", 60)),
            A.SHELL_KILL: lambda p: executor.kill_all(),
            A.BROWSER_OPEN: lambda p: self.browser.open(p.get("url")),
            A.BROWSER_NAVIGATE: lambda p: self.browser.navigate(p["url"]),
            A.BROWSER_BACK: lambda p: self.browser.back(),
            A.BROWSER_FORWARD: lambda p: self.browser.forward(),
            A.BROWSER_CLICK: lambda p: self.browser.click(p["text"]),
            A.BROWSER_FILL: lambda p: self.browser.fill(p["field"], p["text"], bool(p.get("submit"))),
            A.BROWSER_NETWORK: self._network,
            A.BROWSEROS_CALL: self._bos_call,
            A.BROWSEROS_STATUS: self._bos_status,
            A.FILES_LIST: lambda p: _sync(fread.list_dir, p["path"]),
            A.FILES_READ: lambda p: _sync(fread.read, p["path"], p.get("binary", False)),
            A.FILES_WRITE: lambda p: _sync(fwrite.write, p["path"], p["content"], p.get("append", False)),
            A.FILES_PATCH: lambda p: _sync(files_pkg.patch, p["path"], p["old"], p["new"], int(p.get("count") or 1),
                                           bool(p.get("allow_outside")), bool(p.get("dry_run"))),
            A.FILES_DOWNLOAD: lambda p: transfer.download(p["url"], p.get("path")),
            A.FILES_UPLOAD: lambda p: _sync(transfer.upload, p["path"], p["content_b64"], bool(p.get("append"))),
            A.HEALTH: lambda p: _sync(health, b.name),
        }
        self.handlers = {k.value if hasattr(k, "value") else k: v for k, v in self.handlers.items()}

    async def _bos_call(self, p):
        if p["tool"] == "close":
            return await self.bos.close(p.get("key") or "default")
        kw = {"front": bool(p["front"])} if p.get("front") is not None else {}   # False: a lookup, keep the screen
        return await self.bos.call(p.get("key") or "default", p["tool"], p.get("args") or {}, p.get("title"), p.get("category"),
                                   **kw)

    async def _network(self, p):   # v3.9.17 browser_network
        from ..browser import network
        return await network.capture(p.get("url") or "", p.get("page_match") or "", bool(p.get("reload")),
                                     float(p.get("seconds") or 6), p.get("match") or "", int(p.get("limit") or 60),
                                     p.get("port"))

    async def _bos_status(self, p):
        st = bos_status()
        if p.get("start") and st["installed"] and not st["running"]:
            try:
                await self.bos.ensure_running()
            except Exception as e:  # noqa: BLE001
                st["start_error"] = str(e)[:300]
            st = {**bos_status(), **({"start_error": st["start_error"]} if st.get("start_error") else {})}
        return st

    async def _cursor(self, _p):
        x, y = await self.b.cursor()
        return {"x": x, "y": y}

    async def _size(self, _p):
        w, h = await self.b.screen_size()
        return {"width": w, "height": h}

    async def handle(self, cmd: Command) -> CommandResult:
        t0 = time.monotonic()
        err = cmd.validate_payload()
        if err:
            return CommandResult(id=cmd.id, success=False, error=err)
        handler = self.handlers[cmd.type]
        gui = (cmd.type.startswith("computer.") or cmd.type.startswith("browser.")) and cmd.type != A.BROWSER_NETWORK.value
        try:
            if gui and cmd.type not in (A.SCREENSHOT.value, A.CURSOR.value, A.SCREEN_SIZE.value, A.UI_TREE.value):
                async with self._input_lock:
                    result = await asyncio.wait_for(handler(cmd.payload), cmd.timeout)
            else:
                result = await asyncio.wait_for(handler(cmd.payload), cmd.timeout)
            obs = None
            if cmd.observe:
                await asyncio.sleep(float(cmd.payload.get("settle", 0.4)) if gui else 0)
                shot = await screenshot(self.b, self.max_w)
                x, y = await self.b.cursor()
                obs = Observation(screenshot=shot["screenshot"], width=shot["width"],
                                  height=shot["height"], cursor=(x, y))
            elif cmd.type == A.SCREENSHOT.value:
                obs = Observation(screenshot=result.pop("screenshot"), width=result["width"],
                                  height=result["height"])
            ok = not (cmd.type == A.SHELL_EXEC.value and result.get("exit_code") not in (0, None))
            err = None
            if cmd.type == A.BROWSEROS_CALL.value and result.get("is_error"):
                ok, err = False, (result.get("text") or "BrowserOS error")[:4000]
            if cmd.type in (A.UI_TAP.value, A.UI_TYPE.value) and isinstance(result, dict) and result.get("ok") is False:
                ok, err = False, str(result.get("error") or "desktop UI action failed")[:1000]
            return CommandResult(id=cmd.id, success=ok, result=result, observation=obs, error=err,
                                 duration_ms=int((time.monotonic() - t0) * 1000))
        except asyncio.TimeoutError:
            return CommandResult(id=cmd.id, success=False, error=f"timeout after {cmd.timeout}s")
        except Exception as e:  # noqa: BLE001 - every failure must return to caller
            return CommandResult(id=cmd.id, success=False, error=f"{type(e).__name__}: {e}",
                                 duration_ms=int((time.monotonic() - t0) * 1000))


async def _sync(fn, *args: Any) -> dict:
    return await asyncio.to_thread(fn, *args)
