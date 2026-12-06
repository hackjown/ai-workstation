import SwiftUI

/// v4.0.24 设置 › 📱 手机自动化 / 例程 › 通话录音转文字 + 通话记录 (CallRecorder.swift does the work).

/// the two rows in 设置 › 📱 手机自动化 / 例程
struct CallRecorderEntrySection: View {
    @ObservedObject var cr = CallRecorder.shared
    var body: some View {
        Section(header: Text("📞 通话录音").textCase(nil),
                footer: Text("巨魔录音机录下的电话、FaceTime、微信通话，挂断后自动转文字、写摘要和待办；录音存到你的 Google 云盘后从手机删除。")) {
            NavigationLink { CallRecorderSettingsView() } label: {
                HStack {
                    Label("通话录音转文字", systemImage: "waveform.badge.mic")
                    Spacer()
                    Text(cr.enabled ? "已开启" : "未开启").font(.caption).foregroundColor(.secondary)
                }
            }
            NavigationLink { CallRecordsView() } label: { Label("通话记录", systemImage: "list.bullet.rectangle") }
        }
    }
}

struct CallRecorderSettingsView: View {
    @EnvironmentObject var api: API
    @ObservedObject var cr = CallRecorder.shared
    @State private var server: JSON = [:]
    @State private var msg = ""
    @State private var clientId = ""
    @State private var clientSecret = ""
    @State private var dirText = CallRecorder.shared.customDir
    @State private var asrModel = ""
    @State private var loading = false

    private var google: JSON { server.o("google") }
    private func t(_ d: Date?) -> String {
        guard let d = d else { return "—" }
        let f = DateFormatter(); f.dateFormat = "M/d HH:mm:ss"; return f.string(from: d)
    }

    var body: some View {
        Form {
            Section(footer: Text("默认关闭。开启后：每次挂断（或发现新录音且文件大小稳定）就把录音交给 aiw 服务器转文字、生成摘要和待办，同时把录音原文件存到你的 Google 云盘「aiw 通话录音/年-月」。只有「转写和摘要都已保存到服务器」并且「云盘文件大小和 MD5 与手机上的一致」两件事都完成，才会立即从手机删除这个录音；任何一步失败都不删，下次重试。服务器转写用的临时音频处理完马上删除，不长期保存。录音、转写内容不写进日志。")) {
                Toggle("通话录音转文字", isOn: Binding(get: { cr.enabled }, set: { cr.setEnabled($0) }))
                Button { cr.runNow() } label: {
                    HStack { Label("立即处理一次", systemImage: "arrow.clockwise"); Spacer(); if cr.busy { ProgressView() } }
                }.disabled(cr.busy)
                if !cr.lastSummary.isEmpty {
                    Text("\(t(cr.lastRun)) \(cr.lastSummary)；待处理 \(cr.pendingCount) 个").font(.caption).foregroundColor(.secondary)
                }
            }

            Section(header: Text("Google 云盘").textCase(nil),
                    footer: Text("aiw 用自己的 Google 授权，只申请 drive.file 权限（只能看到 aiw 自己建的文件夹和文件），令牌加密保存在你的 aiw 服务器上。需要先在 Google Cloud 控制台创建「Web 应用」类型的 OAuth 客户端，把下面的重定向地址填进去，并启用 Google Drive API。")) {
                HStack {
                    Text("授权状态")
                    Spacer()
                    Text(google.b("connected") ? "已授权" : google.s("status") == "needs_reauth" ? "需要重新授权"
                         : google.b("has_client") ? "未授权" : "缺少 OAuth 客户端")
                        .foregroundColor(google.b("connected") ? .green : .orange)
                }
                if !google.s("redirect_uri").isEmpty {
                    VStack(alignment: .leading, spacing: 2) {
                        Text("重定向地址").font(.caption).foregroundColor(.secondary)
                        Text(google.s("redirect_uri")).font(.caption.monospaced()).textSelection(.enabled)
                    }
                }
                if !google.b("has_client") {
                    TextField("OAuth 客户端 ID", text: $clientId).textInputAutocapitalization(.never).autocorrectionDisabled()
                    SecureField("客户端密钥", text: $clientSecret)
                    Button("保存客户端") { Task { await saveClient() } }.disabled(clientId.isEmpty)
                }
                Button(google.b("connected") ? "重新授权 Google 云盘" : "授权 Google 云盘") { Task { await connect() } }
                    .disabled(!google.b("has_client"))
                if google.b("connected") || google.s("status") == "needs_reauth" {
                    Button("取消授权", role: .destructive) { Task { await disconnect() } }
                }
            }

            Section(header: Text("录音目录").textCase(nil),
                    footer: Text("巨魔录音机 2.14 起把资料放在 /var/mobile/Library/Preferences/wiki.qaq.trapp（更早是 /var/mobile/Media/TrollRecorder）。留空自动探测；探测不到时把巨魔录音机里看到的实际目录填进来。只会删除核对通过的那一个音频文件，不动巨魔录音机的数据库和设置。")) {
                HStack { Text("正在监视"); Spacer(); Text(cr.activeDir.isEmpty ? "没找到" : cr.activeDir).font(.caption).foregroundColor(.secondary).lineLimit(2) }
                ForEach(cr.probes) { p in
                    VStack(alignment: .leading, spacing: 2) {
                        Text(p.path).font(.caption.monospaced()).lineLimit(2)
                        Text(!p.exists ? "不存在" : "\(p.readable ? "可读" : "不可读")\(p.writable ? "·可写" : "·不可写")·录音 \(p.files) 个\(p.via == "root helper" ? "（经巨魔 root 助手）" : "")")
                            .font(.caption2).foregroundColor(p.exists && p.readable ? .green : .secondary)
                    }
                }
                TextField("自定义目录（可留空）", text: $dirText).textInputAutocapitalization(.never).autocorrectionDisabled()
                Button("保存目录并重新探测") { cr.setCustomDir(dirText) }
            }

            Section(header: Text("巨魔录音机进程").textCase(nil),
                    footer: Text("每 5 分钟检查一次巨魔录音机的后台录音服务（aiw 在后台保活时才会定时运行）。不在就先在后台拉起（不打扰前台）；后台拉不起来时，只在没有通话、且手机没在使用（锁屏或熄屏）时才正常打开它，否则延后。跟随上面的总开关。")) {
                Toggle("自动检查并拉起", isOn: Binding(get: { cr.watchdogOn }, set: { cr.setWatchdog($0) }))
                Toggle("后台拉不起来时允许打开到前台", isOn: Binding(get: { cr.allowForeground }, set: { cr.setForeground($0) }))
                HStack {
                    Text("服务状态"); Spacer()
                    Text(cr.watch.installed == false ? "未安装" : cr.watch.running == true ? "运行中" : cr.watch.running == false ? "没在运行" : "未检查")
                        .foregroundColor(cr.watch.running == true ? .green : .orange)
                }
                if !cr.watch.processes.isEmpty {
                    Text("进程：" + cr.watch.processes.joined(separator: "、") + (cr.watch.via.isEmpty ? "" : "（\(cr.watch.via)）")).font(.caption)
                }
                Text("上次检查：\(t(cr.watch.checkedAt))").font(.caption).foregroundColor(.secondary)
                Text("上次拉起：\(t(cr.watch.lastLaunchAt)) \(cr.watch.lastLaunchOK == nil ? "" : cr.watch.lastLaunchOK == true ? "成功" : "失败")")
                    .font(.caption).foregroundColor(.secondary)
                if !cr.watch.lastLaunchText.isEmpty { Text(cr.watch.lastLaunchText).font(.caption2).foregroundColor(.secondary) }
                if !cr.watch.deferred.isEmpty { Text(cr.watch.deferred).font(.caption2).foregroundColor(.orange) }
            }

            Section(header: Text("最近处理").textCase(nil)) {
                if cr.recent.isEmpty { Text("还没有处理过录音").foregroundColor(.secondary) }
                ForEach(cr.recent) { e in
                    VStack(alignment: .leading, spacing: 2) {
                        HStack { Text(e.ok ? "✅" : "⏸"); Text(e.name).font(.caption).lineLimit(1); Spacer(); Text(t(e.at)).font(.caption2).foregroundColor(.secondary) }
                        Text(e.result).font(.caption2).foregroundColor(e.ok ? .secondary : .orange)
                    }
                }
            }

            Section(header: Text("转写模型（服务器）").textCase(nil),
                    footer: Text("留空用 \(server.s("default_asr_model").isEmpty ? "qwen3-asr-flash" : server.s("default_asr_model"))，走「通话」模型的供应商（没设就用主模型的）。whisper 类模型走 /audio/transcriptions。\(server.b("ffmpeg") ? "" : "服务器没有 ffmpeg，长录音无法切段，请更新服务器镜像。")")) {
                TextField("转写模型名", text: $asrModel).textInputAutocapitalization(.never).autocorrectionDisabled()
                Button("保存") { Task { await saveASR() } }
            }
            if !msg.isEmpty { Section { Text(msg).font(.caption).foregroundColor(.orange) } }
        }
        .navigationTitle("通话录音转文字").navigationBarTitleDisplayMode(.inline)
        .task { await load(); CallRecorder.shared.probeAsync() }
        .refreshable { await load() }
    }

    private func load() async {
        do {
            let s = try await api.obj("GET", "/api/callrec/settings")
            server = s; asrModel = s.s("asr_model"); msg = ""
        } catch { msg = "读取服务器设置失败：\(error.localizedDescription)（服务器需要更新到 4.0.24）" }
    }
    private func saveClient() async {
        do {
            _ = try await api.obj("PUT", "/api/oauth/settings", ["providers": ["google": ["client_id": clientId, "client_secret": clientSecret]]])
            clientSecret = ""; await load()
        } catch { msg = error.localizedDescription }
    }
    private func connect() async {
        do {
            let r = try await api.obj("POST", "/api/callrec/google/connect")
            if let u = URL(string: r.s("authorize_url")), r.s("status") == "authorize" { DispatchQueue.main.async { UIApplication.shared.open(u) } }
            else { msg = r.s("message") }
        } catch { msg = error.localizedDescription }
    }
    private func disconnect() async {
        _ = try? await api.obj("DELETE", "/api/callrec/google"); await load()
    }
    private func saveASR() async {
        do { server = try await api.obj("PUT", "/api/callrec/settings", ["asr_model": asrModel]); msg = "已保存" }
        catch { msg = error.localizedDescription }
    }
}

/// 通话记录: time, who, how long, summary; search; tap for the full transcript
struct CallRecordsView: View {
    @EnvironmentObject var api: API
    @State private var items: [JSON] = []
    @State private var q = ""
    @State private var total = 0
    @State private var err = ""
    var body: some View {
        List {
            if !err.isEmpty { Text(err).foregroundColor(.orange).font(.caption) }
            if items.isEmpty && err.isEmpty { Text(q.isEmpty ? "还没有通话记录" : "没有找到").foregroundColor(.secondary) }
            ForEach(items.indices, id: \.self) { i in
                let it = items[i]
                NavigationLink { CallRecordDetail(id: it.s("id")) } label: { CallRecordRow(it: it) }
            }
        }
        .searchable(text: $q, prompt: "搜索对方、摘要、转写内容")
        .onSubmit(of: .search) { Task { await load() } }
        .onChange(of: q) { v in if v.isEmpty { Task { await load() } } }
        .navigationTitle(total > 0 ? "通话记录（\(total)）" : "通话记录").navigationBarTitleDisplayMode(.inline)
        .task { await load() }
        .refreshable { await load() }
    }
    private func load() async {
        do {
            let enc = q.addingPercentEncoding(withAllowedCharacters: .urlQueryAllowed)?.replacingOccurrences(of: "+", with: "%2B") ?? ""
            let r = try await api.obj("GET", "/api/callrec/items?limit=100&q=\(enc)")
            items = r.a("items"); total = Int(r.d("total")); err = ""
        } catch { err = "读取失败：\(error.localizedDescription)" }
    }
}

struct CallRecordRow: View {
    let it: JSON
    var body: some View {
        VStack(alignment: .leading, spacing: 3) {
            HStack {
                Text(it.s("counterpart").isEmpty ? "未知对方" : it.s("counterpart")).font(.headline).lineLimit(1)
                if !it.s("app").isEmpty { Text(it.s("app")).font(.caption2).padding(.horizontal, 5).background(Color.secondary.opacity(0.15)).cornerRadius(4) }
                Spacer()
                Text(CallRecordRow.when(it.d("recorded_at"))).font(.caption).foregroundColor(.secondary)
            }
            Text("时长 \(CallRecordRow.dur(it.d("duration")))\(it.s("topic").isEmpty ? "" : " · " + it.s("topic"))").font(.caption).foregroundColor(.secondary)
            if !it.s("summary").isEmpty { Text(it.s("summary")).font(.subheadline).lineLimit(3) }
            else { Text(it.s("error").isEmpty ? "处理中…" : it.s("error")).font(.caption).foregroundColor(.orange).lineLimit(2) }
            if !it.s("snippet").isEmpty { Text(it.s("snippet")).font(.caption).foregroundColor(.secondary).lineLimit(2) }
        }.padding(.vertical, 2)
    }
    static func when(_ ts: Double) -> String {
        guard ts > 0 else { return "" }
        let f = DateFormatter(); f.dateFormat = "yyyy-MM-dd HH:mm"; return f.string(from: Date(timeIntervalSince1970: ts))
    }
    static func dur(_ s: Double) -> String {
        guard s > 0 else { return "—" }
        let n = Int(s.rounded()); return n >= 60 ? "\(n / 60)分\(n % 60)秒" : "\(n)秒"
    }
}

struct CallRecordDetail: View {
    @EnvironmentObject var api: API
    let id: String
    @State private var r: JSON = [:]
    @State private var err = ""
    var body: some View {
        List {
            if !err.isEmpty { Text(err).foregroundColor(.orange) }
            Section {
                CallRecordRow(it: r)
                if !r.s("drive_link").isEmpty, let u = URL(string: r.s("drive_link")) {
                    Link(destination: u) { Label("在 Google 云盘打开录音（\(r.s("drive_folder"))）", systemImage: "externaldrive") }
                }
                if r.b("local_deleted") { Text("手机上的录音已在核对后删除").font(.caption).foregroundColor(.secondary) }
            }
            let todos = (r["todos"] as? [String]) ?? []
            if !todos.isEmpty {
                Section(header: Text("待办").textCase(nil)) { ForEach(todos, id: \.self) { Text("☐ " + $0) } }
            }
            Section(header: Text("全文").textCase(nil)) {
                Text(r.s("transcript").isEmpty ? "（还没有转写）" : r.s("transcript")).textSelection(.enabled).font(.body)
            }
        }
        .navigationTitle("通话详情").navigationBarTitleDisplayMode(.inline)
        .task {
            do { r = try await api.obj("GET", "/api/callrec/items/\(id)") } catch { err = error.localizedDescription }
        }
    }
}
