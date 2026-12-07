import Foundation

// v4.0.28 语音控制 / 后台保活 / 微信通话 的音频让路决策（纯函数，不碰 AVAudioSession / UIKit，便于测试）。
//
// 4.0.27 的根因之一：一次打断 .began 会把全局 externalInterrupted 锁死，只有 .ended 才解开；而 isOtherAudioPlaying
// （切到放视频/音乐/微信语音的 App 就为 true）被当成「外部通话」。球球通话里切 App → 引擎被停、会话被关、watchdog
// 因让路条件永远成立不再重启 → 后台没有音频 → 25 秒后被挂起 → socket 断开 → 服务端 60 秒后结束通话。
// （另一个根因是常驻录音的离线语音唤醒抢微信麦克风；该功能已整体删除，只保留 Siri 唤醒球球。）
//
// v4.0.28 的规则：
// - 空闲保活只用静音 .playback + .mixWithOthers（不录音），只在真实通话迹象时退出；迹象消失稳定几秒后恢复。
// - 轮询（ExternalAudioGuard）只在静音保活或球球通话进行时运行，其余时间完全停止；锁屏时降到每 3 秒一次。
// - 「语音控制」(球球通话，用户正在和 Aiw 说话) 是用户主动的：切 App / 别的 App 出声 / Siri 都只是可恢复的打断，
//   不关会话、不锁全局，引擎按退避自动重启；只有真实通话（系统/CallKit 通话，或前台是通话 App 时被打断）才让路，
//   让路后轮询到外部声音结束（不再等 .ended）就恢复。
// - 绝不用私有 API 抢别的 App 的音频：恢复永远只在外部迹象消失之后。
struct AudioSignals: Equatable {
    var systemCall = false            // CXCallObserver: 电话 / FaceTime / CallKit VoIP 通话未结束
    var silenceHint = false           // AVAudioSession.secondaryAudioShouldBeSilencedHint
    var otherAudioPlaying = false     // AVAudioSession.isOtherAudioPlaying
    var interruptedAt: TimeInterval?  // 最近一次没有 .ended 的打断 .began（systemUptime）
    var voipAppFront = false          // 前台是语音/视频通话 App（巨魔 SpringBoardServices 读前台 bundle）
    var foreground = false            // Aiw 自己在前台
    var now: TimeInterval = 0         // systemUptime
}

enum VoiceAudioPolicy {
    /// 语音/视频通话类 App（微信、QQ、会议、电话、FaceTime…）：前台是它们时，打断/出声按真实通话处理
    static let voipBundles: Set<String> = [
        "com.tencent.xin",            // 微信
        "com.tencent.mqq",            // QQ
        "com.tencent.tim",            // TIM
        "com.tencent.ww",             // 企业微信
        "com.tencent.meeting",        // 腾讯会议
        "com.alibaba.DingTalk",       // 钉钉（旧 bundle）
        "com.laiwang.DingTalk",       // 钉钉
        "com.bytedance.ee.lark",      // 飞书
        "us.zoom.videomeetings",      // Zoom
        "com.apple.mobilephone",      // 电话
        "com.apple.facetime",         // FaceTime
        "com.apple.InCallService",    // 系统通话界面
        "com.apple.VoiceMemos",       // 语音备忘录
    ]

    static func isVoipApp(_ bundle: String?) -> Bool {
        guard let b = bundle, !b.isEmpty else { return false }
        return voipBundles.contains(b)
    }

    /// 打断 .began 之后一直没有 .ended：最多算这么久（防止 4.0.27 那样永久锁死）
    static let interruptLatchMax: TimeInterval = 120
    /// 打断没有 .ended 时，至少过这么久且外部迹象全无才当作已结束
    static let interruptLatchMin: TimeInterval = 20
    /// 外部迹象消失后要稳定这么久才恢复（静音保活 / 球球通话）
    static let keepAliveSettle: TimeInterval = 3
    static let callSettle: TimeInterval = 1.5
    /// ExternalAudioGuard 轮询间隔：亮屏 1 秒，锁屏 3 秒
    static let pollInterval: TimeInterval = 1
    static let lockedPollInterval: TimeInterval = 3
    /// 球球通话引擎被打断后的重启退避：0.5, 1, 2, 4, 8, 8 … 秒
    static let callRetryMax: TimeInterval = 8

    static func interruptionLive(_ s: AudioSignals) -> Bool {
        guard let t = s.interruptedAt else { return false }
        return s.now - t < interruptLatchMax
    }

    /// 一个没有 .ended 的打断可以当作结束了吗（外部迹象全无且已过 interruptLatchMin，或已过 interruptLatchMax）
    static func interruptionLatchExpired(_ s: AudioSignals) -> Bool {
        guard let t = s.interruptedAt else { return true }
        let age = s.now - t
        if age >= interruptLatchMax { return true }
        return age >= interruptLatchMin && !s.systemCall && !s.silenceHint && !s.otherAudioPlaying && !s.voipAppFront
    }

    /// 真实的外部通话迹象（系统/CallKit 通话、未结束的打断、前台通话 App 正在出声）
    static func externalCallLikely(_ s: AudioSignals) -> Bool {
        if s.systemCall || interruptionLive(s) { return true }
        return s.voipAppFront && (s.silenceHint || s.otherAudioPlaying)
    }

    /// 让路原因（排查日志用）
    static func yieldReason(_ s: AudioSignals) -> String {
        if s.systemCall { return "系统/CallKit 通话" }
        if s.voipAppFront { return "前台是通话类 App（微信/QQ/会议/电话）" }
        if s.silenceHint { return "其他 App 独占音频" }
        if s.interruptedAt != nil { return "音频被打断" }
        if s.otherAudioPlaying { return "其他 App 正在出声" }
        return "外部语音"
    }

    /// 外部音频轮询要不要跑、多久一次：只在静音保活（在跑或让路待恢复）或球球通话进行时；锁屏 3 秒；否则 nil = 完全停止
    static func guardPollInterval(keepAliveActive: Bool, callLive: Bool, locked: Bool) -> TimeInterval? {
        guard keepAliveActive || callLive else { return nil }
        return locked ? lockedPollInterval : pollInterval
    }

    /// 静音 .playback 保活循环（不录音、可混音）要退出吗：只为真实通话迹象 / 外部非混音音频
    static func silentLoopMustYield(_ s: AudioSignals) -> Bool {
        externalCallLikely(s) || s.silenceHint
    }

    /// 让路中的消费者能恢复吗：外部迹象已消失 settle 秒，且过了冷却期
    static func mayResume(clearSince: TimeInterval?, now: TimeInterval, settle: TimeInterval,
                          cooldownUntil: TimeInterval = 0) -> Bool {
        guard let c = clearSince else { return false }
        return now - c >= settle && now >= cooldownUntil
    }

    /// 「外部迹象消失」的起点：有迹象 → nil；刚消失 → now；持续消失 → 原值
    static func nextClearSince(_ prev: TimeInterval?, blocked: Bool, now: TimeInterval) -> TimeInterval? {
        if blocked { return nil }
        return prev ?? now
    }

    enum CallInterruption: Equatable {
        case stale          // 打断来自 Aiw 曾被挂起（appWasSuspended），只需重启引擎
        case yieldExternal  // 真实通话：停引擎、关会话、等外部声音消失
        case recover        // 切 App / 别的 App 出声 / Siri：不关会话，按退避自动重启
    }

    /// 球球通话（语音控制）收到打断 .began 时怎么办
    static func callOnInterruptionBegan(_ s: AudioSignals, wasSuspended: Bool) -> CallInterruption {
        if wasSuspended { return .stale }
        if s.systemCall { return .yieldExternal }
        if s.voipAppFront { return .yieldExternal }   // 前台微信/电话/会议拿走了音频（通话或按住说话）
        return .recover
    }

    /// 球球通话让路后，外部声音还在吗（还在就不恢复）
    static func callYieldHolds(_ s: AudioSignals) -> Bool {
        s.systemCall || s.silenceHint || s.otherAudioPlaying
    }

    /// 球球通话现在能不能（重）启动引擎
    static func callMayRestart(_ s: AudioSignals, yielded: Bool) -> Bool {
        if s.systemCall { return false }
        if yielded && callYieldHolds(s) { return false }
        return true
    }

    /// 球球通话引擎第 n 次自动重启前等待多久
    static func callRetryDelay(attempt: Int) -> TimeInterval {
        guard attempt > 0 else { return 0.5 }
        return min(callRetryMax, 0.5 * pow(2.0, Double(min(attempt, 10))))
    }
}
