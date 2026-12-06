"""v4.0.10: CAD 施工图 indoor vs outdoor routing, DWG delivery, anti-premature-abort, CAD model upgrade,
sheetset auto-scale fitting & drafting quality warnings, and workspace cad/ startup risk check."""
from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
KIT = ROOT / "skills" / "cad-drawing"

SPORTS_PROMPT = (
    "【技能：cad-drawing】在设计制图vm上根据图片中的平面图和内容，把剩下的JZ-02、JZ-03、JZ-04、JZ-05、JZ-06、JZ-07"
    "的施工图全部画完整，给我pdf和dwg版本\n\n"
    "附件（已放到电脑上）：\n- ~/workspace/uploads/网球场+5人制足球场全套施工图_JZ-01至JZ-07.jpg"
)
INDOOR_CONT_PROMPT = (
    "【技能：cad-drawing】根据图片中的平面图和内容，把剩下的ZS-02至ZS-06施工图全部画完整，给我pdf和dwg\n\n"
    "附件（已放到电脑上）：\n- ~/workspace/uploads/三室两厅室内装修施工图_ZS-01至ZS-06.jpg"
)


def _load(name: str):
    sys.path.insert(0, str(KIT))
    s = importlib.util.spec_from_file_location(f"v4010_{name}", KIT / f"{name}.py")
    m = importlib.util.module_from_spec(s)
    s.loader.exec_module(m)
    return m


@pytest.fixture(scope="module")
def sw():
    return _load("sitework")


@pytest.fixture(scope="module")
def ss():
    return _load("sheetset")


# ------------------------------------------------------------------ 1. Indoor vs Outdoor routing

def test_indoor_vs_outdoor_sheet_routing(sw):
    from agent_runtime import drawing_site as ds

    # Outdoor: sports courts referenced in attachment filename + remaining JZ-02..JZ-07
    r = ds.route(SPORTS_PROMPT)
    assert r["type"] == "site"
    assert r["domain"] == "outdoor" and r["domain_label"] == "室外施工图"
    assert ds.is_sheet_job(SPORTS_PROMPT) is True
    assert sw.requested_sheets(SPORTS_PROMPT) == ["JZ-02", "JZ-03", "JZ-04", "JZ-05", "JZ-06", "JZ-07"]

    # Outdoor sports court even when lighting/electrical words (灯具/强电/地面/立面) appear
    r2 = sw.classify("网球场和5人制足球场全套施工图：地面硅PU、围网立面、高杆灯灯具照明和强电配电系统")
    assert r2["type"] == "site" and r2["domain"] == "outdoor"

    # Outdoor facade & structure
    rf = sw.classify("商铺门头及外立面改造施工图，铝单板+发光字招牌")
    assert rf["type"] == "facade" and rf["domain"] == "outdoor"
    rs = sw.classify("钢结构自行车棚雨棚基础及立面施工图")
    assert rs["type"] == "structure" and rs["domain"] == "outdoor"

    # Indoor: continuation from attachment filename + ZS-02..ZS-06 range
    ri = ds.route(INDOOR_CONT_PROMPT)
    assert ri["type"] == "interior"
    assert ri["domain"] == "indoor" and ri["domain_label"] == "室内施工图"
    assert ds.is_sheet_job(INDOOR_CONT_PROMPT) is True
    assert sw.requested_sheets(INDOOR_CONT_PROMPT) == ["ZS-02", "ZS-03", "ZS-04", "ZS-05", "ZS-06"]

    # Indoor office / showroom / bathroom with exterior wall
    for p in (
        "办公室室内施工图：平面布置、天花吊顶、强弱电点位、立面图",
        "展厅公装施工图：吊顶、背景墙立面、地面铺装和水电点位",
        "卫生间装修，外墙一侧墙面防水",
        "根据图片画全套家装施工图，三室两厅",
    ):
        res = sw.classify(p)
        assert res["type"] == "interior" and res["domain"] == "indoor", (p, res)

    # Pure floor-plan photo tracing stays floor_plan (not sheet job)
    for p in (
        "照着这张户型图画一张平面图，三室两厅",
        "把这张售楼处的户型照片描成 CAD 平面图",
    ):
        res = sw.classify(p)
        assert res["type"] == "floor_plan" and res["domain"] == "floor_plan"
        assert ds.is_sheet_job(p) is False


def test_reference_plan_brief_no_blocking_plaza_question_and_preserves_sheet_nos(sw):
    img_read = json.dumps({
        "role": "施工图",
        "view": "总平面图",
        "layout": "左侧标准网球场36.6×18.3m，右侧5人制足球场42×22m",
        "elements": [{"name": "网球场", "position": "左侧"}, {"name": "5人制足球场", "position": "右侧"}],
        "texts": [
            "JZ-01 总平面布置图",
            "JZ-02 网球场平面及基础大样图",
            "JZ-03 网球场围网与照明详图",
            "JZ-04 足球场平面及基础大样图",
            "JZ-05 足球场围网球门与照明详图",
            "JZ-06 场区排水及通道硬化详图",
            "JZ-07 电气照明平面及系统图",
        ],
        "dimensions": ["网球场 36600×18300", "足球场 42000×22000"],
    }, ensure_ascii=False)
    b = sw.build_brief(
        SPORTS_PROMPT,
        images=[{"index": 1, "path": "uploads/网球场+5人制足球场全套施工图_JZ-01至JZ-07.jpg", "read": img_read}],
    )
    assert b["type"] == "site" and b["domain"] == "outdoor"
    assert not [u for u in b["unknowns"] if u.get("blocking")], b["unknowns"]
    sheets = sw.plan_sheets(b)
    assert [s["no"] for s in sheets] == ["JZ-02", "JZ-03", "JZ-04", "JZ-05", "JZ-06", "JZ-07"]
    assert sheets[0]["title"] == "网球场平面及基础大样图"
    assert sheets[-1]["title"] == "电气照明平面及系统图"
    spec = sw.spec_from_brief(b)
    assert [s["no"] for s in spec["sheets"]] == ["JZ-02", "JZ-03", "JZ-04", "JZ-05", "JZ-06", "JZ-07"]


# ------------------------------------------------------------------ 2. Convergence guard & DWG delivery

def test_fix_round_after_failed_build_does_not_abort_and_delivers_dwg():
    from agent_runtime.drawing_phase import DrawPhase
    from agent_runtime import drawing_hooks as dh

    dp = DrawPhase(site=True)
    dp.brief_done = True
    # Simulate build round 1 failing with layout errors
    dp.after("drawing_build", {"spec": "cad/spec.json"}, True, "drawing_build round 1/3: 6-sheet set, CHECKS FAILED.\nERRORS: view does not fit")
    assert dp.builds == 1 and dp.last_ok is False and dp.nudges == 0 and dp.spec_dirty is False

    # Model edits mk_spec.py via shell (python/sed) -> counts as progress & marks spec_dirty
    edit_cmd = "python3 -c \"s=open('cad/mk_spec.py').read().replace('10','25'); open('cad/mk_spec.py','w').write(s)\""
    assert dp.intent("修改 mk_spec.py 里的视图比例", "shell", {"command": edit_cmd}) is None
    dp.after("shell", {"command": edit_cmd}, True, "ok")
    assert dp.spec_dirty is True

    # A follow-up grep verification does NOT escalate
    assert dp.intent("核对 mk_spec.py 里的比例是否已改好", "shell", {"command": "grep -n scale cad/mk_spec.py"}) is None

    # Test deliver_best includes .dwg
    sent_paths = []

    class FakeTools:
        async def run(self, tool, args, intent=""):
            if tool == "send_file":
                sent_paths.append(args["path"])
                return SimpleNamespace(success=True, result={"path": args["path"], "content_b64": ""})
            return SimpleNamespace(success=True, result={"stdout": "[]"})

    delivered = []
    finished = []

    L = SimpleNamespace(
        _sheet_job=False,
        _dphase=DrawPhase(site=False),
        _cad_file="cad/test_set.dxf",
        _root_id="task-test",
        _delivered=SimpleNamespace(conflict=lambda *a: None, record=lambda *a: None),
        task=SimpleNamespace(prompt="test"),
        tools=FakeTools(),
        _deliver_file=lambda r: asyncio.sleep(0, result=delivered.append(r["path"])),
        _finish=lambda status, msg: finished.append((status, msg)),
    )
    asyncio.run(dh.deliver_best(L, "test"))
    assert "cad/test_set.dwg" in sent_paths
    assert "cad/test_set.pdf" in sent_paths
    assert "cad/test_set.dxf" in sent_paths


# ------------------------------------------------------------------ 3. CAD model routing upgrade

def test_autoroute_upgrades_cad_drawing_away_from_flash():
    from aiw_api import autoroute as AR

    class MemStore:
        def __init__(self, data):
            self.d = data
        def kv_get(self, k, default=None):
            return self.d.get(k, default)

    st = MemStore({
        "autoroute": {"enabled": False, "dev": {"enabled": True, "model": "", "effort": "high"}},
        "models": {"model": "workbuddy/cn:deepseek-v4.1-flash", "fallback": "deveco-glm-5.3"},
    })
    rt = asyncio.run(AR.decide(st, SPORTS_PROMPT))
    assert rt is not None
    assert rt["by"] == "dev" and rt["tier_cn"] == "CAD制图"
    assert rt["model"] == "deveco-glm-5.3" and rt["thinking"] == "on"

    # Manual model override still wins
    rt_manual = asyncio.run(AR.decide(st, SPORTS_PROMPT, manual_model="my-custom-model"))
    assert rt_manual["by"] == "manual" and rt_manual["model"] == "my-custom-model"

    # When BOTH main and fallback are flash models, do not swap CN flash to SG flash fallback
    st_both_flash = MemStore({
        "autoroute": {"enabled": False, "dev": {"enabled": True, "model": "", "effort": "high"}},
        "models": {"model": "workbuddy/cn:deepseek-v4.1-flash", "fallback": "workbuddy/global:deepseek-v4.1-flash-sg"},
    })
    rt_bf = asyncio.run(AR.decide(st_both_flash, SPORTS_PROMPT))
    assert rt_bf["model"] == "" and rt_bf["dev_model"] == "workbuddy/cn:deepseek-v4.1-flash"
    assert rt_bf.get("warning")


def test_task9e9_regressions_no_brief_wipe_no_premature_fail_and_role_parse(sw):
    from agent_runtime.drawing_phase import DrawPhase
    from agent_runtime import drawing_hooks as dh, drawing_site as ds

    # 1. CAD drawing prose mentioning 设计说明 must be recognized as 施工图, not 设计效果图
    rec = sw.parse_image_read("这是JZ-01总平面布置图，右下角有设计说明和图纸目录（JZ-01至JZ-07）。")
    assert rec["role"] == "施工图" and rec["raw"]
    # And _name does not double-append 施工图
    assert ds._name({"project": "网球场+5人制足球场全套施工图"}) == "网球场+5人制足球场全套施工图"

    # 2. Custom has_todo sheet set: converge_site must NOT fail/deliver before the model writes its spec
    dp = DrawPhase(site=True)
    dp.brief_done = True
    dp.has_todo = True
    delivered = []
    L = SimpleNamespace(
        _dphase=dp,
        _site={"brief": {"project": "球场"}, "route": {"type": "site"}},
        _converge_note="",
        history=[],
        step=17,
        task=SimpleNamespace(prompt=SPORTS_PROMPT),
        _drawing_build=lambda *a, **kw: asyncio.sleep(0, result="FAILED: FileNotFoundError"),
    )
    ended = asyncio.run(dh.converge_site(L, "spec 已写好，但还没生成图纸"))
    assert ended is False and not delivered
    assert "mk_spec.py" in L._converge_note and "hatch" in L._converge_note

    # 3. Even after spec_written, a FAILED drawing_build in converge_site returns False to let model fix it
    dp2 = DrawPhase(site=True)
    dp2.brief_done = True
    dp2.has_todo = False
    dp2.spec_written = True
    L2 = SimpleNamespace(
        _dphase=dp2,
        _site={"brief": {"project": "球场"}, "route": {"type": "site"}},
        _converge_note="",
        history=[],
        step=17,
        task=SimpleNamespace(prompt=SPORTS_PROMPT),
        _drawing_build=lambda *a, **kw: asyncio.sleep(0, result="FAILED: FileNotFoundError: cad/spec.json"),
    )
    ended2 = asyncio.run(dh.converge_site(L2, "stuck"))
    assert ended2 is False and "drawing_build 失败" in L2._converge_note

    # 4. loop.py skips _cad_fresh_start when _dh.start() already set _workdir_set
    loop_src = (ROOT / "services" / "agent-runtime" / "agent_runtime" / "loop.py").read_text(encoding="utf-8")
    assert 'elif self._cad_task and not self._cad_resuming() and not getattr(self, "_workdir_set", False):' in loop_src


# ------------------------------------------------------------------ 4. Sheetset auto-scale & drafting warnings

def test_sheetset_auto_fits_oversized_views_and_warns_bare_sections(ss, tmp_path):
    pytest.importorskip("PIL")
    os.environ["DRAWKIT_DWG"] = "0"

    # Oversized views (6000mm @ 1:10 + 36600mm @ 1:50) that previously broke even A1
    spec = {
        "kind": "sheet_set",
        "project": "球场测试",
        "sheets": [
            {
                "no": "JZ-02",
                "title": "网球场基础构造大样图",
                "paper": "A3",
                "notes": ["网球场围网采用热镀锌包塑勾花网，立柱Φ75×3.0。"],
                "views": [
                    {
                        "title": "网球场围网立面",
                        "scale": 50,
                        "entities": [
                            {"type": "rect", "box": [0, 0, 36600, 4000]},
                            *[{"type": "line", "a": [x, 0], "b": [x, 4000]} for x in range(3000, 36600, 3000)],
                        ],
                        "dims": [{"a": [0, 0], "b": [36600, 0], "offset": -10}],
                    },
                    {
                        "title": "硅PU基础构造剖面",
                        "scale": 10,
                        "entities": [
                            {"type": "rect", "box": [0, 0, 6000, 400]},
                            {"type": "rect", "box": [0, 400, 6000, 600]},
                            {"type": "rect", "box": [0, 600, 6000, 750]},
                        ],
                    },
                ],
            }
        ],
    }
    rep = ss.build_set(spec, tmp_path, "court_test", dxf=False, style="plain")
    assert rep["ok"] is True, rep["errors"]
    assert any("auto-scaled" in i for i in rep["info"]), rep["info"]
    # Bare section without hatch & without dims/level/layers emits explicit drafting warnings
    w_joined = " | ".join(rep["warnings"])
    assert "缺少材料截面填充" in w_joined
    assert "缺少尺寸标注/标高/做法引出线" in w_joined


# ------------------------------------------------------------------ 5. Startup cad/ cleanup risk check

def test_cad_fresh_start_is_not_high_risk():
    from tool_router import explain

    old_cmd = (
        'R="${VM_AGENT_FILES_ROOT:-$HOME/workspace}/cad"; mkdir -p "$R"; cd "$R" && '
        'if ls -A | grep -qv "^_old$"; then B="_old/$(date +%Y%m%d-%H%M%S)"; mkdir -p "$B"; '
        'for f in * .[!.]*; do [ -e "$f" ] && [ "$f" != _old ] && mv -- "$f" "$B/"; done; fi'
    )
    new_cmd = (
        'cd ~/workspace 2>/dev/null; [ -z "$VM_AGENT_FILES_ROOT" ] || cd "$VM_AGENT_FILES_ROOT"; '
        'mkdir -p "cad"; cd "cad" && '
        'if ls -A | grep -qv "^_old$"; then B="_old/$(date +%Y%m%d-%H%M%S)"; mkdir -p "$B"; '
        'for f in * .[!.]*; do [ -e "$f" ] && [ "$f" != _old ] && mv -- "$f" "$B/"; done; fi'
    )
    assert explain.norm_path("${VM_AGENT_FILES_ROOT:-$HOME/workspace}/cad") == "~/workspace/cad"
    assert explain.zone(explain.norm_path("$VM_AGENT_FILES_ROOT/cad")) == "workspace"
    for cmd in (old_cmd, new_cmd):
        s = explain.summarize("shell", {"command": cmd})
        assert s["risk"] != "high", (cmd, s)
        assert "移动工作区以外" not in json.dumps(s, ensure_ascii=False)


# ------------------------------------------------------------------ 6. Generic CAD rendering & QA fixes

def test_generic_sheetset_titles_notes_dims_layers_legends_and_enlarge(ss, tmp_path):
    pytest.importorskip("PIL")
    os.environ["DRAWKIT_DWG"] = "0"

    # A) Duplicate note numbers, trailing scale in title, colliding/duplicate dims, floating layers callout,
    #    unrecognized legend symbols, and no_scale system view
    spec = {
        "kind": "sheet_set",
        "project": "通用测试施工图",
        "sheets": [
            {
                "no": "S-01",
                "title": "构造与图例测试",
                "paper": "A3",
                "notes": ["1. 第一条说明。", "2、第二条说明。"],
                "legend": [
                    {"sym": "gravel", "text": "级配碎石垫层"},
                    {"sym": "unknown_sym", "text": "热镀锌型钢"},
                    {"sym": "unknown_sym", "text": "AL 户外配电箱"},
                    {"sym": "unknown_sym", "text": "9m LED 双头灯杆"},
                    {"sym": "unknown_sym", "text": "-40×4 热镀锌扁钢接地网"},
                ],
                "views": [
                    {
                        "title": "基础构造剖面 1:25",
                        "scale": 25,
                        "entities": [
                            {"type": "rect", "box": [0, -600, 3000, 0]},
                            {"type": "hatch", "pattern": "concrete", "box": [0, -300, 3000, 0], "material": "C25混凝土"},
                            {"type": "hatch", "pattern": "gravel", "box": [0, -600, 3000, -300], "material": "级配碎石"},
                            # Floating callout anchor way outside geometry -> snapped back onto section edge
                            {"type": "layers", "at": [4500, 2000], "title": "构造做法", "items": ["① C25混凝土 300mm", "② 级配碎石 300mm"]},
                        ],
                        "dims": [
                            # Identical dim repeated twice -> deduplicated
                            {"a": [0, -600], "b": [3000, -600], "offset": -10},
                            {"a": [0, -600], "b": [3000, -600], "offset": -10},
                            # Overlapping chain at same offset -> staggered cleanly
                            {"chain": [0, 1500, 3000], "axis": "x", "base": -600, "offset": -10},
                        ],
                    },
                    {
                        "title": "配电系统图",
                        "scale": 75,
                        "entities": [
                            {"type": "rect", "box": [0, 0, 6000, 4000]},
                            {"type": "line", "a": [0, 2000], "b": [6000, 2000]},
                            {"type": "text", "at": [3000, 3000], "text": "AL 总配电箱", "h": 3.0},
                        ],
                    },
                ],
            },
            {
                "no": "S-02",
                "title": "微缩视图自动放大测试",
                "paper": "A2",
                "views": [
                    {
                        "title": "照明平面图 1:300",
                        "scale": 300,
                        "entities": [
                            {"type": "rect", "box": [0, 0, 12000, 9000]},
                            {"type": "rect", "box": [1000, 1000, 11000, 8000]},
                            *[{"type": "circle", "c": [2000 + i * 1600, 1500 + (i % 2) * 5500], "r": 300} for i in range(6)],
                            *[{"type": "line", "a": [2000 + i * 1600, 1500], "b": [2000 + i * 1600, 7000]} for i in range(6)],
                            *[{"type": "text", "at": [2000 + i * 1600, 2500 + (i % 2) * 3500], "text": f"D{i + 1}", "h": 2.5} for i in range(6)],
                        ],
                        "dims": [{"a": [0, 0], "b": [12000, 0], "offset": -10}],
                    }
                ],
            },
        ],
    }
    rep = ss.build_set(spec, tmp_path, "generic_qa", dxf=False, style="plain")
    assert rep["ok"] is True, rep["errors"]
    # Verify S-01: clean title (no trailing '1:25'), no_scale on system diagram, no '1. 1.' duplicate numbering,
    # deduplicated/staggered dims, and legend items all have non-empty symbol geometry
    b0 = ss.SheetBuild(spec, spec["sheets"][0], 0, 2).compose().check()
    all_texts = [t["s"] for t in b0.sh.texts]
    assert not any(t.startswith("1. 1.") or t.startswith("2. 2") for t in all_texts), all_texts
    assert any(t == "基础构造剖面" for t in all_texts)
    assert any(t == "不按比例" for t in all_texts)
    # 3000 total dim was deduplicated (appears once, not twice)
    assert sum(1 for t in b0.sh.texts if t["s"] == "3000" and t.get("role") == "dim") == 1
    # S-02 tiny view (40×30mm at 1:300) was automatically enlarged for legibility
    assert any("enlarged tiny view" in i for i in rep["info"]), rep["info"]


def test_generic_cramped_fixed_view_is_error_and_vision_qa_checks_accuracy(ss, tmp_path):
    pytest.importorskip("PIL")
    os.environ["DRAWKIT_DWG"] = "0"
    # Fixed tiny scale that cannot auto-enlarge -> hard cramped error
    spec = {
        "kind": "sheet_set",
        "project": "微缩报错测试",
        "sheets": [{
            "no": "S-01", "title": "太小", "paper": "A3", "scale_fixed": True,
            "views": [{
                "title": "微缩平面", "scale": 300,
                "entities": [
                    {"type": "rect", "box": [0, 0, 9000, 6000]},
                    *[{"type": "text", "at": [1000 + i * 1200, 3000], "text": f"L{i}", "h": 2.5} for i in range(6)],
                ],
            }],
        }],
    }
    rep = ss.build_set(spec, tmp_path, "cramped", dxf=False, style="plain")
    assert not rep["ok"] and any("cramped" in e for e in rep["errors"]), rep["errors"]

    # Vision QA turns dims_match=False and geometry_ok=False into hard errors
    from agent_runtime import drawing_site as ds
    from PIL import Image
    png = tmp_path / "sheet.png"
    Image.new("RGB", (400, 300), "white").save(png)

    class FakeEyes:
        async def describe(self, *a, **kw):
            return json.dumps({
                "legible": True, "empty": False,
                "dims_match": False, "geometry_ok": False,
                "items": [],
                "critical_problems": ["表格写36.6m但图面标17420", "素土填充画到了地面上方"],
                "problems": [],
            }, ensure_ascii=False)

    async def load_img(p):
        return Image.open(png), None

    L = SimpleNamespace(
        task=SimpleNamespace(prompt="室外施工图"),
        vision_llm=FakeEyes(),
        llm=None,
        cfg=SimpleNamespace(vision_timeout_s=10),
        _load_ws_image=load_img,
        emit=lambda *a, **kw: asyncio.sleep(0),
    )
    vis = asyncio.run(ds.verify_sheets(L, {"sheets": [{"no": "S-01", "key": "s1", "title": "平面及剖面", "paper": "A2", "png": str(png)}], "requirements": []}, str(tmp_path)))
    err_s = " | ".join(vis["errors"])
    assert "图面尺寸/编号与表格说明不一致" in err_s and "构造/几何表达有误" in err_s

