import Foundation

/// Registered before dispatch to Task / the UI queue. Cancellation never waits behind a tree read.
final class ScreenTicket {
    let intent: String
    let foreground: String
    let size: [Double]
    let expiry: Double
    private let lock = NSLock()
    private var cancelled = false

    init(_ live: [String: Any], expiry: Double) {
        intent = live["intent"] as? String ?? ""
        foreground = live["foreground"] as? String ?? ""
        size = live["screen"] as? [Double] ?? []
        self.expiry = expiry
    }

    func cancel() {
        lock.lock(); cancelled = true; lock.unlock()
    }

    var stopped: Bool {
        lock.lock(); defer { lock.unlock() }
        return cancelled || (expiry > 0 && Date().timeIntervalSince1970 >= expiry)
    }
}

final class ScreenTickets {
    private let lock = NSLock()
    private var active: [String: ScreenTicket] = [:]

    func register(_ id: String, _ ticket: ScreenTicket) {
        lock.lock(); defer { lock.unlock() }
        active[id] = ticket
    }

    func finish(_ id: String) {
        lock.lock(); defer { lock.unlock() }
        active[id] = nil
    }

    func cancel(_ intent: String? = nil) {
        lock.lock(); defer { lock.unlock() }
        for ticket in active.values where intent == nil || ticket.intent == intent {
            ticket.cancel()
        }
    }
}
