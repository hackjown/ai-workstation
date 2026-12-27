import Foundation
import CryptoKit
import Security

/// v4.0.94 微信加密备份 · AWB1 加密格式（与 tools/wxbackup/wxcrypto.py 逐字节一致，CI 用 tests/data/wxbackup_vectors.json 核对）。
///
/// 只依赖 Foundation + CryptoKit（.github/workflows/wxbackup-vectors.yml 在 macOS 上单独编译这个文件跑向量）。
///   根密钥 root：32 字节随机数，存钥匙串；恢复密钥 = "AWB1-" + base32(root ‖ sha256(root)[:2]) 每 4 个一组
///   file_key = HKDF-SHA256(root, salt=文件头的 16 字节盐, info "aiw-wxbackup/file/v1")
///   name_key = HKDF-SHA256(root, salt=空, info "aiw-wxbackup/name/v1")
///   文件 = 64 字节头 + 每 64 KiB 一段 AES-256-GCM（nonce = 8 字节前缀 ‖ be32(段号)，AAD = 头 ‖ be32(段号) ‖ 末段标记）
enum WxCrypto {
    static let magic = Data("AWB1".utf8)
    static let version: UInt8 = 1
    static let kindFile: UInt8 = 0, kindManifest: UInt8 = 1
    static let segLog2: UInt8 = 16
    static let seg = 1 << 16
    static let headerLen = 64
    static let tagLen = 16
    static let rkPrefix = "AWB1-"
    private static let b32 = Array("ABCDEFGHIJKLMNOPQRSTUVWXYZ234567")

    struct Failure: LocalizedError { let message: String; var errorDescription: String? { message } }

    // ------------------------------------------------------------ keys
    static func hkdf(_ ikm: Data, salt: Data, info: String) -> SymmetricKey {
        HKDF<SHA256>.deriveKey(inputKeyMaterial: SymmetricKey(data: ikm), salt: salt, info: Data(info.utf8), outputByteCount: 32)
    }
    static func fileKey(_ root: Data, salt: Data) -> SymmetricKey { hkdf(root, salt: salt, info: "aiw-wxbackup/file/v1") }
    static func nameKey(_ root: Data) -> SymmetricKey { hkdf(root, salt: Data(), info: "aiw-wxbackup/name/v1") }
    static func kcv(_ root: Data) -> String {
        String(hex(Data(HMAC<SHA256>.authenticationCode(for: Data("aiw-wxbackup/kcv".utf8), using: nameKey(root)))).prefix(16))
    }
    static func randomBytes(_ n: Int) -> Data {
        var d = Data(count: n)
        let ok = d.withUnsafeMutableBytes { SecRandomCopyBytes(kSecRandomDefault, n, $0.baseAddress!) }
        if ok != errSecSuccess { for i in 0..<n { d[i] = UInt8.random(in: 0...255) } }
        return d
    }

    // ------------------------------------------------------------ recovery key
    static func base32(_ data: Data) -> String {
        var out = ""; var buf = 0; var bits = 0
        for b in data {
            buf = (buf << 8) | Int(b); bits += 8
            while bits >= 5 { out.append(b32[(buf >> (bits - 5)) & 31]); bits -= 5 }
            buf &= (1 << bits) - 1
        }
        if bits > 0 { out.append(b32[(buf << (5 - bits)) & 31]) }
        return out
    }
    static func unbase32(_ s: String) -> Data? {
        var out = Data(); var buf = 0; var bits = 0
        for ch in s {
            guard let v = b32.firstIndex(of: ch) else { return nil }
            buf = (buf << 5) | v; bits += 5
            if bits >= 8 { out.append(UInt8((buf >> (bits - 8)) & 0xFF)); bits -= 8 }
            buf &= 0xFFFF
        }
        return out
    }
    static func recoveryKey(_ root: Data) -> String {
        let body = base32(root + Data(SHA256.hash(data: root)).prefix(2))
        var groups: [String] = []; var cur = ""
        for ch in body { cur.append(ch); if cur.count == 4 { groups.append(cur); cur = "" } }
        if !cur.isEmpty { groups.append(cur) }
        return rkPrefix + groups.joined(separator: "-")
    }
    static func parseRecoveryKey(_ text: String) throws -> Data {
        var t = String(text.uppercased().filter { $0.isASCII && ($0.isLetter || $0.isNumber) })
        if t.count == 59 && t.hasPrefix("AWB1") { t = String(t.dropFirst(4)) }
        t = t.replacingOccurrences(of: "0", with: "O").replacingOccurrences(of: "1", with: "I").replacingOccurrences(of: "8", with: "B")
        guard t.count == 55, let raw = unbase32(t), raw.count >= 34 else { throw Failure(message: "恢复密钥格式不对") }
        let root = raw.prefix(32), chk = raw.subdata(in: 32..<34)
        guard Data(SHA256.hash(data: root)).prefix(2) == chk else { throw Failure(message: "恢复密钥校验失败，可能抄错了某几位") }
        return Data(root)
    }

    // ------------------------------------------------------------ names
    static func blobName(nameKey: SymmetricKey, path: String, version: String) -> String {
        var msg = Data(path.utf8); msg.append(0); msg.append(Data(version.utf8))
        return String(hex(Data(HMAC<SHA256>.authenticationCode(for: msg, using: nameKey))).prefix(40)) + ".awb"
    }
    static func mediaVersion(size: Int64, mtime: Double) -> String { "\(size):\(Int64(mtime))" }

    // ------------------------------------------------------------ helpers
    static func hex(_ d: Data) -> String { d.map { String(format: "%02x", $0) }.joined() }
    static func be32(_ v: UInt32) -> Data { Data([UInt8(v >> 24 & 0xFF), UInt8(v >> 16 & 0xFF), UInt8(v >> 8 & 0xFF), UInt8(v & 0xFF)]) }
    static func be64(_ v: UInt64) -> Data { Data((0..<8).map { UInt8(v >> (56 - 8 * UInt64($0)) & 0xFF) }) }
    static func segments(_ size: Int64) -> Int64 { max(1, (size + Int64(seg) - 1) / Int64(seg)) }
    static func cipherSize(_ size: Int64) -> Int64 { Int64(headerLen) + size + Int64(tagLen) * segments(size) }
    static func header(kind: UInt8, salt: Data, prefix: Data, size: Int64) -> Data {
        var h = magic
        h.append(contentsOf: [version, kind, segLog2, 0])
        h.append(salt); h.append(prefix); h.append(be64(UInt64(size))); h.append(Data(count: 24))
        return h
    }
    private static func aad(_ header: Data, _ i: UInt32, final: Bool) -> Data { header + be32(i) + Data([final ? 1 : 0]) }

    struct Result { var plainSHA1: String; var cipherSHA1: String; var preid: String; var cipherSize: Int64 }

    /// 明文文件 -> 密文文件（流式，一次只占 64 KiB）。size 是开始时的大小：读到的字节数不一致就报错（文件在变）。
    static func encryptFile(_ src: URL, to dst: URL, root: Data, size: Int64, kind: UInt8 = kindFile,
                            salt: Data? = nil, prefix: Data? = nil, cancelled: (() -> Bool)? = nil,
                            progress: ((Int64) -> Void)? = nil) throws -> Result {
        let salt = salt ?? randomBytes(16), prefix = prefix ?? randomBytes(8)
        let hdr = header(kind: kind, salt: salt, prefix: prefix, size: size)
        let key = fileKey(root, salt: salt)
        FileManager.default.createFile(atPath: dst.path, contents: nil)
        let inp = try FileHandle(forReadingFrom: src)
        defer { try? inp.close() }
        let out = try FileHandle(forWritingTo: dst)
        defer { try? out.close() }
        var ph = Insecure.SHA1(), ch = Insecure.SHA1(), pre = Insecure.SHA1()
        var written: Int64 = 0
        func emit(_ d: Data) throws {
            try out.write(contentsOf: d)
            ch.update(data: d)
            let left = 128 * 1024 - written
            if left > 0 { pre.update(data: d.prefix(Int(min(Int64(d.count), left)))) }
            written += Int64(d.count)
        }
        try emit(hdr)
        let n = segments(size)
        var got: Int64 = 0
        for i in 0..<n {
            if let c = cancelled, c() { throw Failure(message: "已暂停") }
            try autoreleasepool {
                let want = Int(min(Int64(seg), size - got))
                var buf = Data()
                if want > 0 { buf = try inp.read(upToCount: want) ?? Data() }
                guard buf.count == want else { throw Failure(message: "文件在加密过程中变短了（正在被修改）") }
                got += Int64(buf.count)
                ph.update(data: buf)
                let nonce = try AES.GCM.Nonce(data: prefix + be32(UInt32(i)))
                let box = try AES.GCM.seal(buf, using: key, nonce: nonce, authenticating: aad(hdr, UInt32(i), final: i == n - 1))
                try emit(box.ciphertext + box.tag)
            }
            progress?(got)
        }
        return Result(plainSHA1: hex(Data(ph.finalize())).uppercased(), cipherSHA1: hex(Data(ch.finalize())).uppercased(),
                      preid: hex(Data(pre.finalize())).uppercased(), cipherSize: written)
    }

    static func encryptData(_ data: Data, root: Data, kind: UInt8, salt: Data? = nil, prefix: Data? = nil) throws -> Data {
        let salt = salt ?? randomBytes(16), prefix = prefix ?? randomBytes(8)
        let hdr = header(kind: kind, salt: salt, prefix: prefix, size: Int64(data.count))
        let key = fileKey(root, salt: salt)
        var out = hdr
        let n = segments(Int64(data.count))
        for i in 0..<n {
            let lo = Int(i) * seg, hi = min(data.count, lo + seg)
            let part = data.subdata(in: lo..<hi)
            let box = try AES.GCM.seal(part, using: key, nonce: try AES.GCM.Nonce(data: prefix + be32(UInt32(i))),
                                       authenticating: aad(hdr, UInt32(i), final: i == n - 1))
            out.append(box.ciphertext); out.append(box.tag)
        }
        return out
    }

    static func decryptData(_ data: Data, root: Data) throws -> Data {
        guard data.count >= headerLen, data.prefix(4) == magic, data[data.startIndex + 4] == version else { throw Failure(message: "不是 AWB1 文件") }
        let hdr = data.prefix(headerLen)
        let b = [UInt8](hdr)
        let salt = Data(b[8..<24]), prefix = Data(b[24..<32])
        var size: UInt64 = 0
        for k in 32..<40 { size = size << 8 | UInt64(b[k]) }
        let segSize = 1 << Int(b[6])
        let key = fileKey(root, salt: salt)
        let n = max(1, (Int(size) + segSize - 1) / segSize)
        var off = headerLen, left = Int(size)
        var out = Data()
        for i in 0..<n {
            let want = min(segSize, left)
            guard off + want + tagLen <= data.count else { throw Failure(message: "密文被截断") }
            let ct = data.subdata(in: (data.startIndex + off)..<(data.startIndex + off + want))
            let tag = data.subdata(in: (data.startIndex + off + want)..<(data.startIndex + off + want + tagLen))
            let box = try AES.GCM.SealedBox(nonce: try AES.GCM.Nonce(data: prefix + be32(UInt32(i))), ciphertext: ct, tag: tag)
            out.append(try AES.GCM.open(box, using: key, authenticating: aad(Data(hdr), UInt32(i), final: i == n - 1)))
            off += want + tagLen; left -= want
        }
        guard off == data.count else { throw Failure(message: "密文末尾有多余数据") }
        return out
    }

    /// 清单：raw DEFLATE 压缩的 JSON，再按类型 1 加密
    static func manifestData(_ json: Data, root: Data) throws -> Data {
        let z = try (json as NSData).compressed(using: .zlib) as Data
        return try encryptData(z, root: root, kind: kindManifest)
    }
    static func readManifest(_ data: Data, root: Data) throws -> Data {
        let z = try decryptData(data, root: root)
        return try (z as NSData).decompressed(using: .zlib) as Data
    }

    /// 文件某个字节范围（含两端）的 SHA1，大写 hex：115 二次校验 sign_check "起-止"
    static func rangeSHA1(_ url: URL, range: String) throws -> String {
        let parts = range.split(separator: "-").compactMap { Int64($0.trimmingCharacters(in: .whitespaces)) }
        guard parts.count == 2, parts[1] >= parts[0], parts[0] >= 0 else { throw Failure(message: "115 二次校验范围不对：\(range)") }
        let fh = try FileHandle(forReadingFrom: url)
        defer { try? fh.close() }
        try fh.seek(toOffset: UInt64(parts[0]))
        var left = parts[1] - parts[0] + 1
        var h = Insecure.SHA1()
        while left > 0 {
            let d = try fh.read(upToCount: Int(min(left, 1 << 20))) ?? Data()
            if d.isEmpty { throw Failure(message: "二次校验范围超出文件") }
            h.update(data: d); left -= Int64(d.count)
        }
        return hex(Data(h.finalize())).uppercased()
    }
}
