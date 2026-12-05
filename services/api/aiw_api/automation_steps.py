"""v4.0.3 自动化分步重放 + 单步修复 (step replay, repair only the broken step, versioned recipes).

Design idea borrowed from FreeComputerUse (https://github.com/OthmaneBlial/FreeComputerUse, MIT, © 2026
FreeComputerUse contributors): a procedure is a saved, ordered list of steps that replays locally with zero model calls;
the model is asked only to repair the step that no longer works, and a successful repair is saved as a new version
(older versions kept, any of them can be restored). No code was copied; this is an independent Python implementation.

A recipe's `plan` is the ordered step list (recipe["plan"]); a recipe saved before v4.0.3 has none and gets one from
its replay command (plan_of). Step kinds:

  {"kind": "shell",   "command": "cd ~/x && PASSWORD={{password}} python3 sign.py", "role": "run",
                      "fail_text": "regex (optional)", "expect": "regex (optional)", "timeout": 300}
  {"kind": "browser", "op": "open",  "url": "https://…"}
  {"kind": "browser", "op": "click", "text": "签到", "expect": "签到成功|已签到"}
  {"kind": "browser", "op": "fill",  "field": "密码", "text": "{{password}}", "submit": false}
  {"kind": "desktop", "op": "type",  "text": "{{phone}}"}      {"kind": "desktop", "op": "keypress", "key": "ENTER"}
  {"kind": "agent",   "tool": "click_element", "args": {…}}    (no cheap direct path: the plan needs the agent)

Success check per step: shell = exit 0, no failure text (FAIL_TEXT_RE + the step's fail_text), its `expect` in the
output when recorded; UI = the action succeeded and, when the step has `expect`, the page text shows it.

Repair: one model call per attempt with ONLY the failed step (placeholders, never values), its inputs (placeholder
names), the error / output (secret values masked), the previous and next step and, for a UI step, the current page
text. It answers 1-3 replacement steps. Replacement shell commands must pass the tool-router policy unattended (or be
one of the recipe's own recorded setup commands); placeholders must be ones the recipe already has.
"""
from __future__ import annotations

import asyncio
import contextlib
import copy
import json
import logging
import os
import re
from typing import Optional

log = logging.getLogger("aiw.automation")

FAIL_TEXT_RE = re.compile(r"Traceback \(most recent call last\)|签到失败|登录失败|登陆失败|密码错误|账号或密码|Error:|FAILED|异常退出", re.I)
PH_RE = re.compile(r"\{\{(\w+)\}\}")
MAX_STEPS = 30
UI_TOOLS = {   # agent tool -> step (None = no cheap direct path: the plan needs the agent for it)
    "browser_open": lambda a: {"kind": "browser", "op": "open", "url": str(a.get("url") or "")},
    "browser_navigate": lambda a: {"kind": "browser", "op": "open", "url": str(a.get("url") or "")},
    "bos_navigate": lambda a: {"kind": "browser", "op": "open", "url": str(a.get("url") or "")},
    "browser_click": lambda a: {"kind": "browser", "op": "click", "text": str(a.get("text") or "")},
    "browser_fill": lambda a: {"kind": "browser", "op": "fill", "field": str(a.get("field") or ""),
                               "text": str(a.get("text") or ""), "submit": bool(a.get("submit"))},
    "type": lambda a: {"kind": "desktop", "op": "type", "text": str(a.get("text") or "")},
    "keypress": lambda a: {"kind": "desktop", "op": "keypress", "key": str(a.get("key") or "")},
    "click_element": None, "bos_act": None, "click": None, "double_click": None,
}
ACTIONS = {("browser", "open"): "browser.open", ("browser", "click"): "browser.click", ("browser", "fill"): "browser.fill",
           ("desktop", "type"): "computer.type", ("desktop", "keypress"): "computer.keypress"}

REPAIR_SYSTEM = """你在修复一个自动化配方里坏掉的一步。这个配方以前每一步都跑通过，现在其中一步失败了（网站/脚本/环境变了）。
只修这一步：给出 1-3 个替换步骤，替换掉失败的那一步，之后的步骤会照原样继续执行。不要重做整个任务，不要改前后的步骤。
只输出 JSON：{"steps": [...], "reason": "一句话说明哪里变了、怎么改的"}；修不了就输出 {"steps": [], "reason": "原因"}。
步骤格式（只能用这些）：
  {"kind":"shell","command":"…"}                      在电脑上执行一条 shell 命令（成功=退出码 0 且没有报错文字）
  {"kind":"browser","op":"open","url":"…"}
  {"kind":"browser","op":"click","text":"按钮/链接上的文字"}
  {"kind":"browser","op":"fill","field":"输入框的标签或占位文字","text":"…","submit":false}
  {"kind":"desktop","op":"type","text":"…"}  {"kind":"desktop","op":"keypress","key":"ENTER"}
任一步可加 "expect":"成功后输出/页面里会出现的文字（可用 | 分隔几个）"。
保密值只能原样写占位符，如 {{password}}；只能用给出的占位符，不要编造新的，也不要猜真实值。
不要用 sudo、rm -rf、关机、改系统配置等危险命令；缺依赖时可以用配方里记录过的安装命令。"""


def _s(v) -> str:
    return str(v or "").strip()


def normalize_step(st) -> Optional[dict]:
    """A step from a recipe or a model answer -> canonical dict, or None when it is not a valid step."""
    if not isinstance(st, dict):
        return None
    kind = _s(st.get("kind")).lower()
    op = _s(st.get("op")).lower()
    out: dict = {}
    if kind == "shell" or (not kind and st.get("command")):
        cmd = _s(st.get("command"))
        if not cmd or len(cmd) > 4000:
            return None
        out = {"kind": "shell", "command": cmd}
        for k in ("role", "fail_text"):
            if _s(st.get(k)):
                out[k] = _s(st.get(k))[:300]
        with contextlib.suppress(TypeError, ValueError):
            if st.get("timeout"):
                out["timeout"] = max(5, min(int(st["timeout"]), 900))
    elif kind == "browser" and op == "open" and _s(st.get("url")):
        out = {"kind": "browser", "op": "open", "url": _s(st["url"])[:1000]}
    elif kind == "browser" and op == "click" and _s(st.get("text")):
        out = {"kind": "browser", "op": "click", "text": _s(st["text"])[:200]}
    elif kind == "browser" and op == "fill" and _s(st.get("field")):
        out = {"kind": "browser", "op": "fill", "field": _s(st["field"])[:200], "text": str(st.get("text") or "")[:1000],
               "submit": bool(st.get("submit"))}
    elif kind == "desktop" and op == "type" and st.get("text") not in (None, ""):
        out = {"kind": "desktop", "op": "type", "text": str(st["text"])[:1000]}
    elif kind == "desktop" and op == "keypress" and _s(st.get("key")):
        out = {"kind": "desktop", "op": "keypress", "key": _s(st["key"])[:40]}
    elif kind == "phone":   # v4.0.22 手机定时操作 (phone_steps.py)
        from . import phone_steps as _ps
        out = _ps.normalize(st) or {}
        if not out:
            return None
    elif kind == "agent" and _s(st.get("tool")):
        out = {"kind": "agent", "tool": _s(st["tool"]), "args": st.get("args") if isinstance(st.get("args"), dict) else {}}
    else:
        return None
    if _s(st.get("expect")):
        out["expect"] = _s(st["expect"])[:300]
    return out


def ui_step(tool: str, args: dict) -> Optional[dict]:
    """A successful UI tool call from a task's events -> a plan step (agent kind when there is no direct path)."""
    if tool not in UI_TOOLS:
        return None
    fn = UI_TOOLS[tool]
    if fn is None:
        keep = {k: v for k, v in (args or {}).items() if isinstance(v, (str, int, float, bool))}
        return {"kind": "agent", "tool": tool, "args": keep}
    return normalize_step(fn(args or {}))


def build_plan(run_cmd: Optional[dict], ui: list[dict]) -> list[dict]:
    """run_cmd: {command, seq} of the replay command; ui: [{step, seq}] in event order. With a replay command the plan
    is that command (plus UI steps that came after it); a task with no shell command replays its UI steps."""
    plan: list[dict] = []
    if run_cmd:
        plan.append({"kind": "shell", "command": run_cmd["command"], "role": "run"})
        plan += [u["step"] for u in ui if u["seq"] > run_cmd["seq"]]
    else:
        plan = [u["step"] for u in ui]
    out: list[dict] = []
    for st in plan:   # the same click twice in a row (a retry that worked) is one step
        if out and out[-1] == st:
            continue
        out.append(st)
    return out[:MAX_STEPS]


def plan_of(recipe: dict) -> list[dict]:
    plan = [s for s in (normalize_step(x) for x in recipe.get("plan") or []) if s]
    if plan:
        return plan
    if recipe.get("run"):
        return [{"kind": "shell", "command": recipe["run"], "role": "run"}]
    return []


def placeholders_of(plan: list[dict]) -> set:
    out: set = set()
    for st in plan:
        out.update(PH_RE.findall(json.dumps(st, ensure_ascii=False)))
    return out


def directly_runnable(plan: list[dict], have: set) -> bool:
    return bool(plan) and all(st["kind"] in ("shell", "browser", "desktop", "phone") for st in plan) and placeholders_of(plan) <= have


def describe(st: dict) -> str:
    k = st.get("kind")
    if k == "phone":
        from . import phone_steps as _ps
        return _ps.describe(st)
    if k == "shell":
        return f"shell `{st['command'][:120]}`"
    if k == "browser":
        return {"open": f"打开 {st.get('url', '')[:100]}", "click": f"点击「{st.get('text', '')}」",
                "fill": f"在「{st.get('field', '')}」填 {st.get('text', '')[:40]}"}.get(st.get("op"), str(st))
    if k == "desktop":
        return f"输入 {st.get('text', '')[:40]}" if st.get("op") == "type" else f"按键 {st.get('key')}"
    return f"{st.get('tool')}（需要 Agent）"


def fill(text: str, vals: dict) -> str:
    for k, v in vals.items():
        text = text.replace("{{" + k + "}}", str(v))
    return text


def _matches(text: str, pat: str) -> bool:
    if not pat:
        return True
    try:
        return bool(re.search(pat, text or "", re.I))
    except re.error:
        return any(p.strip() and p.strip() in (text or "") for p in pat.split("|"))


def scrub(text: str, secrets: list[str], vals_secret: dict) -> str:
    """Secret values -> their placeholder (or ***). Used on everything that goes into the repair prompt."""
    out = text or ""
    for k, v in sorted(vals_secret.items(), key=lambda kv: -len(str(kv[1]))):
        if v and len(str(v)) >= 3:
            out = out.replace(str(v), "{{" + k + "}}")
    with contextlib.suppress(Exception):
        from agent_runtime import redact as _rd
        out = _rd.mask(out, secrets)
    return out


def safe_shell(cmd: str, setup: list[str]) -> bool:
    """A replacement shell command runs unattended: it must be allowed by the policy without a confirmation, or be one
    of the recipe's own recorded setup commands (approved when the task ran)."""
    if cmd.strip() in [s.strip() for s in setup or []]:
        return True
    try:
        from tool_router.policy import PolicyEngine
        return PolicyEngine().check("shell.exec", {"command": cmd}).allowed
    except Exception as e:  # noqa: BLE001
        log.warning("repair policy: %s", e)
        return not re.search(r"\bsudo\b|\brm\s+-[a-z]*r|\bmkfs|\bshutdown|\breboot|\bdd\s+if=|>\s*/dev/sd|"
                             r"(curl|wget)[^|]*\|\s*(ba|z)?sh", cmd)


def repair_prompt(name: str, plan: list[dict], i: int, error: str, screen: str, inputs: list[str],
                  setup: list[str], earlier: Optional[list] = None) -> str:
    body = {
        "automation": name,
        "failed_step_no": i + 1, "total_steps": len(plan),
        "failed_step": plan[i],
        "previous_step": plan[i - 1] if i > 0 else None,
        "next_step": plan[i + 1] if i + 1 < len(plan) else None,
        "placeholders": sorted(inputs),
        "error_output": (error or "")[-1500:],
    }
    if setup:
        body["recorded_setup_commands"] = setup[-4:]
    if screen:
        body["screen_text"] = screen[:1500]
    if earlier:
        body["earlier_repair_attempts_this_run"] = earlier[-2:]
    return json.dumps(body, ensure_ascii=False, indent=1)


def parse_repair(raw: str, allowed_ph: set, setup: list[str], failed: dict) -> tuple[Optional[list], str]:
    m = re.search(r"\{.*\}", raw or "", re.S)
    if not m:
        return None, "模型没有给出 JSON"
    try:
        j = json.loads(m.group(0))
    except ValueError:
        return None, "模型给出的 JSON 解析不了"
    reason = _s(j.get("reason"))[:200]
    raw_steps = j.get("steps") if isinstance(j.get("steps"), list) else []
    steps = [normalize_step(x) for x in raw_steps[:3]]
    if not raw_steps or any(s is None for s in steps):
        return None, reason or "没有可用的替换步骤"
    for s in steps:
        if s["kind"] == "agent":
            return None, "替换步骤需要 Agent"
        if not set(PH_RE.findall(json.dumps(s, ensure_ascii=False))) <= allowed_ph:
            return None, "替换步骤用了不存在的占位符"
        if s["kind"] == "shell" and not safe_shell(s["command"], setup):
            return None, f"替换命令需要人工确认，不自动执行：{s['command'][:80]}"
    if len(steps) == 1 and {k: v for k, v in steps[0].items() if k != "expect"} == \
            {k: v for k, v in failed.items() if k not in ("expect", "role")}:
        return None, reason or "替换步骤和原来一样"
    if failed.get("role") == "run":
        shells = [s for s in steps if s["kind"] == "shell"]
        if shells:
            shells[-1]["role"] = "run"
    return steps, reason


def _refused(out) -> bool:
    """v4.0.23: a step the phone-safety layer refused (bank / payment / securities app): never repaired."""
    from .phone_safety import is_refusal
    return is_refusal(out)


class Replayer:
    """Runs a plan on one computer, step by step, repairing a failed step with one model call per attempt."""

    def __init__(self, computer, vals: dict, secret_vals: dict, llm=None, name: str = "", setup: Optional[list] = None,
                 tries: Optional[int] = None, max_repaired: Optional[int] = None):
        self.computer, self.vals, self.secret_vals = computer, vals, secret_vals
        self.secrets = [str(v) for v in secret_vals.values() if v]
        self.llm, self.name, self.setup = llm, name, list(setup or [])
        self.tries = tries if tries is not None else int(os.environ.get("AIW_AUTOMATION_REPAIR_TRIES", "2") or 2)
        self.max_repaired = max_repaired if max_repaired is not None else \
            int(os.environ.get("AIW_AUTOMATION_REPAIR_STEPS", "2") or 2)
        self.prompts: list[str] = []      # every repair prompt sent (tests check no secret is in them)
        self.screen_cache = ""

    # ------------------------------------------------------------ one step
    async def page_text(self) -> str:
        from .checkin import PAGE_TEXT_PY
        cmd = ("cd ~/ai-workstation 2>/dev/null && PYTHONPATH=protocols:vm-agent "
               "\"$( [ -x ~/.aiw-venv/bin/python ] && echo ~/.aiw-venv/bin/python || echo python3 )\" - <<'AIWPY'\n"
               + PAGE_TEXT_PY + "\nAIWPY")
        with contextlib.suppress(Exception):
            r = await self.computer.execute("shell.exec", {"command": cmd, "timeout": 30}, observe=False, timeout=40)
            return str((getattr(r, "result", None) or {}).get("stdout") or "") if getattr(r, "success", False) else ""
        return ""

    async def run_step(self, st: dict) -> tuple[bool, str]:
        """-> (ok, output / error text, secret values masked)."""
        kind = st["kind"]
        out, ok = "", False
        try:
            if kind == "shell":
                cmd = fill(st["command"], self.vals)
                t = int(st.get("timeout") or 300)
                res = await self.computer.execute("shell.exec", {"command": cmd, "timeout": t}, observe=False, timeout=t + 20)
                rr = getattr(res, "result", None) or {}
                code = rr.get("exit_code")
                out = (str(rr.get("stdout") or "") + ("\n" + str(rr.get("stderr")) if rr.get("stderr") else "")).strip()
                if not out and not getattr(res, "success", False):
                    out = str(getattr(res, "error", "") or "")
                ok = bool(getattr(res, "success", False)) and code in (0, None) and not FAIL_TEXT_RE.search(out) \
                    and not (st.get("fail_text") and _matches(out, st["fail_text"])) and _matches(out, st.get("expect", ""))
                if not ok and code not in (0, None):
                    out = f"(exit {code})\n{out}"
            elif kind in ("browser", "desktop"):
                action = ACTIONS[(kind, st["op"])]
                payload = {k: (fill(v, self.vals) if isinstance(v, str) else v) for k, v in st.items()
                           if k not in ("kind", "op", "expect", "role")}
                res = await self.computer.execute(action, payload, timeout=60)
                ok = bool(getattr(res, "success", False))
                out = str(getattr(res, "error", "") or "") if not ok else ""
                if ok:
                    await asyncio.sleep(float(os.environ.get("AIW_AUTOMATION_UI_PAUSE", "1.0")))
                if ok and st.get("expect"):
                    seen = await self.page_text()
                    self.screen_cache = seen
                    ok = _matches(seen, st["expect"])
                    if not ok:
                        out = f"页面里没有「{st['expect']}」"
            else:
                out = f"{st.get('tool')} 没有直接执行的办法，需要 Agent"
        except Exception as e:  # noqa: BLE001
            ok, out = False, f"{type(e).__name__}: {e}"
        return ok, scrub(out, self.secrets, self.secret_vals)

    # ------------------------------------------------------------ the repair (one model call)
    async def repair(self, plan: list[dict], i: int, error: str, earlier: list) -> tuple[Optional[list], str]:
        if self.llm is None:
            return None, "没有可用的模型"
        st = plan[i]
        screen = ""
        if st["kind"] in ("browser", "desktop"):
            screen = scrub(await self.page_text() or self.screen_cache, self.secrets, self.vals)
        allowed = set(self.vals)
        prompt = repair_prompt(self.name, plan, i, scrub(error, self.secrets, self.vals), screen, sorted(allowed),
                               self.setup, earlier)
        # every filled value (secret or the user's own inputs such as a phone number) goes back to its placeholder
        prompt = scrub(prompt, self.secrets, self.vals)
        self.prompts.append(prompt)
        try:
            llm = self.llm() if callable(self.llm) and not hasattr(self.llm, "complete") else self.llm
            raw = await asyncio.wait_for(llm.complete(REPAIR_SYSTEM, prompt, 800),
                                         float(os.environ.get("AIW_AUTOMATION_REPAIR_TIMEOUT", "60")))
        except Exception as e:  # noqa: BLE001
            return None, f"模型调用失败：{type(e).__name__}"
        return parse_repair(str(raw or ""), allowed, self.setup, st)

    # ------------------------------------------------------------ the whole plan
    async def run(self, plan: list[dict]) -> dict:
        """-> {ok, plan (with repairs), changes [{step, old, new, reason}], failed_step, error, attempts, outputs}"""
        plan = copy.deepcopy(plan)
        changes: list[dict] = []
        outputs: list[str] = []
        attempts = 0
        i = 0
        shift = 0   # steps added by repairs: step numbers in messages are the saved version's (i - shift + 1)
        while i < len(plan):
            ok, out = await self.run_step(plan[i])
            if ok:
                outputs.append(out)
                i += 1
                continue
            if _refused(out) or plan[i]["kind"] == "agent" or self.llm is None or len(changes) >= self.max_repaired:
                return {"ok": False, "plan": plan, "changes": changes, "failed_step": i - shift + 1, "error": out,
                        "attempts": attempts, "outputs": outputs}
            fixed, earlier, err = False, [], out
            for _ in range(max(0, self.tries)):
                attempts += 1
                steps, reason = await self.repair(plan, i, err, earlier)
                if not steps:
                    earlier.append({"steps": [], "result": reason})
                    err = f"{out}\n(修复：{reason})" if reason else out
                    continue
                good, outs, last = True, [], ""
                for s in steps:
                    s_ok, s_out = await self.run_step(s)
                    if _refused(s_out):   # v4.0.23 安全限制: a repair that hits a denied app ends the run
                        return {"ok": False, "plan": plan, "changes": changes, "failed_step": i - shift + 1,
                                "error": s_out, "attempts": attempts, "outputs": outputs, "refused": True}
                    outs.append(s_out)
                    last = s_out
                    if not s_ok:
                        good = False
                        break
                if good:
                    changes.append({"step": i - shift + 1, "old": plan[i], "new": steps, "reason": reason})
                    plan[i:i + 1] = steps
                    outputs.extend(outs)
                    i += len(steps)
                    shift += len(steps) - 1
                    fixed = True
                    break
                earlier.append({"steps": steps, "result": last[-300:]})
                err = last or err
            if not fixed:
                return {"ok": False, "plan": plan, "changes": changes, "failed_step": i - shift + 1, "error": out,
                        "attempts": attempts, "outputs": outputs}
        return {"ok": True, "plan": plan, "changes": changes, "failed_step": None, "error": "", "attempts": attempts,
                "outputs": outputs}
