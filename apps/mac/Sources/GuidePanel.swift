import AppKit

/// Transient, click-through teaching marker. Screen capture already excludes the AIW app.
@MainActor
enum GuidePanel {
    private static var current: NSPanel?

    private static var guideID = ""
    static func clear(_ id: String) {
        guard !id.isEmpty, id == guideID else { return }
        current?.orderOut(nil)
        current = nil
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
        let panel = NSPanel(contentRect: f, styleMask: [.borderless, .nonactivatingPanel], backing: .buffered, defer: false)
        panel.isOpaque = false
        panel.backgroundColor = .clear
        panel.hasShadow = false
        panel.level = .floating
        panel.ignoresMouseEvents = true
        panel.sharingType = .none
        let ring = NSView(frame: NSRect(x: center.x - f.minX - 23, y: center.y - f.minY - 23, width: 46, height: 46))
        ring.wantsLayer = true
        ring.layer?.cornerRadius = 23
        ring.layer?.borderWidth = 4
        ring.layer?.borderColor = NSColor.systemOrange.cgColor
        ring.layer?.backgroundColor = NSColor.systemOrange.withAlphaComponent(0.16).cgColor
        let label = NSTextField(wrappingLabelWithString: String(m.s("hint").prefix(100)))
        label.textColor = .white
        label.font = .systemFont(ofSize: 15, weight: .semibold)
        label.alignment = .center
        let width = min(320, f.width - 32)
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
}
