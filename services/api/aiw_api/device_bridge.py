"""v3.9.27: device bridge — the aiw iOS / Android app runs tools on the phone for the agent (calendar, reminders,
contacts, health, location, alarms, Shortcuts), the server never touches the phone's data otherwise.

  WS /ws/device?token=<API token>   (same token the app already uses for /ws/events and every API call)
    app -> {"type":"hello","device_id","platform":"ios|android","name","capabilities":["calendar.read",...],
            "features":{"alarmkit":false,"health_kinds":["steps",...],...}}
    srv -> {"type":"welcome","queued":n}
    srv -> {"type":"call","id","tool":"calendar_list","args":{...},"expires_at":<unix>}
    app -> {"type":"result","id","ok":true,"result":{...}} | {"type":"result","id","ok":false,"error":"..."}
    app -> {"type":"ping"}  srv -> {"type":"pong"}

v3.9.28: pending calls are persisted (kv "device_pending") and reloaded at startup, so a queued call survives an API
restart and still reaches the phone when it connects (its result then lands in kv "device_orphan_results"). The phone
fast path (phone_fast.py) calls with ttl=AIW_DEVICE_FAST_TTL (8 s): wake push, then "手机 App 未连接/不在前台".

A tool call made while no capable device is online waits in a queue for AIW_DEVICE_TTL seconds (default 300) and a
push asks the user to open the app; when the app connects the queue is flushed. Past the TTL the agent gets a
clear "device offline" result. Write tools (create/complete/write/alarm/shortcut) carry needs_confirm, so the agent
loop's normal confirm card goes up first — the same card the phone app shows, so it can be answered there.
Agent tool names use "_" (device_calendar_list) because LLM function names cannot contain ".".

v4.0.7 ui.control「控制 iPhone 界面（巨魔）」: ui_open_app / ui_tree / ui_tap / ui_type / ui_swipe / ui_key /
ui_screenshot, only announced by a TrollStore install of the iOS app (private entitlements; see
docs/ios-ui-control-research.md). Arguments are checked here (validate_ui) before they reach the phone; the switch and
the confirm mode live in kv models (ui_control, ui_control_confirm); the last call in kv ui_control_last.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
import uuid
from typing import Any, Callable, Optional

from fastapi import Depends, WebSocket, WebSocketDisconnect   # module level: annotations are resolved here

log = logging.getLogger("aiw.device")

# tool -> (capability, write?, description, properties, required)
S = {"type": "string"}
TOOLS: dict[str, tuple] = {
    "calendar_list": ("calendar.read", False, "列出手机系统日历（iCloud/Google/Exchange 都在内）里一段时间的日程",
                      {"start": {"type": "string", "description": "开始 ISO 时间"}, "end": {"type": "string", "description": "结束 ISO 时间"},
                       "query": {"type": "string", "description": "按标题过滤，可选"}}, ["start", "end"]),
    "calendar_create": ("calendar.write", True, "在手机系统日历新建日程。会先请用户确认",
                        {"title": S, "start": {"type": "string", "description": "开始 ISO 时间"}, "end": {"type": "string", "description": "结束 ISO 时间"},
                         "location": S, "notes": S, "all_day": {"type": "boolean"},
                         "calendar": {"type": "string", "description": "日历名称，可选，默认系统默认日历"}}, ["title", "start", "end"]),
    "reminders_list": ("reminders.read", False, "列出手机提醒事项（默认未完成的）",
                       {"list": {"type": "string", "description": "列表名，可选"}, "include_completed": {"type": "boolean"}}, []),
    "reminders_create": ("reminders.write", True, "新建一条手机提醒事项。会先请用户确认",
                         {"title": S, "due": {"type": "string", "description": "到期 ISO 时间，可选"}, "notes": S,
                          "list": {"type": "string", "description": "列表名，可选"}, "priority": {"type": "integer", "description": "0-9"}}, ["title"]),
    "reminders_complete": ("reminders.write", True, "把一条提醒事项标为完成。会先请用户确认",
                           {"id": {"type": "string", "description": "reminders_list 返回的 id"}}, ["id"]),
    "reminders_delete": ("reminders.write", True, "删除一条提醒事项。会先请用户确认",
                         {"id": {"type": "string", "description": "reminders_list 返回的 id"}}, ["id"]),
    "calendar_today": ("calendar.read", False, "列出手机系统日历里今天的全部日程（按设备本地时区）", {}, []),
    "phone_call": ("phone.call", True, "用手机拨打电话（iOS 弹出系统拨号确认；Android 直接拨号或打开拨号盘）。会先请用户确认",
                   {"number": {"type": "string", "description": "电话号码，可用 contacts_search 查到"},
                    "name": {"type": "string", "description": "对方名字，仅用于显示，可选"}}, ["number"]),
    "sms_send": ("sms.send", True, "用手机发短信（iOS 打开系统短信编辑界面由用户点发送；Android 有权限时直接发送）。会先请用户确认",
                 {"to": {"type": "string", "description": "收件人号码；多个用逗号分隔"}, "body": {"type": "string", "description": "短信内容"}},
                 ["to", "body"]),
    "contacts_search": ("contacts.read", False, "在手机通讯录里按姓名/电话/邮箱搜索联系人",
                        {"query": S, "limit": {"type": "integer"}}, ["query"]),
    "health_read": ("health.read", False, "读取手机健康数据：steps（步数）、sleep（睡眠）、heart_rate（心率）、workouts（体能训练）、"
                    "active_energy（活动能量千卡）、resting_heart_rate（静息心率）、hrv（心率变异性 ms；较新版本 App 才支持）",
                    {"kind": {"type": "string", "enum": ["steps", "sleep", "heart_rate", "workouts",
                                                         "active_energy", "resting_heart_rate", "hrv"]},
                     "start": {"type": "string", "description": "开始 ISO 时间"}, "end": {"type": "string", "description": "结束 ISO 时间"}},
                    ["kind", "start", "end"]),
    "health_write": ("health.write", True, "写入有限的健康数据：water（饮水 ml）、weight（体重 kg）、mindful（正念分钟）。会先请用户确认",
                     {"kind": {"type": "string", "enum": ["water", "weight", "mindful"]}, "value": {"type": "number"},
                      "at": {"type": "string", "description": "时间 ISO，默认现在"}}, ["kind", "value"]),
    "location_get": ("location.read", False, "获取手机当前位置（经纬度、精度、粗略地址）", {}, []),
    "alarm_set": ("alarm.write", True, "在手机上设闹钟（iOS 26+ AlarmKit；Android 系统闹钟）。会先请用户确认",
                  {"time": {"type": "string", "description": "HH:MM 24 小时制或 ISO 时间"}, "label": S,
                   "repeat": {"type": "array", "items": S, "description": "重复的星期，如 [\"mon\",\"tue\"]，可选"}}, ["time"]),
    "shortcut_run": ("shortcuts.run", True, "运行手机上的一个快捷指令（iOS 快捷指令 App）。会先请用户确认",
                     {"name": {"type": "string", "description": "快捷指令名称"}, "input": {"type": "string", "description": "传给快捷指令的文本，可选"}},
                     ["name"]),
    # v4.0.7 控制 iPhone 界面（巨魔）: the iOS app (TrollStore install, private entitlements) reads the frontmost app's
    # accessibility tree, injects touches / keys through IOHIDEventSystemClient, opens apps by bundle id and grabs the
    # whole screen through CARenderServer. Coordinates are screen points (the tree's frame units), origin top-left.
    "ui_open_app": ("ui.control", True, "在 iPhone 上打开一个 App 并切到前台（按 bundle id，如微信 com.tencent.xin、"
                    "Safari com.apple.mobilesafari、设置 com.apple.Preferences）。打开 App 的首选方法：系统 App 和第三方 App 都直接用它，"
                    "返回真实前台 foreground 和新控件树。会先请用户确认",
                    {"bundle_id": {"type": "string", "description": "App 的 bundle id"},
                     "url": {"type": "string", "description": "v4.0.46 可选：先用这个链接打开（App 的 scheme deep link，"
                             "如 fliggy://、weixin://、imeituan://，或 https 链接），能直达搜索/详情页就省掉点界面；"
                             "打不开或前台不是 bundle_id 时自动改用 bundle id 打开"}}, ["bundle_id"]),
    "ui_tree": ("ui.control", False, "读取 iPhone 当前前台 App 的无障碍控件树（精简文本：序号、角色、label、value、frame、是否可点）。"
                "先用它找元素，再用 ui_tap 的 index 点；树为空或看不懂时用 ui_screenshot 截图兜底",
                {"max_depth": {"type": "integer", "description": "最大层数 1-40，默认 25"},
                 "max_nodes": {"type": "integer", "description": "最多返回多少个节点 10-800，默认 300"}}, []),
    "ui_tap": ("ui.control", True, "在 iPhone 屏幕上点一下：优先给 index（ui_tree / 上一步返回的 tree 里的序号：先做无障碍点击，"
               "界面没变再在元素中心注入触摸）；x、y 是屏幕点坐标（左上角为原点）。long_ms 可做长按。"
               "返回 changed（界面是否变化）、foreground 和新控件树。会先请用户确认",
               {"index": {"type": "integer", "description": "ui_tree 最近一次返回的元素序号"},
                "x": {"type": "number"}, "y": {"type": "number"},
                "long_ms": {"type": "integer", "description": "长按毫秒数，可选（300-5000）"}}, []),
    "ui_type": ("ui.control", True, "在 iPhone 的输入框里输入文字：给 index 直接对该输入框无障碍输入，不给则输入到当前聚焦的输入框"
                "（无障碍输入失败时自动改用粘贴）。会替换输入框里原有的文字；输入框显示的「搜索」等占位文字不是内容。"
                "往搜索框里输入时 text 只写关键词本身（搜微信就写「微信」，不要写「搜索微信」）。会先请用户确认",
                {"text": {"type": "string", "description": "要输入的文字，最长 2000 字"},
                 "index": {"type": "integer", "description": "输入框在 ui_tree 里的序号，可选"},
                 "enter": {"type": "boolean", "description": "输入后发送：自动点「发送」按钮（找不到才按回车），返回 sent 表示输入框是否已清空（已发出），默认否"}}, ["text"]),
    "ui_swipe": ("ui.control", True, "在 iPhone 屏幕上滑动：从 (x1,y1) 到 (x2,y2)，或给 direction（up/down/left/right，从屏幕中间滑）。会先请用户确认",
                 {"x1": {"type": "number"}, "y1": {"type": "number"}, "x2": {"type": "number"}, "y2": {"type": "number"},
                  "direction": {"type": "string", "enum": ["up", "down", "left", "right"]},
                  "duration_ms": {"type": "integer", "description": "滑动用时 50-3000 毫秒，默认 300"}}, []),
    # v4.0.23 画面模式: continuous gestures played on the phone with IOHID down / move / up (dense points, steady timing).
    # The server turns shapes / SVG paths / canvas-relative coordinates into screen-point polylines (agent_runtime.canvas).
    "ui_draw": ("ui.control", True, "在 iPhone 画布上一次画完整幅图（画画/手写/签名/涂鸦），每笔是一次连续的按下-移动-抬起。"
                "坐标 space：canvas（0-1 画布相对坐标，x 按画布宽、y 按画布高，r/rx/ry 按画布短边；canvas=\"auto\" 自动识别画布，"
                "或给 canvas={x,y,w,h} 屏幕点）、screen（屏幕点）、image（截图像素，÷scale）。内容可以混用："
                "strokes（折线列表 [[[x,y],…],…]）、shapes（{type:circle,cx,cy,r} / ellipse(cx,cy,rx,ry,rotation) / "
                "arc(cx,cy,r,start,end 角度,0=右,顺时针) / line(x1,y1,x2,y2) / dot(x,y) / bezier(points 3或4个) / "
                "polyline / polygon(points)）、svg（SVG 路径 d，可带 viewbox=[minx,miny,w,h]，不给 viewbox 时按 0-1 画布坐标）。"
                "一次最多 80 笔。返回 region_change（画的区域像素变化比例，>0 就是画上了）。会先请用户确认",
                {"space": {"type": "string", "enum": ["canvas", "screen", "image"]},
                 "canvas": {"type": "string", "description": "\"auto\"（自动识别画布，默认）或 \"x,y,w,h\"（屏幕点；都 ≤1 时按屏幕比例）"},
                 "strokes": {"type": "array", "items": {"type": "array", "items": {"type": "array", "items": {"type": "number"}}},
                             "description": "折线列表，每笔一串点 [[x,y],…]"},
                 "shapes": {"type": "array", "items": {"type": "object"}, "description": "图形列表（见说明）"},
                 "svg": {"type": "string", "description": "SVG 路径 d，如 M0.3 0.5 C0.3 0.2 0.7 0.2 0.7 0.5"},
                 "viewbox": {"type": "array", "items": {"type": "number"}},
                 "speed": {"type": "number", "description": "笔速 点/秒，默认 500"}}, []),
    "ui_drag": ("ui.control", True, "在 iPhone 上按住-拖动-松开（拖动排序、移动图标/贴纸、裁剪框、地图平移、进度条）：path 给一串点，"
                "或 from/to；hold_ms 先按住多久（拖动排序要长按 400-800），human=true 用先快后慢带轻微抖动的拟人轨迹。"
                "坐标 space 同 device_ui_draw。会先请用户确认",
                {"space": {"type": "string", "enum": ["canvas", "screen", "image"]}, "canvas": {"type": "string", "description": "\"auto\"（自动识别画布）或 \"x,y,w,h\"（屏幕点）"},
                 "path": {"type": "array", "items": {"type": "array", "items": {"type": "number"}}},
                 "from": {"type": "array", "items": {"type": "number"}}, "to": {"type": "array", "items": {"type": "number"}},
                 "duration_ms": {"type": "integer", "description": "移动用时，默认 700"},
                 "hold_ms": {"type": "integer", "description": "按下后先停多久再动，默认 120"},
                 "human": {"type": "boolean"}}, []),
    "ui_pinch": ("ui.control", True, "在 iPhone 上双指捏合/张开/旋转（地图、照片缩放）：center 中心点，scale>1 放大、<1 缩小（或 "
                 "start_distance/end_distance），rotation 旋转角度。坐标 space 同 device_ui_draw。会先请用户确认",
                 {"space": {"type": "string", "enum": ["canvas", "screen", "image"]}, "canvas": {"type": "string", "description": "\"auto\"（自动识别画布）或 \"x,y,w,h\"（屏幕点）"},
                  "center": {"type": "array", "items": {"type": "number"}}, "scale": {"type": "number"},
                  "start_distance": {"type": "number"}, "end_distance": {"type": "number"},
                  "rotation": {"type": "number"}, "duration_ms": {"type": "integer"}}, []),
    "ui_slider": ("ui.control", True, "完成滑块验证码 / 滑动解锁条：auto=true 时自动截图让视觉模型找滑块和缺口；也可以自己给 "
                  "handle=[x,y]（滑块按钮中心）加 gap_x+piece_x（缺口中心、拼图块中心的 x）或 distance / target_x。"
                  "用先快后慢带轻微抖动的拟人轨迹拖动，失败自动重新识别再试一次，最多 2 次。会先请用户确认",
                  {"auto": {"type": "boolean"}, "space": {"type": "string", "enum": ["screen", "image", "canvas"]},
                   "handle": {"type": "array", "items": {"type": "number"}}, "gap_x": {"type": "number"},
                   "piece_x": {"type": "number"}, "distance": {"type": "number"}, "target_x": {"type": "number"},
                   "duration_ms": {"type": "integer", "description": "拖动用时，默认随机 700-1100"}}, []),
    "ui_key": ("ui.control", True, "按 iPhone 的系统键：home（回主屏）、back（左边缘右滑返回）、app_switcher（多任务）、lock（锁屏键）、"
               "volume_up、volume_down、enter、delete。会先请用户确认",
               {"key": {"type": "string", "enum": ["home", "back", "app_switcher", "lock", "volume_up", "volume_down",
                                                   "enter", "delete"]}}, ["key"]),
    "ui_screenshot": ("ui.control", False, "截 iPhone 全屏（包括其他 App），图片附在下一步给你看。慢（要看图），只在用户要求"
                      "截图/看屏幕、或控件树为空/看不懂时用；平时靠 ui_tree 和动作返回的 tree。返回 scale=1 时图片像素就是屏幕点，图上量到的 (x, y) 直接给 ui_tap；scale≠1（旧版 aiw）时先 ÷ scale。"
                      "画面模式核对：region=\"canvas\"（或 {x,y,w,h} 屏幕点）只截那一块的高清特写，grid=true 叠加 0-1 网格（画布坐标）",
                      {"max_side": {"type": "integer", "description": "长边像素上限 400-2000，默认 1280"},
                       "quality": {"type": "number", "description": "JPEG 质量 0.3-0.95，默认 0.7"},
                       "region": {"type": "string", "description": "\"canvas\"（自动识别的画布）或 \"x,y,w,h\"（屏幕点）：只看这一块（高清裁剪）"},
                       "grid": {"type": "boolean", "description": "在裁剪图上叠加 0-1 网格（每 0.1 一条线）"}}, []),
    "ui_cache_scan": ("ui.control", False, "通过巨魔底层辅助程序扫描 iPhone 各 App 与系统的安全缓存大小（只含 Library/Caches、tmp 与崩溃日志，"
                      "绝不碰聊天记录、文档与登录态），返回按体积排序的清单和每个可清理项的 id",
                      {}, []),
    "ui_cache_clean": ("ui.control", True, "通过巨魔底层辅助程序清理 iPhone 缓存（只删白名单内的 Library/Caches、tmp 与系统日志，"
                       "绝不碰 Documents/Preferences）。先调用 ui_cache_scan 查看清单，再传要清理的 ids 或 all=true。会先请用户确认",
                       {"ids": {"type": "array", "items": S, "description": "要清理的项 id 列表，如 [\"app:com.tencent.xin\",\"sys:crash_logs\"]"},
                        "all": {"type": "boolean", "description": "是否清理全部扫描到的安全缓存，默认 false"}}, []),
    # v4.0.12 全面控制电话（巨魔）：陌生电话拦截、黑/白名单、接听/挂断/静音/免提/DTMF、自动接听外放提示音、通话记录
    "phone_status": ("phone.control", False, "查看 iPhone 当前通话状态（是否来电/通话中、对方号码、静音/免提状态）以及陌生电话拦截模式、黑白名单和最近拦截日志",
                     {}, []),
    "phone_control": ("phone.control", True, "在 iPhone 上控制电话：dial（拨号）、answer（接听）、hangup（挂断/拒接）、mute（静音）、unmute（取消静音）、"
                      "speaker（切免提）、earpiece（切听筒）、dtmf（发送按键音如 1/2/# 转人工）、play_greeting（外放自定义语音/录音提示）。会先请用户确认",
                      {"action": {"type": "string", "enum": ["dial", "answer", "hangup", "mute", "unmute", "speaker", "earpiece", "dtmf", "play_greeting"]},
                       "number": {"type": "string", "description": "action=dial 时的电话号码"},
                       "digits": {"type": "string", "description": "action=dtmf 时的按键序列（0-9, *, #, 逗号表示停顿）"},
                       "text": {"type": "string", "description": "action=play_greeting 时要播报的文字（留空则播放用户录好的录音或默认话术）"}}, ["action"]),
    "phone_rules": ("phone.control", True, "查看或修改 iPhone 陌生电话拦截与自动接听规则：get（查看）、set_mode（off 关闭 / blacklist 仅黑名单 / "
                    "block_stranger 拦截所有陌生来电 / auto_answer_play 陌生来电自动接听并免提外放提示音）、add_blacklist / remove_blacklist、"
                    "add_whitelist / remove_whitelist、set_greeting（设置自动接听话术与播完自动挂断）、clear_logs",
                    {"op": {"type": "string", "enum": ["get", "set_mode", "add_blacklist", "remove_blacklist",
                                                       "add_whitelist", "remove_whitelist", "set_greeting", "clear_logs"]},
                     "mode": {"type": "string", "enum": ["off", "blacklist", "block_stranger", "auto_answer_play"]},
                     "number": {"type": "string", "description": "要加入/移除黑名单或白名单的号码或号段前缀（如 400、95、13800138000）"},
                     "greeting_text": {"type": "string", "description": "op=set_greeting 时的语音提示文案"},
                     "auto_hangup_after_play": {"type": "boolean", "description": "外放提示音结束后是否自动挂断，默认 true"}}, ["op"]),
    "phone_history": ("phone.control", False, "通过巨魔底层辅助程序读取 iPhone 最近的系统通话记录（号码、联系人、时间、时长、归属地、已接/未接/呼出）",
                      {"limit": {"type": "integer", "description": "返回条数 1-100，默认 20"},
                       "filter": {"type": "string", "enum": ["all", "missed", "incoming", "outgoing"], "description": "筛选类型，默认 all"}}, []),
    # v4.0.48 「我的 Mac」(aiw 版 Skydive): the aiw menu-bar app on the user's Mac (apps/mac) registers as a device with
    # platform "mac" and capability mac.control. It reads the frontmost window's accessibility tree (AXUIElement),
    # presses elements (AXPress, else a click at their center), posts mouse / keyboard events (CGEvent), opens apps /
    # links (NSWorkspace) and grabs the screen with ScreenCaptureKit. Coordinates are screen points of the main display,
    # origin top-left (the tree's frame units). mac_safety.py + the app itself refuse banking / payment apps.
    "mac_open": ("mac.control", True, "在 Mac 上打开 App 或链接并切到前台：链接优先（url：https 链接或 App 的 scheme deep link），"
                 "其次 bundle_id（如 com.apple.Safari、com.tencent.xinWeChat），其次 app（App 名称，如「备忘录」「Safari」）。"
                 "返回前台 App 和新的控件树。会先请用户确认",
                 {"url": {"type": "string", "description": "可选：要打开的链接（https://… 或 scheme://…），能直达页面时优先用"},
                  "bundle_id": {"type": "string", "description": "可选：App 的 bundle id"},
                  "app": {"type": "string", "description": "可选：App 名称（找不到时会用 Spotlight 搜）"},
                  "background": {"type": "boolean", "description": "可选（v4.0.59）：url 在 Chrome 类浏览器的后台标签页打开，不切前台、"
                                 "不抢焦点（需要 Mac 上开了 Chrome 直连 CDP；不可用时按普通方式打开）。返回页面标题和可点的字（web_items），"
                                 "之后用 mac_click 的 text + app 点这个页面"}}, []),
    "mac_tree": ("mac.control", False, "读取 Mac 当前最前面窗口的无障碍控件树（精简文本：[序号] 角色 标题/值 (x,y,w,h) 是否可按）。"
                 "先用它找元素，再用 mac_press 的 index；树为空或看不懂时用 mac_screenshot",
                 {"max_nodes": {"type": "integer", "description": "最多返回多少个节点 10-600，默认 250"},
                  "max_depth": {"type": "integer", "description": "最大层数 1-60，默认 30"}}, []),
    "mac_press": ("mac.control", True, "按下 Mac 控件树里的一个元素：index 是 mac_tree / 上一步返回的 tree 里的序号；先做 AXPress，"
                  "不支持时在元素中心点击。返回 changed、前台 App 和新控件树。会先请用户确认",
                  {"index": {"type": "integer", "description": "mac_tree 最近一次返回的元素序号"},
                   "pointer": {"type": "string", "enum": ["auto", "real"],
                               "description": "auto（默认）= 后台点击不动用户鼠标，没反应再用真实鼠标；real = 直接用真实鼠标"}}, ["index"]),
    "mac_click": ("mac.control", True, "在 Mac 屏幕坐标点击：x、y 是屏幕点坐标（主屏左上角为原点，截图像素 ÷ scale），"
                  "button 左/右键，count 点击次数（2 = 双击）。或不给 x、y 改给 text（v4.0.59）：按按钮/链接上的字点，"
                  "Chrome 类浏览器开了 CDP 直连时直接点网页元素（不动鼠标，可配合 app 点后台标签页），否则按控件树里的字点。"
                  "结果 method=cdp 表示走了 Chrome 直连。会先请用户确认",
                  {"x": {"type": "number"}, "y": {"type": "number"},
                   "text": {"type": "string", "description": "可选（v4.0.59）：要点的按钮/链接/输入框上的字（不给 x、y 时用）"},
                   "app": {"type": "string", "description": "可选（v4.0.59，配合 text）：在这个浏览器里点（如 Google Chrome），"
                           "它不在前台也行；它的后台标签页（mac_open background 打开的）优先"},
                   "button": {"type": "string", "enum": ["left", "right"]},
                   "count": {"type": "integer", "description": "1-3，默认 1"},
                   "pointer": {"type": "string", "enum": ["auto", "real"],
                               "description": "auto（默认）= 发给该窗口的后台点击，不动用户鼠标，没反应再用真实鼠标；real = 真实鼠标"}},
                  []),
    "mac_type": ("mac.control", True, "在 Mac 上输入文字：给 index 先聚焦该输入框（否则输入到当前焦点），enter=true 输入后按回车。"
                 "会先请用户确认",
                 {"text": {"type": "string", "description": "要输入的文字，最长 4000 字"},
                  "index": {"type": "integer", "description": "输入框在 mac_tree 里的序号，可选"},
                  "enter": {"type": "boolean", "description": "输入后按回车（发送/提交），默认否"},
                  "app": {"type": "string", "description": "可选（v4.0.58）：往一个不在最前面的 App 后台输入（如 Cursor、Slack、Chrome），"
                          "不切换前台、不动鼠标，输进它当前聚焦的输入框；Chrome / Electron 类 App 默认可用（Mac 菜单栏「SkyLight 后台路线」"
                          "选「所有 App」后其他 App 也行）。密码管理器、终端、银行/支付类 App 不接受后台输入。前台 App 不要给 app"}}, ["text"]),
    "mac_key": ("mac.control", True, "在 Mac 上按快捷键或单键：如 cmd+t（新标签页）、cmd+l（地址栏）、cmd+space（Spotlight）、"
                "return、escape、tab、up/down/left/right、cmd+shift+4。会先请用户确认",
                {"keys": {"type": "string", "description": "快捷键，用 + 连接，如 cmd+t"},
                 "hold_ms": {"type": "integer", "description": "按住多久再松开（游戏里按住方向键/空格），0-5000，默认不按住"},
                 "app": {"type": "string", "description": "可选（v4.0.58）：把按键后台发给一个不在最前面的 App（同 mac_type 的 app），"
                         "不能和 hold_ms 一起用"}}, ["keys"]),
    "mac_scroll": ("mac.control", True, "在 Mac 上滚动：direction up/down/left/right，amount 1-20 格（默认 5），"
                   "给 x、y 时滚动那里的窗口：Chrome / Electron 类窗口走 SkyLight 后台滚动，不动用户鼠标（v4.0.58，没反应自动改真实鼠标）；"
                   "不给 x、y 就在鼠标当前位置滚。会先请用户确认",
                   {"direction": {"type": "string", "enum": ["up", "down", "left", "right"]},
                    "amount": {"type": "integer"}, "x": {"type": "number"}, "y": {"type": "number"},
                    "pointer": {"type": "string", "enum": ["auto", "real"],
                                "description": "auto（默认）= 能后台滚就不动鼠标；real = 直接用真实鼠标"}}, ["direction"]),
    "mac_drag": ("mac.control", True, "在 Mac 上按住鼠标拖动（画笔画线、框选、拖动图层/窗口/文件、拖滑块）：points 给 2-40 个关键点"
                 "（屏幕点），smooth=true 时连成平滑曲线（画线），false 时按折线走（框选、拖直线）。duration_ms 拖动时长，"
                 "hold_ms 先按住多久，modifiers 拖动时按住的键（shift/cmd/option/ctrl，如 PS 里 shift 画直线）。会先请用户确认",
                 {"points": {"type": "array", "items": {"type": "array", "items": {"type": "number"}},
                             "description": "关键点 [[x,y],…]，屏幕点坐标"},
                  "smooth": {"type": "boolean", "description": "平滑曲线，默认：多于 2 个点时 true"},
                  "duration_ms": {"type": "integer", "description": "100-8000，默认按长度"},
                  "hold_ms": {"type": "integer", "description": "按下后先停多久，0-1500，默认 80"},
                  "button": {"type": "string", "enum": ["left", "right"]},
                  "modifiers": {"type": "string", "description": "如 shift、cmd+shift，可选"}}, ["points"]),
    "mac_screenshot": ("mac.control", False, "截 Mac 主屏（ScreenCaptureKit，缩放后的 JPEG），图片附在下一步给你看。坐标按图片像素 ÷ scale "
                       "换算成屏幕点。平时靠 mac_tree 和动作返回的 tree",
                       {"max_side": {"type": "integer", "description": "长边像素上限 400-2400，默认 1440"},
                        "quality": {"type": "number", "description": "JPEG 质量 0.3-0.95，默认 0.6"}}, []),
}

UI_TOOLS = tuple(t for t, v in TOOLS.items() if v[0] == "ui.control")
PHONE_TOOLS = tuple(t for t, v in TOOLS.items() if v[0] == "phone.control")
# v4.0.9 界面控制自检: not an agent tool (it puts a test window over aiw); POST /api/ui_control/selftest runs it
SELFTEST_TOOL = "ui_selftest"
NO_CHANGE_NOTE = "界面没有变化，注入可能未生效，不要重复同样操作"
# v4.0.59 Chrome 直连 (CDP, after OpenSkydive v0.1.39, MIT): the Mac clicked the page element itself
OLD_MAC_NOTE = "Mac 上的 aiw 版本太旧，不支持{what}：请把 Mac 版 aiw 更新到 4.0.59 及以上，或改用 index / x、y"
CDP_NO_CHANGE_NOTE = "已通过 Chrome 直连（CDP）点到网页元素，页面暂时没有可见变化（可能只是获得了焦点）；不要重复点同一个，先看新画面"
UI_ACTIONS = ("ui_open_app", "ui_tap", "ui_type", "ui_swipe", "ui_key", "ui_draw", "ui_drag", "ui_pinch", "ui_slider")
# v4.0.23: gesture tools the server converts before they reach the phone (ui_slider is played as ui_drag)
CANVAS_TOOLS = ("ui_draw", "ui_drag", "ui_pinch", "ui_slider")
OLD_APP_NOTE = "手机上的 aiw 版本太旧，不支持连续手势（{tool}）：请更新巨魔版 aiw（4.0.23 及以上）"
UI_KEYS = ("home", "back", "app_switcher", "lock", "volume_up", "volume_down", "enter", "delete")


def _num(v) -> Optional[float]:
    if isinstance(v, bool) or v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f and abs(f) != float("inf") else None


def validate_ui(tool: str, a: dict, tree: str = "") -> tuple[Optional[str], dict]:
    """v4.0.7: check / normalise ui.* arguments before they reach the phone. (error, clean args).
    tree (v4.0.22): the last ui tree of that phone; an ui_type into a search box gets clean_search_query(text)."""
    a = dict(a or {})
    if tool == "ui_open_app":
        b = str(a.get("bundle_id") or "").strip()
        if not b or len(b) > 155 or not re.match(r"^[A-Za-z0-9][A-Za-z0-9.\-]*$", b):
            return "bundle_id 不对（形如 com.tencent.xin）", a
        out = {"bundle_id": b}
        u = str(a.get("url") or "").strip()
        if u:   # v4.0.46: a deep link / https link tried before the bundle id
            if len(u) > 2000 or not re.match(r"^[A-Za-z][A-Za-z0-9+.\-]*:", u) or re.match(r"^(javascript|data|file):", u, re.I):
                return "url 要是 App 的 scheme 链接（如 fliggy://…）或 https 链接", a
            out["url"] = u
        name = str(a.get("app") or "").strip()
        if name and len(name) <= 40:   # v4.0.62: the phone looks the name up when the bundle id does not open
            out["app"] = name
        return None, out
    if tool == "ui_tree":
        d, n = _num(a.get("max_depth")), _num(a.get("max_nodes"))
        out = {"max_depth": int(min(40, max(1, d))) if d is not None else 25,
               "max_nodes": int(min(800, max(10, n))) if n is not None else 300}
        return None, out
    if tool == "ui_tap":
        out: dict = {}
        if a.get("index") is not None:
            i = _num(a.get("index"))
            if i is None or i < 0 or i != int(i):
                return "index 要是 ui_tree 返回的非负整数序号", a
            out["index"] = int(i)
        else:
            x, y = _num(a.get("x")), _num(a.get("y"))
            if x is None or y is None:
                return "ui_tap 要给 index，或者 x 和 y", a
            if not (0 <= x <= 5000 and 0 <= y <= 5000):
                return "x / y 超出屏幕范围", a
            out["x"], out["y"] = x, y
        if a.get("mode") in ("auto", "ax", "touch"):
            out["mode"] = a["mode"]
        if a.get("region_check"):   # v4.0.23 画面模式: the phone compares pixels at full detail too
            out["region_check"] = True
        if a.get("long_ms") is not None:
            ms = _num(a.get("long_ms"))
            if ms is None:
                return "long_ms 要是数字", a
            out["long_ms"] = int(min(5000, max(300, ms)))
        err = _seq_arg(a, out)   # v4.0.58
        return (err, a) if err else (None, out)
    if tool == "ui_type":
        t = a.get("text")
        if not isinstance(t, str) or not t:
            return "text 不能为空", a
        if len(t) > 2000:
            return "text 最长 2000 字", a
        out = {"text": t, "enter": bool(a.get("enter"))}
        if a.get("index") is not None:
            i = _num(a.get("index"))
            if i is None or i < 0 or i != int(i):
                return "index 要是 ui_tree 返回的非负整数序号", a
            out["index"] = int(i)
        elif a.get("x") is not None and a.get("y") is not None:
            x, y = _num(a.get("x")), _num(a.get("y"))
            if x is None or y is None or not (0 <= x <= 5000 and 0 <= y <= 5000):
                return "x / y 超出屏幕范围", a
            out["x"], out["y"] = x, y
        if search_target(tree, out.get("index")):   # v4.0.22: 「搜索微信」 → 「微信」 in a search box
            out["text"] = clean_search_query(t)
        err = _seq_arg(a, out)   # v4.0.58
        return (err, a) if err else (None, out)
    if tool == "ui_swipe":
        dur = _num(a.get("duration_ms"))
        out = {"duration_ms": int(min(3000, max(50, dur))) if dur is not None else 300}
        if a.get("region_check"):   # v4.0.23 画面模式
            out["region_check"] = True
        d = a.get("direction")
        if d:
            if d not in ("up", "down", "left", "right"):
                return "direction 只能是 up/down/left/right", a
            out["direction"] = d
            return None, out
        pts = [_num(a.get(k)) for k in ("x1", "y1", "x2", "y2")]
        if any(p is None for p in pts):
            return "ui_swipe 要给 direction，或者 x1 y1 x2 y2", a
        if not all(0 <= p <= 5000 for p in pts):
            return "坐标超出屏幕范围", a
        out.update(dict(zip(("x1", "y1", "x2", "y2"), pts)))
        return None, out
    if tool == "ui_key":
        k = str(a.get("key") or "").strip().lower()
        if k not in UI_KEYS:
            return f"key 只能是 {' / '.join(UI_KEYS)}", a
        return None, {"key": k}
    if tool == "ui_screenshot":
        m, q = _num(a.get("max_side")), _num(a.get("quality"))
        out = {"max_side": int(min(2000, max(400, m))) if m is not None else 1280,
               "quality": round(min(0.95, max(0.3, q)), 2) if q is not None else 0.7}
        if m is None:   # v4.0.61: aiw 4.0.61+ returns the image in screen points (scale 1); older apps ignore it
            out["space"] = "points"
        return None, out
    if tool == "ui_cache_scan":
        return None, {}
    if tool == "ui_cache_clean":
        clean_all = bool(a.get("all"))
        raw_ids = a.get("ids") or []
        if not isinstance(raw_ids, list):
            return "ids 必须是字符串数组", a
        ids = [str(x).strip() for x in raw_ids if str(x).strip()]
        valid_re = re.compile(r"^(?:app:[A-Za-z0-9._-]{2,140}|sys:(?:crash_logs|mobile_caches|mobile_tmp))$")
        bad = [x for x in ids if not valid_re.match(x)]
        if bad:
            return f"不支持的缓存清理项：{', '.join(bad[:5])}", a
        if not clean_all and not ids:
            return "请指定要清理的 ids（先调用 ui_cache_scan 获取），或设 all=true", a
        out: dict = {"all": clean_all}
        if ids:
            out["ids"] = ids[:60]
        return None, out
    return None, a


# v4.0.48 「我的 Mac」 tools
MAC_TOOLS = tuple(t for t, v in TOOLS.items() if v[0] == "mac.control")
MAC_ACTIONS = ("mac_open", "mac_press", "mac_click", "mac_type", "mac_key", "mac_scroll", "mac_drag")
MAC_MODS = {"cmd": "cmd", "command": "cmd", "⌘": "cmd", "ctrl": "ctrl", "control": "ctrl", "⌃": "ctrl",
            "opt": "opt", "option": "opt", "alt": "opt", "⌥": "opt", "shift": "shift", "⇧": "shift", "fn": "fn"}
MAC_NAMED_KEYS = ("return", "enter", "tab", "space", "escape", "esc", "delete", "backspace", "forwarddelete",
                  "up", "down", "left", "right", "home", "end", "pageup", "pagedown",
                  *(f"f{i}" for i in range(1, 13)))
# keys a model must never send (log out / force quit / power): refused by the server and by the app
MAC_DENIED_COMBOS = ("cmd+opt+escape", "cmd+shift+q", "cmd+opt+shift+q", "ctrl+cmd+q", "cmd+ctrl+q",
                     "ctrl+opt+cmd+eject", "ctrl+cmd+eject")


def normalize_mac_keys(keys: Any) -> tuple[Optional[str], str]:
    """'Cmd + T' -> (None, 'cmd+t'). Modifiers first in a fixed order, one main key (letter, digit, punctuation or a
    named key)."""
    raw = str(keys or "").strip().lower().replace(" ", "")
    if not raw:
        return "keys 不能为空（如 cmd+t）", ""
    parts = [p for p in re.split(r"\+(?=.)", raw) if p != ""]
    mods, main = [], ""
    for p in parts:
        if p in MAC_MODS:
            m = MAC_MODS[p]
            if m not in mods:
                mods.append(m)
        elif not main:
            main = {"enter": "return", "esc": "escape", "backspace": "delete"}.get(p, p)
        else:
            return f"一次只能按一个主键：{keys}", ""
    if not main:
        return f"缺少主键：{keys}（如 cmd+t）", ""
    if not (main in MAC_NAMED_KEYS or (len(main) == 1 and main.isprintable())):
        return f"不认识的键 {main}", ""
    order = ["ctrl", "opt", "shift", "cmd", "fn"]
    combo = "+".join([m for m in order if m in mods] + [main])
    return None, combo



def _mac_bg_app(a: dict) -> tuple[str | None, str]:
    """v4.0.58: mac_type / mac_key `app` = type into that app in the background (SkyLight route on the Mac)."""
    n = str(a.get("app") or "").strip()
    if not n:
        return None, ""
    if len(n) > 80 or re.search(r"[/\\\x00]", n):
        return "app 名称不对", ""
    return None, n

# v4.0.58 画面序号 (frame seq, after the Skydive / SkyPhone analysis): every tree / screenshot reply of a device that
# supports it carries `seq`, a short hash of what an index points at (MacControl.seqOf / UIControl.seqOf). An index
# action (mac_press, mac_type / ui_type with index, ui_tap with index) carries the seq of the tree the model last got for
# that device - DeviceHub fills it in - and the device refuses it when its screen no longer has that seq ("STALE ..."),
# so a press never lands on whatever moved into that index. DeviceHub answers a refusal with the new tree.
SEQ_RE = re.compile(r"^[0-9a-f]{4,16}$")
STALE_MARK = "STALE"
def remap_index(old_tree: str, new_tree: str, index) -> Optional[tuple]:
    """v4.0.62: (new index, label) of the element `index` named in old_tree when exactly one element with the same role
    and text is in new_tree; None otherwise (no text, gone, or ambiguous)."""
    if index is None or not old_tree or not new_tree:
        return None
    try:
        from agent_runtime.canvas import parse_tree
        i = int(index)
    except (ImportError, TypeError, ValueError):
        return None
    old = next((n for n in parse_tree(old_tree) if n["index"] == i), None)
    if not old or not (old["label"] or "").strip():
        return None
    hits = [n for n in parse_tree(new_tree) if n["role"] == old["role"] and n["label"] == old["label"]]
    return (hits[0]["index"], old["label"]) if len(hits) == 1 else None


SEQ_INDEX_TOOLS = ("mac_press", "mac_type", "ui_tap", "ui_type")
STALE_NOTE = "画面已经变了，这一步没有执行（序号对应的元素可能已经换了）。下面是最新的控件树，按新的序号重新选，或改用按钮上的字"


def _seq_arg(a: dict, out: dict) -> Optional[str]:
    """Copy a valid `seq` into out when the call has an index. Error text, or None."""
    v = a.get("seq")
    if v is None or v == "" or "index" not in out:
        return None
    v = str(v).strip().lower()
    if not SEQ_RE.match(v):
        return "seq 要是控件树返回的画面序号（4-16 位十六进制）"
    out["seq"] = v
    return None


def needs_seq(tool: str, args: dict) -> bool:
    return tool in SEQ_INDEX_TOOLS and isinstance(args, dict) and args.get("index") is not None


def validate_mac(tool: str, a: dict, tree: str = "") -> tuple[Optional[str], dict]:
    """v4.0.48: check / normalise mac.* arguments before they reach the Mac. (error, clean args)."""
    a = dict(a or {})
    if tool == "mac_open":
        out: dict = {}
        u = str(a.get("url") or "").strip()
        if u:
            if len(u) > 2000 or not re.match(r"^[A-Za-z][A-Za-z0-9+.\-]*:", u) or re.match(r"^(javascript|data|file):", u, re.I):
                return "url 要是 https 链接或 App 的 scheme 链接", a
            out["url"] = u
        b = str(a.get("bundle_id") or "").strip()
        if b:
            if len(b) > 155 or not re.match(r"^[A-Za-z0-9][A-Za-z0-9.\-_]*$", b):
                return "bundle_id 不对（形如 com.apple.Safari）", a
            out["bundle_id"] = b
        n = str(a.get("app") or a.get("name") or "").strip()
        if n:
            if len(n) > 80 or re.search(r"[/\\\x00]", n):
                return "app 名称不对", a
            out["app"] = n
        if not out:
            return "mac_open 要给 url、bundle_id 或 app 之一", a
        if a.get("background"):   # v4.0.59: a background tab over CDP
            if not re.match(r"^https?://", out.get("url", ""), re.I):
                return "background 只能用于 http/https 链接（在浏览器后台标签页打开）", a
            out["background"] = True
        return None, out
    if tool == "mac_tree":
        d, n = _num(a.get("max_depth")), _num(a.get("max_nodes"))
        return None, {"max_depth": int(min(60, max(1, d))) if d is not None else 30,
                      "max_nodes": int(min(600, max(10, n))) if n is not None else 250}
    if tool == "mac_press":
        i = _num(a.get("index"))
        if i is None or i < 0 or i != int(i):
            return "index 要是 mac_tree 返回的非负整数序号", a
        out = {"index": int(i)}
        if str(a.get("pointer") or "").strip().lower() == "real":   # v4.0.57
            out["pointer"] = "real"
        err = _seq_arg(a, out)   # v4.0.58
        return (err, a) if err else (None, out)
    if tool == "mac_click":
        x, y = _num(a.get("x")), _num(a.get("y"))
        text = a.get("text")
        if (x is None or y is None) and isinstance(text, str) and text.strip():   # v4.0.59: click by the words on it
            t = re.sub(r"\s+", " ", text).strip()
            if len(t) > 120:
                return "text 最长 120 字（按钮/链接上的字）", a
            out = {"text": t}
            btn = str(a.get("button") or "left").strip().lower()
            if btn not in ("left", "right"):
                return "button 只能是 left / right", a
            if btn == "right":
                out["button"] = "right"
            c = _num(a.get("count"))
            if c is not None and int(c) > 1:
                out["count"] = int(min(3, max(1, c)))
            err, app = _mac_bg_app(a)
            if err:
                return err, a
            if app:
                out["app"] = app
            if str(a.get("pointer") or "").strip().lower() == "real":
                out["pointer"] = "real"
            return None, out
        if x is None or y is None:
            return "mac_click 要给 x 和 y（屏幕点），或 text（按钮上的字）", a
        if not (-10000 <= x <= 20000 and -10000 <= y <= 20000):
            return "x / y 超出屏幕范围", a
        btn = str(a.get("button") or "left").strip().lower()
        if btn not in ("left", "right"):
            return "button 只能是 left / right", a
        c = _num(a.get("count"))
        out = {"x": x, "y": y, "button": btn, "count": int(min(3, max(1, c))) if c is not None else 1}
        if str(a.get("pointer") or "").strip().lower() == "real":   # v4.0.57
            out["pointer"] = "real"
        return None, out
    if tool == "mac_type":
        t = a.get("text")
        if not isinstance(t, str) or not t:
            return "text 不能为空", a
        if len(t) > 4000:
            return "text 最长 4000 字", a
        out = {"text": t, "enter": bool(a.get("enter"))}
        if a.get("index") is not None:
            i = _num(a.get("index"))
            if i is None or i < 0 or i != int(i):
                return "index 要是 mac_tree 返回的非负整数序号", a
            out["index"] = int(i)
        elif a.get("x") is not None and a.get("y") is not None:
            x, y = _num(a.get("x")), _num(a.get("y"))
            if x is None or y is None or not (-10000 <= x <= 20000 and -10000 <= y <= 20000):
                return "x / y 超出屏幕范围", a
            out["x"], out["y"] = x, y
        if search_target(tree, out.get("index")):
            out["text"] = clean_search_query(t)
        err, app = _mac_bg_app(a)   # v4.0.58
        if err:
            return err, a
        if app:
            if "index" in out:
                return "后台输入（app）输进那个 App 当前聚焦的输入框，不能同时给 index", a
            out["app"] = app
        err = _seq_arg(a, out)   # v4.0.58
        return (err, a) if err else (None, out)
    if tool == "mac_key":
        err, combo = normalize_mac_keys(a.get("keys") or a.get("key"))
        if err:
            return err, a
        if combo in {normalize_mac_keys(x)[1] for x in MAC_DENIED_COMBOS} - {""}:
            return f"不允许按 {combo}（强制退出/注销/关机类快捷键）", a
        out = {"keys": combo}
        h = _num(a.get("hold_ms"))
        if h is not None and h > 0:   # v4.0.56: press and hold
            out["hold_ms"] = int(min(5000, max(30, h)))
        err, app = _mac_bg_app(a)   # v4.0.58
        if err:
            return err, a
        if app:
            if "hold_ms" in out:
                return "后台按键（app）不能按住，去掉 hold_ms", a
            out["app"] = app
        return None, out
    if tool == "mac_drag":
        return mac_drag_args(a)
    if tool == "mac_scroll":
        d = str(a.get("direction") or "").strip().lower()
        if d not in ("up", "down", "left", "right"):
            return "direction 只能是 up/down/left/right", a
        n = _num(a.get("amount"))
        out = {"direction": d, "amount": int(min(20, max(1, n))) if n is not None else 5}
        x, y = _num(a.get("x")), _num(a.get("y"))
        if x is not None and y is not None:
            out["x"], out["y"] = x, y
            if str(a.get("pointer") or "").strip().lower() == "real":   # v4.0.58: skip the SkyLight background scroll
                out["pointer"] = "real"
        return None, out
    if tool == "mac_screenshot":
        m, q = _num(a.get("max_side")), _num(a.get("quality"))
        return None, {"max_side": int(min(2400, max(400, m))) if m is not None else 1440,
                      "quality": round(min(0.95, max(0.3, q)), 2) if q is not None else 0.6}
    return f"未知的 Mac 工具 {tool}", a


def catmull_rom(pts: list, per_seg: int = 12) -> list:
    """v4.0.56: a smooth curve through key points (centripetal-free uniform Catmull-Rom), like Skydive's ink:
    the model gives a few points, the curve between them is drawn locally."""
    if len(pts) < 3:
        return [list(p) for p in pts]
    P = [pts[0]] + list(pts) + [pts[-1]]
    out = []
    for i in range(1, len(P) - 2):
        p0, p1, p2, p3 = P[i - 1], P[i], P[i + 1], P[i + 2]
        for k in range(per_seg):
            t = k / per_seg
            t2, t3 = t * t, t * t * t
            out.append([0.5 * ((2 * p1[j]) + (-p0[j] + p2[j]) * t + (2 * p0[j] - 5 * p1[j] + 4 * p2[j] - p3[j]) * t2
                               + (-p0[j] + 3 * p1[j] - 3 * p2[j] + p3[j]) * t3) for j in (0, 1)])
    out.append(list(pts[-1]))
    return out


MAC_DRAG_MODS = ("shift", "cmd", "option", "ctrl")


def mac_drag_args(a: dict) -> tuple[Optional[str], dict]:
    """mac_drag: key points -> a dense path (smoothed or straight segments, ~4 pt apart) with per-step times."""
    raw = a.get("points") or a.get("path") or []
    if not raw and a.get("from") is not None and a.get("to") is not None:
        raw = [a.get("from"), a.get("to")]
    pts = []
    for p in raw if isinstance(raw, list) else []:
        if isinstance(p, dict):
            p = [p.get("x"), p.get("y")]
        if isinstance(p, (list, tuple)) and len(p) >= 2:
            x, y = _num(p[0]), _num(p[1])
            if x is not None and y is not None and -10000 <= x <= 20000 and -10000 <= y <= 20000:
                pts.append([float(x), float(y)])
    if len(pts) < 2:
        return "mac_drag 要给 points（至少两个 [x,y] 屏幕点）", a
    if len(pts) > 40:
        return "points 最多 40 个关键点（曲线会在本地平滑）", a
    smooth = a.get("smooth")
    smooth = len(pts) > 2 if smooth is None else bool(smooth)
    from agent_runtime import canvas as _cv
    line = catmull_rom(pts) if smooth else pts
    length = sum(((line[i + 1][0] - line[i][0]) ** 2 + (line[i + 1][1] - line[i][1]) ** 2) ** 0.5 for i in range(len(line) - 1))
    d = _num(a.get("duration_ms"))
    dur = int(min(8000, max(100, d))) if d is not None else int(min(4000, max(250, length * 1.2)))
    path, dts = _cv.even_drag(line, dur)
    if len(path) < 2:
        path, dts = [line[0], line[-1]], [dur]
    btn = str(a.get("button") or "left").strip().lower()
    if btn not in ("left", "right"):
        return "button 只能是 left / right", a
    mods = [m for m in re.split(r"[+,\s]+", str(a.get("modifiers") or "").lower()) if m]
    mods = [{"command": "cmd", "opt": "option", "alt": "option", "control": "ctrl"}.get(m, m) for m in mods]
    if any(m not in MAC_DRAG_MODS for m in mods):
        return "modifiers 只能是 shift / cmd / option / ctrl", a
    h = _num(a.get("hold_ms"))
    out = {"path": path, "dts": dts, "hold_ms": int(min(1500, max(0, h))) if h is not None else 80,
           "button": btn, "points": len(path), "est_ms": sum(dts)}
    if mods:
        out["modifiers"] = "+".join(dict.fromkeys(mods))
    return None, out


def mac_action_result(tool: str, r: dict) -> dict:
    """v4.0.48: what the agent sees of a Mac action's result (mac_open: ok only when something opened)."""
    if not isinstance(r, dict):
        return r
    out = dict(r)
    if tool == "mac_open" and out.get("opened") is False:
        tried = "；".join(str(x) for x in (out.get("tried") or []))
        return {"ok": False, "error": f"没有打开：当前前台是 {out.get('foreground') or '未知'}" + (f"（尝试过：{tried}）" if tried else ""),
                **({"tree": out["tree"]} if out.get("tree") else {})}
    if tool == "mac_type" and out.get("enter") and out.get("changed") is False and out.get("sent") is True:
        out["changed"] = True
    if str(out.get("method") or "").startswith("cdp") and out.get("changed") is False and tool not in ("mac_key", "mac_scroll"):
        # v4.0.59: a CDP press reaches the element itself; no visible change is not "the click did not land"
        out["note"] = CDP_NO_CHANGE_NOTE
        return out
    if tool in MAC_ACTIONS and out.get("changed") is False and tool not in ("mac_key", "mac_scroll"):
        out["warning"] = NO_CHANGE_NOTE
        out.setdefault("note", NO_CHANGE_NOTE)
    return out


def mac_screenshot_result(r: dict) -> dict:
    """The Mac's {jpeg_b64, width, height, scale} -> a tool result whose image the agent loop attaches to the next step."""
    out = {k: v for k, v in r.items() if k != "jpeg_b64"}
    b64 = r.get("jpeg_b64") or ""
    if not b64:
        return {"ok": False, "error": "Mac 没有返回截图", **out}
    out["image_b64"], out["image_mime"] = b64, "image/jpeg"
    w, h, sc = out.get("width"), out.get("height"), out.get("scale") or 1
    out["image_note"] = ("text:The image is the user's Mac screen from device_mac_screenshot (" + f"{w}x{h} px, scale {sc}"
                         + "), NOT the Linux computer. To click something seen here use device_mac_click with "
                         "x = px_x / scale, y = px_y / scale (screen points, origin top-left).")
    out["text"] = f"Mac 截图 {w}x{h}，scale={sc}"
    return out


def mac_settings(store) -> dict:
    """v4.0.48 设置 › 进阶 › Mac 控制: kv models.mac_control (on | off; empty = on, the Mac app's own switch is the
    opt-in); confirmation follows ui_control_confirm (each | task)."""
    m = store.kv_get("models", {}) or {}
    return {"enabled": (m.get("mac_control") or "on") != "off", "confirm": m.get("ui_control_confirm") or "each"}


def _screen_of(screen, tree: str) -> tuple:
    from agent_runtime import canvas as _cv
    return _cv.screen_of(_cv.parse_tree(tree), screen)


def canvas_of(a: dict, tree: str = "", screen: Any = None) -> Optional[dict]:
    """The canvas rect (screen points) an argument set means: canvas={x,y,w,h} | "auto" (from the last tree) | none."""
    from agent_runtime import canvas as _cv
    sc = _screen_of(screen, tree)
    c = a.get("canvas")
    if isinstance(c, (dict, list, tuple)) or (isinstance(c, str) and c not in ("auto", "canvas", "")):
        r = _cv.rect_of(c, sc)
        if r:
            return r
    if c == "auto" or str(a.get("space") or "").lower() == "canvas" or c is True:
        r = _cv.canvas_rect(tree, sc)
        return {k: r[k] for k in ("x", "y", "w", "h")}
    return None


def prepare_canvas(tool: str, a: dict, tree: str = "", screen: Any = None, scale: float = 1.0) -> tuple[Optional[str], str, dict]:
    """v4.0.23: device_ui_draw / drag / pinch / slider args -> (error, phone tool, phone args). The phone only plays
    screen-point polylines; shapes, SVG paths and canvas / image coordinates are resolved here."""
    from agent_runtime import canvas as _cv
    a = dict(a or {})
    sc = _screen_of(screen, tree)
    try:
        cv = canvas_of(a, tree, screen)
        if tool == "ui_draw":
            return None, "ui_draw", _cv.normalize_draw(a, sc, cv, scale)
        if tool == "ui_drag":
            return None, "ui_drag", _cv.normalize_drag(a, sc, cv, scale)
        if tool == "ui_pinch":
            return None, "ui_pinch", _cv.normalize_pinch(a, sc, cv, scale)
        if tool == "ui_slider":
            sp = _cv.Space(str(a.get("space") or "screen").lower(), cv, scale)
            start, end = _cv.slider_target(a, sp)
            import random as _r
            dur = int(_num(a.get("duration_ms")) or _r.randint(700, 1100))
            d = _cv.normalize_drag({"from": list(start), "to": list(end), "human": True, "duration_ms": dur,
                                    "hold_ms": a.get("hold_ms", 90), "release_ms": 120, "jitter": 1.2,
                                    "overshoot": 0.03 if abs(end[0] - start[0]) > 60 else 0.0}, sc, None, 1.0)
            d["distance"] = round(end[0] - start[0], 1)
            return None, "ui_drag", d
    except ValueError as e:
        return str(e), tool, a
    return f"未知的手势工具 {tool}", tool, a


def crop_region(r: dict, region: Any, grid: bool = False, tree: str = "") -> dict:
    """v4.0.23 画面模式 verification: crop the phone's screenshot to a region (screen points) and optionally draw a 0-1
    grid with labels, so the vision model can say what is missing / offset in canvas coordinates."""
    import base64
    import io
    try:
        from PIL import Image, ImageDraw
    except Exception:  # noqa: BLE001
        return r
    b64 = r.get("jpeg_b64") or ""
    if not b64:
        return r
    try:
        img = Image.open(io.BytesIO(base64.b64decode(b64))).convert("RGB")
    except Exception:  # noqa: BLE001
        return r
    sc = float(r.get("scale") or 1.0)
    screen = r.get("screen") or [img.width / sc, img.height / sc]
    rect = canvas_of({"canvas": region if region not in ("canvas", True) else "auto"}, tree, screen) or \
        {"x": 0, "y": 0, "w": float(screen[0]), "h": float(screen[1])}
    x0, y0 = max(0, int(rect["x"] * sc)), max(0, int(rect["y"] * sc))
    x1, y1 = min(img.width, int((rect["x"] + rect["w"]) * sc)), min(img.height, int((rect["y"] + rect["h"]) * sc))
    if x1 - x0 < 8 or y1 - y0 < 8:
        return r
    crop = img.crop((x0, y0, x1, y1))
    if grid:
        dr = ImageDraw.Draw(crop)
        for k in range(1, 10):
            gx, gy = int(crop.width * k / 10), int(crop.height * k / 10)
            col = (255, 0, 0) if k == 5 else (255, 140, 0)
            dr.line([(gx, 0), (gx, crop.height)], fill=col, width=1)
            dr.line([(0, gy), (crop.width, gy)], fill=col, width=1)
            dr.text((gx + 2, 2), f"{k / 10:.1f}", fill=(220, 0, 0))
            dr.text((2, gy + 2), f"{k / 10:.1f}", fill=(220, 0, 0))
    buf = io.BytesIO()
    crop.save(buf, "JPEG", quality=85)
    out = dict(r)
    out["jpeg_b64"] = base64.b64encode(buf.getvalue()).decode()
    out["width"], out["height"] = crop.width, crop.height
    out["region"] = [round(rect["x"], 1), round(rect["y"], 1), round(rect["w"], 1), round(rect["h"], 1)]
    out["grid"] = bool(grid)
    return out


def validate_phone(tool: str, a: dict) -> tuple[Optional[str], dict]:
    """v4.0.12: check / normalise phone.control arguments before they reach the phone."""
    a = dict(a or {})
    if tool == "phone_status":
        return None, {}
    if tool == "phone_history":
        lim = _num(a.get("limit"))
        flt = str(a.get("filter") or "all").strip().lower()
        if flt not in ("all", "missed", "incoming", "outgoing"):
            flt = "all"
        return None, {"limit": int(min(100, max(1, lim))) if lim is not None else 20, "filter": flt}
    if tool == "phone_control":
        act = str(a.get("action") or "").strip().lower()
        allowed = ("dial", "answer", "hangup", "mute", "unmute", "speaker", "earpiece", "dtmf", "play_greeting")
        if act not in allowed:
            return f"action 只能是 {' / '.join(allowed)}", a
        out: dict = {"action": act}
        if act == "dial":
            num = re.sub(r"[\s\-()]+", "", str(a.get("number") or "").strip())
            if not num or not re.match(r"^[+0-9*#,;]{2,32}$", num):
                return "dial 需要有效的电话号码", a
            out["number"] = num
        elif act == "dtmf":
            dig = str(a.get("digits") or "").strip()
            if not dig or not re.match(r"^[0-9*#,;]{1,32}$", dig):
                return "dtmf 的 digits 只能包含 0-9、*、# 和逗号", a
            out["digits"] = dig
        elif act == "play_greeting":
            txt = str(a.get("text") or "").strip()
            if txt:
                out["text"] = txt[:300]
        return None, out
    if tool == "phone_rules":
        op = str(a.get("op") or "get").strip().lower()
        allowed_ops = ("get", "set_mode", "add_blacklist", "remove_blacklist",
                       "add_whitelist", "remove_whitelist", "set_greeting", "clear_logs")
        if op not in allowed_ops:
            return f"op 只能是 {' / '.join(allowed_ops)}", a
        out = {"op": op}
        if op == "set_mode":
            mode = str(a.get("mode") or "").strip().lower()
            if mode not in ("off", "blacklist", "block_stranger", "auto_answer_play"):
                return "mode 只能是 off / blacklist / block_stranger / auto_answer_play", a
            out["mode"] = mode
        elif op in ("add_blacklist", "remove_blacklist", "add_whitelist", "remove_whitelist"):
            num = re.sub(r"[\s\-()]+", "", str(a.get("number") or "").strip())
            if not num or not re.match(r"^[+0-9]{2,32}$", num):
                return "需要有效的号码或号段前缀", a
            out["number"] = num
        elif op == "set_greeting":
            txt = str(a.get("greeting_text") or "").strip()
            if txt:
                out["greeting_text"] = txt[:300]
            if "auto_hangup_after_play" in a:
                out["auto_hangup_after_play"] = bool(a["auto_hangup_after_play"])
        return None, out
    return None, a


def ui_action_result(tool: str, r: dict) -> dict:
    """v4.0.9: what the agent sees of an action's phone result.
    - ui_open_app: ok only when the phone says the target is really in front (opened + foreground == bundle_id);
      otherwise a clear failure with the methods the phone tried and the real foreground app.
    - every action: the phone's verification read (changed / foreground / compact tree) passes through; changed=False
      gets the explicit warning so the model does not repeat the same injection."""
    if not isinstance(r, dict):
        return r
    out = dict(r)
    if tool == "ui_open_app":
        bid, fg = str(out.get("bundle_id") or ""), str(out.get("foreground") or "")
        if out.get("opened") is False or (bid and fg and fg != bid):
            tried = "；".join(str(x) for x in (out.get("tried") or []))
            return {"ok": False, "error": f"没有打开 {bid}：当前前台是 {fg or '未知'}" + (f"（尝试过：{tried}）" if tried else ""),
                    "foreground": fg, **({"tree": out["tree"]} if out.get("tree") else {})}
    if tool == "ui_type" and out.get("enter"):   # v4.0.18: the phone says whether the text really went out
        if out.get("sent") is True:
            out["note"] = f"已发出（{out.get('send_method') or '发送'}，输入框已清空），不用再截图核对"
            if out.get("changed") is False:   # the field emptied: that is a change even if the tree read missed it
                out["changed"] = True
        elif out.get("sent") is False:
            out["warning"] = out.get("send_note") or "回车/发送后输入框仍有文字：如果是发消息，可能没发出，看 tree 找「发送」按钮再点"
    rc = _num(out.get("region_change"))
    if rc is not None and rc > 0 and out.get("changed") is False:   # v4.0.23: pixels in the region moved
        out["changed"] = True
        if out.get("note") == NO_CHANGE_NOTE:
            out.pop("note")
    if tool == "ui_slider":
        out["note"] = {True: "滑块验证已通过", False: "滑块验证没有通过（缺口位置可能不准）",
                       None: "看不出滑块验证是否通过：截图确认"}.get(out.get("passed"), "")
    if tool in UI_ACTIONS and out.get("changed") is False:
        if tool in CANVAS_TOOLS and rc is None:   # an old app / no capture: not evidence of no change
            out.setdefault("note", "没有像素比对结果（region_change），用 device_ui_screenshot(region=\"canvas\", grid=true) 核对")
            return out
        out["warning"] = NO_CHANGE_NOTE
        out.setdefault("note", NO_CHANGE_NOTE)
    return out


def ui_settings(store) -> dict:
    """v4.0.7 设置 › 进阶 › iPhone 界面控制: kv models.ui_control (on | off; empty = on, the phone's own switch is the
    opt-in) and models.ui_control_confirm (each = 每步确认 | task = 本任务内确认一次后免确认; empty = each)."""
    m = store.kv_get("models", {}) or {}
    return {"enabled": (m.get("ui_control") or "on") != "off",
            "confirm": m.get("ui_control_confirm") or "each"}


# v4.0.17 「iPhone 操作直接放行（不弹确认）」: kv models.iphone_auto_approve = off (default) | safe | all.
#   off   每步按原来的确认方式（ui_control_confirm）弹确认卡
#   safe  仅中低风险放行：打开 App、点击、输入、滑动、按键、接听/挂断/静音等直接执行；高风险（拨号/发短信/删提醒/清缓存、
#         点到「支付/付款/转账/删除…」按钮、输入像支付密码的数字）仍弹确认
#   all   全部放行：iPhone 上的一切 device_* 操作都不再确认
# Applies to iPhone-target tasks (machine_id iphone:…) and to tasks a voice call started (sessions.confirm).
IPHONE_AUTO_MODES = ("off", "safe", "all")
RISK_LOW, RISK_MEDIUM, RISK_HIGH = 1, 3, 4
HIGH_RISK_RE = re.compile(
    r"支付|付款|付钱|买单|转账|红包|购买|立即购买|下单|提交订单|确认订单|去结算|结算|充值|提现|还款|借款|贷款|"
    r"删除|清空|卸载|注销|解绑|退出登录|恢复出厂|抹掉|"
    r"\bpay\b|payment|purchase|checkout|transfer|delete|erase|uninstall", re.I)
_PIN_RE = re.compile(r"^\s*\d{4,8}\s*$")
# v4.0.48: a send / submit button (messages, mail, posts): a direct voice-call action asks the user first
SEND_RE = re.compile(r"(?:^|[\s\"“'])(?:发送|发布|发表|提交|Send|Post|Submit)(?:$|[\s\"”'])", re.I)
_TREE_LINE_RE = re.compile(r"^\[(\d+)\]\s*(.*?)(?:\((-?\d+),(-?\d+),(\d+),(\d+)\))?(?:\s+tap)?\s*$")


# v4.0.22 (user, real iPhone: searching 微信 put 「搜索微信」 in the box) — a search box takes the keyword alone.
_SEARCH_PREFIX_RE = re.compile(
    r"^\s*(?:请)?(?:帮我)?(?:搜索一下|搜一下|搜一搜|搜索|search\s+for\b|search\b|搜(?=[\s:：]))[\s:：,，]*", re.I)
_QUOTE_PAIRS = (("「", "」"), ("『", "』"), ("“", "”"), ('"', '"'), ("'", "'"), ("《", "》"))


def clean_search_query(text: str) -> str:
    """The keyword a search box should get: a leading 「搜索」/「搜一下」/「搜：」/「search」 the model (or the user's
    words) carried along is dropped, and quotes around the keyword come off. Text that is only the prefix stays."""
    t = str(text or "")
    m = _SEARCH_PREFIX_RE.match(t)
    rest = t[m.end():] if m else t
    rest = rest.strip()
    for a, b in _QUOTE_PAIRS:
        if len(rest) > len(a) + len(b) and rest.startswith(a) and rest.endswith(b):
            rest = rest[len(a):-len(b)].strip()
            break
    return rest or t


def _is_search_line(line: str) -> bool:
    """A ui_tree line (as _tree_label returns it) of a search box: role searchField, or a text field / element whose
    label or placeholder says 搜索 / Search."""
    s = str(line or "").strip()
    if not s:
        return False
    role = s.split(None, 1)[0]
    if role == "searchField":
        return True
    return role in ("textField", "element") and bool(re.search(r"搜索|search", s, re.I))


def search_target(tree: str, index: Any = None) -> bool:
    """Whether an ui_type goes into a search box: the tree line at index, or (no index: the focused field) the
    tree's only kind of text entry being search boxes."""
    if not tree:
        return False
    if index is not None:
        return _is_search_line(_tree_label(tree, index))
    entries = []
    for ln in str(tree).splitlines():
        mt = _TREE_LINE_RE.match(ln.strip())
        role = (mt.group(2).split() or [""])[0] if mt else ""
        if role in ("searchField", "textField"):
            entries.append(mt.group(2))
    return bool(entries) and all(_is_search_line(e) for e in entries)


_CALL_TASKS: dict[str, float] = {}   # v4.0.17: task id -> when a voice call created it (bounded)


def mark_call_task(task_id: str) -> None:
    if not task_id:
        return
    _CALL_TASKS[str(task_id)] = time.time()
    if len(_CALL_TASKS) > 200:
        for k in sorted(_CALL_TASKS, key=_CALL_TASKS.get)[:len(_CALL_TASKS) - 200]:
            _CALL_TASKS.pop(k, None)


def is_call_task(task_id: Any) -> bool:
    return bool(task_id) and str(task_id) in _CALL_TASKS


def iphone_auto_mode(store) -> str:
    m = (store.kv_get("models", {}) or {}) if store is not None else {}
    v = str(m.get("iphone_auto_approve") or "off").strip().lower()
    return v if v in IPHONE_AUTO_MODES else "off"


def _tree_label(tree: str, index: Any = None, x: Any = None, y: Any = None) -> str:
    """The line of the last tree the phone sent that an ui_tap points at (by index, else the smallest frame holding x,y)."""
    if not tree:
        return ""
    best, area = "", None
    for ln in str(tree).splitlines():
        mt = _TREE_LINE_RE.match(ln.strip())
        if not mt:
            continue
        if index is not None:
            try:
                if int(mt.group(1)) == int(index):
                    return mt.group(2)
            except (TypeError, ValueError):
                return ""
            continue
        if x is None or y is None or mt.group(3) is None:
            continue
        try:
            fx, fy, fw, fh = (int(mt.group(i)) for i in (3, 4, 5, 6))
            px, py = float(x), float(y)
        except (TypeError, ValueError):
            continue
        if fx <= px <= fx + fw and fy <= py <= fy + fh and (area is None or fw * fh < area):
            best, area = mt.group(2), fw * fh
    return best


def device_risk(tool: str, args: Any, tree: str = "") -> tuple:
    """(level, why) of one device tool call: RISK_LOW (reads), RISK_MEDIUM (ordinary iPhone operations), RISK_HIGH."""
    t = tool[len("device_"):] if tool.startswith("device_") else tool
    a = args if isinstance(args, dict) else {}
    spec = TOOLS.get(t)
    if spec is None:
        return RISK_HIGH, "未知设备工具"
    if not spec[1]:
        return RISK_LOW, "只读"
    if t in ("phone_call", "sms_send"):
        return RISK_HIGH, "打电话/发短信"
    if t == "reminders_delete":
        return RISK_HIGH, "删除数据"
    if t == "ui_cache_clean":
        return RISK_HIGH, "删除缓存数据"
    if t == "phone_control":
        if str(a.get("action") or "").lower() == "dial":
            return RISK_HIGH, "拨打电话"
        return RISK_MEDIUM, "通话控制"
    if t == "phone_rules":
        return (RISK_LOW, "只读") if str(a.get("op") or "get").lower() == "get" else (RISK_MEDIUM, "修改拦截规则")
    if t == "ui_type":
        text = str(a.get("text") or "")
        if _PIN_RE.match(text):
            return RISK_HIGH, "输入疑似支付/锁屏密码"
        if HIGH_RISK_RE.search(text) and a.get("enter"):
            return RISK_HIGH, "输入并提交高风险内容"
        return RISK_MEDIUM, "输入文字"
    if t == "ui_tap":
        lab = _tree_label(tree, a.get("index"), a.get("x"), a.get("y"))
        if lab and HIGH_RISK_RE.search(lab):
            return RISK_HIGH, f"点击高风险按钮 {lab[:40]}"
        return RISK_MEDIUM, "点击"
    if t in ("mac_press", "mac_click"):   # v4.0.48
        lab = _tree_label(tree, a.get("index"), a.get("x"), a.get("y"))
        if not lab and t == "mac_click" and a.get("text"):   # v4.0.59: click by its words
            lab = str(a.get("text"))
        if lab and (HIGH_RISK_RE.search(lab) or SEND_RE.search(lab)):
            return RISK_HIGH, f"点击高风险按钮 {lab[:40]}"
        return RISK_MEDIUM, "点击"
    if t == "mac_type":
        text = str(a.get("text") or "")
        if _PIN_RE.match(text):
            return RISK_HIGH, "输入疑似密码"
        if a.get("enter"):
            return RISK_HIGH, "输入并回车提交（可能是发送消息）"
        if a.get("app") and re.search(r"[\r\n]", text):   # v4.0.58: a newline in a background app may send
            return RISK_HIGH, "后台输入含换行（可能发送消息）"
        return RISK_MEDIUM, "输入文字"
    if t == "mac_key" and a.get("app") and str(a.get("keys") or "").endswith(("return", "enter")):   # v4.0.58
        return RISK_HIGH, "后台按回车（可能发送消息）"
    if t == "mac_key" and str(a.get("keys") or "").endswith(("return", "enter")) and "cmd" in str(a.get("keys") or ""):
        return RISK_HIGH, "cmd+回车（常用于发送）"
    return RISK_MEDIUM, "界面操作"


def iphone_auto_approve(store, tool: str, args: Any, tree: str = "") -> tuple:
    """(approve_without_card, why) for a device_* call under the 「iPhone 操作直接放行」 setting."""
    if not str(tool or "").startswith("device_"):
        return False, ""
    mode = iphone_auto_mode(store)
    if mode == "off":
        return False, ""
    level, why = device_risk(tool, args, tree)
    if mode == "all":
        return True, f"全部放行（{why}）"
    if level < RISK_HIGH:
        return True, f"中低风险放行（{why}）"
    return False, f"高风险仍需确认（{why}）"


class DeviceHub:
    def __init__(self, store, notifier=None, ttl: Optional[float] = None):
        self.store, self.notifier = store, notifier
        self.ttl = float(ttl if ttl is not None else os.environ.get("AIW_DEVICE_TTL", "300"))
        self.online: dict[str, dict] = {}       # device_id -> {send, platform, caps, name, features}
        self.pending: dict[str, dict] = {}      # call id -> {tool, args, cap, expires, future, sent_to}
        self.fast_ttl = float(os.environ.get("AIW_DEVICE_FAST_TTL", "8"))
        self.ui_trees: dict[str, str] = {}      # v4.0.17: device_id -> the last control tree it sent (risk of ui_tap)
        self.ui_screens: dict[str, list] = {}   # v4.0.23: device_id -> [w, h] screen points (from a screenshot)
        self.ui_scales: dict[str, float] = {}   # v4.0.23: device_id -> the last screenshot's image px per point
        self.ui_seqs: dict[str, str] = {}       # v4.0.58: device_id -> seq of the last tree kept ("" = device sent none)
        self.live_writers = {}  # physical device -> active voice intent, across calls
        self._reload()

    # ------------------------------------------------------------- persistence (v3.9.28)
    def _reload(self):
        now = time.time()
        try:
            rows = self.store.kv_get("device_pending", []) or []
        except Exception as e:  # noqa: BLE001
            log.info("device pending reload: %s", e)
            rows = []
        for r in rows:
            if isinstance(r, dict) and r.get("id") and r.get("tool") in TOOLS and float(r.get("expires") or 0) > now:
                self.pending[r["id"]] = {"tool": r["tool"], "args": r.get("args") or {}, "cap": TOOLS[r["tool"]][0],
                                         "expires": float(r["expires"]), "future": None, "sent_to": None,
                                         "device_id": r.get("device_id") or "", "reloaded": True}
        self._persist()

    def _persist(self):
        rows = [{"id": cid, "tool": p["tool"], "args": p["args"], "expires": p["expires"], "device_id": p.get("device_id") or ""}
                for cid, p in self.pending.items() if not p.get("fast") and not _done(p)]
        try:
            self.store.kv_set("device_pending", rows)
        except Exception as e:  # noqa: BLE001
            log.info("device pending persist: %s", e)

    def _finish(self, cid: str, res: dict):
        p = self.pending.get(cid)
        if p is None:
            return
        if p["future"] is None:   # reloaded after a restart: nobody waits, keep the result
            keep = (self.store.kv_get("device_orphan_results", []) or [])[-49:]
            self.store.kv_set("device_orphan_results", keep + [{"id": cid, "tool": p["tool"], "args": p["args"],
                                                                 "at": time.time(), **res}])
            p["done"] = True
            self.pending.pop(cid, None)
        elif not p["future"].done():
            p["future"].set_result(res)
        if not p.get("fast"):
            self._persist()

    # ------------------------------------------------------------- registry
    def known(self) -> list[dict]:
        return list(self.store.kv_get("devices", []) or [])

    def devices(self) -> list[dict]:
        out = []
        for d in self.known():
            out.append({**d, "online": d["id"] in self.online})
        return out

    async def register(self, device_id: str, platform: str, caps: list[str], send: Callable, name: str = "",
                       features: Optional[dict] = None) -> int:
        prev = self.online.get(device_id)
        if prev and prev["send"] is not send:
            self._end_live_connection(device_id)
            prev = None
        connection = prev["connection"] if prev else uuid.uuid4().hex
        self.online[device_id] = {"connection": connection, "send": send, "platform": platform,
                                  "caps": list(caps or []), "name": name, "features": features or {}}
        rec = {"id": device_id, "platform": platform, "name": name or platform, "caps": list(caps or []),
               "features": features or {}, "last_seen": time.time()}
        self.store.kv_set("devices", [d for d in self.known() if d["id"] != device_id] + [rec])
        return await self.flush(device_id)

    def unregister(self, device_id: str, send: Optional[Callable] = None):
        cur = self.online.get(device_id)
        if cur and (send is None or cur["send"] is send):
            self.online.pop(device_id, None)
            self._end_live_connection(device_id)
            for p in self.pending.values():
                if p.get("sent_to") == device_id and not p.get("live") and not _done(p):
                    p["sent_to"] = None

    def _end_live_connection(self, device_id: str):
        for cache in (self.ui_seqs, self.ui_trees, self.ui_screens, self.ui_scales):
            cache.pop(device_id, None)
        for cid, p in list(self.pending.items()):
            if p.get("live") and p.get("sent_to") == device_id and not _done(p):
                self._finish(cid, {"ok": False, "error": "设备掉线，执行结果未知，请重新查看", "offline": True})

    def _pick(self, cap: str, device_id: str = "") -> Optional[str]:
        for did, d in self.online.items():
            if (not device_id or did == device_id) and cap in d["caps"]:
                return did
        return None

    async def _send(self, did: str, cid: str, p: dict) -> bool:
        send = self.online.get(did, {}).get("send")
        if send is None:
            return False
        try:
            if p.get("live"):
                p["sent_to"] = did  # a disconnect can arrive before send() returns
            await send({"type": "call", "id": cid, "tool": p["tool"], "args": p["args"],
                        "expires_at": p["expires"], **({"live": p["live"]} if p.get("live") else {})})
            p["sent_to"] = did
            return True
        except Exception as e:  # noqa: BLE001
            log.info("device %s send failed: %s", did, e)
            self.unregister(did, send)
            return False

    async def flush(self, device_id: str) -> int:
        self.expire()
        n = 0
        for cid, p in list(self.pending.items()):
            if p.get("live") or p.get("sent_to") or _done(p):
                continue
            if self._pick(p["cap"], p.get("device_id") or "") == device_id and await self._send(device_id, cid, p):
                n += 1
        return n

    def expire(self):
        now = time.time()
        for cid, p in list(self.pending.items()):
            if p["expires"] <= now:
                if not _done(p):
                    self._finish(cid, {"ok": False, "error": "设备不在线，超过等待时间没有执行", "expired": True})
                self.pending.pop(cid, None)
                if not p.get("fast"):
                    self._persist()

    # ------------------------------------------------------------- calls
    async def call(self, tool: str, args: dict, ttl: Optional[float] = None, device_id: str = "", fast: bool = False, *, live: Optional[dict] = None) -> dict:
        """fast (v3.9.28 phone fast path): wait at most AIW_DEVICE_FAST_TTL (wake push first), then
        "手机 App 未连接/不在前台"; a fast call is not persisted and is dropped when it times out."""
        live_args = {"live": live} if live else {}
        if live:
            fast = True
            if not device_id or device_id not in self.online:
                return {"ok": False, "error": "设备离线，请重新连接", "offline": True}
            if live.get("connection") and live["connection"] != self.online[device_id].get("connection"):
                return {"ok": False, "error": "设备已重连，请重新查看", "offline": True}
        if tool not in TOOLS:
            return {"ok": False, "error": f"未知的设备工具 {tool}"}
        cap = TOOLS[tool][0]
        if cap == "ui.control":
            if not ui_settings(self.store)["enabled"]:
                return {"ok": False, "error": "「iPhone 界面控制」已在 设置 › 进阶 里关闭"}
            if tool in CANVAS_TOOLS:   # v4.0.23 画面模式 gestures
                return await self._canvas_call(tool, args or {}, ttl, device_id, fast, live)
            shot = {}
            if tool == "ui_screenshot" and (args or {}).get("region"):   # v4.0.23: a high-res crop (+ grid)
                shot = {"region": args["region"], "grid": bool(args.get("grid"))}
                args = {**args, "max_side": 2000, "quality": max(0.8, float(_num(args.get("quality")) or 0.8))}
            err, args = validate_ui(tool, args or {}, self.last_tree(device_id) if tool == "ui_type" else "")
            if err:
                return {"ok": False, "error": err, "bad_args": True}
            if not live:
                self._fill_seq(tool, args, device_id)
            old_tree = self.last_tree(device_id)
            res = await self._call(tool, args, ttl, device_id, fast, **live_args)
            res = await self._stale(tool, res, device_id, args=args, old_tree=old_tree, ttl=ttl, fast=fast, remap=True, live=live)
            self._ui_last(tool, res)
            self._keep_tree(device_id, res)
            if shot and res.get("ok") and isinstance(res.get("result"), dict):
                res = {**res, "result": crop_region(res["result"], shot["region"], shot["grid"], self.last_tree(device_id))}
            return res
        if cap == "mac.control":   # v4.0.48 「我的 Mac」
            if not mac_settings(self.store)["enabled"]:
                return {"ok": False, "error": "「Mac 控制」已在 设置 › 进阶 里关闭"}
            quick = bool((args or {}).get("quick")) and tool in ("mac_type", "mac_key", "mac_scroll", "mac_drag")
            err, args = validate_mac(tool, args or {}, self.last_tree(device_id) if tool == "mac_type" else "")
            if err:
                return {"ok": False, "error": err, "bad_args": True}
            if quick:   # v4.0.64: a plan step with another keyboard step after it skips the Mac's tree reads
                args = {**args, "quick": True}
            if tool == "mac_click" and "text" in args and self._mac_feature(device_id, "click_text") is False:   # v4.0.59
                return {"ok": False, "error": OLD_MAC_NOTE.format(what="按字点击（mac_click text）"), "bad_args": True}
            if tool == "mac_open" and args.get("background") and self._mac_feature(device_id, "open_background") is False:
                args = {k: v for k, v in args.items() if k != "background"}   # an older app opens it the usual way
            if not live:
                self._fill_seq(tool, args, device_id)
            old_tree = self.last_tree(device_id)
            res = await self._call(tool, args, ttl, device_id, fast, **live_args)
            res = await self._stale(tool, res, device_id, args=args, old_tree=old_tree, ttl=ttl, fast=fast, remap=True, live=live)
            if tool != "mac_screenshot":
                self._ui_last(tool, res)
            self._keep_tree(device_id, res)
            return res
        if cap == "phone.control":
            err, args = validate_phone(tool, args or {})
            if err:
                return {"ok": False, "error": err, "bad_args": True}
            return await self._call(tool, args, ttl, device_id, fast)
        return await self._call(tool, args, ttl, device_id, fast)

    async def _canvas_call(self, tool: str, args: dict, ttl: Optional[float], device_id: str, fast: bool, live=None) -> dict:
        """v4.0.23: draw / drag / pinch / slider -> dense screen-point polylines (prepare_canvas) -> the phone's
        IOHID gesture player. The result carries the region's pixel change (region_change) and, for ui_slider, passed."""
        live_args = {"live": live} if live else {}
        key = device_id or ""
        pre_tree = self.last_tree(device_id)
        err, ptool, pargs = prepare_canvas(tool, args, pre_tree, self.ui_screens.get(key),
                                           self.ui_scales.get(key) or 1.0)
        if err:
            return {"ok": False, "error": err, "bad_args": True}
        res = await self._call(ptool, pargs, ttl, device_id, fast, cap="ui.control", **live_args)
        if not res.get("ok") and "不支持" in str(res.get("error") or ""):
            if ptool == "ui_drag":   # an older phone app: a straight timed swipe is the nearest it can do
                p = pargs["path"]
                res = await self._call("ui_swipe", {"x1": p[0][0], "y1": p[0][1], "x2": p[-1][0], "y2": p[-1][1],
                                                    "duration_ms": int(min(3000, max(50, sum(pargs["dts"]))))},
                                       ttl, device_id, fast, cap="ui.control", **live_args)
                if res.get("ok") and isinstance(res.get("result"), dict):
                    res["result"]["note"] = OLD_APP_NOTE.format(tool=tool) + "；已改用直线滑动代替"
            else:
                res = {**res, "error": OLD_APP_NOTE.format(tool=tool)}
        self._ui_last(tool, res)
        self._keep_tree(device_id, res)
        r = res.get("result") if res.get("ok") and isinstance(res.get("result"), dict) else None
        if r is not None:
            r = dict(r)
            for k in ("canvas", "points", "est_ms", "distance", "region"):
                if pargs.get(k) is not None and k not in r:
                    r[k] = pargs[k]
            if r.get("canvas"):
                r["canvas_rect"] = r["canvas"]
            if tool == "ui_slider":
                from agent_runtime import canvas as _cv
                r["passed"] = _cv.slider_verdict(pre_tree, str(r.get("tree") or ""), r.get("region_change"))
            res = {**res, "result": r}
        return res

    def _keep_tree(self, device_id: str, res: dict):
        r = res.get("result") if isinstance(res, dict) and res.get("ok") else None
        if isinstance(r, dict):
            key = device_id or str(res.get("device") or "")
            scr = r.get("screen")
            if isinstance(scr, (list, tuple)) and len(scr) == 2:
                self.ui_screens[key] = self.ui_screens[""] = list(scr)
                if r.get("jpeg_b64") and _num(r.get("scale")):
                    self.ui_scales[key] = self.ui_scales[""] = float(r["scale"])
            tree = r.get("tree") if isinstance(r.get("tree"), str) else r.get("text") if isinstance(r.get("text"), str) else None
            if tree is not None:
                key = device_id or str(res.get("device") or "")
                self.ui_trees[key] = tree[:20000]
                self.ui_trees[""] = tree[:20000]
                # v4.0.58: the seq of exactly this tree; a tree without one (an older app, a trimmed after-action tree)
                # clears it, so a stale seq is never sent with the next index action
                seq = str(r.get("seq") or "").strip().lower()
                self.ui_seqs[key] = self.ui_seqs[""] = seq if SEQ_RE.match(seq) else ""

    def _mac_feature(self, device_id: str, key: str):
        """v4.0.59: a feature flag of the Mac the call goes to (its hello / status features): True / False, or None when
        no Mac is known yet (the call is queued and the app answers for itself)."""
        macs = [d for d in self.devices() if "mac.control" in (d.get("caps") or [])]
        if device_id:
            macs = [d for d in macs if d.get("id") == device_id] or macs
        online = [d for d in macs if d.get("online")] or macs
        if not online:
            return None
        return bool((online[0].get("features") or {}).get(key))

    def last_tree(self, device_id: str = "") -> str:
        return self.ui_trees.get(device_id or "", "")

    def last_seq(self, device_id: str = "") -> str:
        return self.ui_seqs.get(device_id or "", "") if device_id else self.ui_seqs.get("", "")

    def _fill_seq(self, tool: str, args: dict, device_id: str = "") -> None:
        """v4.0.58: an index action without its own seq gets the seq of the last tree this device sent (the one the model
        was given). No seq known -> nothing is added and the device acts as before."""
        if needs_seq(tool, args) and not args.get("seq"):
            seq = self.last_seq(device_id)
            if seq:
                args["seq"] = seq

    async def _stale(self, tool: str, res: dict, device_id: str = "", args: Optional[dict] = None,
                     old_tree: str = "", ttl: Optional[float] = None, fast: bool = False,
                     remap: bool = True, live: Optional[dict] = None) -> dict:
        """v4.0.58: the device refused an index action because its screen changed ("STALE ..."): nothing ran. Read the
        new tree and hand it back with the refusal, so the next step picks from what is on screen now."""
        if not (isinstance(res, dict) and not res.get("ok") and str(res.get("error") or "").startswith(STALE_MARK)):
            return res
        detail = str(res.get("error") or "")[len(STALE_MARK):].strip()
        out = {"ok": False, "stale": True, "error": STALE_NOTE + (f"（{detail}）" if detail else ""),
               "device": res.get("device") or device_id}
        tt = "mac_tree" if tool.startswith("mac_") else "ui_tree"
        fresh = await self.capture(tt, {}, device_id, ttl=8.0)
        r = fresh.get("result") if isinstance(fresh, dict) and fresh.get("ok") and isinstance(fresh.get("result"), dict) else {}
        tree = r.get("tree") or r.get("text") or ""
        if isinstance(tree, str) and tree:
            out["tree"] = tree
            out["result"] = {k: r[k] for k in ("tree", "text", "seq", "foreground", "foreground_name", "bundle_id",
                                              "window_title") if k in r}
        if r.get("seq"):
            out["seq"] = r["seq"]
        # v4.0.62 / v4.0.78: a screen that keeps moving (a carousel or WeChat badge/keyboard update) changes
        # the seq while the element is still there. When the element the index named (same role + text) is uniquely
        # present in the new tree of the same foreground app (and not a send/high-risk button in live mode),
        # act on it at its new index instead of failing.
        again = remap_index(old_tree, tree if isinstance(tree, str) else "", (args or {}).get("index"))
        live_fg_ok = True
        if live:
            want_fg = str(live.get("foreground") or "")
            got_fg = str(r.get("foreground") or r.get("bundle_id") or "")
            if want_fg and got_fg and want_fg != got_fg:
                live_fg_ok = False
            if (args or {}).get("enter") or (again and (SEND_RE.search(again[1]) or HIGH_RISK_RE.search(again[1]))):
                live_fg_ok = False
        if remap and live_fg_ok and again is not None and r.get("seq"):
            new_args = {**(args or {}), "index": again[0], "seq": r["seq"]}
            call_kw = {"live": live} if live else {}
            res2 = await self._call(tool, new_args, ttl, device_id, fast, **call_kw)
            if isinstance(res2, dict) and res2.get("ok"):
                res2 = dict(res2)
                res2["remapped"] = {"from": (args or {}).get("index"), "to": again[0], "label": again[1]}
                if isinstance(res2.get("result"), dict):
                    rr = dict(res2["result"])
                    rr["note"] = (f"画面刚变过，已按「{again[1][:20]}」在新画面里找到序号 {again[0]} 并执行"
                                  + (f"；{rr['note']}" if rr.get("note") else ""))
                    res2["result"] = rr
                return res2
        return out

    def _ui_last(self, tool: str, res: dict):
        try:
            self.store.kv_set("ui_control_last", {"tool": tool, "at": time.time(), "ok": bool(res.get("ok")),
                                                  "error": str(res.get("error") or "")[:200], "device": res.get("device") or ""})
        except Exception as e:  # noqa: BLE001
            log.info("ui last: %s", e)

    async def _call(self, tool: str, args: dict, ttl: Optional[float], device_id: str, fast: bool,
                    cap: Optional[str] = None, live=None) -> dict:
        cap = cap or TOOLS[tool][0]
        from . import phone_safety as _psf   # v4.0.23 安全限制: no bank / payment / securities app, in every mode
        from . import mac_safety as _msf   # v4.0.48: the same list for the Mac
        refused = _psf.precheck(self, tool, args, device_id) or _msf.precheck(self, tool, args, device_id)
        if refused:
            return refused
        args = _msf.with_extras(self.store, tool, _psf.with_extras(self.store, tool, args))
        if not any(cap in (d.get("caps") or []) for d in self.known()):
            return {"ok": False, "error": f"还没有设备授权「{cap}」：在手机 aiw App › 设置 › 设备能力 里打开"}
        ttl = (self.fast_ttl if fast else self.ttl) if ttl is None else ttl
        cid = uuid.uuid4().hex[:12]
        fut = asyncio.get_running_loop().create_future()
        p = {"live": live, "tool": tool, "args": args or {}, "cap": cap, "expires": time.time() + ttl, "future": fut,
             "sent_to": None, "device_id": device_id, "fast": fast}
        self.pending[cid] = p
        if not fast:
            self._persist()
        try:
            did = self._pick(cap, device_id)
            if not (did and await self._send(did, cid, p)):
                if live:
                    return {"ok": False, "error": "设备离线，已取消操作", "offline": True}
                await self._ask_open_app(tool)
            res = await asyncio.wait_for(asyncio.shield(fut), ttl + 1)
            if live and res.get("expired"):
                raise asyncio.TimeoutError
        except asyncio.TimeoutError:
            if live:
                await self.cancel_live(device_id, live["intent"])
                return {"ok": False, "error": "等待设备超时，结果未知，不要重复提交", "uncertain": True}
            res = {"ok": False, "error": "设备不在线，超过等待时间没有执行", "expired": True}
        finally:
            self.pending.pop(cid, None)
            if not fast:
                self._persist()
        if fast and res.get("expired"):
            res = {"ok": False, "error": "手机 App 未连接/不在前台", "expired": True, "offline": True}
        return res

    # ------------------------------------------------------------- v4.0.25 Siri 锁屏快捷指令唤醒（自动解锁 + 进语音通话）
    async def wake_call(self, device_id: str = "", video: Optional[bool] = None,
                        unlock: bool = True, delay: float = 1.8) -> dict:
        """Fire-and-forget remote wake for Siri Shortcuts ('获取 URL 内容' works on a locked iPhone without
        prompting to unlock). Returns immediately so Siri dismisses its overlay, while the phone unlocks itself
        using its local Keychain passcode (if enabled) and launches Aiw straight into CallView."""
        did = self._pick("ui.control", device_id)
        if not did and not device_id and self.online:
            did = next(iter(self.online.keys()))
        if not did:
            # Brief grace window (up to 1.6s) in case the phone is reconnecting its WS right after Siri woke it
            for _ in range(8):
                await asyncio.sleep(0.2)
                did = self._pick("ui.control", device_id)
                if not did and not device_id and self.online:
                    did = next(iter(self.online.keys()))
                if did:
                    break
        if not did:
            return {"ok": False, "dispatched": False,
                    "error": "Aiw 手机端当前未在线，请先打开 Aiw 并确认已开启「控制 iPhone 界面」"}
        args: dict[str, Any] = {"unlock": bool(unlock), "delay": max(0.0, min(6.0, float(delay)))}
        if video is not None:
            args["video"] = bool(video)
        cap = "ui.control" if "ui.control" in ((self.online.get(did) or {}).get("caps") or []) else ""
        if cap:
            async def _dispatch():
                try:
                    await self._call("ui_wake_call", args, ttl=45.0, device_id=did, fast=True, cap="ui.control")
                except Exception as e:  # noqa: BLE001
                    log.info("wake_call dispatch error: %s", e)
            asyncio.create_task(_dispatch())
            await asyncio.sleep(0)   # yield once so the WS call frame flushes before HTTP 200 returns
        else:
            # Non-TrollStore / non-ui.control device: push a direct call message on the active WS
            cid = uuid.uuid4().hex[:12]
            con = self.online.get(did)
            if con:
                try:
                    await con["send"]({"type": "call", "id": cid, "tool": "ui_wake_call",
                                       "args": args, "expires_at": time.time() + 45.0})
                except Exception as e:  # noqa: BLE001
                    return {"ok": False, "dispatched": False, "error": f"下发失败：{e}"}
        return {"ok": True, "dispatched": True, "device_id": did, "message": "好，正在唤醒球球"}

    # ------------------------------------------------------------- v4.0.48 通话中控制屏幕
    async def capture(self, tool: str, args: dict, device_id: str = "", ttl: float = 6.0) -> dict:
        """A screen frame / tree for a call's screen control (ui_screenshot, ui_tree, mac_screenshot, mac_tree): the
        same checks and safety as call(), without writing kv ui_control_last a second at a time."""
        if tool not in ("ui_screenshot", "ui_tree", "mac_screenshot", "mac_tree"):
            return {"ok": False, "error": f"不能用来截取画面：{tool}"}
        if tool.startswith("ui_"):
            if not ui_settings(self.store)["enabled"]:
                return {"ok": False, "error": "「iPhone 界面控制」已在 设置 › 进阶 里关闭"}
            err, a = validate_ui(tool, args or {})
        else:
            if not mac_settings(self.store)["enabled"]:
                return {"ok": False, "error": "「Mac 控制」已在 设置 › 进阶 里关闭"}
            err, a = validate_mac(tool, args or {})
        if err:
            return {"ok": False, "error": err, "bad_args": True}
        cap = TOOLS[tool][0]
        if not self._pick(cap, device_id):   # never a wake push per frame: offline is just "no frame now"
            return {"ok": False, "error": "设备不在线", "offline": True}
        res = await self._call(tool, a, ttl, device_id, True)
        self._keep_tree(device_id, res)
        return res

    # ------------------------------------------------------------- v4.0.48 stop / Mac status
    async def cancel_live(self, device_id: str, intent: str) -> None:
        d = self.online.get(device_id)
        if d and intent:
            try:
                await asyncio.wait_for(d["send"]({"type": "cancel", "intent": intent}), 1.0)
            except Exception as exc:
                log.info("live cancel failed: %s", exc)

    async def cancel_device(self, device_id: str = "", reason: str = "") -> int:
        """Barge-in: tell the device(s) to drop the action they are running ({"type":"cancel"}); the waiting calls to
        that device end at once with ok=false cancelled. Returns how many calls were cancelled."""
        n = 0
        for did, d in list(self.online.items()):
            if device_id and did != device_id:
                continue
            try:
                await d["send"]({"type": "cancel", "reason": reason[:80]})
            except Exception as e:  # noqa: BLE001
                log.info("device %s cancel send: %s", did, e)
        for cid, p in list(self.pending.items()):
            if _done(p) or (device_id and p.get("sent_to") not in (device_id, None) and p.get("device_id") != device_id):
                continue
            if p.get("cap") not in ("ui.control", "mac.control"):
                continue
            self._finish(cid, {"ok": False, "error": "已按用户要求停止", "cancelled": True})
            n += 1
        return n

    def macs(self) -> list[dict]:
        return [d for d in self.devices() if "mac.control" in (d.get("caps") or [])]

    def mac_status(self) -> dict:
        return {**mac_settings(self.store), "devices": [
            {"id": d["id"], "name": d.get("name") or "", "online": d["online"], "last_seen": d.get("last_seen"),
             "macos": (d.get("features") or {}).get("macos") or "", "version": (d.get("features") or {}).get("version") or "",
             "permissions": (d.get("features") or {}).get("permissions") or {},
             "stopped": bool((d.get("features") or {}).get("stopped")),
             "cdp": (d.get("features") or {}).get("cdp") or {}} for d in self.macs()],
            "tools": list(MAC_TOOLS)}

    # ------------------------------------------------------------- v4.0.9 界面控制自检
    async def selftest(self, device_id: str = "", ttl: float = 90.0) -> dict:
        """Run the phone's 界面控制自检 remotely (the phone brings aiw to the front, shows its test window, injects a
        tap / drag, AX-presses, opens 设置 and comes back, screenshot, tree). The result is kept in kv ui_selftest_last."""
        if not ui_settings(self.store)["enabled"]:
            return {"ok": False, "error": "「iPhone 界面控制」已在 设置 › 进阶 里关闭"}
        res = await self._call(SELFTEST_TOOL, {}, ttl, device_id, False, cap="ui.control")
        if res.get("ok") and isinstance(res.get("result"), dict):
            self.save_selftest(res.get("device") or device_id, res["result"], "remote")
        return res

    def save_selftest(self, device_id: str, result: dict, source: str):
        try:
            self.store.kv_set("ui_selftest_last", {"device": device_id, "at": time.time(), "source": source,
                                                   "result": result})
        except Exception as e:  # noqa: BLE001
            log.info("selftest save: %s", e)

    def last_selftest(self) -> Optional[dict]:
        return self.store.kv_get("ui_selftest_last", None)

    async def on_phone_event(self, device_id: str, ev: dict):
        """v4.0.12: phone reports blocked / auto-answered stranger call; store recent log and push notification."""
        rec = {"device": device_id, "at": time.time(), **dict(ev or {})}
        hist = list(self.store.kv_get("phone_events", []) or [])[-49:]
        hist.append(rec)
        self.store.kv_set("phone_events", hist)
        if self.notifier is not None:
            action = str(ev.get("action") or "")
            num = str(ev.get("number") or "未知号码")
            reason = str(ev.get("reason") or "")
            title = "已自动拦截陌生来电" if action == "blocked" else ("已自动接听陌生来电" if action == "auto_answered" else "手机通话动态")
            body = f"号码：{num}" + (f"（{reason}）" if reason else "")
            try:
                await self.notifier.notify("phone", title, body)
            except Exception as e:  # noqa: BLE001
                log.info("phone_event notify: %s", e)

    async def on_result(self, device_id: str, msg: dict) -> bool:
        cid = str(msg.get("id") or "")
        p = self.pending.get(cid)
        if not p or _done(p) or (p.get("device_id") and p["device_id"] != device_id):
            return False
        from . import phone_safety as _psf   # v4.0.23: a denied app's tree / screenshot never goes further
        msg = _psf.scrub(self.store, str(p.get("tool") or ""), msg, device_id)
        from . import mac_safety as _msf   # v4.0.48
        msg = _msf.scrub(self.store, str(p.get("tool") or ""), msg, device_id)
        if msg.get("refused"):
            self._finish(cid, {"ok": False, "error": msg["error"], "refused": True, "safety": True, "device": device_id})
            return True
        if msg.get("ok"):
            self._finish(cid, {"ok": True, "result": msg.get("result"), "device": device_id})
        else:
            self._finish(cid, {"ok": False, "error": str(msg.get("error") or "设备执行失败")[:500], "device": device_id})
        return True

    async def _ask_open_app(self, tool: str):
        if self.notifier is None:
            return
        try:
            await self.notifier.notify("device", "打开 aiw App 完成手机上的操作",
                                       f"Agent 在等手机执行：{(TOOLS[tool][2] if tool in TOOLS else '界面控制自检')[:40]}", link="aiw://open")
        except Exception as e:  # noqa: BLE001
            log.info("device notify: %s", e)

    # ------------------------------------------------------------- agent tools
    def tools(self, fast: bool = False, device_id: str = "") -> dict:
        """device_<tool> for every tool some registered device ever offered (offline devices included: queued).
        fast: the phone fast path's copies (short wait, "手机 App 未连接/不在前台").
        device_id (v4.0.8 「我的 iPhone」 tasks): calls go to that phone only, and only its capabilities count."""
        caps = {c for d in self.known() if not device_id or d.get("id") == device_id for c in (d.get("caps") or [])}
        ui = ui_settings(self.store)
        out = {}
        for tool, (cap, write, desc, props, req) in TOOLS.items():
            if cap not in caps:
                continue
            if cap == "ui.control" and (fast or not ui["enabled"]):   # v4.0.7: not on the 8 s phone fast path
                continue
            if cap == "mac.control" and (fast or not device_id or not mac_settings(self.store)["enabled"]):
                continue   # v4.0.48: only a task bound to that Mac (「我的 Mac」 target) gets device_mac_*
            name = "device_" + tool
            schema = {"name": name, "description": desc + "（在用户手机上执行，手机不在线时排队等待）",
                      "parameters": {"type": "object", "properties": props, "required": req}}

            async def fn(a, _t=tool):
                r = await self.call(_t, a or {}, fast=fast, device_id=device_id)
                if _t == "ui_screenshot" and r.get("ok") and isinstance(r.get("result"), dict):
                    return ui_screenshot_result(r["result"])
                if _t == "mac_screenshot" and r.get("ok") and isinstance(r.get("result"), dict):
                    return mac_screenshot_result(r["result"])
                if TOOLS[_t][0] == "mac.control" and r.get("ok") and isinstance(r.get("result"), dict):
                    return mac_action_result(_t, r["result"])
                if r.get("ok") and isinstance(r.get("result"), dict):
                    return ui_action_result(_t, r["result"]) if TOOLS[_t][0] == "ui.control" else r["result"]
                return r
            if cap == "mac.control":   # v4.0.48: same confirm modes as the iPhone (each / task); high risk always asks
                fn.needs_confirm = (lambda a, _w=write, _m=ui["confirm"], _t=tool: (   # type: ignore[attr-defined]
                    (True if device_risk(_t, a, self.last_tree(device_id))[0] >= RISK_HIGH else
                     ("once" if _m == "task" else True)) if _w else False))
                fn.confirm_scope = (lambda a: "mac_control")   # type: ignore[attr-defined]
                fn.confirm_reason = "会在你的 Mac 上操作（打开 App/点击/输入/按键/滚动）"   # type: ignore[attr-defined]
                fn.max_result = 12000 if tool == "mac_tree" else 5000   # type: ignore[attr-defined]
                out[name] = (schema, fn)
                continue
            if cap == "ui.control":
                # v4.0.7: 每步确认 (each) or 本任务内确认一次 (task: the confirm card's scope, asked once per task)
                fn.needs_confirm = (lambda a, _w=write, _m=ui["confirm"]: ("once" if _m == "task" else True) if _w else False)   # type: ignore[attr-defined]
                fn.confirm_scope = (lambda a: "ui_control")   # type: ignore[attr-defined]
                fn.confirm_reason = "会在你的 iPhone 上操作界面（点击/输入/滑动/打开 App）"   # type: ignore[attr-defined]
                fn.max_result = 12000 if tool == "ui_tree" else 5000   # type: ignore[attr-defined]
            else:
                fn.needs_confirm = (lambda a, _w=write: _w)   # type: ignore[attr-defined]
                fn.confirm_reason = "会在你的手机上写入数据或执行操作"   # type: ignore[attr-defined]
                fn.max_result = 4000   # type: ignore[attr-defined]
            out[name] = (schema, fn)
        return out

    def ui_status(self) -> dict:
        devs = [d for d in self.devices() if "ui.control" in (d.get("caps") or [])]
        from . import wechat_chat as _wc   # v4.0.19 微信陪聊模式 switch
        return {**ui_settings(self.store), "auto_approve": iphone_auto_mode(self.store),
                "wechat_chat": "on" if _wc.enabled(self.store) else "off", "devices": [{"id": d["id"], "name": d.get("name") or "", "online": d["online"],
                                                       "ios": (d.get("features") or {}).get("ios") or "",
                                                       "ui": (d.get("features") or {}).get("ui_control") or {},
                                                       "auto_unlock": (d.get("features") or {}).get("auto_unlock") or {},
                                                       "last_seen": d.get("last_seen")} for d in devs],
                "last": self.store.kv_get("ui_control_last", None), "tools": list(UI_TOOLS),
                "selftest": self.last_selftest()}


def ui_screenshot_result(r: dict) -> dict:
    """The phone's {jpeg_b64, width, height, scale} -> a tool result whose image the agent loop attaches to the next step."""
    out = {k: v for k, v in r.items() if k != "jpeg_b64"}
    b64 = r.get("jpeg_b64") or ""
    if not b64:
        return {"ok": False, "error": "手机没有返回截图", **out}
    out["image_b64"], out["image_mime"] = b64, "image/jpeg"
    w, h, sc = out.get("width"), out.get("height"), out.get("scale") or 1
    out["image_note"] = ("text:The image is the iPhone screen from device_ui_screenshot (" + f"{w}x{h} px, scale {sc}"
                         + "), NOT the computer. To tap something seen here use device_ui_tap with x = px_x / scale, "
                         "y = px_y / scale.")
    out["text"] = f"iPhone 截图 {w}x{h}，scale={sc}"
    if out.get("region"):   # v4.0.23 画面模式: a crop of one region (canvas), maybe with a 0-1 grid
        x, y, rw, rh = out["region"]
        out["image_note"] = ("text:The image is a CLOSE-UP CROP of the iPhone screen (device_ui_screenshot region), "
                             f"covering screen points x {x}..{round(x + rw, 1)}, y {y}..{round(y + rh, 1)} = the canvas "
                             f"{{x:{x}, y:{y}, w:{rw}, h:{rh}}}. "
                             + ("The orange/red lines are a 0-1 grid in canvas coordinates (every 0.1; red = 0.5): read "
                                "positions off the grid and use them directly with space=\"canvas\". " if out.get("grid") else "")
                             + "Check the drawing against the task: say what is missing or offset and patch only that "
                             "(one more device_ui_draw with just the missing strokes); do not clear and redraw.")
        out["text"] = f"iPhone 画布特写 {w}x{h}（区域 {out['region']}，{'带 0-1 网格' if out.get('grid') else '无网格'}）"
    return out


def _done(p: dict) -> bool:
    f = p.get("future")
    return bool(p.get("done")) if f is None else f.done()


_HUBS: dict[int, DeviceHub] = {}


def hub_for(store, notifier=None) -> DeviceHub:
    h = _HUBS.get(id(store))
    if h is None or h.store is not store:
        h = _HUBS[id(store)] = DeviceHub(store, notifier)
    return h


def existing_hub(store) -> Optional[DeviceHub]:
    h = _HUBS.get(id(store))
    return h if h is not None and h.store is store else None


def mount(app, hub: DeviceHub, auth, ws_ok) -> None:
    @app.get("/api/devices", dependencies=[Depends(auth)])
    async def devices():
        return {"devices": hub.devices(), "tools": sorted(TOOLS), "queued": len(hub.pending)}

    @app.get("/api/ui_control", dependencies=[Depends(auth)])
    async def ui_control_status():
        """v4.0.7 设置 › 进阶 › iPhone 界面控制（巨魔）: switch, confirm mode, phones that offer it, last call."""
        return hub.ui_status()

    @app.get("/api/mac_control", dependencies=[Depends(auth)])
    async def mac_control_status():
        """v4.0.48 「我的 Mac」: switch, the Macs that offer mac.control (online, permissions, stopped)."""
        return hub.mac_status()

    @app.post("/api/devices/cancel", dependencies=[Depends(auth)])
    async def devices_cancel(body: Optional[dict] = None):
        """v4.0.48: stop what a device is doing now ({device_id?}); the device drops its running action."""
        b = body or {}
        return {"ok": True, "cancelled": await hub.cancel_device(str(b.get("device_id") or ""), "api")}

    @app.post("/api/ui_control/selftest", dependencies=[Depends(auth)])
    async def ui_control_selftest(body: Optional[dict] = None):
        """v4.0.9: run 界面控制自检 on the phone now ({device_id?, ttl?}); waits for the phone (default ≤90 s)."""
        b = body or {}
        ttl = float(b.get("ttl") or 90)
        return await hub.selftest(str(b.get("device_id") or ""), max(5.0, min(300.0, ttl)))

    @app.get("/api/ui_control/selftest", dependencies=[Depends(auth)])
    async def ui_control_selftest_last():
        """v4.0.9: the last 界面控制自检 (run on the phone by the user, or remotely)."""
        return {"last": hub.last_selftest()}

    @app.get("/api/task_targets", dependencies=[Depends(auth)])
    async def task_targets(mac: int = 0):
        """v4.0.8: the 「我的 iPhone」 entries for the new-task pickers (empty unless iPhone 界面控制 is on and a phone
        announced ui.control; an offline phone is listed with online=false). v4.0.48: ?mac=1 adds 「我的 Mac」."""
        from . import phone_target
        return {"targets": phone_target.targets(hub.store, hub, mac=bool(mac))}

    @app.get("/api/devices/wake_call", dependencies=[Depends(auth)])
    async def wake_call_get(device_id: str = "", video: Optional[str] = None,
                            unlock: Optional[str] = None, delay: float = 1.8):
        """v4.0.25: Siri Shortcut ('获取 URL 内容' GET) lock-screen wake -> auto-unlock -> enter 球球 voice call."""
        def _opt_bool(v: Optional[str], default: Optional[bool]) -> Optional[bool]:
            if v is None or v == "":
                return default
            return str(v).strip().lower() in ("1", "true", "yes", "on")
        return await hub.wake_call(device_id=device_id, video=_opt_bool(video, None),
                                   unlock=bool(_opt_bool(unlock, True)), delay=delay)

    @app.post("/api/devices/wake_call", dependencies=[Depends(auth)])
    async def wake_call_post(body: Optional[dict] = None):
        """v4.0.25: Siri Shortcut POST variant for lock-screen wake -> auto-unlock -> enter 球球 voice call."""
        b = body or {}
        vid = b.get("video")
        return await hub.wake_call(device_id=str(b.get("device_id") or ""),
                                   video=(bool(vid) if vid is not None else None),
                                   unlock=bool(b.get("unlock", True)),
                                   delay=float(b.get("delay", 1.8)))

    @app.delete("/api/devices/{did}", dependencies=[Depends(auth)])
    async def forget_device(did: str):
        hub.store.kv_set("devices", [d for d in hub.known() if d["id"] != did])
        hub.unregister(did)
        return {"ok": True}

    @app.websocket("/ws/device")
    async def ws_device(ws: WebSocket):
        if not ws_ok(ws):
            await ws.close(code=4401)
            return
        await ws.accept()
        did = ""

        async def send(obj):
            await ws.send_text(json.dumps(obj, ensure_ascii=False))
        try:
            while True:
                try:
                    msg = json.loads(await ws.receive_text())
                except ValueError:
                    continue
                t = msg.get("type")
                if t == "hello":
                    did = str(msg.get("device_id") or "")[:80] or uuid.uuid4().hex[:8]
                    caps = [str(c) for c in (msg.get("capabilities") or []) if isinstance(c, str)][:40]
                    await send({"type": "welcome", "device_id": did,
                                "queued": len([p for p in hub.pending.values() if not p.get("sent_to")])})
                    await hub.register(did, str(msg.get("platform") or "")[:20], caps, send,
                                       str(msg.get("name") or "")[:60], msg.get("features") or {})
                elif t == "result" and did:
                    await hub.on_result(did, msg)
                elif t == "selftest" and did and isinstance(msg.get("result"), dict):   # v4.0.9 run on the phone
                    hub.save_selftest(did, msg["result"], "phone")
                elif t == "phone_event" and did and isinstance(msg.get("event"), dict):   # v4.0.12 blocked / auto-answered call
                    await hub.on_phone_event(did, msg["event"])
                elif t == "status" and did and isinstance(msg.get("features"), dict):   # v4.0.48 the Mac's Stop / permissions
                    cur = hub.online.get(did)
                    if cur is not None:
                        cur["features"] = {**(cur.get("features") or {}), **msg["features"]}
                        hub.store.kv_set("devices", [({**d, "features": cur["features"]} if d.get("id") == did else d)
                                                     for d in hub.known()])
                elif t == "ping":
                    await send({"type": "pong", "t": time.time()})
        except WebSocketDisconnect:
            pass
        finally:
            if did:
                hub.unregister(did, send)


__all__ = ["MAC_TOOLS", "MAC_ACTIONS", "validate_mac", "mac_action_result", "mac_screenshot_result", "mac_settings",
           "normalize_mac_keys", "SEND_RE", "DeviceHub", "TOOLS", "UI_TOOLS", "CANVAS_TOOLS", "prepare_canvas", "crop_region", "canvas_of", "PHONE_TOOLS", "validate_ui", "validate_phone", "ui_settings",
           "ui_screenshot_result", "ui_action_result", "SELFTEST_TOOL", "NO_CHANGE_NOTE", "hub_for",
           "existing_hub", "mount", "Any", "iphone_auto_mode", "iphone_auto_approve", "mark_call_task", "is_call_task", "device_risk",
           "IPHONE_AUTO_MODES", "HIGH_RISK_RE", "RISK_LOW", "RISK_MEDIUM", "RISK_HIGH"]
