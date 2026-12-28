import SwiftUI
import UIKit

/// v4.0.94 设置 › 进阶 › 微信备份：115 网盘连接（扫码）、开关、目录、范围、加密与恢复密钥、进度。
struct WxBackupView: View {
    @EnvironmentObject var api: API
    @ObservedObject var wx = WxBackup.shared
    @State private var status: JSON = [:]
    @State private var loading = false
    @State private var err = ""
    @State private var showLogin = false
    @State private var newKey: String?
    @State private var keyAck = false
    @State private var revealed: String?
    @State private var showImport = false
    @State private var importText = ""
    @State private var confirmDisconnect = false

    private var conn: JSON { status.o("connector") }
    private var connected: Bool { conn.s("status") == "ok" }

    var body: some View {
        Form {
            pan115Section
            backupSection
            keySection
            progressSection
        }
        .navigationTitle("微信备份").navigationBarTitleDisplayMode(.inline)
        .task { await load(refresh: true) }
        .refreshable { await load(refresh: true) }
        .sheet(isPresented: $showLogin, onDismiss: { Task { await load(refresh: true) } }) {
            Pan115LoginSheet(apps: status.a("login_apps"), defaultApp: status.s("default_login_app")).environmentObject(api)
        }
        .sheet(item: Binding(get: { newKey.map { KeyBox(key: $0) } }, set: { newKey = $0?.key })) { box in
            RecoveryKeySheet(key: box.key, first: true, ack: $keyAck) {
                newKey = nil
                if keyAck { wx.enabled = true }
            }
        }
        .sheet(item: Binding(get: { revealed.map { KeyBox(key: $0) } }, set: { revealed = $0?.key })) { box in
            RecoveryKeySheet(key: box.key, first: false, ack: .constant(true)) { revealed = nil }
        }
        .alert("导入恢复密钥", isPresented: $showImport) {
            TextField("AWB1-…", text: $importText)
            Button("导入") { do { try wx.importKey(importText); importText = ""; err = "" } catch { err = error.localizedDescription } }
            Button("取消", role: .cancel) { importText = "" }
        } message: { Text("换手机或重装后，输入原来的恢复密钥，继续用同一把钥匙（旧备份也能一起恢复）。会替换这台手机上现在的密钥。") }
        .confirmationDialog("断开 115 网盘？", isPresented: $confirmDisconnect, titleVisibility: .visible) {
            Button("断开", role: .destructive) { Task { _ = try? await api.obj("DELETE", "/api/wxbackup/115"); await load(refresh: false) } }
        } message: { Text("会删除服务器上保存的 115 登录信息，备份暂停；115 上已经传好的文件不受影响。") }
    }

    // ------------------------------------------------------------ 115
    private var pan115Section: some View {
        Section(header: Text("115 网盘").textCase(nil),
                footer: Text("用 115 App 扫码登录，不需要 115 开放平台 AppID。登录占用「\(conn.s("login_app_label").isEmpty ? "支付宝小程序端" : conn.s("login_app_label"))」这个设备位，不会把你手机上的 115 App 或网页挤下线。登录信息只加密保存在 aiw 服务器，文件从手机直传 115（阿里云 OSS），不经过服务器。")) {
            if conn.isEmpty {
                Button { showLogin = true } label: { Label("扫码连接 115 网盘", systemImage: "qrcode.viewfinder") }
            } else {
                let acc = conn.o("account")
                HStack {
                    Text(acc.s("user_name").isEmpty ? "115 账号" : acc.s("user_name"))
                    if acc.b("is_vip") { Text("VIP").font(.caption2.bold()).padding(.horizontal, 5).padding(.vertical, 1)
                        .background(amber.opacity(0.2)).clipShape(Capsule()) }
                    Spacer()
                    Text(connected ? "已连接" : (conn.s("status_msg").isEmpty ? "需要重新扫码" : conn.s("status_msg")))
                        .font(.caption).foregroundColor(connected ? .green : .red).lineLimit(2)
                }
                if conn.d("space_total") > 0 {
                    LabeledContent("剩余空间", value: "\(bytes(conn.d("space_remain"))) / \(bytes(conn.d("space_total")))")
                }
                if !connected {
                    Button { showLogin = true } label: { Label("重新扫码登录", systemImage: "qrcode.viewfinder") }.foregroundColor(.red)
                }
                Button("刷新账号和空间") { Task { await load(refresh: true) } }
                Button("断开", role: .destructive) { confirmDisconnect = true }
            }
            if !err.isEmpty { Text(err).font(.caption).foregroundColor(.red) }
        }
    }

    // ------------------------------------------------------------ settings
    private var backupSection: some View {
        Section(header: Text("备份").textCase(nil),
                footer: Text("只在「充电 + Wi‑Fi」时，借 aiw 已有的后台时机顺带备份，不额外唤醒手机、不加保活；拔电、断 Wi‑Fi 就在当前分片后停下，下次接着传。数据库每次有变化就按日期存一份新快照，图片/语音/视频/文件只传新增的。")) {
            Toggle(isOn: Binding(get: { wx.enabled }, set: { v in
                if v && !wx.hasKey { keyAck = false; newKey = wx.createKey() } else { wx.enabled = v }
            })) { Text("微信备份到 115") }.tint(amber)
            HStack {
                Text("115 目录")
                TextField(WxBackup.defaultFolder, text: $wx.folder).multilineTextAlignment(.trailing)
                    .autocorrectionDisabled().textInputAutocapitalization(.never)
            }
            Picker("备份范围", selection: $wx.scope) {
                Text("全部（聊天记录 + 媒体）").tag("all")
                Text("只备份文字库").tag("text")
            }
            Toggle("仅锁屏时", isOn: $wx.lockOnly).tint(amber)
            Stepper("数据库保留 \(wx.keepVersions == 0 ? "全部" : "\(wx.keepVersions) 份")快照", value: $wx.keepVersions, in: 0...60)
        }
    }

    // ------------------------------------------------------------ key
    private var keySection: some View {
        Section(header: Text("加密").textCase(nil),
                footer: Text("手机上先用 AES‑256‑GCM 加密再上传，115 上的文件名也是加密后的随机名。恢复密钥丢了就再也解不开，请抄在纸上收好；恢复时在电脑上运行 aiw 的恢复工具（tools/wxbackup/restore.py）。")) {
            if wx.hasKey, let k = WxKeychain.load() {
                LabeledContent("状态", value: "已就绪 · 指纹 \(WxCrypto.kcv(k).prefix(8))")
                Button { wx.revealKey { key, e in if let key = key { revealed = key } else { err = e } } } label: {
                    Label("查看恢复密钥（需要面容 ID）", systemImage: "faceid")
                }
            } else {
                LabeledContent("状态", value: "开启备份时生成")
            }
            Button("导入恢复密钥…") { showImport = true }
        }
    }

    // ------------------------------------------------------------ progress
    private var progressSection: some View {
        Section(header: Text("进度").textCase(nil)) {
            HStack(spacing: 12) {
                cond("bolt.fill", wx.charging, "充电")
                cond("wifi", wx.wifi, "Wi‑Fi")
                if wx.lockOnly { cond("lock.fill", wx.locked, "锁屏") }
                Spacer()
                Text(stateText).font(.caption).foregroundColor(wx.state == "error" ? .red : .secondary)
            }
            if wx.state == "running" || (wx.totalFiles > 0 && wx.doneFiles < wx.totalFiles) {
                ProgressView(value: wx.totalBytes > 0 ? min(1, Double(wx.doneBytes) / Double(wx.totalBytes)) : 0)
                    .tint(amber)
                LabeledContent("累计进度", value: "\(bytes(Double(wx.doneBytes))) / \(bytes(Double(wx.totalBytes)))（\(wx.doneFiles)/\(wx.totalFiles) 个）")
                if wx.state == "running" && !wx.current.isEmpty { LabeledContent(wx.phase.isEmpty ? "当前" : wx.phase, value: wx.current).lineLimit(1) }
                if wx.state == "running" && wx.speed > 0 { LabeledContent("速度", value: "\(bytes(wx.speed))/s") }
            }
            LabeledContent("上次成功", value: wx.lastSuccess > 0 ? fmtTime(wx.lastSuccess) : "还没有")
            if !wx.lastError.isEmpty { Text("失败原因：\(wx.lastError)").font(.caption).foregroundColor(.red) }
            if wx.state != "running" && !wx.waitReason.isEmpty { Text(wx.waitReason).font(.caption).foregroundColor(.secondary) }
            Button { wx.backupNow() } label: { Label("立即备份", systemImage: "arrow.up.circle") }
                .disabled(!wx.enabled || !connected || wx.state == "running")
            if wx.paused {
                Button { wx.resume() } label: { Label("继续", systemImage: "play.circle") }
            } else {
                Button { wx.pause() } label: { Label("暂停", systemImage: "pause.circle") }.disabled(!wx.enabled)
            }
        }
    }

    private var stateText: String {
        switch wx.state {
        case "running": return "正在备份"
        case "waiting": return wx.paused ? "已暂停" : "等待中"
        case "error": return "出错了"
        case "done": return "已完成"
        default: return wx.enabled ? "等待时机" : "未开启"
        }
    }

    private func cond(_ icon: String, _ on: Bool, _ label: String) -> some View {
        Label(label, systemImage: icon).font(.caption).foregroundColor(on ? .green : .secondary)
    }

    @MainActor private func load(refresh: Bool) async {
        loading = true; defer { loading = false }
        do {
            status = try await api.obj("GET", "/api/wxbackup/status")
            if refresh && !status.o("connector").isEmpty {
                // 顺带检查 cookie：失效时服务器把连接器标成 needs_reauth（这里显示红字）
                do { _ = try await api.obj("GET", "/api/wxbackup/115/account?refresh=1", timeout: 30) }
                catch { err = error.localizedDescription }
                status = try await api.obj("GET", "/api/wxbackup/status")
            } else { err = "" }
        } catch { err = error.localizedDescription }
    }

    private func bytes(_ v: Double) -> String { ByteCountFormatter.string(fromByteCount: Int64(v), countStyle: .file) }
    private func fmtTime(_ t: Double) -> String {
        let f = DateFormatter(); f.dateFormat = "M月d日 HH:mm"
        return f.string(from: Date(timeIntervalSince1970: t)) + "（\(WxBackup.ago(t))）"
    }
}

private struct KeyBox: Identifiable { let key: String; var id: String { key } }

/// 恢复密钥：第一次开启时必须确认「已抄写」才开启
struct RecoveryKeySheet: View {
    let key: String
    let first: Bool
    @Binding var ack: Bool
    let done: () -> Void
    var body: some View {
        NavigationStack {
            Form {
                Section(footer: Text(first ? "这是唯一能解开备份的钥匙：aiw 服务器和 115 都没有它。请抄在纸上收好，丢了就再也恢复不了。以后可以在这里用面容 ID 再查看。"
                                           : "恢复时在电脑上运行 tools/wxbackup/restore.py，输入这串密钥。")) {
                    Text(key).font(.system(.body, design: .monospaced)).textSelection(.enabled)
                    Button("复制") { UIPasteboard.general.string = key }
                }
                if first {
                    Section { Toggle("我已经抄下恢复密钥", isOn: $ack).tint(amber) }
                }
            }
            .navigationTitle("恢复密钥").navigationBarTitleDisplayMode(.inline)
            .toolbar { ToolbarItem(placement: .confirmationAction) { Button(first ? (ack ? "开启备份" : "稍后") : "完成") { done() } } }
        }
    }
}

/// 115 扫码：服务器向 115 要二维码；用 115 App「扫一扫」扫它（同一台手机可以保存到相册，在 115 App 扫一扫里选相册图片）
struct Pan115LoginSheet: View {
    @EnvironmentObject var api: API
    @Environment(\.dismiss) var dismiss
    let apps: [JSON]
    let defaultApp: String
    @State private var app = ""
    @State private var uid = ""
    @State private var qrText = ""
    @State private var image: UIImage?
    @State private var msg = ""
    @State private var busy = false
    @State private var done = false
    @State private var poll: Task<Void, Never>?

    var body: some View {
        NavigationStack {
            Form {
                Section(footer: Text("115 同一类设备只能有一个在线。aiw 用下面选的这个端登录，不会挤掉你的 115 App（iOS）和网页；只有你自己也在用这个端时才会互相挤。")) {
                    Picker("登录为", selection: $app) {
                        ForEach(apps.indices, id: \.self) { i in Text(apps[i].s("label")).tag(apps[i].s("id")) }
                    }
                }
                Section {
                    if let img = image {
                        HStack { Spacer(); Image(uiImage: img).interpolation(.none).resizable().scaledToFit().frame(width: 220, height: 220); Spacer() }
                        Button("保存二维码到相册") { UIImageWriteToSavedPhotosAlbum(img, nil, nil, nil); msg = "已保存：打开 115 App › 扫一扫 › 相册，选这张图" }
                        if let u = URL(string: qrText), qrText.hasPrefix("http") {
                            Button("在 115 App 里打开") { UIApplication.shared.open(u) }
                        }
                    }
                    Button(image == nil ? "获取二维码" : "换一个二维码") { Task { await start() } }.disabled(busy)
                    if !msg.isEmpty { Text(msg).font(.caption).foregroundColor(done ? .green : .secondary) }
                }
            }
            .navigationTitle("连接 115 网盘").navigationBarTitleDisplayMode(.inline)
            .toolbar { ToolbarItem(placement: .cancellationAction) { Button(done ? "完成" : "取消") { poll?.cancel(); dismiss() } } }
            .onAppear { if app.isEmpty { app = defaultApp.isEmpty ? "alipaymini" : defaultApp } }
            .onDisappear { poll?.cancel() }
        }
    }

    @MainActor private func start() async {
        busy = true; defer { busy = false }
        poll?.cancel()
        do {
            let r = try await api.obj("POST", "/api/wxbackup/115/login", ["app": app])
            uid = r.s("uid"); qrText = r.s("qrcode")
            if let comma = r.s("qrcode_png").firstIndex(of: ","), let d = Data(base64Encoded: String(r.s("qrcode_png")[r.s("qrcode_png").index(after: comma)...])) {
                image = UIImage(data: d)
            }
            msg = "用 115 App「扫一扫」扫这个二维码，然后在 App 里确认登录"
            let id = uid
            poll = Task { await watch(id) }
        } catch { msg = error.localizedDescription }
    }

    @MainActor private func watch(_ id: String) async {
        while !Task.isCancelled {
            guard let r = try? await api.obj("GET", "/api/wxbackup/115/login/\(id)", timeout: 40) else {
                try? await Task.sleep(nanoseconds: 2_000_000_000); continue
            }
            let st = r.s("status")
            if !r.s("message").isEmpty { msg = r.s("message") }
            if st == "ok" {
                let acc = r.o("account").o("account")
                msg = "已连接：\(acc.s("user_name").isEmpty ? "115 账号" : acc.s("user_name"))"; done = true
                return
            }
            if ["expired", "canceled", "error"].contains(st) { return }
            try? await Task.sleep(nanoseconds: 1_000_000_000)
        }
    }
}
