import ReplayKit
import UIKit
import CoreImage

/// v4.0.22 「录制操作」: ReplayKit broadcast upload extension (AiwBroadcast.appex, bundle id
/// com.hackjown.aiworkstation.broadcast). While the user demonstrates a procedure on the iPhone, it keeps a downscaled
/// keyframe (360 px wide JPEG) about twice a second, only when the screen changed, in the App Group container
/// (rec/<recording id>/f<unix time>.jpg). The aiw app uploads those frames together with the accessibility-tree
/// samples it takes meanwhile (PhoneSchedule.swift PhoneRecorder). Nothing leaves the phone from here.
/// Extensions get ~50 MB: one CIContext, small images, at most 80 frames per recording.
@objc(SampleHandler)
final class SampleHandler: RPBroadcastSampleHandler {
    private let group = "group.com.hackjown.aiworkstation"
    private var dir: URL?
    private var last = Date.distantPast
    private var lastSig: [UInt8] = []
    private var count = 0
    private let ctx = CIContext(options: [.useSoftwareRenderer: false])

    override func broadcastStarted(withSetupInfo setupInfo: [String: NSObject]?) {
        let d = UserDefaults(suiteName: group)
        let id = d?.string(forKey: "aiw.rec.id") ?? ""
        guard !id.isEmpty else {
            finishBroadcastWithError(NSError(domain: "aiw", code: 1, userInfo: [NSLocalizedDescriptionKey: "请先在 aiw App › 例程 › 录制操作 里点「准备录制」"]))
            return
        }
        guard let base = FileManager.default.containerURL(forSecurityApplicationGroupIdentifier: group) else { return }
        let u = base.appendingPathComponent("rec/\(id)", isDirectory: true)
        try? FileManager.default.createDirectory(at: u, withIntermediateDirectories: true)
        dir = u
        d?.set(Date().timeIntervalSince1970, forKey: "aiw.rec.started")
    }

    override func processSampleBuffer(_ sampleBuffer: CMSampleBuffer, with sampleBufferType: RPSampleBufferType) {
        guard sampleBufferType == .video, let dir = dir, count < 80, Date().timeIntervalSince(last) >= 0.5,
              let px = CMSampleBufferGetImageBuffer(sampleBuffer) else { return }
        last = Date()
        if UserDefaults(suiteName: group)?.string(forKey: "aiw.rec.id") == nil { return }   // the app finished the recording
        autoreleasepool {
            let ci = CIImage(cvPixelBuffer: px)
            let scale = 360 / max(ci.extent.width, 1)
            let small = ci.transformed(by: CGAffineTransform(scaleX: scale, y: scale))
            guard let cg = ctx.createCGImage(small, from: small.extent) else { return }
            let sig = Self.signature(cg)
            if !lastSig.isEmpty && Self.distance(sig, lastSig) < 5 { return }   // the screen did not change
            lastSig = sig
            guard let data = UIImage(cgImage: cg).jpegData(compressionQuality: 0.6) else { return }
            let name = String(format: "f%.2f.jpg", Date().timeIntervalSince1970)
            try? data.write(to: dir.appendingPathComponent(name), options: .atomic)
            count += 1
        }
    }

    override func broadcastFinished() {
        UserDefaults(suiteName: group)?.set(Date().timeIntervalSince1970, forKey: "aiw.rec.ended")
    }

    /// 16x16 grey thumbnail: a cheap "did the screen change" signature
    static func signature(_ cg: CGImage) -> [UInt8] {
        var px = [UInt8](repeating: 0, count: 256)
        px.withUnsafeMutableBytes { buf in
            if let c = CGContext(data: buf.baseAddress, width: 16, height: 16, bitsPerComponent: 8, bytesPerRow: 16,
                                 space: CGColorSpaceCreateDeviceGray(), bitmapInfo: CGImageAlphaInfo.none.rawValue) {
                c.interpolationQuality = .low
                c.draw(cg, in: CGRect(x: 0, y: 0, width: 16, height: 16))
            }
        }
        return px
    }

    static func distance(_ a: [UInt8], _ b: [UInt8]) -> Int {
        guard a.count == b.count, !a.isEmpty else { return 255 }
        var s = 0
        for i in 0..<a.count { s += abs(Int(a[i]) - Int(b[i])) }
        return s / a.count
    }
}
