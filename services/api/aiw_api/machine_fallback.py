"""v4.0.21 电脑离线 / 不存在时自动改用默认电脑，以及「把任务交给…」(handover).

Fallback (resolve): a request that names a computer which is not in the machines table (a stale id kept by the iOS
app, a deleted VM) or which does not answer its health probe goes to the default computer instead of failing with
404 "machine not found". The default is kv "default_machine" (set in 设置 or moved here by a handover), else the first
configured computer (settings.machines[0]), else the first computer in the table. When the default itself is offline,
the first other computer that is online takes it. The caller gets a notice it shows to the user:
「原电脑「X」离线，已改用「Y」」. Phone ids (iphone:<device>) and auto ids are never touched here.
When no computer is online at all the caller raises NoMachineOnline (HTTP 503 「没有在线的电脑」).

Handover (handover): everything bound to one computer is rebound to another: queued tasks not yet started, scheduled
routines, automations (row + recipe), price watches, check-in sites, webhooks, engine conversations and engine
defaults, the 小红书 setting, the computer roles (code_machine / backup / role), and the default computer setting.
Interrupted runs are listed (restarted on the target only when asked, as a continuation); running ones and engine
group projects (their git worktrees live on the old computer) are listed, never moved.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Optional

log = logging.getLogger("aiw.machine_fallback")

KEY = "default_machine"
NOTE_KV = "task_machine_note:{}"
# submit() sources whose offline computer is swapped at start: scheduled routines / automations and webhooks (chat and
# /api/tasks are resolved by their endpoints). Runs that need the logged-in browser of THEIR computer (签到 checkin,
# 价格监控 watch_order, 小红书 xhs) keep it, as shopwatch always did ("never borrow another computer"); so do dispatch
# children, resume after a restart and retry/continue. Every source still swaps a computer that no longer exists.
OFFLINE_SOURCES = ("routine", "webhook")
PROBE_TTL = 30.0


class NoMachineOnline(RuntimeError):
    """No computer can take the task (none configured, or none online)."""


def _is_phone(mid) -> bool:
    try:
        from . import phone_target as _pt
        return _pt.is_phone(mid)
    except Exception:  # noqa: BLE001
        return str(mid or "").startswith("iphone:")


def _is_auto(mid) -> bool:
    try:
        from . import phone_target as _pt
        return _pt.is_auto(mid)
    except Exception:  # noqa: BLE001
        return False


def name_of(store, mid: Optional[str]) -> str:
    m = store.machine(mid) if (store is not None and mid) else None
    return (m or {}).get("name") or (mid or "未指定的电脑")


def configured_default(store, settings=None) -> Optional[str]:
    """The default computer: kv default_machine, else settings.machines[0], else the first row. Only ids that exist."""
    ids = [m["id"] for m in store.machines()]
    want = store.kv_get(KEY, None)
    if isinstance(want, dict):
        want = want.get("id")
    if want and want in ids:
        return want
    for mc in (getattr(settings, "machines", None) or []):
        if getattr(mc, "id", None) in ids:
            return mc.id
    return ids[0] if ids else None


def set_default(store, mid: Optional[str]) -> Optional[str]:
    if mid and not store.machine(mid):
        raise KeyError(mid)
    store.kv_set(KEY, mid or None)
    return mid


async def is_online(sessions, mid: str, timeout: float = 4.0) -> bool:
    """A computer that can take a task now: busy (it is running one), a ready cloud computer (a paused one is woken by
    the task's start), or a local one whose agent answers health (cached PROBE_TTL; one retry on a miss)."""
    if sessions is None or not mid:
        return False
    store = sessions.store
    if not store.machine(mid):
        return False
    try:
        if sessions.busy_session(mid):
            return True
    except Exception:  # noqa: BLE001
        pass
    cloud = getattr(sessions, "cloud", None)
    try:
        if cloud is not None and cloud.is_cloud(mid):
            return ((cloud.entry(mid) or {}).get("status") or "") == "ready"
    except Exception:  # noqa: BLE001
        pass
    cache = getattr(sessions, "_health", None)
    if isinstance(cache, dict):
        c = cache.get(mid)
        if c and time.time() - c[0] < PROBE_TTL:
            return bool(c[1])
    ok = False
    for _ in range(2):   # a single slow / reconnecting probe is not "offline"
        try:
            h = await asyncio.wait_for(sessions.computer(mid).health(), timeout)
            ok = bool(h.success and ((h.result or {}).get("ok", True) if isinstance(h.result, dict) else True))
        except Exception:  # noqa: BLE001
            ok = False
        if ok:
            break
    if isinstance(cache, dict):
        cache[mid] = (time.time(), ok)
    return ok


async def pick_online(sessions, settings=None, exclude: Optional[str] = None) -> Optional[str]:
    """The default computer when it is online, else the first other online one (table order)."""
    store = sessions.store
    d = configured_default(store, settings)
    order = ([d] if d else []) + [m["id"] for m in store.machines() if m["id"] != d]
    for mid in order:
        if mid == exclude:
            continue
        if await is_online(sessions, mid):
            return mid
    return None


def notice_text(n: dict) -> str:
    why = "不存在" if n.get("reason") == "unknown" else "离线"
    return f"原电脑「{n.get('from_name') or n.get('from')}」{why}，已改用「{n.get('to_name') or n.get('to')}」"


async def resolve(sessions, mid: Optional[str], settings=None, *, check_online: bool = True,
                  strict: bool = True) -> tuple[Optional[str], Optional[dict]]:
    """(machine id to use, notice or None). Unknown id -> the default computer when online, else the first online one;
    offline id -> the first other online one. When no computer is online: an offline (known) id is kept as it is (the
    task waits for / wakes it, as before); an unknown id raises NoMachineOnline when strict, else gets the default."""
    if not mid or _is_phone(mid) or _is_auto(mid) or sessions is None:
        return mid, None
    store = sessions.store
    known = bool(store.machine(mid))
    if known and (not check_online or await is_online(sessions, mid)):
        return mid, None
    reason = "offline" if known else "unknown"
    to = await pick_online(sessions, settings, exclude=mid) if (check_online or not known) else None
    if not to:
        if known:
            return mid, None
        if strict:
            raise NoMachineOnline("没有在线的电脑")
        to = configured_default(store, settings)
        if not to:
            raise NoMachineOnline("没有在线的电脑")
    n = {"from": mid, "from_name": (store.machine(mid) or {}).get("name") or mid, "to": to,
         "to_name": name_of(store, to), "reason": reason}
    n["text"] = notice_text(n)
    log.info("machine fallback: %s", n["text"])
    return to, n


async def resolve_request(sessions, mid: Optional[str], settings=None) -> tuple[Optional[str], Optional[dict]]:
    """For a request a client sent (chat send, POST /api/tasks, 继续): also 'auto:<computer>' (iOS 自动识别 keeps the
    computer after the colon), which becomes 'auto:<the computer used>'. Phone ids and bare 'auto' pass through."""
    if not mid or _is_phone(mid):
        return mid, None
    if _is_auto(mid):
        from . import phone_target as _pt
        inner = _pt.auto_fallback(mid)
        if not inner:
            return mid, None
        to, n = await resolve(sessions, inner, settings)
        if n:
            n = {**n, "from_id": mid, "to_id": f"auto:{to}"}
        return (f"auto:{to}" if to else mid), n
    to, n = await resolve(sessions, mid, settings)
    if n:
        n = {**n, "from_id": mid, "to_id": to}
    return to, n


def resolve_known(store, mid: Optional[str], settings=None) -> tuple[Optional[str], Optional[dict]]:
    """Sync, no probe: an unknown id goes to the default computer (used deep in submit, where no probe is wanted)."""
    if not mid or _is_phone(mid) or _is_auto(mid) or store.machine(mid):
        return mid, None
    to = configured_default(store, settings)
    if not to:
        raise NoMachineOnline("没有在线的电脑")
    n = {"from": mid, "from_name": mid, "to": to, "to_name": name_of(store, to), "reason": "unknown"}
    n["text"] = notice_text(n)
    return to, n


# ------------------------------------------------------------------------------------------------ handover
def _table_exists(store, name: str) -> bool:
    try:
        return bool(store._x("SELECT name FROM sqlite_master WHERE type='table' AND name=?", (name,)))
    except Exception:  # noqa: BLE001
        return False


def _cols(store, table: str) -> set:
    try:
        return {r["name"] for r in store._x(f"PRAGMA table_info({table})")}
    except Exception:  # noqa: BLE001
        return set()


def _rebind_col(store, table: str, src: str, dst: str, where: str = "", params: tuple = ()) -> int:
    if not _table_exists(store, table) or "machine_id" not in _cols(store, table):
        return 0
    rows = store._x(f"SELECT id FROM {table} WHERE machine_id=?{where}", (src, *params))
    if rows:
        store._x(f"UPDATE {table} SET machine_id=? WHERE machine_id=?{where}", (dst, src, *params))
    return len(rows)


async def handover(sessions, src: str, dst: str, settings=None, restart_interrupted: bool = False) -> dict:
    """Rebind everything bound to computer `src` to computer `dst`. Returns counts per kind plus what was left."""
    store = sessions.store
    if src == dst:
        raise ValueError("不能交给同一台电脑")
    if not store.machine(dst):
        raise KeyError(dst)
    counts: dict = {}
    left: dict = {}

    # 1) tasks not started yet (queued): they run on dst in their order
    queued = [r for r in store.tasks_by_status(("queued",)) if r.get("machine_id") == src]
    for r in queued:
        store._x("UPDATE tasks SET machine_id=? WHERE id=?", (dst, r["id"]))
    counts["queued_tasks"] = len(queued)

    # 2) running / waiting runs on src: never moved (their session lives on src); listed
    try:
        from .sessions import LIVE_STATES
    except Exception:  # noqa: BLE001
        LIVE_STATES = ("running", "paused", "takeover", "waiting_confirm", "waiting_input")
    running = [r for r in store.tasks_by_status(tuple(LIVE_STATES)) if r.get("machine_id") == src]
    if running:
        left["running_tasks"] = [{"id": r["id"], "title": (r.get("prompt") or "")[:60], "status": r["status"]}
                                 for r in running]

    # 3) interrupted runs (API restart / computer gone): listed; restarted on dst as a continuation only when asked
    try:
        inter = [r for r in store.tasks_by_status(("interrupted",))
                 if r.get("machine_id") == src and not r.get("parent_id")]
    except Exception:  # noqa: BLE001
        inter = []
    inter = [r for r in inter if time.time() - (r.get("updated_at") or 0) < 7 * 86400]
    restarted = []
    if inter and restart_interrupted:
        seen = set()
        for r in inter:
            root = r.get("continues") or r["id"]
            if root in seen:
                continue
            seen.add(root)
            try:
                res = await sessions.continue_task(r["id"], "", machine_id=dst, mode="resume")
                restarted.append((res.get("task") or {}).get("id"))
            except Exception as e:  # noqa: BLE001
                log.warning("handover restart %s: %s", r["id"], e)
    counts["interrupted_restarted"] = len([x for x in restarted if x])
    if inter and not restart_interrupted:
        left["interrupted_tasks"] = [{"id": r["id"], "title": (r.get("prompt") or "")[:60]} for r in inter]

    # 4) tables that store a computer per row
    counts["routines"] = _rebind_col(store, "routines", src, dst)
    counts["webhooks"] = _rebind_col(store, "webhooks", src, dst)
    counts["checkin_sites"] = _rebind_col(store, "checkin_sites", src, dst)
    counts["watches"] = _rebind_col(store, "watches", src, dst)                  # 价格监控 (shopwatch)
    counts["engine_convs"] = _rebind_col(store, "bot_convs", src, dst)           # 引擎对话
    n_auto = 0
    if _table_exists(store, "automations"):   # automations: the row and the machine_id inside its recipe JSON
        cols = _cols(store, "automations")
        for r in store._x("SELECT * FROM automations"):
            hit = False
            if "machine_id" in cols and r.get("machine_id") == src:
                hit = True
            rec = None
            if "recipe" in cols and r.get("recipe"):
                try:
                    rec = json.loads(r["recipe"])
                except Exception:  # noqa: BLE001
                    rec = None
                if isinstance(rec, dict) and rec.get("machine_id") == src:
                    rec["machine_id"] = dst
                    hit = True
                else:
                    rec = None
            if not hit:
                continue
            if "machine_id" in cols and r.get("machine_id") == src:
                store._x("UPDATE automations SET machine_id=? WHERE id=?", (dst, r["id"]))
            if rec is not None:
                store._x("UPDATE automations SET recipe=? WHERE id=?", (json.dumps(rec, ensure_ascii=False), r["id"]))
            n_auto += 1
    counts["automations"] = n_auto
    n_eng = 0
    if _table_exists(store, "bot_engine_cfg"):   # 引擎默认电脑 (配置)
        for r in store._x("SELECT bot, data FROM bot_engine_cfg"):
            try:
                d = json.loads(r["data"] or "{}")
            except Exception:  # noqa: BLE001
                continue
            if isinstance(d, dict) and d.get("machine_id") == src:
                d["machine_id"] = dst
                store._x("UPDATE bot_engine_cfg SET data=?, updated_at=? WHERE bot=?",
                         (json.dumps(d, ensure_ascii=False), time.time(), r["bot"]))
                n_eng += 1
    counts["engine_defaults"] = n_eng
    if _table_exists(store, "bot_groups"):   # group projects keep their worktrees on src: listed, not moved
        gs = store._x("SELECT id, title FROM bot_groups WHERE machine_id=?", (src,))
        if gs:
            left["engine_groups"] = [{"id": g["id"], "title": g.get("title") or ""} for g in gs]

    # 5) kv settings
    n_kv = 0
    s = store.kv_get("xhs_settings", None)
    if isinstance(s, dict) and s.get("machine_id") == src:
        s["machine_id"] = dst
        store.kv_set("xhs_settings", s)
        n_kv += 1
    counts["xhs"] = n_kv
    n_roles = 0
    try:
        from . import roles as _roles
        rc = store.kv_get(_roles.KEY, None)
    except Exception:  # noqa: BLE001
        _roles, rc = None, None
    if isinstance(rc, dict) and _roles is not None:
        for k in ("code_machine", "backup"):
            if rc.get(k) == src:
                rc[k] = dst
                n_roles += 1
        ms = rc.get("machines")
        if isinstance(ms, dict) and src in ms:
            if dst not in ms:
                ms[dst] = ms[src]
            ms.pop(src, None)
            n_roles += 1
        if n_roles:
            store.kv_set(_roles.KEY, rc)
    counts["roles"] = n_roles
    moved_default = False
    d = store.kv_get(KEY, None)
    if (d == src) or (not d and configured_default(store, settings) == src):
        store.kv_set(KEY, dst)
        moved_default = True
    counts["default_machine"] = 1 if moved_default else 0

    try:   # dst may be idle: start what was queued there
        if queued:
            await sessions.drain(dst)
    except Exception as e:  # noqa: BLE001
        log.warning("handover drain: %s", e)

    labels = {"queued_tasks": "排队任务", "interrupted_restarted": "重启的中断任务", "routines": "定时任务",
              "automations": "自动化", "watches": "价格监控", "checkin_sites": "签到", "webhooks": "Webhook",
              "engine_convs": "引擎对话", "engine_defaults": "引擎默认电脑", "xhs": "小红书设置", "roles": "电脑分工",
              "default_machine": "默认电脑"}
    parts = [f"{labels[k]} {v}" for k, v in counts.items() if v]
    text = (f"已把「{name_of(store, src)}」的任务交给「{name_of(store, dst)}」：" + ("、".join(parts) if parts else "没有需要转移的设置"))
    if left.get("running_tasks"):
        text += f"；{len(left['running_tasks'])} 个正在运行的任务留在原电脑"
    if left.get("interrupted_tasks"):
        text += f"；{len(left['interrupted_tasks'])} 个中断的任务没有自动重启（可在任务里点继续）"
    if left.get("engine_groups"):
        text += f"；{len(left['engine_groups'])} 个引擎协作项目的工作区在原电脑上，没有移动"
    return {"ok": True, "from": src, "to": dst, "from_name": name_of(store, src), "to_name": name_of(store, dst),
            "counts": counts, "total": sum(counts.values()), "left": left, "text": text}
