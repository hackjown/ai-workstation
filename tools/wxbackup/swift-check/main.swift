// v4.0.94: 在 macOS 上用 iOS App 的同一份 Swift 代码（WxBackupCrypto.swift / WxBackupOSS.swift）跑 Python 参考实现生成的向量，
// 并写出 Swift 加密的文件交给 verify_swift_output.py 用 Python 解密 —— 两个方向都核对。
//   swiftc -O apps/ios/Sources/WxBackupCrypto.swift apps/ios/Sources/WxBackupOSS.swift tools/wxbackup/swift-check/main.swift -o wxcheck
//   ./wxcheck tests/data/wxbackup_vectors.json /tmp/wxb-swift
import Foundation
import CryptoKit

func fail(_ m: String) -> Never { print("FAIL: \(m)"); exit(1) }
func hexData(_ s: String) -> Data {
    var d = Data(); var i = s.startIndex
    while i < s.endIndex { let j = s.index(i, offsetBy: 2); d.append(UInt8(s[i..<j], radix: 16)!); i = j }
    return d
}
func pattern(_ n: Int) -> Data { Data((0..<n).map { UInt8(($0 * 31 + 7) & 0xFF) }) }

let args = CommandLine.arguments
guard args.count >= 3, let raw = FileManager.default.contents(atPath: args[1]),
      let v = try JSONSerialization.jsonObject(with: raw) as? [String: Any] else { fail("usage: wxcheck vectors.json outdir") }
let outDir = URL(fileURLWithPath: args[2])
try? FileManager.default.createDirectory(at: outDir, withIntermediateDirectories: true)
let root = hexData(v["root"] as! String)
var checks = 0

// recovery key + kcv
if WxCrypto.recoveryKey(root) != v["recovery_key"] as! String { fail("recovery key \(WxCrypto.recoveryKey(root))") }
if try WxCrypto.parseRecoveryKey(v["recovery_key"] as! String) != root { fail("parse recovery key") }
if try WxCrypto.parseRecoveryKey(v["recovery_key_messy"] as! String) != root { fail("parse messy recovery key") }
if WxCrypto.kcv(root) != v["kcv"] as! String { fail("kcv \(WxCrypto.kcv(root))") }
checks += 4

// blob names
let nk: SymmetricKey = WxCrypto.nameKey(root)
for n in v["names"] as! [[String: Any]] {
    let got = WxCrypto.blobName(nameKey: nk, path: n["path"] as! String, version: n["version"] as! String)
    if got != n["blob"] as! String { fail("blob \(n["path"]!): \(got)") }
    checks += 1
}

// files: deterministic encryption must match Python byte for byte; decrypt Python's ciphertext
let tmp = FileManager.default.temporaryDirectory.appendingPathComponent("wxcheck-\(getpid())")
try FileManager.default.createDirectory(at: tmp, withIntermediateDirectories: true)
for f in v["files"] as! [[String: Any]] {
    let size = f["size"] as! Int
    let src = tmp.appendingPathComponent("p\(size)"), dst = tmp.appendingPathComponent("c\(size)")
    try pattern(size).write(to: src)
    let r = try WxCrypto.encryptFile(src, to: dst, root: root, size: Int64(size), salt: hexData(f["salt"] as! String),
                                     prefix: hexData(f["prefix"] as! String))
    if r.cipherSHA1 != f["cipher_sha1"] as! String { fail("cipher sha1 size \(size)") }
    if r.plainSHA1 != f["plain_sha1"] as! String { fail("plain sha1 size \(size)") }
    if r.preid != f["preid"] as! String { fail("preid size \(size)") }
    if r.cipherSize != Int64(f["cipher_size"] as! Int) || r.cipherSize != WxCrypto.cipherSize(Int64(size)) { fail("cipher size \(size)") }
    let ct = try Data(contentsOf: dst)
    if let h = f["cipher_hex"] as? String, ct != hexData(h) { fail("cipher bytes size \(size)") }
    if try WxCrypto.decryptData(ct, root: root) != pattern(size) { fail("decrypt size \(size)") }
    if size > 0 {   // a flipped bit must fail authentication
        var bad = ct; bad[bad.count - 1] ^= 1
        if (try? WxCrypto.decryptData(bad, root: root)) != nil { fail("tamper not detected size \(size)") }
    }
    if size >= 1000 {
        let rs = try WxCrypto.rangeSHA1(dst, range: "100-899")
        var h = Insecure.SHA1(); h.update(data: ct.subdata(in: 100..<900))
        if rs != WxCrypto.hex(Data(h.finalize())).uppercased() { fail("rangeSHA1") }
    }
    checks += 1
}

// OSS signatures
for o in v["oss"] as! [[String: Any]] {
    let headers = o["headers"] as! [String: String], query = o["query"] as! [String: String]
    let sts = OSSSign.stringToSign(verb: o["verb"] as! String, contentMD5: o["md5"] as! String, contentType: o["ctype"] as! String,
                                   date: o["date"] as! String, headers: headers, bucket: o["bucket"] as! String, key: o["key"] as! String,
                                   query: query)
    if sts != o["sts"] as! String { fail("oss string-to-sign:\n\(sts)\n---\n\(o["sts"]!)") }
    let auth = OSSSign.authorization(id: o["id"] as! String, secret: o["secret"] as! String, verb: o["verb"] as! String,
                                     contentMD5: o["md5"] as! String, contentType: o["ctype"] as! String, date: o["date"] as! String,
                                     headers: headers, bucket: o["bucket"] as! String, key: o["key"] as! String, query: query)
    if auth != o["auth"] as! String { fail("oss auth \(auth)") }
    checks += 1
}
if OSSSign.xmlValues("ETag", in: "<Part><ETag>\"a\"</ETag></Part><Part><ETag>\"b\"</ETag></Part>") != ["\"a\"", "\"b\""] { fail("xml") }

// Swift -> Python: a manifest and a random-salt file for verify_swift_output.py
let mj = Data((v["manifest_json"] as! String).utf8)
try WxCrypto.manifestData(mj, root: root).write(to: outDir.appendingPathComponent("manifest.awb"))
if try WxCrypto.readManifest(try Data(contentsOf: outDir.appendingPathComponent("manifest.awb")), root: root) != mj { fail("manifest roundtrip") }
let big = tmp.appendingPathComponent("big")
try pattern(150_001).write(to: big)
_ = try WxCrypto.encryptFile(big, to: outDir.appendingPathComponent("file.awb"), root: root, size: 150_001)
try? FileManager.default.removeItem(at: tmp)
print("OK: \(checks) Swift checks passed; wrote \(outDir.path)/manifest.awb and file.awb")
