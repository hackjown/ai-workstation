import Foundation
import UIKit
import IOSurface

/// v4.0.23 画面模式 (canvas mode): continuous gestures for drawing / handwriting / signatures / slider captchas /
/// drag-reorder / crop / map pan & zoom / games, played with IOHID touch down / move / up at a steady rate, plus a
/// full-detail pixel comparison of the action's region (the AX tree never shows a stroke, and the 32x64 luminance grid
/// of pixelSig() misses a thin line: task-716 drew a chick whose strokes landed but read as "no change").
///
/// The server (aiw_api/device_bridge.py → agent_runtime/canvas.py) resolves shapes, SVG paths and canvas-relative
/// coordinates into screen-point polylines; this file only plays them:
///   ui_draw   {strokes: [[[x,y],…],…], speed (pt/s), pen_up_ms, hold_ms, region: [x,y,w,h]}
///   ui_drag   {path: [[x,y],…], dts: [ms per move], hold_ms, release_ms, region}
///   ui_pinch  {fingers: [[[x,y],…], [[x,y],…]], duration_ms, region}
/// Every action may carry region_check=true (tap / swipe in 画面模式): the result then has
///   region_change     fraction of the region's pixels that changed (0 below the noise threshold, scaled by area)
///   screen_identical  the whole screen compared at full detail is pixel-identical (the only "nothing happened" proof)
extension UIControl {
    struct CanvasPre {
        let rect: CGRect?          // the region (screen points), nil = only the whole-screen compare
        let region: [UInt8]
        let screen: [UInt8]
    }

    static let maxDrawPoints = 20000
    static let maxDrawSeconds: Double = 40
    static let moveInterval: Double = 0.008        // one move event every 8 ms (≥ the 120 Hz digitizer rate)
    private static var canvasSurf: (IOSurfaceRef, Int, Int, Int)?

    // ------------------------------------------------------------------ argument helpers
    static func points(_ v: Any?) -> [CGPoint] {
        guard let arr = v as? [Any] else { return [] }
        var out: [CGPoint] = []
        for p in arr {
            guard let xy = p as? [Any], xy.count >= 2, let x = DeviceBridge.number(xy[0]), let y = DeviceBridge.number(xy[1]),
                  x.isFinite, y.isFinite else { continue }
            out.append(CGPoint(x: x, y: y))
        }
        return out
    }
    static func rectArg(_ v: Any?) -> CGRect? {
        guard let arr = v as? [Any], arr.count == 4 else { return nil }
        let n = arr.compactMap { DeviceBridge.number($0) }
        guard n.count == 4, n[2] > 0, n[3] > 0 else { return nil }
        return CGRect(x: n[0], y: n[1], width: n[2], height: n[3])
    }
    private func clampToScreen(_ p: CGPoint) -> CGPoint {
        let s = screen
        return CGPoint(x: min(max(p.x, 1), s.width - 1), y: min(max(p.y, 1), s.height - 1))
    }
    /// even sub-steps of at most `step` points between a and b (b included, a not)
    static func subdivide(_ a: CGPoint, _ b: CGPoint, step: Double) -> [CGPoint] {
        let d = Double(hypot(b.x - a.x, b.y - a.y))
        let n = max(1, Int(ceil(d / max(0.5, step))))
        return (1...n).map { k in
            let t = CGFloat(Double(k) / Double(n))
            return CGPoint(x: a.x + (b.x - a.x) * t, y: a.y + (b.y - a.y) * t)
        }
    }

    // ------------------------------------------------------------------ ui_draw
    func drawStrokes(_ a: [String: Any]) throws -> [String: Any] {
        try needHID()
        guard let raw = a["strokes"] as? [Any], !raw.isEmpty else { throw Fail(msg: "缺少 strokes（折线列表）") }
        let speed = min(2500, max(60, DeviceBridge.number(a["speed"]) ?? 500))
        let penUp = min(0.8, max(0.02, (DeviceBridge.number(a["pen_up_ms"]) ?? 60) / 1000))
        let hold = min(0.5, max(0, (DeviceBridge.number(a["hold_ms"]) ?? 30) / 1000))
        let baseStep = max(4.0, speed * Self.moveInterval)          // points between two move events
        let t0 = Date()
        var drawn = 0, moves = 0, cut = false
        for s in raw {
            let pts = Self.points(s).map { clampToScreen($0) }
            guard let first = pts.first else { continue }
            if moves >= Self.maxDrawPoints || Date().timeIntervalSince(t0) > Self.maxDrawSeconds { cut = true; break }
            var totalLen = 0.0
            for i in 1..<pts.count { totalLen += Double(hypot(pts[i].x - pts[i - 1].x, pts[i].y - pts[i - 1].y)) }
            let step = max(baseStep, totalLen / 120.0)   // keep argv compact when played via root aiwhelper
            var steps: [Step] = [.down(first)]
            if hold > 0 { steps.append(.wait(hold)) }
            var last = first
            for p in pts.dropFirst() {
                for q in Self.subdivide(last, p, step: step) {
                    steps.append(.wait(Self.moveInterval))
                    steps.append(.move(q))
                    moves += 1
                }
                last = p
            }
            if pts.count == 1 {   // a dot: a tiny wiggle so the pen leaves a mark
                steps.append(.wait(Self.moveInterval))
                steps.append(.move(CGPoint(x: first.x + 0.8, y: first.y + 0.8)))
                moves += 1
            }
            steps.append(.wait(0.012))
            steps.append(.up(last))
            // v4.0.68: route every stroke through play() so cross-app drawing uses root aiwhelper + per-app real sender
            try checkScreenAction()
            play(steps)
            drawn += 1
            Thread.sleep(forTimeInterval: penUp)
        }
        var out: [String: Any] = ["drawn": true, "strokes": drawn, "moves": moves,
                                  "route": lastRoute, "sender": Self.hex(lastSender),
                                  "duration_ms": Int(Date().timeIntervalSince(t0) * 1000)]
        if cut { out["truncated"] = true }
        if let r = a["region"] { out["region"] = r }
        return out
    }

    // ------------------------------------------------------------------ ui_drag
    func dragPath(_ a: [String: Any]) throws -> [String: Any] {
        try needHID()
        let pts = Self.points(a["path"]).map { clampToScreen($0) }
        guard pts.count >= 2 else { throw Fail(msg: "缺少 path（至少两个点）") }
        let dts = (a["dts"] as? [Any])?.compactMap { DeviceBridge.number($0) } ?? []
        let hold = min(3, max(0, (DeviceBridge.number(a["hold_ms"]) ?? 120) / 1000))
        let release = min(2, max(0, (DeviceBridge.number(a["release_ms"]) ?? 60) / 1000))
        var totalLen = 0.0
        for i in 1..<pts.count { totalLen += Double(hypot(pts[i].x - pts[i - 1].x, pts[i].y - pts[i - 1].y)) }
        let subStep = max(6.0, totalLen / 120.0)
        let t0 = Date()
        var steps: [Step] = [.down(pts[0])]
        if hold > 0 { steps.append(.wait(hold)) }
        var last = pts[0]
        var elapsed = hold
        for (i, p) in pts.enumerated().dropFirst() {
            let dt = min(0.5, max(0.004, (i - 1 < dts.count ? dts[i - 1] : 16) / 1000))
            let sub = Self.subdivide(last, p, step: subStep)    // a long hop is split, its time shared
            let segDt = dt / Double(sub.count)
            for q in sub {
                steps.append(.wait(segDt))
                steps.append(.move(q))
                elapsed += segDt
            }
            last = p
            if elapsed > 10 { break }
        }
        if release > 0 { steps.append(.wait(release)) }   // the finger rests on the target before lifting
        steps.append(.up(last))
        // v4.0.68: play() sends via root aiwhelper + per-app real sender instead of in-app touch()
        play(steps)
        var out: [String: Any] = ["dragged": true, "from": [Int(pts[0].x), Int(pts[0].y)], "to": [Int(last.x), Int(last.y)],
                                  "points": pts.count, "duration_ms": Int(Date().timeIntervalSince(t0) * 1000),
                                  "route": lastRoute, "sender": Self.hex(lastSender)]
        if let r = a["region"] { out["region"] = r }
        return out
    }

    // ------------------------------------------------------------------ ui_pinch (two fingers)
    private func fingerXY(_ p: CGPoint) -> (Double, Double) {
        let s = screen
        if touchCoords == "pixel" {
            let sc = nativeScale
            return (Double(p.x) * sc, Double(p.y) * sc)
        }
        return (Double(min(max(p.x / s.width, 0), 1)), Double(min(max(p.y / s.height, 0), 1)))
    }
    /// one hand event with two finger children (same field fixes as touch(): IsDisplayIntegrated 0xB0019, masks)
    func touch2(_ phase: Phase, _ a: CGPoint, _ b: CGPoint) {
        let t = mach_absolute_time()
        let touching: UInt8 = phase == .up ? 0 : 1
        let mask: UInt32
        switch phase {
        case .down: mask = 0x1 | 0x2 | 0x20
        case .move: mask = 0x4
        case .up:   mask = 0x1 | 0x2
        }
        guard let hand = hid.digitizer?(kCFAllocatorDefault, t, 3, 0, 0, mask, 0, 0, 0, 0, 0, 0, touching, touching, 0) else { return }
        let sid = activePref?.1 ?? touchSender
        hid.setInt?(hand, 4, 1)
        hid.setInt?(hand, 0xB0019, 1)
        for (i, p) in [a, b].enumerated() {
            let (x, y) = fingerXY(p)
            if let f = hid.finger?(kCFAllocatorDefault, t, UInt32(i + 1), UInt32(i + 2), mask, x, y, 0, touching == 1 ? 0.5 : 0, 0, touching, touching, 0) {
                hid.setInt?(f, 4, 1)
                hid.setInt?(f, 0xB0019, 1)
                hid.setFloat?(f, 0xB0014, touching == 1 ? 5 : 0)
                hid.setFloat?(f, 0xB0015, touching == 1 ? 5 : 0)
                hid.setSender?(f, sid)
                hid.append?(hand, f, 0)
                Unmanaged<AnyObject>.fromOpaque(f).release()
            }
        }
        injecting = true
        send(hand, sender: sid)
        injecting = false
    }
    func pinch(_ a: [String: Any]) throws -> [String: Any] {
        try needHID()
        guard let fs = a["fingers"] as? [Any], fs.count == 2 else { throw Fail(msg: "缺少 fingers（两根手指的轨迹）") }
        let f1 = Self.points(fs[0]).map { clampToScreen($0) }, f2 = Self.points(fs[1]).map { clampToScreen($0) }
        let n = min(f1.count, f2.count)
        guard n >= 2 else { throw Fail(msg: "每根手指至少两个点") }
        let dur = min(4, max(0.2, (DeviceBridge.number(a["duration_ms"]) ?? 600) / 1000))
        let t0 = Date()
        touch2(.down, f1[0], f2[0])
        Thread.sleep(forTimeInterval: 0.05)
        for i in 1..<n {
            Thread.sleep(forTimeInterval: dur / Double(n - 1))
            touch2(.move, f1[i], f2[i])
        }
        Thread.sleep(forTimeInterval: 0.04)
        touch2(.up, f1[n - 1], f2[n - 1])
        var out: [String: Any] = ["pinched": true, "points": n, "duration_ms": Int(Date().timeIntervalSince(t0) * 1000),
                                  "sender": Self.hex(activePref?.1 ?? touchSender)]
        if let r = a["region"] { out["region"] = r }
        return out
    }

    // ------------------------------------------------------------------ full-detail pixel compare
    /// luminance samples of the screen (rect in screen points, nil = whole screen below the status bar) every
    /// `stride` native pixels; empty without the capture entitlement
    func luma(_ rect: CGRect?, stride: Int) -> [UInt8] {
        guard hasCaptureEntitlement, let render = renderFn else { return [] }
        if Self.canvasSurf == nil { Self.canvasSurf = makeSurface() }
        guard let sv = Self.canvasSurf else { return [] }
        let (surf, w, h, bpr) = sv
        render(0, "LCD" as CFString, Unmanaged.passUnretained(surf).toOpaque(), 0, 0)
        IOSurfaceLock(surf, .readOnly, nil)
        defer { IOSurfaceUnlock(surf, .readOnly, nil) }
        let px = IOSurfaceGetBaseAddress(surf).assumingMemoryBound(to: UInt8.self)
        let sc = Double(w) / Double(max(1, screen.width))
        var x0 = 0, y0 = Int(Double(h) * 0.07), x1 = w, y1 = h
        if let r = rect {
            x0 = max(0, Int(Double(r.minX) * sc)); y0 = max(0, Int(Double(r.minY) * sc))
            x1 = min(w, Int(Double(r.maxX) * sc)); y1 = min(h, Int(Double(r.maxY) * sc))
        }
        guard x1 - x0 > 2, y1 - y0 > 2 else { return [] }
        let st = max(1, stride)
        var out: [UInt8] = []
        out.reserveCapacity(((x1 - x0) / st + 1) * ((y1 - y0) / st + 1))
        var y = y0
        while y < y1 {
            var x = x0
            let row = y * bpr
            while x < x1 {
                let o = row + x * 4
                out.append(UInt8((Int(px[o]) + 2 * Int(px[o + 1]) + Int(px[o + 2])) / 4))
                x += st
            }
            y += st
        }
        return out
    }
    /// stride that keeps a region at ≤ ~250k samples (full resolution for anything up to ~500x500 native px)
    private func regionStride(_ r: CGRect) -> Int {
        let sc = nativeScale
        let px = Double(r.width) * sc * Double(r.height) * sc
        return max(1, Int(ceil(sqrt(px / 250_000))))
    }

    func canvasPre(_ tool: String, _ a: [String: Any]) -> CanvasPre? {
        let gesture = ["ui_draw", "ui_drag", "ui_pinch"].contains(tool)
        guard gesture || (a["region_check"] as? Bool) == true, hasCaptureEntitlement else { return nil }
        var rect = Self.rectArg(a["region"])
        if rect == nil, tool == "ui_drag" {
            let pts = Self.points(a["path"])
            if !pts.isEmpty {
                let xs = pts.map { $0.x }, ys = pts.map { $0.y }
                rect = CGRect(x: xs.min()! - 24, y: ys.min()! - 24,
                              width: (xs.max()! - xs.min()!) + 48, height: (ys.max()! - ys.min()!) + 48)
            }
        }
        if rect == nil, tool == "ui_draw", let raw = a["strokes"] as? [Any] {
            let pts = raw.flatMap { Self.points($0) }
            if !pts.isEmpty {
                let xs = pts.map { $0.x }, ys = pts.map { $0.y }
                rect = CGRect(x: xs.min()! - 24, y: ys.min()! - 24,
                              width: (xs.max()! - xs.min()!) + 48, height: (ys.max()! - ys.min()!) + 48)
            }
        }
        if rect == nil, tool == "ui_swipe",
           let x1 = DeviceBridge.number(a["x1"]), let y1 = DeviceBridge.number(a["y1"]),
           let x2 = DeviceBridge.number(a["x2"]), let y2 = DeviceBridge.number(a["y2"]) {
            rect = CGRect(x: min(x1, x2) - 20, y: min(y1, y2) - 20, width: abs(x2 - x1) + 40, height: abs(y2 - y1) + 40)
        }
        if rect == nil, tool == "ui_tap", let x = DeviceBridge.number(a["x"]), let y = DeviceBridge.number(a["y"]) {
            rect = CGRect(x: x - 60, y: y - 60, width: 120, height: 120)
        }
        var r: CGRect? = nil
        if let want = rect {
            let cut = want.intersection(CGRect(origin: .zero, size: screen))
            if !cut.isNull && cut.width >= 2 && cut.height >= 2 { r = cut }
        }
        var region: [UInt8] = []
        if let rr = r { region = luma(rr, stride: regionStride(rr)) }
        return CanvasPre(rect: r, region: region, screen: luma(nil, stride: 3))
    }

    func canvasPost(_ pre: CanvasPre?, _ r: inout [String: Any]) {
        guard let pre = pre else { return }
        if r["verify_ms"] == nil { Thread.sleep(forTimeInterval: 0.25) }   // no verification read waited for the screen
        let full = luma(nil, stride: 3)
        if !pre.screen.isEmpty, pre.screen.count == full.count {
            var diff = 0
            for i in 0..<full.count where abs(Int(full[i]) - Int(pre.screen[i])) > 10 { diff += 1 }
            r["screen_identical"] = diff == 0
            // v4.0.68: thin strokes on a canvas miss pixelSig()'s 32x64 grid; if full-detail luma changed clearly, mark changed
            if pre.rect == nil && diff >= 12 {
                r["changed"] = true
                if (r["note"] as? String)?.contains("界面没有变化") == true { r.removeValue(forKey: "note") }
            }
        }
        guard let rect = pre.rect, !pre.region.isEmpty else { return }
        let now = luma(rect, stride: regionStride(rect))
        guard now.count == pre.region.count else { return }
        var n = 0
        for i in 0..<now.count where abs(Int(now[i]) - Int(pre.region[i])) > 24 { n += 1 }
        // noise threshold scales with the region: ≥ 3 samples and ≥ 0.02 % of them
        let threshold = max(3, Int(Double(now.count) * 0.0002))
        let frac = n >= threshold ? Double(n) / Double(now.count) : 0
        r["region_change"] = (frac * 100000).rounded() / 100000
        r["region_changed_px"] = n
        r["region"] = [Int(rect.minX), Int(rect.minY), Int(rect.width), Int(rect.height)]
        if frac > 0 {
            r["changed"] = true
            if (r["note"] as? String)?.contains("界面没有变化") == true { r.removeValue(forKey: "note") }
        }
    }
}
