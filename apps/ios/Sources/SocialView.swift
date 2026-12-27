import SwiftUI
import AVKit

private struct SocialRow: Identifiable {
    let obj: JSON
    var id: String { obj.s("id") }
    init(_ obj: JSON) { self.obj = obj }
}

private let socialStates = [
    "pending": "待审核", "scheduled": "已排期", "working": "执行中", "reviewing": "待平台核实",
    "published": "已核实", "stored": "远端草稿", "failed": "未成功", "uncertain": "结果未知",
    "manual": "需人工", "cancelled": "已取消"
]

private let socialPlatforms = ["wechat": "微信公众号", "douyin": "抖音", "xhs": "小红书"]

struct SocialView: View {
    @EnvironmentObject var api: API
    private let initialAccount: String
    private let initialTab: String
    init(account: String = "", initialTab: String = "") {
        initialAccount = account
        self.initialTab = initialTab
        let startPage: Int
        switch initialTab.lowercased() {
        case "inbox", "comments": startPage = 1
        case "compose", "create": startPage = 2
        case "report", "insights": startPage = 3
        default: startPage = 0
        }
        _page = State(initialValue: startPage)
    }
    @State private var data: JSON = [:]
    @State private var xhsData: JSON = [:]
    @State private var xhsEdits: [String: String] = [:]
    @State private var pulseDot = false
    @State private var page = 0
    @State private var busy = false
    @State private var error = ""
    @State private var selection = Set<String>()
    @State private var editor: SocialRow?
    @State private var replies: [String: String] = [:]
    @State private var confirm = ""
    @State private var topic = ""
    @State private var source = ""

    private var accounts: [SocialRow] { data.a("accounts").map(SocialRow.init) }
    private var aid: String { data.s("account") }
    private var current: JSON { accounts.first { $0.id == aid }?.obj ?? [:] }
    private var jobs: [SocialRow] { data.a("jobs").map(SocialRow.init) }
    private var comments: [SocialRow] { data.a("comments").filter { $0.s("status") == "open" }.map(SocialRow.init) }
    private var xhsPending: [SocialRow] {
        current.s("platform") == "xhs" ? xhsData.a("pending").map(SocialRow.init) : []
    }
    private var totalInboxCount: Int { comments.count + xhsPending.count }
    private var report: JSON { data.o("report") }

    var body: some View {
        Form {
            if accounts.isEmpty {
                Text(busy ? "正在读取账号…" : "请先在网页版的自媒体运营中心添加账号和运营策略。")
            } else {
                header
                Picker("运营", selection: $page) {
                    Text("审核").tag(0)
                    Text("评论 \(totalInboxCount)").tag(1)
                    Text("创作").tag(2)
                    Text("复盘").tag(3)
                }.pickerStyle(.segmented)
                switch page {
                case 0: queue
                case 1: inbox
                case 2: compose
                default: insights
                }
            }
        }
        .disabled(busy)
        .navigationTitle("自媒体运营中心")
        .navigationBarTitleDisplayMode(.inline)
        .tint(amber)
        .refreshable { if !busy { await load(aid) } }
        .toolbar {
            if busy { ProgressView() }
            else { Button { Task { await load(aid) } } label: { Image(systemName: "arrow.clockwise") } }
        }
        .task { await load(aid.isEmpty ? initialAccount : aid) }
        .sheet(item: $editor) { row in
            SocialEditor(row.obj) { await load(aid) }.environmentObject(api)
        }
        .confirmationDialog("确认执行运营操作？", isPresented: Binding(
            get: { !confirm.isEmpty }, set: { if !$0 { confirm = "" } }
        ), titleVisibility: .visible) {
            if confirm == "pause" {
                Button(current.b("paused") ? "恢复运营" : "暂停并撤销未执行的排期授权") { pause() }
            } else {
                Button(confirm == "approve" ? "按排期执行所选任务" : "取消所选任务") { decide(confirm) }
            }
            Button("返回", role: .cancel) {}
        }
        .alert("运营中心", isPresented: Binding(get: { !error.isEmpty }, set: { if !$0 { error = "" } })) {
            Button("知道了") {}
        } message: { Text(error) }
    }

    private var header: some View {
        Section {
            Picker("当前账号", selection: Binding(get: { aid }, set: { id in
                Task { await load(id) }
            })) {
                ForEach(accounts) { row in
                    let platform = row.obj.s("platform")
                    Text(row.obj.s("name") + " · " + (socialPlatforms[platform] ?? platform)).tag(row.id)
                }
            }
            HStack {
                metric("近 7 天", report.s("week") + "/" + report.s("target"))
                metric("待审核", String(jobs.filter { $0.obj.s("status") == "pending" }.count))
                metric("已排期", String(jobs.filter { $0.obj.s("status") == "scheduled" }.count))
                metric("待审评论", String(totalInboxCount))
            }
            if current.s("platform") == "xhs" {
                let act = xhsData.o("active_task")
                let cts = xhsData.o("counts")
                let caps = xhsData.o("caps")
                HStack(spacing: 8) {
                    if !act.s("id").isEmpty {
                        Circle()
                            .fill(Color.orange)
                            .frame(width: 9, height: 9)
                            .scaleEffect(pulseDot ? 1.25 : 0.8)
                            .opacity(pulseDot ? 1.0 : 0.45)
                            .animation(.easeInOut(duration: 0.9).repeatForever(autoreverses: true), value: pulseDot)
                            .onAppear { pulseDot = true }
                        let step = Int(act.d("step"))
                        Text("养号运行中" + (step > 0 ? " · 第 \(step) 步" : ""))
                            .font(.caption.weight(.semibold))
                            .foregroundStyle(.orange)
                    } else {
                        Text("互动养号")
                            .font(.caption.weight(.semibold))
                            .foregroundStyle(.secondary)
                    }
                    Spacer()
                    Text("赞 \(Int(cts.d("like")))/\(Int(caps.d("like"))) · 评 \(Int(cts.d("comment")))/\(Int(caps.d("comment")))")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }
            }
            Text(report.s("summary")).font(.footnote).foregroundStyle(.secondary)
            if current.b("guard_paused") { Text("\(socialPlatforms[current.s("platform")] ?? "平台")风控暂停中：" + current.s("guard_reason")).foregroundStyle(.orange) }
            if !data.b("scheduler") { Text("后台调度已关闭").foregroundStyle(.orange) }
            Button(current.b("paused") ? "恢复运营" : "暂停此账号") { confirm = "pause" }
        }
    }

    private func metric(_ label: String, _ value: String) -> some View {
        VStack {
            Text(value).font(.headline).lineLimit(1).minimumScaleFactor(0.7)
            Text(label).font(.caption2).foregroundColor(.secondary)
        }.frame(maxWidth: .infinity)
    }

    @ViewBuilder private var queue: some View {
        if jobs.isEmpty { Text("还没有内容，去创作一个选题吧。") }
        if !selection.isEmpty {
            Section {
                HStack {
                    Button("通过所选 \(selection.count)") { confirm = "approve" }
                        .buttonStyle(.borderedProminent).tint(amber)
                        .disabled(jobs.contains { selection.contains($0.id) && $0.obj.s("status") == "scheduled" })
                    Button("取消所选任务", role: .destructive) { confirm = "cancel" }
                        .buttonStyle(.bordered)
                }.font(.footnote)
            }
        }
        ForEach(jobs) { row in
            let j = row.obj
            let status = j.s("status")
            Section {
                HStack {
                    if ["pending", "failed", "manual", "scheduled"].contains(status) {
                        Button {
                            if selection.contains(row.id) { selection.remove(row.id) } else { selection.insert(row.id) }
                        } label: {
                            Image(systemName: selection.contains(row.id) ? "checkmark.circle.fill" : "circle")
                                .foregroundColor(amber).frame(minWidth: 32, minHeight: 36)
                        }.buttonStyle(.plain).accessibilityLabel(selection.contains(row.id) ? "取消选择" : "选择任务")
                    }
                    Text(socialStates[status] ?? status).font(.caption.bold()).foregroundColor(amber)
                    Spacer()
                    Text(Date(timeIntervalSince1970: j.d("due")).formatted()).font(.caption)
                }
                if j.s("kind") == "reply" {
                    let original = data.a("comments").first { $0.s("id") == j.o("origin").s("local") }
                    Text("回复 · " + (original?.s("text") ?? j.o("origin").s("comment"))).font(.headline)
                } else {
                    Text((j.s("kind") == "draft" ? "存入草稿箱 · " : "发布 · ") + j.s("title")).font(.headline)
                }
                Text(j.s("text")).textSelection(.enabled)
                if !j.s("script").isEmpty { DisclosureGroup("分镜") { Text(j.s("script")) } }
                ForEach(j["assets"] as? [String] ?? [], id: \.self) { key in
                    if let url = api.url("/api/social/assets/" + key, query: [URLQueryItem(name: "token", value: api.token)]) {
                        if key.hasSuffix(".mp4") { SocialClip(url: url) }
                        else { SocialPhoto(url: url) }
                    }
                }
                if !j.s("note").isEmpty { Text(j.s("note")).foregroundStyle(.orange) }
                if ["pending", "failed", "manual", "scheduled"].contains(status) {
                    Button("改稿或调整时间") { editor = row }.buttonStyle(.bordered).font(.footnote)
                }
                if status == "reviewing" && (current.s("platform") != "douyin" || current.b("browser_mode") || current.s("scopes").contains("ma.video.bind")) {
                    Button("回查发布结果") { post("/jobs/" + row.id + "/check") }
                }
                if ["reviewing", "manual", "uncertain"].contains(status) {
                    Text("需人工核实时，请在网页查看回执并登记结果。").font(.caption)
                }
            }
        }
    }

    @ViewBuilder private var inbox: some View {
        if !xhsPending.isEmpty {
            Section {
                HStack {
                    Text("小红书养号待审核（\(xhsPending.count) 条）").font(.subheadline.weight(.semibold))
                    Spacer()
                    Button("全部通过") { decideXhsBatch("approve") }
                        .buttonStyle(.borderedProminent).tint(amber).font(.footnote)
                }
            }
            ForEach(xhsPending) { row in
                let d = row.obj
                let kindName = d.s("kind") == "reply" ? "回复评论" : "评论别人"
                Section(kindName + (d.s("target_title").isEmpty ? "" : " · " + d.s("target_title"))) {
                    if !d.s("target_excerpt").isEmpty {
                        Text(d.s("target_excerpt")).font(.caption).foregroundStyle(.secondary)
                    }
                    TextField("评论内容", text: Binding(
                        get: { xhsEdits[row.id] ?? d.s("text") },
                        set: { xhsEdits[row.id] = $0 }
                    ), axis: .vertical).lineLimit(2...6).textFieldStyle(.roundedBorder)
                    HStack {
                        Button("通过发出") { decideXhsOne(row.id, action: "approve") }
                            .buttonStyle(.borderedProminent).tint(amber)
                        Button("跳过", role: .destructive) { decideXhsOne(row.id, action: "skip") }
                            .buttonStyle(.bordered)
                    }.font(.footnote)
                }
            }
        }
        if comments.isEmpty && xhsPending.isEmpty { Text("暂无待处理评论") }
        ForEach(comments) { row in
            let c = row.obj
            Section(c.s("category") + " · " + c.s("author")) {
                Text(c.s("text"))
                Text(c.s("post")).font(.caption).foregroundStyle(.secondary)
                TextField("拟回复", text: Binding(get: { replies[row.id] ?? c.s("suggestion") },
                                               set: { replies[row.id] = $0 }), axis: .vertical)
                    .lineLimit(2...6).textFieldStyle(.roundedBorder)
                HStack {
                    Button("提交审核") {
                        post("/comments/" + row.id + "/reply", ["text": replies[row.id] ?? c.s("suggestion")])
                    }.buttonStyle(.borderedProminent).tint(amber)
                    Button("AI 拟回复") { suggest(row.id) }.buttonStyle(.bordered)
                    Button("忽略") { post("/comments/" + row.id + "/dismiss") }.buttonStyle(.bordered)
                }.font(.footnote)
            }
        }
    }

    private var compose: some View {
        Section("为当前账号生成待审稿") {
            TextField("选题，留空采用推荐", text: $topic)
            TextField("事实依据，留空采用知识库", text: $source, axis: .vertical)
            if current.b("render") {
                let sec = Int(current.d("video_seconds"))
                let photos = (current["persona_photos"] as? [String] ?? []).count
                let detail = current.s("platform") == "douyin"
                    ? "已启用付费生视频（\(sec > 0 ? sec : 30) 秒\(photos > 0 ? " · 真人出镜 \(photos) 张" : "")）"
                    : "已启用付费素材生成"
                Text(detail).font(.caption).foregroundStyle(.secondary)
            } else {
                Text("使用已设置的默认素材").font(.caption).foregroundStyle(.secondary)
            }
            Button("生成待审稿") { post("/generate", ["topic": topic, "source": source, "accounts": [aid]]) }
        }
    }

    private var insights: some View {
        Section("近七天发布作品的已录入数据") {
            ForEach(["views", "likes", "favorites", "comments"], id: \.self) { key in
                let title = ["views": "浏览", "likes": "点赞", "favorites": "收藏", "comments": "评论"][key] ?? key
                let value = report.o("metrics").s(key)
                LabeledContent(title, value: value.isEmpty ? "—" : value)
            }
            ForEach(report.a("ranking").map { $0.s("topic") }, id: \.self) { item in
                Button("创作 · " + item) { topic = item; page = 2 }
            }
            ForEach(data.a("runs").map(SocialRow.init)) { row in
                Text(row.obj.s("day") + " · " + row.obj.s("result")).font(.footnote)
            }
        }
    }

    @MainActor private func load(_ id: String) async {
        busy = true
        defer { busy = false }
        do {
            let queryId = (id.count == 32 && id.allSatisfy({ $0.isHexDigit })) ? id : ""
            var result = try await api.obj("GET", "/api/social?account=" + queryId)
            if queryId.isEmpty && ["xhs", "douyin", "wechat"].contains(id.lowercased()) {
                if let match = result.a("accounts").first(where: { $0.s("platform") == id.lowercased() }) {
                    let mid = match.s("id")
                    if !mid.isEmpty && mid != result.s("account") {
                        result = try await api.obj("GET", "/api/social?account=" + mid)
                    }
                }
            }
            if result.s("account") != aid { replies.removeAll(); source = ""; topic = "" }
            selection.removeAll()
            data = result
            let curPlat = result.a("accounts").first(where: { $0.s("id") == result.s("account") })?.s("platform") ?? ""
            if curPlat == "xhs" {
                xhsData = (try? await api.obj("GET", "/api/xhs")) ?? [:]
            }
        } catch { self.error = error.localizedDescription }
    }

    private func decideXhsOne(_ id: String, action: String) {
        Task { @MainActor in
            busy = true
            defer { busy = false }
            do {
                var body: JSON = ["action": action]
                if let txt = xhsEdits[id] { body["text"] = txt }
                _ = try await api.obj("POST", "/api/xhs/drafts/" + id, body)
                xhsEdits[id] = nil
                await load(aid)
            } catch { self.error = error.localizedDescription }
        }
    }

    private func decideXhsBatch(_ action: String) {
        let ids = xhsPending.map(\.id)
        guard !ids.isEmpty else { return }
        Task { @MainActor in
            busy = true
            defer { busy = false }
            do {
                for id in ids {
                    if let txt = xhsEdits[id] {
                        _ = try? await api.obj("POST", "/api/xhs/drafts/" + id, ["action": "edit", "text": txt])
                    }
                }
                _ = try await api.obj("POST", "/api/xhs/drafts/batch", ["ids": ids, "action": action])
                xhsEdits.removeAll()
                await load(aid)
            } catch { self.error = error.localizedDescription }
        }
    }

    private func decide(_ action: String) {
        let items: [JSON] = jobs.filter { selection.contains($0.id) }.map {
            ["id": $0.id, "revision": Int($0.obj.d("revision"))]
        }
        post("/batch", ["action": action, "items": items])
    }

    private func pause() {
        var body = current
        for key in ["id", "version", "bound", "authorized", "scopes", "expires", "browser_mode", "guard_paused", "guard_reason"] { body.removeValue(forKey: key) }
        body["paused"] = !current.b("paused")
        post("/accounts/" + aid + "?version=" + current.s("version"), body, method: "PUT")
    }

    private func suggest(_ id: String) {
        Task { @MainActor in
            busy = true
            defer { busy = false }
            do {
                let r = try await api.obj("POST", "/api/social/comments/" + id + "/suggest", timeout: 80)
                replies[id] = r.s("suggestion")
            } catch { self.error = error.localizedDescription }
        }
    }

    private func post(_ path: String, _ body: JSON? = nil, method: String = "POST") {
        Task { @MainActor in
            busy = true
            defer { busy = false }
            do {
                let r = try await api.obj(method, "/api/social" + path, body, timeout: 1200)
                if let failure = r.a("results").first?["error"] as? String { error = failure; return }
                if path == "/generate" { page = 0; topic = ""; source = "" }
                await load(aid)
            } catch { self.error = error.localizedDescription }
        }
    }
}

private struct FullScreenPlayerView: UIViewControllerRepresentable {
    let url: URL
    func makeUIViewController(context: Context) -> AVPlayerViewController {
        let vc = AVPlayerViewController()
        let player = AVPlayer(url: url)
        vc.player = player
        vc.videoGravity = .resizeAspect
        vc.showsPlaybackControls = true
        vc.allowsPictureInPicturePlayback = false
        vc.view.backgroundColor = .black
        player.play()
        return vc
    }
    func updateUIViewController(_ uiViewController: AVPlayerViewController, context: Context) {}
    static func dismantleUIViewController(_ uiViewController: AVPlayerViewController, coordinator: ()) {
        uiViewController.player?.pause()
        uiViewController.player = nil
    }
}

private struct SocialClip: View {
    let url: URL
    @State private var player: AVPlayer
    @State private var fullScreen = false

    init(url: URL) {
        self.url = url
        _player = State(initialValue: AVPlayer(url: url))
    }

    var body: some View {
        ZStack(alignment: .topTrailing) {
            VideoPlayer(player: player)
                .aspectRatio(9 / 16, contentMode: .fit)
                .frame(maxWidth: .infinity, maxHeight: 360)
                .background(Color.black)
                .clipShape(RoundedRectangle(cornerRadius: 12))
                .onDisappear { player.pause() }

            Button {
                player.pause()
                fullScreen = true
            } label: {
                Label("竖屏全屏", systemImage: "arrow.up.left.and.arrow.down.right")
                    .font(.caption.bold())
                    .padding(.horizontal, 10)
                    .padding(.vertical, 6)
                    .background(.ultraThinMaterial, in: Capsule())
                    .foregroundColor(.white)
            }
            .buttonStyle(.plain)
            .padding(10)
        }
        .fullScreenCover(isPresented: $fullScreen) {
            ZStack(alignment: .topTrailing) {
                Color.black.ignoresSafeArea()
                FullScreenPlayerView(url: url)
                    .ignoresSafeArea()
                Button { fullScreen = false } label: {
                    Image(systemName: "xmark.circle.fill")
                        .font(.system(size: 30))
                        .foregroundStyle(.white.opacity(0.9), .black.opacity(0.55))
                        .padding(16)
                }
                .accessibilityLabel("关闭全屏预览")
            }
            .statusBarHidden(true)
        }
    }
}

private struct SocialPhoto: View {
    let url: URL
    @State private var fullScreen = false
    var body: some View {
        AsyncImage(url: url) { img in
            img.resizable().scaledToFit()
                .clipShape(RoundedRectangle(cornerRadius: 10))
                .onTapGesture { fullScreen = true }
        } placeholder: { Text("正在加载预览") }
        .fullScreenCover(isPresented: $fullScreen) {
            ZStack(alignment: .topTrailing) {
                Color.black.ignoresSafeArea()
                AsyncImage(url: url) { $0.resizable().scaledToFit() } placeholder: { ProgressView().tint(.white) }
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
                Button { fullScreen = false } label: {
                    Image(systemName: "xmark.circle.fill")
                        .font(.system(size: 30))
                        .foregroundStyle(.white.opacity(0.9), .black.opacity(0.55))
                        .padding(16)
                }
            }
            .onTapGesture { fullScreen = false }
        }
    }
}

private struct SocialEditor: View {
    @EnvironmentObject var api: API
    @Environment(\.dismiss) private var dismiss
    let job: JSON
    let reload: () async -> Void
    @State private var title: String
    @State private var text: String
    @State private var date: Date
    @State private var error = ""
    @State private var saving = false

    init(_ job: JSON, reload: @escaping () async -> Void) {
        self.job = job
        self.reload = reload
        _title = State(initialValue: job.s("title"))
        _text = State(initialValue: job.s("text"))
        _date = State(initialValue: Date(timeIntervalSince1970: max(Date().timeIntervalSince1970, job.d("due"))))
    }

    var body: some View {
        NavigationStack {
            Form {
                if job.s("kind") != "reply" { TextField("标题", text: $title) }
                TextEditor(text: $text).frame(minHeight: 200)
                DatePicker("排期", selection: $date)
                if !error.isEmpty { Text(error).foregroundStyle(.orange) }
                Button("保存并重新送审") {
                    Task { @MainActor in
                        saving = true
                        defer { saving = false }
                        let body: JSON = ["title": title, "text": text, "due": date.timeIntervalSince1970,
                            "assets": job["assets"] as? [String] ?? [], "script": job.s("script"),
                            "topic": job.s("topic"), "source": job.s("source")]
                        do {
                            let path = "/api/social/jobs/" + job.s("id") + "?revision=" + job.s("revision")
                            _ = try await api.obj("PUT", path, body)
                            await reload()
                            dismiss()
                        } catch { self.error = error.localizedDescription }
                    }
                }.disabled(saving)
            }.navigationTitle("修改内容").navigationBarTitleDisplayMode(.inline).tint(amber)
        }
    }
}
