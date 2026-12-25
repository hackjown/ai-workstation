"""Call-only teaching and a user-approved, single-use text handoff between two devices."""
from __future__ import annotations

import math
import re
import time
import uuid
from dataclasses import dataclass

from . import device_bridge as db


def specs(device):
    return [
        {"type": "function", "function": {
            "name": "screen_guide",
            "description": "仅在用户明确说「教我怎么点 / 指给我看位置、我自己来点」或已开启教学模式时调用：在画面上圈出一个位置并显示提示，不替用户点击。"
                           "注意：用户让你「帮我做题 / 在文档旁边写批注 / 标注解题过程 / 你来操作」时是让你直接动手操作，严禁调用本工具。",
            "parameters": {"type": "object", "properties": {
                "device": device, "nx": {"type": "number"}, "ny": {"type": "number"},
                "hint": {"type": "string", "description": "一句操作提示。nx、ny 为画面位置 0 到 1000。"}},
                "required": ["nx", "ny", "hint"]}}},
        {"type": "function", "function": {
            "name": "screen_transfer",
            "description": "用户明确要求把当前设备上的文字填入另一台设备时使用。device 是目标设备，"
                           "目标需预先打开普通输入框。展示预览，只在用户点确认后填入单行文字，不回车。禁止传递密码、验证码。",
            "parameters": {"type": "object", "properties": {
                "device": device, "text": {"type": "string"}, "field": {"type": "string", "description": "目标输入框标签，可省略"}},
                "required": ["device", "text"]}}},
    ]


@dataclass(frozen=True)
class Draft:
    token: str
    expires: float
    device: str
    target: str
    connection: str
    foreground: str
    seq: str
    index: int
    text: str


async def stage(sc, a):
    if not sc.active or sc.teaching or not sc.notify:
        return "请先查看来源设备并退出教学模式"
    device, text = a.get("device"), a.get("text")
    if device not in ("mac", "iphone") or device == sc.device:
        return "请指定另一台目标设备"
    target = sc.available().get(device)
    if not target:
        return "目标设备不可用"
    if (not isinstance(text, str) or not text.strip() or len(text) > 500 or not text.isprintable()
            or db._PIN_RE.match(text) or re.search("密码|验证码|口令|password|passcode", text, re.I)):
        return "只可传递不含敏感信息的单行普通文字（最多 500 字）"
    tool = "mac_tree" if device == "mac" else "ui_tree"
    connection = sc.hub.online.get(target, {}).get("connection", "")
    res = await sc.hub.capture(tool, {"max_nodes": 150}, target, ttl=6)
    if not res.get("ok") or sc._stopped():
        return "目标设备离线或无法读取，请检查目标屏幕"
    r = res["result"]
    fg = r.get("foreground") or r.get("bundle_id")
    seq = r.get("seq")
    if not fg or not seq or r.get("partial"):
        return "无法确认目标窗口，请打开有可识别输入框的页面"
    want = str(a.get("field") or "").strip().casefold()
    choices = []
    for line in (r.get("tree") or r.get("text") or "").splitlines():
        match = db._TREE_LINE_RE.match(line.strip())
        if not match:
            continue
        body = match.group(2)
        if not re.match(r"^(textField|searchField|textArea|textView)\b", body):
            continue
        if re.search("密码|验证码|口令|password|passcode|屏外", line, re.I):
            continue
        if not want or want in body.casefold():
            choices.append((int(match.group(1)), body))
    if len(choices) != 1:
        return "无法唯一确定普通输入框，请指定输入框标签"
    idx, label = choices[0]
    sc.draft = Draft(uuid.uuid4().hex, time.monotonic() + 45, device, target, connection, fg, seq, idx, text)
    await sc.publish("transfer", token=sc.draft.token, target=device, app=r.get("foreground_name") or fg,
                     field=label[:60], text=text)
    return "已展示跨端填入预览，等待用户在通话界面确认，勿自行输入或提交"


async def guide(sc, a):
    from .screen_control import shrink_jpeg
    try:
        x, y = float(a["nx"]), float(a["ny"])
    except (KeyError, TypeError, ValueError):
        return "请指定标注位置"
    hint = str(a.get("hint") or "").strip()[:100]
    if not hint or not all(math.isfinite(n) and 0 <= n <= 1000 for n in (x, y)):
        return "请提供简短提示和 0 到 1000 的坐标"
    if not sc.notify or not sc.streaming:
        return "当前无法展示画面，已保持只读教学，请口头说明"
    res = await sc.capture("screenshot")
    if not res.get("ok") or sc._stopped() or not sc.streaming:
        return "画面不可用，已暂停标注"
    r = res["result"]
    if sc.bundle and r.get("foreground") and r["foreground"] != sc.bundle:
        return "前台已经改变，请重新查看"
    image = shrink_jpeg(r.get("jpeg_b64") or "")
    if not image:
        return "未取得可标注的画面"
    await sc.publish("guide", nx=x, ny=y, hint=hint, jpeg=image)
    d = getattr(sc.hub, "online", {}).get(sc.device_id)
    if sc.device == "mac" and d and (d.get("features") or {}).get("screen_guide") and not sc._stopped():
        sc.marker = (sc.device_id, sc.intent)
        await d["send"]({"type": "guide", "id": sc.intent, "nx": x, "ny": y, "hint": hint, "foreground": r.get("foreground")})
    return "已圈出目标，等待用户自行操作"
