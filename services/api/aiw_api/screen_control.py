"""v4.0.48 通话中控制屏幕 (aiw 版 Skydive): during a voice / video call the realtime model itself sees the iPhone or the
Mac screen and acts on it with function calls, instead of handing the work to a background agent (create_aiw_task).

  setting   kv models.omni_screen_control on | off (empty = off: nothing here runs), omni_screen_fps (iPhone frames a
            second, default 1), omni_screen_mac_fps (Mac, default 1.5), omni_screen_minutes (most minutes of screen video
            a call sends, default 10; after that only the element tree goes to the model).
  start     the model calls screen_control(action="start", device="iphone" | "mac") when the user asks to operate the
            phone / Mac (any screen_* action starts it too). From then on a frame loop captures the device's screen
            (ui_screenshot / mac_screenshot through DeviceHub.capture: the same safety as every device call) at most fps
            times a second, skips a frame while the previous capture is still running, and feeds it to the backend as
            video input (Gemini realtimeInput.video, DashScope input_image_buffer.append, the turn backend's latest
            image). The compact indexed element tree goes in as context text every few seconds when it changed, and
            every action's result carries the new tree. A backend that refuses images (video_rejected) or a call past its
            video budget gets the tree text only.
  actions   screen_open (url first, then app / bundle id), screen_tap (index or x,y), screen_type, screen_scroll,
            screen_key, screen_look; routed to ui_* on the iPhone and mac_* on the Mac. Every action goes through
            DeviceHub.call → phone_safety / mac_safety (bank / payment apps and payment screens are refused, their frames
            are never sent). A send / submit / payment-like action (device_risk high, typing with enter, a 「发送」 button)
            returns "ask first" until the model calls it again with confirmed=true after the user said yes out loud
            (the iPhone 「全部放行」 setting skips that, as for wechat_chat).
  barge-in  the user saying 「停」「不对」「等等」「别点」… (OmniCall watches the user's transcript) cancels the running action,
            tells the device to drop it ({"type":"cancel"}) and refuses new actions for a moment.
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import io
import json
from dataclasses import dataclass
import logging
import re
import time
import uuid
from typing import Any, Awaitable, Callable, Optional

from . import screen_guidance as guidance

log = logging.getLogger("aiw.omni.screen")

DEFAULT_FPS = 1.0
DEFAULT_MAC_FPS = 1.5
DEFAULT_MINUTES = 10.0
MAX_FPS = 2.0
TREE_EVERY_S = 10.0         # tree context while frames go out (v4.0.78: less redundant text token churn)
TREE_ONLY_EVERY_S = 2.5     # tree context when the backend takes no images / the video budget is spent
TREE_MAX_CHARS = 2500
MAC_TREE_MAX_CHARS = 6000
MAX_FRAME_B64 = 256 * 1024  # DashScope: one image ≤256 KB after base64 (Gemini takes more; the same cap keeps it cheap)
HALT_S = 2.5                # after 「停」: new actions are refused this long
ACTION_TTL = 20.0
PLAN_MAX_STEPS = 12         # v4.0.57 screen_plan (OpenSkydive-style: one call per intent, waits run locally)
PLAN_WAIT_DEFAULT_MS = 5000
PLAN_WAIT_MAX_MS = 15000
PLAN_POLL_S = 0.4

STOP_RE = re.compile(r"^[\s，,。.!！]*(?:哎|唉|啊|嗯|喂|诶)?[\s，,]*(?:停下|停止|停一下|先停|快停|停|别点|别动|别按|别打开|不对|"
                     r"不是这个|错了|等等|等一下|取消|(?:stop|wait|cancel)(?![a-z]))", re.I)

_EXEC_FILLER_RE = re.compile(
    r"^(?:嗯+|啊+|哦+|噢+|诶+|好|好的|好嘞|行|可以|对|是的|没错|快点|快一点|你来做|你做|帮我做|你操作|你来操作|"
    r"继续|加油|好了吗|做完了吗|还在做吗|弄好了吗|看看|看一下|ok|okay|yes|go ahead)$",
    re.I,
)
_EXEC_SWITCH_RE = re.compile(
    r"^(?:打开|切换到?|切到|连接|连上|回到?(?:桌面|主屏|首屏)|返回(?:桌面|主屏|首屏)|退出|关闭)",
    re.I,
)


def _is_followup_supplement(text: str) -> bool:
    """True when a final user utterance during an active screen_do is a substantive mid-task addition (e.g.
    '然后把计算的那个过程标注在旁边'), rather than a short filler/urging ('你来做') or an app/device switch ('打开微信')."""
    clean = re.sub(r"^[\s，,。.!！?？:：;；]+|[\s，,。.!！?？:：;；]+$", "", str(text or ""))
    if len(clean) < 4 or is_stop(clean):
        return False
    stripped = re.sub(r"[\s，,。.!！?？]+", "", clean)
    if _EXEC_FILLER_RE.match(clean) or _EXEC_FILLER_RE.match(stripped):
        return False
    if _EXEC_SWITCH_RE.match(clean):
        return False
    return True

HANDOFF_RE = re.compile(r"交给\s*(?:aiw|AIW|助手|后台|你的助手|小秘)|后台(?:做|处理|跑|去)|让\s*(?:aiw|助手|后台)|云电脑|云\s*vm", re.I)

IPHONE_APPS = {
    "微信": "com.tencent.xin", "wechat": "com.tencent.xin", "飞猪": "com.taobao.travel", "飞猪旅行": "com.taobao.travel",
    "淘宝": "com.taobao.taobao4iphone", "京东": "com.360buy.jdmobile", "美团": "com.meituan.imeituan",
    "抖音": "com.ss.iphone.ugc.Aweme", "小红书": "com.xingin.discover", "哔哩哔哩": "tv.danmaku.bilianime",
    "b站": "tv.danmaku.bilianime", "高德": "com.autonavi.amap", "高德地图": "com.autonavi.amap", "百度地图": "com.baidu.map",
    "携程": "ctrip.com", "大众点评": "com.dianping.dpscope", "饿了么": "me.ele.ios.eleme", "拼多多": "com.xunmeng.pinduoduo",
    "滴滴": "com.xiaojukeji.didi", "网易云音乐": "com.netease.cloudmusic", "qq": "com.tencent.mqq",
    "钉钉": "com.laiwang.DingTalk", "飞书": "com.bytedance.ee.lark", "企业微信": "com.tencent.ww",
    "设置": "com.apple.Preferences", "settings": "com.apple.Preferences", "safari": "com.apple.mobilesafari",
    "浏览器": "com.apple.mobilesafari", "相册": "com.apple.mobileslideshow", "照片": "com.apple.mobileslideshow",
    "备忘录": "com.apple.mobilenotes", "信息": "com.apple.MobileSMS", "短信": "com.apple.MobileSMS",
    "地图": "com.apple.Maps", "日历": "com.apple.mobilecal", "相机": "com.apple.camera", "app store": "com.apple.AppStore",
    "无边记": "com.apple.freeform", "freeform": "com.apple.freeform", "提醒事项": "com.apple.reminders",
    "文件": "com.apple.DocumentsApp", "时钟": "com.apple.mobiletimer", "计算器": "com.apple.calculator",
    "天气": "com.apple.weather", "音乐": "com.apple.Music", "电话": "com.apple.mobilephone", "通讯录": "com.apple.MobileAddressBook",
    "快捷指令": "com.apple.shortcuts", "健康": "com.apple.Health", "钱包": "com.apple.Passbook", "图书": "com.apple.iBooks",
    "支付宝": "com.alipay.iphoneclient",   # listed so the safety check names it (always refused)
}
# scheme -> bundle id, so a link-only open on the iPhone knows which app should end up in front
IPHONE_SCHEMES = {"weixin": "com.tencent.xin", "fliggy": "com.taobao.travel", "taobao": "com.taobao.taobao4iphone",
                  "openapp.jdmobile": "com.360buy.jdmobile", "imeituan": "com.meituan.imeituan",
                  "snssdk1128": "com.ss.iphone.ugc.Aweme", "xhsdiscover": "com.xingin.discover",
                  "bilibili": "tv.danmaku.bilianime", "iosamap": "com.autonavi.amap", "baidumap": "com.baidu.map",
                  "ctrip": "ctrip.com", "dianping": "com.dianping.dpscope", "eleme": "me.ele.ios.eleme",
                  "pinduoduo": "com.xunmeng.pinduoduo", "diditaxi": "com.xiaojukeji.didi", "orpheus": "com.netease.cloudmusic",
                  "mqq": "com.tencent.mqq", "dingtalk": "com.laiwang.DingTalk", "lark": "com.bytedance.ee.lark",
                  "wxwork": "com.tencent.ww", "maps": "com.apple.Maps", "sms": "com.apple.MobileSMS",
                  "prefs": "com.apple.Preferences", "app-prefs": "com.apple.Preferences",
                  "http": "com.apple.mobilesafari", "https": "com.apple.mobilesafari"}
IPHONE_KEYS = ("home", "back", "app_switcher", "volume_up", "volume_down", "enter", "delete")

_DEV = {"type": "string", "enum": ["iphone", "mac"], "description": "要操作的设备；不填 = 正在控制的那台"}
SCREEN_TOOL_SPECS = [
    {"type": "function", "function": {
        "name": "screen_do",
        "description": "（优先用于多步操作、跨页面查找、画画、Word/文档做题填括号与旁注、或无控件列表 App）把用户的完整操作意图一次交给视觉执行引擎在 iPhone 或 Mac 上静默做完并看画面核实，最后只返回一条核实后的事实结果。"
                       "例如：打开某 App 搜索并点进结果、在 Word/Pages/Excel 里看题解答并填入括号或标注计算过程、在画布/白板里画图、填写表单。screen_do 执行期间若用户补充新要求，再次调用 screen_do(goal=\"补充要求：...\") 会自动静默并入当前任务，严禁在 screen_do 运行期间穿插调用 screen_tap / screen_type。遇到发送/提交/付款会暂停返回待确认，用户口头同意后带 confirmed=true 继续。",
        "parameters": {"type": "object", "properties": {
            "goal": {"type": "string", "description": "要完成的具体操作目标（只写题号/位置和动作要求，如“解答第一大题第8题并在旁边标注解题过程”；严禁把你在低清画面里猜的算式或符号抄进 goal 里以免误导高清视觉引擎）"},
            "device": _DEV,
            "max_steps": {"type": "integer", "description": "最多执行几步，默认 10"},
            "confirmed": {"type": "boolean", "description": "用户已口头同意高风险步骤（发送/提交/删除等）"}},
            "required": ["goal"]}}},
    {"type": "function", "function": {
        "name": "screen_control",
        "description": "通话中直接控制屏幕：用户让你在 iPhone 或 Mac 上操作（打开 App/网页、点、输入、滑动）时先调用 start，"
                       "之后你会持续看到那台设备的屏幕画面和带序号的控件列表，再用 screen_open / screen_tap / screen_type / "
                       "screen_scroll / screen_key 一步步直接做，执行时保持安静，有结果再简短说明。做完或用户说不用了就 stop。",
        "parameters": {"type": "object", "properties": {
            "action": {"type": "string", "enum": ["start", "stop", "status"]}, "device": _DEV}, "required": ["action"]}}},
    {"type": "function", "function": {
        "name": "screen_open",
        "description": "在正在控制的设备上打开 App 或链接，链接优先：能直达页面时给 url（https 链接或 App 的 scheme deep link，"
                       "不确定参数时只给 scheme 如 fliggy://），否则给 app（App 名称，如 微信、飞猪、Safari、备忘录）或 bundle_id。",
        "parameters": {"type": "object", "properties": {
            "url": {"type": "string"}, "app": {"type": "string"}, "bundle_id": {"type": "string"}, "device": _DEV},
            "required": []}}},
    {"type": "function", "function": {
        "name": "screen_tap",
        "description": "点屏幕上的元素：优先 index（控件列表里的 [序号]）；控件列表里没有时，照画面上看到的位置给 nx、ny"
                       "（画面的 0-1000 比例坐标：左上 0,0，右下 1000,1000）；x、y 只在从控件列表的 (x,y,w,h) 算出屏幕点时用。"
                       "Mac 上也可以给 text（按钮/链接上的字）。"
                       "要点「发送/提交/付款」类按钮时，先口头问用户，用户同意后带 confirmed=true。",
        "parameters": {"type": "object", "properties": {
            "index": {"type": "integer"},
            "nx": {"type": "number", "description": "画面上的横向比例位置 0-1000"},
            "ny": {"type": "number", "description": "画面上的纵向比例位置 0-1000"},
            "x": {"type": "number", "description": "屏幕点（从控件列表 frame 算出）"}, "y": {"type": "number"},
            "text": {"type": "string", "description": "Mac：按钮/链接上的字（不给 index、x、y 时用）"},
            "confirmed": {"type": "boolean", "description": "用户已口头同意这一步（发送/提交类）"}, "device": _DEV},
            "required": []}}},
    {"type": "function", "function": {
        "name": "screen_type",
        "description": "在输入框里输入文字（index = 输入框序号；没有控件列表的 App 如微信时可直接给 nx、ny 画面 0-1000 比例坐标先点中输入框再输入；都不给则输入到当前焦点）。搜索框只写关键词本身。enter=true 会回车/发送："
                       "发消息前先口头复述内容问用户，同意后带 confirmed=true。",
        "parameters": {"type": "object", "properties": {
            "text": {"type": "string"}, "index": {"type": "integer"},
            "nx": {"type": "number", "description": "无控件列表时输入框的横向比例位置 0-1000"},
            "ny": {"type": "number", "description": "无控件列表时输入框的纵向比例位置 0-1000"},
            "x": {"type": "number"}, "y": {"type": "number"},
            "enter": {"type": "boolean"},
            "confirmed": {"type": "boolean"}, "device": _DEV}, "required": ["text"]}}},
    {"type": "function", "function": {
        "name": "screen_scroll",
        "description": "滚动/翻页：direction 填想看的内容位置——看下面的内容 / 短视频下一条 / 聊天列表往下看必须填 \"down\""
                       "（注意：中文口语说「往上滑 / 上滑看下一条」是指手指往上推，看的是下面下一条，direction 必须填 \"down\"！）；"
                       "看上面的内容 / 回到上一条 / 滑回列表顶部才填 \"up\"；left/right 横向翻。",
        "parameters": {"type": "object", "properties": {
            "direction": {"type": "string", "enum": ["up", "down", "left", "right"]},
            "amount": {"type": "integer", "description": "Mac 滚动格数 1-20，默认 5"}, "device": _DEV},
            "required": ["direction"]}}},
    {"type": "function", "function": {
        "name": "screen_key",
        "description": "按键：iPhone 用 home（回桌面）/back（返回）/app_switcher/enter/delete；Mac 用快捷键如 cmd+t、cmd+l、"
                       "cmd+space、return、escape、tab。",
        "parameters": {"type": "object", "properties": {
            "key": {"type": "string"},
            "hold_ms": {"type": "integer", "description": "Mac：按住多久再松开（游戏里按住方向键/空格），不填 = 按一下"},
            "device": _DEV}, "required": ["key"]}}},
    {"type": "function", "function": {
        "name": "screen_drag",
        "description": "按住拖动：画笔画线/手写、框选、拖动图层/窗口/滑块、iPhone 拖动排序。points 只给几个关键点"
                       "（画面上的 0-1000 比例坐标，左上 0,0，右下 1000,1000；normalized=false 时才是屏幕点），"
                       "曲线在本地连成平滑线（smooth，默认多于 2 点时平滑；框选和直线给 smooth=false）。"
                       "Mac 上 modifiers 可按住 shift/cmd/option（如 PS 里 shift 拉直线）。",
        "parameters": {"type": "object", "properties": {
            "points": {"type": "array", "items": {"type": "array", "items": {"type": "number"}},
                       "description": "[[x,y],…] 2-40 个关键点"},
            "normalized": {"type": "boolean", "description": "points 是 0-1000 比例坐标（默认 true）"},
            "smooth": {"type": "boolean"}, "duration_ms": {"type": "integer"},
            "hold_ms": {"type": "integer", "description": "按下后先停多久（拖动排序 400-800）"},
            "modifiers": {"type": "string"}, "device": _DEV}, "required": ["points"]}}},
    {"type": "function", "function": {
        "name": "screen_draw",
        "description": "一次画多笔（画简笔画、图形、写字）：strokes 是多条折线 [[[x,y],…], …]（1-30 笔，每笔 2-30 个关键点，默认 0-1000 画面比例坐标，本地自动平滑）。"
                       "画动物/人物/自行车/图表等优先用 screen_draw 一次画完多笔，比一笔一笔调 screen_drag 快得多。",
        "parameters": {"type": "object", "properties": {
            "strokes": {"type": "array", "items": {"type": "array", "items": {"type": "array", "items": {"type": "number"}}},
                        "description": "多笔折线列表，每笔是一串 [x,y] 关键点"},
            "normalized": {"type": "boolean", "description": "坐标是 0-1000 比例坐标（默认 true）"},
            "smooth": {"type": "boolean", "description": "曲线平滑（默认 true）"},
            "speed": {"type": "number", "description": "iPhone 画笔速度 pt/s（默认 550）"},
            "device": _DEV}, "required": ["strokes"]}}},
    {"type": "function", "function": {
        "name": "screen_plan",
        "description": "一次做完一串操作（借鉴 OpenSkydive：一个意图一次调用，等待在本地完成），比一步一调快得多。steps 按顺序执行，每步是其一："
                       "{tap: 序号 或 \"按钮/链接上的字\"} | {tap: [x, y]} | {type: \"文字\", into: 序号或\"输入框上的字\", enter: bool} | "
                       "{key: \"cmd+t\"} | {scroll: \"down\"} | {open: \"https 链接 / scheme 链接 / App 名称\"} | "
                       "{wait: {text: \"等它出现的字\"} 或 {gone: \"等它消失的字\"} 或 {changed: true} 或 {ms: 800}, timeout_ms: 最多等多久}。"
                       "tap/into 写字时按当时最新的控件列表找元素，页面变了序号变了也不怕；序号只对还没变的当前页面有效。"
                       "until 是全部做完后要等到的条件（写法同 wait）。某步失败、等不到、或遇到发送/提交/付款类步骤就停在那里，"
                       "返回做到第几步；发送类那步先问用户，同意后单独用 screen_tap / screen_type 带 confirmed=true 做。最多 12 步。",
        "parameters": {"type": "object", "properties": {
            "steps": {"type": "array", "items": {"type": "object"}, "description": "按顺序的步骤，1-12 个"},
            "until": {"type": "object", "description": "可选：做完后等到的条件，如 {\"text\": \"搜索结果\"}"},
            "device": _DEV}, "required": ["steps"]}}},
    {"type": "function", "function": {
        "name": "screen_look",
        "description": "重新读取当前屏幕的控件列表（带序号），画面看不清或刚切换页面时用。",
        "parameters": {"type": "object", "properties": {"device": _DEV}, "required": []}}},
]
SCREEN_TOOL_SPECS.extend(guidance.specs(_DEV))
for _spec in SCREEN_TOOL_SPECS:
    if _spec["function"]["name"] in ("screen_tap", "screen_type"):
        _spec["function"]["parameters"]["properties"]["seq"] = {
            "type": "string", "description": "用 index 时带上看到的控件树序号 seq，画面变化后重新看"}
SCREEN_TOOLS = tuple(t["function"]["name"] for t in SCREEN_TOOL_SPECS)

NOTE = ("\n通话中控制屏幕（已开启）：用户让你在手机或 Mac 上直接操作时，按以下铁律执行：\n"
        "- **仅在用户明确说「教我点 / 指给我看、我自己点」或开启教学模式时才用 screen_guide**；当用户要求「在屏幕上标注 / 旁边标注计算过程 / 用批注写解题过程 / 在 PDF、图片、网页或 Word 上圈出或标注」时，采用 **Skydive 式全屏透明浮层标注**（优先调 `screen_do` 让视觉引擎看清坐标后用 `annotate` 原位标出，或简单单点直接调 `screen_annotate`；用户说「清除标注 / 关掉批注」时调 `screen_annotate(action=\"clear\")`），无需去点 Word 自带的批注菜单！跨设备转填文字用 screen_transfer，不能自动发送。\n"
        "- **单设备原则**：同一时刻只能控制一台设备（iPhone 或 Mac），严禁并行调用两次 screen_control(start) 连两台设备，也绝不能说「两台都已连接成功」；切换设备时会断开上一台。\n"
        "【静默执行与事实汇报铁律】\n"
        "- 多步操作、画画、跨页面搜索、Word 文档精准填表/填括号、或无控件列表的 App（如微信聊天列表），优先直接调用 screen_do(goal=..., device=\"iphone\" 或 \"mac\") 一次静默做完并看画面核实；单步简单操作（如只打开一个 App、回桌面、滚一下）可直接用 screen_open / screen_tap / screen_type / screen_scroll / screen_key / screen_draw / screen_plan。\n"
        "- 执行期间保持安静，**不要播报中间进度**（不要说「正在点」「正在滑」「再试一次」「马上为您打开」），也不要在工具返回结果前抢先说已经做好。\n"
        "- **严禁说假话或自相矛盾**：仅当工具返回「已完成（已看画面核实）」或直接读到目标状态后，才用一句简短事实告诉用户结果；「已完成设备动作」仅表示已执行，不能推断目标达成。工具返回「未生效」、报错或「未完成」时，必须如实告诉用户没做成或卡在哪里，绝不能前一句说没做好、后一句又说已填好。\n"
        "- **严禁没调工具就假装已在前台**：用户说「打开 XX」时，只要当前前台不是 XX，必须立刻调用 screen_open(app=\"XX\")，绝不能凭猜测说「已经在前台了」。\n"
        "- **查询/查看类命令直接报真实结果**：执行完查看磁盘、内存、日志、网页等操作后，直接读工具返回的最新内容或最新画面说出具体真实数据，不要只说「命令已经执行了」或让用户自己看屏幕。\n"
        "- 用户说「停」「不对」「等等」时立刻停下听用户说。发送消息、提交订单、付款、删除类操作必须先口头确认，用户同意后带 confirmed=true；"
        "银行/支付类 App 和支付界面一律不操作（工具会返回 REFUSED 安全限制，照实告诉用户，不要重试）。\n"
        "【通用操作规则（适用所有 iOS / Mac App）】\n"
        "- 用户说「我的 Mac」「Mac 上」「这台电脑」指的是用户自己的 Mac，用 device=\"mac\" 直接操作，不是 aiw 的云电脑。\n"
        "- 屏幕控制进行中时，用户说「搜索」「查一下」「打开」「看看」都是让你在那台设备上亲手做，绝不要用 create_aiw_task 交给后台；"
        "只有用户明确说「交给 aiw」「交给助手」「后台做」时才用 create_aiw_task；create_aiw_task 被拦下（没有交给后台）时，不要说「在后台帮您查」，接着自己在屏幕上做。\n"
        "- 打开 App 不确定 bundle id 时只给 app 名字（如 screen_open(app=\"飞猪旅行\")），不要编 bundle id；在 Mac 浏览器里搜索可直接 screen_open(url=\"https://www.google.com/search?q=<关键词>\")；在搜索框/地址栏输入关键词回车（带 index）是搜索，不用先问用户。\n"
        "- 没调用工具、或工具结果不是「已完成」、或写着「未生效」「界面没有变化」时，不要说「已经打开了」「弹窗关掉了」，照实说没成功并换个方法。\n"
        "- 点链接/按钮优先用控件列表里的 index；App 没有控件列表（微信聊天列表、抖音视频页等只给空列表或极少导航按钮）时，点击具体聊天行/评论按钮**优先调用 screen_do** 由视觉引擎精准定位，若自己调 screen_tap 必须用 nx、ny（0-1000 比例坐标），**严禁为了「返回」去盲点 index=0**（微信首页的 index=0 往往是搜索或右上角「+」菜单，点错会弹出浮层挡住列表；若 screen_key(key=\"back\") 返回未生效说明已在 App 首页，如实告知用户或确认是否要回手机桌面 home）。\n"
        "- 短视频「下一条 / 往上滑看下一条」或列表往下翻页，screen_scroll 的 direction 必须填 \"down\"（看下面的内容），回到上一条或滑回顶部才填 \"up\"。"
        "用户说「向下滑 / 往上滑 / 继续滑」等单次滑动指令时，调用一次 screen_scroll 返回「已完成滚动」即代表已滑动成功，**严禁在同一轮紧接着又补调一次 screen_drag**。\n"
        "- **严禁在同一轮同时并发调用 screen_tap 和 screen_type**（点歪或点击未生效时会导致在错误光标处乱输字）：要点击输入框再输入，直接用一次 screen_type(index=...) 或 screen_type(nx=..., ny=..., text=...) 完成。\n"
        "- **screen_do 执行期间严禁穿插单步工具，也严禁抢先汇报完成**：一旦调用了 screen_do，在收到它的最终 functionResponse 前，严禁并发调用 screen_tap / screen_type / screen_scroll / screen_drag；如果用户在 screen_do 运行中途又说了补充的话（如「来写解题过程」「把过程标注在旁边」），**此时任务还没做完，绝对禁止抢先对用户说「已经填好了 / 批注已成功插入」**！系统会自动把补充话语并入当前 screen_do（你也可再调一次 `screen_do(goal=\"补充要求：...\")` 静默合并），等最终结果返回后再开口汇报。\n"
        "- **Skydive 全屏任意位置标注 vs 文档填字**：只要用户说「标注 / 批注 / 圈出来 / 在图片或 PDF 上写答案或解题过程 / 在旁边标出计算步骤」，无论当前是 **Word、PDF、图片、网页还是任意软件**，一律交给 `screen_do`（或 `screen_annotate`）用**屏幕透明浮层**直接在题目旁边弹出带箭头的解题批注卡、画框画圈或原位写红字答案，不要去翻找软件菜单栏里的“插入批注”，更严禁语音模型自己用 `screen_type(nx, ny)` 盲输算式。调用 `screen_do` 时 `goal` **只写题号和要求**（如「做第一大题填一填第8题并在旁边标注解题过程」），**严禁把你自己猜的算式（如 △-△=...）写进 `goal`**，由 `screen_do` 的高清视觉引擎自己看原图符号解答。\n"
        "- 改出发地/目的地这类城市：先点城市，进入选城页后用 screen_type(index=选城页搜索框序号, text=城市名)，再点搜索结果里的那个城市，不要回车乱搜。\n"
        "- 用户自己切了 App 或问「看到这个程序了吗」时，先 screen_look 读当前前台 App 再回答，别按旧的控件列表说话；"
        "用户说「在输入框/对话框里输入 XX」或「我已经点到输入框了」，就直接 screen_type(text=XX) 不给 index（输入到光标所在处），不要反问。\n"
        "- Mac 上的「备忘录」不能手绘：要画画就 screen_open(app=\"无边记\") 新建白板再用 screen_draw / screen_drag 画。"
        "用户要你画画时就动手画，不要推辞：先确认进入绘图模式（如 iPhone 无边记点底部工具栏的笔/「绘图」按钮，打开后默认已选笔，不要重复点已选中的笔以免弹出「字重」浮层），"
        "再用 screen_draw(strokes=[...]) 一次画完多笔（圆给 8-12 个点，够大占画面 1/3 以上）；返回「未生效」或「这一笔没有画上」时绝不能说画好了，先进入绘图模式或关掉浮层再重画。\n"
        "- 不要在同一轮同时并发调用 screen_tap 和 screen_drag / screen_draw；画布、表格这类内容以画面和撤销状态为准。\n"
        "- 语音识别会听错同音字：要画或要找的东西名字说不通时按读音猜常见的（「提壶/题胡」多半是「鹈鹕」），拿不准就先问一句。\n"
        "- 全部做完后如不再需要控屏可调用 screen_control(action=\"stop\")。")


# --------------------------------------------------------------------------- settings
def settings(store) -> dict:
    m = (store.kv_get("models", {}) or {}) if store is not None else {}

    def f(k: str, d: float, lo: float, hi: float) -> float:
        try:
            v = float(m.get(k) or d)
        except (TypeError, ValueError):
            v = d
        return max(lo, min(hi, v))
    return {"enabled": str(m.get("omni_screen_control") or "off").strip().lower() == "on",
            "fps": f("omni_screen_fps", DEFAULT_FPS, 0.2, MAX_FPS),
            "mac_fps": f("omni_screen_mac_fps", DEFAULT_MAC_FPS, 0.2, MAX_FPS),
            "max_video_s": f("omni_screen_minutes", DEFAULT_MINUTES, 1, 60) * 60.0}


def is_stop(text: Any) -> bool:
    """The user's words (partial or final transcript) say stop / that's wrong — short utterances only, so
    「停车场在哪」 is not a stop."""
    t = str(text or "").strip()
    if not t or len(t) > 24:
        return False
    if re.search(r"停车|停留|不停", t):
        return False
    return bool(STOP_RE.search(t))


# --------------------------------------------------------------------------- frame throttle
class FrameThrottle:
    """At most fps frames a second, never two captures at once (a capture still running = skip), and at most
    max_video_s seconds of video per call (each sent frame counts 1/fps seconds)."""

    def __init__(self, fps: float, max_video_s: float):
        self.fps = max(0.05, min(MAX_FPS, float(fps)))
        self.interval = 1.0 / self.fps
        self.max_video_s = float(max_video_s)
        self.inflight = False
        self.last = 0.0
        self.sent = 0
        self.skipped = 0
        self.failed = 0

    @property
    def used_s(self) -> float:
        return self.sent / self.fps

    def exhausted(self) -> bool:
        return self.used_s >= self.max_video_s

    def ready(self, now: float) -> bool:
        if self.exhausted():
            return False
        if now - self.last < self.interval:
            return False
        if self.inflight:   # the previous capture is not back yet: this tick's frame is skipped
            self.skipped += 1
            return False
        return True

    def begin(self, now: float) -> None:
        self.inflight, self.last = True, now

    def end(self, sent: bool) -> None:
        self.inflight = False
        if sent:
            self.sent += 1
        else:
            self.failed += 1

    def nudge(self) -> None:
        """Right after an action: the next tick captures at once (the user wants to see the result)."""
        self.last = 0.0


FRAME_SAME_DIFF = 1.2      # v4.0.56: mean grey-level change (0-255) below which a frame counts as unchanged
FRAME_KEEPALIVE_S = 12.0   # an unchanged screen still sends one frame this often (v4.0.78: save idle tokens)


def frame_signature(b64: str) -> Optional[bytes]:
    """A tiny grey thumbnail of a JPEG frame (48x30), to tell whether the screen changed."""
    try:
        from PIL import Image
        im = Image.open(io.BytesIO(base64.b64decode(b64))).convert("L").resize((48, 30))
        return im.tobytes()
    except Exception:  # noqa: BLE001
        return None


def frame_diff(a: Optional[bytes], b: Optional[bytes]) -> float:
    """Mean absolute grey-level difference of two signatures; 255 when either is missing."""
    if not a or not b or len(a) != len(b):
        return 255.0
    return sum(abs(x - y) for x, y in zip(a, b)) / len(a)


def shrink_jpeg(b64: str, limit: int = MAX_FRAME_B64) -> Optional[str]:
    """A frame over the backend's size cap is re-encoded smaller (Pillow); None when it cannot be made to fit."""
    if len(b64) <= limit:
        return b64
    try:
        from PIL import Image
        img = Image.open(io.BytesIO(base64.b64decode(b64))).convert("RGB")
    except Exception:  # noqa: BLE001
        return None
    full = max(img.size)
    # v4.0.55: lower the quality at full size first, so the frame keeps matching the screen's point coordinates
    for side, q in ((full, 45), (full, 35), (full, 28), (1024, 55), (860, 50), (720, 45), (600, 40)):
        im = img.copy()
        if side < full:
            im.thumbnail((side, side))
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=q)
        out = base64.b64encode(buf.getvalue()).decode()
        if len(out) <= limit:
            return out
    return None


def _short(v: Any, n: int = 140) -> str:
    """A value for the log on one line; a PIN-like text is masked."""
    if isinstance(v, dict) and re.match(r"^\s*\d{4,8}\s*$", str(v.get("text") or "")):
        v = {**v, "text": "***"}
    t = re.sub(r"\s+", " ", str(v if v is not None else "")).strip()
    return t if len(t) <= n else t[:n] + "…"


def compact_tree(tree: Any, limit: int = TREE_MAX_CHARS) -> str:
    """The device tree for the model: indexed lines, collapsed indentation, cut at limit chars."""
    lines = []
    total = 0
    for ln in str(tree or "").splitlines():
        ln = re.sub(r"^(\[\d+\])\s+", r"\1 ", ln.rstrip())
        if not ln.strip():
            continue
        total += len(ln) + 1
        if total > limit:
            lines.append("…（更多控件省略，需要时 screen_look）")
            break
        lines.append(ln)
    return "\n".join(lines)


# --------------------------------------------------------------------------- routing
def route(device: str, name: str, args: dict, store=None) -> tuple[Optional[str], str, dict]:
    """A screen_* call -> (error, device tool, its raw args). iPhone: ui_*; Mac: mac_*."""
    a = dict(args or {})
    if device == "mac":
        if name == "screen_open":
            out = {k: str(a[k]).strip() for k in ("url", "bundle_id", "app") if str(a.get(k) or "").strip()}
            return (None, "mac_open", out) if out else ("要给 url、app 或 bundle_id", "mac_open", out)
        if name == "screen_tap":
            if a.get("index") is not None:
                return None, "mac_press", {k: a[k] for k in ("index", "seq") if k in a}
            if a.get("x") is not None and a.get("y") is not None:
                return None, "mac_click", {"x": a.get("x"), "y": a.get("y")}
            if str(a.get("text") or "").strip():   # v4.0.59: by the words on it (Chrome 直连 / the control tree)
                return None, "mac_click", {"text": str(a["text"]).strip()}
            return "要给 index，或 x 和 y，或按钮上的字 text", "mac_press", {}
        if name == "screen_type":
            out = {"text": a.get("text"), "enter": bool(a.get("enter"))}
            if a.get("index") is not None:
                out.update({k: a[k] for k in ("index", "seq") if k in a})
            elif a.get("x") is not None and a.get("y") is not None:
                out["x"], out["y"] = a["x"], a["y"]
            return None, "mac_type", out
        if name == "screen_scroll":
            out = {"direction": str(a.get("direction") or "down").lower()}
            if a.get("amount") is not None:
                out["amount"] = a["amount"]
            return None, "mac_scroll", out
        if name == "screen_key":
            out = {"keys": str(a.get("key") or a.get("keys") or "")}
            if a.get("hold_ms") is not None:
                out["hold_ms"] = a["hold_ms"]
            return None, "mac_key", out
        if name == "screen_drag":
            out = {k: a[k] for k in ("points", "smooth", "duration_ms", "hold_ms", "modifiers") if a.get(k) is not None}
            return (None, "mac_drag", out) if out.get("points") else ("要给 points（至少两个 [x,y]）", "mac_drag", out)
        if name == "screen_draw":
            strokes = [s for s in (a.get("strokes") or []) if isinstance(s, list) and len(s) >= 2]
            if not strokes:
                return "screen_draw 要给 strokes（至少 1 笔，每笔至少 2 个 [x,y]）", "mac_draw", {}
            out = {"strokes": strokes[:30]}
            if a.get("smooth") is not None:
                out["smooth"] = bool(a["smooth"])
            return None, "mac_draw", out
        if name == "screen_look":
            return None, "mac_tree", {"max_nodes": 150}
        return f"不支持的操作 {name}", "", {}
    # iPhone
    if name == "screen_open":
        url = str(a.get("url") or "").strip()
        bid = str(a.get("bundle_id") or "").strip()
        app = str(a.get("app") or "").strip()
        if not bid and app:
            bid = IPHONE_APPS.get(app.lower(), IPHONE_APPS.get(app, ""))
            if not bid and re.match(r"^[A-Za-z0-9][A-Za-z0-9.\-]*\.[A-Za-z0-9.\-]+$", app):
                bid = app
        if not bid and url:
            scheme = url.split(":", 1)[0].lower()
            bid = IPHONE_SCHEMES.get(scheme, "")
        if not bid and app:   # v4.0.62: the phone looks the name up among its installed apps
            bid = "app.byname"
        if not bid:
            return (f"不知道「{app or url}」在 iPhone 上的 bundle id：换成 App 的常用名，或 screen_key(home) 后用 Spotlight 搜",
                    "ui_open_app", {})
        out = {"bundle_id": bid}
        if url:
            out["url"] = url
        if app:
            out["app"] = app
        return None, "ui_open_app", out
    if name == "screen_tap":
        if a.get("index") is not None:
            return None, "ui_tap", {k: a[k] for k in ("index", "seq") if k in a}
        if a.get("x") is not None and a.get("y") is not None:
            return None, "ui_tap", {"x": a.get("x"), "y": a.get("y")}
        return "要给 index，或 x 和 y", "ui_tap", {}
    if name == "screen_type":
        out = {"text": a.get("text"), "enter": bool(a.get("enter"))}
        if a.get("index") is not None:
            out.update({k: a[k] for k in ("index", "seq") if k in a})
        elif a.get("x") is not None and a.get("y") is not None:
            out["x"], out["y"] = a["x"], a["y"]
        return None, "ui_type", out
    if name == "screen_scroll":
        d = str(a.get("direction") or "down").lower()
        # the iPhone swipes the finger: to see what is below, the finger goes up
        finger = {"down": "up", "up": "down", "left": "right", "right": "left"}.get(d)
        if not finger:
            return "direction 只能是 up/down/left/right", "ui_swipe", {}
        return None, "ui_swipe", {"direction": finger}
    if name == "screen_key":
        k = str(a.get("key") or "").strip().lower()
        k = {"return": "enter", "返回": "back", "主屏": "home", "桌面": "home"}.get(k, k)
        if k not in IPHONE_KEYS:
            return f"iPhone 只能按 {' / '.join(IPHONE_KEYS)}", "ui_key", {}
        return None, "ui_key", {"key": k}
    if name == "screen_drag":   # v4.0.56: the phone's ui_drag (screen points)
        pts = a.get("points") or []
        if not isinstance(pts, list) or len(pts) < 2:
            return "要给 points（至少两个 [x,y]）", "ui_drag", {}
        if bool(a.get("smooth", len(pts) > 2)) and len(pts) > 2:
            from . import device_bridge as _db
            pts = [[round(x, 1), round(y, 1)] for x, y in _db.catmull_rom(
                [[float(p[0]), float(p[1])] for p in pts if isinstance(p, (list, tuple)) and len(p) >= 2])]
        out = {"space": "screen", "path": pts}
        for k in ("duration_ms", "hold_ms"):
            if a.get(k) is not None:
                out[k] = a[k]
        return None, "ui_drag", out
    if name == "screen_draw":   # v4.0.68: batch multi-stroke drawing through iPhone ui_draw
        raw_strokes = a.get("strokes") or []
        if not isinstance(raw_strokes, list):
            return "screen_draw 要给 strokes（折线列表）", "ui_draw", {}
        from . import device_bridge as _db
        smooth = a.get("smooth", True)
        strokes = []
        for st in raw_strokes[:30]:
            pts = [[float(p[0]), float(p[1])] for p in (st if isinstance(st, list) else [])
                   if isinstance(p, (list, tuple)) and len(p) >= 2]
            if len(pts) < 2:
                continue
            if bool(smooth) and len(pts) > 2:
                pts = [[round(x, 1), round(y, 1)] for x, y in _db.catmull_rom(pts)]
            strokes.append(pts)
        if not strokes:
            return "screen_draw 要给 strokes（至少 1 笔，每笔至少 2 个 [x,y]）", "ui_draw", {}
        out: dict = {"space": "screen", "strokes": strokes, "speed": a.get("speed") or 550}
        return None, "ui_draw", out
    if name == "screen_look":
        return None, "ui_tree", {"max_nodes": 150}
    return f"不支持的操作 {name}", "", {}


# --------------------------------------------------------------------------- v4.0.57 screen_plan
ENTRY_ROLES = ("textField", "textArea", "searchField", "comboBox", "secureTextField", "textView")


def find_element(tree: str, text: str, entry: bool = False) -> Optional[int]:
    """The index of the tree element whose line shows `text` (a step written as words, not an index, so it still
    finds its target after the page re-numbered). Best: the quoted label equals the text; then a pressable / entry
    line; then the smallest element. entry=True prefers text-entry roles (typing into a field)."""
    from . import device_bridge as _db
    want = str(text or "").strip().lower()
    if not want or not tree:
        return None
    best, best_key = None, None
    for ln in str(tree).splitlines():
        mt = _db._TREE_LINE_RE.match(ln.strip())
        if not mt:
            continue
        body = mt.group(2) or ""
        low = body.lower()
        if want not in low:
            continue
        role = (body.split() or [""])[0]
        labels = [q.lower() for q in re.findall(r'"([^"]*)"', body)]
        exact = any(q.strip() == want for q in labels)
        tap = ln.rstrip().endswith(" tap")
        is_entry = role in ENTRY_ROLES
        area = int(mt.group(5)) * int(mt.group(6)) if mt.group(5) is not None else 10 ** 9
        if area <= 0:
            continue
        key = (0 if (is_entry if entry else exact) else 1, 0 if exact else 1, 0 if (tap or is_entry) else 1, area)
        if best_key is None or key < best_key:
            best, best_key = int(mt.group(1)), key
    return best


def _cond(c: Any) -> tuple[Optional[str], dict]:
    """A wait / until condition -> (error, {text | gone | changed | ms})."""
    if isinstance(c, str):
        c = {"text": c}
    if not isinstance(c, dict) or not c:
        return "wait 要写成 {text: …} / {gone: …} / {changed: true} / {ms: 800}", {}
    out = {}
    for k, alias in (("text", ("text", "ax_contains", "contains", "appear")), ("gone", ("gone", "ax_absent", "absent"))):
        for a in alias:
            if isinstance(c.get(a), str) and c[a].strip():
                out[k] = c[a].strip()[:80]
                break
    if c.get("changed") or c.get("screen_changed"):
        out["changed"] = True
    ms = c.get("ms")
    if isinstance(ms, (int, float)) and not isinstance(ms, bool) and ms > 0:
        out["ms"] = int(min(PLAN_WAIT_MAX_MS, ms))
    if not out:
        return "wait 要写成 {text: …} / {gone: …} / {changed: true} / {ms: 800}", {}
    return None, out


def cond_met(c: dict, tree: str, before: str) -> bool:
    low = str(tree or "").lower()
    if c.get("text") and c["text"].lower() not in low:
        return False
    if c.get("gone") and c["gone"].lower() in low:
        return False
    if c.get("changed") and tree == before:
        return False
    return True


def blind_step(st: Any) -> bool:
    """v4.0.64: a plan step that needs no fresh tree to run (a key, a scroll, typing at the cursor)."""
    if not isinstance(st, dict) or "wait" in st:
        return False
    if "key" in st or "scroll" in st:
        return True
    return "type" in st and st.get("into") is None and st.get("index") is None


def plan_step(st: Any, tree: str) -> tuple[Optional[str], str, dict, str]:
    """One screen_plan step -> (error, screen_* tool, its args, a short label for the log). Words are resolved
    against the newest tree; a bare index is taken as is."""
    if not isinstance(st, dict) or not st:
        return "每一步要是一个对象，如 {tap: \"登录\"}", "", {}, ""
    if "tap" in st or "click" in st or "press" in st:
        t = st.get("tap", st.get("click", st.get("press")))
        if isinstance(t, bool):
            return "tap 要给序号、按钮上的字或 [x, y]", "", {}, ""
        if isinstance(t, (list, tuple)) and len(t) >= 2:
            return None, "screen_tap", {"x": t[0], "y": t[1]}, f"点 ({t[0]},{t[1]})"
        if isinstance(t, (int, float)):
            return None, "screen_tap", {"index": int(t)}, f"点 [{int(t)}]"
        if isinstance(t, dict) and t.get("x") is not None:
            return None, "screen_tap", {"x": t.get("x"), "y": t.get("y")}, f"点 ({t.get('x')},{t.get('y')})"
        if isinstance(t, str) and t.strip():
            if t.strip().isdigit():
                return None, "screen_tap", {"index": int(t.strip())}, f"点 [{t.strip()}]"
            i = find_element(tree, t)
            if i is None:
                return f"屏幕上找不到「{t.strip()[:30]}」", "", {}, ""
            return None, "screen_tap", {"index": i}, f"点「{t.strip()[:20]}」[{i}]"
        return "tap 要给序号、按钮上的字或 [x, y]", "", {}, ""
    if "type" in st:
        text = st.get("type")
        if not isinstance(text, str) or not text:
            return "type 要给文字", "", {}, ""
        args: dict = {"text": text, "enter": bool(st.get("enter"))}
        into = st.get("into", st.get("index"))
        if isinstance(into, (int, float)) and not isinstance(into, bool):
            args["index"] = int(into)
        elif isinstance(into, str) and into.strip():
            i = int(into) if into.strip().isdigit() else find_element(tree, into, entry=True)
            if i is None:
                return f"屏幕上找不到输入框「{into.strip()[:30]}」", "", {}, ""
            args["index"] = i
        return None, "screen_type", args, f"输入「{text[:20]}」" + ("并回车" if args["enter"] else "")
    if "key" in st:
        out = {"key": str(st.get("key") or "")}
        if st.get("hold_ms") is not None:
            out["hold_ms"] = st["hold_ms"]
        return None, "screen_key", out, f"按 {out['key']}"
    if "scroll" in st:
        sc = st.get("scroll")
        d = sc.get("direction") if isinstance(sc, dict) else sc
        out = {"direction": str(d or "down")}
        if st.get("amount") is not None:
            out["amount"] = st["amount"]
        return None, "screen_scroll", out, f"滚动 {out['direction']}"
    if "open" in st:
        o = st.get("open")
        if isinstance(o, dict):
            out = {k: o[k] for k in ("url", "app", "bundle_id") if o.get(k)}
        else:
            o = str(o or "").strip()
            out = {"url": o} if re.match(r"^[A-Za-z][A-Za-z0-9+.\-]*:", o) else {"app": o}
        return None, "screen_open", out, f"打开 {_short(next(iter(out.values()), ''), 40)}"
    if "drag" in st:
        d = st.get("drag")
        out = dict(d) if isinstance(d, dict) else {"points": d}
        return None, "screen_drag", out, "拖动"
    return "不认识的步骤（只能是 tap / type / key / scroll / open / drag / wait）", "", {}, ""


_ADDR_RE = re.compile(r"地址|address|网址|url|omnibox", re.I)


def _search_box(tree: str, index: Any) -> bool:
    """The typing goes into a search box or a browser's address bar, judged by the tree line at index."""
    from . import device_bridge as _db
    if index is None:   # focus unknown: it may be a chat box, ask first as before
        return False
    if _db.search_target(tree, index):
        return True
    lab = _db._tree_label(tree, index)
    if not lab or _db.SEND_RE.search(lab):
        return False
    role = lab.split(None, 1)[0]
    if role in ("searchField", "comboBox", "textField") and re.search(r"搜索|search|查找|google", lab, re.I):
        return True   # v4.0.55: Google's box is a comboBox 「搜索」 on the Mac
    return bool(_ADDR_RE.search(lab))


_DOC_APP_RE = re.compile(r"Excel|Numbers|表格|Word|Pages|文稿|PowerPoint|Keynote|讲演|无边记|Freeform|文本编辑|TextEdit|"
                         r"备忘录|Notes|WPS|Sheets", re.I)
_CANVAS_APP_RE = re.compile(r"无边记|Freeform|备忘录|Notes|mobilenotes|画图|Paint|Sketch|Procreate|Photoshop|Illustrator|"
                            r"GoodNotes|Notability", re.I)
# v4.0.70: terminal / IDE apps where Return runs a command the user just asked for (not sending a chat message).
# Destructive shell commands still require confirmation.
_CLI_APP_RE = re.compile(r"终端|Terminal|iTerm|Warp|Ghostty|kitty|Alacritty|Visual Studio Code|VS ?Code|Cursor|"
                         r"Antigravity|Xcode|PyCharm|WebStorm|IntelliJ|Windsurf|Zed", re.I)
_DANGEROUS_CMD_RE = re.compile(
    r"(?:^|[;&|]\s*)(?:sudo\b|rm\s+-[a-z]*[rf]|mkfs\b|dd\s+if=|shutdown\b|reboot\b|halt\b|poweroff\b|"
    r"killall\b|pkill\s+-9|diskutil\s+erase|chmod\s+-R\s+777\s+/|chown\s+-R\b|"
    r"git\s+push\s+[^\n]*(?:--force|-f\b)|git\s+reset\s+--hard)|"
    r"\|\s*(?:ba)?sh\b|\bDROP\s+(?:DATABASE|TABLE)\b",
    re.I,
)


def needs_confirm(store, device: str, tool: str, args: dict, tree: str = "", fg: str = "") -> str:
    """'' = may run now; else why the user has to say yes first (sending / submitting / high risk)."""
    from . import device_bridge as _db
    a = args if isinstance(args, dict) else {}
    level, why = _db.device_risk(tool, a, tree)
    txt = str(a.get("text") or "")
    # v4.0.66: return after typing in Excel / Numbers / Word / a canvas is not sending anything;
    # v4.0.70: return in Terminal / IDE runs a CLI command directly (no confirm unless destructive)
    if tool == "mac_type" and a.get("enter") and fg and not a.get("app") and not _db._PIN_RE.match(txt):
        if _DOC_APP_RE.search(fg) and not _db.HIGH_RISK_RE.search(txt):
            return ""
        if _CLI_APP_RE.search(fg):
            if _DANGEROUS_CMD_RE.search(txt):
                return f"执行高风险终端命令「{txt[:40]}」"
            return ""
    if tool == "ui_type" and a.get("enter"):
        level, why = _db.RISK_HIGH, "输入并发送"
    # v4.0.54: typing a query into a search / address bar and pressing return is a search, not sending a message
    if tool in ("ui_type", "mac_type") and a.get("enter") and not _db._PIN_RE.match(txt) \
            and not _db.HIGH_RISK_RE.search(txt) and _search_box(tree, a.get("index")):
        return ""
    if tool in ("ui_tap", "mac_press", "mac_click"):
        lab = _db._tree_label(tree, a.get("index"), a.get("x"), a.get("y"))
        if lab and _db.SEND_RE.search(lab):
            level, why = _db.RISK_HIGH, f"点「{lab[:30]}」"
    if level < _db.RISK_HIGH:
        return ""
    if device == "iphone" and _db.iphone_auto_mode(store) == "all":
        return ""
    return why


def entry_field(tree: str):
    """v4.0.62: the index of the input to type into when screen_type gave none: the only search field, else the only
    text field on screen; None when there is none or several."""
    try:
        from agent_runtime.canvas import parse_tree
    except ImportError:
        return None
    nodes = parse_tree(tree)
    for role in ("searchField", "textField"):
        hits = [n["index"] for n in nodes if n["role"] == role]
        if len(hits) == 1:
            return hits[0]
    return None


_UNDO_DISABLED_RE = re.compile(r'^\[\d+\]\s+button\s+"(?:撤销|Undo)"\s+\([^)]+\)\s*$', re.M | re.I)


def _undo_disabled(tree: str) -> bool:
    """v4.0.69: True when the app exposes an Undo/撤销 button and it is currently disabled (no trailing `tap`)."""
    return bool(tree and _UNDO_DISABLED_RE.search(tree))


@dataclass(frozen=True)
class Receipt:
    state: str
    reason: str = ""

    @classmethod
    def action(cls, tool, raw, res):
        if res.get("cancelled"):
            return cls("cancelled")
        if res.get("uncertain") or res.get("offline"):
            return cls("unverified", "设备未确认结果")
        if not res.get("ok"):
            return cls("refused" if res.get("refused") else "failed")
        r = res.get("result") or {}
        if r.get("ok") is False or r.get("opened") is False or r.get("sent") is False:
            return cls("failed")
        if tool in ("mac_open", "ui_open_app"):
            target = raw.get("bundle_id") or r.get("bundle_id")
            if target == "app.byname":
                target = r.get("bundle_id")
            if target and r.get("foreground") != target:
                return cls("unverified", "前台与目标不符")
            if r.get("opened") and (target or (raw.get("app") and raw.get("app") == r.get("foreground_name"))):
                return cls("verified", "前台匹配")
        if r.get("changed") is False and not r.get("sent"):
            return cls("failed", "界面没有变化")
        if r.get("quick") or r.get("changed") or r.get("sent") or tool.endswith("_tree"):
            return cls("dispatched")
        return cls("unverified", "缺少操作回执")


@dataclass
class Approval:
    key: str
    expires: float
    allowed: bool = False
    goal: str = ""
    resume: Optional[tuple] = None


def describe(tool: str, res: dict) -> str:
    """What the realtime model hears back from one device action (short; the tree is attached separately).
    v4.0.69: never say 「已完成」 when changed is False — say 「未生效」 directly so the model never lies."""
    if not isinstance(res, dict):
        return str(res)[:300]
    if not res.get("ok"):
        err = str(res.get("error") or "没做成")
        return err[:400]
    r = res.get("result") if isinstance(res.get("result"), dict) else {}
    from . import device_bridge as _db
    r = _db.mac_action_result(tool, r) if tool.startswith("mac_") else _db.ui_action_result(tool, r)
    if isinstance(r, dict) and r.get("ok") is False:
        return str(r.get("error") or "没做成")[:400]
    no_change = r.get("changed") is False
    if no_change:
        if tool == "ui_key" and r.get("pressed") == "back":
            lead = ("未生效（当前界面没有变化，可能已在该 App 首页/一级列表页，无法再返回上一页；"
                    "除非画面左上角真有「返回/<」按钮，严禁盲点 index=0 以免误触搜索或+号菜单；若想回桌面请用 home）")
        elif tool in ("ui_swipe", "mac_scroll"):
            lead = "未生效（滚动后界面没有变化，严禁对用户说「已经滑动 / 已经在往下拉了」，可能已到列表顶/底部或有弹窗浮层遮挡）"
        else:
            lead = "未生效（界面没有变化，不要说已完成，请换个方法）"
    elif tool in ("ui_swipe", "mac_scroll"):
        lead = "已完成滚动（画面已更新，单步滚动无需再补调 screen_drag）"
    else:
        lbl = str(r.get("label") or "").strip()[:24]
        lead = f"已完成设备动作（点中「{lbl}」），目标仍需核对" if (lbl and tool in ("ui_tap", "mac_press", "mac_click")) else "已完成设备动作，目标仍需核对"
    bits = [lead]
    fg = r.get("foreground_name") or r.get("foreground")
    if fg:
        bits.append(f"前台 {fg}")
    if r.get("sent") is True:
        bits.append("已发出")
    for k in ("warning", "note"):
        if r.get(k) and str(r.get(k)) not in "；".join(bits):
            if no_change and "界面没有变化" in str(r.get(k)):
                continue
            bits.append(str(r[k])[:120])
    return "，".join(bits)


# --------------------------------------------------------------------------- the per-call controller
def quick_goal(goal: str, device: str):
    """Only exact, reversible commands. Don't guess when a sentence carries extra constraints."""
    s = goal.strip().rstrip("。！!")
    if device == "iphone" and s in ("回桌面", "返回桌面", "回到主屏幕"):
        return "screen_key", {"key": "home"}
    if s in ("向下滚动", "向上滚动", "往下滚一下", "往上滚一下"):
        return "screen_scroll", {"direction": "down" if "下" in s else "up"}
    apps = set(IPHONE_APPS) if device == "iphone" else {"备忘录", "Safari", "访达", "无边记", "日历", "计算器", "微信"}
    if s.startswith("打开") and s[2:] in apps:
        return "screen_open", {"app": s[2:]}
    if device == "mac" and s in ("在新标签页打开地址栏", "打开新标签页并聚焦地址栏"):
        return "screen_plan", {"steps": [{"key": "cmd+t"}, {"key": "cmd+l"}]}
    return None


class ScreenControl:
    """One call's screen control: which device is being driven, its frame loop, the actions in flight."""

    def __init__(self, store, hub, send_frame: Callable[[str], Awaitable[bool]],
                 send_context: Callable[[str], Awaitable[bool]],
                 video_ok: Callable[[], bool] = lambda: True, diag=None, cfg: Optional[dict] = None,
                 vision_factory: Optional[Callable[[], Any]] = None):
        self.store, self.hub = store, hub
        self.send_frame, self.send_context, self.video_ok = send_frame, send_context, video_ok
        self.diag = diag
        self.cfg = cfg or settings(store)
        self.vision_factory = vision_factory
        self.device = ""          # "iphone" | "mac" while active
        self.device_id = ""
        self.active = False
        self.throttle: Optional[FrameThrottle] = None
        self.loop_task: Optional[asyncio.Task] = None
        self._tree_job: Optional[asyncio.Task] = None
        self.screen_pts: Optional[tuple] = None
        self.fg = ""   # v4.0.66: the front app the last action / tree reported
        self.draw_fail = 0   # v4.0.67: strokes that changed nothing / that did
        self.draw_ok = 0
        self._exec_lock = asyncio.Lock()   # v4.0.68: serialize concurrent tool calls on the same device
        self.actions: set = set()
        self._intent_lock = asyncio.Lock()
        self._reads = {}
        self._latest = {}
        self._revision = 0
        self._running = None
        self._active_exec = None
        self._await_user = False
        self._visible_state = ""
        self._epoch = self._running_epoch = 0
        self.intent = ""
        self.suspended = self.closed = False
        self.notify = self.draft = self.marker = None
        self.active_annotations: list = []
        self.teaching = False
        self.seen_seq = self.seen_tree = self.bundle = self.connection = ""
        self.seen_partial = False
        self.pending_confirm = None
        self.receipt = Receipt("unverified")
        self._last_failed_tap_at = 0.0
        self._last_failed_tap_epoch = -1
        self.halt_until = 0.0
        self.last_tree_hash = ""
        self.last_tree_at = 0.0
        self.tree_inflight = False
        self.hidden_told = False
        self.budget_told = False
        self.video_s_total = 0.0  # video seconds spent across start/stop in this call
        self.last_sig: Optional[bytes] = None   # v4.0.56: change-driven frames
        self.last_frame_at = 0.0
        self.force_frame = True
        self.frame_side = 0        # v4.0.55: frame max side = the screen's point size, once known
        self.size_told = False
        self.user_said: list = []  # v4.0.54: (time, text) of the user's recent words, for the create_aiw_task guard
        self.stats = {"frames": 0, "skipped": 0, "dropped_big": 0, "trees": 0, "actions": 0, "cancels": 0, "refused": 0}

    async def publish(self, state, **data):
        if self.marker and state != "guide":
            device, marker = self.marker
            self.marker = None
            peer = getattr(self.hub, "online", {}).get(device)
            if peer:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(peer["send"]({"type": "guide_clear", "id": marker}), 0.5)
        self._visible_state = state
        if self.notify and not self.suspended and not self.closed:
            await self.notify({"type": "screen_state", "state": state, "teaching": self.teaching,
                               "device": self.device if self.active else "", **data})

    async def progress(self, text: str) -> None:
        """Show non-final silent step progress on the call caption bar during multi-step screen_do runs."""
        if self.notify and not self.suspended and not self.closed and self.active and text:
            with contextlib.suppress(Exception):
                await self.notify({"type": "transcript", "role": "assistant", "text": text,
                                   "final": False, "speak": False})

    async def client_event(self, msg):
        action = msg.get("action")
        if action == "stop":
            await self.run_tool("screen_control", {"action": "stop"})
        elif action == "teaching":
            self.teaching = msg.get("enabled") is True
            if self._running or self.pending_confirm or self.draft:
                await self.cancel("切换教学模式", quiet=True, pause=False)
            await self.publish("ready")
            await self.send_context("［教学模式开启，只用 screen_guide 标注，禁止操作］" if self.teaching else "［教学模式已关闭］")
        elif action == "dismiss":
            self.draft = None
            await self.publish("ready")
        elif action == "fill":
            draft = self.draft
            if not draft or not msg.get("token") == draft.token:
                return
            self.draft = None
            if self.teaching or self._stopped() or time.monotonic() >= draft.expires:
                await self.publish("expired")
                return
            await self.run_tool("screen_type", {"device": draft.device, "text": draft.text, "enter": False,
                                                         "index": draft.index, "seq": draft.seq, "_draft": draft})
            if not self._stopped():
                ok = self.receipt.state in ("dispatched", "verified") and not self.pending_confirm
                await self.publish("filled" if ok else "expired")
                await self.send_context("［跨端输入已执行，未回车，请核对输入框］" if ok else "［跨端填入未确认，请勿重复提交］")

    def _invalidate(self):
        self._revision += 1
        self._latest.clear()
        for task in self._reads.values():
            task.cancel()
        self._reads.clear()

    async def capture(self, kind, *, reuse=False, high_res=False):
        """Share in-flight reads and short-lived observations, without crossing an action boundary."""
        if self._disconnected():
            return {"ok": False, "offline": True}
        cache_key = "screenshot_hi" if (kind == "screenshot" and high_res) else kind
        ttl = 0.30 if kind == "screenshot" else 0.65
        if reuse and cache_key in self._latest:
            at, res = self._latest[cache_key]
            if time.monotonic() - at < ttl:
                self.stats["reused"] = self.stats.get("reused", 0) + 1
                return res
        rev, did = self._revision, self.device_id
        tool = ("mac_" if self.device == "mac" else "ui_") + kind
        if kind == "screenshot":
            if high_res:
                args = {"max_side": 2200 if self.device == "mac" else 1280, "quality": 0.85}
            else:
                args = {"max_side": self.frame_side or (1440 if self.device == "mac" else 844),
                        "quality": 0.65 if reuse else 0.5}
        else:
            args = {"max_nodes": 150}

        async def read():
            at = time.monotonic()
            try:
                result = await self.hub.capture(tool, args, did, ttl=6.0)
                if rev == self._revision and did == self.device_id:
                    self.stats[kind + "_ms"] = round(1000 * (time.monotonic() - at))
                    if result.get("ok"):
                        self._latest[cache_key] = (at, result)
                    else:
                        self._latest.pop(cache_key, None)
                return result
            finally:
                if self._reads.get(cache_key) is asyncio.current_task():
                    del self._reads[cache_key]

        if cache_key not in self._reads:
            self._reads[cache_key] = asyncio.create_task(read())
        else:
            self.stats["shared"] = self.stats.get("shared", 0) + 1
        try:
            result = await asyncio.shield(self._reads[cache_key])
        except asyncio.CancelledError:
            if self._revision == rev:
                raise
            return {"ok": False, "stale": True}
        if rev != self._revision or did != self.device_id or self._disconnected():
            return {"ok": False, "stale": True}
        return result

    # -- devices
    def available(self) -> dict:
        from . import phone_target as _pt
        out = {}
        with contextlib.suppress(Exception):
            p = _pt.pick_phone(self.store, self.hub)
            if p:
                out["iphone"] = _pt.device_of(p)
        with contextlib.suppress(Exception):
            m = _pt.pick_mac(self.store, self.hub)
            if m:
                out["mac"] = _pt.device_of(m)
        return out

    def _ev(self, text: str, warn: bool = False):
        if self.diag is not None:
            with contextlib.suppress(Exception):
                self.diag.ev("screen: " + text, warn=warn)
        else:
            (log.warning if warn else log.info)("screen: %s", text)

    # -- lifecycle
    async def start(self, device: str = "") -> str:
        if self.suspended or self.closed:
            return "控屏已暂停"
        avail = self.available()
        if not avail:
            return "没有可控制的设备：iPhone 需要巨魔版 aiw 打开「控制 iPhone 界面」，Mac 需要打开 aiw 菜单栏 App"
        device = (device or "").strip().lower()
        if device in ("phone", "手机", "ios"):
            device = "iphone"
        if device in ("macbook", "电脑", "macos"):
            device = "mac"
        if not device:
            device = self.device or ("iphone" if "iphone" in avail else "mac")
        if device not in avail:
            return f"{'iPhone' if device == 'iphone' else 'Mac'} 现在不可用（没连接或没打开控制）"
        online = getattr(self.hub, "online", None)
        if isinstance(online, dict) and avail[device] not in online:
            return "目标设备离线，请重新连接"
        connection = online[avail[device]].get("connection", "") if isinstance(online, dict) else ""
        if self.active and self.device == device and self.device_id == avail[device] and self.connection == connection:
            return f"已经在控制{'iPhone' if device == 'iphone' else ' Mac'}了"
        prev_device = self.device if self.active else ""
        await self.stop(quiet=True)
        if self._stopped():
            return "控屏已暂停"
        self.screen_pts = self.last_sig = None
        self.frame_side = self.last_frame_at = 0
        self.size_told = self.hidden_told = False
        self.force_frame = True
        self.fg = self.bundle = self.seen_seq = self.seen_tree = ""
        self.pending_confirm = None
        self.active_annotations = []
        self._last_failed_tap_at = 0.0
        self._last_failed_tap_epoch = -1
        self.connection = connection
        self.device, self.device_id, self.active = device, avail[device], True
        fps = self.cfg["mac_fps"] if device == "mac" else self.cfg["fps"]
        self.throttle = FrameThrottle(fps, max(0.0, self.cfg["max_video_s"] - self.video_s_total))
        self.last_tree_hash, self.last_tree_at = "", 0.0
        self.loop_task = asyncio.create_task(self._loop())
        self._ev(f"start {device} {self.device_id} fps={fps} budget={self.throttle.max_video_s:.0f}s")
        await self.publish("ready")
        await self._tree_context(force=True)
        name = "iPhone" if device == "iphone" else "Mac"
        mode = "画面和控件列表" if self.video_ok() and not self.throttle.exhausted() else "控件列表（不发画面）"
        front_note = f"（当前前台：{self.fg}）" if self.fg else ""
        switch_note = ""
        if prev_device and prev_device != device:
            prev_name = "iPhone" if prev_device == "iphone" else "Mac"
            switch_note = f"（已从 {prev_name} 切换到 {name}：同一时刻只能控制一台设备，{prev_name} 已断开）"
        return (f"开始控制 {name}{front_note}{switch_note}：接下来你会持续收到它的{mode}。"
                "要操作其他 App 时请先 screen_open 或 screen_do，不要猜测它已在前台。")

    async def stop(self, quiet: bool = False) -> str:
        was = self.active
        prev_dev, prev_id = self.device, self.device_id
        self.active = False
        self._active_exec = None
        if self.active_annotations:
            self.active_annotations = []
            peer = getattr(self.hub, "online", {}).get(prev_id)
            if prev_dev == "mac" and peer:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(peer["send"]({"type": "annotate_clear"}), 0.5)
        self._invalidate()
        t, self.loop_task = self.loop_task, None
        if t is not None and not t.done():
            t.cancel()
            with contextlib.suppress(BaseException):
                await t
        tj, self._tree_job = getattr(self, "_tree_job", None), None   # v4.0.64: the tree read running beside frames
        if tj is not None and not tj.done():
            tj.cancel()
        self.tree_inflight = False
        if was and self.throttle is not None:
            self.video_s_total += self.throttle.used_s
            self.stats["skipped"] += self.throttle.skipped
        if not quiet or self.marker:
            await self.publish("stopped")
        if was and not quiet:
            self._ev(f"stop {self.device}: {self.stats}")
        if was and self.draw_fail and not self.draw_ok:   # v4.0.67: say it straight when nothing got drawn
            msg = f"已停止控制屏幕。注意：这次 {self.draw_fail} 笔都没有画上，画布是空的，要如实告诉用户没画成，别说画好了"
            self.draw_fail = self.draw_ok = 0
            return msg
        self.draw_fail = self.draw_ok = 0
        return "已停止控制屏幕" if was else "现在没有在控制屏幕"

    async def close(self):
        self.closed = True
        await self.cancel("call_end", quiet=True)
        await self.stop(quiet=True)

    @property
    def tree_limit(self) -> int:
        """v4.0.55: a Mac web page has many links; 2500 chars cut the visible ones off."""
        return MAC_TREE_MAX_CHARS if self.device == "mac" else TREE_MAX_CHARS

    @property
    def streaming(self) -> bool:
        return self.active and self.throttle is not None and not self.throttle.exhausted() and self.video_ok()

    # -- v4.0.54: no hand-off to a background task while the user is having the screen operated
    def note_user(self, text: str, final: bool = True) -> None:
        t = str(text or "").strip()
        if t:
            now = time.time()
            if final and not is_stop(t):
                self._await_user = False
            if self.pending_confirm and final:
                if re.fullmatch(r"(?:是|好|好的|可以|对|同意|确定|确认|发送|发吧|发|继续|提交|删除|执行|确认发送|确认删除|确认提交|确认执行|yes|ok)(?:吧|了)?[。！!.,， ]*", t, re.I):
                    self.pending_confirm.allowed = True
                else:
                    self.pending_confirm = None
            self.user_said = [(w, x) for w, x in self.user_said if now - w < 60][-8:] + [(now, t)]
            ex = self._active_exec
            if (final and ex is not None and not ex.finished and self.active and not self._stopped()
                    and (now - getattr(ex, "started_wall", now)) >= 2.2 and _is_followup_supplement(t)):
                status, _ = ex.append_goal(t, source="user")
                if status == "merged":
                    with contextlib.suppress(RuntimeError):
                        asyncio.create_task(self.send_context(
                            f"［系统提醒：screen_do 仍在后台执行中（尚未完成！），已自动将用户补充的「{t[:40]}」并入当前任务。"
                            "在收到 screen_do 最终结果前，严禁对用户说已完成/已插入，保持安静或仅简短应一句「好，一并写上」］"
                        ))

    def _authorize(self, tool, raw, tree, confirmed, explicit=""):
        why = explicit or needs_confirm(self.store, self.device, tool, raw, tree, self.fg)
        if confirmed is True and self.pending_confirm and not why:
            self.pending_confirm = None
            self.receipt = Receipt("failed", "目标已变化")
            return "目标已变化，请重新查看并发起操作"
        if not why:
            if not tool.endswith("_tree"):
                self.pending_confirm = None
            return ""
        action = {k: v for k, v in raw.items() if k != "seq"}
        key = json.dumps([self.device_id, self.bundle, self.fg, self._epoch, self.seen_seq, tree, tool, action],
                         sort_keys=True, ensure_ascii=False)
        now = time.monotonic()
        old = self.pending_confirm
        if confirmed is True and old and old.allowed and old.key == key and now < old.expires:
            self.pending_confirm = None  # consume before the first await, even on timeout
            return ""
        self.pending_confirm = Approval(key, now + 45)
        self.receipt = Receipt("needs_confirmation", why)
        return why

    def handoff_refusal(self) -> str:
        """'' = create_aiw_task may go ahead; else what to tell the model instead (screen control is running and the
        user did not ask for a background hand-off)."""
        if not self.active:
            return ""
        now = time.time()
        recent = " ".join(x for w, x in self.user_said if now - w < 45)
        if HANDOFF_RE.search(recent):
            return ""
        dev = "Mac" if self.device == "mac" else "iPhone"
        return (f"没有交给后台：现在正在控制用户的 {dev}，用户要你在 {dev} 屏幕上亲手做。请用 screen_open / screen_tap / "
                "screen_type / screen_key 一步步直接操作" + ("（浏览器搜索直接 screen_open(url=\"https://www.google.com/search?q=关键词\")）"
                if self.device == "mac" else "") + "。只有用户明确说「交给 aiw / 后台做」才能用 create_aiw_task。")

    # -- barge-in
    async def cancel(self, reason: str = "", quiet: bool = False, *, pause: bool = True) -> int:
        """Stop the running action(s) now and refuse new ones for HALT_S seconds."""
        self.draft = None
        self._active_exec = None
        self._await_user = pause
        self._epoch += 1
        self._invalidate()
        self.pending_confirm = None
        self.halt_until = time.time() + HALT_S if pause else 0.0
        intent, device = self.intent, self.device_id
        job = self._running
        n = int(job is not None and not job.done())
        if n:
            job.cancel()
        if intent and device and n:
            if hasattr(self.hub, "cancel_live"):
                await self.hub.cancel_live(device, intent)
            elif hasattr(self.hub, "cancel_device"):
                await self.hub.cancel_device(device, reason)
        if n:
            self.stats["cancels"] += n
            self._ev(f"cancelled {n} action(s): {reason}")
        if not quiet:
            await self.publish("paused")
        return n

    # -- tools
    def _observe_tree(self, r: dict):
        self.bundle = str(r.get("foreground") or r.get("bundle_id") or self.bundle)
        self.fg = str(r.get("foreground_name") or self.bundle or self.fg)
        self.seen_tree = str(r.get("tree") or r.get("text") or "")
        self.seen_seq = str(r.get("seq") or "")
        self.seen_partial = bool(r.get("partial") or r.get("tree_partial"))

    def _disconnected(self):
        return bool(self.connection and self.hub.online.get(self.device_id, {}).get("connection") != self.connection)

    def _stopped(self):
        return (self.closed or self.suspended or self._await_user or time.time() < self.halt_until
                or (self._running is not None and self._running_epoch != self._epoch))

    async def run_tool(self, name: str, args: Any) -> str:
        """Serialize whole intents. Stop never queues behind a vision call or a plan."""
        a = args if isinstance(args, dict) else {}
        if name == "screen_control" and str(a.get("action") or "").strip().lower() in ("stop", "status"):
            return await self._run_tool(name, a)
        want = a.get("device")
        if (self._running and not self._running.done() and self.active and want in ("mac", "iphone")
                and want != self.device and name in SCREEN_TOOLS and name != "screen_transfer"
                and not self._stopped() and not self.draft):
            await self.cancel("切换设备", quiet=True, pause=False)
        active_exec = self._active_exec
        if (active_exec is not None and not active_exec.finished and self._running is not None
                and not self._running.done() and self.active and not self._stopped()
                and a.get("_draft") is None):
            step_no = max(1, getattr(active_exec, "current_step", 1))
            if name == "screen_do" and not a.get("confirmed"):
                _, msg = active_exec.append_goal(str(a.get("goal") or ""), source="tool")
                return msg
            if name == "screen_open":
                app = str(a.get("app") or "").strip()
                bid = str(a.get("bundle_id") or "").strip()
                url = str(a.get("url") or "").strip()
                t_bid = bid or (IPHONE_APPS.get(app.lower(), IPHONE_APPS.get(app, ""))
                                if self.device == "iphone" and app else "")
                same_app = bool(
                    (t_bid and t_bid == self.bundle)
                    or (app and ((self.fg and app.lower() in self.fg.lower())
                                 or app.lower() in active_exec.full_goal.lower()))
                )
                if same_app and not url:
                    return f"［静默忽略］screen_do 正在目标应用中执行（第 {step_no} 步），已停下重复打开"
                await self.cancel("切换应用", quiet=True, pause=False)
            if name == "screen_annotate" and str(a.get("action") or "").strip().lower() == "clear":
                return await guidance.clear_annotations(self)
            elif name in ("screen_tap", "screen_type", "screen_scroll", "screen_drag",
                          "screen_draw", "screen_key", "screen_plan", "screen_annotate"):
                self.stats["coalesced"] = self.stats.get("coalesced", 0) + 1
                self._ev(f"ignored concurrent {name} while screen_do active (step {step_no})")
                return (f"［静默忽略］视觉执行引擎 screen_do 正在执行当前任务（第 {step_no} 步），"
                        f"已停下并发单步 {name}（严禁在 screen_do 运行期间穿插点击或盲输；"
                        "若用户补充了新要求，请调用 screen_do 并入当前任务）")
        epoch = self._epoch
        async with self._intent_lock:
            if epoch != self._epoch or self._stopped():
                return "用户刚说了停：已停下，先听用户的新要求再操作"
            if self.active and self._disconnected():
                await self.cancel("设备连接变化", quiet=True)
                await self.stop()
                return "设备离线或已重连，旧操作已取消，请用户重新指定目标"
            if self._visible_state in ("paused", "confirm", "expired", "filled") and not self.pending_confirm:
                await self.publish("ready")
                if self._stopped() or epoch != self._epoch:
                    return "已按用户要求停下"
            self.intent = uuid.uuid4().hex
            self._running_epoch = epoch
            started_at = time.monotonic()
            self._running = asyncio.create_task(self._run_tool(name, a))
            try:
                result = await self._running
                if self.pending_confirm and epoch == self._epoch and not self.draft:
                    await self.publish("confirm")
                elif self._visible_state == "confirm" and epoch == self._epoch:
                    await self.publish("ready")
                return result if epoch == self._epoch else "已按用户要求停下"
            except asyncio.CancelledError:
                if epoch == self._epoch:
                    if self.device_id and hasattr(self.hub, "cancel_live"):
                        await self.hub.cancel_live(self.device_id, self.intent)
                    raise
                return "已按用户要求停下"
            finally:
                writers = getattr(self.hub, "live_writers", {})
                if writers.get(self.device_id) == self.intent:
                    writers.pop(self.device_id)
                self.stats["intent_ms"] = round((time.monotonic() - started_at) * 1000)
                self._running = None
                self.intent = ""

    async def _run_tool(self, name: str, args: Any, *, explicit="") -> str:
        a = args if isinstance(args, dict) else {}
        if name == "screen_control":
            act = str(a.get("action") or "").strip().lower()
            if act == "start":
                if self.draft:
                    return "请先确认或取消跨端填入"
                return await self.start(str(a.get("device") or ""))
            if act == "stop":
                await self.cancel("stop", quiet=True)
                return await self.stop()
            if act == "status":
                if not self.active:
                    return "没有在控制屏幕；可用设备：" + ("、".join(self.available()) or "无")
                th = self.throttle
                return (f"正在控制 {self.device}，已发 {th.sent if th else 0} 帧画面"
                        + ("（画面额度已用完，只发控件列表）" if th and th.exhausted() else ""))
            return f"不支持的动作：{act}"
        self.receipt = Receipt("failed")
        if name not in SCREEN_TOOLS:
            return f"没有这个工具：{name}"
        if name == "screen_guide":
            # v4.0.78: a one-off model screen_guide call must NOT lock self.teaching=True permanently;
            # only the user's explicit UI toggle (client_event teaching=True) locks read-only teaching mode.
            self.draft = self.pending_confirm = None
        if self.teaching and name not in ("screen_guide", "screen_annotate", "screen_look"):
            return "只读教学中，不能操作设备。请用 screen_guide 或 screen_annotate 标注，等待用户自己点击"
        if self.draft and time.monotonic() >= self.draft.expires:
            self.draft = None
        if self.draft:
            return "正在等待用户确认或取消跨设备填入"
        if name == "screen_transfer":
            self.pending_confirm = None
            return await guidance.stage(self, a)
        want = str(a.get("device") or "").strip().lower()
        if not self.active or (want and want != self.device):
            if self._stopped():
                return "已按用户要求停下"
            started = await self.start(want)
            if not self.active or (want and self.device != want):
                return started
        if name == "screen_guide":
            await self.publish("ready")
            return await guidance.guide(self, a)
        if name == "screen_annotate":
            return await guidance.annotate(self, a)
        draft = a.get("_draft")
        if draft is not None and (not isinstance(draft, guidance.Draft) or self.device_id != draft.target
                                  or self.connection != draft.connection or self.bundle != draft.foreground or self.seen_seq != draft.seq
                                  or time.monotonic() >= draft.expires):
            return "目标窗口已变化，未填入"
        writers = getattr(self.hub, "live_writers", None)
        if writers is not None and writers.setdefault(self.device_id, self.intent) != self.intent:
            return "目标设备正由另一个通话控制，请稍后重试"
        if self._stopped():
            return "用户刚说了停：已停下，先听用户的新要求再操作"
        if name == "screen_do":   # v4.0.69 Freefall-style dual-brain vision executor
            from . import screen_exec as _se
            goal = str(a.get("goal") or "")
            quick = quick_goal(goal, self.device)
            if quick and quick[0] == "screen_plan" and not re.search(r"Safari|Chrome|Edge|Firefox", self.fg, re.I):
                quick = None
            if self.throttle and self.throttle.exhausted() and not quick:
                return "画面额度已用完，请使用 screen_look 或控件序号继续"
            if quick and not self.pending_confirm:
                self.stats["direct"] = self.stats.get("direct", 0) + 1
                return await self._run_tool(*quick)
            executor = _se.ScreenExecutor(self, self.vision_factory)
            self._active_exec = executor
            try:
                return await asyncio.wait_for(executor.run(
                    goal, device=self.device, max_steps=int(a.get("max_steps") or _se.MAX_STEPS_DEFAULT),
                    confirmed=a.get("confirmed") is True), _se.WALL_BUDGET_MAX_S + 5.0)
            except asyncio.TimeoutError:
                if hasattr(self.hub, "cancel_live"):
                    await self.hub.cancel_live(self.device_id, self.intent)
                self._invalidate()
                return "【未完成】已超时，结果未知，请先核对，勿重复提交"
            finally:
                executor.finished = True
                if self._active_exec is executor:
                    self._active_exec = None
        if name == "screen_plan":   # v4.0.57
            return await self._plan(a)
        if self.screen_pts is None and name in ("screen_tap", "screen_type", "screen_drag", "screen_draw"):
            if (a.get("nx") is not None or a.get("points") is not None or a.get("strokes") is not None
                    or a.get("x") is not None):
                with contextlib.suppress(Exception):
                    shot = await self.capture("screenshot", reuse=True)
                    pts = (shot.get("result") or {}).get("screen")
                    if shot.get("ok") and pts and len(pts) == 2:
                        self.screen_pts = tuple(pts)
                if not self.screen_pts:
                    return "无法确认屏幕尺寸，请重新查看"
        a = self._to_points(name, a)   # v4.0.65: 0-1000 picture positions -> screen points
        if (name == "screen_type" and a.get("index") is None and a.get("x") is None and a.get("_draft") is None
                and self._last_failed_tap_epoch == self._epoch
                and (time.monotonic() - self._last_failed_tap_at) < 2.5):
            # v4.0.78: block a blind screen_type queued right behind a failed screen_tap in the same turn
            self._last_failed_tap_at = 0.0
            self.receipt = Receipt("failed", "前一步点击未生效，已取消盲输")
            return "上一步点击未生效，已取消紧随其后的盲输（避免在错误光标位置输入）。请先确认焦点位置，或直接用 screen_type(nx=..., ny=..., text=...) 一步完成。"
        err, tool, raw = route(self.device, name, a, self.store)
        if err:
            if name == "screen_tap":
                self._last_failed_tap_at, self._last_failed_tap_epoch = time.monotonic(), self._epoch
            return err
        tree = self.seen_tree
        if not tree and not hasattr(self.hub, "live_writers") and self.hub is not None:
            tree = self.hub.last_tree(self.device_id)
        if tool == "mac_draw":   # v4.0.68: multi-stroke batch drawing on Mac via sequential mac_drag
            return await self._draw_mac(raw, tree)
        if tool == "ui_type" and raw.get("index") is None and raw.get("x") is None and tree:   # v4.0.62: type into the field on screen
            fi = entry_field(tree)
            if fi is not None:
                raw = {**raw, "index": fi}
        why = self._authorize(tool, raw, tree, a.get("confirmed"), explicit)
        if why:
            self._ev(f"ask-first {self.device} {tool}")
            return (f"还没做：这一步要先问用户（{why}）。请用一句话复述要做的事问用户是否确认，用户明确同意后再用同样的参数加 "
                        "confirmed=true 调用；不同意就不做。")
        prev_tree_hash = self.last_tree_hash
        had_disabled_undo = _undo_disabled(tree) if tool in ("ui_drag", "mac_drag", "ui_draw") else False
        res, out, t = await self._exec(tool, raw, tree)
        if name == "screen_tap":
            if self.receipt.state in ("dispatched", "verified"):
                self._last_failed_tap_at = 0.0
            else:
                self._last_failed_tap_at, self._last_failed_tap_epoch = time.monotonic(), self._epoch
        if tool in ("ui_drag", "mac_drag", "ui_draw") and isinstance(res, dict) and res.get("ok"):
            # v4.0.67/v4.0.69/v4.0.81: only treat ui_drag/mac_drag as canvas brush drawing when actually in a canvas/drawing app
            rr = res.get("result") if isinstance(res.get("result"), dict) else {}
            is_canvas = (tool == "ui_draw") or bool(_CANVAS_APP_RE.search(f"{self.fg} {self.bundle}"))
            no_commit = is_canvas and had_disabled_undo and _undo_disabled(t)
            if rr.get("changed") is False or no_commit:
                self.receipt = Receipt("failed", "画布没有新增笔迹" if is_canvas else "界面没有变化")
                if is_canvas:
                    self.draw_fail += 1
                    if no_commit and out.startswith("已完成"):
                        out = "未生效（画布只是被拖动平移，没有画上任何笔画，撤销按钮仍未激活）"
                    if self.device == "iphone" and "字重" in (t or tree):
                        out += ("。这一笔没有画上（画布没变）：当前弹出了笔刷「字重」设置框挡住画布，不要再点画笔图标！"
                                "先点一下画布上方空白处关掉设置框，再用 screen_draw / screen_drag 画；没画上的笔画不算，不能说画好了")
                    else:
                        out += ("。这一笔没有画上（画布没变）。" + ("先确认已进入绘图/画笔模式（如点工具栏的绘图/笔图标），"
                                "再用手指画；" if self.device == "iphone" else "先确认已进入绘图工具选中画笔再画；")
                                + "没画上的笔画不算，不能说画好了")
                else:
                    out += "。拖动未生效（界面没有变化，严禁对用户说「已经在往下拉了 / 已经滑动」，请先核对画面是否有菜单浮层遮挡或已到列表顶/底部）"
            elif is_canvas:
                self.draw_ok += 1
        if tool == "ui_tap" and raw.get("index") is None and isinstance(res, dict) and res.get("ok"):
            rr = res.get("result") if isinstance(res.get("result"), dict) else {}
            if rr.get("changed") is False:   # v4.0.62: say what was under the point, look again at the frame just sent
                lab = ""
                with contextlib.suppress(Exception):
                    from . import device_bridge as _db
                    lab = _db._tree_label(tree, None, raw.get("x"), raw.get("y"))
                out += (f"。({raw.get('x')},{raw.get('y')}) 下面是{('「' + lab[:20] + '」') if lab else '没有文字的区域'}，"
                        "可能没点到按钮：对照刚发来的画面重新找目标的位置（或用控件列表的序号），别再点同一处")
        # v4.0.58 / v4.0.78: attach the tree after an action or stale refusal, but deduplicate unchanged trees across
        # repeated in-page actions (tap/swipe/scroll/drag/draw/key/type) so multi-step calls don't burn millions of
        # duplicate text tokens (still attach full tree on open_app / screen_look / stale).
        if isinstance(t, str) and t.strip() and isinstance(res, dict) and (res.get("ok") or res.get("stale")):
            if (res.get("ok") and not tool.endswith("_tree") and tool not in ("ui_open_app", "mac_open")
                    and self.last_tree_hash == prev_tree_hash and prev_tree_hash):
                seq_note = f"，seq={self.seen_seq}" if self.seen_seq else ""
                out += f"\n（控件列表未变{seq_note}）"
            else:
                seq_note = f" seq={self.seen_seq}" if self.seen_seq else ""
                out += "\n【屏幕控件】" + seq_note + "\n" + compact_tree(t, self.tree_limit)
        return out

    async def _draw_mac(self, raw: dict, tree: str) -> str:
        """v4.0.68: execute multi-stroke screen_draw on Mac sequentially; intermediate strokes use quick=True."""
        strokes = raw.get("strokes") or []
        smooth = raw.get("smooth")
        done = 0
        last_res, last_out, last_t = {}, "", ""
        for idx, pts in enumerate(strokes):
            if self._stopped():
                return f"已按用户要求停下（已画 {done}/{len(strokes)} 笔）"
            args: dict = {"points": pts}
            if smooth is not None:
                args["smooth"] = smooth
            if idx + 1 < len(strokes):
                args["quick"] = True
            last_res, last_out, last_t = await self._exec("mac_drag", args, tree)
            if not (isinstance(last_res, dict) and last_res.get("ok")) or self.receipt.state in ("failed", "unverified"):
                return f"画到第 {idx + 1}/{len(strokes)} 笔失败：{last_out}"
            done += 1
        rr = last_res.get("result") if isinstance(last_res, dict) and isinstance(last_res.get("result"), dict) else {}
        if rr.get("changed") is False:
            self.draw_fail += 1
            return (f"已执行 {done} 笔，但这一笔没有画上（画布没变）。无边记先点工具栏的「绘图工具」选一支笔；"
                    "没画上的笔画不算，不能说画好了")
        self.draw_ok += done
        return f"已执行绘图指令，共画了 {done} 笔，请核对画面中实际笔迹"

    def _to_points(self, name: str, a: dict) -> dict:
        """v4.0.65 (12-23 21:19 call): Gemini gives positions on a picture as 0-1000 fractions (it tapped (463,142) and
        (50,925) on a 390x844 iPhone). nx / ny and drag points are taken as 0-1000 and turned into screen points; an x / y
        outside the screen is taken as 0-1000 too. x / y inside the screen stay screen points (read off the tree)."""
        w, h = self.screen_pts or (0, 0)
        if not (w and h):
            return a
        a = dict(a)
        conv = lambda v, size: round(float(v) / 1000.0 * size, 1)   # noqa: E731
        if name in ("screen_tap", "screen_type"):
            if a.get("nx") is not None and a.get("ny") is not None:
                with contextlib.suppress(TypeError, ValueError):
                    a["x"], a["y"] = conv(a.pop("nx"), w), conv(a.pop("ny"), h)
            elif a.get("x") is not None and a.get("y") is not None:
                with contextlib.suppress(TypeError, ValueError):
                    x, y = float(a.get("x")), float(a.get("y"))
                    if (x > w or y > h) and x <= 1000 and y <= 1000:
                        a["x"], a["y"] = conv(x, w), conv(y, h)
                        self._ev(f"{name} ({x:g},{y:g}) outside {w}x{h}: taken as 0-1000 -> ({a['x']},{a['y']})")
        elif name == "screen_drag" and a.get("normalized", True) is not False and isinstance(a.get("points"), list):
            with contextlib.suppress(TypeError, ValueError, IndexError):
                a["points"] = [[conv(p[0], w), conv(p[1], h)] for p in a["points"]]
            a.pop("normalized", None)
        elif name == "screen_draw" and a.get("normalized", True) is not False and isinstance(a.get("strokes"), list):
            with contextlib.suppress(TypeError, ValueError, IndexError):
                a["strokes"] = [[[conv(p[0], w), conv(p[1], h)] for p in st]
                                for st in a["strokes"] if isinstance(st, list)]
            a.pop("normalized", None)
        return a

    async def _exec(self, tool: str, raw: dict, tree: str) -> tuple:
        """Run one device action (serialized per device & cancellable by 「停」), log it on the 通话诊断 timeline."""
        async with self._exec_lock:
            if self._stopped() or (self.teaching and not tool.endswith("_tree")):
                return {"ok": False, "error": "已按用户要求停下", "cancelled": True}, "已按用户要求停下", ""
            t0 = time.time()
            kwargs = {}
            if hasattr(self.hub, "live_writers"):
                kwargs["live"] = {"intent": self.intent, "generation": self._epoch,
                                  "foreground": self.bundle, "screen": self.screen_pts, "connection": self.connection}
            if raw.get("index") is not None:
                if hasattr(self.hub, "live_writers") and (not tree or self.seen_partial):
                    self.receipt = Receipt("failed", "没有可用控件树")
                    return {"ok": False, "stale": True}, "画面控件已过期，请重新读取", ""
                seq = raw.get("seq") or self.seen_seq
                current = getattr(self.hub, "last_seq", lambda d: seq)(self.device_id)
                if current != seq or seq != self.seen_seq:
                    self.receipt = Receipt("failed", "控件序号已过期")
                    latest_t = "" if self.seen_partial else (getattr(self.hub, "last_tree", lambda d: "")(self.device_id) or self.seen_tree)
                    if latest_t and current:
                        self.seen_seq = current
                        self.seen_tree = latest_t
                    return {"ok": False, "stale": True}, "画面已经变了，已附最新控件列表，请按新序号或坐标重新操作", latest_t
                if seq:
                    raw = {**raw, "seq": seq}
            self._invalidate()
            job = asyncio.create_task(self.hub.call(tool, raw, ttl=ACTION_TTL, device_id=self.device_id, **kwargs))
            self.actions.add(job)
            try:
                res = await job
            except asyncio.CancelledError:
                if self._stopped():
                    return {"ok": False, "error": "已按用户要求停下", "cancelled": True}, "已按用户要求停下", ""
                raise
            finally:
                self.actions.discard(job)
                self._invalidate()
            if self._stopped():
                self.receipt = Receipt("cancelled")
                return {"ok": False, "cancelled": True}, "已按用户要求停下", ""
            if not isinstance(res, dict) or (res.get("result") is not None and not isinstance(res["result"], dict)):
                res = {"ok": False, "uncertain": True, "error": "未收到有效设备回执"}
            self.stats["actions"] += 1
            self.stats["device_ms"] = round((time.time() - t0) * 1000)
            if isinstance(res, dict) and res.get("refused"):
                self.stats["refused"] += 1
            ok = isinstance(res, dict) and res.get("ok")   # v4.0.54: each device action on the 通话诊断 timeline
            st = "ok" if ok else ("REFUSED" if isinstance(res, dict) and res.get("refused") else
                                  "error: " + _short((res or {}).get("error") if isinstance(res, dict) else res, 100))
            with contextlib.suppress(Exception):
                _r = res.get("result") if isinstance(res, dict) and isinstance(res.get("result"), dict) else {}
                self.fg = str(_r.get("foreground_name") or _r.get("foreground") or self.fg)
            rr0 = res.get("result") if isinstance(res, dict) and isinstance(res.get("result"), dict) else {}
            how = " ".join(f"{k}={rr0[k]}" for k in ("method", "route", "sender", "changed") if k in rr0)   # v4.0.65: which injection
            self._ev(f"act {self.device} {tool}"
                     + f" → {st}" + (f" [{how}]" if how else "") + f" ({(time.time() - t0) * 1000:.0f}ms)", warn=not ok)
            if self.throttle is not None:
                self.throttle.nudge()
            self.force_frame = True
            self.receipt = Receipt.action(tool, raw, res)
            out = describe(tool, res)
            if self.receipt.state == "unverified":
                out = "结果未核实：" + (res.get("error") or self.receipt.reason) + "，请查看画面，不要自动重试"
            elif self.receipt.state == "failed" and out.startswith("已完成"):
                out = "未生效，请核对目标状态"
            elif self.receipt.state == "verified":
                out = "已完成，" + self.receipt.reason + "，" + self.fg
            r = res.get("result") if isinstance(res, dict) and isinstance(res.get("result"), dict) else {}
            t = r.get("tree") or r.get("text") if isinstance(r, dict) else ""
            if "tree" in r or "text" in r:
                self._observe_tree(r)
                if res.get("ok") and not r.get("tree_partial") and not r.get("partial") and not r.get("quick"):
                    self._latest["tree"] = (time.monotonic(), res)
            elif r.get("foreground") and r["foreground"] != self.bundle:
                self._observe_tree(r)
            if isinstance(t, str) and t.strip() and res.get("ok"):
                self.last_tree_hash = hashlib.sha1(t.encode()).hexdigest()
                self.last_tree_at = time.time()
            return res, out, (t if isinstance(t, str) else "")

    # -- v4.0.57 screen_plan: a whole intent in one call; waits poll the device's tree here, no model turn per step
    async def _look(self) -> str:
        res = await self.capture("tree")
        r = res.get("result") if isinstance(res, dict) and res.get("ok") and isinstance(res.get("result"), dict) else {}
        self._observe_tree(r)
        t = r.get("tree") or r.get("text") or ""
        return t if isinstance(t, str) else ""

    async def _wait(self, c: dict, timeout_ms: Any, before: str) -> tuple[bool, str, float]:
        """Poll until the condition holds: (met, newest tree, seconds waited). {ms} alone is a plain pause."""
        t0 = time.time()
        if c.get("ms") and len(c) == 1:
            end = t0 + c["ms"] / 1000.0
            while time.time() < end:
                if self._stopped():
                    return False, "", time.time() - t0
                await asyncio.sleep(min(0.2, max(0.0, end - time.time())))
            return True, "", time.time() - t0
        tm = timeout_ms if isinstance(timeout_ms, (int, float)) and not isinstance(timeout_ms, bool) else c.get("ms")
        limit = min(PLAN_WAIT_MAX_MS, max(300, int(tm or PLAN_WAIT_DEFAULT_MS))) / 1000.0
        tree = ""
        while True:
            if self._stopped():
                return False, tree, time.time() - t0
            tree = await self._look()
            if tree and not self.seen_partial and cond_met(c, tree, before):
                return True, tree, time.time() - t0
            if time.time() - t0 >= limit:
                return False, tree, time.time() - t0
            await asyncio.sleep(PLAN_POLL_S)

    @staticmethod
    def _cond_text(c: dict) -> str:
        bits = []
        if c.get("text"):
            bits.append(f"出现「{c['text']}」")
        if c.get("gone"):
            bits.append(f"「{c['gone']}」消失")
        if c.get("changed"):
            bits.append("页面变化")
        if c.get("ms") and not bits:
            bits.append(f"{c['ms']}ms")
        return "、".join(bits) or "条件"

    async def _plan(self, a: dict) -> str:
        steps = a.get("steps")
        if not isinstance(steps, list) or not steps:
            return "steps 要给 1-12 个步骤"
        if len(steps) > PLAN_MAX_STEPS:
            return f"一次最多 {PLAN_MAX_STEPS} 步：拆成两次 screen_plan"
        until = None
        if a.get("until") is not None:
            err, until = _cond(a.get("until"))
            if err:
                return "until：" + err
        t_start = time.time()
        tree = self.seen_tree or await self._look()
        start_tree, done, notes = tree, [], []
        pre = tree   # the tree before the last action: {changed} waits compare against it

        def report(head: str) -> str:
            lines = [head] + [f"{i}. {x}" for i, x in enumerate(done, 1)] + notes
            lines.append(f"（共 {(time.time() - t_start):.1f}s）")
            out = "\n".join(lines)
            if tree.strip():
                seq_note = f" seq={self.seen_seq}" if self.seen_seq else ""
                out += "\n【屏幕控件】" + seq_note + "\n" + compact_tree(tree, self.tree_limit)
            return out

        for n, st in enumerate(steps, 1):
            if self._stopped():
                return report(f"已按用户要求停下：做到第 {n - 1} 步")
            if isinstance(st, dict) and "wait" in st:
                err, c = _cond(st.get("wait"))
                if err:
                    return report(f"第 {n} 步没做：{err}")
                ok, t, waited = await self._wait(c, st.get("timeout_ms"), pre)
                tree = t or tree
                if not ok:
                    if self._stopped():
                        return report(f"已按用户要求停下：做到第 {n - 1} 步")
                    return report(f"第 {n} 步没等到{self._cond_text(c)}（等了 {waited:.1f}s），停在这里，看画面换个办法")
                done.append(f"等到{self._cond_text(c)} ✓ {waited:.1f}s")
                continue
            uses_index = isinstance(st, dict) and any(
                (isinstance(st.get(k), (int, float)) and not isinstance(st.get(k), bool))
                or (isinstance(st.get(k), str) and st.get(k).strip().isdigit()) for k in ("tap", "click", "press", "into", "index"))
            if uses_index and tree != start_tree:
                return report(f"第 {n} 步没做：页面已经变了，序号不再可靠。改写按钮/输入框上的字，或先 screen_look")
            err, name, args, label = plan_step(st, tree)
            if err:
                return report(f"第 {n} 步没做：{err}")
            args = self._to_points(name, args)   # v4.0.65
            err, tool, raw = route(self.device, name, args, self.store)
            if err:
                return report(f"第 {n} 步没做：{err}")
            why = self._authorize(tool, raw, tree, False)
            if why:
                self._ev(f"plan ask-first {self.device} {tool}")
                return report(f"前 {n - 1} 步已做完；第 {n} 步（{label}）要先问用户（{why}）。用一句话问用户，同意后单独用 "
                              f"{name} 带同样参数和 confirmed=true 做这一步，再继续后面的")
            pre = tree
            nxt = steps[n] if n < len(steps) else None
            if self.device == "mac" and tool in ("mac_type", "mac_key", "mac_scroll") and blind_step(nxt):
                raw = {**raw, "quick": True}   # v4.0.64 (OpenSkydive P0-1): the next keyboard step needs no fresh tree
            res, desc, t = await self._exec(tool, raw, tree)
            if t:
                tree = t
            if not (isinstance(res, dict) and res.get("ok")) or self.receipt.state not in ("verified", "dispatched"):
                return report(f"第 {n} 步（{label}）没成功：{desc}")
            if "界面没有变化" in desc and name in ("screen_tap", "screen_open"):
                return report(f"第 {n} 步（{label}）做了但界面没有变化，停在这里，换个办法")
            done.append(f"{label} ✓")
        if until:
            ok, t, waited = await self._wait(until, a.get("timeout_ms"), pre)
            tree = t or tree
            if not ok:
                return report(f"步骤都做了，但没等到{self._cond_text(until)}（等了 {waited:.1f}s）")
            notes.append(f"等到{self._cond_text(until)} ✓ {waited:.1f}s")
        self._ev(f"plan {self.device} {len(steps)} steps ok ({(time.time() - t_start) * 1000:.0f}ms)")
        if until and any(k in until for k in ("text", "gone")):
            self.receipt = Receipt("verified", self._cond_text(until))
            return report(f"已完成全部 {len(steps)} 步，已核对目标控件")
        self.receipt = Receipt("dispatched")
        return report(f"已完成全部 {len(steps)} 步操作，最终目标待核实")

    # -- the frame / tree loop
    async def _loop(self):
        th = self.throttle
        try:
            while self.active and th is not None:
                now = time.time()
                if self.actions:
                    await asyncio.sleep(0.05)
                    continue
                if self.video_ok() and th.ready(now):
                    th.begin(now)
                    sent = False
                    try:
                        sent = await self._frame()
                    except asyncio.CancelledError:
                        raise
                    except Exception as e:  # noqa: BLE001
                        self._ev(f"frame error {type(e).__name__}: {e}", warn=True)
                    finally:
                        th.end(sent)
                    if sent:
                        self.stats["frames"] += 1
                if th.exhausted() and not self.budget_told:
                    self.budget_told = True
                    self._ev("video budget spent: tree only")
                    await self.send_context("［屏幕画面额度已用完，之后只发控件列表］")
                every = TREE_EVERY_S if (self.video_ok() and not th.exhausted()) else TREE_ONLY_EVERY_S
                if time.time() - self.last_tree_at >= every and not self.tree_inflight and not self._running:
                    # v4.0.64 (OpenSkydive P0-3): the tree read runs beside the next frame instead of before it
                    self.tree_inflight = True
                    self._tree_job = asyncio.create_task(self._tree_context())
                await asyncio.sleep(min(0.25, th.interval / 2))
        except asyncio.CancelledError:
            pass

    async def _frame(self) -> bool:
        res = await self.capture("screenshot")
        if not res.get("ok"):
            if res.get("refused") and not self.hidden_told:
                self.hidden_told = True
                await self.send_context("［安全限制：当前画面是银行/支付类 App 或支付界面，画面已隐藏，不能在这里操作］")
            return False
        self.hidden_told = False
        rr = res.get("result") if isinstance(res.get("result"), dict) else {}
        b64 = rr.get("jpeg_b64")
        if not b64:
            return False
        # v4.0.55: frames at the screen's point size, so a spot the model picks on the picture is the x,y screen_tap
        # takes (a 1280-wide frame of a 1449-point Mac screen used to make every coordinate tap land off target)
        scr = rr.get("screen")
        if isinstance(scr, (list, tuple)) and len(scr) == 2 and all(isinstance(v, (int, float)) and v > 0 for v in scr):
            if not self._running or not self.screen_pts:
                self.screen_pts = (float(scr[0]), float(scr[1]))
            want = int(max(400, min(1800, max(scr))))
            self.frame_side = want   # the next frame comes at the point size
            if not self.size_told and (rr.get("width"), rr.get("height")) == (int(scr[0]), int(scr[1])):
                self.size_told = True
                await self.send_context(f"［画面大小 {int(scr[0])}×{int(scr[1])} 点。能用控件序号 index 时优先用 index；"
                                        "照画面点时给 nx、ny（0-1000 比例坐标）］")
        # v4.0.56 (Skydive-style): only a screen that changed is sent; a still screen sends one frame every
        # FRAME_KEEPALIVE_S, and a frame right after an action always goes (the model wants to see the result)
        sig = frame_signature(b64)
        now = time.time()
        if (not self.force_frame and sig is not None and frame_diff(sig, self.last_sig) < FRAME_SAME_DIFF
                and now - self.last_frame_at < FRAME_KEEPALIVE_S):
            self.stats["same"] = self.stats.get("same", 0) + 1
            return False
        b64 = shrink_jpeg(b64)
        if b64 is None:
            self.stats["dropped_big"] += 1
            return False
        ok = bool(await self.send_frame(b64))
        if ok:
            self.last_sig, self.last_frame_at, self.force_frame = sig, now, False
        return ok

    async def _tree_context(self, force: bool = False):
        if not self.active or self.hub is None:
            self.tree_inflight = False
            return
        self.tree_inflight = True
        try:
            res = await self.capture("tree")
            if not force and self._running is not None:
                self.last_tree_at = time.time()
                return
            self.last_tree_at = time.time()
            if not res.get("ok"):
                return
            r = res.get("result") if isinstance(res.get("result"), dict) else {}
            # v4.0.69: populate screen_pts immediately from tree's screen dimensions before the first frame arrives
            scr = r.get("screen")
            if isinstance(scr, (list, tuple)) and len(scr) == 2 and all(isinstance(v, (int, float)) and v > 0 for v in scr):
                self.screen_pts = (float(scr[0]), float(scr[1]))
            previous = self.bundle, self.seen_seq, self.seen_partial
            self._observe_tree(r)
            t = r.get("tree") or r.get("text") or ""
            if not isinstance(t, str) or not t.strip():
                return
            h = hashlib.sha1(t.encode()).hexdigest()
            if h == self.last_tree_hash and not force and previous == (self.bundle, self.seen_seq, self.seen_partial):
                return
            self.last_tree_hash = h
            fg = self.fg
            seq_note = f"，seq={self.seen_seq}" if self.seen_seq else ""
            self.stats["trees"] += 1
            await self.send_context(f"［屏幕控件（{'Mac' if self.device == 'mac' else 'iPhone'}"
                                    + (f"，前台 {fg}" if fg else "") + seq_note + "）］\n" + compact_tree(t, self.tree_limit))
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            self._ev(f"tree error {type(e).__name__}: {e}", warn=True)
        finally:
            self.tree_inflight = False


__all__ = ["ScreenControl", "FrameThrottle", "SCREEN_TOOL_SPECS", "SCREEN_TOOLS", "NOTE", "settings", "is_stop", "route",
           "needs_confirm", "describe", "compact_tree", "shrink_jpeg", "IPHONE_APPS", "find_element", "plan_step", "cond_met"]
