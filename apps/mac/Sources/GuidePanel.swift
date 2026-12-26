import AppKit

/// Skydive-style universal click-through screen annotation overlay + transient teaching marker.
/// Works over ANY foreground app or window (Word, PDF/Preview, Images, Browsers, Full-Screen Spaces)
/// without modifying the underlying file or blocking mouse/keyboard input.
@MainActor
enum GuidePanel {
    private static var current: NSPanel?
    private static var guideID = ""

    // Persistent Skydive annotation layer + small clickable "清除标注" HUD pill
    private static var canvasPanel: NSPanel?
    private static var pillPanel: NSPanel?
    private static var activeItems: [[String: Any]] = []
    private static var clearGeneration: Int = 0

    static func clear(_ id: String) {
        guard !id.isEmpty, id == guideID else { return }
        current?.orderOut(nil)
        current = nil
    }

    static func clearAnnotations() {
        clearGeneration &+= 1
        activeItems.removeAll()
        canvasPanel?.orderOut(nil)
        canvasPanel = nil
        pillPanel?.orderOut(nil)
        pillPanel = nil
    }

    static func show(_ m: JSON) {
        guideID = m.s("id")
        current?.orderOut(nil)
        current = nil
        guard !MacControl.shared.stopped, let screen = NSScreen.screens.first,
              let x = m.d("nx"), let y = m.d("ny"), (0...1000).contains(x), (0...1000).contains(y),
              let front = NSWorkspace.shared.frontmostApplication?.bundleIdentifier,
              front == m.s("foreground") else { return }
        let f = screen.frame
        let center = NSPoint(x: f.minX + f.width * x / 1000, y: f.maxY - f.height * y / 1000)
        let panel = makeOverlayPanel(frame: f, clickThrough: true)
        let ring = NSView(frame: NSRect(x: center.x - f.minX - 23, y: center.y - f.minY - 23, width: 46, height: 46))
        ring.wantsLayer = true
        ring.layer?.cornerRadius = 23
        ring.layer?.borderWidth = 4
        ring.layer?.borderColor = NSColor.systemOrange.cgColor
        ring.layer?.backgroundColor = NSColor.systemOrange.withAlphaComponent(0.16).cgColor
        let label = NSTextField(wrappingLabelWithString: String(m.s("hint").prefix(120)))
        label.textColor = .white
        label.font = .systemFont(ofSize: 15, weight: .semibold)
        label.alignment = .center
        let width = min(340, f.width - 32)
        let left = min(max(12, center.x - f.minX - width / 2), f.width - width - 12)
        let bottom = center.y - f.minY > 142 ? center.y - f.minY - 130 : center.y - f.minY + 34
        let box = NSView(frame: NSRect(x: left, y: bottom, width: width, height: 96))
        box.wantsLayer = true
        box.layer?.cornerRadius = 12
        box.layer?.backgroundColor = NSColor.black.withAlphaComponent(0.84).cgColor
        label.frame = box.bounds.insetBy(dx: 12, dy: 10)
        box.addSubview(label)
        panel.contentView?.addSubview(box)
        panel.contentView?.addSubview(ring)
        panel.orderFrontRegardless()
        current = panel
        DispatchQueue.main.asyncAfter(deadline: .now() + 7) {
            if current === panel { panel.orderOut(nil); current = nil }
        }
    }

    static func annotate(_ m: JSON) {
        if m.s("action") == "clear" {
            clearAnnotations()
            return
        }
        guard !MacControl.shared.stopped, let screen = NSScreen.screens.first else { return }
        let incoming = (m["items"] as? [[String: Any]]) ?? []
        guard !incoming.isEmpty else { return }

        if m.b("append") {
            activeItems.append(contentsOf: incoming)
            if activeItems.count > 24 {
                activeItems = Array(activeItems.suffix(24))
            }
        } else {
            activeItems = Array(incoming.prefix(24))
        }

        let f = screen.frame
        if canvasPanel == nil || canvasPanel?.frame != f {
            canvasPanel?.orderOut(nil)
            canvasPanel = makeOverlayPanel(frame: f, clickThrough: true)
        }
        let view = AnnotationCanvasView(frame: NSRect(origin: .zero, size: f.size), items: activeItems)
        canvasPanel?.contentView = view
        canvasPanel?.orderFrontRegardless()

        showDismissPill(on: screen, count: activeItems.count)

        clearGeneration &+= 1
        let gen = clearGeneration
        let dur = min(600.0, max(10.0, m.d("duration_s") ?? 180.0))
        DispatchQueue.main.asyncAfter(deadline: .now() + dur) {
            if clearGeneration == gen {
                clearAnnotations()
            }
        }
    }

    private static func makeOverlayPanel(frame: NSRect, clickThrough: Bool) -> NSPanel {
        let panel = NSPanel(contentRect: frame, styleMask: [.borderless, .nonactivatingPanel],
                            backing: .buffered, defer: false)
        panel.isOpaque = false
        panel.backgroundColor = .clear
        panel.hasShadow = !clickThrough
        panel.level = .floating
        panel.ignoresMouseEvents = clickThrough
        panel.sharingType = .none
        panel.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .stationary]
        return panel
    }

    private static func showDismissPill(on screen: NSScreen, count: Int) {
        let vf = screen.visibleFrame
        let pw: CGFloat = 144
        let ph: CGFloat = 32
        let rect = NSRect(x: vf.maxX - pw - 16, y: vf.maxY - ph - 12, width: pw, height: ph)
        if pillPanel == nil {
            pillPanel = makeOverlayPanel(frame: rect, clickThrough: false)
        } else {
            pillPanel?.setFrame(rect, display: true)
        }
        let container = DismissPillView(frame: NSRect(origin: .zero, size: rect.size),
                                        title: "✕ 清除标注 (\(count))") {
            GuidePanel.clearAnnotations()
        }
        pillPanel?.contentView = container
        pillPanel?.orderFrontRegardless()
    }
}

private final class DismissPillView: NSView {
    private let onTap: () -> Void

    init(frame: NSRect, title: String, onTap: @escaping () -> Void) {
        self.onTap = onTap
        super.init(frame: frame)
        wantsLayer = true
        layer?.cornerRadius = frame.height / 2
        layer?.backgroundColor = NSColor(calibratedWhite: 0.08, alpha: 0.86).cgColor
        layer?.borderWidth = 1.2
        layer?.borderColor = NSColor.systemOrange.withAlphaComponent(0.85).cgColor

        let lbl = NSTextField(labelWithString: title)
        lbl.font = .systemFont(ofSize: 12.5, weight: .semibold)
        lbl.textColor = .white
        lbl.alignment = .center
        lbl.frame = NSRect(x: 8, y: (frame.height - 18) / 2, width: frame.width - 16, height: 18)
        addSubview(lbl)
    }

    @available(*, unavailable)
    required init?(coder: NSCoder) { fatalError() }

    override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }

    override func mouseDown(with event: NSEvent) {
        onTap()
    }
}

private final class AnnotationCanvasView: NSView {
    private let items: [[String: Any]]

    init(frame: NSRect, items: [[String: Any]]) {
        self.items = items
        super.init(frame: frame)
        wantsLayer = true
        layer?.backgroundColor = NSColor.clear.cgColor
    }

    @available(*, unavailable)
    required init?(coder: NSCoder) { fatalError() }

    override var isFlipped: Bool { true }   // top-left (0,0) matches 0..1000 screen coordinates directly!

    private func num(_ d: [String: Any], _ k: String) -> CGFloat? {
        if let v = d[k] as? Double { return CGFloat(v) }
        if let v = d[k] as? Int { return CGFloat(v) }
        if let v = d[k] as? NSNumber { return CGFloat(v.doubleValue) }
        if let s = d[k] as? String, let v = Double(s) { return CGFloat(v) }
        return nil
    }

    private func pt(_ nx: CGFloat, _ ny: CGFloat) -> NSPoint {
        NSPoint(x: bounds.width * min(max(nx, 0), 1000) / 1000.0,
                y: bounds.height * min(max(ny, 0), 1000) / 1000.0)
    }

    private func palette(_ raw: String) -> NSColor {
        switch raw.lowercased() {
        case "red", "红", "红色": return .systemRed
        case "green", "绿", "绿色": return .systemGreen
        case "blue", "蓝", "蓝色": return .systemBlue
        case "yellow", "黄", "黄色": return .systemYellow
        case "purple", "紫", "紫色": return .systemPurple
        case "cyan", "青": return .systemTeal
        default: return .systemOrange
        }
    }

    override func draw(_ dirtyRect: NSRect) {
        super.draw(dirtyRect)
        guard let ctx = NSGraphicsContext.current?.cgContext else { return }
        ctx.saveGState()
        defer { ctx.restoreGState() }

        var placedCards: [NSRect] = []
        for item in items {
            let kind = ((item["kind"] as? String) ?? "callout").lowercased()
            let color = palette((item["color"] as? String) ?? (kind == "text" ? "red" : "orange"))
            let text = ((item["text"] as? String) ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
            let title = ((item["title"] as? String) ?? "").trimmingCharacters(in: .whitespacesAndNewlines)

            switch kind {
            case "text", "ink":
                let nx = num(item, "nx") ?? 500
                let ny = num(item, "ny") ?? 500
                let p = pt(nx, ny)
                let fontSize = min(max(num(item, "size") ?? 20, 13), 44)
                drawInkText(text.isEmpty ? title : text, at: p, color: color, size: fontSize)

            case "box", "rect":
                let nx = num(item, "nx") ?? 500
                let ny = num(item, "ny") ?? 500
                let rect: NSRect
                if let nx2 = num(item, "nx2"), let ny2 = num(item, "ny2") {
                    let p1 = pt(min(nx, nx2), min(ny, ny2))
                    let p2 = pt(max(nx, nx2), max(ny, ny2))
                    rect = NSRect(x: p1.x, y: p1.y, width: max(16, p2.x - p1.x), height: max(16, p2.y - p1.y))
                } else {
                    let w = bounds.width * min(max(num(item, "w") ?? 120, 15), 950) / 1000.0
                    let h = bounds.height * min(max(num(item, "h") ?? 60, 15), 950) / 1000.0
                    let c = pt(nx, ny)
                    rect = NSRect(x: c.x - w / 2, y: c.y - h / 2, width: w, height: h)
                }
                let path = NSBezierPath(roundedRect: rect, xRadius: 8, yRadius: 8)
                color.withAlphaComponent(0.11).setFill()
                path.fill()
                color.setStroke()
                path.lineWidth = 3.0
                path.stroke()
                if !text.isEmpty || !title.isEmpty {
                    drawCalloutCard(anchor: NSPoint(x: rect.maxX, y: rect.midY), preferredBox: nil,
                                    title: title, text: text, color: color, drawAnchorDot: false, placed: &placedCards)
                }

            case "circle", "oval":
                let nx = num(item, "nx") ?? 500
                let ny = num(item, "ny") ?? 500
                let c = pt(nx, ny)
                let rSpec = num(item, "r")
                let w = rSpec != nil ? (bounds.width * min(max(rSpec! * 2, 20), 900) / 1000.0)
                                     : (bounds.width * min(max(num(item, "w") ?? 90, 20), 900) / 1000.0)
                let h = rSpec != nil ? w : (bounds.height * min(max(num(item, "h") ?? 60, 20), 900) / 1000.0)
                let rect = NSRect(x: c.x - w / 2, y: c.y - h / 2, width: w, height: h)
                let path = NSBezierPath(ovalIn: rect)
                color.withAlphaComponent(0.12).setFill()
                path.fill()
                color.setStroke()
                path.lineWidth = 3.2
                path.stroke()
                if !text.isEmpty || !title.isEmpty {
                    drawCalloutCard(anchor: NSPoint(x: rect.maxX, y: rect.midY), preferredBox: nil,
                                    title: title, text: text, color: color, drawAnchorDot: false, placed: &placedCards)
                }

            case "arrow":
                let toP = pt(num(item, "nx") ?? 500, num(item, "ny") ?? 500)
                let fromP = pt(num(item, "from_nx") ?? max(0, (num(item, "nx") ?? 500) - 110),
                               num(item, "from_ny") ?? max(0, (num(item, "ny") ?? 500) - 70))
                drawArrow(from: fromP, to: toP, color: color, width: 3.2)
                if !text.isEmpty || !title.isEmpty {
                    drawBadge(title.isEmpty ? text : "\(title)：\(text)", near: fromP, color: color)
                }

            case "stroke", "freehand":
                if let rawPts = item["points"] as? [[Any]], rawPts.count >= 2 {
                    var pts: [NSPoint] = []
                    for rp in rawPts {
                        if rp.count >= 2,
                           let x = (rp[0] as? NSNumber)?.doubleValue,
                           let y = (rp[1] as? NSNumber)?.doubleValue {
                            pts.append(pt(CGFloat(x), CGFloat(y)))
                        }
                    }
                    if pts.count >= 2 {
                        let path = NSBezierPath()
                        path.lineCapStyle = .round
                        path.lineJoinStyle = .round
                        path.lineWidth = 3.5
                        path.move(to: pts[0])
                        for p in pts.dropFirst() { path.line(to: p) }
                        color.setStroke()
                        path.stroke()
                        if !text.isEmpty {
                            drawBadge(text, near: pts.last!, color: color)
                        }
                    }
                }

            default:   // "callout" / "note"
                let anchor = pt(num(item, "nx") ?? 500, num(item, "ny") ?? 500)
                var pref: NSPoint? = nil
                if let bx = num(item, "box_nx"), let by = num(item, "box_ny") {
                    pref = pt(bx, by)
                }
                drawCalloutCard(anchor: anchor, preferredBox: pref, title: title,
                                text: text.isEmpty ? "此处重点" : text, color: color,
                                drawAnchorDot: true, placed: &placedCards)
            }
        }
    }

    private func drawInkText(_ str: String, at p: NSPoint, color: NSColor, size: CGFloat) {
        guard !str.isEmpty else { return }
        let font = NSFont.systemFont(ofSize: size, weight: .bold)
        let para = NSMutableParagraphStyle()
        para.lineSpacing = 2
        let attrs: [NSAttributedString.Key: Any] = [
            .font: font,
            .foregroundColor: color,
            .paragraphStyle: para,
        ]
        let ns = str as NSString
        let box = ns.boundingRect(with: NSSize(width: min(440, bounds.width * 0.6), height: 400),
                                  options: [.usesLineFragmentOrigin, .usesFontLeading], attributes: attrs)
        let drawOrigin = NSPoint(
            x: min(max(8, p.x - 4), bounds.width - box.width - 16),
            y: min(max(8, p.y - box.height * 0.55), bounds.height - box.height - 12)
        )
        let bgRect = NSRect(x: drawOrigin.x - 6, y: drawOrigin.y - 3,
                            width: ceil(box.width) + 12, height: ceil(box.height) + 6)
        let bg = NSBezierPath(roundedRect: bgRect, xRadius: 6, yRadius: 6)
        NSColor(calibratedWhite: 1.0, alpha: 0.86).setFill()
        bg.fill()
        color.withAlphaComponent(0.55).setStroke()
        bg.lineWidth = 1.4
        bg.stroke()
        ns.draw(in: NSRect(origin: drawOrigin, size: NSSize(width: ceil(box.width) + 2, height: ceil(box.height) + 2)),
                withAttributes: attrs)
    }

    private func drawBadge(_ str: String, near p: NSPoint, color: NSColor) {
        guard !str.isEmpty else { return }
        let attrs: [NSAttributedString.Key: Any] = [
            .font: NSFont.systemFont(ofSize: 13.5, weight: .semibold),
            .foregroundColor: NSColor.white,
        ]
        let ns = String(str.prefix(120)) as NSString
        let sz = ns.boundingRect(with: NSSize(width: 300, height: 120),
                                 options: [.usesLineFragmentOrigin, .usesFontLeading], attributes: attrs).size
        let w = ceil(sz.width) + 18
        let h = ceil(sz.height) + 10
        let rect = NSRect(
            x: min(max(12, p.x - w / 2), bounds.width - w - 12),
            y: min(max(16, p.y - h - 8), bounds.height - h - 16),
            width: w, height: h
        )
        let path = NSBezierPath(roundedRect: rect, xRadius: 8, yRadius: 8)
        NSColor(calibratedRed: 0.08, green: 0.09, blue: 0.12, alpha: 0.90).setFill()
        path.fill()
        color.setStroke()
        path.lineWidth = 2.0
        path.stroke()
        ns.draw(in: rect.insetBy(dx: 9, dy: 5), withAttributes: attrs)
    }

    private func drawArrow(from a: NSPoint, to b: NSPoint, color: NSColor, width: CGFloat) {
        let dx = b.x - a.x
        let dy = b.y - a.y
        let len = hypot(dx, dy)
        guard len > 4 else { return }
        let line = NSBezierPath()
        line.lineWidth = width
        line.lineCapStyle = .round
        line.move(to: a)
        line.line(to: b)
        color.setStroke()
        line.stroke()

        let headLen: CGFloat = min(15, max(9, len * 0.28))
        let angle = atan2(dy, dx)
        let spread: CGFloat = .pi / 6.2
        let p1 = NSPoint(x: b.x - headLen * cos(angle - spread), y: b.y - headLen * sin(angle - spread))
        let p2 = NSPoint(x: b.x - headLen * cos(angle + spread), y: b.y - headLen * sin(angle + spread))
        let head = NSBezierPath()
        head.move(to: b)
        head.line(to: p1)
        head.line(to: p2)
        head.close()
        color.setFill()
        head.fill()
    }

    private func drawCalloutCard(anchor: NSPoint, preferredBox: NSPoint?, title: String, text: String,
                                 color: NSColor, drawAnchorDot: Bool, placed: inout [NSRect]) {
        let maxW: CGFloat = min(350, bounds.width * 0.36)
        let para = NSMutableParagraphStyle()
        para.lineSpacing = 3.5

        let bodyAttrs: [NSAttributedString.Key: Any] = [
            .font: NSFont.systemFont(ofSize: 14.5, weight: .medium),
            .foregroundColor: NSColor.white,
            .paragraphStyle: para,
        ]
        let titleAttrs: [NSAttributedString.Key: Any] = [
            .font: NSFont.systemFont(ofSize: 13.0, weight: .bold),
            .foregroundColor: color,
        ]

        let bodyNS = String(text.prefix(400)) as NSString
        let bodyRect = bodyNS.boundingRect(with: NSSize(width: maxW - 28, height: 420),
                                           options: [.usesLineFragmentOrigin, .usesFontLeading],
                                           attributes: bodyAttrs)
        var titleH: CGFloat = 0
        var titleW: CGFloat = 0
        if !title.isEmpty {
            let tRect = (String(title.prefix(50)) as NSString).boundingRect(
                with: NSSize(width: maxW - 28, height: 40),
                options: [.usesLineFragmentOrigin, .usesFontLeading], attributes: titleAttrs)
            titleH = ceil(tRect.height) + 6
            titleW = ceil(tRect.width)
        }

        let cardW = min(maxW, max(150, max(ceil(bodyRect.width), titleW) + 28))
        let cardH = ceil(bodyRect.height) + titleH + 24

        // Place card cleanly to the right of anchor if room, else to the left, avoiding overlap with earlier cards
        var origin: NSPoint
        if let pref = preferredBox {
            origin = NSPoint(x: pref.x - cardW / 2, y: pref.y - cardH / 2)
        } else {
            let rightX = anchor.x + 42
            let leftX = anchor.x - cardW - 42
            let x = (rightX + cardW <= bounds.width - 16) ? rightX : max(16, leftX)
            origin = NSPoint(x: x, y: anchor.y - cardH / 2)
        }
        origin.x = min(max(14, origin.x), bounds.width - cardW - 14)
        origin.y = min(max(44, origin.y), bounds.height - cardH - 18)

        var cardRect = NSRect(origin: origin, size: NSSize(width: cardW, height: cardH))
        for _ in 0..<5 {
            if let hit = placed.first(where: { $0.insetBy(dx: -6, dy: -6).intersects(cardRect) }) {
                let downY = hit.maxY + 10
                if downY + cardH <= bounds.height - 16 {
                    cardRect.origin.y = downY
                } else {
                    cardRect.origin.y = max(44, hit.minY - cardH - 10)
                }
            } else {
                break
            }
        }
        placed.append(cardRect)

        // Leader arrow from card nearest edge to target anchor
        let startX = anchor.x < cardRect.minX ? cardRect.minX : (anchor.x > cardRect.maxX ? cardRect.maxX : cardRect.midX)
        let startY = min(max(cardRect.minY + 14, anchor.y), cardRect.maxY - 14)
        let edgePt = NSPoint(x: startX, y: startY)
        if hypot(anchor.x - edgePt.x, anchor.y - edgePt.y) > 12 {
            let stopDist: CGFloat = drawAnchorDot ? 11 : 3
            let dx = anchor.x - edgePt.x, dy = anchor.y - edgePt.y
            let d = max(1, hypot(dx, dy))
            let tip = NSPoint(x: anchor.x - dx / d * stopDist, y: anchor.y - dy / d * stopDist)
            drawArrow(from: edgePt, to: tip, color: color, width: 2.6)
        }

        if drawAnchorDot {
            let ringRect = NSRect(x: anchor.x - 10, y: anchor.y - 10, width: 20, height: 20)
            let ring = NSBezierPath(ovalIn: ringRect)
            color.withAlphaComponent(0.22).setFill()
            ring.fill()
            color.setStroke()
            ring.lineWidth = 2.8
            ring.stroke()
        }

        // Shadow + translucent dark glass card
        let shadow = NSShadow()
        shadow.shadowColor = NSColor.black.withAlphaComponent(0.38)
        shadow.shadowBlurRadius = 12
        shadow.shadowOffset = NSSize(width: 0, height: -3)
        NSGraphicsContext.saveGraphicsState()
        shadow.set()
        let cardPath = NSBezierPath(roundedRect: cardRect, xRadius: 12, yRadius: 12)
        NSColor(calibratedRed: 0.08, green: 0.09, blue: 0.12, alpha: 0.92).setFill()
        cardPath.fill()
        NSGraphicsContext.restoreGraphicsState()

        color.withAlphaComponent(0.92).setStroke()
        cardPath.lineWidth = 2.2
        cardPath.stroke()

        // Left accent bar
        let barRect = NSRect(x: cardRect.minX + 5, y: cardRect.minY + 10, width: 3.5, height: max(12, cardRect.height - 20))
        color.setFill()
        NSBezierPath(roundedRect: barRect, xRadius: 1.8, yRadius: 1.8).fill()

        var textY = cardRect.minY + 12
        if !title.isEmpty {
            (String(title.prefix(50)) as NSString).draw(
                in: NSRect(x: cardRect.minX + 15, y: textY, width: cardW - 26, height: titleH),
                withAttributes: titleAttrs)
            textY += titleH
        }
        bodyNS.draw(in: NSRect(x: cardRect.minX + 15, y: textY, width: cardW - 26, height: ceil(bodyRect.height) + 4),
                    withAttributes: bodyAttrs)
    }
}
