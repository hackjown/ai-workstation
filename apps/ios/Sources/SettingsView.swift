import SwiftUI
import AVFoundation

struct SettingsView: View {
    @EnvironmentObject var api: API
    @Environment(\.dismiss) var dismiss
    @State private var machines: [JSON] = []
    @State private var phoneTargets: [JSON] = []   // v4.0.8 「我的 iPhone」 (GET /api/task_targets)
    @AppStorage("appearance") private var appearance = "system"
    @AppStorage("mate") private var mate = true
    @AppStorage(HighRefresh.key) private var force120 = false   // v4.0.20 (HighRefresh.swift)
    // 3.8.9: 主模型思考 = the server's models.thinking ("on" | "off"), the same setting as the web 深度思考 select
    @State private var thinking = false
    @State private var chatEngine = ""
    @State private var thinkingLoaded = false
    @State private var thinkingSaving = false
    @State private var thinkingError = ""
    var body: some View {
        NavigationStack {
            Form {
                Section("服务器") {
                    LabeledContent("地址", value: api.server)
                    Button("退出登录", role: .destructive) { api.signOut(); dismiss() }
                }
                Section(header: Text("在哪台电脑上做"), footer: Text(phoneTargets.isEmpty ? "新任务用这台电脑"
                        : "选「自动识别」会根据关键词自动在 iPhone 与电脑间切换；也可以手动固定为某台电脑或「我的 iPhone」")) {
                    if !phoneTargets.isEmpty {
                        Button { api.setTarget("auto") } label: {
                            HStack {
                                Image(systemName: "sparkles")
                                Text("自动识别（手机 / 电脑）").foregroundColor(.primary)
                                Spacer()
                                if API.isAutoTarget(api.target) { Image(systemName: "checkmark").foregroundColor(amber) }
                            }
                        }
                    }
                    if machines.isEmpty { Text(api.machine).foregroundColor(.secondary) }
                    ForEach(machines.indices, id: \.self) { i in
                        let mm = machines[i]
                        Button { api.setMachine(mm.s("id")); api.setTarget("") } label: {
                            HStack {
                                Image(systemName: "desktopcomputer")
                                Text(mm.s("name").isEmpty ? mm.s("id") : mm.s("name")).foregroundColor(.primary)
                                Spacer()
                                if api.machine == mm.s("id") && !API.isPhoneTarget(api.target) && !API.isAutoTarget(api.target) { Image(systemName: "checkmark").foregroundColor(amber) }
                            }
                        }
                    }
                    ForEach(phoneTargets.indices, id: \.self) { i in
                        let t = phoneTargets[i]
                        Button { api.setTarget(t.s("id")) } label: {
                            HStack {
                                Image(systemName: "iphone")
                                Text(t.s("name").isEmpty ? "我的 iPhone" : t.s("name")).foregroundColor(.primary)
                                if !t.b("online") { Text("离线").font(.caption).foregroundColor(.secondary) }
                                Spacer()
                                if api.target == t.s("id") { Image(systemName: "checkmark").foregroundColor(amber) }
                            }
                        }
                    }
                }
                Section(header: Text("模型"), footer: Text(thinkingError.isEmpty
                        ? "「主聊天引擎」可让 CodeBuddy 等引擎接管小秘，电脑离线会自动回退到 API 模型；「主模型思考」关闭更快（推荐）。"
                        : thinkingError).foregroundColor(thinkingError.isEmpty ? .secondary : .red)) {
                    Picker("主聊天引擎", selection: Binding(get: { chatEngine }, set: { v in Task { await setChatEngine(v) } })) {
                        Text("API 模型（默认小秘）").tag("")
                        Text("CodeBuddy (cbc)").tag("codebuddy")
                        Text("Antigravity (agy)").tag("agy")
                        Text("Claude Code").tag("claude")
                        Text("Codex").tag("codex")
                        Text("Grok Build").tag("grok")
                        Text("Meta Muse（云端）").tag("muse")
                        Text("Cue（云端）").tag("cue")
                    }
                    .disabled(!thinkingLoaded || thinkingSaving)
                    Toggle(isOn: Binding(get: { thinking }, set: { v in Task { await setThinking(v) } })) {
                        HStack(spacing: 6) {
                            Text("主模型思考")
                            if thinkingSaving || !thinkingLoaded { ProgressView().controlSize(.mini) }
                        }
                    }
                    .tint(amber).disabled(!thinkingLoaded || thinkingSaving)
                }
                // v4.0.42: grouped — 模型与大脑 / 自动化 / 创作 / 这台 iPhone / 显示 / 关于;
                // every row keeps its old title, icon and footer
                Section(header: Text("大脑").textCase(nil), footer: Text("球球记得的你：画像、事实和决定，聊天和每个任务都会参考；可以查看、修改、删除")) {
                    NavigationLink { MemoryView() } label: { Label("记忆", systemImage: "brain.head.profile") }
                }
                Section(footer: Text("做过的任务里遇到的问题和解决办法，下次直接用；不对的可以删掉")) {
                    NavigationLink { LessonsView() } label: { Label("Aiw 学到的经验", systemImage: "lightbulb") }
                }
                Section(footer: Text("每天、每个模型用了多少 token（v3.9.24）")) {
                    NavigationLink { UsageView() } label: { Label("用量统计", systemImage: "chart.bar") }
                }
                Section(header: Text("自动化").textCase(nil), footer: Text("定时在 iPhone 上按步骤操作 App（如每天签到）、录制操作、自动解锁与后台保活，以及全部例程（v4.0.23）")) {
                    NavigationLink { PhoneAutomationSettingsView() } label: { Label("📱 手机自动化 / 例程", systemImage: "arrow.triangle.2.circlepath") }
                }
                Section {
                    NavigationLink { CheckinView() } label: { Label("自动签到", systemImage: "checkmark.seal") }
                }
                Section(footer: Text("降价提醒，可自动下单到付款前，等你确认")) {
                    NavigationLink { ShopWatchView() } label: { Label("京东/淘宝价格监控", systemImage: "tag") }
                }
                Section(header: Text("创作").textCase(nil), footer: Text("复刻视频的角色、场景生图，故事看板，一段一段生成 3–15 秒视频（v4.0.34）")) {
                    NavigationLink { StudioView() } label: { Label("视频工作台", systemImage: "film.stack") }
                }
                Section(header: Text("这台 iPhone").textCase(nil), footer: Text("让 Agent 用这台手机的日历、提醒事项、通讯录、健康、定位、闹钟、快捷指令和 Siri 唤醒球球；写操作先确认（v3.9.27）")) {
                    NavigationLink { DeviceCapsView() } label: { Label("设备能力", systemImage: "iphone.gen3.radiowaves.left.and.right") }
                }
                CallRecorderEntrySection()   // v4.0.43: back with the iPhone group (quick entries cover fast access)
                DirectPushSection()
                // v4.0.94 进阶: 微信加密备份到 115 网盘 (WxBackupView.swift)
                Section(header: Text("进阶").textCase(nil), footer: Text("微信聊天记录和媒体在手机上加密后，充电 + Wi‑Fi 时直传 115 网盘，支持断点续传")) {
                    NavigationLink { WxBackupView() } label: { Label("微信备份", systemImage: "externaldrive.badge.icloud") }
                }
                Section(header: Text("显示 · 外观").textCase(nil), footer: Text("跟随系统时，白天浅色、晚上深色，随 iPhone 的设置自动切换")) {
                    Picker("外观", selection: $appearance) {
                        Text("跟随系统").tag("system"); Text("浅色").tag("light"); Text("深色").tag("dark")
                    }.pickerStyle(.segmented)
                }
                Section(footer: Text("对话标题旁的球球随任务状态变表情：接收、思考、操作、等你、完成、出错（形象仅供个人学习研究，非商用）")) {
                    Toggle("表情助手", isOn: $mate)
                }
                Section(footer: Text("ProMotion 屏幕空闲时也保持高刷（80–120Hz），更耗电；低电量模式或手机发热时 iOS 仍会降频，无法真正强制")) {
                    Toggle("强制 120Hz", isOn: $force120)
                }
                Section(header: Text("关于").textCase(nil), footer: Text("模型、连接器、运维主机等完整设置在网页里")) {
                    if let u = api.url("/") { Link(destination: u) { Label("打开网页设置", systemImage: "safari") } }
                }
                Section { LabeledContent("版本", value: Bundle.main.infoDictionary?["CFBundleShortVersionString"] as? String ?? "") }
            }
            .navigationTitle("设置").navigationBarTitleDisplayMode(.inline)
            .toolbar { ToolbarItem(placement: .confirmationAction) { Button("完成") { dismiss() } } }
            .task {
                machines = (try? await api.list("/api/machines")) ?? []
                if let r = try? await api.obj("GET", "/api/task_targets") {
                    phoneTargets = r.a("targets")
                    if API.isPhoneTarget(api.target) && !phoneTargets.contains(where: { $0.s("id") == api.target }) { api.setTarget("") }
                }
                await loadThinking()
            }
        }
    }

    func loadThinking() async {
        do {
            let m = try await api.obj("GET", "/api/settings/models")
            thinking = m.s("thinking") == "on"
            chatEngine = m.s("chat_engine")
            thinkingLoaded = true
            thinkingError = ""
        } catch { thinkingError = "读不到模型设置：" + error.localizedDescription }
    }

    func setChatEngine(_ eng: String) async {
        let before = chatEngine
        chatEngine = eng
        thinkingSaving = true
        defer { thinkingSaving = false }
        do {
            let m = try await api.obj("PATCH", "/api/settings/models", ["chat_engine": eng])
            chatEngine = m.s("chat_engine")
            thinkingError = ""
        } catch {
            chatEngine = before
            thinkingError = "没能保存：" + error.localizedDescription
        }
    }

    func setThinking(_ on: Bool) async {
        let before = thinking
        thinking = on
        thinkingSaving = true
        defer { thinkingSaving = false }
        do {
            // PATCH changes only this key of the server's models settings (PUT would replace them all)
            let m = try await api.obj("PATCH", "/api/settings/models", ["thinking": on ? "on" : "off"])
            thinking = m.s("thinking") == "on"
            thinkingError = ""
        } catch {
            thinking = before
            thinkingError = "没能保存：" + error.localizedDescription
        }
    }
}

private struct DirectPushSection: View {
    @EnvironmentObject var api: API
    @ObservedObject private var hub = Hub.shared
    @State private var barkMode = "fallback"
    @State private var hasBark = false
    @State private var loaded = false
    @State private var msg = ""
    @State private var testing = false

    var body: some View {
        Section(
            header: Text("消息推送（Aiw 原生直推）"),
            footer: Text(msg.isEmpty
                         ? "借助巨魔后台保活，Aiw 可直接用本机通知弹窗（内置中文语音铃声，锁屏可响、断线重连自动补拉，无需依赖 Bark）。"
                         : msg)
        ) {
            HStack {
                Label("Aiw 原生直推", systemImage: "bell.badge.fill")
                Spacer()
                HStack(spacing: 5) {
                    Circle().fill(hub.connected ? okGreen : .orange).frame(width: 7, height: 7)
                    Text(hub.connected ? "已在线" : "重连中…")
                        .font(.caption.weight(.medium))
                        .foregroundColor(hub.connected ? okGreen : .orange)
                }
            }
            Picker("直推铃声", selection: $hub.directSound) {
                Text("中文语音（锁屏也响）").tag("voice")
                Text("系统默认").tag("default")
                Text("静音").tag("off")
            }
            NavigationLink {
                DirectPushVoiceListView()
            } label: {
                Label("查看与试听各类提示语音（22种）", systemImage: "waveform")
            }
            if loaded {
                Picker("Bark 策略", selection: Binding(get: { barkMode }, set: { v in Task { await saveBarkMode(v) } })) {
                    Text("仅离线兜底（推荐）").tag("fallback")
                    Text("停用 Bark（纯直推）").tag("off")
                    Text("始终同时发 Bark").tag("always")
                }
            }
            Button {
                Task { await sendTest() }
            } label: {
                HStack {
                    Label("发送测试推送", systemImage: "paperplane")
                    Spacer()
                    if testing { ProgressView().controlSize(.mini) }
                }
            }
            .disabled(testing)
        }
        .task { await loadNotify() }
    }

    private func loadNotify() async {
        if let n = try? await api.obj("GET", "/api/settings/notify") {
            let m = n.s("bark_mode")
            barkMode = ["fallback", "off", "always"].contains(m) ? m : "fallback"
            hasBark = !n.s("bark_url").isEmpty
            loaded = true
        }
    }

    private func saveBarkMode(_ mode: String) async {
        let old = barkMode
        barkMode = mode
        do {
            _ = try await api.obj("PUT", "/api/settings/notify", ["bark_mode": mode])
            msg = mode == "off" ? "已切为纯 Aiw 直推，不再走 Bark"
                : mode == "fallback" ? (hasBark ? "已设为：Aiw 在线时直推不重复，离线时由 Bark 兜底" : "已设为 Aiw 原生直推")
                : "已设为：同时发 Aiw 直推与 Bark"
        } catch {
            barkMode = old
            msg = "保存推送策略失败：\(error.localizedDescription)"
        }
    }

    private func sendTest() async {
        testing = true
        defer { testing = false }
        hub.ensureConnected()
        do {
            _ = try await api.obj("POST", "/api/settings/notify/test", JSON())
            msg = "已发送测试通知"
        } catch {
            msg = "发送失败：\(error.localizedDescription)"
        }
    }
}

private struct DirectPushVoiceListView: View {
    @State private var player: AVAudioPlayer?
    @State private var playing = ""

    private let items: [(String, String, String)] = [
        ("aiw-wancheng", "任务完成", "电脑/桌面任务执行完成"),
        ("aiw-zidonghua", "自动化执行完成", "定时自动化 / 手机例程完成"),
        ("aiw-shibai", "任务失败了", "任务或例程执行失败"),
        ("aiw-shouquan", "请授权", "任务或引擎等待你确认操作"),
        ("aiw-huida", "有问题需要你回答", "Agent 提问等你回复"),
        ("aiw-jieguan", "请接管桌面", "需要人工接管 / 过验证码"),
        ("aiw-tianxie", "请填写资料", "表单资料待填写"),
        ("aiw-kazhu", "任务卡住了，请处理", "任务长时间停滞"),
        ("aiw-tonghua", "有新的通话待办", "通话录音提取出对方交代的事"),
        ("aiw-yinqing", "引擎有新回复", "Cue / Muse / Codex / Claude 等回复"),
        ("aiw-qunliao", "引擎群聊有新消息", "多引擎协作群聊消息"),
        ("aiw-huifu", "球球回复你了", "主聊天窗口小秘回复"),
        ("aiw-qiandao", "自动签到完成", "每日自动签到结果"),
        ("aiw-jiangjia", "价格提醒", "京东/淘宝降价或网页变化"),
        ("aiw-xiadan", "商品已提交订单", "自动下单待付款"),
        ("aiw-jiankong", "监控出错了", "价格/网页监控读取失败"),
        ("aiw-richeng", "日程快开始了", "日历日程开始前提醒"),
        ("aiw-huigu", "每日回顾已生成", "每晚自动生成的回顾摘要"),
        ("aiw-jiankang", "今日健康小结", "每日健康数据汇总"),
        ("aiw-xiaohongshu", "小红书需要你处理", "小红书旧版告警或登录提醒"),
        ("aiw-yunying-shenhe", "运营有新稿件待审核", "自媒体运营生成新稿待精修审核"),
        ("aiw-yunying-pinglun", "运营有评论需要你审核", "小红书养号起草评论或新评论待授权"),
        ("aiw-yunying-fabu", "作品已发布成功", "抖音 / 小红书 / 公众号作品核实发布"),
        ("aiw-yunying-yanzheng", "运营触发验证，请处理", "发布遇到短信验证 / 滑块或风控暂停"),
        ("aiw-yunying-fupan", "今日运营复盘已生成", "每日运营数据汇总与选题复盘"),
        ("aiw-denglu", "登录已过期，请重新授权", "Muse Cookie 或连接器失效"),
        ("aiw-tixing", "小秘提醒", "通用提醒与测试通知"),
    ]

    var body: some View {
        List {
            Section(footer: Text("点任意一行即可试听；对应类型的推送到达时会自动播报该中文语音，锁屏状态下也能正常播放。")) {
                ForEach(items, id: \.0) { item in
                    Button {
                        play(item.0)
                    } label: {
                        HStack(spacing: 12) {
                            Image(systemName: playing == item.0 ? "speaker.wave.3.fill" : "play.circle.fill")
                                .foregroundColor(amber)
                                .font(.title3)
                            VStack(alignment: .leading, spacing: 2) {
                                Text("「\(item.1)」")
                                    .font(.subheadline.weight(.semibold))
                                    .foregroundColor(.primary)
                                Text(item.2)
                                    .font(.caption)
                                    .foregroundColor(.secondary)
                            }
                            Spacer()
                        }
                        .padding(.vertical, 2)
                    }
                }
            }
        }
        .navigationTitle("各类提示语音")
        .navigationBarTitleDisplayMode(.inline)
        .onDisappear { player?.stop(); player = nil }
    }

    private func play(_ name: String) {
        guard let url = Bundle.main.url(forResource: name, withExtension: "caf") else { return }
        try? AVAudioSession.sharedInstance().setCategory(.playback, mode: .default)
        try? AVAudioSession.sharedInstance().setActive(true)
        player?.stop()
        if let p = try? AVAudioPlayer(contentsOf: url) {
            player = p
            playing = name
            p.play()
            DispatchQueue.main.asyncAfter(deadline: .now() + p.duration + 0.2) {
                if playing == name { playing = "" }
            }
        }
    }
}
