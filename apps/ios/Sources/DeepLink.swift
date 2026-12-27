import SwiftUI
import UserNotifications

// iOS 3.8 deep links: a Bark push (url=aiw://…), an ntfy click, a local notification from /ws/events or any link opens
// Aiw on the item it is about. The server builds the path (services/api/aiw_api/notify.py deep_path):
//   aiw://task/<task id>                    the task detail page (its thread: computer on top, steps below)
//   aiw://takeover/<machine>?task=<task id> that task in takeover (no task: that computer's desktop, takeover)
//   aiw://monitor/<watch id>                追踪 with that price / page watch highlighted, 立即重试 on top
//   aiw://chat[?m=<message id>]             the home chat at the newest message, or scrolled to that message (v3.9.14)
//   aiw://calls                             the 通话记录 list (v4.0.42)
//   aiw://call[?video=1] / aiw://voice      open voice (default) or video call immediately (v4.0.11; Shortcuts / Back Tap / Action Button)
// aiw://import… stays the share extension's (Import.swift). A cold launch works the same way: onOpenURL (or the
// notification tap) stores the target here, and RootView takes it as soon as it is on screen (after sign-in).

enum DeepTarget: Equatable {
    case social(String, tab: String?)
    case task(String)
    case takeover(machine: String, task: String?)
    case monitor(String)
    case chat(message: String?)
    case bots(conv: String?, group: String?)
    case call(video: Bool)
    case callrec(String)
    case callrecs
    case translate(mode: String, target: String?)

    init?(_ url: URL) {
        guard url.scheme?.lowercased() == "aiw" else { return nil }
        // aiw://task/ID -> host "task", path "/ID"
        let host = (url.host ?? "").lowercased()
        let parts = url.path.split(separator: "/").map { String($0).removingPercentEncoding ?? String($0) }
        let q = URLComponents(url: url, resolvingAgainstBaseURL: false)?.queryItems ?? []
        func param(_ k: String) -> String? { q.first { $0.name == k }?.value.flatMap { $0.isEmpty ? nil : $0 } }
        switch host {
        case "task":
            guard let id = parts.first, !id.isEmpty else { return nil }
            self = .task(id)
        case "takeover":
            self = .takeover(machine: parts.first ?? "", task: param("task"))
        case "social":
            let id = parts.first ?? ""
            let okId = (id.count == 32 && id.allSatisfy({ $0.isHexDigit })) || ["xhs", "douyin", "wechat", ""].contains(id.lowercased())
            guard okId else { return nil }
            self = .social(id, tab: param("tab"))
        case "xhs":
            self = .social("xhs", tab: param("tab") ?? "inbox")
        case "monitor":
            guard let id = parts.first, !id.isEmpty else { return nil }
            self = .monitor(id)
        case "chat":
            self = .chat(message: param("m") ?? parts.first)
        case "bots", "bot":
            self = .bots(conv: param("c") ?? parts.first, group: param("g"))
        case "call":
            let v = (param("video") ?? parts.first ?? "").lowercased()
            self = .call(video: v == "1" || v == "true" || v == "video" || v == "yes")
        case "voice":
            self = .call(video: false)
        case "video":
            self = .call(video: true)
        case "callrec":
            if let id = parts.first, !id.isEmpty { self = .callrec(id) } else { self = .callrecs }
        case "calls", "callrecs":   // v4.0.42 通话记录 list (Shortcuts / 轻点背面)
            self = .callrecs
        case "translate":
            let m = (param("mode") ?? parts.first ?? "simultaneous").lowercased()
            self = .translate(mode: (m == "f2f" || m == "face_to_face") ? "face_to_face" : "simultaneous",
                              target: param("to") ?? param("target"))
        default:
            return nil
        }
    }
}

final class DeepLinks: ObservableObject {
    static let shared = DeepLinks()
    @Published var pending: DeepTarget?
    /// the watch 追踪 should highlight (set with .monitor, read by TrackingSheet)
    @Published var focusWatch: String?
    /// the engine conversation / group EngineSheet should open (aiw://bots?c=… or aiw://bots?g=…)
    @Published var focusEngineConv: String?
    @Published var focusEngineGroup: String?

    /// true when the URL was a deep link (else it is an import / file for ImportCenter)
    @discardableResult
    func handle(_ url: URL) -> Bool {
        // v3.9.28: aiw://open is the server's wake push for the phone fast path (it waits ~8 s): connect the device
        // bridge at once; the app just comes to the foreground
        if url.scheme?.lowercased() == "aiw", (url.host ?? "").lowercased() == "open" {
            DispatchQueue.main.async { DeviceBridge.shared.connectNow() }
            return true
        }
        guard let t = DeepTarget(url) else { return false }
        DispatchQueue.main.async { self.pending = t }
        return true
    }
    func take() -> DeepTarget? { let t = pending; pending = nil; return t }
}

extension Notification.Name {
    /// the home chat: leave 球球's briefing and jump to the newest message (aiw://chat)
    static let aiwShowChat = Notification.Name("aiwShowChat")
    /// v4.0.11: open voice or video call from deep link / Shortcuts / Home Screen Quick Action
    static let aiwOpenCall = Notification.Name("aiwOpenCall")
    /// v4.0.29: open Gemini 4 Live Translate (aiw://translate[?mode=f2f&to=en])
    static let aiwOpenTranslate = Notification.Name("aiwOpenTranslate")
}

/// A local notification (Hub, from /ws/events) carries the same path as the push: tapping it opens the item.
func deepURL(_ path: String) -> URL? { path.isEmpty ? nil : URL(string: "aiw://" + path) }
