"""v4.0.60: iPhone keep-alive is sleep-aware and battery first (field self-check 2026-12-23): the watcher no longer
mistakes a phone that slept for a frozen aiw, no scheduled wakes, the app heartbeat runs on the wall clock and checks
the device socket right after a wake, "下次唤醒=无" no longer turns into MacRoman mojibake, and 自检 sums up 24 h."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
IOS = ROOT / "apps/ios"


def _src(p):
    return (IOS / p).read_text(encoding="utf-8")


def _loop():
    m = _src("Helper/aiwhelper.m")
    return m[m.index("static int cmdKeepaliveWatch("):]


def test_version():
    info = _src("Info.plist")
    assert re.search(r"<string>4\.0\.[6-9]\d</string>", info) and re.search(r"<key>CFBundleVersion</key><string>1[3-9]\d</string>", info)


def test_no_percent_s_for_utf8_in_guard_log():
    loop = _loop()
    assert "下次唤醒=%@" in loop and "下次唤醒=%s" not in loop
    assert "[NSString stringWithUTF8String:wbuf]" in loop
    # no %s anywhere in the helper's guard-log formats that could carry Chinese
    for fmt in re.findall(r'guardLog\(\[NSString stringWithFormat:@"([^"]*)"', _src("Helper/aiwhelper.m")):
        assert "%s" not in fmt, fmt


def test_watcher_grace_after_its_own_sleep():
    loop = _loop()
    assert "time_t awakeSince = lastTick;" in loop
    assert "if (tickAt - lastTick > 45) awakeSince = tickAt;" in loop
    assert "age >= 180 && tickAt - awakeSince >= 90" in loop
    assert "手机睡了 %ld 分钟" in loop


def test_no_scheduled_wake_battery_first():
    m = _src("Helper/aiwhelper.m")
    assert "#define AIW_GUARD_SCHEDULED_WAKE 0" in m
    assert "guardPlanWake(AIW_GUARD_SCHEDULED_WAKE &&" in m
    assert "#define AIW_GUARD_LOG_MAX (96 * 1024)" in m


def test_app_heartbeat_on_wall_clock_and_wake_reconnect():
    u = _src("Sources/UIControl.swift")
    assert "schedule(wallDeadline: .now() + 60, repeating: 60" in u
    assert "Timer(timeInterval: 60, repeats: true)" not in u
    tick = u[u.index("private func heartbeatTick()"):u.index("private func startHeartbeatTimer()")]
    assert "if slept > 150 {" in tick and "DeviceBridge.shared.pingOrReconnect()" in tick
    assert "touchHeartbeatIfNeeded(force: true)" in tick
    stop = u[u.index("private func stopHeartbeatTimer()"):]
    assert "hbSource?.cancel()" in stop[:200]


def _summary(lines, now):
    """Python mirror of KeepAlive.guardSummary24h (kept in step with UIControl.swift)."""
    sleep_min = sleeps = 0
    events, prev = [], 0
    for l in lines:
        ep, body = l.split(" ", 1)
        t = float(ep)
        if now - t > 86400:
            continue
        when = body[:14]
        sleep_line = "手机睡了" in body or "守护停了" in body
        if prev and t - prev > 720 and not sleep_line:
            events.append(f"{when} 前 {int((t - prev) // 60)} 分钟没有守护记录（守护或手机被结束/冻住）")
        prev = t
        if sleep_line:
            sleeps += 1
            m = re.search(r"了 \d+ 分钟", body)
            if m:
                n = int(re.sub(r"\D", "", m.group()))
                sleep_min += n
                if n >= 60:
                    events.append(f"{when} 手机睡了 {n} 分钟")
        elif any(k in body for k in ("已拉起 aiw", "拉起 aiw 失败", "守护启动", "守护退出", "反复退出")):
            events.append(re.sub(r"（v4\.0\.\d+：[^）]*）", "", body))
    if not prev:
        return []
    return [f"最近 24 小时：手机睡眠 {sleeps} 次，共约 {sleep_min // 60} 小时 {sleep_min % 60} 分钟"] + ["· " + e for e in events[-20:]]


def test_summary_mirror():
    now = 1_000_000
    lines = [
        f"{now - 90000} 12-22 01:00:00 心跳 old",
        f"{now - 40000} 12-22 15:00:00 守护启动 pid=1（v4.0.58：心跳每 5 分钟，夜间/aiw 不在时定时唤醒）",
        f"{now - 30000} 12-22 18:00:00 手机睡了 120 分钟（守护和 aiw 一起暂停，属正常省电）",
        f"{now - 29000} 12-22 18:16:40 手机睡了 5 分钟（守护和 aiw 一起暂停，属正常省电）",
        f"{now - 10000} 12-22 23:43:20 已拉起 aiw（进程已不在）",
    ]
    out = _summary(lines, now)
    assert out[0] == "最近 24 小时：手机睡眠 2 次，共约 2 小时 5 分钟"
    assert "· 12-22 15:00:00 守护启动 pid=1" in out
    assert "· 12-22 18:00:00 手机睡了 120 分钟" in out
    assert any("没有守护记录" in e for e in out)   # 18:16 -> 23:43 with nothing in between
    u = _src("Sources/UIControl.swift")
    assert "static func guardSummary24h(" in u and 'summary + ["最近几条："] + out' in u
