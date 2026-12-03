"""v4.0.8 「我的 iPhone」 as a task target.

A task whose machine_id is ``iphone:<device_id>`` runs on the user's iPhone through the device bridge's ui.control
tools (device_ui_open_app / ui_tree / ui_tap / ui_type / ui_swipe / ui_key / ui_screenshot). It has no computer:
no VM screenshot, no desktop / shell / browser / file tools, and the system prompt says the target is the phone.
The API side (aiw_api/phone_target.py) validates the id, binds the tools to that phone and hands the loop a computer
stub that refuses everything; this module is what the agent loop needs to know.
"""
from __future__ import annotations

from typing import Any, Optional

PREFIX = "iphone:"

# built-in loop tools an iPhone task keeps: none of them touches a computer
KEEP_BUILTINS = ("update_plan", "ask_user", "remember", "note_finding", "done", "fail")
# extra tools (beside device_ui_*) that are side-effect free and never touch a computer
KEEP_EXTRA = ("web_search", "web_fetch", "doc_ask", "session_search")

PROMPT = """
=== 本任务的目标：用户的 iPhone（iOS）— 这一节优先于上面所有关于“电脑/桌面/VM/浏览器/shell”的说明 ===
THIS TASK RUNS ON THE USER'S IPHONE, NOT ON A COMPUTER. There is no Linux computer, no desktop, no VM screen, no shell,
no browser and no file system in this task: those tools are not available, and nothing you see is a computer screen.
本任务的目标是用户的 iPhone（iOS），用 device_ui_open_app / device_ui_tree / device_ui_tap / device_ui_type /
device_ui_swipe / device_ui_key / device_ui_screenshot 操作：
- 打开 App：device_ui_open_app(bundle_id)。常见 bundle id：设置 com.apple.Preferences、微信 com.tencent.xin、
  Safari com.apple.mobilesafari、相机 com.apple.camera、照片 com.apple.mobileslideshow、信息 com.apple.MobileSMS、
  电话 com.apple.mobilephone、日历 com.apple.mobilecal、提醒事项 com.apple.reminders、备忘录 com.apple.mobilenotes、
  地图 com.apple.Maps、App Store com.apple.AppStore、支付宝 com.alipay.iphoneclient、淘宝 com.taobao.taobao4iphone、
  抖音 com.ss.iphone.ugc.Aweme、小红书 com.xingin.discover、美团 com.meituan.imeituan、京东 com.360buy.jdmobile。
- 看屏幕：先 device_ui_tree（控件树，带序号和 frame），看不懂或要看图片内容时用 device_ui_screenshot（截图会作为图片附在下一步）。
- 操作：device_ui_tap 优先给 index（ui_tree 的序号）；给 x、y 时是 iPhone 的屏幕“点”坐标（point，左上角为原点），
  不是截图像素：从截图量出的像素要 ÷ scale。device_ui_type 先点输入框再输入；device_ui_swipe 滚动；device_ui_key 回主屏/返回。
- 每次操作后用 ui_tree 或 ui_screenshot 确认结果，再做下一步；任务完成时用 done 把看到的内容/结果写清楚。
- 手机不在线（工具返回“设备不在线/超过等待时间”）时：不要反复重试，用 ask_user 告诉用户“请在 iPhone 上打开 aiw App（巨魔版）保持前台”，
  或用 fail 说明原因。不要改用任何电脑或虚拟机去做。
"""

FIRST_NOTE = ("No screenshot: this task has no computer. Its target is the user's iPhone - look at it with "
              "device_ui_tree or device_ui_screenshot, act on it with the other device_ui_* tools.")

REFUSE = ("REFUSED: {tool} is a computer tool, and this task has no computer - its target is the user's iPhone. "
          "Use device_ui_open_app / device_ui_tree / device_ui_tap / device_ui_type / device_ui_swipe / device_ui_key / "
          "device_ui_screenshot (screenshot of the phone = device_ui_screenshot).")


def is_phone_id(machine_id: Optional[str]) -> bool:
    return bool(machine_id) and str(machine_id).startswith(PREFIX) and len(str(machine_id)) > len(PREFIX)


def is_phone_task(task: Any) -> bool:
    return is_phone_id(getattr(task, "machine_id", None))


def device_of(machine_id: Optional[str]) -> str:
    return str(machine_id)[len(PREFIX):] if is_phone_id(machine_id) else ""


def keep_extra(name: str) -> bool:
    return name.startswith("device_ui_") or name in KEEP_EXTRA


def narrow(extra: Optional[dict]) -> dict:
    """The extra tools an iPhone task may have: device_ui_* and a few side-effect free ones."""
    return {k: v for k, v in (extra or {}).items() if keep_extra(k)}


def hidden_builtins() -> tuple:
    """Every built-in loop tool except KEEP_BUILTINS (screen, mouse, keyboard, shell, browser, files, CAD, BrowserOS...)."""
    try:
        from tool_router.registry import TOOLS
        names = [t.name for t in TOOLS]
    except Exception:  # noqa: BLE001
        names = []
    return tuple(n for n in names if n not in KEEP_BUILTINS)


def allowed(tool: Optional[str], extra: dict) -> bool:
    return bool(tool) and (tool in KEEP_BUILTINS or tool in (extra or {}))
