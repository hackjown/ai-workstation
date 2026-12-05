"""Linux desktop accessibility UI tree (AT-SPI2) reader & index-based actions.

Mirrors the iOS device_ui_tree / device_ui_tap / device_ui_type workflow for native
Linux desktop applications (GTK, Qt, Electron, LibreOffice, XFCE, dialogs, etc.):
- `read_tree(...)`: inspects the active window (or all visible windows) via AT-SPI2,
  prunes invisible/redundant containers, assigns 0-based indexes, and formats a
  compact tree for the LLM.
- `tap(index=..., x=..., y=..., double=False, right=False)`: clicks an element by its
  index from the latest tree (trying AT-SPI2 Action first, falling back to X11 click
  at the element center), then returns `changed` + a compact refreshed tree.
- `type_text(text, index=..., clear=False, enter=False)`: focuses/edits a text field
  (trying AT-SPI2 EditableText when appropriate, falling back to X11 click + type),
  then returns `changed` + a compact refreshed tree.

Because `vm-agent` runs in a virtualenv (`~/.aiw-venv`) while `python3-gi` and
`gir1.2-atspi-2.0` live in system Python (`/usr/bin/python3`), AT-SPI2 queries run in
a short-timeout `/usr/bin/python3` subprocess with auto-discovered D-Bus session env.
That avoids rebuilding user venvs and ensures a sluggish X11 app can never hang
`vm-agent`.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Optional

from .desktop import DesktopBackend

# Roles normalized to short readable names similar to iOS accessibility roles.
ROLE_ALIASES = {
    "push button": "button",
    "toggle button": "toggle",
    "check box": "checkbox",
    "radio button": "radio",
    "menu item": "menu_item",
    "check menu item": "check_menu_item",
    "radio menu item": "radio_menu_item",
    "menu bar": "menubar",
    "page tab": "tab",
    "page tab list": "tablist",
    "combo box": "combobox",
    "text": "text",
    "password text": "password",
    "entry": "text",
    "spin button": "spinbox",
    "slider": "slider",
    "link": "link",
    "tree item": "tree_item",
    "table cell": "cell",
    "list item": "list_item",
    "icon": "icon",
    "label": "label",
    "static": "label",
    "heading": "heading",
    "frame": "window",
    "dialog": "dialog",
    "alert": "alert",
    "file chooser": "dialog",
    "document web": "document",
    "document frame": "document",
    "status bar": "statusbar",
    "tool bar": "toolbar",
    "scroll bar": "scrollbar",
}

INTERACTIVE_ROLES = {
    "button", "toggle", "checkbox", "radio", "menu_item", "check_menu_item",
    "radio_menu_item", "menu", "tab", "combobox", "text", "password", "spinbox",
    "slider", "link", "tree_item", "cell", "list_item", "icon",
}

EDITABLE_ROLES = {"text", "password", "spinbox", "combobox"}

# Subprocess helper script run with system python3 so gi.repository.Atspi works
# even when vm-agent itself runs inside ~/.aiw-venv without --system-site-packages.
_ATSPI_WORKER = r"""
import json, os, sys

def main():
    req = json.loads(sys.stdin.read() or "{}")
    op = req.get("op", "tree")
    try:
        import gi
        gi.require_version("Atspi", "2.0")
        from gi.repository import Atspi
    except Exception as e:
        print(json.dumps({"ok": False, "available": False, "error": f"AT-SPI2 unavailable: {e}"}))
        return

    try:
        Atspi.init()
    except Exception:
        pass

    try:
        desktop = Atspi.get_desktop(0)
    except Exception as e:
        print(json.dumps({"ok": False, "available": False, "error": f"Atspi.get_desktop failed: {e}"}))
        return

    if desktop is None:
        print(json.dumps({"ok": False, "available": False, "error": "AT-SPI2 desktop is None (check DBUS_SESSION_BUS_ADDRESS / at-spi2-core)"}))
        return

    if op == "status":
        try:
            n = desktop.get_child_count()
        except Exception:
            n = 0
        print(json.dumps({"ok": True, "available": True, "apps": n}))
        return

    def resolve_path(path):
        node = desktop
        for idx in path:
            if node is None:
                return None
            if idx < 0 or idx >= node.get_child_count():
                return None
            node = node.get_child_at_index(idx)
        return node

    if op == "action":
        path = req.get("path") or []
        node = resolve_path(path)
        if node is None:
            print(json.dumps({"ok": False, "error": "node path no longer valid"}))
            return
        try:
            n_act = node.get_n_actions()
        except Exception:
            n_act = 0
        if n_act <= 0:
            print(json.dumps({"ok": False, "error": "node has no AT-SPI actions"}))
            return
        prefer = ("click", "press", "activate", "open", "toggle", "jump")
        chosen = 0
        chosen_name = ""
        names = []
        for i in range(n_act):
            try:
                nm = (node.get_action_name(i) or "").lower()
            except Exception:
                nm = ""
            names.append(nm)
        for p in prefer:
            for i, nm in enumerate(names):
                if p == nm or p in nm:
                    chosen, chosen_name = i, nm
                    break
            if chosen_name:
                break
        if not chosen_name:
            chosen_name = names[0] if names else "action0"
        try:
            ok = bool(node.do_action(chosen))
            print(json.dumps({"ok": ok, "action": chosen_name}))
        except Exception as e:
            print(json.dumps({"ok": False, "error": str(e)}))
        return

    if op == "set_text":
        path = req.get("path") or []
        text = str(req.get("text") or "")
        clear = bool(req.get("clear", False))
        node = resolve_path(path)
        if node is None:
            print(json.dumps({"ok": False, "error": "node path no longer valid"}))
            return
        try:
            ed = node.get_editable_text_iface()
        except Exception:
            ed = None
        if ed is None:
            print(json.dumps({"ok": False, "error": "node does not implement EditableText"}))
            return
        try:
            try:
                comp = node.get_component_iface()
                if comp is not None:
                    comp.grab_focus()
            except Exception:
                pass
            def _read_cur():
                try:
                    ti = node.get_text_iface()
                    if ti is None:
                        return ""
                    cc = ti.get_character_count()
                    if cc > 0:
                        return ti.get_text(0, min(cc, 4096)) or ""
                    return ti.get_text(0, -1) or ""
                except Exception:
                    return ""
            cur = _read_cur()
            target = text if clear else (cur + text)
            ok = False
            try:
                ok = bool(ed.set_text_contents(target))
            except Exception:
                ok = False
            after_txt = _read_cur()
            if (not ok or (target and after_txt != target)) and hasattr(ed, "insert_text"):
                try:
                    if clear and cur and hasattr(ed, "delete_text"):
                        ed.delete_text(0, len(cur))
                    pos = 0 if clear else len(_read_cur())
                    ok2 = bool(ed.insert_text(pos, text, len(text.encode("utf-8"))))
                    after_txt = _read_cur()
                    ok = ok or ok2
                except Exception:
                    pass
            # If AT-SPI reported ok but the field's text didn't actually update (some GTK/Qt widgets ignore EditableText),
            # signal ok=False so caller falls back to X11 click + keyboard type.
            if target and after_txt == cur and after_txt != target:
                print(json.dumps({"ok": False, "error": "EditableText did not change value"}))
            else:
                print(json.dumps({"ok": ok, "method": "atspi_editable_text", "value": after_txt[:120]}))
        except Exception as e:
            print(json.dumps({"ok": False, "error": str(e)}))
        return

    # op == "tree"
    app_filter = (req.get("app") or "").strip().lower()
    all_windows = bool(req.get("all_windows", False))
    max_depth = max(1, min(30, int(req.get("max_depth", 16))))
    max_nodes = max(10, min(400, int(req.get("max_nodes", 220))))

    def get_states(obj):
        out = set()
        try:
            ss = obj.get_state_set()
            if ss is None:
                return out
            checks = [
                ("active", Atspi.StateType.ACTIVE),
                ("focused", Atspi.StateType.FOCUSED),
                ("showing", Atspi.StateType.SHOWING),
                ("visible", Atspi.StateType.VISIBLE),
                ("enabled", Atspi.StateType.ENABLED),
                ("sensitive", Atspi.StateType.SENSITIVE),
                ("editable", Atspi.StateType.EDITABLE),
                ("checked", Atspi.StateType.CHECKED),
                ("selected", Atspi.StateType.SELECTED),
                ("expanded", Atspi.StateType.EXPANDED),
                ("focusable", Atspi.StateType.FOCUSABLE),
            ]
            for label, st in checks:
                if ss.contains(st):
                    out.add(label)
        except Exception:
            pass
        return out

    def get_rect(obj):
        try:
            comp = obj.get_component_iface()
            if comp is None:
                return (0, 0, 0, 0)
            ext = comp.get_extents(Atspi.CoordType.SCREEN)
            x, y, w, h = int(ext.x), int(ext.y), int(ext.width), int(ext.height)
            # GTK collapsed/hidden menu items report INT32_MIN (-2147483648) or garbage bounds
            if abs(x) > 100000 or abs(y) > 100000 or w < 0 or h < 0 or w > 100000 or h > 100000:
                return (0, 0, 0, 0)
            return (x, y, w, h)
        except Exception:
            return (0, 0, 0, 0)

    def get_text_value(obj, role_raw):
        if role_raw == "password text":
            try:
                ti = obj.get_text_iface()
                if ti is not None and (ti.get_character_count() > 0 or bool(ti.get_text(0, -1))):
                    return "••••"
            except Exception:
                pass
            return ""
        try:
            ti = obj.get_text_iface()
            if ti is not None:
                cc = ti.get_character_count()
                if 0 < cc <= 4096:
                    t = (ti.get_text(0, min(cc, 200)) or "").strip()
                    if t:
                        return t
                else:
                    t = (ti.get_text(0, -1) or "").strip()[:200]
                    if t:
                        return t
        except Exception:
            pass
        try:
            vi = obj.get_value_iface()
            if vi is not None:
                v = vi.get_current_value()
                if v is not None:
                    return str(v)
        except Exception:
            pass
        return ""

    def get_actions(obj):
        acts = []
        try:
            n = obj.get_n_actions()
            for i in range(min(n, 4)):
                nm = (obj.get_action_name(i) or "").strip().lower()
                if nm and nm not in acts:
                    acts.append(nm)
        except Exception:
            pass
        return acts

    # Collect candidate top-level windows: (is_active, app_idx, win_idx, app_name, win_name, win_obj)
    windows = []
    try:
        n_apps = desktop.get_child_count()
    except Exception:
        n_apps = 0

    for ai in range(n_apps):
        try:
            app = desktop.get_child_at_index(ai)
            if app is None:
                continue
            app_name = (app.get_name() or "").strip()
        except Exception:
            continue
        if app_filter and app_filter not in app_name.lower():
            continue
        try:
            n_wins = app.get_child_count()
        except Exception:
            continue
        for wi in range(n_wins):
            try:
                win = app.get_child_at_index(wi)
                if win is None:
                    continue
                st = get_states(win)
                if "showing" not in st and "visible" not in st:
                    continue
                x, y, w, h = get_rect(win)
                if w <= 1 and h <= 1 and "active" not in st:
                    continue
                wname = (win.get_name() or "").strip()
                role_raw = (win.get_role_name() or "").strip().lower()
                # Skip XFCE desktop root background when looking for active app windows unless explicitly requested
                if not all_windows and app_name.lower() in ("xfdesktop",) and "active" not in st:
                    continue
                windows.append((1 if "active" in st else 0, ai, wi, app_name, wname, win, role_raw))
            except Exception:
                continue

    if not all_windows:
        active = [w for w in windows if w[0] == 1]
        if active:
            selected = active
        else:
            # Prefer non-panel windows if any exist
            non_panel = [w for w in windows if w[3].lower() not in ("xfce4-panel", "xfdesktop")]
            selected = (non_panel[:2] if non_panel else windows[:2])
    else:
        selected = windows

    raw_nodes = []
    primary_app = selected[0][3] if selected else ""
    primary_win = selected[0][4] if selected else ""

    def walk(obj, path, depth, app_name, win_name):
        if len(raw_nodes) >= max_nodes or depth > max_depth or obj is None:
            return
        try:
            role_raw = (obj.get_role_name() or "").strip().lower()
            name = (obj.get_name() or "").strip()
        except Exception:
            return
        st = get_states(obj)
        # Skip explicitly hidden subtrees (panels/tabs not currently showing)
        if depth > 0 and "showing" not in st and "visible" not in st:
            return
        x, y, w, h = get_rect(obj)
        acts = get_actions(obj)
        val = get_text_value(obj, role_raw)
        if val == name:
            val = ""

        keep_states = [s for s in ("focused", "editable", "checked", "selected", "expanded") if s in st]
        if "enabled" not in st and "sensitive" not in st and (acts or "focusable" in st):
            keep_states.append("disabled")

        is_interactive = bool(acts) or ("editable" in st) or ("focusable" in st and (name or val))
        has_box = (w > 0 and h > 0)
        has_info = bool(name or val)

        if depth > 0 and (is_interactive or (has_info and has_box)):
            if has_box or acts:
                raw_nodes.append({
                    "role_raw": role_raw,
                    "name": name[:120],
                    "value": val[:120],
                    "x": x, "y": y, "w": w, "h": h,
                    "actions": acts,
                    "states": keep_states,
                    "app": app_name,
                    "window": win_name,
                    "path": list(path),
                })

        if len(raw_nodes) >= max_nodes or depth >= max_depth:
            return
        try:
            cc = obj.get_child_count()
        except Exception:
            return
        # Cap huge virtual lists/tables so traversal stays fast
        limit = min(cc, 120)
        for i in range(limit):
            if len(raw_nodes) >= max_nodes:
                break
            try:
                ch = obj.get_child_at_index(i)
            except Exception:
                continue
            if ch is not None:
                walk(ch, path + [i], depth + 1, app_name, win_name)

    for _act, ai, wi, app_name, win_name, win, _rr in selected:
        walk(win, [ai, wi], 0, app_name, win_name)

    print(json.dumps({
        "ok": True,
        "available": True,
        "app": primary_app,
        "window": primary_win,
        "window_count": len(selected),
        "raw_nodes": raw_nodes,
    }, ensure_ascii=False))

if __name__ == "__main__":
    main()
"""


def _system_python() -> str:
    """Prefer system /usr/bin/python3 where apt-installed python3-gi / gir1.2-atspi-2.0 live."""
    for cand in ("/usr/bin/python3", shutil.which("python3"), sys.executable):
        if cand and os.path.exists(cand):
            return cand
    return sys.executable


def discover_atspi_env(base_env: Optional[dict[str, str]] = None) -> dict[str, str]:
    """Build an environment dict with DISPLAY and DBUS_SESSION_BUS_ADDRESS for AT-SPI2.

    `vm-agent` often runs under a systemd user service or detached cloud wrapper where
    `DBUS_SESSION_BUS_ADDRESS` is not inherited from XFCE's `dbus-launch`. We inspect
    `/proc/<pid>/environ` of the user's desktop session processes and `/run/user/<uid>/bus`
    so AT-SPI2 connects reliably on both LightDM (:0) and TigerVNC/XFCE (:1).
    """
    env = dict(os.environ)
    if base_env:
        env.update(base_env)
    env.setdefault("DISPLAY", ":0")
    env["NO_AT_BRIDGE"] = "0"
    env.setdefault("GTK_MODULES", "gail:atk-bridge")
    env.setdefault("QT_ACCESSIBILITY", "1")
    env.setdefault("ACCESSIBILITY_ENABLED", "1")

    if env.get("DBUS_SESSION_BUS_ADDRESS"):
        return env

    uid = os.getuid() if hasattr(os, "getuid") else None
    # 1) Try to inherit DBUS_SESSION_BUS_ADDRESS / AT_SPI_BUS_ADDRESS from running desktop session procs
    proc_root = Path("/proc")
    if uid is not None and proc_root.is_dir():
        targets = ("at-spi-bus-launcher", "xfce4-session", "xfwm4", "xfce4-panel", "gnome-session", "dbus-daemon")
        found_dbus = ""
        found_atspi = ""
        for entry in proc_root.iterdir():
            if not entry.name.isdigit():
                continue
            try:
                if entry.stat().st_uid != uid:
                    continue
                comm = (entry / "comm").read_text(errors="ignore").strip()
                if comm not in targets:
                    continue
                raw = (entry / "environ").read_bytes()
            except OSError:
                continue
            kv: dict[str, str] = {}
            for chunk in raw.split(b"\x00"):
                if b"=" in chunk:
                    k, v = chunk.split(b"=", 1)
                    kv[k.decode("utf-8", "ignore")] = v.decode("utf-8", "ignore")
            if kv.get("DISPLAY") and env.get("DISPLAY") and kv["DISPLAY"] != env["DISPLAY"]:
                # Prefer a process matching our target DISPLAY, keep looking if mismatched
                if not found_dbus and kv.get("DBUS_SESSION_BUS_ADDRESS"):
                    found_dbus = kv["DBUS_SESSION_BUS_ADDRESS"]
                continue
            if kv.get("DBUS_SESSION_BUS_ADDRESS"):
                env["DBUS_SESSION_BUS_ADDRESS"] = kv["DBUS_SESSION_BUS_ADDRESS"]
                if kv.get("AT_SPI_BUS_ADDRESS"):
                    env["AT_SPI_BUS_ADDRESS"] = kv["AT_SPI_BUS_ADDRESS"]
                return env
            if kv.get("AT_SPI_BUS_ADDRESS") and not found_atspi:
                found_atspi = kv["AT_SPI_BUS_ADDRESS"]
        if found_dbus:
            env["DBUS_SESSION_BUS_ADDRESS"] = found_dbus
        if found_atspi and not env.get("AT_SPI_BUS_ADDRESS"):
            env["AT_SPI_BUS_ADDRESS"] = found_atspi

    # 2) Fallback: systemd user bus socket
    if uid is not None and not env.get("DBUS_SESSION_BUS_ADDRESS"):
        bus_sock = f"/run/user/{uid}/bus"
        if os.path.exists(bus_sock):
            env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={bus_sock}"
    return env


def normalize_nodes(raw_nodes: list[dict[str, Any]], max_nodes: int = 220) -> list[dict[str, Any]]:
    """Normalize roles, filter noisy duplicates, compute centers, and assign 0-based indexes."""
    out: list[dict[str, Any]] = []
    seen_sig: set[tuple] = set()
    for r in raw_nodes:
        if len(out) >= max_nodes:
            break
        role_raw = str(r.get("role_raw") or r.get("role") or "unknown").strip().lower()
        role = ROLE_ALIASES.get(role_raw, role_raw.replace(" ", "_"))
        name = " ".join(str(r.get("name") or "").split())[:120]
        value = " ".join(str(r.get("value") or "").split())[:120]
        if role == "password" and value:
            value = "••••"
        x = int(r.get("x") or 0)
        y = int(r.get("y") or 0)
        w = int(r.get("w") or 0)
        h = int(r.get("h") or 0)
        # Drop GTK collapsed/offscreen items with INT32_MIN (-2147483648) or absurd coordinates
        if abs(x) > 100000 or abs(y) > 100000 or w < 0 or h < 0 or w > 100000 or h > 100000:
            continue
        actions = [str(a).lower() for a in (r.get("actions") or []) if a]
        states = [str(s).lower() for s in (r.get("states") or []) if s]

        # Skip pure layout containers that carry no label/value/action
        if role in ("panel", "filler", "scroll_pane", "viewport", "split_pane", "layered_pane",
                    "root_pane", "glass_pane", "grouping", "section", "separator") and not (name or value or actions):
            continue
        # Skip collapsed menu items / hidden controls that have zero bounding box
        if (w <= 0 or h <= 0) and (role in ("menu_item", "check_menu_item", "radio_menu_item") or not actions):
            continue

        cx = x + w // 2 if w > 0 else x
        cy = y + h // 2 if h > 0 else y
        dedup_key = (role, name, value, x // 4, y // 4, w // 4, h // 4)
        if dedup_key in seen_sig:
            continue
        seen_sig.add(dedup_key)

        out.append({
            "index": len(out),
            "role": role,
            "name": name,
            "value": value,
            "x": x, "y": y, "w": w, "h": h,
            "cx": cx, "cy": cy,
            "actions": actions,
            "states": states,
            "app": str(r.get("app") or ""),
            "window": str(r.get("window") or ""),
            "path": list(r.get("path") or []),
        })
    return out


def format_tree(nodes: list[dict[str, Any]], window: str = "", app: str = "",
                max_lines: int = 120, max_chars: int = 6000) -> str:
    """Format normalized nodes into a compact, LLM-friendly accessibility tree."""
    header = f'Window: {window or "(unknown)"}'
    if app:
        header += f" (app: {app})"
    header += f" [{len(nodes)} elements]"
    if not nodes:
        return header + "\n(no accessible elements found)"

    lines = [header]
    total_chars = len(header)
    for n in nodes[:max_lines]:
        parts = [f"[{n['index']}]", n["role"]]
        if n["name"]:
            parts.append(json.dumps(n["name"], ensure_ascii=False))
        if n["value"]:
            parts.append(f"val={json.dumps(n['value'], ensure_ascii=False)}")
        parts.append(f"({n['x']},{n['y']},{n['w']},{n['h']})")
        if n["actions"]:
            parts.append("act:" + ",".join(n["actions"][:2]))
        if n["states"]:
            parts.append(" ".join(n["states"][:3]))
        line = " ".join(parts)
        if total_chars + len(line) + 1 > max_chars:
            lines.append(f"... ({len(nodes) - (len(lines) - 1)} more elements omitted)")
            break
        lines.append(line)
        total_chars += len(line) + 1
    else:
        if len(nodes) > max_lines:
            lines.append(f"... ({len(nodes) - max_lines} more elements omitted)")
    return "\n".join(lines)


def tree_signature(nodes: list[dict[str, Any]], window: str = "", app: str = "") -> str:
    """Stable digest of the visible UI tree for post-action change detection."""
    parts = [window or "", app or "", str(len(nodes))]
    for n in nodes[:80]:
        parts.append(
            f"{n['role']}|{n['name']}|{n['value']}|{','.join(n['states'])}|{n['cx'] // 8},{n['cy'] // 8}"
        )
    return hashlib.sha1("\n".join(parts).encode("utf-8", "ignore")).hexdigest()[:16]


class SubprocessAtspiProvider:
    """Runs AT-SPI2 queries in a bounded-timeout system python3 subprocess."""

    def __init__(self, base_env: Optional[dict[str, str]] = None, timeout: float = 6.0):
        self.base_env = dict(base_env or {})
        self.timeout = timeout

    def _call_sync(self, req: dict[str, Any]) -> dict[str, Any]:
        env = discover_atspi_env(self.base_env)
        py = _system_python()
        try:
            proc = subprocess.run(
                [py, "-c", _ATSPI_WORKER],
                input=json.dumps(req, ensure_ascii=False),
                text=True,
                capture_output=True,
                env=env,
                timeout=self.timeout,
            )
        except subprocess.TimeoutExpired:
            return {"ok": False, "available": True, "error": f"AT-SPI2 timed out after {self.timeout}s"}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "available": False, "error": f"AT-SPI2 subprocess failed: {e}"}

        out = (proc.stdout or "").strip()
        if not out:
            err = (proc.stderr or "").strip()[:300]
            return {"ok": False, "available": False, "error": err or f"AT-SPI2 exited {proc.returncode}"}
        # Take the last JSON line in case GTK/GLib emitted warnings to stdout
        for line in reversed(out.splitlines()):
            line = line.strip()
            if line.startswith("{") and line.endswith("}"):
                try:
                    return json.loads(line)
                except json.JSONDecodeError:
                    continue
        return {"ok": False, "available": False, "error": f"AT-SPI2 invalid output: {out[:200]}"}

    async def status(self) -> dict[str, Any]:
        return await asyncio.to_thread(self._call_sync, {"op": "status"})

    async def tree(self, *, app: str = "", all_windows: bool = False,
                   max_depth: int = 16, max_nodes: int = 220) -> dict[str, Any]:
        return await asyncio.to_thread(self._call_sync, {
            "op": "tree",
            "app": app,
            "all_windows": all_windows,
            "max_depth": max_depth,
            "max_nodes": max_nodes,
        })

    async def action(self, path: list[int]) -> dict[str, Any]:
        return await asyncio.to_thread(self._call_sync, {"op": "action", "path": path})

    async def set_text(self, path: list[int], text: str, clear: bool = False) -> dict[str, Any]:
        return await asyncio.to_thread(self._call_sync, {"op": "set_text", "path": path, "text": text, "clear": clear})


class MockAtspiProvider:
    """In-memory mock desktop accessibility tree for unit tests (when backend is MockBackend)."""

    def __init__(self):
        self.window = "Mock Desktop Window"
        self.app = "mock-app"
        self.clicks: list[list[int]] = []
        self.text_value = ""
        self.toggled = False

    def _raw(self) -> list[dict[str, Any]]:
        return [
            {"role_raw": "push button", "name": "确定", "value": "", "x": 100, "y": 200, "w": 80, "h": 32,
             "actions": ["click"], "states": ["enabled", "focusable"] + (["checked"] if self.toggled else []),
             "app": self.app, "window": self.window, "path": [0, 0, 0]},
            {"role_raw": "text", "name": "输入框", "value": self.text_value, "x": 100, "y": 120, "w": 240, "h": 30,
             "actions": [], "states": ["enabled", "editable", "focusable"],
             "app": self.app, "window": self.window, "path": [0, 0, 1]},
        ]

    async def status(self) -> dict[str, Any]:
        return {"ok": True, "available": True, "apps": 1}

    async def tree(self, *, app: str = "", all_windows: bool = False,
                   max_depth: int = 16, max_nodes: int = 220) -> dict[str, Any]:
        raw = self._raw()
        if app and app.lower() not in self.app.lower():
            raw = []
        return {"ok": True, "available": True, "app": self.app, "window": self.window,
                "window_count": 1 if raw else 0, "raw_nodes": raw}

    async def action(self, path: list[int]) -> dict[str, Any]:
        self.clicks.append(list(path))
        if path == [0, 0, 0]:
            self.toggled = not self.toggled
            return {"ok": True, "action": "click"}
        return {"ok": False, "error": "no action"}

    async def set_text(self, path: list[int], text: str, clear: bool = False) -> dict[str, Any]:
        if path == [0, 0, 1]:
            self.text_value = text if clear else (self.text_value + text)
            return {"ok": True, "method": "atspi_editable_text"}
        return {"ok": False, "error": "not editable"}


class DesktopUITree:
    """Stateful desktop accessibility controller attached to Router."""

    def __init__(self, backend: DesktopBackend, provider: Optional[Any] = None):
        self.b = backend
        if provider is not None:
            self.provider = provider
        elif getattr(backend, "name", "") == "mock":
            self.provider = MockAtspiProvider()
        else:
            self.provider = SubprocessAtspiProvider(getattr(backend, "env", None))
        self.last_nodes: list[dict[str, Any]] = []
        self.last_window: str = ""
        self.last_app: str = ""
        self.last_sig: str = ""
        self._last_filter: dict[str, Any] = {}

    async def read_tree(self, *, app: str = "", all_windows: bool = False,
                        max_depth: int = 16, max_nodes: int = 220,
                        compact: bool = False) -> dict[str, Any]:
        res = await self.provider.tree(app=app, all_windows=all_windows,
                                       max_depth=max_depth, max_nodes=max_nodes)
        if not res.get("ok"):
            return {
                "ok": False,
                "available": bool(res.get("available", False)),
                "error": res.get("error") or "AT-SPI2 tree failed",
                "count": 0,
                "window": "",
                "app": "",
                "tree": "",
                "hint": ("Linux 桌面无障碍服务 (AT-SPI2) 不可用；请使用 click_element / screenshot，"
                         "或运行 deploy/vm/update-agent.sh 安装 at-spi2-core 与 python3-gi。"),
            }
        nodes = normalize_nodes(res.get("raw_nodes") or [], max_nodes=max_nodes)
        win = str(res.get("window") or "")
        app_name = str(res.get("app") or "")
        sig = tree_signature(nodes, win, app_name)
        self.last_nodes = nodes
        self.last_window = win
        self.last_app = app_name
        self.last_sig = sig
        self._last_filter = {"app": app, "all_windows": all_windows}
        tree_text = format_tree(
            nodes, window=win, app=app_name,
            max_lines=60 if compact else 120,
            max_chars=3000 if compact else 6000,
        )
        out = {
            "ok": True,
            "available": True,
            "window": win,
            "app": app_name,
            "count": len(nodes),
            "signature": sig,
            "tree": tree_text,
        }
        if not nodes:
            out["hint"] = ("当前窗口未暴露 AT-SPI2 控件（可能是 Canvas/CAD/自绘窗口，或未开启 "
                           "GTK_MODULES/QT_ACCESSIBILITY）；请改用 click_element 或浏览器工具。")
        return out

    def _lookup(self, index: int) -> Optional[dict[str, Any]]:
        if 0 <= index < len(self.last_nodes):
            return self.last_nodes[index]
        return None

    async def tap(self, *, index: Optional[int] = None, x: Optional[int] = None,
                  y: Optional[int] = None, double: bool = False, right: bool = False) -> dict[str, Any]:
        before_sig = self.last_sig
        target_desc = ""
        method = ""
        cx: Optional[int] = x
        cy: Optional[int] = y
        node: Optional[dict[str, Any]] = None

        if index is not None:
            node = self._lookup(int(index))
            if node is None:
                return {
                    "ok": False,
                    "error": f"index {index} out of range (last tree has {len(self.last_nodes)} elements; call desktop_ui_tree first)",
                }
            cx, cy = node["cx"], node["cy"]
            target_desc = f"[{node['index']}] {node['role']} {node['name']!r}".strip()
        elif cx is None or cy is None:
            return {"ok": False, "error": "desktop_ui_tap requires either `index` or (`x` and `y`)"}
        else:
            target_desc = f"({cx},{cy})"

        btn = 3 if right else 1
        rep = 2 if (double and not right) else 1

        # 1) Try native AT-SPI2 Action for single left-click by index
        atspi_tried = False
        if node is not None and not double and not right and node.get("actions") and node.get("path"):
            atspi_tried = True
            act_res = await self.provider.action(node["path"])
            if act_res.get("ok"):
                method = f"atspi:{act_res.get('action') or 'action'}"
                await asyncio.sleep(0.3)
                after = await self.read_tree(**self._last_filter, compact=True)
                changed = bool(after.get("ok") and after.get("signature") != before_sig)
                if changed or (node["w"] <= 0 or node["h"] <= 0):
                    return {
                        "ok": True,
                        "method": method,
                        "target": target_desc,
                        "x": cx, "y": cy,
                        "changed": changed,
                        "window": after.get("window", ""),
                        "app": after.get("app", ""),
                        "count": after.get("count", 0),
                        "tree": after.get("tree", ""),
                    }
                # AT-SPI2 action succeeded silently without changing UI -> fallback to real X11 mouse click

        # 2) Real X11 mouse click at center (or explicit x,y)
        if cx is None or cy is None:
            return {"ok": False, "error": f"element {target_desc} has no screen coordinates"}
        await self.b.click(int(cx), int(cy), button=btn, repeat=rep)
        method = "atspi_then_x11_click" if atspi_tried else ("x11_right_click" if right else ("x11_double_click" if double else "x11_click"))
        await asyncio.sleep(0.35)
        after = await self.read_tree(**self._last_filter, compact=True)
        changed = bool(after.get("ok") and after.get("signature") != before_sig)
        return {
            "ok": True,
            "method": method,
            "target": target_desc,
            "x": int(cx), "y": int(cy),
            "changed": changed,
            "window": after.get("window", ""),
            "app": after.get("app", ""),
            "count": after.get("count", 0),
            "tree": after.get("tree", ""),
        }

    async def type_text(self, *, text: str, index: Optional[int] = None,
                        clear: bool = False, enter: bool = False, secret: bool = False) -> dict[str, Any]:
        before_sig = self.last_sig
        node: Optional[dict[str, Any]] = None
        target_desc = "focused element"
        method = "x11_type"

        if index is not None:
            node = self._lookup(int(index))
            if node is None:
                return {
                    "ok": False,
                    "error": f"index {index} out of range (last tree has {len(self.last_nodes)} elements; call desktop_ui_tree first)",
                }
            target_desc = f"[{node['index']}] {node['role']} {node['name']!r}".strip()

        used_atspi = False
        if node is not None and not enter and node.get("path") and (
            "editable" in node.get("states", []) or node["role"] in EDITABLE_ROLES
        ):
            ed = await self.provider.set_text(node["path"], text, clear=clear)
            if ed.get("ok"):
                used_atspi = True
                method = "atspi_editable_text"

        if not used_atspi:
            if node is not None and node["w"] > 0 and node["h"] > 0:
                await self.b.click(int(node["cx"]), int(node["cy"]), button=1, repeat=1)
                await asyncio.sleep(0.15)
            if clear:
                await self.b.key("ctrl+a")
                await asyncio.sleep(0.08)
                await self.b.key("BackSpace")
                await asyncio.sleep(0.08)
            if text:
                await self.b.type(text)
            if enter:
                await asyncio.sleep(0.08)
                await self.b.key("Return")
            method = "x11_type_enter" if enter else "x11_type"

        await asyncio.sleep(0.3)
        after = await self.read_tree(**self._last_filter, compact=True)
        changed = bool(after.get("ok") and after.get("signature") != before_sig)
        return {
            "ok": True,
            "method": method,
            "target": target_desc,
            "typed_len": len(text),
            "changed": changed,
            "window": after.get("window", ""),
            "app": after.get("app", ""),
            "count": after.get("count", 0),
            "tree": after.get("tree", ""),
        }


def status(base_env: Optional[dict[str, str]] = None) -> dict[str, Any]:
    """Synchronous AT-SPI2 availability probe for vm-agent heartbeat / health."""
    p = SubprocessAtspiProvider(base_env, timeout=2.5)
    res = p._call_sync({"op": "status"})
    return {
        "available": bool(res.get("available")),
        "apps": int(res.get("apps") or 0) if res.get("ok") else 0,
        **({"error": str(res.get("error"))[:200]} if not res.get("ok") and res.get("error") else {}),
    }
