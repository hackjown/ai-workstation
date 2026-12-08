import SwiftUI
import AVFoundation
import EventKit

/// v4.0.24 设置 › 通话录音转文字 + 通话记录 + 云盘录音文件 (CallRecorder.swift does the work).

/// Standalone section in 设置 (top-level SettingsView)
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
            NavigationLink { DriveRecordingsView() } label: { Label("云盘录音文件", systemImage: "icloud.and.arrow.down") }
        }
    }
}

struct CallRecorderSettingsView: View {
    @EnvironmentObject var api: API
    @ObservedObject var cr = CallRecorder.shared
    @State private var server: JSON = [:]
    @State private var msg = ""
    @State private var dirText = CallRecorder.shared.customDir
    @State private var loading = false
    @State private var asrTest: JSON = [:]
    @State private var asrTesting = false
    @State private var localSt: JSON = [:]
    @State private var localBusy = false
    private let localTick = Timer.publish(every: 15, on: .main, in: .common).autoconnect()

    private var drive: JSON { server.o("drive") }
    private var asr: JSON { server.o("asr") }
    // v4.0.27 本地转写（云电脑 FunASR）
    private var local: JSON { server.o("local") }
    private var lst: JSON { localSt.isEmpty ? local.o("status") : localSt }
    private var isLocal: Bool { server.s("asr_mode_effective") == "local" }
    private func localStateText(_ st: JSON) -> String {
        switch st.s("state") {
        case "ready": return "就绪"
        case "installing": return "安装中"
        case "failed": return "安装失败"
        case "none": return "未安装"
        case "no_machine": return "没有云电脑"
        default: return "未知（点刷新状态）"
        }
    }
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

            // v4.0.25: the Drive copy uses the 设置 › 连接器「Google 云端硬盘」connector (no authorisation here)
            Section(header: Text("Google 云端硬盘").textCase(nil),
                    footer: Text("录音原文件用 设置 › 连接器 里已连接的「Google 云端硬盘」上传到「aiw 通话录音/年-月」，这里不需要单独授权。")) {
                HStack {
                    Text("Google 云端硬盘")
                    Spacer()
                    Text(drive.b("can_upload") ? "已连接" : drive.b("connected") ? "已连接（只读，不能上传）" : "未连接")
                        .foregroundColor(drive.b("can_upload") ? .green : .orange)
                }
                if !drive.b("can_upload") {
                    Text(drive.s("message").isEmpty ? "去 设置 › 连接器 连接" : drive.s("message"))
                        .font(.caption).foregroundColor(.orange)
                }
            }

            Section(header: Text("录音目录").textCase(nil),
                    footer: Text("巨魔录音机 2.14 起把资料放在 /var/mobile/Library/Preferences/wiki.qaq.trapp（更早是 /var/mobile/Media/TrollRecorder；也有版本放在 /var/mobile/Media/DCIM/TrollRecorder/Recordings/日期/编号/）。留空自动探测；探测不到时把巨魔录音机里看到的实际目录填进来。只会删除核对通过的那一个音频文件，不动巨魔录音机的数据库和设置。")) {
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
                        HStack {
                            Text(e.ok ? "✅" : "⏸"); Text(e.name).font(.caption).lineLimit(1)
                            if (e.count ?? 1) > 1 { Text("×\(e.count ?? 1)").font(.caption2).foregroundColor(.secondary) }
                            Spacer(); Text(t(e.at)).font(.caption2).foregroundColor(.secondary)
                        }
                        Text(e.result).font(.caption2).foregroundColor(e.ok ? .secondary : .orange)
                    }
                }
            }

            transcribeSection

            historySection

            splitSection

            Section(header: Text("模型（服务器）").textCase(nil),
                    footer: Text("转写：选「主模型供应商」时，通话模型能转写文件就用它，否则用主模型供应商的 qwen3.8-omni-flash；选「云电脑本地」时用云电脑上的 FunASR。摘要和待办用主模型（设置 › 模型）。\(server.b("ffmpeg") ? "" : "服务器没有 ffmpeg，长录音无法切段，请更新服务器镜像。")")) {
                HStack { Text("转写"); Spacer(); Text(asr.s("model").isEmpty ? "—" : asr.s("model")).font(.caption).foregroundColor(.secondary) }
                HStack { Text("摘要/待办"); Spacer(); Text(server.s("summary_model").isEmpty ? "—" : server.s("summary_model")).font(.caption).foregroundColor(.secondary) }
                // v4.0.26 测试转写: 1 s of built-in silence through the server's transcription request; the gateway's
                // HTTP status and error are shown as they are, so a 500 can be checked without a real call
                Button { Task { await testASR() } } label: {
                    HStack { Label("测试转写", systemImage: "stethoscope"); Spacer(); if asrTesting { ProgressView() } }
                }.disabled(asrTesting)
                if !asrTest.isEmpty {
                    let ok = asrTest.b("ok")
                    let isLocalTest = asrTest.s("mode") == "local"
                    Text(ok ? (isLocalTest ? "✅ 本地转写正常（1 秒内置音频，总耗时 \(Int(asrTest.d("ms"))) ms，其中模型推理 \(String(format: "%.1f", asrTest.d("asr_s"))) s）"
                                           : "✅ 转写接口正常（HTTP 200，\(Int(asrTest.d("ms"))) ms，请求方式 \(asrTest.s("variant"))）")
                            : "❌ \(asrTest.s("error").isEmpty ? "失败" : asrTest.s("error"))\(isLocalTest ? "（\(Int(asrTest.d("ms"))) ms）" : "")")
                        .font(.caption).foregroundColor(ok ? .green : .orange).textSelection(.enabled)
                    Text("模型 \(asrTest.s("model")) · 供应商 \(asrTest.s("provider")) · \(asrTest.s("host"))").font(.caption2).foregroundColor(.secondary)
                    ForEach(Array(asrTest.a("attempts").enumerated()), id: \.offset) { _, a in
                        Text("\(a.s("variant"))：HTTP \(Int(a.d("status")))\(a.s("code").isEmpty ? "" : " " + a.s("code"))\(a.s("message").isEmpty ? "" : " " + a.s("message"))")
                            .font(.caption2.monospaced()).foregroundColor(.secondary).textSelection(.enabled)
                    }
                }
            }
            if !msg.isEmpty { Section { Text(msg).font(.caption).foregroundColor(.orange) } }
        }
        .navigationTitle("通话录音转文字").navigationBarTitleDisplayMode(.inline)
        .task { await load(); CallRecorder.shared.probeAsync() }
        .refreshable { await load() }
        .onReceive(localTick) { _ in
            // while the cloud machine installs, the server keeps reading its status: show the latest one
            guard isLocal, lst.s("state") == "installing" else { return }
            Task { if let s = try? await api.obj("GET", "/api/callrec/local?machine=\(local.s("machine_pref"))") { localSt = s } }
        }
    }

    /// v4.0.27 转写方式 + 云电脑 + 本地转写安装状态 (own property: keeps the Form body small for the type checker)
    @ViewBuilder private var transcribeSection: some View {
        // v4.0.27 转写方式: 云电脑本地（FunASR）or 主模型供应商 omni; which cloud machine; local install state
        Section(header: Text("转写方式").textCase(nil),
                footer: Text("云电脑本地（FunASR）：录音传到你的 InstaBox 云电脑，用 FunASR（paraformer-zh + 标点 + cam++ 说话人分离）转成「说话人A：/说话人B：」逐字稿（录音带分声道时不用 cam++，两路分别转写后标成「我：/对方：」），转完立即删除云电脑上的临时音频和结果文件；需要时自动唤醒云电脑并保持唤醒到转完。第一次要安装（下载约 2.3 GB 模型，10-30 分钟）。失败时录音留在手机上，按 10 分钟、30 分钟、2 小时、6 小时重试，不会自动改用 omni（除非打开下面的回退）。")) {
            Picker("转写方式", selection: Binding(get: { server.s("asr_mode_effective") },
                                                set: { v in Task { await put(["asr_mode": v]) } })) {
                ForEach(Array(server.a("asr_modes").enumerated()), id: \.offset) { _, m in
                    Text(m.s("label")).tag(m.s("id"))
                }
            }
            if isLocal {
                Picker("云电脑", selection: Binding(get: { local.s("machine_pref") },
                                                 set: { v in Task { await put(["local_machine": v]); localSt = [:] } })) {
                    Text("自动（第一台可用）").tag("")
                    ForEach(Array(local.a("machines").enumerated()), id: \.offset) { _, m in
                        Text(m.s("name") + (m.b("ready") ? "" : "（未就绪）")).tag(m.s("id"))
                    }
                }
                HStack {
                    Text("本地转写"); Spacer()
                    Text(localStateText(lst)).foregroundColor(lst.s("state") == "ready" ? .green : .orange)
                }
                if !lst.s("detail").isEmpty && lst.s("state") != "ready" {
                    Text(lst.s("detail")).font(.caption).foregroundColor(lst.s("state") == "failed" ? .red : .secondary).textSelection(.enabled)
                }
                if !lst.s("error").isEmpty { Text(lst.s("error")).font(.caption).foregroundColor(.orange) }
                if lst.b("asleep") { Text("云电脑休眠中，显示的是上次读到的状态").font(.caption2).foregroundColor(.secondary) }
                if !lst.o("info").isEmpty {
                    let i = lst.o("info")
                    Text("云电脑剩余磁盘 \(String(format: "%.1f", i.d("free_gb"))) GB · 内存 \(String(format: "%.1f", i.d("mem_gb"))) GB · 模型 \(Int(i.d("models_mb"))) MB")
                        .font(.caption2).foregroundColor(.secondary)
                }
                Button { Task { await installLocal() } } label: {
                    HStack { Label("安装/更新本地转写", systemImage: "square.and.arrow.down"); Spacer(); if localBusy { ProgressView() } }
                }.disabled(localBusy || local.a("machines").isEmpty || lst.s("state") == "installing")
                Button("刷新状态") { Task { await refreshLocal() } }.disabled(localBusy)
                Toggle("本地失败时改用 omni 转写", isOn: Binding(get: { local.b("fallback_omni") },
                                                          set: { v in Task { await put(["local_fallback_omni": v]) } }))
            }
        }
    }

    /// v4.0.28 历史旧录音策略（仅转存云盘并删除，不转写/不写摘要）+ 一键清理错误记录
    private var historyTag: String {
        let m = server.s("history_mode")
        if m == "from_now" { return "from_now" }
        if m == "days" {
            let d = Int(server.d("history_archive_days"))
            return "days:\(d > 0 ? d : 1)"
        }
        return "all"
    }
    @ViewBuilder private var historySection: some View {
        Section(header: Text("历史录音策略与清理").textCase(nil),
                footer: Text("手机里积压几千条旧录音时，建议选「此刻之前仅转存删除」或「1 天前仅转存删除」：历史旧录音直接上传 Google 云盘核对 MD5 后从手机删除（不跑转写、不消耗摘要 token、速度快 10 倍以上），挂断的新通话始终排在最前面及时完成转写和摘要。")) {
            Picker("历史旧录音", selection: Binding(get: { historyTag }, set: { v in
                Task {
                    if v == "from_now" {
                        await put(["history_mode": "from_now"])
                    } else if v.hasPrefix("days:"), let d = Int(v.dropFirst(5)) {
                        await put(["history_mode": "days", "history_archive_days": d])
                    } else {
                        await put(["history_mode": "all"])
                    }
                }
            })) {
                Text("全部转写并写摘要").tag("all")
                Text("此刻之前仅转存删除（推荐）").tag("from_now")
                Text("1 天前仅转存删除").tag("days:1")
                Text("3 天前仅转存删除").tag("days:3")
                Text("7 天前仅转存删除").tag("days:7")
            }
            if server.s("history_mode") == "from_now", server.d("history_cutoff_ts") > 0 {
                Text("切分时间：\(CallRecordRow.when(server.d("history_cutoff_ts")))（之前仅转存删除，之后新通话正常转写摘要）")
                    .font(.caption2).foregroundColor(.secondary)
            }
            Button(role: .destructive) {
                Task {
                    do {
                        let r = try await api.obj("POST", "/api/callrec/cleanup_failed", JSON())
                        msg = "已清理 \(Int(r.d("deleted"))) 条错误通话记录"
                    } catch { msg = "清理失败：\(error.localizedDescription)" }
                }
            } label: {
                Label("一键清理之前转换失败/错误的记录", systemImage: "trash.slash")
            }
        }
    }

    /// v4.0.27 分声道（我/对方）: did the latest recording come with its channels apart, how the server split the last
    /// one, and the 交换我/对方 switch
    private var split: JSON { server.o("split") }
    private func splitModeText(_ last: JSON) -> String {
        switch last.s("mode") {
        case "files": return "最近一次转写：按两个分通道文件分开转写（我 = \(last.o("src").s("me"))，对方 = \(last.o("src").s("other"))）"
        case "stereo": return "最近一次转写：按双声道分开转写（我 = \(last.o("src").s("me"))，对方 = \(last.o("src").s("other"))）"
        case "mono": return "最近一次转写：没有分声道，整段转写（说话人A/B）"
        default: return "服务器还没有转写过录音"
        }
    }
    @ViewBuilder private var splitSection: some View {
        Section(header: Text("分声道（我 / 对方）").textCase(nil),
                footer: Text(split.s("hint").isEmpty ? "在巨魔录音机 › 设置 › 后处理与输出（旧版叫「混音器与合并器」）里打开「保留通道」（正式版功能），录音会把麦克风（我）和扬声器（对方）分开保存；aiw 会分别转写两路，逐字稿标成「我：」「对方：」。没打开时仍按「说话人A/B」区分。" : split.s("hint"))) {
            Text(cr.splitInfo.isEmpty ? "还没有检查过录音（点「立即处理一次」）" : cr.splitInfo)
                .font(.caption).foregroundColor(cr.splitInfo.contains("检测到分声道") ? .green : .secondary)
            Text(splitModeText(split.o("last"))).font(.caption).foregroundColor(.secondary)
            ForEach(Array(((split.o("last")["notes"] as? [String]) ?? []).enumerated()), id: \.offset) { _, n in
                Text("⚠️ " + n).font(.caption2).foregroundColor(.orange)
            }
            Toggle("交换我/对方", isOn: Binding(get: { split.b("swap") }, set: { v in Task { await put(["swap_channels": v]) } }))
            Text("转写出来「我」和「对方」说反了就打开它：两个分通道文件时交换两者，双声道文件时交换左右声道（对之后的录音生效）。")
                .font(.caption2).foregroundColor(.secondary)
        }
    }

    private func put(_ body: JSON) async {
        do { server = try await api.obj("PUT", "/api/callrec/settings", body); msg = "" }
        catch { msg = "保存失败：\(error.localizedDescription)（服务器需要更新到 4.0.27）" }
    }

    private func refreshLocal() async {
        localBusy = true
        defer { localBusy = false }
        do { localSt = try await api.obj("GET", "/api/callrec/local?refresh=1&machine=\(local.s("machine_pref"))", nil, timeout: 90) }
        catch { msg = "读取本地转写状态失败：\(error.localizedDescription)（服务器需要更新到 4.0.27）" }
    }

    private func installLocal() async {
        localBusy = true
        defer { localBusy = false }
        var body: JSON = ["update": lst.s("state") == "ready"]
        if !local.s("machine_pref").isEmpty { body["machine"] = local.s("machine_pref") }
        do { localSt = try await api.obj("POST", "/api/callrec/local/install", body, timeout: 60) }
        catch { msg = "开始安装失败：\(error.localizedDescription)" }
    }

    private func testASR() async {
        asrTesting = true
        defer { asrTesting = false }
        // local: wakes the cloud machine and may load the models first (up to a few minutes)
        do { asrTest = try await api.obj("POST", "/api/callrec/test_asr", JSON(), timeout: isLocal ? 420 : 120) }
        catch { asrTest = ["ok": false, "error": "调用测试接口失败：\(error.localizedDescription)（服务器需要更新到 4.0.26）"] }
    }

    private func load() async {
        do {
            let s = try await api.obj("GET", "/api/callrec/settings")
            server = s; msg = ""
        } catch { msg = "读取服务器设置失败：\(error.localizedDescription)（服务器需要更新到 4.0.24）" }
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
        .toolbar {
            ToolbarItem(placement: .navigationBarTrailing) {
                NavigationLink { DriveRecordingsView() } label: { Label("云盘录音", systemImage: "icloud") }
            }
        }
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
        let todos = (it["todos"] as? [String]) ?? []
        let added = Set((it["reminders_added"] as? [String]) ?? [])
        let pendingTodos = todos.filter { !added.contains($0) }.count
        VStack(alignment: .leading, spacing: 3) {
            HStack(spacing: 5) {
                Text(it.s("counterpart").isEmpty ? "未知对方" : it.s("counterpart")).font(.headline).lineLimit(1)
                if !it.s("app").isEmpty {
                    Text(it.s("app")).font(.caption2).padding(.horizontal, 5).padding(.vertical, 1)
                        .background(Color.secondary.opacity(0.15)).cornerRadius(4)
                }
                if !it.s("direction").isEmpty {
                    Text(it.s("direction")).font(.caption2).foregroundColor(.secondary)
                        .padding(.horizontal, 5).padding(.vertical, 1)
                        .background(Color.secondary.opacity(0.10)).cornerRadius(4)
                }
                Spacer()
                Text(CallRecordRow.when(it.d("recorded_at"))).font(.caption).foregroundColor(.secondary)
            }
            HStack(spacing: 6) {
                Text("时长 \(CallRecordRow.dur(it.d("duration")))\(it.s("topic").isEmpty ? "" : " · " + it.s("topic"))")
                    .font(.caption).foregroundColor(.secondary).lineLimit(1)
                if pendingTodos > 0 {
                    Spacer()
                    Text("交代 \(pendingTodos) 件事")
                        .font(.caption2.weight(.medium)).foregroundColor(.orange)
                        .padding(.horizontal, 6).padding(.vertical, 2)
                        .background(Color.orange.opacity(0.14)).cornerRadius(5)
                }
            }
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

/// Native AVPlayer wrapper for streaming Google Drive call recordings through Aiw API (/api/callrec/drive/files/{fid}/audio).
final class CallAudioPlayer: ObservableObject {
    @Published var playing = false
    @Published var loading = false
    @Published var activeId = ""
    @Published var currentTime: Double = 0
    @Published var duration: Double = 0
    @Published var rate: Float = 1.0
    @Published var error = ""

    private var player: AVPlayer?
    private var timeObs: Any?
    private var endObs: NSObjectProtocol?
    private var statusObs: NSKeyValueObservation?

    func toggle(fileId: String, api: API) {
        if activeId == fileId, let p = player {
            if playing {
                p.pause()
                playing = false
            } else {
                if duration > 0 && currentTime >= duration - 0.3 {
                    p.seek(to: .zero)
                }
                configureSession()
                p.playImmediately(atRate: rate)
                playing = true
            }
            return
        }
        play(fileId: fileId, api: api)
    }

    func play(fileId: String, api: API) {
        stop()
        guard !fileId.isEmpty, let u = api.url("/api/callrec/drive/files/\(fileId)/audio") else {
            error = "音频地址无效"
            return
        }
        error = ""
        activeId = fileId
        loading = true
        configureSession()
        var headers: [String: String] = [:]
        if !api.token.isEmpty { headers["Authorization"] = "Bearer \(api.token)" }
        let asset = AVURLAsset(url: u, options: ["AVURLAssetHTTPHeaderFieldsKey": headers])
        let item = AVPlayerItem(asset: asset)
        let p = AVPlayer(playerItem: item)
        player = p
        statusObs = item.observe(\.status, options: [.new]) { [weak self] it, _ in
            DispatchQueue.main.async {
                guard let self = self else { return }
                if it.status == .readyToPlay {
                    self.loading = false
                    let d = it.duration.seconds
                    if d.isFinite && d > 0 { self.duration = d }
                } else if it.status == .failed {
                    self.loading = false
                    self.playing = false
                    self.error = it.error?.localizedDescription ?? "加载录音失败"
                }
            }
        }
        let interval = CMTime(seconds: 0.25, preferredTimescale: 600)
        timeObs = p.addPeriodicTimeObserver(forInterval: interval, queue: .main) { [weak self] t in
            guard let self = self else { return }
            let s = t.seconds
            if s.isFinite && s >= 0 { self.currentTime = s }
            if let d = p.currentItem?.duration.seconds, d.isFinite && d > 0 { self.duration = d }
        }
        endObs = NotificationCenter.default.addObserver(forName: .AVPlayerItemDidPlayToEndTime, object: item, queue: .main) { [weak self] _ in
            guard let self = self else { return }
            self.playing = false
            self.currentTime = self.duration
        }
        p.playImmediately(atRate: rate)
        playing = true
    }

    func seek(to seconds: Double) {
        guard let p = player else { return }
        let t = CMTime(seconds: max(0, seconds), preferredTimescale: 600)
        p.seek(to: t)
        currentTime = max(0, seconds)
    }

    func cycleRate() {
        let next: Float = rate < 1.25 ? 1.5 : (rate < 1.75 ? 2.0 : 1.0)
        rate = next
        if playing { player?.rate = next }
    }

    func stop() {
        if let o = timeObs, let p = player { p.removeTimeObserver(o) }
        timeObs = nil
        if let e = endObs { NotificationCenter.default.removeObserver(e) }
        endObs = nil
        statusObs?.invalidate(); statusObs = nil
        player?.pause()
        player = nil
        playing = false
        loading = false
        activeId = ""
        currentTime = 0
        duration = 0
    }

    private func configureSession() {
        let s = AVAudioSession.sharedInstance()
        try? s.setCategory(.playback, mode: .spokenAudio, options: [])
        try? s.setActive(true)
    }

    deinit { stop() }

    static func fmt(_ s: Double) -> String {
        guard s.isFinite && s >= 0 else { return "0:00" }
        let n = Int(s)
        return String(format: "%d:%02d", n / 60, n % 60)
    }
}

struct InlineDriveAudioBar: View {
    @EnvironmentObject var api: API
    @ObservedObject var player: CallAudioPlayer
    let fileId: String
    var body: some View {
        let isThis = player.activeId == fileId
        VStack(alignment: .leading, spacing: 6) {
            HStack(spacing: 12) {
                Button {
                    player.toggle(fileId: fileId, api: api)
                } label: {
                    Image(systemName: (isThis && player.playing) ? "pause.circle.fill" : "play.circle.fill")
                        .font(.system(size: 30))
                        .foregroundColor(amber)
                }
                .buttonStyle(.plain)
                if isThis && player.loading {
                    ProgressView().controlSize(.small)
                    Text("缓冲中…").font(.caption).foregroundColor(.secondary)
                } else {
                    Text(isThis ? "\(CallAudioPlayer.fmt(player.currentTime)) / \(CallAudioPlayer.fmt(player.duration))" : "点击直接播放录音")
                        .font(.caption.monospacedDigit()).foregroundColor(.secondary)
                }
                Spacer()
                if isThis {
                    Button {
                        player.cycleRate()
                    } label: {
                        Text(player.rate == 1.0 ? "1x" : (player.rate == 1.5 ? "1.5x" : "2x"))
                            .font(.caption.bold())
                            .padding(.horizontal, 8).padding(.vertical, 3)
                            .background(Color.secondary.opacity(0.16)).cornerRadius(6)
                    }
                    .buttonStyle(.plain)
                }
            }
            if isThis && player.duration > 0 {
                Slider(value: Binding(get: { player.currentTime }, set: { player.seek(to: $0) }),
                       in: 0...max(player.duration, 1))
                    .tint(amber)
            }
            if isThis && !player.error.isEmpty {
                Text(player.error).font(.caption2).foregroundColor(.orange)
            }
        }
        .padding(.vertical, 4)
    }
}

struct DriveRecordingsView: View {
    @EnvironmentObject var api: API
    @StateObject private var player = CallAudioPlayer()
    @State private var files: [JSON] = []
    @State private var totalBytes: Double = 0
    @State private var q = ""
    @State private var loading = false
    @State private var err = ""
    @State private var pendingDelete: JSON? = nil

    private func fmtSize(_ b: Double) -> String {
        if b >= 1024 * 1024 { return String(format: "%.1f MB", b / 1024 / 1024) }
        if b >= 1024 { return "\(Int(b / 1024)) KB" }
        return "\(Int(b)) B"
    }
    private func fmtISO(_ s: String) -> String {
        String(s.replacingOccurrences(of: "T", with: " ").prefix(16))
    }

    var body: some View {
        List {
            if !err.isEmpty { Text(err).foregroundColor(.orange).font(.caption) }
            if loading && files.isEmpty {
                HStack { ProgressView(); Text("正在读取 Google 云盘录音…").font(.caption).foregroundColor(.secondary) }
            }
            if !loading && files.isEmpty && err.isEmpty {
                Text(q.isEmpty ? "Google 云盘「aiw 通话录音」里还没有文件" : "没有找到匹配文件").foregroundColor(.secondary)
            }
            if !files.isEmpty {
                Section(footer: Text("共 \(files.count) 个录音文件 · 合计 \(fmtSize(totalBytes)) · 直接经 Aiw 在线播放或左滑删除")) {
                    ForEach(files.indices, id: \.self) { i in
                        let f = files[i]
                        let fid = f.s("id")
                        VStack(alignment: .leading, spacing: 4) {
                            HStack {
                                Text(f.s("counterpart").isEmpty ? f.s("name") : "\(f.s("counterpart")) · \(f.s("name"))")
                                    .font(.subheadline.bold()).lineLimit(1)
                                Spacer()
                                Text(fmtSize(f.d("size"))).font(.caption2).foregroundColor(.secondary)
                            }
                            Text("\(fmtISO(f.s("created_time"))) · \(f.s("folder"))\(f.d("duration") > 0 ? " · " + CallRecordRow.dur(f.d("duration")) : "")")
                                .font(.caption2).foregroundColor(.secondary)
                            if !f.s("summary").isEmpty {
                                Text(f.s("summary")).font(.caption).foregroundColor(.secondary).lineLimit(2)
                            }
                            InlineDriveAudioBar(player: player, fileId: fid)
                        }
                        .padding(.vertical, 2)
                        .swipeActions(edge: .trailing, allowsFullSwipe: false) {
                            Button(role: .destructive) { pendingDelete = f } label: { Label("删除", systemImage: "trash") }
                        }
                    }
                }
            }
        }
        .searchable(text: $q, prompt: "按文件名搜索云盘录音")
        .onSubmit(of: .search) { Task { await load() } }
        .onChange(of: q) { v in if v.isEmpty { Task { await load() } } }
        .navigationTitle("云盘录音文件").navigationBarTitleDisplayMode(.inline)
        .task { await load() }
        .refreshable { await load() }
        .onDisappear { player.stop() }
        .alert("删除云盘录音", isPresented: Binding(get: { pendingDelete != nil }, set: { if !$0 { pendingDelete = nil } })) {
            Button("取消", role: .cancel) { pendingDelete = nil }
            Button("永久删除", role: .destructive) {
                if let f = pendingDelete { Task { await deleteFile(f) } }
                pendingDelete = nil
            }
        } message: {
            Text("确定从 Google 云盘永久删除「\(pendingDelete?.s("name") ?? "")」？")
        }
    }

    private func load() async {
        loading = true; defer { loading = false }
        do {
            let enc = q.addingPercentEncoding(withAllowedCharacters: .urlQueryAllowed)?.replacingOccurrences(of: "+", with: "%2B") ?? ""
            let r = try await api.obj("GET", "/api/callrec/drive/files?limit=150&q=\(enc)", nil, timeout: 60)
            files = r.a("files"); totalBytes = r.d("total_bytes"); err = ""
        } catch { err = "读取云盘失败：\(error.localizedDescription)" }
    }

    private func deleteFile(_ f: JSON) async {
        let fid = f.s("id")
        guard !fid.isEmpty else { return }
        if player.activeId == fid { player.stop() }
        do {
            _ = try await api.obj("DELETE", "/api/callrec/drive/files/\(fid)", nil, timeout: 60)
            files.removeAll { $0.s("id") == fid }
            totalBytes = files.reduce(0) { $0 + $1.d("size") }
        } catch { err = "删除失败：\(error.localizedDescription)" }
    }
}

struct CallDialogueTurn: Identifiable {
    let id: Int
    let role: String      // "me" | "other" | "unknown"
    let speaker: String
    let text: String
}

/// Parses server dialogue array (or falls back to local transcript parsing for older servers).
private func callDialogueTurns(from r: JSON) -> [CallDialogueTurn] {
    let otherName = r.s("counterpart").isEmpty ? "对方" : r.s("counterpart")
    let rawDialogue = r.a("dialogue")
    if !rawDialogue.isEmpty {
        return rawDialogue.enumerated().compactMap { idx, item in
            let txt = item.s("text").trimmingCharacters(in: .whitespacesAndNewlines)
            guard !txt.isEmpty else { return nil }
            let role = item.s("role")
            let spk = item.s("speaker").isEmpty ? (role == "me" ? "我" : (role == "other" ? otherName : "")) : item.s("speaker")
            return CallDialogueTurn(id: idx, role: role, speaker: spk, text: txt)
        }
    }
    let transcript = r.s("transcript")
    guard !transcript.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else { return [] }
    let meLet = r.s("me_speaker").uppercased() == "B" ? "B" : "A"
    var turns: [CallDialogueTurn] = []
    for rawLine in transcript.components(separatedBy: .newlines) {
        let ln = rawLine.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !ln.isEmpty else { continue }
        let stripped = ln.replacingOccurrences(of: #"^\[\d{1,2}:\d{2}(?::\d{2})?\]\s*"#, with: "", options: .regularExpression)
        var role = "unknown"
        var body = stripped
        if let sepRange = stripped.range(of: #"[：:]"#, options: .regularExpression) {
            let lbl = String(stripped[..<sepRange.lowerBound]).trimmingCharacters(in: .whitespaces)
            let rest = String(stripped[sepRange.upperBound...]).trimmingCharacters(in: .whitespaces)
            let low = lbl.lowercased()
            if lbl.count <= 24 {
                if ["我", "本机", "机主", "me", "self", "local", "mic"].contains(low) || ["我", "本机", "机主"].contains(lbl) {
                    role = "me"; body = rest
                } else if ["对方", "来电者", "other", "remote", "peer", "speaker"].contains(low) || lbl == otherName {
                    role = "other"; body = rest
                } else if low == "说话人a" || low == "说话人 a" || low == "a" || low == "speaker a" {
                    role = (meLet == "A") ? "me" : "other"; body = rest
                } else if low == "说话人b" || low == "说话人 b" || low == "b" || low == "speaker b" {
                    role = (meLet == "B") ? "me" : "other"; body = rest
                }
            }
        }
        guard !body.isEmpty else { continue }
        let spk = role == "me" ? "我" : (role == "other" ? otherName : "")
        if let last = turns.last, last.role == role {
            turns[turns.count - 1] = CallDialogueTurn(id: last.id, role: role, speaker: spk, text: last.text + "\n" + body)
        } else {
            turns.append(CallDialogueTurn(id: turns.count, role: role, speaker: spk, text: body))
        }
    }
    return turns
}

private struct CallBubbleRow: View {
    let turn: CallDialogueTurn
    private let meBlue = Color(red: 0.14, green: 0.49, blue: 0.96)
    private let otherOrange = Color(red: 0.91, green: 0.46, blue: 0.12)

    var body: some View {
        if turn.role == "me" {
            HStack(alignment: .top, spacing: 8) {
                Spacer(minLength: 36)
                VStack(alignment: .trailing, spacing: 3) {
                    Text(turn.speaker.isEmpty ? "我" : turn.speaker)
                        .font(.caption2.weight(.semibold))
                        .foregroundColor(meBlue)
                    Text(turn.text)
                        .font(.subheadline)
                        .foregroundColor(.white)
                        .padding(.horizontal, 12).padding(.vertical, 8)
                        .background(meBlue)
                        .clipShape(RoundedRectangle(cornerRadius: 15, style: .continuous))
                        .textSelection(.enabled)
                }
            }
        } else if turn.role == "other" {
            HStack(alignment: .top, spacing: 8) {
                VStack(alignment: .leading, spacing: 3) {
                    Text(turn.speaker.isEmpty ? "对方" : turn.speaker)
                        .font(.caption2.weight(.semibold))
                        .foregroundColor(otherOrange)
                    Text(turn.text)
                        .font(.subheadline)
                        .foregroundColor(.white)
                        .padding(.horizontal, 12).padding(.vertical, 8)
                        .background(otherOrange)
                        .clipShape(RoundedRectangle(cornerRadius: 15, style: .continuous))
                        .textSelection(.enabled)
                }
                Spacer(minLength: 36)
            }
        } else {
            Text(turn.text)
                .font(.subheadline)
                .padding(.horizontal, 12).padding(.vertical, 8)
                .frame(maxWidth: .infinity, alignment: .leading)
                .background(Color.secondary.opacity(0.12))
                .clipShape(RoundedRectangle(cornerRadius: 12, style: .continuous))
                .textSelection(.enabled)
        }
    }
}

private struct CallTodoItem: Identifiable {
    let text: String
    let dueAt: Date
    let dueSource: String   // "extracted" | "fallback"
    let dueLabel: String
    var id: String { text }
}

private func callRecFallbackDue(now: Date = Date()) -> (Date, String) {
    let cal = Calendar.current
    let comps = cal.dateComponents([.hour, .minute], from: now)
    let mins = (comps.hour ?? 9) * 60 + (comps.minute ?? 0)
    if mins >= 7 * 60 && mins < 20 * 60 + 30 {
        var dt = now.addingTimeInterval(3600)
        let m = cal.component(.minute, from: dt)
        let rem = m % 5
        if rem != 0 { dt = dt.addingTimeInterval(Double((5 - rem) * 60)) }
        let c = cal.dateComponents([.year, .month, .day, .hour, .minute], from: dt)
        let clean = cal.date(from: c) ?? dt
        let f = DateFormatter(); f.dateFormat = "HH:mm"
        return (clean, "1小时后 (\(f.string(from: clean)))")
    }
    if mins < 7 * 60 {
        let dt = cal.date(bySettingHour: 9, minute: 0, second: 0, of: now) ?? now.addingTimeInterval(3600)
        return (dt, "今早 09:00")
    }
    let tom = cal.date(byAdding: .day, value: 1, to: now) ?? now.addingTimeInterval(43200)
    let dt = cal.date(bySettingHour: 9, minute: 0, second: 0, of: tom) ?? tom
    return (dt, "明早 09:00")
}

private func formatReminderWhen(_ d: Date) -> String {
    let cal = Calendar.current
    let f = DateFormatter(); f.locale = Locale(identifier: "zh_CN")
    f.dateFormat = "HH:mm"
    let hm = f.string(from: d)
    if cal.isDateInToday(d) { return "今天 \(hm)" }
    if cal.isDateInTomorrow(d) { return "明天 \(hm)" }
    f.dateFormat = "M月d日 HH:mm"
    return f.string(from: d)
}

struct CallRecordDetail: View {
    @EnvironmentObject var api: API
    @Environment(\.dismiss) private var dismiss
    @StateObject private var player = CallAudioPlayer()
    let id: String
    @State private var r: JSON = [:]
    @State private var err = ""
    @State private var busy = false
    @State private var swapping = false
    @State private var addingReminder = false
    @State private var reminderMsg = ""
    @State private var addedLocal: Set<String> = []
    @State private var customDue: [String: Date] = [:]
    @State private var editingDueFor: String? = nil
    @State private var confirmDeleteDrive = false
    @State private var confirmDeleteAll = false

    private var otherDisplayName: String {
        let cp = r.s("counterpart").trimmingCharacters(in: .whitespacesAndNewlines)
        return cp.isEmpty ? "对方" : cp
    }

    private var todoItems: [CallTodoItem] {
        let now = Date()
        let rawItems = r.a("todo_items")
        if !rawItems.isEmpty {
            return rawItems.compactMap { it -> CallTodoItem? in
                let txt = it.s("text").trimmingCharacters(in: .whitespacesAndNewlines)
                guard !txt.isEmpty else { return nil }
                let ts = it.d("due_at")
                let src = it.s("due_source")
                let lbl = it.s("due_label")
                if ts > now.timeIntervalSince1970 - 300 {
                    let d = Date(timeIntervalSince1970: ts)
                    return CallTodoItem(text: txt, dueAt: d, dueSource: src.isEmpty ? "extracted" : src,
                                        dueLabel: lbl.isEmpty ? formatReminderWhen(d) : lbl)
                }
                let fb = callRecFallbackDue(now: now)
                return CallTodoItem(text: txt, dueAt: fb.0, dueSource: "fallback", dueLabel: fb.1)
            }
        }
        let plain = (r["todos"] as? [String]) ?? []
        let fb = callRecFallbackDue(now: now)
        return plain.compactMap { raw in
            let txt = raw.trimmingCharacters(in: .whitespacesAndNewlines)
            return txt.isEmpty ? nil : CallTodoItem(text: txt, dueAt: fb.0, dueSource: "fallback", dueLabel: fb.1)
        }
    }

    private var addedSet: Set<String> {
        let srv = (r["reminders_added"] as? [String]) ?? []
        return addedLocal.union(srv)
    }

    private func effectiveDue(for item: CallTodoItem) -> Date {
        if let custom = customDue[item.text] { return custom }
        if item.dueAt.timeIntervalSinceNow > -300 { return item.dueAt }
        return callRecFallbackDue().0
    }

    var body: some View {
        let items = todoItems
        let added = addedSet
        let unadded = items.filter { !added.contains($0.text) }
        let turns = callDialogueTurns(from: r)

        List {
            if !err.isEmpty { Text(err).foregroundColor(.orange) }
            Section {
                CallRecordRow(it: r)
                if !r.s("drive_id").isEmpty {
                    InlineDriveAudioBar(player: player, fileId: r.s("drive_id"))
                }
                if !r.s("drive_link").isEmpty, let u = URL(string: r.s("drive_link")) {
                    Link(destination: u) { Label("在 Google 云盘打开录音（\(r.s("drive_folder"))）", systemImage: "externaldrive") }
                }
                if r.b("local_deleted") { Text("手机上的录音已在核对后删除").font(.caption).foregroundColor(.secondary) }
            }

            if !items.isEmpty {
                Section(header: HStack {
                    Text("对方交代给你的事（\(items.count)）").textCase(nil)
                    Spacer()
                    if !unadded.isEmpty {
                        Button {
                            Task { await addRemindersToIOS(unadded) }
                        } label: {
                            Label("全部加入", systemImage: "checklist.checked")
                                .font(.caption.weight(.semibold))
                        }
                        .disabled(addingReminder)
                    }
                }, footer: Text("通话中提到时间会智能提取，未提到则默认 1 小时后（晚间默认明早 9:00）；点时间标签可调整。仅在你点「加入提醒事项」或「全部加入」后才会写入 iOS 提醒事项。")) {
                    ForEach(items) { item in
                        let isAdded = added.contains(item.text)
                        let hasCustom = customDue[item.text] != nil
                        let due = effectiveDue(for: item)
                        let tagPrefix = hasCustom ? "已调时间" : (item.dueSource == "extracted" ? "智能提醒" : "默认提醒")
                        let tagText = hasCustom ? formatReminderWhen(due) : item.dueLabel
                        VStack(alignment: .leading, spacing: 6) {
                            HStack(alignment: .top, spacing: 10) {
                                Image(systemName: isAdded ? "checkmark.circle.fill" : "circle")
                                    .foregroundColor(isAdded ? .green : .orange)
                                    .padding(.top, 2)
                                VStack(alignment: .leading, spacing: 5) {
                                    Text(item.text)
                                        .font(.subheadline)
                                        .frame(maxWidth: .infinity, alignment: .leading)
                                        .textSelection(.enabled)
                                    if !isAdded {
                                        Button {
                                            withAnimation(.easeInOut(duration: 0.18)) {
                                                editingDueFor = (editingDueFor == item.text) ? nil : item.text
                                            }
                                        } label: {
                                            HStack(spacing: 4) {
                                                Image(systemName: "bell.badge")
                                                Text("\(tagPrefix)：\(tagText)")
                                                Image(systemName: editingDueFor == item.text ? "chevron.up" : "chevron.down")
                                                    .font(.system(size: 9, weight: .bold))
                                            }
                                            .font(.caption2.weight(.medium))
                                            .foregroundColor(item.dueSource == "extracted" || hasCustom ? amber : .secondary)
                                            .padding(.horizontal, 8).padding(.vertical, 3)
                                            .background((item.dueSource == "extracted" || hasCustom ? amber : Color.secondary).opacity(0.13))
                                            .clipShape(Capsule())
                                        }
                                        .buttonStyle(.plain)
                                    }
                                }
                                if isAdded {
                                    Text("已加入")
                                        .font(.caption2.weight(.semibold))
                                        .foregroundColor(.green)
                                        .padding(.horizontal, 8).padding(.vertical, 4)
                                        .background(Color.green.opacity(0.12))
                                        .cornerRadius(6)
                                } else {
                                    Button("加入提醒事项") {
                                        Task { await addRemindersToIOS([item]) }
                                    }
                                    .font(.caption.weight(.semibold))
                                    .buttonStyle(.borderedProminent)
                                    .tint(.orange)
                                    .disabled(addingReminder)
                                }
                            }
                            if editingDueFor == item.text && !isAdded {
                                VStack(alignment: .leading, spacing: 6) {
                                    HStack(spacing: 6) {
                                        Button("1小时后") {
                                            customDue[item.text] = Date().addingTimeInterval(3600)
                                        }
                                        Button("2小时后") {
                                            customDue[item.text] = Date().addingTimeInterval(7200)
                                        }
                                        Button("明早9:00") {
                                            let cal = Calendar.current
                                            let tom = cal.date(byAdding: .day, value: 1, to: Date()) ?? Date()
                                            customDue[item.text] = cal.date(bySettingHour: 9, minute: 0, second: 0, of: tom) ?? tom
                                        }
                                        Spacer()
                                    }
                                    .font(.caption2.weight(.medium))
                                    .buttonStyle(.bordered)
                                    .tint(amber)
                                    DatePicker("提醒时间", selection: Binding(
                                        get: { effectiveDue(for: item) },
                                        set: { customDue[item.text] = $0 }
                                    ), displayedComponents: [.date, .hourAndMinute])
                                    .datePickerStyle(.compact)
                                    .font(.caption)
                                }
                                .padding(.leading, 26)
                                .padding(.top, 2)
                            }
                        }
                        .padding(.vertical, 2)
                    }
                    if !reminderMsg.isEmpty {
                        Text(reminderMsg)
                            .font(.caption)
                            .foregroundColor(reminderMsg.hasPrefix("已") ? .green : .orange)
                    }
                }
            }

            Section(header: HStack {
                Text("通话内容").textCase(nil)
                Spacer()
                if !turns.isEmpty {
                    Button {
                        Task { await swapSpeakers() }
                    } label: {
                        HStack(spacing: 4) {
                            if swapping { ProgressView().controlSize(.mini) }
                            Image(systemName: "arrow.left.arrow.right")
                            Text("交换归属")
                        }
                        .font(.caption.weight(.semibold))
                    }
                    .disabled(swapping)
                }
            }) {
                if turns.isEmpty {
                    Text("（还没有转写）").foregroundColor(.secondary)
                } else {
                    HStack(spacing: 12) {
                        HStack(spacing: 4) {
                            Circle().fill(Color(red: 0.91, green: 0.46, blue: 0.12)).frame(width: 8, height: 8)
                            Text(otherDisplayName).font(.caption).foregroundColor(.secondary)
                        }
                        HStack(spacing: 4) {
                            Circle().fill(Color(red: 0.14, green: 0.49, blue: 0.96)).frame(width: 8, height: 8)
                            Text("我").font(.caption).foregroundColor(.secondary)
                        }
                        Spacer()
                        Text("说反了可点右上角交换").font(.caption2).foregroundColor(.secondary)
                    }
                    .listRowSeparator(.hidden)
                    VStack(spacing: 10) {
                        ForEach(turns) { turn in
                            CallBubbleRow(turn: turn)
                        }
                    }
                    .padding(.vertical, 4)
                    .listRowSeparator(.hidden)
                }
            }

            Section(header: Text("管理").textCase(nil)) {
                if !r.s("drive_id").isEmpty {
                    Button("仅删除 Google 云盘录音", role: .destructive) { confirmDeleteDrive = true }
                        .disabled(busy)
                    Button("删除记录和云盘录音", role: .destructive) { confirmDeleteAll = true }
                        .disabled(busy)
                } else {
                    Button("删除这条通话记录", role: .destructive) { confirmDeleteAll = true }
                        .disabled(busy)
                }
            }
        }
        .navigationTitle(r.s("counterpart").isEmpty ? "通话详情" : r.s("counterpart")).navigationBarTitleDisplayMode(.inline)
        .task {
            do { r = try await api.obj("GET", "/api/callrec/items/\(id)") } catch { err = error.localizedDescription }
        }
        .onDisappear { player.stop() }
        .alert("删除 Google 云盘录音", isPresented: $confirmDeleteDrive) {
            Button("取消", role: .cancel) {}
            Button("永久删除", role: .destructive) { Task { await deleteDriveOnly() } }
        } message: {
            Text("确定从 Google 云盘永久删除这个录音文件？（文字记录和摘要会保留）")
        }
        .alert("删除通话记录", isPresented: $confirmDeleteAll) {
            Button("取消", role: .cancel) {}
            Button("删除", role: .destructive) { Task { await deleteRecordAndDrive() } }
        } message: {
            Text(r.s("drive_id").isEmpty ? "确定删除这条通话记录？" : "确定同时删除这条通话记录以及 Google 云盘上的录音文件？")
        }
    }

    private func swapSpeakers() async {
        swapping = true
        defer { swapping = false }
        do {
            r = try await api.obj("POST", "/api/callrec/items/\(id)/swap_speakers", JSON())
            err = ""
        } catch {
            err = "交换归属失败：\(error.localizedDescription)"
        }
    }

    /// Explicitly triggered ONLY when the user taps「加入提醒事项」or「全部加入」.
    private func addRemindersToIOS(_ items: [CallTodoItem]) async {
        guard !items.isEmpty else { return }
        addingReminder = true
        reminderMsg = ""
        defer { addingReminder = false }
        let store = DeviceBridge.shared.events
        do {
            let granted: Bool
            if #available(iOS 17.0, *) {
                granted = try await store.requestFullAccessToReminders()
            } else {
                granted = try await store.requestAccess(to: .reminder)
            }
            guard granted else {
                reminderMsg = "没有提醒事项权限，请在 iPhone 设置 › 隐私与安全性 › 提醒事项 中允许 AIW"
                return
            }
            let cal = store.defaultCalendarForNewReminders()
            let whenText = CallRecordRow.when(r.d("recorded_at"))
            let noteText = "来自通话记录（\(otherDisplayName)\(whenText.isEmpty ? "" : "，\(whenText)")）"
            let calGreg = Calendar.current
            var okItems: [String] = []
            var firstWhen = ""
            for item in items {
                let due = effectiveDue(for: item)
                let rem = EKReminder(eventStore: store)
                rem.title = item.text
                rem.notes = noteText
                rem.calendar = cal
                rem.dueDateComponents = calGreg.dateComponents([.year, .month, .day, .hour, .minute], from: due)
                rem.addAlarm(EKAlarm(absoluteDate: due))
                try store.save(rem, commit: true)
                okItems.append(item.text)
                if firstWhen.isEmpty { firstWhen = formatReminderWhen(due) }
            }
            addedLocal.formUnion(okItems)
            editingDueFor = nil
            if let updated = try? await api.obj("POST", "/api/callrec/items/\(id)/reminders_added", ["items": okItems]) {
                r = updated
            }
            reminderMsg = okItems.count == 1
                ? "已加入 iOS 提醒事项（\(firstWhen) 提醒）"
                : "已将 \(okItems.count) 项全部加入 iOS 提醒事项（已设提醒时间）"
        } catch {
            reminderMsg = "加入提醒事项失败：\(error.localizedDescription)"
        }
    }

    private func deleteDriveOnly() async {
        let fid = r.s("drive_id")
        guard !fid.isEmpty else { return }
        busy = true; defer { busy = false }
        player.stop()
        do {
            _ = try await api.obj("DELETE", "/api/callrec/drive/files/\(fid)", nil, timeout: 60)
            r = try await api.obj("GET", "/api/callrec/items/\(id)")
        } catch { err = "删除云盘录音失败：\(error.localizedDescription)" }
    }

    private func deleteRecordAndDrive() async {
        busy = true; defer { busy = false }
        player.stop()
        do {
            let suffix = r.s("drive_id").isEmpty ? "" : "?delete_drive=1"
            _ = try await api.obj("DELETE", "/api/callrec/items/\(id)\(suffix)", nil, timeout: 60)
            dismiss()
        } catch { err = "删除失败：\(error.localizedDescription)" }
    }
}
