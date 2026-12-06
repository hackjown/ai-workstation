import SwiftUI
import UIKit
import ReplayKit
import PhotosUI
import AVFoundation

/// v4.0.22 手机定时操作 + 演示学习 (server: services/api/aiw_api/phone_schedule.py, phone_steps.py).
///
/// - ui_lock_state (device bridge tool, not an agent tool): the server asks before a scheduled phone run. The lock state
///   comes from the Darwin notification com.apple.springboard.lockstate (notify_get_state, no entitlement needed);
///   with wake=true the screen is turned on (IOPMAssertionDeclareUserActivity via KeepAlive) and, when still locked,
///   the lock screen is swiped up once (works only without a passcode). v4.0.22: with 自动解锁 on (AutoUnlock.swift) the
///   server may then call ui_unlock; the passcode stays in this phone's Keychain.
/// - 录制操作: ReplayKit broadcast (apps/ios/Broadcast, AiwBroadcast.appex) writes downscaled keyframes on change into
///   the App Group container; this app samples the frontmost app's AX tree (~0.8 s, needs 控制 iPhone 界面) and uploads
///   both to /api/phone/recordings/{id}/frames. 完成 asks the server for a draft step list to review and schedule.
/// - fallback: a screen recording from Photos is uploaded whole (/api/phone/recordings/video, ffmpeg keyframes).
enum PhoneLock {
    static let group = "group.com.hackjown.aiworkstation"

    private static func notifyState(_ name: String) -> UInt64? {
        typealias Reg = @convention(c) (UnsafePointer<CChar>, UnsafeMutablePointer<Int32>) -> UInt32
        typealias Get = @convention(c) (Int32, UnsafeMutablePointer<UInt64>) -> UInt32
        typealias Cancel = @convention(c) (Int32) -> UInt32
        guard let reg: Reg = UIControl.sym("notify_register_check"), let get: Get = UIControl.sym("notify_get_state") else { return nil }
        var tok: Int32 = 0
        guard name.withCString({ reg($0, &tok) }) == 0 else { return nil }
        var st: UInt64 = 0
        let ok = get(tok, &st) == 0
        if let c: Cancel = UIControl.sym("notify_cancel") { _ = c(tok) }
        return ok ? st : nil
    }
    /// true = the lock screen is up (com.apple.springboard.lockstate != 0); nil = unknown
    static var locked: Bool? { notifyState("com.apple.springboard.lockstate").map { $0 != 0 } }
    static var screenOn: Bool? { notifyState("com.apple.iokit.hid.displayStatus").map { $0 != 0 } }

    static func state(_ a: [String: Any]) async -> [String: Any] {
        var out: [String: Any] = [:]
        if let l = locked { out["locked_before"] = l }
        if let s = screenOn { out["screen_on_before"] = s }
        if (a["wake"] as? Bool) ?? true {
            KeepAlive.shared.touchScreenAwake(seconds: 120)
            try? await Task.sleep(nanoseconds: 700_000_000)
            if locked == true && UIControl.shared.available {
                if AutoUnlock.shared.status.code == "on" {
                    // v4.0.23 unlock-fix: a passcode is set; ui_unlock brings the keypad up itself (Home button or swipe
                    // by model). A swipe here opened Control Center on Home-button iPhones and left it over the keypad.
                    out["reveal"] = "left_to_ui_unlock"
                } else if (await UnlockDevice.kind()).home {
                    // Home-button (Touch ID) iPhone: a bottom swipe opens Control Center; Home opens (no passcode)
                    _ = await UIControl.shared.homeKey()
                    try? await Task.sleep(nanoseconds: 1_200_000_000)
                    out["tried_home_unlock"] = true
                } else {
                    let s = await MainActor.run { UIScreen.main.bounds.size }
                    let w = Double(s.width), h = Double(s.height)
                    _ = try? await UIControl.shared.run("ui_swipe", ["x1": w / 2, "y1": h - 4, "x2": w / 2, "y2": h * 0.3,
                                                                     "duration_ms": 250, "verify": false])
                    try? await Task.sleep(nanoseconds: 1_200_000_000)
                    out["tried_swipe_unlock"] = true
                }
            }
        }
        if let l = locked { out["locked"] = l }
        if let s = screenOn { out["screen_on"] = s }
        if locked == true {
            out["note"] = AutoUnlock.shared.status.code == "on" ? "手机锁屏，可以请求自动解锁（ui_unlock）"
                                                               : "手机已锁屏，无法执行（没有开启自动解锁）"
        }
        out["auto_unlock"] = AutoUnlock.shared.report   // v4.0.22: status only, never the passcode
        return out
    }
}

// MARK: - 录制操作 (demonstration)

final class PhoneRecorder: ObservableObject {
    static let shared = PhoneRecorder()
    @Published var recId = ""
    @Published var snaps = 0
    @Published var frames = 0
    @Published var running = false
    @Published var error = ""
    private var buffer: [JSON] = []
    private var sent = Set<String>()
    private var timer: Timer?
    private var t0 = Date()
    private var lastTree = "", lastBundle = ""
    private var deniedAt: [Double] = []   // v4.0.23: when a bank / payment app was in front (its frames are dropped)
    private var busy = false, flushing = false
    private var lastFlush = Date.distantPast

    var shared: UserDefaults? { UserDefaults(suiteName: PhoneLock.group) }
    var frameDir: URL? {
        FileManager.default.containerURL(forSecurityApplicationGroupIdentifier: PhoneLock.group)?
            .appendingPathComponent("rec/\(recId)", isDirectory: true)
    }

    @MainActor func start(name: String) async {
        error = ""
        do {
            let r = try await API.shared.obj("POST", "/api/phone/recordings", ["name": name])
            recId = r.s("id"); snaps = 0; frames = 0; buffer = []; sent = []; lastTree = ""; lastBundle = ""
            shared?.set(recId, forKey: "aiw.rec.id")
            t0 = Date(); running = true
            if !UIControl.shared.available { error = "没有巨魔权限：只能录画面，不能读控件树（生成的步骤会不太准）" }
            timer?.invalidate()
            timer = Timer.scheduledTimer(withTimeInterval: 0.8, repeats: true) { [weak self] _ in
                Task { @MainActor in await self?.tick() }
            }
        } catch { self.error = error.localizedDescription }
    }

    @MainActor private func tick() async {
        guard running, !busy else { return }
        busy = true; defer { busy = false }
        // v4.0.23 安全限制: while a bank / payment app is in front nothing is sampled, and its keyframes are dropped
        if UIControl.shared.available, PhoneSafety.frontDenied(UIControl.shared.frontBundle()) { deniedAt.append(Date().timeIntervalSince1970) }
        if UIControl.shared.available, let r = try? await UIControl.shared.run("ui_tree", ["max_depth": 25, "max_nodes": 150]) {
            let text = (r["text"] as? String) ?? "", bundle = (r["bundle_id"] as? String) ?? ""
            if PhoneSafety.paymentUI(text) || PhoneSafety.frontDenied(bundle) { deniedAt.append(Date().timeIntervalSince1970); lastTree = text }
            else if text != lastTree || bundle != lastBundle {
                lastTree = text; lastBundle = bundle
                buffer.append(["t": Date().timeIntervalSince(t0), "bundle_id": bundle, "tree": String(text.prefix(6000))])
                snaps += 1
            }
        }
        collectFrames()
        if Date().timeIntervalSince(lastFlush) > 4 { await flush() }
    }

    /// keyframes the broadcast extension wrote since the last look (f<unix time>.jpg)
    @MainActor private func collectFrames() {
        guard let dir = frameDir, let names = try? FileManager.default.contentsOfDirectory(atPath: dir.path) else { return }
        for n in names.sorted() where n.hasSuffix(".jpg") && !sent.contains(n) {
            guard let d = try? Data(contentsOf: dir.appendingPathComponent(n)) else { continue }
            sent.insert(n)
            let ts = Double(n.dropFirst().dropLast(4)) ?? Date().timeIntervalSince1970
            if deniedAt.contains(where: { abs($0 - ts) < 2.0 }) || PhoneSafety.paymentUI(lastTree) {   // v4.0.23
                try? FileManager.default.removeItem(at: dir.appendingPathComponent(n)); continue
            }
            buffer.append(["t": ts - t0.timeIntervalSince1970, "bundle_id": lastBundle, "jpeg_b64": d.base64EncodedString()])
            frames += 1
        }
    }

    @MainActor private func flush() async {
        guard !flushing, !buffer.isEmpty, !recId.isEmpty else { return }
        flushing = true; defer { flushing = false }
        let batch = buffer; buffer = []
        lastFlush = Date()
        do { _ = try await API.shared.obj("POST", "/api/phone/recordings/\(recId)/frames", ["snapshots": batch]) }
        catch { buffer.insert(contentsOf: batch, at: 0); self.error = "上传失败：\(error.localizedDescription)" }
    }

    /// stop sampling, upload what is left, ask the server for the draft steps
    @MainActor func finish() async -> JSON? {
        timer?.invalidate(); timer = nil
        running = false
        shared?.removeObject(forKey: "aiw.rec.id")
        try? await Task.sleep(nanoseconds: 600_000_000)
        collectFrames()
        await flush()
        do { return try await API.shared.obj("POST", "/api/phone/recordings/\(recId)/plan") }
        catch { self.error = error.localizedDescription; return nil }
    }
}

struct BroadcastPicker: UIViewRepresentable {
    func makeUIView(context: Context) -> RPSystemBroadcastPickerView {
        let v = RPSystemBroadcastPickerView(frame: CGRect(x: 0, y: 0, width: 56, height: 56))
        v.preferredExtension = "com.hackjown.aiworkstation.broadcast"
        v.showsMicrophoneButton = false
        return v
    }
    func updateUIView(_ v: RPSystemBroadcastPickerView, context: Context) {}
}

struct PhoneRecordView: View {
    @StateObject private var rec = PhoneRecorder.shared
    @EnvironmentObject var api: API
    @State private var name = ""
    @State private var draft: JSON? = nil
    @State private var showEditor = false
    @State private var video: PhotosPickerItem? = nil
    @State private var working = ""

    var body: some View {
        Form {
            Section(header: Text("录制操作"), footer: Text("iOS 不允许读别的 App 的触摸：AIW 录下屏幕画面，同时每 0.8 秒读一次前台 App 的控件树，从界面变化推断你点了什么，生成步骤给你检查。")) {
                TextField("名称，如 什么值得买签到", text: $name)
                if !rec.running {
                    Button { Task { await rec.start(name: name) } } label: { Label("1. 准备录制", systemImage: "record.circle") }
                } else {
                    HStack(spacing: 12) {
                        BroadcastPicker().frame(width: 44, height: 44)
                        Text("2. 点左边按钮，选「Aiw 录制操作」开始直播录屏，然后切到要操作的 App 做一遍；做完回到这里。").font(.footnote)
                    }
                    Text("已记录 \(rec.snaps) 个界面、\(rec.frames) 张关键帧").font(.footnote).foregroundColor(.secondary)
                    Button {
                        Task { working = "生成步骤中…"; draft = await rec.finish(); working = ""; showEditor = draft != nil }
                    } label: { Label("3. 完成录制，生成步骤", systemImage: "wand.and.stars") }
                }
            }
            Section(header: Text("或者：用系统录屏"), footer: Text("先用控制中心的「屏幕录制」录一遍操作，再从相册选这段视频；服务器抽关键帧后生成步骤。")) {
                PhotosPicker(selection: $video, matching: .videos) { Label("从相册选一段录屏", systemImage: "film") }
            }
            if !working.isEmpty { Section { HStack { ProgressView(); Text(working).font(.footnote) } } }
            if !rec.error.isEmpty { Section { Text(rec.error).foregroundColor(.red).font(.footnote) } }
        }
        .navigationTitle("录制操作")
        .onChange(of: video) { item in Task { await upload(item) } }
        .navigationDestination(isPresented: $showEditor) {
            PhoneAutomationEditor(aid: "", recId: draft?.s("id") ?? "", name: name.isEmpty ? (draft?.s("name") ?? "") : name,
                                  text: draft?.s("text") ?? "", note: draft?.s("notes") ?? "")
        }
    }

    func upload(_ item: PhotosPickerItem?) async {
        guard let item = item else { return }
        rec.error = ""
        working = "读取录屏…"; defer { working = ""; video = nil }
        do {
            guard let mv = try await item.loadTransferable(type: PickedMovie.self) else { rec.error = "读不了这个视频"; return }
            defer { try? FileManager.default.removeItem(at: mv.url) }
            var uploadURL = mv.url
            var contentType = "video/quicktime"
            var compressedURL: URL? = nil
            defer { if let c = compressedURL { try? FileManager.default.removeItem(at: c) } }

            // Compress large screen recordings (> 40 MB) on-device with hardware VideoToolbox before uploading
            let origBytes = (try? FileManager.default.attributesOfItem(atPath: mv.url.path)[.size] as? NSNumber)?.int64Value ?? 0
            if origBytes > 40 * 1024 * 1024 {
                working = "录屏较大（\(origBytes / 1024 / 1024) MB），压缩中…"
                if let out = await Self.compressVideo(mv.url) {
                    let compBytes = (try? FileManager.default.attributesOfItem(atPath: out.path)[.size] as? NSNumber)?.int64Value ?? 0
                    if compBytes > 0 && compBytes < origBytes {
                        uploadURL = out
                        contentType = "video/mp4"
                        compressedURL = out
                    } else {
                        try? FileManager.default.removeItem(at: out)
                    }
                }
            }

            let sendMB = max(1, ((try? FileManager.default.attributesOfItem(atPath: uploadURL.path)[.size] as? NSNumber)?.int64Value ?? 0) / 1024 / 1024)
            working = "上传录屏（\(sendMB) MB）…"
            let q = (name.isEmpty ? "录屏" : name).addingPercentEncoding(withAllowedCharacters: .urlQueryAllowed) ?? ""
            let r = try await api.postFile("/api/phone/recordings/video?name=\(q)", file: uploadURL, contentType: contentType) { p in
                let pct = Int(p * 100)
                working = pct >= 100 ? "上传完成，服务器正在提取关键帧…" : "上传录屏 \(pct)%（\(sendMB) MB）…"
            }
            working = "抽了 \(r.d("frames") > 0 ? Int(r.d("frames")) : 0) 张关键帧，生成步骤中…"
            draft = try await api.obj("POST", "/api/phone/recordings/\(r.s("id"))/plan", timeout: 180)
            showEditor = draft != nil
        } catch { rec.error = error.localizedDescription }
    }

    private static func compressVideo(_ src: URL) async -> URL? {
        let asset = AVURLAsset(url: src)
        guard let exp = AVAssetExportSession(asset: asset, presetName: AVAssetExportPresetMediumQuality) else { return nil }
        let out = FileManager.default.temporaryDirectory.appendingPathComponent("aiw-rec-\(UUID().uuidString.prefix(8)).mp4")
        try? FileManager.default.removeItem(at: out)
        exp.outputURL = out
        exp.outputFileType = .mp4
        exp.shouldOptimizeForNetworkUse = true
        await withCheckedContinuation { (cont: CheckedContinuation<Void, Never>) in
            exp.exportAsynchronously { cont.resume() }
        }
        if exp.status == .completed { return out }
        try? FileManager.default.removeItem(at: out)
        return nil
    }
}

// MARK: - the steps editor (one step per line) + schedule

struct PhoneAutomationEditor: View {
    @EnvironmentObject var api: API
    @Environment(\.dismiss) var dismiss
    let aid: String
    let recId: String
    @State var name: String
    @State var text: String
    let note: String
    @State private var daily = true
    @State private var time = Calendar.current.date(bySettingHour: 3, minute: 0, second: 0, of: Date()) ?? Date()
    @State private var preview: [String] = []
    @State private var error = ""
    @State private var result = ""
    @State private var saving = false

    init(aid: String, recId: String = "", name: String, text: String, note: String = "", schedule: String = "daily 03:00") {
        self.aid = aid; self.recId = recId; self.note = note
        _name = State(initialValue: name)
        _text = State(initialValue: text.isEmpty ? "打开 什么值得买\n长按 签到\n确认 签到成功|已签到" : text)
        let s = schedule.lowercased()
        _daily = State(initialValue: s.hasPrefix("daily "))
        let hm = s.hasPrefix("daily ") ? s.dropFirst(6).split(separator: ":").map(String.init) : []
        if hm.count == 2, let h = Int(hm[0]), let m = Int(hm[1]) {
            _time = State(initialValue: Calendar.current.date(bySettingHour: h, minute: m, second: 0, of: Date()) ?? Date())
        }
    }

    var schedule: String {
        guard daily else { return "none" }
        let c = Calendar.current.dateComponents([.hour, .minute], from: time)
        return String(format: "daily %02d:%02d", c.hour ?? 3, c.minute ?? 0)
    }

    var body: some View {
        Form {
            Section { TextField("名称，如 什么值得买签到", text: $name) }
            Section(header: Text("步骤（一行一步）"),
                    footer: Text("打开 App名 · 点 按钮文字 · 长按 按钮文字 · 输入 文字 · 滑动 上/下/左/右 · 按键 home · 等 2 · 确认 成功文字（| 分隔）。按钮找不到时可在行尾加 @0.9,0.07（屏幕比例）作后备位置。")) {
                TextEditor(text: $text).font(.system(.body, design: .monospaced)).frame(minHeight: 140)
                if !note.isEmpty { Text(note).font(.footnote).foregroundColor(.orange) }
                Button("预览步骤") { Task { await parse() } }
                ForEach(preview.indices, id: \.self) { i in Text("\(i + 1). \(preview[i])").font(.footnote) }
            }
            Section(header: Text("时间（北京时间）")) {
                Toggle("每天定时执行", isOn: $daily)
                if daily { DatePicker("时间", selection: $time, displayedComponents: .hourAndMinute) }
            }
            Section(footer: Text("到点时手机要能用：AIW 不能输入锁屏密码。请关闭锁屏密码，或把 自动锁定 设为「永不」并插着充电；aiw 要在后台运行（设备能力 › 控制 iPhone 界面）。手机锁着时会直接通知你「手机已锁屏，无法执行」。")) {
                Button(saving ? "保存中…" : "保存") { Task { await save() } }.disabled(saving || text.isEmpty)
                if !aid.isEmpty { Button("现在运行一次") { Task { await runNow() } } }
            }
            if !result.isEmpty { Section { Text(result).font(.footnote) } }
            if !error.isEmpty { Section { Text(error).foregroundColor(.red).font(.footnote) } }
        }
        .navigationTitle(aid.isEmpty ? "新建手机自动化" : "编辑手机自动化")
    }

    func parse() async {
        do { preview = (try await api.obj("POST", "/api/phone/parse", ["text": text]))["described"] as? [String] ?? []; error = "" }
        catch { self.error = error.localizedDescription }
    }
    func save() async {
        saving = true; defer { saving = false }
        let body: JSON = ["name": name, "text": text, "schedule": schedule]
        do {
            if !recId.isEmpty { _ = try await api.obj("POST", "/api/phone/recordings/\(recId)/save", body) }
            else if !aid.isEmpty { _ = try await api.obj("PUT", "/api/phone/automations/\(aid)", body) }
            else { _ = try await api.obj("POST", "/api/phone/automations", body) }
            dismiss()
        } catch { self.error = error.localizedDescription }
    }
    func runNow() async {
        result = "运行中…"
        do {
            let r = try await api.obj("POST", "/api/automations/\(aid)/run")
            let t = r.o("task")
            result = !r.s("phone_error").isEmpty ? "没执行：" + r.s("phone_error") : (t.s("result").isEmpty ? "已交给 iPhone 任务" : t.s("result"))
        } catch { result = ""; self.error = error.localizedDescription }
    }
}

/// 例程 sheet section: the phone automations, 新建, 录制操作
struct PhoneAutomationSection: View {
    @EnvironmentObject var api: API
    @State private var items: [JSON] = []

    var body: some View {
        Section(header: Text("📱 手机自动化").textCase(nil),
                footer: Text("到点在 iPhone 上按步骤直接操作（不用模型），某一步坏了先自动修这一步并存成新版本。例：每天 03:00 打开什么值得买 → 长按「签到」。")) {
            ForEach(items.indices, id: \.self) { i in
                let a = items[i]
                NavigationLink {
                    PhoneAutomationEditor(aid: a.s("id"), name: a.s("name"), text: a.s("text"),
                                          schedule: a.o("routine").s("schedule").isEmpty ? "none" : a.o("routine").s("schedule"))
                } label: {
                    VStack(alignment: .leading, spacing: 3) {
                        Text(a.s("name")).font(.subheadline.weight(.semibold))
                        Text(((a["steps"] as? [String]) ?? []).joined(separator: " → ")).font(.caption).foregroundColor(.secondary).lineLimit(2)
                        Text((a.o("routine").s("schedule").isEmpty ? "不定时" : scheduleText(a.o("routine").s("schedule"))) + " · v\(Int(a.d("version")))")
                            .font(.caption2).foregroundColor(amber)
                    }
                }
            }
            NavigationLink { PhoneAutomationEditor(aid: "", name: "", text: "") } label: { Label("新建手机自动化", systemImage: "iphone") }
            NavigationLink { PhoneRecordView() } label: { Label("录制操作（演示一遍，AIW 学会）", systemImage: "record.circle") }
            NavigationLink { AutoUnlockSettingsView() } label: {   // v4.0.22 自动解锁 + 定位保活兜底 (AutoUnlock.swift)
                HStack {
                    Label("自动解锁与后台保活", systemImage: "lock.open")
                    Spacer()
                    Text(AutoUnlock.shared.status.text.replacingOccurrences(of: "自动解锁：", with: "")).font(.caption).foregroundColor(.secondary).lineLimit(1)
                }
            }
        }
        .task { await load() }
    }
    func load() async { items = (try? await api.list("/api/phone/automations")) ?? [] }
}
