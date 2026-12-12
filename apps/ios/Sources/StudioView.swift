import SwiftUI
import WebKit
import Photos

// v4.0.34 视频工作台 in the app: the web studio (apps/web/studio.js) in a WKWebView, opened from 设置 and from a
// 复刻_*.json / .md file (its 复刻 slots and clips). The page signs in with ?token=, and in the app (?embed=ios) its
// 关闭 and 存到相册 come here through window.webkit.messageHandlers.studio: {close: true} | {save: <url>, name}.
// Picking a reference picture or a storyboard uses the page's own file input (the system photo picker).

func isRemakeFile(_ url: URL) -> Bool {
    url.lastPathComponent.hasPrefix("复刻_") && ["json", "md"].contains(url.pathExtension.lowercased())
}

/// The studio as a page (pushed from 设置, or inside StudioSheet).
struct StudioView: View {
    @EnvironmentObject var api: API
    @Environment(\.dismiss) private var dismiss
    var fromPath: String = ""
    @State private var note = ""

    var body: some View {
        Group {
            if let u = studioURL() {
                StudioWebView(url: u, onClose: { dismiss() }, onNote: { note = $0 })
                    .ignoresSafeArea(edges: .bottom)
            } else {
                Text("先在设置里连上 Aiw 服务器").foregroundColor(.secondary)
            }
        }
        .navigationTitle("视频工作台")
        .navigationBarTitleDisplayMode(.inline)
        .overlay(alignment: .bottom) {
            if !note.isEmpty {
                Text(note).font(.footnote.weight(.medium)).lineLimit(2)
                    .padding(.horizontal, 14).padding(.vertical, 9)
                    .background(.regularMaterial).clipShape(Capsule())
                    .padding(.bottom, 24)
                    .onTapGesture { note = "" }
            }
        }
    }

    func studioURL() -> URL? {
        guard !api.server.isEmpty, var c = URLComponents(string: api.server + "/") else { return nil }
        c.queryItems = [URLQueryItem(name: "token", value: api.token), URLQueryItem(name: "embed", value: "ios")]
        let enc = fromPath.addingPercentEncoding(withAllowedCharacters: .alphanumerics) ?? ""
        c.percentEncodedFragment = fromPath.isEmpty ? "studio" : "studio/from/" + enc
        return c.url
    }
}

/// The studio as a sheet (from a 复刻 file preview).
struct StudioSheet: View {
    var fromPath: String = ""
    @Environment(\.dismiss) private var dismiss
    var body: some View {
        NavigationView {
            StudioView(fromPath: fromPath)
                .toolbar { ToolbarItem(placement: .navigationBarLeading) { Button("关闭") { dismiss() } } }
        }
        .navigationViewStyle(.stack)
    }
}

struct StudioWebView: UIViewRepresentable {
    let url: URL
    let onClose: () -> Void
    let onNote: (String) -> Void

    func makeCoordinator() -> Coordinator { Coordinator(self) }

    func makeUIView(context: Context) -> WKWebView {
        let cfg = WKWebViewConfiguration()
        cfg.allowsInlineMediaPlayback = true
        cfg.userContentController.add(StudioWeakHandler(context.coordinator), name: "studio")
        let w = WKWebView(frame: .zero, configuration: cfg)
        w.isOpaque = false
        w.backgroundColor = .systemBackground
        // v4.0.37 the page scrolls itself (its own overlay); the web view never pans sideways or zooms
        w.scrollView.bounces = false
        w.scrollView.alwaysBounceHorizontal = false
        w.scrollView.showsHorizontalScrollIndicator = false
        w.scrollView.isDirectionalLockEnabled = true
        w.scrollView.pinchGestureRecognizer?.isEnabled = false
        w.scrollView.delegate = context.coordinator
        w.uiDelegate = context.coordinator   // v4.0.39 the page's confirm() / prompt() / alert() / window.open
        w.load(URLRequest(url: url))
        return w
    }

    func updateUIView(_ w: WKWebView, context: Context) { context.coordinator.parent = self }

    static func dismantleUIView(_ w: WKWebView, coordinator: Coordinator) {
        w.stopLoading()
        w.configuration.userContentController.removeScriptMessageHandler(forName: "studio")
    }

    final class Coordinator: NSObject, WKScriptMessageHandler, UIScrollViewDelegate, WKUIDelegate {
        var parent: StudioWebView
        init(_ p: StudioWebView) { parent = p }

        // keep the web view pinned: no sideways offset, no zoom (a focused field must not slide the page)
        func scrollViewDidScroll(_ sv: UIScrollView) {
            if sv.contentOffset.x != 0 { sv.contentOffset.x = 0 }
        }
        func viewForZooming(in sv: UIScrollView) -> UIView? { nil }

        func userContentController(_ c: WKUserContentController, didReceive m: WKScriptMessage) {
            guard let d = m.body as? [String: Any] else { return }
            if d["close"] != nil { parent.onClose(); return }
            if let s = d["save"] as? String, let u = URL(string: s) {
                save(u, name: (d["name"] as? String) ?? "clip.mp4")
            }
        }

        // v4.0.39 WKWebView drops confirm() / prompt() / alert() without a UI delegate: confirm() came back false
        // and prompt() null, so 生成视频 (its 继续生成？ check), + 角色/场景, 新建 and every 删除 did nothing on iOS.
        private func presenter(_ w: WKWebView) -> UIViewController? {
            var vc = w.window?.rootViewController
            while let p = vc?.presentedViewController, !p.isBeingDismissed { vc = p }
            return vc
        }
        private func show(_ a: UIAlertController, in w: WKWebView, otherwise fallback: () -> Void) {
            guard let vc = presenter(w) else { fallback(); return }
            vc.present(a, animated: true)
        }
        func webView(_ w: WKWebView, runJavaScriptAlertPanelWithMessage message: String,
                     initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping () -> Void) {
            let a = UIAlertController(title: nil, message: message, preferredStyle: .alert)
            a.addAction(UIAlertAction(title: "好", style: .default) { _ in completionHandler() })
            show(a, in: w, otherwise: completionHandler)
        }
        func webView(_ w: WKWebView, runJavaScriptConfirmPanelWithMessage message: String,
                     initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping (Bool) -> Void) {
            let a = UIAlertController(title: nil, message: message, preferredStyle: .alert)
            a.addAction(UIAlertAction(title: "取消", style: .cancel) { _ in completionHandler(false) })
            a.addAction(UIAlertAction(title: "确定", style: .default) { _ in completionHandler(true) })
            show(a, in: w, otherwise: { completionHandler(false) })
        }
        func webView(_ w: WKWebView, runJavaScriptTextInputPanelWithPrompt prompt: String, defaultText: String?,
                     initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping (String?) -> Void) {
            let a = UIAlertController(title: nil, message: prompt, preferredStyle: .alert)
            a.addTextField { $0.text = defaultText; $0.clearButtonMode = .whileEditing }
            a.addAction(UIAlertAction(title: "取消", style: .cancel) { _ in completionHandler(nil) })
            a.addAction(UIAlertAction(title: "确定", style: .default) { [weak a] _ in
                completionHandler(a?.textFields?.first?.text ?? "")
            })
            show(a, in: w, otherwise: { completionHandler(nil) })
        }
        // window.open (tap a picture to see it full size): open it in Safari instead of dropping it
        func webView(_ w: WKWebView, createWebViewWith configuration: WKWebViewConfiguration,
                     for action: WKNavigationAction, windowFeatures: WKWindowFeatures) -> WKWebView? {
            if let u = action.request.url { UIApplication.shared.open(u) }
            return nil
        }

        /// Downloads the clip and adds it to Photos (add-only permission).
        func save(_ u: URL, name: String) {
            let note = parent.onNote
            note("正在存到相册…")
            Task {
                do {
                    let (tmp, resp) = try await URLSession.shared.download(from: u)
                    if let h = resp as? HTTPURLResponse, h.statusCode != 200 { throw URLError(.badServerResponse) }
                    let dest = FileManager.default.temporaryDirectory.appendingPathComponent(name.isEmpty ? "clip.mp4" : name)
                    try? FileManager.default.removeItem(at: dest)
                    try FileManager.default.moveItem(at: tmp, to: dest)
                    let st = await PHPhotoLibrary.requestAuthorization(for: .addOnly)
                    guard st == .authorized || st == .limited else {
                        await MainActor.run { note("没有相册权限：设置 → Aiw → 照片") }
                        return
                    }
                    try await PHPhotoLibrary.shared().performChanges {
                        _ = PHAssetChangeRequest.creationRequestForAssetFromVideo(atFileURL: dest)
                    }
                    await MainActor.run { note("已存到相册") }
                } catch {
                    await MainActor.run { note("保存失败：\(error.localizedDescription)") }
                }
            }
        }
    }
}

/// WKUserContentController keeps its handlers strongly; this breaks the cycle with the coordinator.
final class StudioWeakHandler: NSObject, WKScriptMessageHandler {
    weak var target: WKScriptMessageHandler?
    init(_ t: WKScriptMessageHandler) { target = t }
    func userContentController(_ c: WKUserContentController, didReceive m: WKScriptMessage) {
        target?.userContentController(c, didReceive: m)
    }
}
