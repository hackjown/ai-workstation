import UIKit
import QuartzCore

/// v4.0.20 「强制 120Hz」 (设置, default off). Info.plist's CADisableMinimumFrameDurationOnPhone already lets animations
/// (TimelineView, scrolling, SwiftUI transitions) run at up to 120 Hz on ProMotion iPhones; iOS still lowers the rate
/// whenever nothing moves. With this switch on, a CADisplayLink asking for 80-120 Hz (preferred 120) runs while the app
/// is in the foreground, so ProMotion stays high even when the screen is idle; it is invalidated in the background.
/// It cannot truly force 120 Hz: iOS still caps the rate in Low Power Mode (60 Hz), under thermal throttling, and on
/// non-ProMotion screens - preferredFrameRateRange is only a request. Costs some battery while on.
final class HighRefresh {
    static let shared = HighRefresh()
    static let key = "force120Hz"
    private var link: CADisplayLink?

    /// Keep the display link only while the switch is on and the app is in the foreground.
    func update(enabled: Bool, foreground: Bool) {
        if enabled && foreground { start() } else { stop() }
    }

    private func start() {
        guard link == nil else { return }
        let l = CADisplayLink(target: self, selector: #selector(tick(_:)))
        l.preferredFrameRateRange = CAFrameRateRange(minimum: 80, maximum: 120, preferred: 120)
        l.add(to: .main, forMode: .common)
        link = l
    }

    func stop() {
        link?.invalidate()
        link = nil
    }

    @objc private func tick(_ l: CADisplayLink) {}   // nothing to draw: the link's frame-rate request is the point
}
