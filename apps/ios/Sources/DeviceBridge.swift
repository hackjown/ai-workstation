import Foundation
import SwiftUI
import UIKit
import EventKit
import Contacts
import HealthKit
import CoreLocation
import MessageUI
#if AIW_ALARMKIT && canImport(AlarmKit)
import AlarmKit
#endif

/// v3.9.27 device bridge: the server's agent runs tools on this phone (services/api/aiw_api/device_bridge.py).
///   WS /ws/device?token=…  hello{device_id, platform, capabilities, features} -> call{id, tool, args} -> result{id, ok, result|error}
/// Only capabilities the user switched on in 设置 › 设备能力 are announced. Write tools (calendar_create, reminders_*,
/// health_write, alarm_set, shortcut_run) are approved on the server's confirm card first (the same card this app shows).
/// The socket lives while the app is in the foreground; calls made meanwhile wait on the server (TTL) and a push
/// asks the user to open the app.
final class DeviceBridge: NSObject, ObservableObject {
    static let shared = DeviceBridge()
    static let allCaps: [(String, String)] = [
        ("calendar.read", "读取日历"), ("calendar.write", "新建日程"),
        ("reminders.read", "读取提醒事项"), ("reminders.write", "新建/完成/删除提醒事项"),
        ("contacts.read", "搜索通讯录"), ("phone.call", "打电话（拨号前确认）"), ("sms.send", "发短信（系统短信界面，你点发送）"),
        ("health.read", "读取健康（步数、睡眠、心率、体能训练、活动能量、静息心率、HRV）"), ("health.write", "写入健康（饮水、体重、正念）"),
        ("location.read", "当前位置"), ("alarm.write", "设闹钟（iOS 26+）"), ("shortcuts.run", "运行快捷指令"),
        ("ui.control", "控制 iPhone 界面（巨魔）"),
        ("phone.control", "全面控制电话（巨魔：拦截 / 接听 / 挂断 / 通话记录）"),
    ]
    /// v4.0.7 / v4.0.12: ui.control & phone.control are only offered by a TrollStore install (private entitlements)
    static var caps: [(String, String)] {
        allCaps.filter { ($0.0 != "ui.control" && $0.0 != "phone.control") || UIControl.shared.available }
    }
    @Published var online = false
    @Published var lastError = ""
    @Published var lastCall = ""
    private var task: URLSessionWebSocketTask?
    private let screenTickets = ScreenTickets()
    private var alive = false
    private var backoff: Double = 2
    private var pingTimer: Timer?
    private var pingInterval: TimeInterval = 25
    private var inBackground = false
    private var lastPongAt: Date = .distantPast
    let events = EKEventStore()
    let contacts = CNContactStore()
    let health = HKHealthStore()
    private var locMgr: CLLocationManager?
    private var locWait: [CheckedContinuation<CLLocation, Error>] = []

    var deviceId: String {
        if let v = UserDefaults.standard.string(forKey: "device_id") { return v }
        let v = UIDevice.current.identifierForVendor?.uuidString ?? UUID().uuidString
        UserDefaults.standard.set(v, forKey: "device_id"); return v
    }
    func enabled(_ cap: String) -> Bool { UserDefaults.standard.bool(forKey: "devcap_" + cap) }
    func setEnabled(_ cap: String, _ on: Bool) {
        UserDefaults.standard.set(on, forKey: "devcap_" + cap)
        if on { Task { await self.requestPermission(cap) } }
        if cap == "ui.control" { on ? UIControl.shared.prepare() : (phoneControlOn ? () : KeepAlive.shared.stop()) }
        // v4.0.22: the keep-alive's location fallback asks for permission once, here in the app (skipped if refused)
        if on && (cap == "ui.control" || cap == "phone.control") { LocationKeepAlive.shared.requestIfUndetermined() }
        if cap == "phone.control" {
            if on { PhoneControl.shared.startMonitoring() }
            else { PhoneControl.shared.stopMonitoring(); if !uiControlOn { KeepAlive.shared.stop() } }   // v4.0.17: release
        }
        if alive { sendHello() }
    }
    var alarmKitAvailable: Bool {
        #if AIW_ALARMKIT && canImport(AlarmKit)
        if #available(iOS 26.0, *) { return true }
        #endif
        return false
    }

    // ------------------------------------------------------------------ socket
    func start() {
        guard !alive, Self.caps.contains(where: { enabled($0.0) }) else { return }
        if uiControlOn { UIControl.shared.prepare() }
        if phoneControlOn { PhoneControl.shared.startMonitoring() }
        alive = true; backoff = 2; connect()
    }
    /// v3.9.28: a wake push (aiw://open) or coming back to the foreground: the server's fast path waits only ~8 s,
    /// so (re)connect right now instead of waiting out the backoff.
    func connectNow() {
        if !alive { start(); return }
        if online && Date().timeIntervalSince(lastPongAt) < 25 { return }
        reconnectImmediately()
    }
    /// v4.0.25: called when Siri/audio interrupts KeepAlive in background so a stale half-open socket recovers before /api/devices/wake_call hits
    func pingOrReconnect() {
        DispatchQueue.main.async {
            guard self.uiControlOn || self.phoneControlOn else { return }
            if !self.alive { self.start(); return }
            guard let t = self.task, self.online else {
                self.reconnectImmediately()
                return
            }
            t.sendPing { [weak self] err in
                DispatchQueue.main.async {
                    guard let self = self, t === self.task else { return }
                    if err == nil {
                        self.lastPongAt = Date()
                    } else {
                        self.reconnectImmediately()
                    }
                }
            }
        }
    }
    private func reconnectImmediately() {
        screenTickets.cancel()
        backoff = 1
        task?.cancel(with: .goingAway, reason: nil)
        task = nil
        DispatchQueue.main.async { self.online = false }
        connect()
    }
    private func startPingTimer(force: Bool = false) {
        DispatchQueue.main.async {
            let wanted: TimeInterval = self.inBackground ? 55 : 25
            if !force && self.pingTimer != nil && self.pingInterval == wanted { return }
            self.pingTimer?.invalidate()
            self.pingInterval = wanted
            // v4.0.31: align with Hub background heartbeat + tolerance so iOS coalesces both into one radio wakeup
            let t = Timer(timeInterval: wanted, repeats: true) { [weak self] _ in
                self?.sendHeartbeat()
            }
            t.tolerance = self.inBackground ? 12 : 5
            RunLoop.main.add(t, forMode: .common)
            self.pingTimer = t
        }
    }
    private func stopPingTimer() {
        DispatchQueue.main.async {
            self.pingTimer?.invalidate()
            self.pingTimer = nil
        }
    }
    private func sendHeartbeat() {
        guard alive else { stopPingTimer(); return }
        guard let t = task else {
            if online { online = false }
            connect()
            return
        }
        let staleAfter = max(60, pingInterval * 2.5)
        if online && lastPongAt != .distantPast && Date().timeIntervalSince(lastPongAt) > staleAfter {
            AiwDiag.log("保活", "设备桥心跳超时，立即重连")
            reconnectImmediately()
            return
        }
        // v4.0.31: single RFC 6455 WS ping frame (no duplicate JSON ping packet)
        t.sendPing { [weak self] err in
            DispatchQueue.main.async {
                guard let self = self, t === self.task else { return }
                if err == nil {
                    self.lastPongAt = Date()
                } else {
                    self.online = false
                    self.reconnectImmediately()
                }
            }
        }
    }
    /// v4.0.7: 控制 iPhone 界面 is on (and possible here): stay connected in the background (KeepAlive), because the
    /// agent drives other apps while aiw is not in front
    var uiControlOn: Bool { enabled("ui.control") && UIControl.shared.available }
    var phoneControlOn: Bool { enabled("phone.control") && UIControl.shared.available }
    func enterBackground() {
        inBackground = true
        // v4.0.17: 全面控制电话 keeps aiw alive even when the device socket is not up (the blacklist runs on the phone);
        // the socket itself stays only while one of the two is on, as before
        let keep = uiControlOn || phoneControlOn
        if keep { KeepAlive.shared.start() }
        if !((uiControlOn || phoneControlOn) && alive) { stop() }
        else { startPingTimer(force: true) }
    }
    func enterForeground() {
        inBackground = false
        KeepAlive.shared.stop()
        if alive { startPingTimer(force: true) }
        connectNow()
    }
    func stop() { screenTickets.cancel(); alive = false; stopPingTimer(); task?.cancel(with: .goingAway, reason: nil); task = nil; DispatchQueue.main.async { self.online = false } }
    func restart() { stop(); start() }

    private func connect() {
        guard alive, let u = API.shared.wsURL("/ws/device") else { return }
        let t = URLSession.shared.webSocketTask(with: u)
        task = t; t.resume()
        lastPongAt = Date()
        startPingTimer()
        sendHello(); receive(t)
    }
    private func sendHello() {
        let caps = Self.caps.map { $0.0 }.filter { enabled($0) && ($0 != "alarm.write" || alarmKitAvailable) }
        var features: [String: Any] = ["alarmkit": alarmKitAvailable, "ios": UIDevice.current.systemVersion,
                                       "health_kinds": Self.healthKinds]
        if UIControl.shared.available {
            features["ui_control"] = UIControl.shared.status
            features["auto_unlock"] = AutoUnlock.shared.report   // v4.0.22: status only, never the passcode
        }
        send(["type": "hello", "device_id": deviceId, "platform": "ios", "name": UIDevice.current.name,
              "capabilities": caps, "features": features])
    }
    /// v4.0.22: re-announce the features (自动解锁 switched on / off)
    func refreshHello() { if alive { sendHello() } }
    /// v4.0.9: a 界面控制自检 run on the phone goes to the server too (GET /api/ui_control/selftest shows the last one)
    func sendSelfTest(_ r: [String: Any]) { send(["type": "selftest", "result": r]) }
    /// v4.0.12: report a blocked or auto-answered stranger call to the server so AIW notifies the user
    func sendPhoneEvent(_ ev: [String: Any]) { send(["type": "phone_event", "event": ev]) }
    private func send(_ obj: [String: Any]) {
        guard let d = try? JSONSerialization.data(withJSONObject: obj), let s = String(data: d, encoding: .utf8) else { return }
        task?.send(.string(s)) { _ in }
    }
    private func receive(_ t: URLSessionWebSocketTask) {
        t.receive { [weak self] res in
            guard let self = self, t === self.task else { return }
            switch res {
            case .success(let m):
                var data: Data?
                if case .string(let s) = m { data = s.data(using: .utf8) }
                if case .data(let d) = m { data = d }
                if let d = data, let o = try? JSONSerialization.jsonObject(with: d) as? [String: Any] { self.handle(o) }
                self.receive(t)
            case .failure(let e):
                self.screenTickets.cancel()
                DispatchQueue.main.async { self.online = false; self.lastError = e.localizedDescription }
                let wait = self.backoff; self.backoff = min(self.backoff * 2, 60)
                DispatchQueue.main.asyncAfter(deadline: .now() + wait) { [weak self] in self?.connect() }
            }
        }
    }
    private func handle(_ m: [String: Any]) {
        switch m["type"] as? String {
        case "welcome": backoff = 2; lastPongAt = Date(); DispatchQueue.main.async { self.online = true; self.lastError = "" }
        case "pong": lastPongAt = Date()
        case "cancel":
            screenTickets.cancel(m["intent"] as? String)
        case "call":
            guard let id = m["id"] as? String, let tool = m["tool"] as? String else { return }
            // v3.9.28: a call the server already gave up on (fast path ~8 s TTL) is dropped, never run late
            if let exp = Self.number(m["expires_at"]), exp > 0, exp < Date().timeIntervalSince1970 { return }
            let args = m["args"] as? [String: Any] ?? [:]
            let ticket = tool.hasPrefix("ui_") ? ScreenTicket(m["live"] as? [String: Any] ?? [:],
                expiry: Self.number(m["expires_at"]) ?? 0) : nil
            if let ticket = ticket { screenTickets.register(id, ticket) }
            DispatchQueue.main.async { self.lastCall = tool }
            Task {
                defer { if ticket != nil { self.screenTickets.finish(id) } }
                do {
                    // v4.0.23 安全限制 (PhoneSafety.swift): no bank / payment app; a denied app's tree / screenshot never leaves
                    if let why = PhoneSafety.precheckCall(tool, args) { self.send(["type": "result", "id": id, "ok": false, "error": why]); return }
                    let r = try await self.run(tool, args, ticket: ticket)
                    if let why = PhoneSafety.refusal(tool: tool, result: r) { self.send(["type": "result", "id": id, "ok": false, "error": why]); return }
                    self.send(["type": "result", "id": id, "ok": true, "result": r])
                } catch {
                    self.send(["type": "result", "id": id, "ok": false, "error": "\(error.localizedDescription)"])
                }
            }
        default: break
        }
    }

    static func number(_ v: Any?) -> Double? {
        if let d = v as? Double { return d }
        if let i = v as? Int { return Double(i) }
        if let n = v as? NSNumber { return n.doubleValue }
        if let s = v as? String { return Double(s) }
        return nil
    }

    // ------------------------------------------------------------------ tools
    struct BridgeError: LocalizedError { let msg: String; var errorDescription: String? { msg } }
    private func need(_ cap: String) throws { if !enabled(cap) { throw BridgeError(msg: "用户没有在手机上打开「\(cap)」") } }
    private func date(_ v: Any?) -> Date? {
        guard let s = v as? String, !s.isEmpty else { return nil }
        let f = ISO8601DateFormatter()
        for o in [ISO8601DateFormatter.Options.withInternetDateTime, [.withInternetDateTime, .withFractionalSeconds],
                  [.withFullDate, .withTime, .withColonSeparatorInTime], [.withFullDate]] as [ISO8601DateFormatter.Options] {
            f.formatOptions = o
            if o == [.withFullDate, .withTime, .withColonSeparatorInTime] { f.timeZone = .current }
            if let d = f.date(from: s) { return d }
        }
        return nil
    }
    private func iso(_ d: Date?) -> String { d.map { ISO8601DateFormatter().string(from: $0) } ?? "" }

    /// `local`: the user asked for it in this app's own chat (v3.9.28 on-device fast answers), so the 设备能力 switch
    /// is not required; iOS permissions still are.
    func run(_ tool: String, _ a: [String: Any], local: Bool = false, ticket: ScreenTicket? = nil) async throws -> [String: Any] {
        if local {
            switch tool {
            case "reminders_list": return try await remindersList(a)
            case "calendar_today": return try await calendarToday(a)
            case "phone_call": return try await phoneCall(a)
            case "contacts_search": return try await contactsSearch(a)
            default: break
            }
        }
        switch tool {
        case "calendar_list": try need("calendar.read"); return try await calendarList(a)
        case "calendar_create": try need("calendar.write"); return try await calendarCreate(a)
        case "reminders_list": try need("reminders.read"); return try await remindersList(a)
        case "reminders_create": try need("reminders.write"); return try await remindersCreate(a)
        case "reminders_complete": try need("reminders.write"); return try await remindersComplete(a)
        case "reminders_delete": try need("reminders.write"); return try await remindersDelete(a)
        case "calendar_today": try need("calendar.read"); return try await calendarToday(a)
        case "phone_call": try need("phone.call"); return try await phoneCall(a)
        case "sms_send": try need("sms.send"); return try await smsSend(a)
        case "contacts_search": try need("contacts.read"); return try await contactsSearch(a)
        case "health_read": try need("health.read"); return try await healthRead(a)
        case "health_write": try need("health.write"); return try await healthWrite(a)
        case "location_get": try need("location.read"); return try await locationGet()
        case "alarm_set": try need("alarm.write"); return try await alarmSet(a)
        case "shortcut_run": try need("shortcuts.run"); return try await shortcutRun(a)
        case "ui_lock_state":   // v4.0.22 手机定时操作: lock state (+ wake) before a scheduled phone run (PhoneSchedule.swift)
            try need("ui.control"); return await PhoneLock.state(a)
        case "ui_unlock":   // v4.0.22 自动解锁 (AutoUnlock.swift): no arguments; the passcode never leaves this phone
            try need("ui.control"); return await AutoUnlock.shared.attempt()
        case "ui_wake_call":   // v4.0.25 Siri 快捷指令锁屏唤醒: 可选自动解锁 + 拉起 Aiw 进入球球语音/视频通话
            return await SiriWake.shared.handleRemoteWakeCall(a)
        case "ui_open_app", "ui_tree", "ui_tap", "ui_type", "ui_swipe", "ui_key", "ui_screenshot", "ui_selftest", "ui_cache_scan", "ui_cache_clean",
             "ui_draw", "ui_drag", "ui_pinch":   // v4.0.23 画面模式 (CanvasGestures.swift)   // v4.0.7 / v4.0.9 / v4.0.11
            try need("ui.control"); return try await UIControl.shared.run(tool, a, ticket: ticket)
        case "phone_status", "phone_control", "phone_rules", "phone_history":   // v4.0.12 全面控制电话（巨魔）
            try need("phone.control"); return try await PhoneControl.shared.run(tool, a)
        default: throw BridgeError(msg: "这台手机不支持 \(tool)")
        }
    }

    // MARK: permissions
    func requestPermission(_ cap: String) async {
        switch cap {
        case "calendar.read", "calendar.write": _ = try? await calendarAccess()
        case "reminders.read", "reminders.write": _ = try? await remindersAccess()
        case "contacts.read": _ = try? await contacts.requestAccess(for: .contacts)
        case "health.read", "health.write": try? await healthAccess()
        case "location.read": await MainActor.run { self.ensureLocMgr(); self.locMgr?.requestWhenInUseAuthorization() }
        case "alarm.write": _ = try? await alarmAccess()
        default: break
        }
    }
    private func calendarAccess() async throws -> Bool {
        if #available(iOS 17.0, *) { return try await events.requestFullAccessToEvents() }
        return try await events.requestAccess(to: .event)
    }
    private func remindersAccess() async throws -> Bool {
        if #available(iOS 17.0, *) { return try await events.requestFullAccessToReminders() }
        return try await events.requestAccess(to: .reminder)
    }

    // MARK: EventKit
    private func calendarList(_ a: [String: Any]) async throws -> [String: Any] {
        guard try await calendarAccess() else { throw BridgeError(msg: "没有日历权限（设置 › 隐私 › 日历 › AIW）") }
        let start = date(a["start"]) ?? Date(), end = date(a["end"]) ?? start.addingTimeInterval(86400 * 7)
        let pred = events.predicateForEvents(withStart: start, end: end, calendars: nil)
        let q = (a["query"] as? String ?? "").lowercased()
        let list = events.events(matching: pred).filter { q.isEmpty || ($0.title ?? "").lowercased().contains(q) }.prefix(100)
        return ["events": list.map { ["id": $0.eventIdentifier ?? "", "title": $0.title ?? "", "start": iso($0.startDate),
                                       "end": iso($0.endDate), "all_day": $0.isAllDay, "location": $0.location ?? "",
                                       "calendar": $0.calendar?.title ?? ""] as [String: Any] }]
    }
    private func calendarCreate(_ a: [String: Any]) async throws -> [String: Any] {
        guard try await calendarAccess() else { throw BridgeError(msg: "没有日历权限") }
        guard let s = date(a["start"]), let e = date(a["end"]) else { throw BridgeError(msg: "start / end 不是 ISO 时间") }
        let ev = EKEvent(eventStore: events)
        ev.title = a["title"] as? String ?? "日程"; ev.startDate = s; ev.endDate = e
        ev.isAllDay = a["all_day"] as? Bool ?? false
        ev.location = a["location"] as? String; ev.notes = a["notes"] as? String
        if let name = a["calendar"] as? String, let c = events.calendars(for: .event).first(where: { $0.title == name && $0.allowsContentModifications }) {
            ev.calendar = c
        } else { ev.calendar = events.defaultCalendarForNewEvents }
        try events.save(ev, span: .thisEvent, commit: true)
        return ["created": true, "id": ev.eventIdentifier ?? "", "calendar": ev.calendar?.title ?? ""]
    }
    private func remindersList(_ a: [String: Any]) async throws -> [String: Any] {
        guard try await remindersAccess() else { throw BridgeError(msg: "没有提醒事项权限") }
        var cals: [EKCalendar]? = nil
        if let name = a["list"] as? String, !name.isEmpty { cals = events.calendars(for: .reminder).filter { $0.title == name } }
        let all = a["include_completed"] as? Bool ?? false
        let pred = all ? events.predicateForReminders(in: cals)
            : events.predicateForIncompleteReminders(withDueDateStarting: nil, ending: nil, calendars: cals)
        let items: [EKReminder] = await withCheckedContinuation { c in events.fetchReminders(matching: pred) { c.resume(returning: $0 ?? []) } }
        return ["reminders": items.prefix(200).map { r in
            ["id": r.calendarItemIdentifier, "title": r.title ?? "", "done": r.isCompleted, "list": r.calendar?.title ?? "",
             "due": r.dueDateComponents?.date.map { self.iso($0) } ?? "", "priority": r.priority] as [String: Any] }]
    }
    private func remindersCreate(_ a: [String: Any]) async throws -> [String: Any] {
        guard try await remindersAccess() else { throw BridgeError(msg: "没有提醒事项权限") }
        let r = EKReminder(eventStore: events)
        r.title = a["title"] as? String ?? "提醒"; r.notes = a["notes"] as? String
        r.priority = a["priority"] as? Int ?? 0
        if let name = a["list"] as? String, let c = events.calendars(for: .reminder).first(where: { $0.title == name }) { r.calendar = c }
        else { r.calendar = events.defaultCalendarForNewReminders() }
        if let d = date(a["due"]) {
            r.dueDateComponents = Calendar.current.dateComponents([.year, .month, .day, .hour, .minute], from: d)
            r.addAlarm(EKAlarm(absoluteDate: d))
        }
        try events.save(r, commit: true)
        return ["created": true, "id": r.calendarItemIdentifier]
    }
    private func remindersComplete(_ a: [String: Any]) async throws -> [String: Any] {
        guard try await remindersAccess() else { throw BridgeError(msg: "没有提醒事项权限") }
        guard let id = a["id"] as? String, let r = events.calendarItem(withIdentifier: id) as? EKReminder else { throw BridgeError(msg: "找不到这条提醒") }
        r.isCompleted = true
        try events.save(r, commit: true)
        return ["completed": true, "id": id]
    }
    private func remindersDelete(_ a: [String: Any]) async throws -> [String: Any] {
        guard try await remindersAccess() else { throw BridgeError(msg: "没有提醒事项权限") }
        guard let id = a["id"] as? String, let r = events.calendarItem(withIdentifier: id) as? EKReminder else { throw BridgeError(msg: "找不到这条提醒") }
        try events.remove(r, commit: true)
        return ["deleted": true, "id": id]
    }
    /// v3.9.28 calendar_today: today's events in the phone's own time zone
    func calendarToday(_ a: [String: Any]) async throws -> [String: Any] {
        guard try await calendarAccess() else { throw BridgeError(msg: "没有日历权限（设置 › 隐私 › 日历 › AIW）") }
        let start = Calendar.current.startOfDay(for: Date())
        let end = Calendar.current.date(byAdding: .day, value: 1, to: start) ?? start.addingTimeInterval(86400)
        let pred = events.predicateForEvents(withStart: start, end: end, calendars: nil)
        let list = events.events(matching: pred).sorted { $0.startDate < $1.startDate }.prefix(100)
        let df = DateFormatter(); df.calendar = Calendar(identifier: .gregorian); df.locale = Locale(identifier: "en_US_POSIX")
        df.timeZone = .current; df.dateFormat = "yyyy-MM-dd"
        return ["events": list.map { ["id": $0.eventIdentifier ?? "", "title": $0.title ?? "", "start": iso($0.startDate),
                                       "end": iso($0.endDate), "all_day": $0.isAllDay, "location": $0.location ?? "",
                                       "calendar": $0.calendar?.title ?? ""] as [String: Any] },
                "date": df.string(from: start), "tz": TimeZone.current.identifier]
    }

    // MARK: Phone / SMS (v3.9.28)
    static func cleanNumber(_ s: String) -> String {
        s.filter { ($0.isASCII && $0.isNumber) || $0 == "+" || $0 == "*" || $0 == "#" || $0 == "," }
    }
    private func phoneCall(_ a: [String: Any]) async throws -> [String: Any] {
        let num = Self.cleanNumber(a["number"] as? String ?? "")
        guard num.filter(\.isNumber).count >= 3, let u = URL(string: "tel:" + num) else { throw BridgeError(msg: "号码不对") }
        let active = await MainActor.run { UIApplication.shared.applicationState == .active }
        guard active else { throw BridgeError(msg: "App 不在前台，不能拨号") }
        let opened: Bool = await withCheckedContinuation { cc in DispatchQueue.main.async { UIApplication.shared.open(u) { cc.resume(returning: $0) } } }
        if !opened { throw BridgeError(msg: "这台设备不能打电话") }
        var out: [String: Any] = ["started": true, "number": num]
        if let n = a["name"] as? String, !n.isEmpty { out["name"] = n }
        return out
    }
    private var smsWait: CheckedContinuation<MessageComposeResult?, Never>?
    private func smsSend(_ a: [String: Any]) async throws -> [String: Any] {
        let to = (a["to"] as? String ?? "").split(whereSeparator: { $0 == "," || $0 == "，" || $0 == ";" })
            .map { Self.cleanNumber(String($0)) }.filter { !$0.isEmpty }
        guard !to.isEmpty else { throw BridgeError(msg: "缺少收件人号码") }
        let body = a["body"] as? String ?? ""
        let can = await MainActor.run { MFMessageComposeViewController.canSendText() && UIApplication.shared.applicationState == .active }
        guard can else { throw BridgeError(msg: "这台设备现在不能发短信（App 需在前台）") }
        let res: MessageComposeResult? = await withCheckedContinuation { (c: CheckedContinuation<MessageComposeResult?, Never>) in
            DispatchQueue.main.async {
                guard self.smsWait == nil, let top = Self.topController() else { c.resume(returning: nil); return }
                let vc = MFMessageComposeViewController()
                vc.recipients = to; vc.body = body; vc.messageComposeDelegate = self
                self.smsWait = c
                top.present(vc, animated: true)
            }
        }
        guard let result = res else { throw BridgeError(msg: "短信界面已打开或无法显示") }
        if result == .failed { throw BridgeError(msg: "短信发送失败") }
        return ["sent": result == .sent, "presented": true, "to": to.joined(separator: ",")]
    }
    static func topController() -> UIViewController? {
        let scenes = UIApplication.shared.connectedScenes.compactMap { $0 as? UIWindowScene }
        let win = scenes.flatMap { $0.windows }.first { $0.isKeyWindow } ?? scenes.first?.windows.first
        var top = win?.rootViewController
        while let p = top?.presentedViewController { top = p }
        return top
    }

    // MARK: Contacts
    private func contactsSearch(_ a: [String: Any]) async throws -> [String: Any] {
        guard try await contacts.requestAccess(for: .contacts) else { throw BridgeError(msg: "没有通讯录权限") }
        let q = (a["query"] as? String ?? "").trimmingCharacters(in: .whitespaces)
        let limit = a["limit"] as? Int ?? 20
        let keys: [CNKeyDescriptor] = [CNContactGivenNameKey, CNContactFamilyNameKey, CNContactOrganizationNameKey,
                                       CNContactPhoneNumbersKey, CNContactEmailAddressesKey] as [CNKeyDescriptor]
        var found: [CNContact] = []
        if q.rangeOfCharacter(from: .decimalDigits) != nil && q.filter(\.isNumber).count >= 3 {
            found = (try? contacts.unifiedContacts(matching: CNContact.predicateForContacts(matching: CNPhoneNumber(stringValue: q)), keysToFetch: keys)) ?? []
        } else if q.contains("@") {
            found = (try? contacts.unifiedContacts(matching: CNContact.predicateForContacts(matchingEmailAddress: q), keysToFetch: keys)) ?? []
        } else {
            found = (try? contacts.unifiedContacts(matching: CNContact.predicateForContacts(matchingName: q), keysToFetch: keys)) ?? []
        }
        return ["contacts": found.prefix(limit).map { c in
            ["name": "\(c.familyName)\(c.givenName)".isEmpty ? c.organizationName : "\(c.familyName)\(c.givenName)",
             "org": c.organizationName, "phones": c.phoneNumbers.map { $0.value.stringValue },
             "emails": c.emailAddresses.map { $0.value as String }] as [String: Any] }]
    }

    // MARK: HealthKit
    private var readTypes: Set<HKObjectType> {
        var s: Set<HKObjectType> = [HKObjectType.workoutType()]
        if let t = HKObjectType.quantityType(forIdentifier: .stepCount) { s.insert(t) }
        if let t = HKObjectType.quantityType(forIdentifier: .heartRate) { s.insert(t) }
        if let t = HKObjectType.categoryType(forIdentifier: .sleepAnalysis) { s.insert(t) }
        if let t = HKObjectType.quantityType(forIdentifier: .activeEnergyBurned) { s.insert(t) }
        if let t = HKObjectType.quantityType(forIdentifier: .restingHeartRate) { s.insert(t) }
        if let t = HKObjectType.quantityType(forIdentifier: .heartRateVariabilitySDNN) { s.insert(t) }
        return s
    }
    /// health_read kinds this build answers; sent in hello so the server asks only for these.
    static let healthKinds = ["steps", "heart_rate", "sleep", "workouts", "active_energy", "resting_heart_rate", "hrv"]
    private var writeTypes: Set<HKSampleType> {
        var s: Set<HKSampleType> = []
        if let t = HKObjectType.quantityType(forIdentifier: .dietaryWater) { s.insert(t) }
        if let t = HKObjectType.quantityType(forIdentifier: .bodyMass) { s.insert(t) }
        if let t = HKObjectType.categoryType(forIdentifier: .mindfulSession) { s.insert(t) }
        return s
    }
    private func healthAccess() async throws {
        guard HKHealthStore.isHealthDataAvailable() else { throw BridgeError(msg: "这台设备没有健康数据") }
        try await health.requestAuthorization(toShare: enabled("health.write") ? writeTypes : [], read: readTypes)
    }
    private func samples(_ type: HKSampleType, _ start: Date, _ end: Date, limit: Int = 500) async throws -> [HKSample] {
        try await withCheckedThrowingContinuation { c in
            let q = HKSampleQuery(sampleType: type, predicate: HKQuery.predicateForSamples(withStart: start, end: end),
                                  limit: limit, sortDescriptors: [NSSortDescriptor(key: HKSampleSortIdentifierStartDate, ascending: true)]) { _, r, e in
                if let e = e { c.resume(throwing: e) } else { c.resume(returning: r ?? []) }
            }
            health.execute(q)
        }
    }
    /// One HKStatisticsQuery over start–end; nil when HealthKit has no samples (errorNoData), not an error.
    private func statistics(_ id: HKQuantityTypeIdentifier, _ start: Date, _ end: Date,
                            _ options: HKStatisticsOptions) async throws -> HKStatistics? {
        guard let t = HKQuantityType.quantityType(forIdentifier: id) else { return nil }
        return try await withCheckedThrowingContinuation { c in
            let q = HKStatisticsQuery(quantityType: t, quantitySamplePredicate: HKQuery.predicateForSamples(withStart: start, end: end),
                                      options: options) { _, s, e in
                if let e = e as? HKError, e.code == .errorNoData { c.resume(returning: nil) }
                else if let e = e { c.resume(throwing: e) }
                else { c.resume(returning: s) }
            }
            health.execute(q)
        }
    }
    private func healthRead(_ a: [String: Any]) async throws -> [String: Any] {
        try await healthAccess()
        let start = date(a["start"]) ?? Calendar.current.startOfDay(for: Date()), end = date(a["end"]) ?? Date()
        switch a["kind"] as? String ?? "steps" {
        case "steps":
            let total = try await statistics(.stepCount, start, end, .cumulativeSum)?.sumQuantity()?.doubleValue(for: .count()) ?? 0
            return ["kind": "steps", "start": iso(start), "end": iso(end), "steps": Int(total)]
        case "active_energy":   // a sum, so no samples = 0 kcal (same as steps)
            let kcal = try await statistics(.activeEnergyBurned, start, end, .cumulativeSum)?.sumQuantity()?.doubleValue(for: .kilocalorie()) ?? 0
            return ["kind": "active_energy", "start": iso(start), "end": iso(end), "kcal": Int(kcal.rounded())]
        case "resting_heart_rate":   // an average: no samples = null, not 0
            let bpm = try await statistics(.restingHeartRate, start, end, .discreteAverage)?.averageQuantity()?
                .doubleValue(for: HKUnit.count().unitDivided(by: .minute()))
            return ["kind": "resting_heart_rate", "start": iso(start), "end": iso(end), "bpm": bpm.map { (($0 * 10).rounded() / 10) as Any } ?? NSNull()]
        case "hrv":   // SDNN average in ms: no samples = null
            let ms = try await statistics(.heartRateVariabilitySDNN, start, end, .discreteAverage)?.averageQuantity()?
                .doubleValue(for: HKUnit.secondUnit(with: .milli))
            return ["kind": "hrv", "start": iso(start), "end": iso(end), "ms": ms.map { (($0 * 10).rounded() / 10) as Any } ?? NSNull()]
        case "heart_rate":
            guard let t = HKQuantityType.quantityType(forIdentifier: .heartRate) else { break }
            let unit = HKUnit.count().unitDivided(by: .minute())
            let s = try await samples(t, start, end).compactMap { $0 as? HKQuantitySample }
            let v = s.map { $0.quantity.doubleValue(for: unit) }
            return ["kind": "heart_rate", "count": v.count, "min": v.min() ?? 0, "max": v.max() ?? 0,
                    "avg": v.isEmpty ? 0 : v.reduce(0, +) / Double(v.count),
                    "recent": s.suffix(20).map { ["at": iso($0.startDate), "bpm": Int($0.quantity.doubleValue(for: unit))] as [String: Any] }]
        case "sleep":
            guard let t = HKCategoryType.categoryType(forIdentifier: .sleepAnalysis) else { break }
            let s = try await samples(t, start, end).compactMap { $0 as? HKCategorySample }
            let asleep = s.filter { $0.value != HKCategoryValueSleepAnalysis.inBed.rawValue && $0.value != HKCategoryValueSleepAnalysis.awake.rawValue }
            let mins = asleep.reduce(0.0) { $0 + $1.endDate.timeIntervalSince($1.startDate) } / 60
            return ["kind": "sleep", "asleep_minutes": Int(mins), "segments": s.suffix(60).map { ["start": iso($0.startDate), "end": iso($0.endDate), "value": $0.value] as [String: Any] }]
        case "workouts":
            let s = try await samples(HKObjectType.workoutType(), start, end, limit: 50).compactMap { $0 as? HKWorkout }
            return ["kind": "workouts", "workouts": s.map { w in
                ["start": iso(w.startDate), "minutes": Int(w.duration / 60), "type": Int(w.workoutActivityType.rawValue),
                 "kcal": Int(w.totalEnergyBurned?.doubleValue(for: .kilocalorie()) ?? 0),
                 "meters": Int(w.totalDistance?.doubleValue(for: .meter()) ?? 0)] as [String: Any] }]
        default: break
        }
        throw BridgeError(msg: "不支持的健康数据类型")
    }
    private func healthWrite(_ a: [String: Any]) async throws -> [String: Any] {
        try await healthAccess()
        let at = date(a["at"]) ?? Date()
        let v = (a["value"] as? Double) ?? Double(a["value"] as? Int ?? 0)
        let sample: HKSample
        switch a["kind"] as? String ?? "" {
        case "water":
            guard let t = HKQuantityType.quantityType(forIdentifier: .dietaryWater), v > 0, v < 5000 else { throw BridgeError(msg: "饮水量应在 0–5000 ml") }
            sample = HKQuantitySample(type: t, quantity: HKQuantity(unit: .literUnit(with: .milli), doubleValue: v), start: at, end: at)
        case "weight":
            guard let t = HKQuantityType.quantityType(forIdentifier: .bodyMass), v > 2, v < 400 else { throw BridgeError(msg: "体重应在 2–400 kg") }
            sample = HKQuantitySample(type: t, quantity: HKQuantity(unit: .gramUnit(with: .kilo), doubleValue: v), start: at, end: at)
        case "mindful":
            guard let t = HKCategoryType.categoryType(forIdentifier: .mindfulSession), v > 0, v <= 240 else { throw BridgeError(msg: "正念 1–240 分钟") }
            sample = HKCategorySample(type: t, value: HKCategoryValue.notApplicable.rawValue, start: at, end: at.addingTimeInterval(v * 60))
        default: throw BridgeError(msg: "只能写入 water / weight / mindful")
        }
        try await health.save(sample)
        return ["saved": true, "kind": a["kind"] as? String ?? "", "value": v]
    }

    // MARK: CoreLocation
    private func ensureLocMgr() {   // always called on the main thread
        if locMgr == nil { let m = CLLocationManager(); m.delegate = self; m.desiredAccuracy = kCLLocationAccuracyHundredMeters; locMgr = m }
    }
    private func locationGet() async throws -> [String: Any] {
        let loc: CLLocation = try await withCheckedThrowingContinuation { c in
            DispatchQueue.main.async {
                self.ensureLocMgr()
                self.locWait.append(c)
                let st = self.locMgr!.authorizationStatus
                if st == .notDetermined { self.locMgr!.requestWhenInUseAuthorization() }
                else if st == .denied || st == .restricted {
                    self.locWait.forEach { $0.resume(throwing: BridgeError(msg: "没有定位权限")) }; self.locWait = []
                } else { self.locMgr!.requestLocation() }
            }
        }
        var out: [String: Any] = ["lat": loc.coordinate.latitude, "lng": loc.coordinate.longitude,
                                  "accuracy_m": loc.horizontalAccuracy, "at": iso(loc.timestamp)]
        if let p = try? await CLGeocoder().reverseGeocodeLocation(loc).first {
            out["address"] = [p.administrativeArea, p.locality, p.subLocality, p.thoroughfare, p.name].compactMap { $0 }.joined(separator: " ")
        }
        return out
    }

    // MARK: AlarmKit (iOS 26+, build with -D AIW_ALARMKIT; needs NSAlarmKitUsageDescription)
    private func alarmAccess() async throws -> Bool {
        #if AIW_ALARMKIT && canImport(AlarmKit)
        if #available(iOS 26.0, *) {
            let st = try await AlarmManager.shared.requestAuthorization()
            return st == .authorized
        }
        #endif
        return false
    }
    private func alarmSet(_ a: [String: Any]) async throws -> [String: Any] {
        #if AIW_ALARMKIT && canImport(AlarmKit)
        if #available(iOS 26.0, *) {
            guard try await alarmAccess() else { throw BridgeError(msg: "没有闹钟权限（设置 › AIW › 闹钟）") }
            let ts = a["time"] as? String ?? ""
            var fire = date(ts)
            if fire == nil, let m = ts.range(of: #"^(\d{1,2}):(\d{2})$"#, options: .regularExpression).map({ String(ts[$0]) }) {
                let p = m.split(separator: ":").compactMap { Int($0) }
                var dc = Calendar.current.dateComponents([.year, .month, .day], from: Date()); dc.hour = p[0]; dc.minute = p[1]
                fire = Calendar.current.date(from: dc).map { $0 < Date() ? $0.addingTimeInterval(86400) : $0 }
            }
            guard let at = fire else { throw BridgeError(msg: "time 要是 HH:MM 或 ISO 时间") }
            let title = (a["label"] as? String).flatMap { $0.isEmpty ? nil : $0 } ?? "aiw 闹钟"
            let alert = AlarmPresentation.Alert(title: LocalizedStringResource(stringLiteral: title),
                                                stopButton: AlarmButton(text: "停止", textColor: .white, systemImageName: "stop.circle"))
            let attrs = AlarmAttributes<AiwAlarmMeta>(presentation: AlarmPresentation(alert: alert), metadata: AiwAlarmMeta(), tintColor: .orange)
            let id = UUID()
            _ = try await AlarmManager.shared.schedule(id: id, configuration: .alarm(schedule: .fixed(at), attributes: attrs))
            return ["scheduled": true, "id": id.uuidString, "at": iso(at)]
        }
        #endif
        throw BridgeError(msg: alarmKitAvailable ? "闹钟设置失败" : "这台手机或这个安装包不支持 AlarmKit（需要 iOS 26+ 且用 AIW_ALARMKIT 编译、带闹钟权限）")
    }

    // MARK: Shortcuts (URL scheme; the shortcut's output is not returned)
    private func shortcutRun(_ a: [String: Any]) async throws -> [String: Any] {
        guard let name = a["name"] as? String, !name.isEmpty else { throw BridgeError(msg: "缺少快捷指令名称") }
        var c = URLComponents(string: "shortcuts://run-shortcut")!
        c.queryItems = [URLQueryItem(name: "name", value: name)]
        if let t = a["input"] as? String, !t.isEmpty { c.queryItems! += [URLQueryItem(name: "input", value: "text"), URLQueryItem(name: "text", value: t)] }
        guard let u = c.url else { throw BridgeError(msg: "名称无效") }
        let ok = await MainActor.run { UIApplication.shared.applicationState == .active }
        guard ok else { throw BridgeError(msg: "App 不在前台，不能打开快捷指令") }
        let opened: Bool = await withCheckedContinuation { cc in DispatchQueue.main.async { UIApplication.shared.open(u) { cc.resume(returning: $0) } } }
        if !opened { throw BridgeError(msg: "打不开快捷指令 App") }
        return ["launched": true, "name": name, "note": "快捷指令已启动，它的输出不会返回给 Agent"]
    }
}

#if AIW_ALARMKIT && canImport(AlarmKit)
@available(iOS 26.0, *)
struct AiwAlarmMeta: AlarmMetadata {}
#endif

extension DeviceBridge: MFMessageComposeViewControllerDelegate {
    func messageComposeViewController(_ controller: MFMessageComposeViewController, didFinishWith result: MessageComposeResult) {
        controller.dismiss(animated: true)
        let w = smsWait; smsWait = nil
        w?.resume(returning: result)
    }
}

extension DeviceBridge: CLLocationManagerDelegate {
    func locationManager(_ m: CLLocationManager, didUpdateLocations locs: [CLLocation]) {
        guard let l = locs.last else { return }
        locWait.forEach { $0.resume(returning: l) }; locWait = []
    }
    func locationManager(_ m: CLLocationManager, didFailWithError e: Error) {
        locWait.forEach { $0.resume(throwing: e) }; locWait = []
    }
    func locationManagerDidChangeAuthorization(_ m: CLLocationManager) {
        guard !locWait.isEmpty else { return }
        switch m.authorizationStatus {
        case .authorizedWhenInUse, .authorizedAlways: m.requestLocation()
        case .denied, .restricted: locWait.forEach { $0.resume(throwing: BridgeError(msg: "没有定位权限")) }; locWait = []
        default: break
        }
    }
}

/// 设置 › 设备能力: which phone features the agent may use. Off by default; switching one on asks iOS for permission.
struct DeviceCapsView: View {
    @ObservedObject var bridge = DeviceBridge.shared
    @State private var tick = 0
    var body: some View {
        Form {
            Section(footer: Text(bridge.online ? "已连上服务器，Agent 可以调用下面打开的能力" : (bridge.lastError.isEmpty ? "打开任意一项后连接；App 在后台时调用会排队，推送提醒你打开 App" : "未连接：\(bridge.lastError)"))) {
                HStack { Text("状态"); Spacer(); Text(bridge.online ? "在线" : "离线").foregroundStyle(bridge.online ? .green : .secondary) }
                if !bridge.lastCall.isEmpty { LabeledContent("最近一次", value: bridge.lastCall) }
            }
            Section(header: Text("允许 Agent 使用"), footer: Text("新建日程、提醒事项、写健康、设闹钟、运行快捷指令前，都会先弹确认卡片（网页或手机上都能点）。")) {
                ForEach(DeviceBridge.caps, id: \.0) { cap in
                    Toggle(cap.1, isOn: Binding(get: { _ = tick; return bridge.enabled(cap.0) },
                                                set: { bridge.setEnabled(cap.0, $0); tick += 1; bridge.start() }))
                        .disabled(cap.0 == "alarm.write" && !bridge.alarmKitAvailable)
                }
            }
            Section(header: Text("语音唤醒").textCase(nil),
                    footer: Text("「嘿 Siri，叫球球」锁屏自动解锁直进语音通话（不常驻麦克风，省电高安全）")) {
                NavigationLink { SiriWakeSettingsView() } label: {
                    Label("Siri 唤醒球球", systemImage: "waveform.circle")
                }
            }
            if UIControl.shared.available {   // v4.0.7
                Section(header: Text("控制 iPhone 界面（巨魔）"), footer: Text("需要 iOS 14–17.0 + 巨魔（TrollStore）安装，不用电脑激活。打开后 Agent 能读其他 App 的控件、点击/输入/滑动、打开 App、截屏；操作时会占用前台。点击/输入/滑动/打开 App 前都会先弹确认卡（可在网页 设置 › 进阶 里改成本任务内确认一次）。用来自动操作微信等 App 有被风控/封号的风险，请自行判断。打开后 aiw 在后台保持连接（静音音频保活）；重启手机后打开一次 aiw 即恢复。")) {
                    let st = UIControl.shared
                    LabeledContent("巨魔安装", value: st.isTrollStore ? "是" : "否")
                    LabeledContent("触控/按键权限", value: st.hasHIDEntitlement ? "有" : "无")
                    LabeledContent("控件树权限", value: st.hasAXEntitlement ? "有" : "无")
                    LabeledContent("截屏权限", value: st.hasCaptureEntitlement ? "有" : "无")
                }
                IPhoneAutoApproveSection()
                RealtimeScreenControlSection()
                UIControlSelfTestSection()
                UIControlCacheSection()
                PhoneControlSection()
                AutoUnlockEntrySection()   // v4.0.23 (PhoneEntries.swift)
                PhoneSafetyNoteSection()
            }
        }
        .navigationTitle("设备能力").navigationBarTitleDisplayMode(.inline)
    }
}

/// v4.0.17 「iPhone 操作直接放行（不弹确认）」: server kv models.iphone_auto_approve = off | safe | all (default off).
/// iPhone tasks and tasks a voice call started run their iPhone steps without the confirm card; safe keeps the card for
/// dialing / SMS / deleting / cache cleaning, taps on 支付·转账·删除 buttons and PIN-like input.
struct IPhoneAutoApproveSection: View {
    @State private var mode = "off"
    @State private var loaded = false
    @State private var saving = false
    @State private var err = ""
    static let options: [(String, String)] = [("off", "关闭（按确认方式弹卡）"), ("safe", "仅中低风险放行"), ("all", "全部放行")]
    var body: some View {
        Section(header: Text("iPhone 操作直接放行（不弹确认）"),
                footer: Text(err.isEmpty ? "开启后，iPhone 任务和语音通话里让 aiw 操作手机时直接执行，不再弹确认卡（时间线上仍有记录）。「仅中低风险放行」时，拨号/发短信/删除/清缓存、点到支付·转账·删除类按钮、输入疑似支付密码仍会确认。默认关闭。" : err)) {
            Picker("放行范围", selection: Binding(get: { mode }, set: { v in Task { await save(v) } })) {
                ForEach(Self.options, id: \.0) { o in Text(o.1).tag(o.0) }
            }
            .disabled(!loaded || saving)
        }
        .task { await load() }
    }
    func load() async {
        do {
            let m = try await API.shared.obj("GET", "/api/settings/models")
            let v = m.s("iphone_auto_approve")
            await MainActor.run { mode = ["safe", "all"].contains(v) ? v : "off"; loaded = true; err = "" }
        } catch {
            await MainActor.run { err = "读不到服务器设置：" + error.localizedDescription }
        }
    }
    func save(_ v: String) async {
        let before = mode
        await MainActor.run { mode = v; saving = true }
        do {
            let m = try await API.shared.obj("PATCH", "/api/settings/models", ["iphone_auto_approve": v])
            let got = m.s("iphone_auto_approve")
            await MainActor.run { mode = ["safe", "all"].contains(got) ? got : "off"; saving = false; err = "" }
        } catch {
            await MainActor.run { mode = before; saving = false; err = "没能保存：" + error.localizedDescription }
        }
    }
}

/// v4.0.48 「通话中控制屏幕」 (aiw 版 Skydive) and 「我的 Mac」 switches, the same server kv the web settings write:
/// models.omni_screen_control on|off (default off), omni_screen_fps / omni_screen_mac_fps (frames a second, ≤ 2),
/// omni_screen_minutes (screen video per call), mac_control on|off (default on).
struct RealtimeScreenControlSection: View {
    @State private var on = false
    @State private var macOn = true
    @State private var fps = "1"
    @State private var macFps = "1.5"
    @State private var minutes = "10"
    @State private var timezone = "auto"
    @State private var loaded = false
    @State private var saving = false
    @State private var err = ""
    static let fpsOptions = ["0.5", "1", "2"]
    static let macFpsOptions = ["1", "1.5", "2"]
    static let minuteOptions = ["5", "10", "20", "30"]
    static let tzOptions: [(String, String)] = [
        ("auto", "自动跟随手机（\(TimeZone.current.identifier)）"),
        ("Asia/Shanghai", "中国标准时间（Asia/Shanghai）"),
        ("Asia/Hong_Kong", "香港（Asia/Hong_Kong）"),
        ("Asia/Tokyo", "东京（Asia/Tokyo）"),
        ("Asia/Singapore", "新加坡（Asia/Singapore）"),
        ("Europe/London", "伦敦（Europe/London）"),
        ("America/Los_Angeles", "美西（America/Los_Angeles）"),
        ("America/New_York", "美东（America/New_York）"),
    ]
    var body: some View {
        Section(header: Text("通话与屏幕控制"),
                footer: Text(err.isEmpty ? "开启后，语音/视频通话里让 aiw 操作 iPhone 或 Mac 时，通话模型会实时看到那台设备的屏幕并直接点按、输入，可以边说边做；说「停」「不对」立即中断。发送、提交、付款前仍会先问你。通话时区用于早中晚问候与报时。" : err)) {
            Picker("通话时区", selection: Binding(get: { timezone }, set: { v in Task { await save(["omni_timezone": v == "auto" ? "" : v]) } })) {
                ForEach(Self.tzOptions, id: \.0) { Text($0.1).tag($0.0) }
            }
            Toggle("通话中控制屏幕", isOn: Binding(get: { on }, set: { v in Task { await save(["omni_screen_control": v ? "on" : "off"]) } }))
            if on {
                Picker("iPhone 画面（帧/秒）", selection: Binding(get: { fps }, set: { v in Task { await save(["omni_screen_fps": v]) } })) {
                    ForEach(Self.fpsOptions, id: \.self) { Text($0).tag($0) }
                }
                Picker("Mac 画面（帧/秒）", selection: Binding(get: { macFps }, set: { v in Task { await save(["omni_screen_mac_fps": v]) } })) {
                    ForEach(Self.macFpsOptions, id: \.self) { Text($0).tag($0) }
                }
                Picker("每通电话画面时长", selection: Binding(get: { minutes }, set: { v in Task { await save(["omni_screen_minutes": v]) } })) {
                    ForEach(Self.minuteOptions, id: \.self) { Text("\($0) 分钟").tag($0) }
                }
            }
            Toggle("允许控制我的 Mac", isOn: Binding(get: { macOn }, set: { v in Task { await save(["mac_control": v ? "on" : "off"]) } }))
        }
        .disabled(!loaded || saving)
        .task { await load() }
    }
    private static func num(_ v: String, _ opts: [String], _ dflt: String) -> String {
        guard let d = Double(v) else { return dflt }
        return opts.min(by: { abs((Double($0) ?? 0) - d) < abs((Double($1) ?? 0) - d) }) ?? dflt
    }
    private func apply(_ m: [String: Any]) {
        on = m.s("omni_screen_control") == "on"
        macOn = m.s("mac_control") != "off"
        fps = Self.num(m.s("omni_screen_fps"), Self.fpsOptions, "1")
        macFps = Self.num(m.s("omni_screen_mac_fps"), Self.macFpsOptions, "1.5")
        minutes = Self.num(m.s("omni_screen_minutes"), Self.minuteOptions, "10")
        let tz = m.s("omni_timezone").trimmingCharacters(in: .whitespacesAndNewlines)
        timezone = tz.isEmpty ? "auto" : tz
    }
    func load() async {
        do {
            let m = try await API.shared.obj("GET", "/api/settings/models")
            await MainActor.run { apply(m); loaded = true; err = "" }
        } catch {
            await MainActor.run { err = "读不到服务器设置：" + error.localizedDescription }
        }
    }
    func save(_ patch: [String: String]) async {
        await MainActor.run { saving = true }
        do {
            let m = try await API.shared.obj("PATCH", "/api/settings/models", patch)
            // a server older than 4.0.48 answers 200 but drops keys it does not know, so the switch would snap back
            let dropped = patch.keys.contains { m[$0] == nil || m[$0] is NSNull }
            await MainActor.run {
                apply(m); saving = false
                err = dropped ? "服务器还不认识这个设置：需要把 aiw 服务端升级到 4.0.48 后才能打开。" : ""
            }
        } catch {
            await MainActor.run { saving = false; err = "没能保存：" + error.localizedDescription }
        }
    }
}

/// v4.0.9 设置 › 设备能力 › 界面控制自检: injects a tap / a drag on aiw's own test window, AX-presses the button, opens
/// 设置 and comes back, takes a screenshot and reads the tree; every item ✓/✗ with the raw error, one tap to copy.
struct UIControlSelfTestSection: View {
    @State private var running = false
    @State private var result: [String: Any] = [:]
    @State private var copied = false
    var body: some View {
        Section(header: Text("界面控制自检"), footer: Text("aiw 在前台时运行：会在 aiw 上弹出测试按钮和滑动区并自动注入点击/滑动，再打开「设置」后回来、截图、读控件树。约 10 秒，期间不要触摸屏幕。结果同时发给服务器，可以一键复制发给开发者。")) {
            Button(running ? "自检中…" : "运行界面控制自检") {
                running = true; copied = false
                Task {
                    let r = await UIControl.shared.selfTest()
                    DeviceBridge.shared.sendSelfTest(r)
                    await MainActor.run { result = r; running = false }
                }
            }.disabled(running)
            if let items = result["items"] as? [[String: Any]] {
                ForEach(Array(items.enumerated()), id: \.offset) { _, it in
                    VStack(alignment: .leading, spacing: 2) {
                        Text("\((it["ok"] as? Bool == true) ? "✓" : "✗") \(it["name"] as? String ?? "")")
                            .foregroundStyle((it["ok"] as? Bool == true) ? Color.green : Color.red)
                        Text(it["detail"] as? String ?? "").font(.caption).foregroundStyle(.secondary).textSelection(.enabled)
                    }
                }
                Button(copied ? "已复制" : "复制诊断结果") {
                    var text = result["text"] as? String ?? ""
                    if let d = try? JSONSerialization.data(withJSONObject: result, options: [.prettyPrinted, .sortedKeys]),
                       let s = String(data: d, encoding: .utf8) { text += "\n\n" + s }
                    UIPasteboard.general.string = text
                    copied = true
                }
            }
        }
    }
}

/// v4.0.11 设置 › 设备能力 › 系统与应用缓存清理（巨魔 root helper）
struct UIControlCacheSection: View {
    @State private var scanning = false
    @State private var cleaning = false
    @State private var totalText = ""
    @State private var items: [[String: Any]] = []
    @State private var note = ""
    @State private var err = ""
    @State private var confirmAll = false

    var body: some View {
        Section(header: Text("系统与应用缓存（巨魔）"),
                footer: Text("通过独立辅助程序扫描各 App 的 Library/Caches、tmp 与系统诊断日志，绝不触碰聊天记录、文档和登录态。也可在聊天里直接让 AIW 扫描和清理手机缓存。")) {
            Button(scanning ? "扫描中…" : "扫描系统与应用缓存") {
                Task { await scan() }
            }.disabled(scanning || cleaning)
            if !totalText.isEmpty {
                LabeledContent("可清理总计", value: totalText)
                if !items.isEmpty {
                    Button(cleaning ? "清理中…" : "一键清理全部安全缓存", role: .destructive) {
                        confirmAll = true
                    }.disabled(scanning || cleaning)
                }
            }
            if !note.isEmpty {
                Text(note).font(.caption).foregroundStyle(.green)
            }
            if !err.isEmpty {
                Text(err).font(.caption).foregroundStyle(.red)
            }
            ForEach(Array(items.prefix(20).enumerated()), id: \.offset) { _, it in
                let id = it["id"] as? String ?? ""
                let name = it["name"] as? String ?? id
                let sz = it["size_text"] as? String ?? ""
                HStack {
                    VStack(alignment: .leading, spacing: 2) {
                        Text(name).font(.subheadline).lineLimit(1)
                        Text(id).font(.caption2).foregroundStyle(.secondary).lineLimit(1)
                    }
                    Spacer()
                    Text(sz).font(.caption.monospacedDigit()).foregroundStyle(.secondary)
                    Button("清理") {
                        Task { await cleanOne(id) }
                    }
                    .font(.caption.weight(.semibold))
                    .buttonStyle(.bordered)
                    .disabled(scanning || cleaning)
                }
            }
        }
        .confirmationDialog("清理全部安全缓存？", isPresented: $confirmAll, titleVisibility: .visible) {
            Button("确认清理（\(totalText)）", role: .destructive) {
                Task { await cleanAll() }
            }
        } message: {
            Text("只清理各 App 的 Caches/tmp 和系统崩溃日志/临时文件，不删除聊天记录和登录信息。")
        }
    }

    @MainActor func scan() async {
        scanning = true; err = ""; note = ""
        let r = await UIControl.shared.cacheScan()
        scanning = false
        if r["ok"] as? Bool == true {
            totalText = (r["total_text"] as? String) ?? ""
            items = (r["items"] as? [[String: Any]]) ?? []
            if items.isEmpty { note = "目前没有明显可清理的缓存" }
        } else {
            err = (r["error"] as? String) ?? "扫描失败"
        }
    }

    @MainActor func cleanOne(_ id: String) async {
        cleaning = true; err = ""; note = ""
        let r = await UIControl.shared.cacheClean(ids: [id], all: false)
        cleaning = false
        if r["ok"] as? Bool == true {
            note = "已释放 \((r["freed_text"] as? String) ?? "0 B")"
            await scan()
        } else {
            err = (r["error"] as? String) ?? "清理失败"
        }
    }

    @MainActor func cleanAll() async {
        cleaning = true; err = ""; note = ""
        let r = await UIControl.shared.cacheClean(ids: [], all: true)
        cleaning = false
        if r["ok"] as? Bool == true {
            note = "已一键释放 \((r["freed_text"] as? String) ?? "0 B")"
            await scan()
        } else {
            err = (r["error"] as? String) ?? "清理失败"
        }
    }
}
