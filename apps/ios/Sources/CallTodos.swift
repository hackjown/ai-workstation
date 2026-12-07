import Foundation
import EventKit
import UserNotifications

/// v4.0.29 对方要你做的事: a call's to-dos for me (owner me / both) can go to iOS 提醒事项 - ONLY when the user taps
/// 「加入提醒事项」/「全部加入」 in the call's detail page. Nothing is ever added on its own.
/// When a new summary has such to-dos, a local notification (settings 「通话待办提醒」, default on, and only when
/// notifications are allowed) says so and opens that call's detail page (aiw://callrec/<id>).
final class CallTodos: ObservableObject {
    static let shared = CallTodos()
    private let store = EKEventStore()
    @Published var notifyOn: Bool = UserDefaults.standard.object(forKey: "callrec.todoNotify") as? Bool ?? true
    /// "<record id>|<todo hash>" of the to-dos already added (so the button shows 已加入)
    @Published private(set) var added: Set<String> = Set(UserDefaults.standard.stringArray(forKey: "callrec.todo.added") ?? [])
    private var notified: Set<String> = Set(UserDefaults.standard.stringArray(forKey: "callrec.todo.notified") ?? [])

    func setNotify(_ v: Bool) { notifyOn = v; UserDefaults.standard.set(v, forKey: "callrec.todoNotify") }

    static func key(_ rid: String, _ hash: String) -> String { rid + "|" + hash }
    func isAdded(_ rid: String, _ hash: String) -> Bool { added.contains(CallTodos.key(rid, hash)) }
    private func markAdded(_ rid: String, _ hash: String) {
        added.insert(CallTodos.key(rid, hash))
        UserDefaults.standard.set(Array(added.suffix(2000)), forKey: "callrec.todo.added")
    }

    /// to-dos the user is asked to do (owner me / both)
    static func mine(_ items: [JSON]) -> [JSON] { items.filter { ["me", "both"].contains($0.s("owner")) || $0.s("owner").isEmpty } }

    enum Failure: LocalizedError {
        case denied, noList
        var errorDescription: String? {
            switch self {
            case .denied: return "没有提醒事项权限（设置 › 隐私与安全性 › 提醒事项 › AIW）"
            case .noList: return "没有可用的提醒事项列表"
            }
        }
    }

    private func access() async throws -> Bool {
        if #available(iOS 17.0, *) { return try await store.requestFullAccessToReminders() }
        return try await store.requestAccess(to: .reminder)
    }

    /// "2026-12-08" / "2026-12-08T15:00" -> due date components (time only when given)
    static func due(_ s: String) -> DateComponents? {
        let parts = s.replacingOccurrences(of: "T", with: " ").split(separator: " ")
        guard let d = parts.first else { return nil }
        let ymd = d.split(separator: "-").compactMap { Int($0) }
        guard ymd.count == 3 else { return nil }
        var c = DateComponents(calendar: Calendar.current, year: ymd[0], month: ymd[1], day: ymd[2])
        if parts.count > 1 {
            let hm = parts[1].split(separator: ":").compactMap { Int($0) }
            if hm.count >= 2 { c.hour = hm[0]; c.minute = hm[1] }
        }
        return c
    }

    /// one to-do -> a reminder in the default list (title = the to-do, notes = which call). The user tapped for it.
    @MainActor func add(recordId rid: String, item: JSON, contact: String, when: Double) async throws {
        guard try await access() else { throw Failure.denied }
        guard let cal = store.defaultCalendarForNewReminders() else { throw Failure.noList }
        let r = EKReminder(eventStore: store)
        r.calendar = cal
        r.title = item.s("text")
        let f = DateFormatter(); f.dateFormat = "M月d日 HH:mm"
        r.notes = "来自与\(contact)的通话 \(when > 0 ? f.string(from: Date(timeIntervalSince1970: when)) : "")"
        if let c = CallTodos.due(item.s("due")) { r.dueDateComponents = c }
        try store.save(r, commit: true)
        markAdded(rid, item.s("hash"))
    }

    /// 全部加入: every to-do of mine not added yet -> (added, first error)
    @MainActor func addAll(recordId rid: String, items: [JSON], contact: String, when: Double) async -> (Int, String) {
        var n = 0
        for it in CallTodos.mine(items) where !isAdded(rid, it.s("hash")) {
            do { try await add(recordId: rid, item: it, contact: contact, when: when); n += 1 }
            catch { return (n, error.localizedDescription) }
        }
        return (n, "")
    }

    /// after a call's summary is saved: 「<联系人>让你：<第一条>… 共N条，点开加入提醒事项」, once per record
    func notifyIfNeeded(recordId rid: String) async {
        guard notifyOn, !rid.isEmpty, !notified.contains(rid) else { return }
        guard let r = try? await API.shared.obj("GET", "/api/callrec/items/\(rid)") else { return }
        let mine = CallTodos.mine(r.a("todo_items")).filter { !isAdded(rid, $0.s("hash")) && !$0.b("legacy") }
        guard !mine.isEmpty else { return }
        let settings = await UNUserNotificationCenter.current().notificationSettings()
        guard settings.authorizationStatus == .authorized || settings.authorizationStatus == .provisional else { return }
        notified.insert(rid)
        UserDefaults.standard.set(Array(notified.suffix(500)), forKey: "callrec.todo.notified")
        let who = r.s("contact_label").isEmpty ? "对方" : r.s("contact_label")
        let first = mine[0].s("text")
        let c = UNMutableNotificationContent()
        c.title = "通话待办"
        c.body = "\(who)让你：\(first.count > 40 ? String(first.prefix(40)) + "…" : first)\(mine.count > 1 ? "… 共\(mine.count)条" : "")，点开加入提醒事项"
        c.sound = .default
        c.userInfo = ["deep": "callrec/\(rid)"]
        try? await UNUserNotificationCenter.current().add(UNNotificationRequest(identifier: "aiw.callrec.todo.\(rid)", content: c, trigger: nil))
    }
}
