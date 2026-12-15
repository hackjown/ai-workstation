import Foundation

typealias JSON = [String: Any]

extension Dictionary where Key == String, Value == Any {
    func s(_ k: String) -> String {
        guard let v = self[k], !(v is NSNull) else { return "" }
        return (v as? String) ?? "\(v)"
    }
    func d(_ k: String) -> Double? {
        if let v = self[k] as? Double { return v }
        if let v = self[k] as? Int { return Double(v) }
        if let v = self[k] as? NSNumber { return v.doubleValue }
        if let v = self[k] as? String { return Double(v) }
        return nil
    }
    func i(_ k: String) -> Int? { d(k).map { Int($0) } }
    func b(_ k: String) -> Bool {
        if let v = self[k] as? Bool { return v }
        if let v = self[k] as? Int { return v != 0 }
        if let v = self[k] as? NSNumber { return v.boolValue }
        return false
    }
}

struct MacError: LocalizedError {
    let message: String
    init(_ m: String) { message = m }
    var errorDescription: String? { message }
}

/// Server address + API token (the same pair the iPhone app signs in with), kept in UserDefaults on this Mac.
final class Config: ObservableObject {
    static let shared = Config()
    static let version = (Bundle.main.infoDictionary?["CFBundleShortVersionString"] as? String) ?? "4.0.48"

    @Published var server: String = UserDefaults.standard.string(forKey: "server") ?? ""
    @Published var token: String = UserDefaults.standard.string(forKey: "token") ?? ""
    var configured: Bool { !server.isEmpty && !token.isEmpty }

    var deviceId: String {
        if let v = UserDefaults.standard.string(forKey: "device_id") { return v }
        let v = "mac-" + UUID().uuidString.prefix(8).lowercased()
        UserDefaults.standard.set(v, forKey: "device_id")
        return v
    }

    func save(server: String, token: String) {
        var s = server.trimmingCharacters(in: .whitespacesAndNewlines)
        if !s.isEmpty && !s.contains("://") { s = "http://" + s }
        while s.hasSuffix("/") { s.removeLast() }
        self.server = s
        self.token = token.trimmingCharacters(in: .whitespacesAndNewlines)
        UserDefaults.standard.set(self.server, forKey: "server")
        UserDefaults.standard.set(self.token, forKey: "token")
    }

    /// aiw-mac://pair?server=https://…&token=…
    func pair(_ url: URL) -> Bool {
        guard url.scheme?.lowercased() == "aiw-mac" else { return false }
        let q = URLComponents(url: url, resolvingAgainstBaseURL: false)?.queryItems ?? []
        let srv = q.first { $0.name == "server" }?.value ?? ""
        let tok = q.first { $0.name == "token" }?.value ?? ""
        guard !srv.isEmpty, !tok.isEmpty else { return false }
        save(server: srv, token: tok)
        return true
    }

    func url(_ path: String) -> URL? { URL(string: server + path) }

    func wsURL(_ path: String) -> URL? {
        let base = server.replacingOccurrences(of: "https://", with: "wss://").replacingOccurrences(of: "http://", with: "ws://")
        var c = URLComponents(string: base + path)
        var items = c?.queryItems ?? []
        items.append(URLQueryItem(name: "token", value: token))
        c?.queryItems = items
        return c?.url
    }

    func get(_ path: String, timeout: TimeInterval = 15) async throws -> JSON {
        guard let u = url(path) else { throw MacError("服务器地址不对") }
        var r = URLRequest(url: u, timeoutInterval: timeout)
        r.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        let (data, resp) = try await URLSession.shared.data(for: r)
        if let h = resp as? HTTPURLResponse, h.statusCode >= 400 { throw MacError("HTTP \(h.statusCode)") }
        return (try JSONSerialization.jsonObject(with: data)) as? JSON ?? [:]
    }
}
