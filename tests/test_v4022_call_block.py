"""v4.0.22 黑名单拦截修复：callservicesd 权限改为数组、CXCallObserver 触发、排查信息详情、自检（静态检查）."""
import plistlib
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
IOS = ROOT / "apps" / "ios"
PC = (IOS / "Sources" / "PhoneControl.swift").read_text(encoding="utf-8")


def test_callservicesd_entitlement_is_array():
    ents = plistlib.loads((IOS / "entitlements.plist").read_bytes())
    v = ents["com.apple.telephonyutilities.callservicesd"]
    assert isinstance(v, list), "callservicesd must be an array of access strings, not <true/>"
    for need in ("access-calls", "modify-calls", "access-call-providers", "access-call-capabilities"):
        assert need in v
    # the rest of the phone / UI-control entitlements are still there
    for k in ("com.apple.coretelephony.Calls.allow", "com.apple.CommCenter.fine-grained", "platform-application",
              "com.apple.accessibility.api", "com.apple.security.application-groups", "com.apple.developer.healthkit"):
        assert k in ents
    assert ents["com.apple.telephonyutilities.callservicesdaemon.voip"] is True


def test_build_and_ci_verify_signed_entitlements():
    sh = (IOS / "build-ipa.sh").read_text(encoding="utf-8")
    assert '"$LDID" -Sentitlements.plist $APP/AIW' in sh
    assert "com.apple.telephonyutilities.callservicesd" in sh and "access-calls" in sh
    wf = (ROOT / ".github" / "workflows" / "ipa.yml").read_text(encoding="utf-8")
    assert "ldid -e /tmp/ipa/Payload/AIW.app/AIW" in wf
    assert "<string>access-calls</string>" in wf


def test_cxcallobserver_triggers_tu_lookup():
    assert "CXCallObserver()" in PC and "func callObserver(_ callObserver: CXCallObserver, callChanged call: CXCall)" in PC
    assert "pollIncoming(cxUUID: id, attempt: 0)" in PC
    assert "attempt == 0 ? 0 : 0.2" in PC          # first look is immediate
    for sel in ("callWithCallUUID:", "callWithUniqueProxyIdentifier:", "callsWithStatus:", "incomingCalls", "currentCalls"):
        assert f'"{sel}"' in PC
    assert "evaluateViaCoreTelephony" in PC and "_CTCallCopyAllCalls" in PC


def test_diag_detail_sheet_and_copy():
    assert "var detail: String? = nil" in PC
    assert "final class CallDiag" in PC
    assert "SecTaskCopyValueForEntitlement" in PC
    assert "struct PhoneDiagSheet: View" in PC
    assert "复制排查信息" in PC and "UIPasteboard.general.string" in PC
    assert ".sheet(item: $diagSheet)" in PC
    assert re.search(r"detail: d\.render\(header: self\.diagHeader\(\)\)", PC)
    assert "diag?.hangup = how" in PC


def test_self_check_button():
    assert "func selfCheck() -> String" in PC
    assert 'Text("自检")' in PC and "pc.selfCheck()" in PC
    assert 'case "self_check"' in PC
