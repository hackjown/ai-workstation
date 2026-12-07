import Foundation

// v4.0.28 语音控制 / 后台保活 / 微信通话 的音频让路决策（纯函数，不碰 AVAudioSession / UIKit，便于测试）。
//
// 4.0.27 仍失败的根因：
// 1. 离线语音唤醒（VoiceWake）用 .playAndRecord + .mixWithOthers 持续录音。可混音的会话在微信语音/视频通话开始时
//    收不到 AVAudioSession 打断，silenceSecondaryAudioHint 通知又只发给前台 App；10 秒 watchdog 只会「重启」停掉的
//    引擎、从不「停止」正在录音的引擎 —— 于是后台的 Aiw 一直占着麦克风，微信提示「其他程序占用」。
// 2. 一次打断 .began 会把全局 externalInterrupted 锁死，只有 .ended 才解开；而 isOtherAudioPlaying（切到放视频/音乐/
//    微信语音的 App 就为 true）被当成「外部通话」。球球通话里切 App → 引擎被停、会话被关、watchdog 因让路条件永远
//    成立不再重启 → 后台没有音频 → 25 秒后被挂起 → socket 断开 → 服务端 60 秒后结束通话（用户看到的「中断、退出」）。
//
// v4.0.28 的规则：
// - 「空闲」(唤醒监听) 是最低优先级：任何外部语音迹象（系统/CallKit 通话、secondaryAudioShouldBeSilencedHint、后台时
//   其他 App 在出声、未结束的打断、前台是微信/QQ/会议等通话 App、麦克风被抢 = 输入全零/回调停了）都立即释放麦克风；
//   一秒一次轮询（ExternalAudioGuard），不依赖只发给前台的通知；迹象消失并稳定几秒后才恢复，被抢麦克风则指数退避。
// - 空闲保活只用静音 .playback + .mixWithOthers（不录音），只在真实通话迹象时退出。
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
    /// 前台是这些 App 时，空闲的语音唤醒让出麦克风（微信按住说话、语音/视频通话、会议、电话、FaceTime…）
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
    /// 外部迹象消失后要稳定这么久才恢复（唤醒 / 静音保活 / 球球通话）
    static let wakeSettle: TimeInterval = 4
    static let keepAliveSettle: TimeInterval = 3
    static let callSettle: TimeInterval = 1.5
    /// 语音唤醒在麦克风被抢后的退避：30 s, 60 s, 120 s, 240 s, 300 s 封顶
    static let wakeBackoffBase: TimeInterval = 30
    static let wakeBackoffMax: TimeInterval = 300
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

    /// 空闲（语音唤醒持续录音）必须立即释放麦克风吗 —— 最保守：任何外部语音迹象都让
    static func idleMicMustYield(_ s: AudioSignals) -> Bool {
        if externalCallLikely(s) || s.silenceHint || s.voipAppFront { return true }
        if !s.foreground && s.otherAudioPlaying { return true }
        return false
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

    /// 唤醒的录音引擎「在跑」却拿不到麦克风：别的 App 抢了（回调停了 ≥ 2 s，或连续纯零输入 ≥ 1.5 s；真实环境底噪不会是纯零）
    static func micLooksTaken(engineRunning: Bool, sinceLastTap: TimeInterval, zeroRun: TimeInterval) -> Bool {
        guard engineRunning else { return false }
        return sinceLastTap >= 2.0 || zeroRun >= 1.5
    }

    /// 第 n 次被抢麦克风后的冷却
    static func wakeBackoff(strikes: Int) -> TimeInterval {
        guard strikes > 0 else { return 0 }
        let v = wakeBackoffBase * pow(2.0, Double(min(strikes, 10) - 1))
        return min(wakeBackoffMax, v)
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
