import Foundation
import CryptoKit

/// v4.0.94 微信加密备份：用 115 给的 STS 临时凭证，手机直接把密文分片传到阿里云 OSS（字节不经过 aiw 服务器）。
/// 只依赖 Foundation + CryptoKit；签名与 tools/wxbackup/osssign.py 一致，CI 用 tests/data/wxbackup_vectors.json 核对。
struct OSSCreds {
    var id: String
    var secret: String
    var token: String
    var expiration: String
    /// 离过期不到 5 分钟就算过期（提前换）
    var nearlyExpired: Bool {
        guard let d = OSSSign.parseISO(expiration) else { return false }
        return d.timeIntervalSinceNow < 300
    }
    init(id: String, secret: String, token: String, expiration: String) {
        self.id = id; self.secret = secret; self.token = token; self.expiration = expiration
    }
    init?(json: [String: Any]) {
        guard let id = json["access_key_id"] as? String, let s = json["access_key_secret"] as? String,
              let t = json["security_token"] as? String, !id.isEmpty else { return nil }
        self.init(id: id, secret: s, token: t, expiration: (json["expiration"] as? String) ?? "")
    }
}

struct OSSTarget: Codable {
    var endpoint: String
    var bucket: String
    var object: String
    var callback: String
    var callbackVar: String
}

enum OSSError: LocalizedError {
    case tokenExpired(String)
    case noSuchUpload
    case callbackFailed(String)
    case http(Int, String, String)
    var errorDescription: String? {
        switch self {
        case .tokenExpired(let m): return "OSS 临时凭证过期：\(m)"
        case .noSuchUpload: return "OSS 上的分片任务已不存在（需要重新开始这个文件）"
        case .callbackFailed(let m): return "OSS 已收到文件但 115 回调失败：\(m)"
        case .http(let c, let code, let m): return "OSS \(c) \(code) \(m)"
        }
    }
}

enum OSSSign {
    static let subresources: Set<String> = ["acl", "uploads", "location", "cors", "logging", "website", "referer", "lifecycle",
        "delete", "append", "tagging", "objectMeta", "uploadId", "partNumber", "security-token", "position", "img", "style",
        "styleName", "replication", "replicationProgress", "replicationLocation", "cname", "bucketInfo", "comp", "qos", "live",
        "status", "vod", "startTime", "endTime", "symlink", "x-oss-process", "response-content-type", "response-content-language",
        "response-expires", "response-cache-control", "response-content-disposition", "response-content-encoding", "udf",
        "udfName", "udfImage", "udfId", "udfImageDesc", "udfApplication", "udfApplicationLog", "restore", "callback",
        "callback-var", "policy", "stat", "encryption", "versions", "versioning", "versionId", "sequential"]

    static func canonicalResource(bucket: String, key: String, query: [String: String]) -> String {
        var res = "/\(bucket)/\(key)"
        let subs = query.keys.filter { subresources.contains($0) }.sorted()
        if !subs.isEmpty {
            res += "?" + subs.map { k in (query[k] ?? "").isEmpty ? k : "\(k)=\(query[k]!)" }.joined(separator: "&")
        }
        return res
    }
    static func stringToSign(verb: String, contentMD5: String, contentType: String, date: String, headers: [String: String],
                             bucket: String, key: String, query: [String: String]) -> String {
        let oss = headers.map { ($0.key.lowercased().trimmingCharacters(in: .whitespaces), $0.value.trimmingCharacters(in: .whitespaces)) }
            .filter { $0.0.hasPrefix("x-oss-") }.sorted { $0.0 < $1.0 }
        let canH = oss.map { "\($0.0):\($0.1)\n" }.joined()
        return "\(verb)\n\(contentMD5)\n\(contentType)\n\(date)\n\(canH)" + canonicalResource(bucket: bucket, key: key, query: query)
    }
    static func sign(secret: String, _ sts: String) -> String {
        let mac = HMAC<Insecure.SHA1>.authenticationCode(for: Data(sts.utf8), using: SymmetricKey(data: Data(secret.utf8)))
        return Data(mac).base64EncodedString()
    }
    static func authorization(id: String, secret: String, verb: String, contentMD5: String, contentType: String, date: String,
                              headers: [String: String], bucket: String, key: String, query: [String: String]) -> String {
        "OSS \(id):" + sign(secret: secret, stringToSign(verb: verb, contentMD5: contentMD5, contentType: contentType, date: date,
                                                         headers: headers, bucket: bucket, key: key, query: query))
    }
    static func httpDate(_ d: Date = Date()) -> String {
        let f = DateFormatter()
        f.locale = Locale(identifier: "en_US_POSIX"); f.timeZone = TimeZone(identifier: "GMT")
        f.dateFormat = "EEE, dd MMM yyyy HH:mm:ss 'GMT'"
        return f.string(from: d)
    }
    static func parseISO(_ s: String) -> Date? {
        guard !s.isEmpty else { return nil }
        let f = ISO8601DateFormatter()
        if let d = f.date(from: s) { return d }
        f.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        return f.date(from: s)
    }
    /// <Tag>v</Tag> 的所有值（OSS 的 XML 很规整，不用完整解析器）
    static func xmlValues(_ tag: String, in s: String) -> [String] {
        var out: [String] = []
        var rest = s[...]
        while let a = rest.range(of: "<\(tag)>"), let b = rest.range(of: "</\(tag)>", range: a.upperBound..<rest.endIndex) {
            out.append(String(rest[a.upperBound..<b.lowerBound]))
            rest = rest[b.upperBound...]
        }
        return out
    }
}

final class OSSClient {
    let target: OSSTarget
    var creds: OSSCreds
    let session: URLSession
    static let userAgent = "aliyun-sdk-ios/2.10.19"

    init(target: OSSTarget, creds: OSSCreds, session: URLSession) {
        self.target = target; self.creds = creds; self.session = session
    }

    private var host: String {
        let ep = target.endpoint.replacingOccurrences(of: "https://", with: "").replacingOccurrences(of: "http://", with: "")
        return "\(target.bucket).\(ep.trimmingCharacters(in: CharacterSet(charactersIn: "/")))"
    }
    private func encodedKey() -> String {
        var allowed = CharacterSet.alphanumerics; allowed.insert(charactersIn: "-_.~/")
        return target.object.addingPercentEncoding(withAllowedCharacters: allowed) ?? target.object
    }

    private func request(_ verb: String, query: [String: String], body: Data? = nil, contentType: String = "",
                         extra: [String: String] = [:]) async throws -> (Int, Data, HTTPURLResponse) {
        var comps = URLComponents()
        comps.scheme = "https"; comps.host = host; comps.percentEncodedPath = "/" + encodedKey()
        if !query.isEmpty {
            comps.percentEncodedQuery = query.keys.sorted().map { k in
                let v = query[k] ?? ""
                let ev = v.addingPercentEncoding(withAllowedCharacters: .alphanumerics) ?? v
                return v.isEmpty ? k : "\(k)=\(ev)"
            }.joined(separator: "&")
        }
        guard let url = comps.url else { throw OSSError.http(0, "BadURL", host) }
        var r = URLRequest(url: url, timeoutInterval: 180)
        r.httpMethod = verb
        let date = OSSSign.httpDate()
        var headers = extra
        headers["x-oss-security-token"] = creds.token
        for (k, v) in headers { r.setValue(v, forHTTPHeaderField: k) }
        r.setValue(date, forHTTPHeaderField: "Date")
        r.setValue(OSSClient.userAgent, forHTTPHeaderField: "User-Agent")
        if !contentType.isEmpty { r.setValue(contentType, forHTTPHeaderField: "Content-Type") }
        r.setValue(OSSSign.authorization(id: creds.id, secret: creds.secret, verb: verb, contentMD5: "", contentType: contentType,
                                         date: date, headers: headers, bucket: target.bucket, key: target.object, query: query),
                   forHTTPHeaderField: "Authorization")
        let result: (Data, URLResponse)
        if let body = body { result = try await session.upload(for: r, from: body) }
        else { result = try await session.data(for: r) }
        let (data, resp) = result
        guard let h = resp as? HTTPURLResponse else { throw OSSError.http(0, "NoResponse", "") }
        if h.statusCode >= 300 {
            let s = String(data: data, encoding: .utf8) ?? ""
            let code = OSSSign.xmlValues("Code", in: s).first ?? ""
            let msg = OSSSign.xmlValues("Message", in: s).first ?? ""
            if code == "NoSuchUpload" { throw OSSError.noSuchUpload }
            if ["SecurityTokenExpired", "InvalidAccessKeyId", "InvalidSecurityToken"].contains(code)
                || (h.statusCode == 403 && msg.lowercased().contains("expire")) { throw OSSError.tokenExpired("\(code) \(msg)") }
            throw OSSError.http(h.statusCode, code, String(msg.prefix(160)))
        }
        return (h.statusCode, data, h)
    }

    /// 顺序分片上传：阿里云 OSS 只有带 ?sequential&uploads 时才会在合并后实时计算整文件 ${sha1}，
    /// 供 115 的 completeupload.php 回调校验（否则 115 必报 code 10002「校验文件失败，请重新上传」）。
    func initiate() async throws -> String {
        let (_, data, _) = try await request("POST", query: ["uploads": "", "sequential": ""], contentType: "application/octet-stream")
        guard let id = OSSSign.xmlValues("UploadId", in: String(data: data, encoding: .utf8) ?? "").first, !id.isEmpty else {
            throw OSSError.http(200, "NoUploadId", "")
        }
        return id
    }

    /// 小文件（≤ 5 MiB）单次 PUT 直传并附带 115 回调：OSS 原生计算 ${sha1}，且省掉 initiate + complete 两次请求。
    func putObject(data: Data) async throws -> Data {
        let extra = ["x-oss-callback": Data(target.callback.utf8).base64EncodedString(),
                     "x-oss-callback-var": Data(target.callbackVar.utf8).base64EncodedString()]
        let (code, resp, _) = try await request("PUT", query: [:], body: data,
                                                contentType: "application/octet-stream", extra: extra)
        if code == 203 { throw OSSError.callbackFailed(String(data: resp, encoding: .utf8)?.prefix(200).description ?? "") }
        return resp
    }

    func uploadPart(uploadId: String, number: Int, data: Data) async throws -> String {
        let (_, _, h) = try await request("PUT", query: ["partNumber": "\(number)", "uploadId": uploadId], body: data,
                                          contentType: "application/octet-stream")
        guard let etag = h.value(forHTTPHeaderField: "ETag"), !etag.isEmpty else { throw OSSError.http(200, "NoETag", "") }
        return etag
    }

    /// 已上传的分片：partNumber -> (ETag, 大小)。分页拿全。
    func listParts(uploadId: String) async throws -> [Int: (String, Int64)] {
        var out: [Int: (String, Int64)] = [:]
        var marker = ""
        for _ in 0..<20 {
            var q = ["uploadId": uploadId, "max-parts": "1000"]
            if !marker.isEmpty { q["part-number-marker"] = marker }
            let (_, data, _) = try await request("GET", query: q)
            let s = String(data: data, encoding: .utf8) ?? ""
            for part in OSSSign.xmlValues("Part", in: s) {
                guard let n = Int(OSSSign.xmlValues("PartNumber", in: part).first ?? ""),
                      let e = OSSSign.xmlValues("ETag", in: part).first else { continue }
                out[n] = (e.replacingOccurrences(of: "&quot;", with: "\""), Int64(OSSSign.xmlValues("Size", in: part).first ?? "") ?? 0)
            }
            if (OSSSign.xmlValues("IsTruncated", in: s).first ?? "false") != "true" { break }
            marker = OSSSign.xmlValues("NextPartNumberMarker", in: s).first ?? ""
            if marker.isEmpty { break }
        }
        return out
    }

    /// 完成分片上传；OSS 会回调 115，返回 115 的回调 JSON（200）。203 = 文件在 OSS 但 115 回调失败。
    func complete(uploadId: String, parts: [(Int, String)]) async throws -> Data {
        var xml = "<CompleteMultipartUpload>"
        for (n, e) in parts.sorted(by: { $0.0 < $1.0 }) { xml += "<Part><PartNumber>\(n)</PartNumber><ETag>\(e)</ETag></Part>" }
        xml += "</CompleteMultipartUpload>"
        let extra = ["x-oss-callback": Data(target.callback.utf8).base64EncodedString(),
                     "x-oss-callback-var": Data(target.callbackVar.utf8).base64EncodedString()]
        let (code, data, _) = try await request("POST", query: ["uploadId": uploadId], body: Data(xml.utf8),
                                                contentType: "application/xml", extra: extra)
        if code == 203 { throw OSSError.callbackFailed(String(data: data, encoding: .utf8)?.prefix(200).description ?? "") }
        return data
    }

    func abort(uploadId: String) async {
        _ = try? await request("DELETE", query: ["uploadId": uploadId])
    }
}
