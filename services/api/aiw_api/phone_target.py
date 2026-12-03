"""v4.0.8 「我的 iPhone」 task target (API side).

machine_id convention: ``iphone:<device_id>`` — a reserved id, never a row in the machines table. It is offered in the
new-task pickers (web composer, iOS 设置 › 在哪台电脑上做) only while 设置 › 进阶 › iPhone 界面控制 is on and a phone has
announced ui.control in its device-bridge hello (an offline phone is listed too, marked offline: its calls queue for
AIW_DEVICE_TTL and a push asks the user to open the app).

A task created with that id:
- is validated here (check) on POST /api/tasks, /api/chat/send, continue and in SessionManager.submit;
- never picks / wakes / connects a computer: the session manager gives it NoComputer, whose every action fails;
- gets only the device_ui_* tools bound to that phone, plus side-effect free tools (web_search, web_fetch, doc_ask,
  session_search) — agent_runtime/phone.py hides every built-in computer tool and adds the iPhone system prompt.
"""
from __future__ import annotations

from typing import Optional

from agent_runtime import phone as _ph
from computer_runtime import Computer
from computer_runtime.providers.base import ActionResult, ComputerProvider

PREFIX = _ph.PREFIX
LABEL = "我的 iPhone"
is_phone = _ph.is_phone_id
device_of = _ph.device_of


class PhoneTargetError(RuntimeError):
    """The iPhone target cannot take a task (switch off, phone unknown / without ui.control)."""


class NoComputerProvider(ComputerProvider):
    """The 'computer' of an iPhone task: there is none. Every action fails (and is counted, for the tests)."""

    def __init__(self, machine_id: str):
        self.machine_id = machine_id
        self.calls: list[str] = []

    async def execute(self, action: str, payload: dict | None = None, observe: bool = False,
                      timeout: float = 30.0) -> ActionResult:
        self.calls.append(action)
        return ActionResult(False, error="本任务的目标是你的 iPhone，没有电脑（不截电脑屏幕、不运行电脑上的命令）", action=action)


def computer(machine_id: str) -> Computer:
    return Computer(NoComputerProvider(machine_id), machine_id)


def _hub(store, hub=None):
    if hub is not None:
        return hub
    from . import device_bridge
    return device_bridge.existing_hub(store)


def _ui_devices(store, hub=None) -> list[dict]:
    """Phones that announced ui.control (known devices; online from the live hub when there is one)."""
    h = _hub(store, hub)
    devs = h.devices() if h is not None else [{**d, "online": False} for d in (store.kv_get("devices", []) or [])]
    return [d for d in devs if isinstance(d, dict) and d.get("id") and "ui.control" in (d.get("caps") or [])]


def targets(store, hub=None) -> list[dict]:
    """The 「我的 iPhone」 entries for the new-task pickers: empty unless iPhone 界面控制 is on and a phone offered ui.control."""
    from .device_bridge import ui_settings
    if not ui_settings(store)["enabled"]:
        return []
    devs = _ui_devices(store, hub)
    out = []
    for d in devs:
        name = LABEL if len(devs) == 1 else f"{LABEL}（{d.get('name') or d['id']}）"
        out.append({"id": PREFIX + d["id"], "kind": "iphone", "name": name, "device_id": d["id"],
                    "device_name": d.get("name") or "", "online": bool(d.get("online")),
                    "label": name + ("" if d.get("online") else "（离线）"), "last_seen": d.get("last_seen")})
    return out


def check(store, machine_id: str, hub=None) -> Optional[str]:
    """None when an iPhone task can be created with this id, else the reason (shown to the user)."""
    from .device_bridge import ui_settings
    if not is_phone(machine_id):
        return "不是 iPhone 目标"
    if not ui_settings(store)["enabled"]:
        return "「iPhone 界面控制」已在 设置 › 进阶 里关闭，打开后才能把任务交给 iPhone"
    did = device_of(machine_id)
    d = next((x for x in _ui_devices(store, hub) if x["id"] == did), None)
    if d is None:
        known = any(isinstance(x, dict) and x.get("id") == did for x in (store.kv_get("devices", []) or []))
        return ("这台 iPhone 没有报告「控制 iPhone 界面」能力：需要用巨魔（TrollStore）安装的 aiw App，并在 App › 设置 › 设备能力 里打开"
                if known else "没有这台 iPhone：在 iPhone 上打开 aiw App 连接一次服务器")
    return None


def label(store, machine_id: Optional[str]) -> str:
    return LABEL if is_phone(machine_id) else ""


def task_tools(store, machine_id: str, extra: dict, hub=None) -> tuple[dict, Optional[str]]:
    """The tools of an iPhone task: the side-effect free extras kept from `extra`, device_ui_* bound to THIS phone.
    Returns (tools, error): error when no device_ui_* tool could be made (switch off / no ui.control phone)."""
    tools = {k: v for k, v in _ph.narrow(extra).items() if not k.startswith("device_")}
    err = check(store, machine_id, hub)
    h = _hub(store, hub)
    if err is None and h is None:
        err = "设备桥没有启动（API 没有挂 /ws/device）"
    if err:
        return tools, err
    ui = {k: v for k, v in h.tools(device_id=device_of(machine_id)).items() if k.startswith("device_ui_")}
    if not ui:
        return tools, "没有可用的 iPhone 界面控制工具（device_ui_*）"
    tools.update(ui)
    return tools, None


def online(store, machine_id: str, hub=None) -> bool:
    h = _hub(store, hub)
    return bool(h is not None and device_of(machine_id) in h.online)


__all__ = ["PREFIX", "LABEL", "is_phone", "device_of", "PhoneTargetError", "NoComputerProvider", "computer", "targets",
           "check", "label", "task_tools", "online"]
