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

import re
from typing import Optional

from agent_runtime import phone as _ph
from computer_runtime import Computer
from computer_runtime.providers.base import ActionResult, ComputerProvider

PREFIX = _ph.PREFIX
MAC_PREFIX = _ph.MAC_PREFIX   # v4.0.48 「我的 Mac」 (mac:<device_id>): a device target too, see mac_check / mac_task_tools
AUTO_PREFIX = "auto:"
LABEL = "我的 iPhone"
MAC_LABEL = "我的 Mac"
PHONE_THREAD_TITLE = "📱 我的 iPhone"
MAC_THREAD_TITLE = "💻 我的 Mac"
is_phone = _ph.is_phone_id      # iPhone or Mac: a task with no computer
is_mac = _ph.is_mac_id
device_of = _ph.device_of


def ensure_phone_thread(store, machine_id: Optional[str] = None) -> str:
    """v4.0.12: all iPhone control tasks live inside one single persistent thread so they don't scatter
    across dozens of separate threads and users can delete any single task + purge its memory cleanly."""
    dev = device_of(machine_id or "") or ""
    if is_mac(machine_id):   # v4.0.48: the Mac's tasks get their own thread
        k = f"mac_thread:{dev}"
        tid = store.kv_get(k)
        if isinstance(tid, str) and tid and store.thread(tid):
            if store.thread(tid).get("archived"):
                store.update_thread(tid, archived=False)
            return tid
        tid = store.create_thread(MAC_THREAD_TITLE)["id"]
        store.kv_set(k, tid)
        return tid
    keys = ([f"phone_thread:{dev}"] if dev else []) + ["phone_thread"]
    for k in keys:
        tid = store.kv_get(k)
        if isinstance(tid, str) and tid:
            th = store.thread(tid)
            if th:
                if th.get("archived"):
                    store.update_thread(tid, archived=False)
                if dev:
                    store.kv_set(f"phone_thread:{dev}", tid)
                store.kv_set("phone_thread", tid)
                return tid
    th = store.create_thread(PHONE_THREAD_TITLE)
    tid = th["id"]
    if dev:
        store.kv_set(f"phone_thread:{dev}", tid)
    store.kv_set("phone_thread", tid)
    return tid


def is_phone_thread(store, thread_id: Optional[str]) -> bool:
    if not thread_id or store is None:
        return False
    if store.kv_get("phone_thread") == thread_id:
        return True
    rows = store._x("SELECT key FROM kv WHERE key LIKE 'phone_thread:%' AND value=?", (f'"{thread_id}"',))
    if rows:
        return True
    tasks = store.thread_tasks(thread_id, limit=5)
    return bool(tasks) and all(is_phone(t.get("machine_id")) for t in tasks)

# Keyword rules for automatic iPhone vs VM routing (when target is "auto" or "auto:<computer_id>")
_VM_EXPLICIT_RE = re.compile(
    r"在电脑上|用电脑|电脑上|电脑端|电脑里|电脑桌面|桌面上|电脑浏览器|云电脑|本地电脑|办公电脑|开发电脑|"
    r"虚拟机|(?<![a-z0-9])vm(?![a-z0-9])|(?<![a-z0-9])(linux|ubuntu|debian|shell)(?![a-z0-9])|"
    r"桌面控件树|desktop_ui_\w+|at-?spi2?|文件管理器|thunar|libreoffice|xfce|browseros|终端|命令行|"
    r"写代码|改代码|跑脚本|执行脚本|(?<![a-z0-9])git(?![a-z0-9])|(?<![a-z0-9])docker(?![a-z0-9])|"
    r"(?<![a-z0-9])ssh(?![a-z0-9])|(?<![a-z0-9])cad(?![a-z0-9])|photoshop|(?<![a-z0-9])ps(?![a-z0-9])",
    re.I,
)
# Words that unambiguously name the iPhone / mobile phone device itself (overrides even VM hints)
_HARD_PHONE_DEVICE_RE = re.compile(
    r"在手机上|用手机|手机上|手机里|手机端|手机屏|控制手机|操作手机|手机截屏|手机截图|手机控件树|手机缓存|"
    r"我的\s*iphone|在\s*iphone|用\s*iphone|iphone\s*上|(?<![a-z0-9])iphone(?![a-z0-9])|"
    r"device_ui_|主屏幕|灵动岛|com\.tencent\.|com\.apple\.",
    re.I,
)
# Phone-only features (note: generic "控件树/无障碍树" is NOT here anymore since Linux VM AT-SPI2 also has it)
_PHONE_EXPLICIT_RE = re.compile(
    r"在手机上|用手机|手机上|手机里|手机端|手机屏|控制手机|操作手机|手机截屏|手机截图|手机控件树|"
    r"我的\s*iphone|在\s*iphone|用\s*iphone|iphone\s*上|(?<![a-z0-9])iphone(?![a-z0-9])|"
    r"清理缓存|清缓存|扫描缓存|系统缓存|手机缓存|存储空间|储存空间|"
    r"陌生电话|拦截电话|来电拦截|防骚扰|骚扰电话|黑名单|白名单|通话记录|自动挂断|自动接听|"
    r"挂断电话|接听电话|开免提|免提|转人工|按键音|(?<![a-z0-9])dtmf(?![a-z0-9])|电话控制|"
    r"device_ui_|主屏幕|灵动岛|com\.tencent\.|com\.apple\.",
    re.I,
)
_PHONE_APP_RE = re.compile(
    r"微信|朋友圈|小程序|公众号|支付宝|淘宝|京东|拼多多|美团|饿了么|滴滴|高德|小红书|抖音|快手|"
    r"哔哩哔哩|b站|微博|企微|企业微信|钉钉|飞书|短信|备忘录|相册|设置\s*app|系统设置|打开设置|"
    r"app\s*store|safari|网易云|qq音乐",
    re.I,
)
_PHONE_ACTION_RE = re.compile(
    r"打开|启动|切到|切回|进入|进一下|点(击|一下)?|滑动|划一下|刷(一下|刷)?|"
    r"发(消息|微信|个|一条|给)|回复|查看|看看|查(一下)?|搜(索|一下)?|读(一下|取)?|"
    r"截(图|屏)|买|下单|领(券|取)|签到|登录|关(掉|闭)|开启",
    re.I,
)


def is_auto(machine_id: Optional[str]) -> bool:
    s = str(machine_id or "").strip()
    return s == "auto" or s.startswith(AUTO_PREFIX)


def auto_fallback(machine_id: Optional[str]) -> Optional[str]:
    s = str(machine_id or "").strip()
    if s.startswith(AUTO_PREFIX):
        return s[len(AUTO_PREFIX):].strip() or None
    return None


def named_machine(store, text: str) -> Optional[str]:
    """Return the computer id when `text` explicitly names a configured computer by id or display name."""
    if store is None:
        return None
    low = (text or "").strip().lower()
    if not low:
        return None
    try:
        ms = store.machines()
    except Exception:  # noqa: BLE001
        return None
    for m in ms or []:
        for n in (m.get("id"), m.get("name"), m.get("custom_name"), m.get("raw_name")):
            n = str(n or "").strip().lower()
            if n and n in low and (len(n) >= 3 or (len(n) >= 2 and re.search(r"[^\x00-\x7f]", n))):
                return m["id"]
    return None


def explicit_vm(text: str) -> bool:
    """True when `text` explicitly asks for a desktop/VM/Linux environment and does not name iPhone/手机."""
    s = (text or "").strip()
    return bool(s and _VM_EXPLICIT_RE.search(s) and not _HARD_PHONE_DEVICE_RE.search(s))


def explicit_phone(text: str) -> bool:
    """True when `text` explicitly names the iPhone / mobile phone device itself."""
    s = (text or "").strip()
    return bool(s and _HARD_PHONE_DEVICE_RE.search(s))


def wants_phone(text: str) -> bool:
    """Return True when the user's text clearly asks to operate the iPhone / a mobile App."""
    s = (text or "").strip()
    if not s:
        return False
    if explicit_vm(s):
        return False
    if _PHONE_EXPLICIT_RE.search(s):
        return True
    return bool(_PHONE_APP_RE.search(s) and _PHONE_ACTION_RE.search(s))


def pick_phone(store, hub=None) -> Optional[str]:
    """Pick the best available ui.control iPhone target (prefer online)."""
    ts = targets(store, hub)
    if not ts:
        return None
    on = next((t["id"] for t in ts if t.get("online")), None)
    return on or ts[0]["id"]


def _default_computer(store, fallback_machine: Optional[str] = None) -> Optional[str]:
    if fallback_machine and not is_phone(fallback_machine) and not is_auto(fallback_machine):
        return fallback_machine
    if store is None:
        return None
    try:
        ms = store.machines() or []
        d = next((m["id"] for m in ms if m.get("is_default")), None)
        return d or (ms[0]["id"] if ms else None)
    except Exception:  # noqa: BLE001
        return None


# v4.0.39: built-in skills & file types that require a computer (shell/filesystem/ffmpeg/CAD/Office) and can NEVER
# run on an iPhone-only target (NoComputer, no attachments).
_COMPUTER_ONLY_SKILLS = frozenset({
    "video-remake", "huashu-motion", "officecli", "reverse-engineer-anything", "dev",
    "librecad", "house-plan-designer", "cad-drawing", "photocraft", "scan-3d",
    "skill-creator", "webapp-testing", "frontend-design", "photopea",
})
_COMPUTER_FILE_RE = re.compile(
    r"\.(mp4|mov|webm|m4v|mkv|avi|pptx?|docx?|xlsx?|pdf|dxf|dwg|zip|psd|csv|py|js|ts|html|json)$",
    re.I,
)


def _has_computer_attachment(attachments: Optional[list]) -> bool:
    for a in attachments or []:
        name = str((a.get("name") or a.get("vm_path") or a.get("path") or "") if isinstance(a, dict) else a)
        if name and _COMPUTER_FILE_RE.search(name):
            return True
    return False


def needs_computer(text: str, attachments: Optional[list] = None) -> bool:
    """True when the request clearly needs a computer (explicit VM words, a picked/computer-only skill, or a
    computer file attachment such as video/deck/CAD/zip) and does not explicitly ask to operate the iPhone itself."""
    s = (text or "").strip()
    if _HARD_PHONE_DEVICE_RE.search(s):
        return False
    if explicit_vm(s):
        return True
    if _has_computer_attachment(attachments):
        return True
    if s:
        try:
            from agent_runtime import skills as _sk
            if _sk.picked(s):
                return True
            if any(k in _COMPUTER_ONLY_SKILLS for k in (_sk.auto(s) + _sk.mentioned(s))):
                return True
        except Exception:  # noqa: BLE001
            if re.search(r"【技能[:：][^】]+】", s):
                return True
    return False


def resolve_target(store, text: str, machine_id: Optional[str], hub=None,
                   fallback_machine: Optional[str] = None,
                   attachments: Optional[list] = None) -> tuple[Optional[str], bool]:
    """Resolve `machine_id` (explicit phone, explicit computer, or 'auto[:<computer>]') for `text`.
    Returns `(resolved_machine_id, is_phone)`."""
    s = (text or "").strip()
    # 1) Explicitly naming a computer (e.g. "在办公开发的vm上面") always wins over auto or sticky iPhone picker
    if s and not _HARD_PHONE_DEVICE_RE.search(s):
        named = named_machine(store, s)
        if named and (is_auto(machine_id) or is_phone(machine_id)):
            return named, False
    # 2) Explicit iPhone picker: stay on iPhone UNLESS user asked for a VM/desktop tool, picked a computer skill,
    #    or attached a computer-only file (video/doc/CAD/zip) that iPhone cannot process
    if is_phone(machine_id):
        if needs_computer(s, attachments):
            comp = _default_computer(store, fallback_machine)
            if comp:
                return comp, False
        return machine_id, True
    # 3) Auto routing: pick iPhone only when text clearly targets phone/mobile apps; otherwise VM
    if is_auto(machine_id):
        comp = auto_fallback(machine_id) or _default_computer(store, fallback_machine)
        if wants_mac(s):   # v4.0.48: 「在我的 Mac 上…」 goes to the Mac when one offered mac.control
            mid = pick_mac(store, hub)
            if mid:
                return mid, True
        if not needs_computer(s, attachments) and wants_phone(s):
            pid = pick_phone(store, hub)
            if pid:
                return pid, True
        return comp, False
    return machine_id, False


_MAC_RE = re.compile(r"(?:在|用|我的|到)\s*(?:mac|macbook|麦克)(?:\s*(?:air|pro))?\s*(?:上|里|电脑)?|"
                     r"(?<![a-z0-9])mac\s*上|macbook\s*上|苹果电脑上", re.I)


def wants_mac(text: str) -> bool:
    """v4.0.48: the text names the user's own Mac (「在我的 Mac 上打开…」 「用 MacBook …」)."""
    return bool(text and _MAC_RE.search(text))


def pick_mac(store, hub=None) -> Optional[str]:
    """The best 「我的 Mac」 target (prefer online), or None."""
    ts = mac_targets(store, hub)
    if not ts:
        return None
    on = next((t["id"] for t in ts if t.get("online")), None)
    return on or ts[0]["id"]


def _mac_devices(store, hub=None) -> list[dict]:
    h = _hub(store, hub)
    devs = h.devices() if h is not None else [{**d, "online": False} for d in (store.kv_get("devices", []) or [])]
    return [d for d in devs if isinstance(d, dict) and d.get("id") and "mac.control" in (d.get("caps") or [])]


def mac_targets(store, hub=None) -> list[dict]:
    from .device_bridge import mac_settings
    if not mac_settings(store)["enabled"]:
        return []
    devs = _mac_devices(store, hub)
    out = []
    for d in devs:
        name = MAC_LABEL if len(devs) == 1 else f"{MAC_LABEL}（{d.get('name') or d['id']}）"
        out.append({"id": MAC_PREFIX + d["id"], "kind": "mac", "name": name, "device_id": d["id"],
                    "device_name": d.get("name") or "", "online": bool(d.get("online")),
                    "label": name + ("" if d.get("online") else "（离线）"), "last_seen": d.get("last_seen")})
    return out


def mac_check(store, machine_id: str, hub=None) -> Optional[str]:
    from .device_bridge import mac_settings
    if not mac_settings(store)["enabled"]:
        return "「Mac 控制」已在 设置 › 进阶 里关闭，打开后才能把任务交给 Mac"
    did = device_of(machine_id)
    if not any(x["id"] == did for x in _mac_devices(store, hub)):
        return "没有这台 Mac：在 Mac 上打开 aiw 菜单栏 App，填服务器地址和 Token 连接一次"
    return None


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


def targets(store, hub=None, mac: bool = False) -> list[dict]:
    """The 「我的 iPhone」 entries for the new-task pickers: empty unless iPhone 界面控制 is on and a phone offered ui.control.
    mac (v4.0.48): the 「我的 Mac」 entries are appended."""
    from .device_bridge import ui_settings
    extra = mac_targets(store, hub) if mac else []
    if not ui_settings(store)["enabled"]:
        return extra
    devs = _ui_devices(store, hub)
    out = []
    for d in devs:
        name = LABEL if len(devs) == 1 else f"{LABEL}（{d.get('name') or d['id']}）"
        out.append({"id": PREFIX + d["id"], "kind": "iphone", "name": name, "device_id": d["id"],
                    "device_name": d.get("name") or "", "online": bool(d.get("online")),
                    "label": name + ("" if d.get("online") else "（离线）"), "last_seen": d.get("last_seen")})
    return out + extra


def check(store, machine_id: str, hub=None) -> Optional[str]:
    """None when an iPhone task can be created with this id, else the reason (shown to the user)."""
    from .device_bridge import ui_settings
    if not is_phone(machine_id):
        return "不是 iPhone 目标"
    if is_mac(machine_id):   # v4.0.48
        return mac_check(store, machine_id, hub)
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
    return MAC_LABEL if is_mac(machine_id) else LABEL if is_phone(machine_id) else ""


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
    if is_mac(machine_id):   # v4.0.48: device_mac_* bound to THIS Mac
        mac = {k: v for k, v in h.tools(device_id=device_of(machine_id)).items() if k.startswith("device_mac_")}
        if not mac:
            return tools, "没有可用的 Mac 控制工具（device_mac_*）"
        tools.update(mac)
        return tools, None
    ui = {k: v for k, v in h.tools(device_id=device_of(machine_id)).items() if k.startswith("device_ui_")}
    if not ui:
        return tools, "没有可用的 iPhone 界面控制工具（device_ui_*）"
    tools.update(ui)
    return tools, None


def startup_extras(store, secrets) -> dict:
    """v4.0.18: what an iPhone task takes from the integrations: nothing. task_tools keeps only web_search /
    web_fetch / doc_ask / session_search from the extras (plus this phone's device_ui_* from the hub), and
    integrations.load_tools never yields one of those names (HTTP tools are ext_*, MCP tools mcp_*, connectors
    their own prefixes, the bridge's copies device_* which narrow() drops). load_tools spent up to 8 s per MCP server
    and an OAuth refresh per connection before the first step (task-b24: 15 s), so an iPhone task skips it."""
    return {}


def online(store, machine_id: str, hub=None) -> bool:
    h = _hub(store, hub)
    return bool(h is not None and device_of(machine_id) in h.online)


__all__ = ["MAC_PREFIX", "MAC_LABEL", "is_mac", "wants_mac", "pick_mac", "mac_targets", "mac_check",
           "PREFIX", "AUTO_PREFIX", "LABEL", "is_phone", "device_of", "is_auto", "auto_fallback", "wants_phone",
           "explicit_vm", "explicit_phone", "needs_computer", "pick_phone", "resolve_target", "PhoneTargetError",
           "NoComputerProvider", "computer", "targets", "check", "label", "task_tools", "startup_extras", "online"]
