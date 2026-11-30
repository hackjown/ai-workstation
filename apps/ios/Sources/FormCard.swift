import SwiftUI

/// ask_user with `fields` (agent_runtime loop `_ask_form`): the task waits for the user to fill a form, e.g.
/// 中国电信签到 · 服务密码确认. Filled natively on the phone, same as the web's openForm/submitForm:
/// POST /api/agent/answer {session_id, text: JSON string {key: value}} — every field's key, trimmed value.
/// Secret / password values are never logged, never shown in the chat, and leave the view state on submit.
struct FormCard: View {
    let form: JSON
    let session: String
    var onSent: () -> Void = {}

    @State private var values: [String: String] = [:]
    @State private var reveal: Set<String> = []      // secret fields the user chose to show (eye button)
    @State private var missing: Set<String> = []
    @State private var busy = false
    @State private var sent = false
    @State private var err = ""
    @Environment(\.colorScheme) private var cs

    var fields: [JSON] { form.a("fields").filter { !$0.s("key").isEmpty } }

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            Label("Aiw 需要你填写", systemImage: "list.bullet.rectangle.portrait.fill").font(.subheadline.bold()).foregroundColor(amber)
            Text(form.s("title").isEmpty ? "需要填写资料" : form.s("title")).font(.headline).fixedSize(horizontal: false, vertical: true)
            if !form.s("description").isEmpty {
                Text(form.s("description")).font(.footnote).foregroundColor(.secondary).fixedSize(horizontal: false, vertical: true)
            }
            if sent {
                Label("已提交，Aiw 正在填入网页", systemImage: "checkmark").font(.footnote).foregroundColor(okGreen)
            } else {
                ForEach(fields.indices, id: \.self) { i in fieldRow(fields[i]) }
                if fields.contains(where: isSecret) {
                    Text("密码类字段只用于填入网页，不会显示在对话和记录里。").font(.caption2).foregroundColor(.secondary)
                }
                if !err.isEmpty { Text(err).font(.caption).foregroundColor(.red) }
                Button { submit() } label: {
                    HStack { if busy { ProgressView().controlSize(.small) }; Text("提交，继续") }.frame(maxWidth: .infinity)
                }.buttonStyle(.borderedProminent).tint(amber).disabled(busy)
            }
        }
        .padding(10).askCardStyle(cs, settled: sent)
        .onDisappear { clearSecrets() }
    }

    // MARK: fields

    func isSecret(_ f: JSON) -> Bool { f.b("secret") || f.s("type") == "password" }
    func isRequired(_ f: JSON) -> Bool { f["required"] == nil || f["required"] is NSNull || f.b("required") }

    func binding(_ key: String) -> Binding<String> {
        Binding(get: { values[key] ?? "" }, set: { values[key] = $0; if !$0.isEmpty { missing.remove(key) } })
    }

    @ViewBuilder func fieldRow(_ f: JSON) -> some View {
        let key = f.s("key")
        let label = f.s("label").isEmpty ? key : f.s("label")
        let bad = missing.contains(key)
        VStack(alignment: .leading, spacing: 4) {
            Text(label + (isRequired(f) ? " *" : "")).font(.caption.bold()).foregroundColor(bad ? .red : .secondary)
            control(f)
                .overlay(RoundedRectangle(cornerRadius: 8).stroke(bad ? Color.red : Color.clear, lineWidth: 1))
            if bad { Text("必填").font(.caption2).foregroundColor(.red) }
            else if !f.s("hint").isEmpty { Text(f.s("hint")).font(.caption2).foregroundColor(.secondary).fixedSize(horizontal: false, vertical: true) }
        }
    }

    func keyboard(_ type: String) -> UIKeyboardType {
        switch type {
        case "email": return .emailAddress
        case "tel": return .phonePad
        case "number": return .decimalPad
        default: return .default
        }
    }

    @ViewBuilder func control(_ f: JSON) -> some View {
        let key = f.s("key"), type = f.s("type"), ph = f.s("placeholder")
        let opts = (f["options"] as? [Any])?.map { "\($0)" } ?? []
        if isSecret(f) {
            HStack(spacing: 6) {
                Group {
                    if reveal.contains(key) { TextField(ph.isEmpty ? "请输入" : ph, text: binding(key)) }
                    else { SecureField(ph.isEmpty ? "请输入" : ph, text: binding(key)) }
                }
                .keyboardType(type == "password" ? .asciiCapable : keyboard(type))
                .textContentType(nil)   // no Keychain "save password" prompt: the value is for the task's web page
                .textInputAutocapitalization(.never).autocorrectionDisabled()
                Button {
                    if reveal.contains(key) { reveal.remove(key) } else { reveal.insert(key) }
                } label: { Image(systemName: reveal.contains(key) ? "eye.slash" : "eye").foregroundColor(.secondary) }
                    .buttonStyle(.plain)
            }.modifier(FormBox())
        } else if type == "select" && !opts.isEmpty {
            Picker(f.s("label"), selection: binding(key)) {
                Text("请选择").tag("")
                ForEach(opts, id: \.self) { o in Text(o).tag(o) }
            }.pickerStyle(.menu).tint(amber).frame(maxWidth: .infinity, alignment: .leading).modifier(FormBox())
        } else if type == "date" {
            dateControl(key)
        } else if type == "email" || type == "tel" || type == "number" {
            TextField(ph, text: binding(key))
                .keyboardType(keyboard(type))
                .textContentType(type == "email" ? UITextContentType.emailAddress : type == "tel" ? UITextContentType.telephoneNumber : nil)
                .textInputAutocapitalization(.never).autocorrectionDisabled()
                .modifier(FormBox())
        } else {
            // text / textarea: IMEInput keeps pinyin composition intact (v3.9.21)
            IMEInput(placeholder: ph, text: binding(key), maxLines: type == "textarea" ? 6 : 2)
        }
    }

    static let dayFmt: DateFormatter = {
        let d = DateFormatter(); d.calendar = Calendar(identifier: .gregorian); d.locale = Locale(identifier: "en_US_POSIX")
        d.dateFormat = "yyyy-MM-dd"; return d
    }()

    /// The answer carries "yyyy-MM-dd" (what an <input type=date> sends on the web); empty until the user picks one.
    @ViewBuilder func dateControl(_ key: String) -> some View {
        let v = values[key] ?? ""
        if v.isEmpty {
            Button { values[key] = Self.dayFmt.string(from: Date()); missing.remove(key) } label: {
                Label("选择日期", systemImage: "calendar")
            }.buttonStyle(.bordered).tint(amber)
        } else {
            HStack {
                DatePicker("", selection: Binding(get: { Self.dayFmt.date(from: values[key] ?? "") ?? Date() },
                                                  set: { values[key] = Self.dayFmt.string(from: $0) }),
                           displayedComponents: .date).labelsHidden()
                Spacer()
                Button("清除") { values[key] = "" }.font(.caption)
            }
        }
    }

    // MARK: submit

    func clearSecrets() {
        for f in fields where isSecret(f) { values[f.s("key")] = nil }
        reveal = []
    }

    func submit() {
        var vals: [String: String] = [:]
        var miss: Set<String> = []
        for f in fields {
            let k = f.s("key")
            let v = (values[k] ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
            vals[k] = v
            if isRequired(f) && v.isEmpty { miss.insert(k) }
        }
        missing = miss
        guard miss.isEmpty else { err = "请填写标 * 的项"; return }
        guard let data = try? JSONSerialization.data(withJSONObject: vals), let text = String(data: data, encoding: .utf8) else {
            err = "没能提交"; return
        }
        err = ""; busy = true
        clearSecrets()   // the secret leaves view state before the request goes out; only `text` carries it
        let sid = session
        Task {
            do {
                _ = try await API.shared.call("POST", "/api/agent/answer", ["session_id": sid, "text": text])
                await MainActor.run { busy = false; sent = true; values = [:]; onSent() }
            } catch {
                await MainActor.run { busy = false; err = (fields.contains(where: isSecret) ? "没能提交，请重新填写密码后再试：" : "没能提交：") + error.localizedDescription }
            }
        }
    }
}

private struct FormBox: ViewModifier {
    func body(content: Content) -> some View {
        content.padding(.horizontal, 8).padding(.vertical, 7)
            .background(RoundedRectangle(cornerRadius: 8).stroke(Color.secondary.opacity(0.35)))
    }
}
