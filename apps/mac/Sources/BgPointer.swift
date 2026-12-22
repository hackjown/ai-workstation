import AppKit
import CoreGraphics
import Foundation

/// v4.0.57 后台点击（不动鼠标）. A click is posted straight to the app that owns the window under the point, tagged with
/// that window, so the user's real pointer never moves. Technique from OpenSkydive
/// (https://github.com/Mars-CRM-Agent/OpenSkydive, MIT License, Copyright (c) 2026 OpenSkydive contributors,
/// native/Sources/OSDNative/Pointer/WindowEventPoster.swift): build the event with NSEvent.mouseEvent (windowNumber set,
/// location compensated by the main screen's height), take its cgEvent, set fields 91/92 (window under the pointer) and
/// the target pid, then postToPid. Fields 91/92 alone leave windowNumber 0 and AppKit drops the event.
/// Known limits (their measurements): Electron views, an inactive NSTextView and PencilKit / canvas views ignore it;
/// MacControl then falls back to a real click. Drag stays on the real pointer (canvases need a real drag); scroll goes
/// on the SkyLight route when it covers the window (v4.0.58, SkyLightScroll), since postToPid drops scrollWheel.
enum BgPointer {
    struct Target {
        let pid: pid_t
        let windowID: CGWindowID
        let bounds: CGRect   // global screen points, origin top-left
        let owner: String
    }

    private static let lock = NSLock()
    private static var eventCounter = 5000
    private static func nextEventNumber() -> Int {
        lock.lock(); defer { lock.unlock() }
        eventCounter += 1
        return eventCounter
    }

    /// The top window holding the point, from the on-screen window list (front to back), when it is a normal app window
    /// (layer 0). aiw's own windows are skipped. nil = none / not a normal window (the caller uses the real pointer).
    static func target(at p: CGPoint) -> Target? {
        guard let info = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID)
                as? [[String: Any]] else { return nil }
        let me = ProcessInfo.processInfo.processIdentifier
        for w in info {
            guard let pidN = w[kCGWindowOwnerPID as String] as? Int, pid_t(pidN) != me,
                  let num = w[kCGWindowNumber as String] as? Int,
                  let bd = w[kCGWindowBounds as String] as? NSDictionary,
                  let rect = CGRect(dictionaryRepresentation: bd as CFDictionary),
                  rect.width > 1, rect.height > 1, rect.contains(p) else { continue }
            if let alpha = w[kCGWindowAlpha as String] as? Double, alpha <= 0.01 { continue }
            // the first window over the point gets a real click; one above the normal level (menu bar, Dock, a
            // panel or a menu) is not an app window to post into: let the real pointer do it
            guard (w[kCGWindowLayer as String] as? Int) == 0 else { return nil }
            return Target(pid: pid_t(pidN), windowID: CGWindowID(num), bounds: rect,
                          owner: (w[kCGWindowOwnerName as String] as? String) ?? "")
        }
        return nil
    }

    private static func primaryScreenHeight() -> Double {
        let h = Double(CGDisplayBounds(CGMainDisplayID()).height)
        return h > 0 ? h : 900
    }

    private static func makeEvent(_ type: NSEvent.EventType, _ t: Target, local: CGPoint, eventNumber: Int,
                                  clickCount: Int, pressure: Float) -> CGEvent? {
        // the receiving app decodes locationInWindow.y = windowHeight - (screenHeight - location.y)
        let loc = NSPoint(x: local.x, y: primaryScreenHeight() - local.y)
        guard let ns = NSEvent.mouseEvent(with: type, location: loc, modifierFlags: [],
                                          timestamp: ProcessInfo.processInfo.systemUptime, windowNumber: Int(t.windowID),
                                          context: nil, eventNumber: eventNumber, clickCount: clickCount, pressure: pressure),
              let cg = ns.cgEvent else { return nil }
        cg.setIntegerValueField(.eventTargetUnixProcessID, value: Int64(t.pid))
        cg.setIntegerValueField(.mouseEventWindowUnderMousePointer, value: Int64(t.windowID))
        cg.setIntegerValueField(.mouseEventWindowUnderMousePointerThatCanHandleThisEvent, value: Int64(t.windowID))
        return cg
    }

    /// Click at a global screen point (top-left origin) without moving the pointer. false = could not (no window /
    /// no event): the caller clicks for real instead.
    /// route: "bg" (public NSEvent route) or "sl" (v4.0.58 SkyLight route for a Chromium / Electron window, when
    /// `skylight` says the window's process gets it - MacControl.useSkyLight - and the button is left)
    static func click(at p: CGPoint, button: String, count: Int,
                      skylight: (pid_t) -> Bool = { _ in false }) -> (ok: Bool, owner: String, route: String) {
        guard let t = target(at: p) else { return (false, "", "") }
        let local = CGPoint(x: p.x - t.bounds.minX, y: p.y - t.bounds.minY)
        if button != "right" && count <= 2 && SkyLight.isChromium(pid: t.pid) && skylight(t.pid),
           ChromiumClick.click(pid: t.pid, windowID: t.windowID, global: p, local: local, count: count) {
            return (true, t.owner, "sl")
        }
        let right = button == "right"
        let downT: NSEvent.EventType = right ? .rightMouseDown : .leftMouseDown
        let upT: NSEvent.EventType = right ? .rightMouseUp : .leftMouseUp
        if let mv = makeEvent(.mouseMoved, t, local: local, eventNumber: 0, clickCount: 0, pressure: 0) {
            mv.postToPid(t.pid)
            usleep(8_000)
        }
        let clicks = max(1, min(3, count))
        for i in 1...clicks {
            let n = nextEventNumber()
            guard let d = makeEvent(downT, t, local: local, eventNumber: n, clickCount: i, pressure: 1) else { return (false, t.owner, "") }
            d.postToPid(t.pid)
            usleep(30_000)
            // built after the hold: the event carries its creation time
            guard let u = makeEvent(upT, t, local: local, eventNumber: n, clickCount: i, pressure: 0) else { return (false, t.owner, "") }
            u.postToPid(t.pid)
            if i < clicks { usleep(40_000) }
        }
        return (true, t.owner, "bg")
    }
}
