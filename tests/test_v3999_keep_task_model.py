"""v3.9.99: a 修改 / 继续 inside the same task keeps the model the task already ran on (no switch to the dev model)."""
import asyncio
import os
import sys
import types

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "services", "api"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "services", "agent-runtime"))
from aiw_api import sessions as S   # noqa: E402

CLS = next(v for v in vars(S).values() if isinstance(v, type) and hasattr(v, "_routed_llm"))


class Store:
    def __init__(self, runs, kv):
        self.runs, self.kv = runs, kv

    def continuations(self, root):
        return self.runs

    def task(self, tid):
        return next((r for r in self.runs if r["id"] == tid), None)

    def kv_get(self, k):
        return self.kv.get(k)


def _mgr(store, routed_calls):
    m = types.SimpleNamespace(store=store, secrets=None, _custom_llm=None)
    m._task_llm = lambda prompt: ("MAIN", None)
    m.model_settings = lambda: {"model": "flash", "fallback": "glm", "thinking": "off"}
    m._tool_choices = lambda: None
    m._long_run = lambda t: False
    m._earlier_run_route = types.MethodType(CLS._earlier_run_route, m)
    return m


def _run(m, task):
    return asyncio.run(CLS._routed_llm(m, task))


def test_continuation_after_main_model_run_keeps_main(monkeypatch):
    store = Store([{"id": "t1", "session_id": "s1"}, {"id": "t2", "session_id": None, "continues": "t1"}], {})
    m = _mgr(store, [])
    task = types.SimpleNamespace(id="t2", continues="t1", prompt="进入不了页面", intent="dev_fix")
    llm, route = _run(m, task)
    assert llm == "MAIN" and route is None


def test_continuation_keeps_previous_routed_model(monkeypatch):
    prev = {"tier": "normal", "tier_cn": "普通", "model": "deepseek-pro", "resolved_model": "deepseek-pro",
            "effort": "medium", "by": "rule", "reason": "x"}
    store = Store([{"id": "t1", "session_id": "s1"}, {"id": "t2", "session_id": None, "continues": "t1"}],
                  {"task_route:t1": prev})
    m = _mgr(store, [])
    got = {}
    from aiw_api import providers as P
    monkeypatch.setattr(P, "router", lambda store, sec, chain, *a, **k: got.setdefault("chain", chain) and "R")
    task = types.SimpleNamespace(id="t2", continues="t1", prompt="修复一下", intent="dev_fix")
    llm, route = _run(m, task)
    assert route["kept"] and route["by"] == "rule" and "沿用" in route["reason"]
    assert got["chain"][0][0] == "deepseek-pro"


def test_new_task_routes_as_before():
    store = Store([], {})
    m = _mgr(store, [])
    assert CLS._earlier_run_route(m, types.SimpleNamespace(id="t9", continues=None)) is None
    assert "AIW_KEEP_TASK_MODEL" in open(S.__file__, encoding="utf-8").read()
