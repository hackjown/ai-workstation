"""v4.0.0 任务变自动化 (task -> automation).

A task that worked once (「运行这个脚本」 that signed in to 中国电信 and collected 金豆) becomes something AIW does by itself:

  recipe      built from the task's successful run (every run of the task: the root and its 继续 / 修改 runs):
              the goal, the computer, the shell commands that exited 0 (the last one that runs a script is the
              replay command, `pip install …` before it is setup), the files the agent wrote, the form values the user
              filled. Secret form values never enter the recipe or a prompt: they are copied into the vault as
              `auto_<id>_<key>` and the commands keep their `{{key}}` placeholders, which the runtime fills (shell /
              type) exactly like a form the user filled in this task.
  routine     a scheduled task (routines table, cron.py syntax; default `daily 08:00` Asia/Shanghai) whose prompt says
              replay the recipe first, explore only when the replay fails. A recipe that is ONE shell command runs
              without the model (`direct`): the scheduler runs it on the computer, a clean exit is the result; a
              failure starts the normal agent task with the error.
  matching    a new task whose request matches a saved recipe (its name, its script, or most of its words) gets the
              recipe in its system prompt and the vault values for its placeholders, so it runs straight through.

How a user gets one
  script      v4.0.0: a script uploaded in the chat + 「每天 8 点运行这个脚本，自动签到」 (no earlier task): a normal agent
              task copies it to the computer, works out how to run it, asks for missing credentials (form, secret
              fields -> vault), does one trial run and then calls make_automation with the schedule from the words
              (cron.from_text). kv script_automation:<task> keeps the clean goal / name / schedule for the recipe.
  POST /api/tasks/{id}/automate {schedule?, name?, machine_id?, direct?}   (web: 设为自动化 on a finished task)
  in the task: 「把刚刚跑通的建成自动签到」 -> the agent calls make_automation (runtime tool)
  in the main chat: 「把刚才的电信签到设成每天自动」 -> make_automation (chat tool, latest succeeded task by default)
  a repeatable-looking task (签到 / 打卡 / 每日 / check-in …) that succeeded gets a 「设为自动化」 suggestion event

  GET /api/automations · PUT/DELETE /api/automations/{id} · POST /api/automations/{id}/run
  GET /api/tasks/{id}/automation (preview: the recipe this task would give, nothing saved)
AIW_AUTOMATION=0 turns matching, the suggestion and the tools off (the API still works).

v4.0.3 分步重放 + 单步修复 (idea from FreeComputerUse, MIT; see automation_steps.py)
  recipe["plan"]  the ordered steps (the replay command; browser open / click / fill and desktop type / keypress steps
              when the task had them). A plan whose steps all have a direct path replays without the model; a step
              that fails gets ONE narrow model call per attempt (AIW_AUTOMATION_REPAIR_TRIES, default 2; at most
              AIW_AUTOMATION_REPAIR_STEPS broken steps per run, default 2) with only that step, its neighbours, the
              error and the page text, never a secret value. A repaired run that succeeds is saved as the next version
              (「第 N 步失败，已自动修复并保存为 v3」 in the result and the push); a repair that fails falls back to the
              full agent task as before.
  versions    automation_versions keeps every version (newest 20); automations.version is the current one.
              GET /api/automations/{id}/versions · POST /api/automations/{id}/rollback {version}
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import time
import uuid
from types import SimpleNamespace
from typing import Optional

from . import automation_steps as ST
from . import cron

log = logging.getLogger("aiw.automation")

SCHEMA = """CREATE TABLE IF NOT EXISTS automations (id TEXT PRIMARY KEY, name TEXT, goal TEXT, keywords TEXT, recipe TEXT,
  machine_id TEXT, source_task TEXT, routine_id TEXT, direct INTEGER DEFAULT 0, enabled INTEGER DEFAULT 1,
  uses INTEGER DEFAULT 0, last_used REAL, created_at REAL, updated_at REAL)"""
VERSIONS_SCHEMA = """CREATE TABLE IF NOT EXISTS automation_versions (automation_id TEXT, version INTEGER, recipe TEXT, note TEXT,
  source TEXT, created_at REAL, PRIMARY KEY (automation_id, version))"""
DEFAULT_SCHEDULE = "daily 08:00"
MARK_RE = re.compile(r"【自动化\s+(auto-[0-9a-f]{6,16})】")
REPEAT_RE = re.compile(r"签到|打卡|每日|每天|定时|每周|领(金豆|积分|奖励|豆)|金豆|积分|check-?in|checkin|daily|\bsign(-?in)?\b|"
                       r"jindou|qiandao|自动(执行|运行)", re.I)
WANT_RE = re.compile(r"自动化|自动(签到|执行|运行|打卡|跑)|定时|每天|每日|每周|例程|routine|automat|cron|"
                     r"(建|设|做|变|弄)成.{0,6}(自动|定时)|以后.{0,6}(自动|直接)", re.I)
# commands that only look around: never the replay command
EXPLORE_RE = re.compile(r"^\s*(ls|ll|cat|head|tail|less|more|grep|rg|find|which|whereis|type|file|stat|pwd|echo|printf|"
                        r"env|printenv|tree|wc|du|df|ps|top|id|whoami|uname|date|sleep|true|history|man|test|\[|"
                        r"sed\s+-n|awk|git\s+(status|log|diff|show)|python3?\s+(-V|--version)|pip3?\s+(list|show|freeze))\b")
SETUP_RE = re.compile(r"\b(pip3?|python3?\s+-m\s+pip|uv\s+pip|npm|pnpm|yarn|apt(-get)?|brew|playwright)\s+(install|i|add|ci)\b"
                      r"|\bmkdir\b|\bchmod\b|\bgit\s+clone\b|\bvenv\b")
RUN_RE = re.compile(r"(\bpython3?\b|\bnode\b|\bbash\b|\bsh\b|\bdeno\b|\bbun\b|\bphp\b|\bruby\b|\bnpm\s+(run|start)\b|"
                    r"\bnpx\b|\buv\s+run\b|\bmake\b|(^|[\s;&|])\./[\w.-]+|\.(py|sh|js|mjs|ts)\b)")
SCRIPT_RE = re.compile(r"((?:~|\$HOME|\.{0,2})?/?[\w./~$-]*?[\w-]+\.(?:py|sh|js|mjs|ts|rb|php))\b")
CD_RE = re.compile(r"\bcd\s+([^\s;&|]+)")
SECRET_NAME_RE = re.compile(r"pass|pwd|密码|token|secret|cookie|key|口令|验证码|pin", re.I)
FAIL_TEXT_RE = ST.FAIL_TEXT_RE
STOP = set("帮我 一下 这个 那个 运行 执行 脚本 任务 请 把 给 的 了 吗 吧 run the a an this that script please do".split())
SHELL_TOOLS = ("shell", "shell.exec")
NOTE_TOOLS = {"browser_open": "url", "browser_navigate": "url", "bos_navigate": "url", "click_element": "text",
              "bos_act": "instruction", "ssh_exec": "command", "remote_exec": "command"}


def enabled() -> bool:
    return os.environ.get("AIW_AUTOMATION", "1") != "0"


def ensure_tables(store) -> None:
    store._x(SCHEMA)
    store._x(VERSIONS_SCHEMA)
    with contextlib.suppress(Exception):
        store._x("ALTER TABLE automations ADD COLUMN version INTEGER DEFAULT 1")


def norm(text: str) -> str:
    return re.sub(r"[\s\W_]+", "", (text or "").lower())


def _cjk_bigrams(text: str) -> set:
    out = set()
    for seg in re.findall(r"[\u4e00-\u9fff]{2,}", text or ""):
        out.update(seg[i:i + 2] for i in range(len(seg) - 1))
    return out


def keywords_of(*texts: str) -> list[str]:
    """Distinctive words: ascii tokens of 3+ letters (script / folder names) and Chinese phrases, generic words out."""
    out: list[str] = []
    for t in texts:
        for w in re.findall(r"[A-Za-z][\w.-]{2,}|[\u4e00-\u9fff]{2,12}", t or ""):
            w = w.strip(".-").lower()
            if w and w not in STOP and w not in out and not re.fullmatch(r"(main|run|index|app|script|home|workspace|"
                                                                           r"python3?|bash|node|py|sh|js|usr|bin)", w):
                out.append(w)
    return out[:24]


def looks_repeatable(*texts: str) -> bool:
    return any(REPEAT_RE.search(t or "") for t in texts)


def wants_automation(text: str) -> bool:
    return bool(WANT_RE.search(text or ""))


def guess_name(goal: str, result: str, script: str = "") -> str:
    for src in (goal, result):
        m = re.search(r"([\u4e00-\u9fffA-Za-z0-9]{2,12}?(?:签到|打卡))", src or "")
        if m:
            nm = re.sub(r"^(今天|已经|已|完成了?|成功|帮我|进行|自动|每天|每日|运行|执行|脚本|这个|那个|一下)+", "", m.group(1))
            if len(nm) >= 3:
                return nm
    if script:
        base = re.sub(r"\.(py|sh|js|mjs|ts)$", "", script.rstrip("/").split("/")[-1])
        folder = script.rstrip("/").split("/")[-2] if script.count("/") >= 1 else ""
        pick = folder if base in ("main", "run", "index", "app", "start", "sign") and folder else base
        if pick:
            return pick[:30]
    return re.sub(r"\s+", " ", (goal or "自动化任务").strip())[:24] or "自动化任务"


# ------------------------------------------------------------------ recipe from a task's runs
def task_runs(store, task_id: str) -> list[dict]:
    row = store.task(task_id) or {}
    root = row.get("continues") or task_id
    return store.continuations(root) or ([row] if row else [])


def _events(store, run: dict) -> list[dict]:
    sids = [r["id"] for r in store._x("SELECT id FROM sessions WHERE task_id=? ORDER BY started_at", (run["id"],))]
    if not sids and run.get("session_id"):
        sids = [run["session_id"]]
    out = []
    for sid in sids:
        out.extend(store.events(sid, limit=5000))
    return out


def form_values(store, task_ids: list[str]) -> list[dict]:
    """What the user filled in this task's forms: [{key, label, secret, value?(non-secret), vault?(secret)}]."""
    seen: dict = {}
    for tid in task_ids:
        for f in store.kv_get(f"task_form:{tid}") or []:
            seen[f["key"]] = dict(f)
    return list(seen.values())


def extract_recipe(store, task_id: str) -> dict:
    runs = task_runs(store, task_id)
    if not runs:
        raise KeyError(task_id)
    root = runs[0]
    commands: list[dict] = []
    files: list[str] = []
    notes: list[str] = []
    form_fields: dict = {}
    form_answers: dict = {}
    placeholders: set = set()
    ui: list[dict] = []   # v4.0.3: browser / desktop steps in event order (plan steps)
    seq = 0
    for run in runs:
        pending = None
        for e in _events(store, run):
            seq += 1
            d = e.get("data") or {}
            typ = e.get("type")
            if typ == "agent.decision":
                pending = {"tool": d.get("tool"), "args": d.get("args") or {}}
                continue
            if typ == "agent.input_required" and isinstance(d.get("form"), dict):
                for f in d["form"].get("fields") or []:
                    if isinstance(f, dict) and f.get("key"):
                        form_fields[f["key"]] = f
                continue
            if typ == "agent.input_answered" and d.get("answer"):
                with contextlib.suppress(ValueError, TypeError):
                    a = json.loads(d["answer"])
                    if isinstance(a, dict):
                        form_answers.update(a)
                continue
            if typ != "agent.action_result" or not pending or pending["tool"] != d.get("tool") and \
                    not (pending["tool"] in SHELL_TOOLS and d.get("tool") in SHELL_TOOLS):
                continue
            tool, args, pending = pending["tool"], pending["args"], None
            res = d.get("result") if isinstance(d.get("result"), dict) else {}
            ok = bool(d.get("success")) and res.get("exit_code") in (0, None)
            if not ok:
                continue
            if tool in SHELL_TOOLS:
                cmd = str(args.get("command") or "").strip()
                if cmd:
                    placeholders.update(re.findall(r"\{\{(\w+)\}\}", cmd))
                    commands.append({"command": cmd, "run": run["id"], "stdout": str(res.get("stdout") or "")[-300:],
                                     "seq": seq})
            elif tool in ("files_write", "files_patch", "write_file") and args.get("path"):
                p = str(args["path"])
                if p not in files:
                    files.append(p)
            else:
                if tool == "type" and "{{" in str(args.get("text") or ""):
                    placeholders.update(re.findall(r"\{\{(\w+)\}\}", str(args.get("text"))))
                    notes.append(f"type {args.get('text')}")
                elif tool in NOTE_TOOLS and args.get(NOTE_TOOLS[tool]):
                    notes.append(f"{tool} {str(args.get(NOTE_TOOLS[tool]))[:160]}")
                st = ST.ui_step(tool, args)
                if st:
                    placeholders.update(ST.placeholders_of([st]))
                    ui.append({"step": st, "seq": seq})
    run_cmd, setup = None, []
    for c in reversed(commands):
        cmd = c["command"]
        if EXPLORE_RE.match(cmd) or (SETUP_RE.search(cmd) and not RUN_RE.search(SETUP_RE.sub("", cmd))):
            continue
        if RUN_RE.search(cmd):
            run_cmd = c
            break
    if run_cmd is None:   # no script run: the last command that did something
        run_cmd = next((c for c in reversed(commands) if not EXPLORE_RE.match(c["command"])
                        and not SETUP_RE.search(c["command"])), None)
    if run_cmd is not None:
        idx = commands.index(run_cmd)
        setup = [c["command"] for c in commands[:idx] if SETUP_RE.search(c["command"]) and not EXPLORE_RE.match(c["command"])]
    script = ""
    workdir = ""
    if run_cmd is not None:
        m = SCRIPT_RE.search(run_cmd["command"])
        script = m.group(1) if m else ""
        m = CD_RE.search(run_cmd["command"])
        workdir = m.group(1) if m else ""
        if not workdir:   # a bare `python3 main.py` after a separate `cd` (each shell call starts fresh, so keep it)
            for c in reversed(commands[:commands.index(run_cmd)]):
                m = CD_RE.search(c["command"])
                if m:
                    workdir = m.group(1)
                    break
    # form values: what the vault captured at answer time (sessions.ask), else what the events show (non-secret only)
    fv = form_values(store, [r["id"] for r in runs])
    have = {f["key"] for f in fv}
    for k, f in form_fields.items():
        if k in have:
            continue
        secret = bool(f.get("secret")) or f.get("type") == "password" or bool(SECRET_NAME_RE.search(k))
        v = form_answers.get(k)
        fv.append({"key": k, "label": f.get("label") or k, "secret": secret,
                   **({} if secret or v in (None, "", "••••") else {"value": str(v)}), "missing": secret})
    last = runs[-1]
    result = next((r.get("result") for r in reversed(runs) if r.get("status") == "succeeded" and r.get("result")), "") or ""
    goal = (root.get("prompt") or "").strip()
    spath = script if "/" in script else (f"{workdir.rstrip('/')}/{script}" if workdir and script else (script or workdir))
    name = guess_name(goal, result, spath)
    recipe = {
        "format": 2, "goal": goal[:1500], "name": name, "machine_id": last.get("machine_id") or root.get("machine_id"),
        "source_task": root["id"], "status": last.get("status"), "result": result[:600],
        "run": run_cmd["command"] if run_cmd else "", "workdir": workdir, "script": script, "setup": setup[-4:],
        "commands": [c["command"] for c in commands if not EXPLORE_RE.match(c["command"])][-8:],
        "files": files[-10:], "steps": notes[-12:],
        "inputs": {f["key"]: f["value"] for f in fv if not f.get("secret") and f.get("value") not in (None, "")},
        "secret_fields": [{"key": f["key"], "label": f.get("label") or f["key"], "vault": f.get("vault") or "",
                           "missing": bool(f.get("missing") or not f.get("vault"))} for f in fv if f.get("secret")],
        "placeholders": sorted(placeholders),
    }
    recipe["plan"] = ST.build_plan(run_cmd, ui)
    if _is_phone(recipe["machine_id"]):   # v4.0.22: an iPhone task -> phone steps (device_ui_* calls, taps by label)
        from . import phone_steps as _ps
        phone_plan = _ps.plan_from_events([e for run in runs for e in _events(store, run)])
        if phone_plan:
            recipe["plan"], recipe["kind"] = phone_plan, "phone"
    recipe["direct"] = ST.directly_runnable(
        recipe["plan"], {f["key"] for f in recipe["secret_fields"] if not f["missing"]} | set(recipe["inputs"]))
    recipe["keywords"] = keywords_of(name, script, workdir, goal if len(norm(goal)) >= 6 else "")
    return recipe


def _is_phone(mid) -> bool:
    return str(mid or "").startswith("iphone:") and len(str(mid)) > 7


def recipe_text(recipe: dict, aid: str = "", for_routine: bool = False) -> str:
    """The replay instructions a task gets. Placeholders only: never a secret value."""
    lines = []
    head = f"【自动化 {aid}】" if aid else ""
    if for_routine:
        lines.append(f"{head}定时执行「{recipe.get('name')}」。原始任务：{recipe.get('goal') or '(无)'}")
    else:
        lines.append(f"SAVED AUTOMATION {head}「{recipe.get('name')}」matches this request. It ran successfully before; "
                     f"original request: {recipe.get('goal')!r}.")
    lines.append("先直接重放下面跑通过的做法，一次跑完，不要重新探索；只有重放失败（非 0 退出、报错、结果不对）时才看错误、修好再做。"
                 if for_routine else
                 "REPLAY IT FIRST, straight through: run the command below with shell exactly as written (no exploring, "
                 "no re-reading the code). Only when the replay fails (non-zero exit, an error, a wrong result) read the "
                 "error, fix it and continue as usual; after a fix, call make_automation to update the recipe.")
    if recipe.get("setup"):
        lines.append("依赖缺失时先跑（平时不用）：" + " ; ".join(recipe["setup"]))
    plan = ST.plan_of(recipe)
    if len(plan) > 1 or (plan and plan[0]["kind"] != "shell"):   # v4.0.3: the ordered steps
        lines.append("按顺序的步骤：" + " → ".join(f"{i + 1}. {ST.describe(st)}" for i, st in enumerate(plan[:15])))
    if recipe.get("run"):
        lines.append(f"重放命令（shell）：{recipe['run']}")
    elif recipe.get("commands"):
        lines.append("跑通过的命令：" + " ; ".join(recipe["commands"][-4:]))
    if recipe.get("steps"):
        lines.append("当时的其它操作：" + " | ".join(recipe["steps"][-8:]))
    if recipe.get("files"):
        lines.append("依赖的文件：" + ", ".join(recipe["files"][-6:]))
    if recipe.get("inputs"):
        lines.append("用户填过的资料：" + "; ".join(f"{k}={v}" for k, v in recipe["inputs"].items()))
    sec = [f for f in recipe.get("secret_fields") or [] if not f.get("missing")]
    if sec:
        lines.append("保密字段已在保险箱，命令或输入里原样写 " + "、".join("{{" + f["key"] + "}}" for f in sec)
                     + "，执行时自动填入；不要向用户再要这些值，也不要把它们打印出来。")
    miss = [f for f in recipe.get("secret_fields") or [] if f.get("missing")]
    if miss:
        lines.append("这些保密字段没有存下来，需要时用 ask_user 表单（secret）再问一次：" + "、".join(f["label"] for f in miss))
    if recipe.get("result"):
        lines.append(f"上次成功的结果：{recipe['result'][:200]}")
    if for_routine:
        lines.append("最后用一句话报告这次的结果（成功 / 今天已做过 / 失败原因）。")
    return "\n".join(lines)



# ------------------------------------------------------------------ v4.0.0: a script uploaded in the chat
SCRIPT_MARK = "把用户在聊天里上传的脚本设成自动化"   # the setup task's prompt: never matched against saved recipes
SCRIPT_EXT_RE = re.compile(r"\.(py|sh|bash|zsh|js|mjs|cjs|ts|rb|php|pl|ps1|bat|cmd|command|lua|go)$", re.I)
SCRIPT_WANT_RE = re.compile(r"自动化|定时|自动(签到|执行|运行|打卡|跑|领)|例程|routine|automat|\bcron\b|"
                            r"(建|设|做|变|弄)成.{0,6}(自动|定时)", re.I)
SCRIPT_NOT_RE = re.compile(r"(为什么|怎么|是不是).{0,8}(报错|失败|出错|不行)|帮我(看看|改|修)|解释|什么意思|总结|翻译|review", re.I)


def is_script(att: dict) -> bool:
    n = str(att.get("name") or att.get("vm_path") or att.get("artifact") or att.get("path") or "")
    return bool(SCRIPT_EXT_RE.search(n.strip()))


def schedule_of(value: Optional[str], words: str = "") -> Optional[str]:
    """A schedule the model or the user gave: as is when it is valid ('daily 08:00', 'every 2h', cron), else read from
    words (「每天 8 点」); None when neither says one. 'none' / '' pass through (recipe only)."""
    v = str(value or "").strip()
    if value is not None and v.lower() in ("", "none", "off", "no", "不定时"):
        return v
    if v:
        with contextlib.suppress(ValueError, IndexError):
            return cron.validate(v)
        got = cron.from_text(v, default_daily=True)
        if got:
            return got
        raise ValueError(f"看不懂这个时间：{v}（可以写「每天 8 点」、'daily 08:00'、'every 2h' 或 cron）")
    return cron.from_text(words, default_daily=True) if words else None


def wants_script_automation(text: str, attachments: Optional[list]) -> bool:
    """「每天 8 点运行这个脚本，自动签到」 + an uploaded .py/.sh/...: set it up as an automation (not a one-off run)."""
    t = (text or "").strip()
    if not t or not attachments or not enabled() or os.environ.get("AIW_SCRIPT_AUTOMATION", "1") == "0":
        return False
    if not any(isinstance(a, dict) and is_script(a) for a in attachments):
        return False
    if SCRIPT_NOT_RE.search(t) and not SCRIPT_WANT_RE.search(t):
        return False
    return bool(SCRIPT_WANT_RE.search(t) or cron.from_text(t))


def script_name(words: str, filename: str, name: Optional[str] = None) -> str:
    if name and str(name).strip():
        return str(name).strip()[:40]
    m = re.search(r"签到|打卡|领(金豆|积分|奖励|豆)|金豆|积分|备份|同步|提醒|抢购|上报|巡检", words or "")
    return (f"{m.group(0)}（{filename}）" if m else f"定时运行 {filename}")[:40]


def script_task_prompt(name: str, schedule: str, vm_path: str, filename: str, words: str = "", args: str = "") -> str:
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", os.path.splitext(filename)[0]).strip("-").lower()[:30] or "script"
    when = cron.describe(schedule)
    lines = [
        f"{SCRIPT_MARK}「{name}」：{when}（北京时间，schedule={schedule!r}）自动运行。",
        f"脚本（已放到这台电脑上）：{vm_path}",
    ]
    if words:
        lines.append(f"用户原话：{words.strip()[:500]}")
    if args:
        lines.append(f"运行参数：{str(args).strip()[:300]}")
    lines += [
        "步骤：",
        f"1. 把脚本复制到固定目录 ~/workspace/automations/{slug}/（不要直接用 uploads 里的路径），读一遍脚本，判断怎么运行："
        "解释器（python3 / node / bash …）和依赖（import、requirements.txt、package.json）；缺依赖就先装"
        "（pip install --user / npm install …）。",
        "2. 脚本要的账号、密码、token、cookie 等：先看它从哪里读（环境变量、命令行参数、配置文件）。缺的用 ask_user 表单一次问齐"
        "（fields，密码 / token / cookie 设 secret: true）。保密值在命令里只写 {{key}}，例如 "
        f"`cd ~/workspace/automations/{slug} && PHONE={{{{phone}}}} PASSWORD={{{{password}}}} python3 {filename}`，"
        "执行时会自动填入；不要把真实值写进文件，也不要打印出来。",
        "3. 试运行一次：用一条完整的 shell 命令（cd 到目录 && 环境变量 / 参数 && 运行脚本），这条命令就是以后定时重放的命令。"
        "看输出判断是不是真的成功；没成功就按输出找原因（装依赖、换参数、再问用户）再跑，直到跑通。",
        f"4. 跑通后调用 make_automation(name={name!r}, schedule={schedule!r})，把这个做法设成定时自动化。不要用系统 crontab / 计划任务。",
        f"5. 最后一句话告诉用户：试运行的结果，以及已设为{when}自动运行。实在跑不通就说明原因和需要用户做什么，不要调用 make_automation。",
    ]
    return "\n".join(lines)


# ------------------------------------------------------------------ the engine
class Automation:
    def __init__(self, store, sessions, scheduler=None, secrets=None, notifier=None):
        self.store, self.sessions, self.scheduler = store, sessions, scheduler
        self.secrets = secrets if secrets is not None else getattr(sessions, "secrets", None)
        self.notifier = notifier
        self.chat = None
        self.llm = None   # v4.0.3: () -> router with .complete(system, user, max_tokens), for the one-step repair
        ensure_tables(store)
        with contextlib.suppress(Exception):
            store._x("ALTER TABLE routines ADD COLUMN automation_id TEXT")
        with contextlib.suppress(Exception):   # automations saved before v4.0.3: their recipe is v1
            for r in store._x("SELECT a.id, a.recipe, a.created_at FROM automations a WHERE NOT EXISTS "
                              "(SELECT 1 FROM automation_versions v WHERE v.automation_id=a.id)"):
                store._x("INSERT OR IGNORE INTO automation_versions (automation_id, version, recipe, note, source, created_at)"
                         " VALUES (?,?,?,?,?,?)", (r["id"], 1, r["recipe"], "最初的配方", "task", r.get("created_at") or time.time()))
                store._x("UPDATE automations SET version=1 WHERE id=?", (r["id"],))

    # ------------------------------------------------------------ rows
    def _row(self, r: Optional[dict]) -> Optional[dict]:
        if not r:
            return None
        out = dict(r)
        with contextlib.suppress(Exception):
            out["recipe"] = json.loads(r.get("recipe") or "{}")
        with contextlib.suppress(Exception):
            out["keywords"] = json.loads(r.get("keywords") or "[]")
        out["direct"] = bool(r.get("direct"))
        out["version"] = int(r.get("version") or 1)
        out["enabled"] = bool(r.get("enabled"))
        out["routine"] = self.store.get("routines", r["routine_id"]) if r.get("routine_id") else None
        return out

    def list(self) -> list[dict]:
        return [self._row(r) for r in self.store.all("automations", order="created_at DESC")]

    def get(self, aid: str) -> Optional[dict]:
        return self._row(self.store.get("automations", aid))

    def for_task(self, task_id: str) -> Optional[dict]:
        runs = task_runs(self.store, task_id)
        root = runs[0]["id"] if runs else task_id
        r = self.store._x("SELECT * FROM automations WHERE source_task=? ORDER BY created_at DESC LIMIT 1", (root,))
        return self._row(r[0]) if r else None

    # ------------------------------------------------------------ create
    def create_from_task(self, task_id: str, schedule: Optional[str] = None, name: Optional[str] = None,
                         machine_id: Optional[str] = None, direct: Optional[bool] = None,
                         live_secrets: Optional[dict] = None) -> dict:
        """-> {automation, routine, warnings}. schedule '' / 'none' = recipe only (matching, no routine).
        live_secrets: the running task's form values ({key: value}) when the tool is called inside the task."""
        recipe = extract_recipe(self.store, task_id)
        spec = self.store.kv_get(f"script_automation:{recipe['source_task']}") or {}
        if spec:   # v4.0.0: set up from a script uploaded in the chat: the user's goal, not the setup instructions
            recipe["goal"] = str(spec.get("goal") or recipe["goal"])[:1500]
            name = name or spec.get("name")
            recipe["keywords"] = keywords_of(spec.get("name") or "", recipe.get("script") or "", spec.get("filename") or "")
        schedule = schedule_of(schedule)
        if schedule is None and spec.get("schedule") and not self.for_task(task_id):
            schedule = spec["schedule"]
        warnings = []
        if recipe.get("status") != "succeeded" and not live_secrets:
            warnings.append("这个任务最后一次没有成功，配方取自其中跑通（exit 0）的命令")
        if not recipe.get("run") and not recipe.get("commands") and recipe.get("kind") != "phone":
            warnings.append("任务里没有跑通的 shell 命令：自动化会按原始目标重新做，不能直接重放")
        old = self.for_task(task_id)
        if not name and old and old.get("name"):   # a re-run of 设为自动化 keeps the name the user gave
            name = old["name"]
        if name:
            recipe["name"] = str(name).strip()[:40]
            recipe["keywords"] = keywords_of(recipe["name"], *recipe["keywords"])
        if machine_id:
            recipe["machine_id"] = machine_id
        aid = old["id"] if old else f"auto-{uuid.uuid4().hex[:8]}"
        # secrets: task vault copies (captured when the form was answered) -> automation-owned names
        live_secrets = dict(live_secrets or {})
        for f in recipe["secret_fields"]:
            val = live_secrets.get(f["key"])
            if val is None and f.get("vault") and self.secrets is not None:
                with contextlib.suppress(Exception):
                    val = self.secrets.get(f["vault"])
            if val and self.secrets is not None:
                vname = f"auto_{aid.replace('-', '_')}_{f['key']}"
                self.secrets.put(vname, val)
                f.update(vault=vname, missing=False)
            else:
                f.update(vault="", missing=True)
                warnings.append(f"保密字段「{f['label']}」没有存下来，第一次自动执行时会再问你")
        for k in [k for k in live_secrets if k not in {f["key"] for f in recipe["secret_fields"]}
                  and k in recipe["placeholders"]]:
            if self.secrets is not None and live_secrets[k]:
                vname = f"auto_{aid.replace('-', '_')}_{k}"
                self.secrets.put(vname, live_secrets[k])
                recipe["secret_fields"].append({"key": k, "label": k, "vault": vname, "missing": False})
        have = {f["key"] for f in recipe["secret_fields"] if not f.get("missing")} | set(recipe["inputs"])
        recipe["direct"] = ST.directly_runnable(ST.plan_of(recipe), have)
        is_direct = recipe["direct"] if direct is None else (bool(direct) and recipe["direct"])
        now = time.time()
        fields = dict(name=recipe["name"], goal=recipe["goal"], keywords=json.dumps(recipe["keywords"], ensure_ascii=False),
                      recipe=json.dumps(recipe, ensure_ascii=False), machine_id=recipe["machine_id"],
                      source_task=recipe["source_task"], direct=1 if is_direct else 0, updated_at=now)
        if old:
            self.store.update("automations", aid, **fields)
        else:
            self.store.insert("automations", {"id": aid, "enabled": 1, "uses": 0, **fields})
        self._add_version(aid, recipe, "从跑通的任务建立" if not old else "从任务重新生成（修好后更新）", "task")
        routine = self._ensure_routine(aid, recipe, schedule, old)
        return {"automation": self.get(aid), "routine": routine, "warnings": warnings}

    def _ensure_routine(self, aid: str, recipe: dict, schedule: Optional[str], old: Optional[dict]) -> Optional[dict]:
        rid = (old or {}).get("routine_id")
        sched = (schedule if schedule is not None else ((old or {}).get("routine") or {}).get("schedule") or DEFAULT_SCHEDULE)
        sched = str(sched or "").strip()
        if sched.lower() in ("", "none", "off", "no", "不定时"):
            if rid:
                self.store.delete("routines", rid)
                self.store.update("automations", aid, routine_id=None)
            return None
        cron.validate(sched)
        fields = {"name": f"自动化：{recipe['name']}", "prompt": recipe_text(recipe, aid, for_routine=True),
                  "schedule": sched, "machine_id": recipe.get("machine_id"), "enabled": 1,
                  "next_run": cron.next_run(sched, time.time()), "automation_id": aid}
        if rid and self.store.get("routines", rid):
            self.store.update("routines", rid, **fields)
        else:
            rid = self.store.insert("routines", fields)["id"]
            self.store.update("automations", aid, routine_id=rid)
        return self.store.get("routines", rid)

    def edit(self, aid: str, body: dict) -> Optional[dict]:
        a = self.get(aid)
        if not a:
            return None
        fields = {"updated_at": time.time()}
        if "name" in body and str(body["name"] or "").strip():
            fields["name"] = str(body["name"]).strip()[:40]
            a["recipe"]["name"] = fields["name"]
        if "keywords" in body:
            kw = body["keywords"] if isinstance(body["keywords"], list) else re.split(r"[,，\s]+", str(body["keywords"] or ""))
            fields["keywords"] = json.dumps([str(k).strip().lower() for k in kw if str(k).strip()][:24], ensure_ascii=False)
        if "enabled" in body:
            fields["enabled"] = 1 if body["enabled"] else 0
        if "direct" in body:
            fields["direct"] = 1 if (body["direct"] and a["recipe"].get("direct")) else 0
        fields["recipe"] = json.dumps(a["recipe"], ensure_ascii=False)
        self.store.update("automations", aid, **fields)
        if "schedule" in body:
            self._ensure_routine(aid, a["recipe"], schedule_of(body.get("schedule")), a)
        elif a.get("routine_id") and ("name" in body or "enabled" in body):
            r = self.store.get("routines", a["routine_id"])
            if r:
                en = 1 if fields.get("enabled", 1) else 0
                self.store.update("routines", r["id"], name=f"自动化：{a['recipe']['name']}",
                                  prompt=recipe_text(a["recipe"], aid, for_routine=True), enabled=en,
                                  next_run=cron.next_run(r["schedule"], time.time()) if en else None)
        return self.get(aid)

    def delete(self, aid: str) -> None:
        a = self.get(aid)
        if not a:
            return
        if a.get("routine_id"):
            self.store.delete("routines", a["routine_id"])
        for f in (a.get("recipe") or {}).get("secret_fields") or []:
            if f.get("vault", "").startswith("auto_") and self.secrets is not None:
                with contextlib.suppress(Exception):
                    self.secrets.delete(f["vault"])
        self.store.delete("automations", aid)
        self.store._x("DELETE FROM automation_versions WHERE automation_id=?", (aid,))

    # ------------------------------------------------------------ matching a new request
    def match(self, prompt: str) -> Optional[dict]:
        """The saved automation this request is (a routine's marker, its name, its script, most of its words), or None."""
        text = prompt or ""
        m = MARK_RE.search(text)
        if m:
            a = self.get(m.group(1))
            return a if a and a.get("enabled") else None
        if not enabled() or SCRIPT_MARK in text:
            return None
        n = norm(text)
        if len(n) < 2:
            return None
        best, score = None, 0.0
        for row in self.store.all("automations", "enabled=1", order="updated_at DESC", limit=100):
            a = self._row(row)
            rec = a.get("recipe") or {}
            s = 0.0
            g = norm(rec.get("goal") or "")
            generic = len(g) < 8 or not [w for w in keywords_of(rec.get("goal") or "") if w not in STOP]
            if g and g == n and not generic:
                s = 1.0
            nm = norm(a.get("name") or "")
            if nm and len(nm) >= 3 and nm in n:
                s = max(s, 0.95)
            for tok in (rec.get("script") or "", (rec.get("workdir") or "").rstrip("/").split("/")[-1]):
                base = tok.rstrip("/").split("/")[-1].lower()
                if len(base) >= 5 and base not in ("main.py", "run.py", "index.js", "app.py") and base in text.lower():
                    s = max(s, 0.9)
            bg = _cjk_bigrams(a.get("name") or "")
            if len(bg) >= 2:
                hit = len(bg & _cjk_bigrams(text)) / len(bg)
                if hit >= 0.6:
                    s = max(s, 0.6 + 0.3 * hit)
            kws = [k for k in (a.get("keywords") or []) if len(k) >= 2]
            hits = [k for k in kws if k in text.lower()]
            if len(hits) >= 2 and len(hits) / max(1, len(kws)) >= 0.4:
                s = max(s, 0.65)
            if s > score:
                best, score = a, s
        return best if score >= 0.6 else None

    def vault_values(self, a: dict) -> dict:
        out = {}
        for f in (a.get("recipe") or {}).get("secret_fields") or []:
            if f.get("vault") and not f.get("missing") and self.secrets is not None:
                with contextlib.suppress(Exception):
                    v = self.secrets.get(f["vault"])
                    if v:
                        out[f["key"]] = v
        return out

    def for_new_task(self, task) -> tuple[str, dict]:
        """-> (system_extra block, {placeholder: value}) for a task about to start; ('', {}) when nothing matches."""
        if getattr(task, "source", "") in ("dispatch",):
            return "", {}
        try:
            a = self.match(task.prompt or "")
        except Exception as e:  # noqa: BLE001
            log.warning("automation match: %s", e)
            return "", {}
        if not a or a.get("source_task") == task.id:
            return "", {}
        rec = a.get("recipe") or {}
        if rec.get("source_task") and (self.store.task(task.id) or {}).get("continues") == rec["source_task"]:
            return "", {}   # a 继续 run of the very task the recipe came from
        self.store.update("automations", a["id"], uses=int(a.get("uses") or 0) + 1, last_used=time.time())
        self.store.kv_set(f"task_automation:{task.id}", a["id"])
        block = "\n" + recipe_text(rec, a["id"])
        if rec.get("machine_id") and rec["machine_id"] != task.machine_id:
            block += (f"\nNOTE: the recipe ran on computer {rec['machine_id']}, this task runs on {task.machine_id}: "
                      "check the script exists here first (ls); if it does not, do the task the usual way.")
        return block, self.vault_values(a)

    # ------------------------------------------------------------ v4.0.3: versions
    def _add_version(self, aid: str, recipe: dict, note: str, source: str) -> int:
        """Save recipe as the next version of aid and make it current. -> the new version number."""
        r = self.store._x("SELECT MAX(version) AS v FROM automation_versions WHERE automation_id=?", (aid,))
        v = int((r[0].get("v") if r else 0) or 0) + 1
        body = json.dumps(recipe, ensure_ascii=False)
        self.store._x("INSERT INTO automation_versions (automation_id, version, recipe, note, source, created_at) "
                      "VALUES (?,?,?,?,?,?)", (aid, v, body, (note or "")[:1000], source, time.time()))
        self.store.update("automations", aid, version=v, recipe=body, updated_at=time.time())
        keep = int(os.environ.get("AIW_AUTOMATION_KEEP_VERSIONS", "20") or 20)
        if keep > 0:
            self.store._x("DELETE FROM automation_versions WHERE automation_id=? AND version<=? AND version<>?",
                          (aid, v - keep, v))
        return v

    def versions(self, aid: str) -> Optional[dict]:
        a = self.get(aid)
        if not a:
            return None
        out = []
        for r in self.store._x("SELECT * FROM automation_versions WHERE automation_id=? ORDER BY version DESC", (aid,)):
            rec = {}
            with contextlib.suppress(Exception):
                rec = json.loads(r.get("recipe") or "{}")
            plan = ST.plan_of(rec)
            out.append({"version": r["version"], "note": r.get("note") or "", "source": r.get("source") or "",
                        "created_at": r.get("created_at"), "current": r["version"] == a["version"],
                        "run": rec.get("run") or "", "steps": [ST.describe(st) for st in plan], "plan": plan})
        return {"id": aid, "name": a.get("name"), "current": a["version"], "versions": out}

    def rollback(self, aid: str, version: int) -> Optional[dict]:
        """Make an older (or newer) saved version current again; every version stays in the history."""
        a = self.get(aid)
        if not a:
            return None
        r = self.store._x("SELECT * FROM automation_versions WHERE automation_id=? AND version=?", (aid, int(version)))
        if not r:
            raise ValueError(f"没有 v{version}")
        rec = json.loads(r[0].get("recipe") or "{}")
        rec["name"] = a.get("name") or rec.get("name")
        have = {f["key"] for f in rec.get("secret_fields") or [] if not f.get("missing")} | set(rec.get("inputs") or {})
        rec["direct"] = ST.directly_runnable(ST.plan_of(rec), have)
        self.store.update("automations", aid, recipe=json.dumps(rec, ensure_ascii=False), version=int(version),
                          direct=1 if rec["direct"] else 0, updated_at=time.time())
        self._sync_routine(aid, rec)
        return self.get(aid)

    def _sync_routine(self, aid: str, rec: dict) -> None:
        a = self.store.get("automations", aid) or {}
        if a.get("routine_id") and self.store.get("routines", a["routine_id"]):
            self.store.update("routines", a["routine_id"], prompt=recipe_text(rec, aid, for_routine=True))

    # ------------------------------------------------------------ the routine run: direct (no model) or agent
    async def fire(self, r: dict) -> Optional[dict]:
        """Scheduler hook for a routine made here. A direct recipe replays its steps on the computer in order (no model);
        a step that fails gets one narrow model call per repair attempt (v4.0.3) and a run that then succeeds is saved
        as a new version. None = run the routine the normal way (agent task)."""
        a = self.get(r.get("automation_id") or "")
        if not a or not a.get("direct") or not a.get("enabled"):
            return None
        rec = a.get("recipe") or {}
        plan = ST.plan_of(rec)
        if not plan:
            return None
        if any(st.get("kind") == "phone" for st in plan):   # v4.0.22 手机定时操作: replay on the iPhone (phone_schedule.py)
            from . import phone_schedule as _psch
            return await _psch.fire_recipe(self, a, r)
        secret_vals = self.vault_values(a)
        vals = {**{k: str(v) for k, v in (rec.get("inputs") or {}).items()}, **secret_vals}
        if not ST.placeholders_of(plan) <= set(vals) or not ST.directly_runnable(plan, set(vals)):
            return None
        mid = r.get("machine_id") or a.get("machine_id")
        if any(st["kind"] != "shell" for st in plan):
            busy = getattr(self.sessions, "busy_session", None)
            with contextlib.suppress(Exception):
                if busy is not None and busy(mid):
                    return None   # the computer's screen is in use: the agent task queues behind it
        from agent_runtime import redact as _rd
        secrets_v = list(secret_vals.values())
        rp = None
        try:
            cloud = getattr(self.sessions, "cloud", None)
            if cloud and cloud.is_cloud(mid):
                await cloud.wake(mid)
            comp = self.sessions.computer(mid)
            rp = ST.Replayer(comp, vals, secret_vals, llm=self.llm, name=a.get("name") or "", setup=rec.get("setup"))
            out = await rp.run(plan)
        except Exception as e:  # noqa: BLE001
            out = {"ok": False, "plan": plan, "changes": [], "failed_step": 1, "error": f"{type(e).__name__}: {e}",
                   "attempts": 0, "outputs": []}
        self.last_replay = {"result": out, "prompts": list(rp.prompts) if rp else []}
        ok = bool(out.get("ok"))
        raw = (out.get("outputs") or [""])[-1] if ok else out.get("error") or ""
        raw = _rd.mask(str(raw or ""), secrets_v)
        tail = "\n".join([ln for ln in raw.splitlines() if ln.strip()][-6:])[-800:]
        self.store.update("automations", a["id"], uses=int(a.get("uses") or 0) + 1, last_used=time.time())
        if not ok:   # the agent does it this time, with the error in hand
            n = int(out.get("failed_step") or 1)
            cur = ST.plan_of({"plan": out.get("plan")}) or plan
            idx = min(len(cur) - 1, max(0, n - 1 + sum(len(c["new"]) - 1 for c in out.get("changes") or [])))
            what = ST.describe(cur[idx]) if cur else ""
            tried = f"自动修复试了 {out['attempts']} 次没有成功。" if out.get("attempts") else ""
            prompt = (r["prompt"] + f"\n\n直接重放刚刚失败了（第 {n} 步：{what}）：\n{tail or '(没有输出)'}\n{tried}"
                      "看错误修好后再完成任务；修好后调用 make_automation 更新配方。")
            res = await self.sessions.submit(prompt, mid or None, thread_id=r.get("thread_id"), source="routine",
                                             title=f"⏰ {r['name']}")
            if r.get("id"):
                self.store.update("routines", r["id"], last_task_id=res["task"]["id"], thread_id=res["task"]["thread_id"])
            return {**res, "direct": False, "replay_error": tail, "failed_step": n}
        repaired = ""
        version = a.get("version") or 1
        if out.get("changes"):   # the run went through only because a step was repaired: save it as the next version
            new = json.loads(json.dumps(rec))
            new["plan"] = out["plan"]
            run_st = next((st for st in out["plan"] if st.get("role") == "run"), None) or \
                next((st for st in reversed(out["plan"]) if st["kind"] == "shell"), None)
            if run_st and rec.get("run"):
                new["run"] = run_st["command"]
            note = "；".join(f"第 {c['step']} 步：{ST.describe(c['old'])} → {' + '.join(ST.describe(x) for x in c['new'])}"
                            + (f"（{c['reason']}）" if c.get("reason") else "") for c in out["changes"])
            version = self._add_version(a["id"], new, note, "repair")
            self._sync_routine(a["id"], new)
            nums = "、".join(str(c["step"]) for c in out["changes"])
            repaired = f"第 {nums} 步失败，已自动修复并保存为 v{version}"
            log.info("automation %s repaired: %s", a["id"], note)
        tid = r.get("thread_id")
        if not tid or not self.store.thread(tid):
            tid = self.store.create_thread(f"⏰ {r['name']}")["id"]
        task_id = f"task-{uuid.uuid4().hex[:12]}"
        head = f"✅ {a['name']}：{repaired}" if repaired else f"✅ {a['name']}：直接重放成功（没有用模型）"
        result = f"{head}\n{tail}".strip()
        self.store.create_task({"id": task_id, "prompt": r["prompt"], "machine_id": mid or "", "status": "succeeded",
                                "thread_id": tid, "source": "routine"})
        self.store.update_task(task_id, "succeeded", result)
        self.store.kv_set(f"task_automation:{task_id}", a["id"])
        if repaired:
            self.store.kv_set(f"automation_repair:{task_id}", {"automation_id": a["id"], "version": version,
                                                               "changes": out["changes"], "text": repaired})
        if r.get("id"):
            self.store.update("routines", r["id"], last_task_id=task_id, thread_id=tid)
        with contextlib.suppress(Exception):
            if self.notifier is not None:
                await self.notifier.notify("done", f"自动化完成：{a['name']}", repaired or tail[:300] or "成功")
        with contextlib.suppress(Exception):
            if self.chat is not None and os.environ.get("AIW_ROUTINE_TO_CHAT", "1") != "0":
                await self.chat.post_routine_result(SimpleNamespace(id=task_id, thread_id=tid, prompt=r["prompt"],
                                                                    source="routine"),
                                                    {"status": "succeeded", "result": result, "files": []})
        with contextlib.suppress(Exception):
            await self.sessions._event_all({"kind": "task", "task": self.store.task(task_id)})
        return {"task": self.store.task(task_id), "thread_id": tid, "direct": True, "queued": False, "session_id": None,
                "repaired": repaired, "version": version}

    # ------------------------------------------------------------ tools
    def task_tool(self, task, live=None):
        """make_automation inside a task: builds the automation from THIS task's runs (the root and its 继续 runs)."""
        schema = {"name": "make_automation",
                  "description": ("把这个任务里刚刚跑通的做法存成自动化（例：用户说「把刚刚跑通的建成自动签到」「以后每天自动跑」）。"
                                  "AIW 从本任务成功的命令（exit 0）、写过的脚本、用户填过的表单生成配方；表单里的密码等保密值存进保险箱，"
                                  "不会出现在配方里。默认每天 08:00（北京时间）自动执行；schedule 用 'daily 08:00' / cron / 'every 2h'，"
                                  "'none' 表示只存配方（以后同样的任务直接重放）。先确认任务确实跑通了再调用。"),
                  "parameters": {"type": "object", "properties": {
                      "name": {"type": "string", "description": "短名字，如「电信金豆签到」"},
                      "schedule": {"type": "string", "description": "默认 daily 08:00"}}}}

        async def call(a: dict) -> str:
            a = a or {}
            loop = getattr(live, "loop", None) if live is not None else None
            sec = dict(getattr(loop, "_secrets", {}) or {})
            try:
                out = self.create_from_task(task.id, schedule=a.get("schedule"), name=a.get("name"), live_secrets=sec)
            except ValueError as e:
                return f"没有建成：{e}"
            except Exception as e:  # noqa: BLE001
                return f"没有建成：{type(e).__name__}: {e}"
            return summary_line(out)
        return schema, call

    def chat_tool(self):
        schema = {"name": "make_automation",
                  "description": ("建自动化（定时自动执行，例如自动签到）。两种用法："
                                  "①把用户做过、已经跑通的任务变成自动化：task_id 不填 = 最近一个成功的任务；"
                                  "②用户在聊天里上传了脚本并说「每天 8 点运行这个脚本，自动签到」：填 file（附件文件名）和 schedule，"
                                  "AIW 会开一个任务把脚本放到电脑上、装依赖、缺账号密码时弹表单问、试运行一次，跑通后按 schedule 定时运行。"
                                  "保密值进保险箱。schedule 可写用户原话里的时间（「每天 8 点」「每 2 小时」）、'daily 08:00'、'every 2h' 或 cron；"
                                  "不填默认每天 08:00（北京时间）；'none' 只存配方。"),
                  "parameters": {"type": "object", "properties": {
                      "task_id": {"type": "string"}, "name": {"type": "string", "description": "短名字，如「电信金豆签到」"},
                      "schedule": {"type": "string"},
                      "query": {"type": "string", "description": "按任务内容找（不填 task_id 时）"},
                      "file": {"type": "string", "description": "用户在聊天里上传的脚本（文件名）；不填时用用户这条消息带的脚本附件"},
                      "args": {"type": "string", "description": "运行脚本时要带的参数（可选）"},
                      "machine": {"type": "string", "description": "在哪台电脑上跑（名字或 id，可选，默认自动选）"}}}}

        async def call(a: dict) -> str:
            a = a or {}
            tid = str(a.get("task_id") or "").strip()
            if not tid:   # v4.0.0: a script uploaded in the chat, no earlier task
                atts, words = self._chat_attachments(str(a.get("file") or "").strip())
                if a.get("file") and not atts:
                    return f"没有找到附件「{a.get('file')}」：请让用户把脚本发到聊天里。"
                if atts:
                    try:
                        out = await self.start_script_task(atts[0], schedule=a.get("schedule"), name=a.get("name"),
                                                           args=a.get("args"), machine=a.get("machine"), words=words)
                    except ValueError as e:
                        return f"没有开始：{e}"
                    except Exception as e:  # noqa: BLE001
                        return f"没有开始：{type(e).__name__}: {e}"
                    return out["text"]
                rows = [t for t in self.store.recent_tasks(60, status="succeeded") if not t.get("parent_id")
                        and (t.get("source") or "") != "routine"]
                q = str(a.get("query") or "").strip()
                if q:
                    rows = [t for t in rows if q in (t.get("prompt") or "") or q in (t.get("result") or "")] or rows
                if not rows:
                    return "没有找到成功的任务。"
                tid = rows[0]["id"]
            if not self.store.task(tid):
                return f"没有这个任务：{tid}"
            try:
                out = self.create_from_task(tid, schedule=a.get("schedule"), name=a.get("name"))
            except Exception as e:  # noqa: BLE001
                return f"没有建成：{e}"
            return summary_line(out)
        return schema, call

    # ------------------------------------------------------------ v4.0.0: a script uploaded in the chat
    def _chat_attachments(self, file: str = "") -> tuple[list, str]:
        """-> (attachments, the words of the user message they came with). file='' = the script(s) on the user's
        latest message; a name = that attachment among the last few user messages (or an upload of that name)."""
        chat = self.chat
        if chat is None:
            return [], ""
        try:
            users = [r for r in chat._recent_rows(40) if r.get("role") == "user"][-6:]
        except Exception:  # noqa: BLE001
            users = []
        if not file:
            if not users:
                return [], ""
            last = users[-1]
            atts = [x for x in ((last.get("data") or {}).get("attachments") or []) if isinstance(x, dict)]
            scripts = [x for x in atts if is_script(x)] or (atts if len(atts) == 1 else [])
            return scripts, str(last.get("text") or "")
        base = os.path.basename(file)
        for r in reversed(users):
            for x in (r.get("data") or {}).get("attachments") or []:
                if not isinstance(x, dict):
                    continue
                names = [str(x.get(k) or "") for k in ("name", "artifact", "vm_path", "path")]
                if any(n and (n == file or os.path.basename(n) == base or n.endswith("-" + base)) for n in names):
                    return [x], str(r.get("text") or "")
        with contextlib.suppress(Exception):
            local = chat._allowed(file)
            if local:
                return [{"name": base, "artifact": local}], str((users[-1] if users else {}).get("text") or "")
        return [], ""

    async def start_script_task(self, att: dict, schedule: Optional[str] = None, name: Optional[str] = None,
                                args: Optional[str] = None, machine: Optional[str] = None, words: str = "",
                                origin: Optional[str] = None) -> dict:
        """Start the agent task that sets an uploaded script up as an automation.
        -> {card, schedule, name, text}; raises ValueError for a schedule it cannot read or a computer it cannot find."""
        if self.chat is None:
            raise RuntimeError("chat unavailable")
        sched = schedule_of(schedule, words) or DEFAULT_SCHEDULE
        if sched.lower() in ("", "none", "off", "no", "不定时"):
            sched = DEFAULT_SCHEDULE
        cron.validate(sched)
        filename = str(att.get("name") or os.path.basename(str(att.get("artifact") or att.get("vm_path") or "script"))).strip()
        filename = re.sub(r"^\d{6,}-", "", filename) or "script"
        name = script_name(words, filename, name)
        mid = None
        if machine and str(machine).strip():
            from .shopwatch import resolve_machine
            mid = resolve_machine(self.store, machine)
            if not mid:
                raise ValueError(f"没有叫「{machine}」的电脑")
        vm_hint = att.get("vm_path") if str(att.get("vm_path") or "").startswith("~") else f"~/workspace/uploads/{filename}"
        prompt = script_task_prompt(name, sched, vm_hint, filename, words, args or "")
        card = await self.chat.start_task(prompt, f"设自动化：{name}", mid, [att], origin=origin)
        tid = (card.get("data") or {}).get("task_id")
        when = cron.describe(sched)
        if tid:
            goal = f"定时运行用户上传的脚本 {filename}" + (f"：{words.strip()[:300]}" if words.strip() else "")
            self.store.kv_set(f"script_automation:{tid}", {"goal": goal, "name": name, "schedule": sched,
                                                           "filename": filename, "args": args or ""})
            text = (f"已开始任务「{name}」：把 {filename} 放到电脑上、装好依赖、试运行一次；跑通后设为{when}（北京时间）"
                    f"自动运行。需要账号密码时会在任务卡片里弹表单问你，密码存进保险箱。")
        else:
            text = str(card.get("text") or "没能把任务交给电脑")
        return {"card": card, "task_id": tid, "schedule": sched, "name": name, "text": text}

    # ------------------------------------------------------------ the suggestion at a successful end
    async def on_task_event(self, task, sid: str, msg: dict) -> None:
        if msg.get("type") != "task.end" or msg.get("status") != "succeeded" or not enabled():
            return
        row = self.store.task(task.id) or {}
        if row.get("parent_id") or (row.get("source") or "") in ("routine", "dispatch", "watch_order", "xhs"):
            return
        if self.store.kv_get(f"task_automation:{task.id}") or self.for_task(task.id):
            return
        if self.store.kv_get(f"checkin_task:{task.id}"):
            return
        runs = task_runs(self.store, task.id)
        texts = [r.get("prompt") or "" for r in runs] + [str(msg.get("result") or "")]
        try:
            rec = extract_recipe(self.store, task.id)
        except Exception:  # noqa: BLE001
            return
        if not looks_repeatable(*texts, rec.get("run") or "", rec.get("script") or "", rec.get("workdir") or ""):
            return
        if not rec.get("run") and not rec.get("commands") and rec.get("kind") != "phone":
            return
        offer = {"task_id": runs[0]["id"] if runs else task.id, "name": rec["name"], "schedule": DEFAULT_SCHEDULE,
                 "direct": rec.get("direct"), "label": "设为自动化"}
        ev = {"id": uuid.uuid4().hex, "session_id": sid, "type": "agent.message", "ts": time.time(),
              "data": {"text": f"这个任务看起来可以每天自动做：设为自动化后每天 08:00 自动执行「{rec['name']}」。",
                       "automation_offer": offer}}
        self.store.add_event(ev)
        self.store.kv_set(f"automation_offer:{task.id}", offer)
        with contextlib.suppress(Exception):
            await self.sessions._event_all({"kind": "event", "task_id": task.id, "thread_id": task.thread_id, **ev})


def summary_line(out: dict) -> str:
    a, r = out.get("automation") or {}, out.get("routine")
    rec = a.get("recipe") or {}
    when = f"按 {r['schedule']}（北京时间）自动执行" if r else "只存了配方（以后同样的任务直接重放）"
    how = "直接跑命令，不用模型" if a.get("direct") else "由 Agent 按配方重放"
    s = f"已建好自动化「{a.get('name')}」（{a.get('id')}）：{when}，{how}。"
    if rec.get("run"):
        s += f" 重放命令：{rec['run']}"
    sec = [f["label"] for f in rec.get("secret_fields") or [] if not f.get("missing")]
    if sec:
        s += f"；{'、'.join(sec)} 已存进保险箱"
    if out.get("warnings"):
        s += "。注意：" + "；".join(out["warnings"])
    return s


def capture_form(store, secrets, task_id: str, form: dict, reply) -> None:
    """Called when the user answers a form card: secret values go to the vault (task_form_<task>_<key>), the rest
    is noted; kv task_form:<task> lists them (no secret value). Lets a finished task become an automation."""
    if os.environ.get("AIW_FORM_VAULT", "1") == "0" or not isinstance(form, dict) or form.get("kind") != "form":
        return
    try:
        vals = json.loads(reply) if isinstance(reply, str) else dict(reply or {})
    except (ValueError, TypeError):
        return
    if not isinstance(vals, dict) or not vals:
        return
    meta = {f["key"]: f for f in store.kv_get(f"task_form:{task_id}") or []}
    for f in form.get("fields") or []:
        if not isinstance(f, dict) or not f.get("key"):
            continue
        k = re.sub(r"[^a-zA-Z0-9_]", "_", str(f["key"]))[:40].strip("_")
        v = str(vals.get(f["key"]) if f["key"] in vals else vals.get(k) or "").strip()
        if not k or not v:
            continue
        secret = bool(f.get("secret")) or f.get("type") == "password"
        row = {"key": k, "label": str(f.get("label") or k)[:80], "secret": secret}
        if secret:
            if secrets is None:
                continue
            name = f"task_form_{task_id.replace('-', '_')}_{k}"
            try:
                secrets.put(name, v)
            except Exception as e:  # noqa: BLE001
                log.warning("form vault: %s", e)
                continue
            row["vault"] = name
        else:
            row["value"] = v[:300]
        meta[k] = row
    store.kv_set(f"task_form:{task_id}", list(meta.values()))


def mount(app, auto: Automation, auth) -> None:
    from fastapi import Body, Depends, HTTPException

    @app.post("/api/tasks/{task_id}/automate", dependencies=[Depends(auth)])
    async def automate(task_id: str, body: dict = Body(default={})):
        if not auto.store.task(task_id):
            raise HTTPException(404, "no such task")
        body = body or {}
        try:
            return auto.create_from_task(task_id, schedule=body.get("schedule"), name=body.get("name"),
                                         machine_id=body.get("machine_id"), direct=body.get("direct"))
        except ValueError as e:
            raise HTTPException(400, str(e))

    @app.get("/api/tasks/{task_id}/automation", dependencies=[Depends(auth)])
    async def automation_preview(task_id: str):
        if not auto.store.task(task_id):
            raise HTTPException(404, "no such task")
        return {"recipe": extract_recipe(auto.store, task_id), "automation": auto.for_task(task_id),
                "offer": auto.store.kv_get(f"automation_offer:{task_id}")}

    @app.get("/api/automations", dependencies=[Depends(auth)])
    async def automations():
        return auto.list()

    @app.put("/api/automations/{aid}", dependencies=[Depends(auth)])
    async def automation_edit(aid: str, body: dict = Body(...)):
        try:
            a = auto.edit(aid, body or {})
        except ValueError as e:
            raise HTTPException(400, str(e))
        if not a:
            raise HTTPException(404)
        return a

    @app.delete("/api/automations/{aid}", dependencies=[Depends(auth)])
    async def automation_delete(aid: str):
        auto.delete(aid)
        return {"ok": True}

    @app.get("/api/automations/{aid}/versions", dependencies=[Depends(auth)])
    async def automation_versions(aid: str):
        v = auto.versions(aid)
        if v is None:
            raise HTTPException(404)
        return v

    @app.post("/api/automations/{aid}/rollback", dependencies=[Depends(auth)])
    async def automation_rollback(aid: str, body: dict = Body(...)):
        try:
            a = auto.rollback(aid, int((body or {}).get("version")))
        except (TypeError, ValueError) as e:
            raise HTTPException(400, str(e) if "没有" in str(e) else "version 需要是数字")
        if not a:
            raise HTTPException(404)
        return a

    @app.post("/api/automations/{aid}/run", dependencies=[Depends(auth)])
    async def automation_run(aid: str):
        a = auto.get(aid)
        if not a:
            raise HTTPException(404)
        r = a.get("routine")
        if not r:
            r = {"id": "", "name": f"自动化：{a['name']}", "prompt": recipe_text(a["recipe"], aid, for_routine=True),
                 "machine_id": a.get("machine_id"), "automation_id": aid, "thread_id": None, "schedule": ""}
            res = await auto.fire(r)
            if res is None:
                res = await auto.sessions.submit(r["prompt"], r["machine_id"] or None, source="routine",
                                                 title=f"⏰ {r['name']}")
            return res
        return await auto.scheduler.fire_routine(r, time.time(), advance=False)
