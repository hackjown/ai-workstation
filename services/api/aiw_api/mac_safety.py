"""v4.0.48 Mac 安全限制（硬性，不可关闭）: the same deny list as phone_safety (banking / payment / securities / crypto /
wallet apps and their URL schemes, plus the user's additions in kv phone_safety_extra), applied to the aiw Mac app's
mac_* tools. Enforced on BOTH sides:

  server  DeviceHub._call → precheck() before any mac_* call reaches the Mac: mac_open of a denied bundle id / app name /
          scheme, any action while the last known frontmost app is denied or the window shows a payment screen, typing a
          denied app's name into Spotlight. DeviceHub.on_result → scrub() drops the tree / screenshot of a denied app or
          a payment screen before the model, logs or kv see it.
  Mac     apps/mac/Sources/Safety.swift fetches GET /api/phone/safety (built-in list + the user's additions) and refuses
          the same things against the real frontmost app (NSWorkspace.frontmostApplication), and never sends its tree /
          screenshot.

Confirmation (not a refusal): risk() says which direct actions need the user's yes first — sending (type + enter, a
「发送 / Send / 提交」 button, cmd+return) and anything device_bridge.device_risk rates high. The agent loop's confirm card
covers tasks; a voice call asks out loud (screen_control.needs_confirm).
"""
from __future__ import annotations

import contextlib
import time
from typing import Any, Optional

from . import phone_safety as _ps

PREFIX = "mac_"
ESCAPE_TOOLS = ("mac_screenshot",)     # never acts (its image is scrubbed on the way back instead)

_FG: dict[str, str] = {}               # device -> last known frontmost bundle id
_NAME: dict[str, str] = {}             # device -> last known frontmost app name
_PAY: dict[str, bool] = {}
_AT: dict[str, float] = {}
STATE_TTL = 180.0


def _fresh(device_id: str = "") -> bool:
    return time.time() - (_AT.get(device_id or "") or _AT.get("") or 0) < STATE_TTL


def last_front(device_id: str = "") -> tuple[str, str]:
    if not _fresh(device_id):
        return "", ""
    k = device_id or ""
    return (_FG.get(k, "") or _FG.get("", ""), _NAME.get(k, "") or _NAME.get("", ""))


def forget(device_id: str = "") -> None:
    for d in (_FG, _NAME, _PAY, _AT):
        d.pop(device_id or "", None)


def precheck(hub, tool: str, args: Optional[dict], device_id: str = "") -> Optional[dict]:
    """None = may go to the Mac; a refusal dict otherwise (already logged)."""
    if not str(tool or "").startswith(PREFIX):
        return None
    a = args if isinstance(args, dict) else {}
    store = getattr(hub, "store", None)

    def no(why: str, app: str = "", payment: bool = False) -> dict:
        _ps.record(store, tool, why, app, device_id)
        return _ps.refusal(why, tool, app, payment)

    for s in _ps._strings(a):
        if _ps.scheme_denied(s, store):
            return no(f"链接 {s[:60]} 指向银行/支付类 App")
    if tool == "mac_open":
        bid, name = str(a.get("bundle_id") or ""), str(a.get("app") or "")
        if (bid or name) and _ps.app_denied(bid, name, store):
            return no(f"不能打开 {_ps.BUILTIN_BUNDLES.get(bid, name or bid)}", bid or name)
        return None                    # opening another app / page leaves the denied one
    if tool in ESCAPE_TOOLS:
        return None
    fg, name = last_front(device_id)
    if (fg or name) and _ps.app_denied(fg, name, store):
        return no(f"前台是 {_ps.BUILTIN_BUNDLES.get(fg, name or fg)}", fg or name)
    if _fresh(device_id) and _PAY.get(device_id or "", _PAY.get("", False)):
        return no("当前界面是支付/转账界面", fg or name, payment=True)
    tree = ""
    with contextlib.suppress(Exception):
        tree = hub.last_tree(device_id) if hasattr(hub, "last_tree") else ""
    if tree and _ps.payment_ui(tree):
        return no("当前界面是支付/转账界面", fg or name, payment=True)
    if tool == "mac_type" and (fg in ("com.apple.Spotlight", "com.apple.systemuiserver") or "spotlight" in name.lower()
                               or not (fg or name)) and _ps.name_denied(a.get("text"), store, keywords=False):
        return no(f"不能搜索/打开「{str(a.get('text'))[:30]}」", str(a.get("text"))[:40])
    return None


def with_extras(store, tool: str, args: Optional[dict]) -> Optional[dict]:
    """mac_* calls carry the user's additions so the Mac app enforces them too (it also fetches the whole list)."""
    if not str(tool or "").startswith(PREFIX) or not isinstance(args, dict):
        return args
    ex = _ps.extras(store)
    out = {k: v for k, v in args.items() if k != "_deny_extra"}
    if ex["bundles"] or ex["names"]:
        out["_deny_extra"] = ex
    return out


def scrub(store, tool: str, msg: dict, device_id: str = "") -> dict:
    """A result the Mac sent: remember its frontmost app; a denied app or a payment screen -> the data is dropped
    and the call becomes a refusal."""
    if not isinstance(msg, dict) or not str(tool or "").startswith(PREFIX) or not msg.get("ok"):
        return msg
    r = msg.get("result")
    if not isinstance(r, dict):
        return msg
    fg = str(r.get("foreground") or r.get("bundle_id") or "")
    name = str(r.get("foreground_name") or r.get("app_name") or "")
    keys = {device_id or "", ""}
    if fg or name:
        for k in keys:
            _FG[k], _NAME[k], _AT[k] = fg, name, time.time()
    elif r.get("jpeg_b64"):
        fg, name = last_front(device_id)
    why, payment = "", False
    if (fg or name) and _ps.app_denied(fg, name, store):
        why = f"前台是 {_ps.BUILTIN_BUNDLES.get(fg, name or fg)}"
    else:
        body = "\n".join(str(r.get(k)) for k in ("tree", "text", "window_title") if isinstance(r.get(k), str))
        if _ps.payment_ui(body):
            why, payment = "当前界面是支付/转账界面", True
    for k in keys:
        _PAY[k] = payment
        if payment:
            _AT[k] = time.time()
    if not why:
        return msg
    _ps.record(store, tool, why + "（结果已丢弃，没有发给模型）", fg or name, device_id)
    ref = _ps.refusal(why, tool, fg or name, payment)
    return {"ok": False, "error": ref["error"], "refused": True, "safety": True}


def risk(tool: str, args: Any, tree: str = "") -> tuple:
    """(level, why) of a mac_* call, the device_bridge scale (RISK_LOW / MEDIUM / HIGH)."""
    from .device_bridge import device_risk
    return device_risk(tool, args, tree)


__all__ = ["precheck", "scrub", "with_extras", "risk", "last_front", "forget"]
