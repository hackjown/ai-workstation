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
MAC_PREFIX = "mac:"   # v4.0.48 「我的 Mac」: the same no-computer device target, driven through device_mac_*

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
- 打开 App（v4.0.46，按这个顺序）：
  1) 链接优先：能用链接直达目标页面时，device_ui_open_app(bundle_id, url=链接) —— url 是 App 的 scheme deep link
     （飞猪 fliggy://、微信 weixin://、美团 imeituan://、大众点评 dianping://、携程 ctrip://、淘宝 taobao://、
     支付宝等支付类不允许），或该 App 能接管的 https 链接。不确定带参数的 deep link 格式时只给 scheme 本身（如 fliggy://），
     不要编造参数。url 打不开时它会自动改用 bundle id 打开，不用你重试。
  2) 没有链接就第一步就用 device_ui_open_app(bundle_id)，系统 App 和第三方 App 都一样（不要先回主屏翻页找图标）。
  3) 打开后先看返回的 tree（当前屏幕）里有没有要的入口（如「机票」「搜索」），有就直接点。
  4) 前两步都失败（App 不在列表、bundle id 不确定）时，才回主屏（device_ui_key home）下拉用 Spotlight 搜 App 名字打开，
     不要在主屏左右滑动翻页找图标。常见 bundle id：
  设置 com.apple.Preferences、微信 com.tencent.xin、Safari com.apple.mobilesafari、相机 com.apple.camera、
  照片 com.apple.mobileslideshow、信息 com.apple.MobileSMS、电话 com.apple.mobilephone、日历 com.apple.mobilecal、
  提醒事项 com.apple.reminders、备忘录 com.apple.mobilenotes、地图 com.apple.Maps、App Store com.apple.AppStore、
  淘宝 com.taobao.taobao4iphone、抖音 com.ss.iphone.ugc.Aweme、小红书 com.xingin.discover、
  美团 com.meituan.imeituan、京东 com.360buy.jdmobile、飞猪 com.taobao.travel、携程 ctrip.com、
  大众点评 com.dianping.dpscope。
- 看屏幕：靠控件树。device_ui_tree 给出序号、角色、label、frame；每个动作（open_app / tap / type / swipe / key）的返回里
  已经带了动作后的新控件树 tree、前台 App foreground 和 changed，不用再单独调用 ui_tree。
- 截图很慢（要看图，约 10 秒），平时靠 ui_tree 和动作返回的 tree；但遇到以下情况请**主动调用 device_ui_screenshot 截屏看真实画面**：
  1) 用户要求截图/看屏幕；2) 控件树为空或看不懂；3) **搜索联系人/店铺/关键词无结果、或连续 2 步找不到目标**（例如页面聊天列表里其实有同音联系人）。
- 语音同音错别字兜底（非常重要）：用户指令可能来自语音转写，人名、菜系、店名常有同音错字（如「黄燕/黄艳」「香菜/湘菜」「拓/托」）。
  - 在微信/通讯录/美团等搜索全名无结果时，**不要反复搜同一个词死磕 25 步**！立刻：① 先看当前页面或截屏（device_ui_screenshot）找聊天记录/历史列表里是否有同音名字；② 改搜**单字姓氏**（如只搜「黄」）或拆词看下拉联想。
  - 若搜美食/商品等只读任务明显是同音错字（如「香菜主题餐厅」无结果而「湘菜」明显是本意），直接改搜正确词并说明；
  - 若**发消息/联系某人**没找到原字但在页面/搜索里看到了唯一或明显的同音联系人（如没找到「黄燕」，但聊天列表里有「黄艳」），立刻调用 ask_user 问一句「没找到『黄燕』，但看到微信里有『黄艳』，是发给『黄艳』吗？」，不要盲目乱发也不要空转耗尽步数。
- 点击：device_ui_tap 优先给 index（最近一次 tree 里的序号，会先做无障碍点击，不行再注入触摸）；给 x、y 时是 iPhone 的屏幕
  “点”坐标（point，左上角为原点）。截图返回 scale=1 时图片像素就是点，图上看到的位置直接当 x、y 用，不要再换算；
  只有 scale≠1（旧版 aiw）时才 ÷ scale。输入：device_ui_type（可给输入框的 index）。
- 搜索：点开搜索框后 device_ui_type(text=关键词, index=搜索框序号)，text 只写要搜的词本身（搜微信就是「微信」），
  不要把「搜索」「搜」「Search」写进 text；搜索框 tree 里的 placeholder="搜索" (空) 是占位文字，不是框里已有的字。
  ui_type 会替换框里原有的文字，不用先删。
- 每步看返回的 changed：changed=false 表示界面没有变化（注入可能未生效），不要重复同样的操作，换一种方法
  （index 点击 / 换个元素 / open_app）。连续 2 次操作界面都没变化，就停下用 fail 报告“触摸注入未生效”（附上最后的返回），
  不要继续乱滑乱点。（画面模式例外，见下）
- 已经拿到用户要的信息（比如设置首页有哪些项）就立刻用 done 把看到的内容写清楚，不要多做。
- 「找到 / 看看 / 有没有 / 在哪」这类任务（v4.0.61）：截图或 tree 里已经看到目标，就立刻 done，写清在哪个页面、第几条、
  看到的文字（如「微信聊天列表第 1 条就是旺角广告，最后一条消息『好』16:03」），不要为了「确认」再去点开它；
  用户要的是打开/进入/发消息时才点。
- 发消息：device_ui_type(text, index=输入框序号, enter=true) 会自动点「发送」按钮（找不到才按回车），返回 sent=true
  表示输入框已清空、消息已发出；sent=true 就不要再截图/读树核对，直接 done。sent=false 时看返回的 tree 找「发送」点一下。
- 微信语音转文字 / 读语音（v4.0.23）：长按那条语音点「转文字」，转好的文字在同一个语音气泡的 label 里（如「黄艳,语音 5秒,你好在吗」）
  或紧挨着的文字里，还没出来就等一两秒再 device_ui_tree。读到后立刻 done，summary 一行一条、一字不改地写「黄艳说：<转出来的原文>」
  （不要概括，不要只写「已转文字」）；转不出来就 done(summary="转文字失败：<原因>")。用户在通话里等着听原文。
- 速度（v4.0.18，优先于上面关于 note_finding / update_plan / PLAN 清单的通用要求）：iPhone 任务不需要记账——
  不要调用 note_finding，也不必调用 update_plan 勾清单；目标达成（动作返回的 tree 里已能看到结果）就直接调用 done，
  done 会自动把清单全部勾上。每一步都直接做下一个界面操作。
- 扫描/清理系统与应用缓存：直接用 device_ui_cache_scan（先扫描并汇报各 App 与系统缓存大小），需要清理时再用 device_ui_cache_clean（传具体 ids 或 all=true，只清安全缓存目录，不用去点设置界面）。
- 电话控制与陌生电话拦截：如果设备开了「全面控制电话（巨魔）」，直接用 device_phone_status（看当前通话与拦截策略）、device_phone_rules（开关陌生来电拦截 / 自动接听外放提示音 / 管理黑白名单与话术）、device_phone_control（拨号 / 接听 / 挂断 / 静音 / 免提 / 发送 DTMF 按键音转人工 / 播放提示音）、device_phone_history（读取最近通话记录）。
- 画面模式（v4.0.23，画画/手写/签名/滑块验证/拖动排序/裁剪/地图缩放/游戏/画布网页等结果只在像素里、不在控件树里的任务）：
  1) 先看一眼：进入画布（如备忘录点「手写」/打开画板）后，调用一次 device_ui_screenshot 确认画布范围；动作返回里的 canvas_rect
     （屏幕点 x,y,w,h）是自动识别的画布区域。
  2) **一次规划整幅画，不要一笔一笔地想**：用 device_ui_draw 一次画完整个图形——space="canvas"（0-1 画布相对坐标，x 按画布宽、
     y 按画布高；r/rx/ry 按画布短边），canvas="auto"（或给 canvas={x,y,w,h} 屏幕点），shapes 里放 circle/ellipse/arc/line/
     bezier/polyline/polygon/dot，或者 svg 给一条 SVG 路径 d（可带 viewbox）。例：小鸡 = 身体 circle + 头 circle + 眼睛 dot +
     嘴 polygon + 两条腿 polyline + 翅膀 arc，一次调用画完。device_ui_swipe 只用于翻页/滚动，不要用它画线。
  3) 画完会自动截一张画布特写（带 0-1 网格）给你核对：只补缺的、偏了的笔画（再调用一次 device_ui_draw 只画补的部分），
     不要清空重画，也不要连续点「撤销/清除」（会被拦截）。看起来已经完成就直接 done。
  4) 画面模式下控件树不反映画布内容：changed=false 不代表没画上，看返回的 region_change（区域像素变化比例，>0 就是画上了）。
  5) 拖动：device_ui_drag（path 或 from/to，hold_ms 按住时长，human=true 拟人轨迹）用于拖动排序、移动图标、裁剪框、地图平移；
     双指缩放/旋转用 device_ui_pinch（scale>1 放大，<1 缩小，rotation 角度）。
  6) 滑块验证码：device_ui_slider(auto=true) 会截图让视觉模型找滑块和缺口，用先快后慢带抖动的轨迹拖过去，失败自动重新识别
     再试一次（最多 2 次）；也可以自己给 handle=[x,y] 和 gap_x / distance。2 次都失败就 ask_user 请用户手动完成。
- 手机不在线（工具返回“设备不在线/超过等待时间”）时：不要反复重试，用 ask_user 告诉用户“请在 iPhone 上打开 aiw App（巨魔版）保持前台”，
  或用 fail 说明原因。不要改用任何电脑或虚拟机去做。
"""

# v4.0.9 limits of an iPhone task: it ends (fail) at MAX_STEPS steps, or after NO_CHANGE_STOP actions in a row that
# changed nothing on the screen (the injection is not working; 4.0.8 swiped for 51 steps / 6 min)
ACTION_TOOLS = ("device_ui_open_app", "device_ui_tap", "device_ui_type", "device_ui_swipe", "device_ui_key",
                "device_ui_draw", "device_ui_drag", "device_ui_pinch", "device_ui_slider",
                "device_mac_open", "device_mac_press", "device_mac_click", "device_mac_type")
NO_CHANGE_NOTE = "界面没有变化，注入可能未生效，不要重复同样操作"


def max_steps() -> int:
    """v4.0.16: generous safety ceiling (default 60, was 25) so multi-screen App workflows finish naturally
    as long as they are making real progress; real stuck/repeat loops are still caught quickly by Guard."""
    import os
    try:
        return max(5, int(os.environ.get("AIW_PHONE_MAX_STEPS", "60")))
    except ValueError:
        return 60


def no_change_stop() -> int:
    import os
    try:
        return max(2, int(os.environ.get("AIW_PHONE_NOCHANGE_STOP", "3")))
    except ValueError:
        return 3


class Guard:
    """Counts consecutive device_ui_* actions whose verification said changed=False, OR identical repeated non-scroll
    actions / back-to-back redundant screenshots (real stuck loops). feed() -> (note or None, stop reason or None)."""

    def __init__(self, stop_after: Optional[int] = None, canvas: Any = None):
        self.stop_after = stop_after or no_change_stop()
        self.canvas = canvas          # v4.0.23 画面模式 (agent_runtime.canvas.CanvasState) or None
        self.tree = ""                # the last tree a device_ui_* result carried (for the 撤销 guard's labels)
        self.nochange = 0
        self.last: Optional[dict] = None
        self._last_sig: Optional[str] = None
        self._same_count = 0
        self._consec_shots = 0

    def precheck(self, tool: str, args: Optional[dict]) -> Optional[str]:
        """v4.0.23: refuse a call before it runs (画面模式: an undo / clear tap with nothing to undo)."""
        if self.canvas is None or tool != "device_ui_tap":
            return None
        a = args or {}
        from . import canvas as _cv
        return self.canvas.check_undo(_cv.label_of(self.tree, a.get("index"), a.get("x"), a.get("y")))

    def _canvas_feed(self, tool: str, ok: bool, r: dict, args: Optional[dict]) -> None:
        if self.canvas is None:
            return
        from . import canvas as _cv
        label = _cv.label_of(self.tree, (args or {}).get("index"), (args or {}).get("x"), (args or {}).get("y")) \
            if tool == "device_ui_tap" else ""
        self.canvas.note_action(tool, label, r.get("changed"), _region_change(r), ok and r.get("ok") is not False)
        if isinstance(r.get("tree"), str) and r["tree"].lstrip().startswith("["):
            self.tree = r["tree"]
        self.canvas.update(self.tree if isinstance(r.get("tree"), str) else "", str(r.get("foreground") or ""),
                           r.get("screen"))

    def feed(self, tool: str, ok: bool, res: Any, args: Optional[dict] = None) -> tuple[Optional[str], Optional[str]]:
        r0 = res if isinstance(res, dict) else {}
        if tool.startswith("device_ui_"):
            self._canvas_feed(tool, ok, r0, args)
        elif isinstance(r0.get("tree"), str):
            self.tree = r0["tree"]
        if tool == "device_ui_screenshot":
            self._consec_shots += 1
            if self._consec_shots >= 3:
                return ("你已经连续截屏而没有执行任何操作。如果已经收集到足够信息，请直接调用 done 整理发给用户；否则请执行实际点击/滑动/输入操作。", None)
            return None, None
        self._consec_shots = 0
        if tool not in ACTION_TOOLS:
            return None, None
        r = res if isinstance(res, dict) else {}
        changed = r.get("changed")
        failed = (not ok) or r.get("ok") is False
        if r.get("expired") or r.get("offline") or "不在线" in str(r.get("error") or ""):
            return None, None   # the phone is offline: not an injection problem (the prompt says ask_user / fail)
        rc = _region_change(r)
        if rc is not None and rc > 0 and not failed:   # v4.0.23: pixels in the action's region moved = progress
            changed = True
        # Repeat-loop check for identical non-swipe actions (swiping down a list naturally repeats swipe up)
        if args is not None and tool != "device_ui_swipe":
            import json
            sig = f"{tool}:{json.dumps(args, sort_keys=True, ensure_ascii=False)}"
            if sig == self._last_sig:
                self._same_count += 1
            else:
                self._last_sig, self._same_count = sig, 1
            if self._same_count >= self.stop_after and (changed is not True or failed):
                return None, f"连续 {self._same_count} 次重复执行相同的操作（{tool}）且没有推进，已自动停止。请换一种方法或调整指令。"
            if self._same_count == 2 and changed is True:
                return ("注意：你刚才已经执行过完全相同的操作了，请检查是否已推进，不要陷入重复循环。", None)
        else:
            self._last_sig, self._same_count = None, 0
        if changed is True and not failed:
            self.nochange = 0
            return None, None
        if changed is None and not failed:   # an older phone app without the verification read: nothing to count
            return None, None
        if tool == "device_ui_open_app" and r.get("method") == "already_front" and not failed:
            return None, None   # v4.0.61: the app was already in front - nothing to change, not a failed injection
        if self.canvas is not None and self.canvas.on and not failed and r.get("screen_identical") is not True:
            # v4.0.23 画面模式: the tree never shows a stroke and the coarse pixel grid misses thin lines, so a
            # gesture / tap "without change" only counts when the phone compared the whole screen at full detail and
            # found it identical (screen_identical=True). Anything else is not evidence that the touch did nothing.
            return ("画面模式：控件树不反映画布内容，changed=false 不代表没画上/没拖动（看 region_change；不确定就 "
                    "device_ui_screenshot(region=画布, grid=true) 核对）。不要因此撤销或重复同样的笔画。"), None
        self.nochange += 1
        self.last = {"tool": tool, **{k: r.get(k) for k in ("error", "foreground", "method", "sender") if r.get(k)}}
        if self.nochange >= self.stop_after:
            return None, (f"连续 {self.nochange} 次操作 iPhone 界面都没有变化（最后一次 {tool}"
                          + (f"，前台 {r.get('foreground')}" if r.get("foreground") else "")
                          + (f"，错误：{str(r.get('error'))[:160]}" if r.get("error") else "")
                          + "）：触摸注入未生效，已自动结束。请在 iPhone aiw › 设置 › 设备能力 里运行「界面控制自检」，把结果发给开发者。")
        if self.nochange >= 2:
            return ("STOP: the last 2 actions on the iPhone changed nothing on the screen (changed=false) - the touch "
                    "injection is not working. Do NOT tap or swipe again. If you already have what the user asked for, "
                    "call done; otherwise call fail with reason \"触摸注入未生效\" and the last result."), None
        return (f"{NO_CHANGE_NOTE}（changed=false）。Do not repeat the same action: try device_ui_tap with an index from "
                "the returned tree, another element, or device_ui_open_app."), None


def _region_change(r: dict) -> Optional[float]:
    v = r.get("region_change")
    if isinstance(v, bool) or v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def screenshot_route(main_sees: bool, has_eyes: bool) -> str:
    """How a phone screenshot reaches the model: 'attach' (the main model reads the image itself, no vision call) or
    'describe' (a vision model writes a description with screen-point coordinates)."""
    return "attach" if main_sees or not has_eyes else "describe"


def vision_prompt(task_prompt: str, last_step: str, mode: str, img: tuple, screen: tuple) -> str:
    """The vision model's brief for a phone screenshot: positions as iPhone screen points (what device_ui_tap takes)."""
    w, h = img
    sw, sh = screen
    coords = ("Give every position as (x, y) normalized to 0-1000 (x=0 left edge, 1000 right edge; y=0 top, 1000 bottom); "
              "they are converted to iPhone screen points afterwards." if mode == "norm1000" else
              f"The screenshot is {w}x{h} pixels. Give every position as (x, y) pixel coordinates in it; they are "
              f"converted to iPhone screen points ({sw}x{sh}) afterwards.")
    return (f"TASK OF THE AGENT: {task_prompt}\nLAST STEP: {last_step}\nThis is an iPhone screenshot (not a computer). "
            f"{coords} Never answer (0, 0) for an element you can see.\nDescribe the screen for an agent that cannot see:\n"
            "1. which app / page is in front, any alert or popup;\n2. the visible text that matters for the task, quoted "
            "exactly;\n3. every button, icon, cell or field the agent may need next, each as: name -> (x, y) center.\n"
            "Be factual and concise (max ~200 words). Do not suggest actions.")


def canvas_vision_prompt(task_prompt: str, last_step: str) -> str:
    """v4.0.23 画面模式: the vision brief for a canvas close-up with a 0-1 grid (local visual feedback)."""
    return (f"TASK OF THE AGENT: {task_prompt}\nLAST STEP: {last_step}\nThis is a CLOSE-UP of the drawing / target area "
            "on an iPhone, with an orange 0-1 grid (lines every 0.1, red at 0.5) in canvas coordinates (x right, y down).\n"
            "1. Describe what is drawn and where, as canvas coordinates read off the grid (e.g. 'circle center (0.5,0.4) "
            "r≈0.2').\n2. Compared with the task, list exactly what is MISSING or OFFSET (with the canvas coordinates "
            "where it should go). If nothing is missing say 'COMPLETE'.\nBe factual and concise (max ~150 words). Do "
            "not suggest clearing or redrawing.")


def to_points(desc: str, mode: str, img: tuple, screen: tuple) -> str:
    """Rewrite every (x, y) of the vision description into iPhone screen points, marked 'pt'."""
    import re
    w, h = img
    sw, sh = screen
    if not desc or not (sw and sh):
        return desc
    pair = re.compile(r"([(\[（])\s*(\d{1,4}(?:\.\d+)?)\s*[,，]\s*(\d{1,4}(?:\.\d+)?)\s*([)\]）])")

    def rep(m):
        x, y = float(m.group(2)), float(m.group(3))
        if mode == "norm1000":
            px, py = x * sw / 1000.0, y * sh / 1000.0
        else:
            px, py = x * sw / max(1, w), y * sh / max(1, h)
        px, py = max(0, min(sw - 1, round(px))), max(0, min(sh - 1, round(py)))
        return f"{m.group(1)}{px}, {py} pt{m.group(4)}"
    return pair.sub(rep, desc)


FIRST_NOTE = ("No screenshot: this task has no computer. Its target is the user's iPhone - look at it with "
              "device_ui_tree or device_ui_screenshot, act on it with the other device_ui_* tools.")

REFUSE = ("REFUSED: {tool} is a computer tool, and this task has no computer - its target is the user's iPhone. "
          "Use device_ui_open_app / device_ui_tree / device_ui_tap / device_ui_type / device_ui_swipe / device_ui_key / "
          "device_ui_screenshot (screenshot of the phone = device_ui_screenshot).")


def is_mac_id(machine_id: Optional[str]) -> bool:
    """v4.0.48: ``mac:<device_id>`` — the user's Mac through the aiw Mac app (mac.control)."""
    return bool(machine_id) and str(machine_id).startswith(MAC_PREFIX) and len(str(machine_id)) > len(MAC_PREFIX)


def is_phone_id(machine_id: Optional[str]) -> bool:
    """A device target without a computer: the iPhone (``iphone:<id>``) or, since v4.0.48, the Mac (``mac:<id>``)."""
    return (bool(machine_id) and str(machine_id).startswith(PREFIX) and len(str(machine_id)) > len(PREFIX)) \
        or is_mac_id(machine_id)


def is_phone_task(task: Any) -> bool:
    return is_phone_id(getattr(task, "machine_id", None))


def is_mac_task(task: Any) -> bool:
    return is_mac_id(getattr(task, "machine_id", None))


def device_of(machine_id: Optional[str]) -> str:
    if is_mac_id(machine_id):
        return str(machine_id)[len(MAC_PREFIX):]
    return str(machine_id)[len(PREFIX):] if is_phone_id(machine_id) else ""


def keep_extra(name: str) -> bool:
    return name.startswith("device_ui_") or name.startswith("device_phone_") or name.startswith("device_mac_") \
        or name in KEEP_EXTRA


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


# v4.0.23 安全限制 (aiw_api/phone_safety.py + the phone's PhoneSafety.swift): a device call refused because it would touch
# a bank / payment / securities app or a payment screen ends the iPhone task at once, whatever the confirm mode.
SAFETY_MARKS = ("REFUSED 安全限制", "安全限制：aiw 不会操作银行/支付/证券类 App", "安全限制：检测到支付/转账界面")
SAFETY_STOP = "安全限制：aiw 不会操作银行/支付/证券类 App（也不会在支付/转账界面操作），任务已停止。"


def safety_refused(res: Any) -> bool:
    if isinstance(res, dict):
        if res.get("refused") and res.get("safety", True):
            return True
        return any(m in str(res.get("error") or "") for m in SAFETY_MARKS)
    return any(m in str(res or "") for m in SAFETY_MARKS)


PROMPT += ("- 安全限制（不可关闭）：绝不打开或操作银行、支付（支付宝/云闪付/PayPal 等）、证券/股票/基金、加密货币、钱包类 App，"
           "也不在任何 App 的支付/转账/输入支付密码界面操作；工具返回 REFUSED 安全限制 时立刻用 fail 结束任务并告诉用户原因，不要重试或绕过。\n")

_guard_feed = Guard.feed


def _safety_feed(self, tool: str, ok: bool, res: Any, args: Optional[dict] = None):
    if str(tool or "").startswith("device_") and safety_refused(res):
        return None, SAFETY_STOP
    return _guard_feed(self, tool, ok, res, args)


Guard.feed = _safety_feed   # type: ignore[method-assign]


# --------------------------------------------------------------------------- v4.0.48 「我的 Mac」
MAC_PROMPT = """
=== 本任务的目标：用户的 Mac（macOS）— 这一节优先于上面所有关于“电脑/桌面/VM/浏览器/shell”和 iPhone 的说明 ===
THIS TASK RUNS ON THE USER'S OWN MAC through the aiw menu-bar app, NOT on the Linux computer / VM. There is no shell,
no VM screen, no BrowserOS and no file tools in this task; nothing you see is the VM. Use only device_mac_open /
device_mac_tree / device_mac_press / device_mac_click / device_mac_type / device_mac_key / device_mac_scroll /
device_mac_screenshot:
- 打开东西，按这个顺序（链接优先）：
  1) 能用链接直达的（网页、App 的 scheme 链接）先 device_mac_open(url=…)：网页用 https 链接（会在默认浏览器打开），
     不确定 deep link 参数时只给 scheme 本身，不要编造参数。银行/支付类链接会被拒绝。
  2) 没有链接就 device_mac_open(bundle_id=…) 或 device_mac_open(app="App 名称")。常见 bundle id：Safari com.apple.Safari、
     Chrome com.google.Chrome、访达 com.apple.finder、备忘录 com.apple.Notes、信息 com.apple.MobileSMS、
     邮件 com.apple.mail、日历 com.apple.iCal、提醒事项 com.apple.reminders、系统设置 com.apple.systempreferences、
     微信 com.tencent.xinWeChat、QQ com.tencent.qq、飞书 com.bytedance.macos.feishu、钉钉 com.alibaba.DingTalkMac、
     VS Code com.microsoft.VSCode、终端 com.apple.Terminal。
  3) 打开后先看返回的 tree（当前最前面窗口）里有没有要的入口，有就 device_mac_press(index) 直接按。
  4) 前面都不行才用 Spotlight：device_mac_key(keys="cmd+space") → device_mac_type(text="App 名称", enter=true)。
- 看屏幕靠控件树：device_mac_tree 给出 [序号] 角色 "标题" value=… (x,y,w,h) tap；每个动作的返回里已带动作后的新 tree、
  前台 App foreground 和 changed，不用再单独调用 mac_tree。树为空/看不懂（如游戏、画布、某些 Electron App）再 device_mac_screenshot。
- 点击：优先 device_mac_press(index)（AXPress，不行会在元素中心点击）；device_mac_click(x, y) 用屏幕点坐标（截图像素 ÷ scale）。
- 输入：device_mac_type(text, index=输入框序号, enter=是否回车)；浏览器地址栏用 device_mac_key("cmd+l") 再 device_mac_type(url, enter=true)。
  常用快捷键：cmd+t 新标签页、cmd+w 关标签、cmd+f 查找、cmd+c/cmd+v 复制粘贴、cmd+tab 切 App、escape 关弹窗。
- 发消息/发邮件/提交表单（回车发送、点「发送」）属于高风险操作，会先请用户确认；输入好内容后再发。
- 每步看返回的 changed：changed=false 表示界面没变化，不要重复同样操作，换一种方法。连续 2 次没变化就停下用 fail 报告。
- 用户在 Mac 菜单栏点了「停止」时工具会返回“已停止”：立刻 done/fail 并说明，不要重试。
- 已经拿到用户要的信息就立刻 done，不要多做；不需要 note_finding / update_plan。
- 安全限制（不可关闭）：绝不打开或操作银行、支付、证券/股票/基金、加密货币、钱包类 App 或网站支付页，也不在任何支付/转账/输入支付密码界面操作；
  工具返回 REFUSED 安全限制 时立刻用 fail 结束任务并告诉用户原因，不要重试或绕过。
- Mac 不在线（工具返回“设备不在线/超过等待时间”）时：用 ask_user 告诉用户“请在 Mac 上打开 aiw 菜单栏 App 并保持连接”，或 fail，不要改用虚拟机。
"""

MAC_FIRST_NOTE = ("No screenshot: this task has no Linux computer. Its target is the user's Mac - look at it with "
                  "device_mac_tree or device_mac_screenshot, act on it with the other device_mac_* tools.")

MAC_REFUSE = ("REFUSED: {tool} is a VM / computer tool, and this task's target is the user's Mac through the aiw app. "
              "Use device_mac_open / device_mac_tree / device_mac_press / device_mac_click / device_mac_type / "
              "device_mac_key / device_mac_scroll / device_mac_screenshot.")


def prompt_for(task: Any) -> str:
    return MAC_PROMPT if is_mac_task(task) else PROMPT


def first_note(task: Any) -> str:
    return MAC_FIRST_NOTE if is_mac_task(task) else FIRST_NOTE


def refuse_text(task: Any, tool: str) -> str:
    return (MAC_REFUSE if is_mac_task(task) else REFUSE).format(tool=tool)
