import SwiftUI

/// v4.0.23: 例程 / 📱 手机自动化 / 自动解锁 were only reachable from the chat's top-right "+" › 例程. These rows put them in
/// 设置 too: 设置 › 📱 手机自动化 / 例程, 设置 › 设备能力 › 自动解锁与后台保活, 全面控制电话 › 自动解锁与后台保活, and the
/// read-only 安全限制 note (PhoneSafety.swift).

/// 设置 › 📱 手机自动化 / 例程
struct PhoneAutomationSettingsView: View {
    @EnvironmentObject var api: API
    @State private var showRoutines = false
    var body: some View {
        Form {
            PhoneAutomationSection()   // 手机自动化 list, 新建, 录制操作, 自动解锁与后台保活
            CallRecorderEntrySection()   // v4.0.24 通话录音转文字 + 通话记录 (CallRecorderView.swift)
            Section(footer: Text("例程（按时间自动交给 Agent 的任务，电脑或「我的 iPhone」上都可以）也在对话页右上角「＋」› 例程。")) {
                Button { showRoutines = true } label: { Label("全部例程", systemImage: "arrow.triangle.2.circlepath") }
            }
            PhoneSafetyNoteSection()
        }
        .navigationTitle("手机自动化 / 例程").navigationBarTitleDisplayMode(.inline)
        .sheet(isPresented: $showRoutines) {
            RoutineSheet(open: { _ in showRoutines = false }, close: { showRoutines = false }).environmentObject(api)
        }
    }
}

/// 设置 › 设备能力 and 全面控制电话: the 自动解锁与后台保活 page (AutoUnlock.swift)
struct AutoUnlockEntrySection: View {
    @ObservedObject var au = AutoUnlock.shared
    var body: some View {
        Section(header: Text("自动解锁与后台保活").textCase(nil),
                footer: Text("定时手机任务到点时手机锁着，aiw 可以在本机输入锁屏密码（只存本机钥匙串，不发给服务器）；也在 设置 › 📱 手机自动化 / 例程 里。")) {
            NavigationLink { AutoUnlockSettingsView() } label: {
                HStack {
                    Label("自动解锁与后台保活", systemImage: "lock.open")
                    Spacer()
                    Text(au.status.text.replacingOccurrences(of: "自动解锁：", with: "")).font(.caption).foregroundColor(.secondary).lineLimit(1)
                }
            }
        }
    }
}

/// 安全限制 (read-only): never banking / payment / securities apps, in any mode
struct PhoneSafetyNoteSection: View {
    var body: some View {
        Section(header: Text("🔒 安全限制").textCase(nil),
                footer: Text("任何模式下（包括「全部放行」、定时例程、步骤重放与自动修复、画面模式、快捷指令），aiw 都不会打开或操作银行、支付、证券/股票/基金、加密货币、钱包类 App；微信/QQ/淘宝/京东/美团里出现支付密码、确认付款、转账、提现、发红包、指纹/面容支付界面时立即停止。这些 App 的控件树和截图不会离开手机。内置名单不能关闭；要再加 App，在网页 例程 › 📱 手机自动化 › 安全限制 里添加。")) {
            Text(PhoneSafety.refusedText).font(.subheadline)
        }
    }
}
