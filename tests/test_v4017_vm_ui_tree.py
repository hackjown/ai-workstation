"""Unit tests for v4.0.17 Linux VM Desktop Accessibility UI Tree (AT-SPI2)."""
from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from aiw_protocols import ActionType, Command
from agent_runtime.loop import AgentLoop, _hist_line
from agent_runtime.planner import SYSTEM_PROMPT
from tool_router.executor import ToolExecutor, ToolOutcome
from tool_router.explain import summarize
from tool_router.policy import Decision, PolicyEngine, RiskLevel
from tool_router.registry import BY_NAME
from vm_agent.computer.desktop import MockBackend
from vm_agent.computer.ui_tree import (
    DesktopUITree,
    MockAtspiProvider,
    format_tree,
    normalize_nodes,
    tree_signature,
)
from vm_agent.server.router import Router


def test_normalize_and_format_prunes_containers_and_masks_passwords():
    raw = [
        {"role_raw": "panel", "name": "", "value": "", "x": 0, "y": 0, "w": 800, "h": 600, "actions": [], "states": []},
        {"role_raw": "push button", "name": "  保存  ", "value": "", "x": 100, "y": 50, "w": 80, "h": 30,
         "actions": ["click"], "states": ["enabled", "focusable"], "app": "soffice", "window": "Writer", "path": [0, 0, 1]},
        {"role_raw": "password text", "name": "密码", "value": "SuperSecret123", "x": 100, "y": 100, "w": 200, "h": 28,
         "actions": [], "states": ["editable", "focused"], "app": "soffice", "window": "Writer", "path": [0, 0, 2]},
        # Duplicate at essentially same box should be deduplicated
        {"role_raw": "push button", "name": "保存", "value": "", "x": 101, "y": 51, "w": 80, "h": 30,
         "actions": ["click"], "states": ["enabled"], "app": "soffice", "window": "Writer", "path": [0, 0, 3]},
        # Zero-sized node with no actions should be dropped
        {"role_raw": "label", "name": "ghost", "value": "", "x": 0, "y": 0, "w": 0, "h": 0, "actions": [], "states": []},
        # GTK collapsed menu item with INT32_MIN coordinates should be dropped
        {"role_raw": "menu item", "name": "New Tab", "value": "", "x": -2147483648, "y": -2147483648, "w": 0, "h": 0,
         "actions": ["click"], "states": []},
    ]
    nodes = normalize_nodes(raw)
    assert len(nodes) == 2
    assert nodes[0]["index"] == 0
    assert nodes[0]["role"] == "button"
    assert nodes[0]["name"] == "保存"
    assert nodes[0]["cx"] == 140 and nodes[0]["cy"] == 65

    assert nodes[1]["index"] == 1
    assert nodes[1]["role"] == "password"
    assert nodes[1]["value"] == "••••"

    txt = format_tree(nodes, window="Writer", app="soffice")
    assert 'Window: Writer (app: soffice) [2 elements]' in txt
    assert '[0] button "保存" (100,50,80,30) act:click' in txt
    assert 'SuperSecret123' not in txt
    assert 'val="••••"' in txt

    sig1 = tree_signature(nodes, "Writer", "soffice")
    nodes[0]["states"].append("checked")
    sig2 = tree_signature(nodes, "Writer", "soffice")
    assert sig1 != sig2


def test_desktop_ui_tree_tap_and_type_with_mock_provider():
    async def _run():
        backend = MockBackend()
        provider = MockAtspiProvider()
        ui = DesktopUITree(backend, provider=provider)

        t = await ui.read_tree()
        assert t["ok"] is True
        assert t["count"] == 2
        assert '[0] button "确定"' in t["tree"]
        assert '[1] text "输入框"' in t["tree"]

        # 1) Single click by index uses native AT-SPI action and detects change
        r_tap = await ui.tap(index=0)
        assert r_tap["ok"] is True
        assert r_tap["method"] == "atspi:click"
        assert r_tap["changed"] is True
        assert provider.clicks == [[0, 0, 0]]
        assert not any(ev[0] == "click" for ev in backend.log)

        # 2) Double click by index uses real X11 mouse click at element center
        r_dbl = await ui.tap(index=0, double=True)
        assert r_dbl["ok"] is True
        assert r_dbl["method"] == "x11_double_click"
        assert ("click", 140, 216, 1, 2) in backend.log

        # 3) Out-of-range index returns a clear error
        r_oob = await ui.tap(index=99)
        assert r_oob["ok"] is False
        assert "out of range" in r_oob["error"]

        # 4) Type via index (no enter) uses AT-SPI EditableText and updates value
        r_type = await ui.type_text(text="你好世界", index=1, clear=True)
        assert r_type["ok"] is True
        assert r_type["method"] == "atspi_editable_text"
        assert r_type["changed"] is True
        assert provider.text_value == "你好世界"

        # 5) Type with enter=True falls back to X11 click + type + Return
        r_type_enter = await ui.type_text(text="追加", index=1, clear=True, enter=True)
        assert r_type_enter["ok"] is True
        assert r_type_enter["method"] == "x11_type_enter"
        assert ("type", "追加") in backend.log
        assert ("key", "Return") in backend.log

    asyncio.run(_run())


def test_desktop_ui_tap_falls_back_to_x11_when_atspi_action_has_no_effect():
    class NoOpActionProvider(MockAtspiProvider):
        async def action(self, path):
            self.clicks.append(list(path))
            return {"ok": True, "action": "click"}  # reports ok but doesn't change UI

    async def _run():
        backend = MockBackend()
        provider = NoOpActionProvider()
        ui = DesktopUITree(backend, provider=provider)
        await ui.read_tree()
        res = await ui.tap(index=0)
        assert res["ok"] is True
        assert res["method"] == "atspi_then_x11_click"
        assert ("click", 140, 216, 1, 1) in backend.log

    asyncio.run(_run())


def test_vm_agent_router_dispatches_ui_actions():
    async def _run():
        router = Router(MockBackend())

        r1 = await router.handle(Command(type=ActionType.UI_TREE.value, payload={}))
        assert r1.success is True
        assert r1.result["count"] == 2
        assert r1.observation is None

        r2 = await router.handle(Command(type=ActionType.UI_TAP.value, payload={"index": 0}))
        assert r2.success is True
        assert r2.result["changed"] is True

        r3 = await router.handle(Command(type=ActionType.UI_TYPE.value, payload={"index": 1, "text": "hello"}))
        assert r3.success is True
        assert r3.result["changed"] is True

        r_bad = await router.handle(Command(type=ActionType.UI_TAP.value, payload={"index": 42}))
        assert r_bad.success is False
        assert "out of range" in (r_bad.error or "")

    asyncio.run(_run())


def test_tool_router_registry_policy_executor_and_explain():
    assert "desktop_ui_tree" in BY_NAME
    assert "desktop_ui_tap" in BY_NAME
    assert "desktop_ui_type" in BY_NAME
    assert BY_NAME["desktop_ui_tree"].action == "computer.ui_tree"
    assert BY_NAME["desktop_ui_tap"].action == "computer.ui_tap"
    assert BY_NAME["desktop_ui_type"].action == "computer.ui_type"

    pol = PolicyEngine()
    assert pol.check("computer.ui_tree", {}).level == RiskLevel.L0
    assert pol.check("computer.ui_type", {"text": "normal text"}).level == RiskLevel.L0
    assert pol.check("computer.ui_type", {"text": "my ~/.ssh/id_rsa"}).level == RiskLevel.L2

    card_tap = summarize("desktop_ui_tap", {"index": 3})
    assert "控件 [3]" in card_tap["title"]
    card_type = summarize("desktop_ui_type", {"index": 1, "text": "abc", "secret": True, "enter": True})
    assert "••••" in card_type["what"] and "abc" not in card_type["what"]

    # ToolExecutor passes observe=False for desktop_ui_* actions
    calls = []

    class StubComputer:
        async def execute(self, action, payload, observe=False, timeout=30.0):
            calls.append((action, payload, observe))
            return SimpleNamespace(success=True, result={"ok": True, "count": 2, "tree": "[0] button"}, error=None, screenshot=None, duration_ms=12)

    async def _run():
        ex = ToolExecutor(StubComputer())
        out1 = await ex.run("desktop_ui_tree", {})
        out2 = await ex.run("desktop_ui_tap", {"index": 0})
        out3 = await ex.run("desktop_ui_type", {"index": 1, "text": "hi"})
        assert out1.success and out2.success and out3.success
        assert [c[2] for c in calls] == [False, False, False]

    asyncio.run(_run())


def test_loop_history_formatting_secrets_and_system_prompt():
    assert "desktop_ui_tree" in SYSTEM_PROMPT
    assert "desktop_ui_tap" in SYSTEM_PROMPT
    assert "desktop_ui_type" in SYSTEM_PROMPT

    decision = SimpleNamespace(tool="desktop_ui_type", args={"index": 1, "text": "secret123", "secret": True})
    outcome = ToolOutcome(
        tool="desktop_ui_type",
        action="computer.ui_type",
        success=True,
        decision=Decision(RiskLevel.L0, "ok"),
        result={"ok": True, "method": "atspi_editable_text", "changed": True, "count": 1, "tree": '[0] text "输入框"'},
    )
    line = _hist_line(2, decision, outcome, "ok")
    assert "secret123" not in line
    assert "••••" in line
    assert "method=atspi_editable_text" in line
    assert "changed=True" in line
    assert '[0] text "输入框"' in line

    # Test secret expansion & tree trimming on AgentLoop helpers
    dummy = object.__new__(AgentLoop)
    dummy._secrets = {"pwd": "topsecret"}
    filled = dummy._fill_secrets("desktop_ui_type", {"index": 1, "text": "{{pwd}}"})
    assert filled["text"] == "topsecret" and filled["secret"] is True

    dummy.history = ["1. x -> " + ("A" * 600), "2. y -> " + ("B" * 600), "3. z -> " + ("C" * 600)]
    dummy._ui_hist = []
    for idx in (0, 1, 2):
        dummy._trim_ui_tree(idx)
    assert "[older desktop UI tree trimmed" in dummy.history[0]
    assert "[older desktop UI tree trimmed" not in dummy.history[1]
    assert "[older desktop UI tree trimmed" not in dummy.history[2]


def test_deploy_scripts_have_valid_bash_syntax():
    import subprocess

    root = Path(__file__).resolve().parent.parent
    scripts = [
        root / "deploy/vm/setup-vm.sh",
        root / "deploy/vm/setup-min.sh",
        root / "deploy/vm/headless-desktop.sh",
        root / "deploy/vm/update-agent.sh",
        root / "deploy/cloud/aiw-cloud.sh",
    ]
    for s in scripts:
        proc = subprocess.run(["bash", "-n", str(s)], capture_output=True, text=True)
        assert proc.returncode == 0, f"bash -n failed on {s}: {proc.stderr}"
        txt = s.read_text()
        assert "at-spi2-core" in txt and "python3-gi" in txt, f"{s} missing AT-SPI2 packages"


def test_gui_create_task_not_misclassified_as_ops_diagnosis():
    from agent_runtime.progress_guard import ProgressGuard, is_diagnostic

    prompt = (
        "请在桌面上打开文件管理器（不要用 shell），通过桌面控件树（desktop_ui_tree）"
        "查看当前窗口里的按钮和菜单，先告诉我你看到了哪些控件，然后通过界面操作新建一个名为 atspi_test 的文件夹，完成后回报结果。"
    )
    assert is_diagnostic(prompt) is False
    # Pure diagnosis still recognized
    assert is_diagnostic("ssh 到服务器排查一下为什么磁盘占用高") is True

    # _write_report prefers an earlier valid done summary over scratchpad synthesis
    dummy = object.__new__(AgentLoop)
    dummy._last_done_summary = "伟少，做完了。已用桌面控件树新建 atspi_test 文件夹，截图已确认创建成功。"
    dummy.guard = ProgressGuard(prompt)
    out = asyncio.run(dummy._write_report())
    assert "atspi_test" in out and "运维诊断" not in out
