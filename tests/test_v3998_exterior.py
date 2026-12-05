"""3.9.98: 室外装修施工图 parametric - 外立面/门头 (facade.py, route "facade", WL-xx) and 院子/场地铺装 without a plaza
(yard.py), dispatched from sitework.py through exterior.py. The plaza path and the floor-plan tracer are unchanged."""
import importlib.util
import json
import os
import shutil
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
KIT = ROOT / "skills" / "cad-drawing"

SHOP = ("沿街商铺门头及外立面改造：门头宽 8 米，两层，层高 3.6 米，女儿墙高 0.9 米。一楼中间做玻璃地弹门 2.4×2.7 米，两侧落地橱窗；"
        "二楼推拉窗 1.5×1.5 米 3 樘。店招 8×1.2 米，铝板底板加亚克力发光字'鑫源超市'；门口做钢结构玻璃雨棚，出挑 1.2 米。"
        "外墙上部真石漆，下部（一层）石材干挂，门口一步台阶。拆除原招牌和原外墙砖。出施工图。")
YARD = ("自家院子改造，院子约 12×9 米。右侧做一条 3 米宽的车道通到车库，左边沿围墙做一个花池，中间做一条 1.2 米宽的园路从院门通到房前，"
        "房前和车道铺透水砖，园路用花岗岩，其余铺草坪。前面和两侧砌 1.2 米高的矮墙，院门处做排水，雨水排到市政管网。拆除原来的水泥地面。出施工图。")
PLAZA = ("【技能：librecad】\n图1是设计，图2是原图，工程概况：移除左右两边6棵椰子树，广场长27.9m×宽15.8m＝440.82㎡（含与篮球场斜接面积），"
         "原地面为红土。做法：地面基础处理→铺贴户外瓷砖→新建升旗台（围栏为大理石柱子）、（广场整体抬高，临水泥路一侧设2步通宽台阶）；"
         "广场后斜坡（长13.5m×宽5m×高1.6m）回填后铺草坪，游泳池和广场、广场和篮球场的连接处做排水，根据以上情况绘制施工图\n\n"
         "附件（已放到电脑上）：\n- ~/workspace/uploads/shengqitai-gaoqing.png\n- ~/workspace/uploads/IMG_3198.JPG")


def _load(name):
    sys.path.insert(0, str(KIT))
    s = importlib.util.spec_from_file_location(name, KIT / f"{name}.py")
    m = importlib.util.module_from_spec(s)
    s.loader.exec_module(m)
    return m


@pytest.fixture(scope="module")
def sw():
    return _load("sitework")


def _build(sw, prompt, out, name, style="plain"):
    pytest.importorskip("ezdxf")
    pytest.importorskip("PIL")
    os.environ["DRAWKIT_DWG"] = "0"
    ss = _load("sheetset")
    b = sw.build_brief(prompt, [])
    spec = sw.spec_from_brief(b)
    rep = ss.build_set(spec, out, name, style=style)
    return b, spec, rep


@pytest.fixture(scope="module")
def shop_set(sw, tmp_path_factory):
    return _build(sw, SHOP, tmp_path_factory.mktemp("shop"), "门头施工图")


@pytest.fixture(scope="module")
def yard_set(sw, tmp_path_factory):
    return _build(sw, YARD, tmp_path_factory.mktemp("yard"), "庭院施工图")


# ------------------------------------------------------------------------------------------------ routing

def test_routing_facade_yard_and_unchanged_types(sw):
    assert sw.classify(SHOP)["type"] == "facade" and sw.classify(SHOP)["label"] == "外立面及门头装修施工图"
    assert sw.classify("门店门头装修，外立面铝板，店招发光字，出施工图")["type"] == "facade"     # 门店/装修 words used to make it interior
    assert sw.classify("店面装修：门头招牌更换，铝塑板店招，玻璃门")["type"] == "facade"
    assert sw.classify("外墙真石漆翻新，两层，宽12米")["type"] == "facade"
    assert sw.classify("照着门头照片画立面，门头宽6米，店招铝板")["type"] == "facade"
    # interior-only, structure, site and floor-plan prompts keep their route
    assert sw.classify("门店装修：吊顶、墙面乳胶漆、地面瓷砖、灯具和插座")["type"] == "interior"
    assert sw.classify("展厅装修施工图：吊顶、立面、地面铺装和水电点位，按报价单出图")["type"] == "interior"
    assert sw.classify("卫生间装修，外墙一侧墙面防水")["type"] == "interior"
    assert sw.classify("自行车棚钢结构雨棚施工图，基础和立面")["type"] == "structure"
    assert sw.classify(PLAZA)["type"] == "site"
    assert sw.classify("照着这张户型图画一张平面图，三室两厅")["type"] == "floor_plan"
    assert sw.classify(YARD)["type"] == "site"
    assert sw.classify("院子12×9米铺透水砖，做车道和花池")["type"] == "site"          # 院子/车道/花池 are site words now
    assert sw.classify("庭院改造：园路、草坪、围墙贴外墙砖，排水")["type"] == "site"   # 外墙砖 in a yard job is not a facade
    assert sw.is_sheet_job(SHOP)
    sys.path.insert(0, str(ROOT / "services" / "agent-runtime"))
    from agent_runtime import drawing_site as ds
    assert ds.is_sheet_job(SHOP) and ds.route(SHOP)["type"] == "facade"


def test_classify_unchanged_for_every_existing_test_prompt(sw, tmp_path):
    """every Chinese string in the test suite routes as on main, except prompts that carry facade words."""
    import re
    import subprocess
    base = tmp_path / "base"
    base.mkdir()
    r = subprocess.run(f"git -C {ROOT} archive 3c847d6 skills/cad-drawing/sitework.py | tar -x -C {base}", shell=True)
    if r.returncode or not (base / "skills/cad-drawing/sitework.py").exists():
        pytest.skip("main @3c847d6 not available")
    s = importlib.util.spec_from_file_location("sw_main", base / "skills/cad-drawing/sitework.py")
    old = importlib.util.module_from_spec(s)
    s.loader.exec_module(old)
    ps = set()
    for f in (ROOT / "tests").glob("test_*.py"):
        if f.name in (Path(__file__).name, "test_v4010_cad_sheet_routing_quality.py"):
            continue
        ps |= set(re.findall(r'"([^"\n]*[\u4e00-\u9fa5][^"\n]*)"', f.read_text(encoding="utf-8")))
    changed = [p for p in ps if old.classify(p)["type"] != sw.classify(p)["type"]]
    # 3.9.97 (interior): a 户型 prompt that asks for 装修施工图 moves floor_plan -> interior on purpose
    import re as _re
    ok = lambda p: sw.classify(p)["type"] == "facade" or (sw.classify(p)["type"] == "interior" and old.classify(p)["type"] == "floor_plan"
                                                           and _re.search(r"装修施工图|装修图纸|装修设计图", p))
    assert all(ok(p) for p in changed), [(p, old.classify(p)["type"], sw.classify(p)["type"]) for p in changed if not ok(p)][:5]


# ------------------------------------------------------------------------------------------------ parsers

def test_facade_parser_and_defaults(sw):
    b = sw.build_brief(SHOP, [])
    F = b["site"]["facade"]
    assert b["type"] == "facade" and b["project"] == "鑫源超市门头及外立面改造工程"
    assert F["W"] == 8000 and F["floors"] == 2 and F["H"] == [3600, 3600] and F["parapet"] == 900
    assert [(z["name"], z["material"]) for z in F["zones"]] == [("lower", "石材干挂"), ("upper", "真石漆")]
    assert F["zones"][0]["z1"] == 3600 and F["top"] == 8100 and F["drop"] == 150
    door = F["doors"][0]
    assert (door["type"], door["w"], door["h"], door["mark"], door["x"]) == ("地弹簧玻璃门", 2400, 2700, "M1", 2800)
    c1 = [o for o in F["openings"] if o["mark"] == "C1"]
    c2 = [o for o in F["openings"] if o["mark"] == "C2"]
    assert len(c1) == 2 and all(o["type"] == "橱窗" for o in c1)
    assert len(c2) == 3 and all((o["w"], o["h"], o["floor"]) == (1500, 1500, 2) for o in c2)
    S, C = F["sign"], F["canopy"]
    assert (S["w"], S["h"], S["text"]) == (8000, 1200, "鑫源超市") and S["light"] and "铝单板" in S["material"]
    assert C["proj"] == 1200 and C["material"] == "钢结构玻璃" and C["z0"] == door["h"] + 150
    assert S["z0"] > C["z1"] and S["z1"] < F["H"][0] + c2[0]["sill"]          # the sign sits between the canopy and the 2F windows
    assert set(F["demolition"]) == {"sign", "wall"}
    assert not [u for u in b["unknowns"] if u["blocking"]]
    topics = {u["topic"] for u in b["unknowns"]}
    assert {"标高", "雨棚", "店招", "饰面做法"} <= topics
    assert all(f.get("source") for f in b["facts"]) and any(f["key"] == "facade.sign" for f in b["facts"])


def test_facade_missing_width_is_blocking_and_more_parsers(sw):
    b = sw.build_brief("门头改造：店招铝板发光字，外墙真石漆，出施工图", [])
    assert b["type"] == "facade" and [u["key"] for u in b["unknowns"] if u["blocking"]] == ["facade.W"]
    b = sw.build_brief("三层沿街商铺外立面改造，面宽15米，层高一层4.2米，二层3.3米，一层玻璃幕墙，上部外墙涂料，"
                       "雨棚通长出挑1.5米拉杆，店招12×1.5亚克力发光字“万家便利”，两步台阶和无障碍坡道", [])
    F = b["site"]["facade"]
    assert F["W"] == 15000 and F["floors"] == 3 and F["H"][:2] == [4200, 3300]
    assert F["canopy"]["support"] == "拉杆" and F["canopy"]["w"] == 15000 - 400 and F["steps"]["n"] == 2 and F["ramp"]["w"] == 1200
    assert F["sign"]["text"] == "万家便利" and [z["material"] for z in F["zones"]] == ["玻璃幕墙", "外墙涂料"]
    b = sw.build_brief("单层门面改造，门头宽5米，卷帘门3×2.8，灯箱招牌5×1，外墙铝塑板", [])
    F = b["site"]["facade"]
    assert F["floors"] == 1 and F["sign"]["material"].startswith("灯箱") and F["zones"][0]["material"] == "铝塑板"
    assert any(d["type"] == "卷帘门" for d in F["doors"])


def test_yard_parser_and_defaults(sw):
    b = sw.build_brief(YARD, [])
    Y = b["site"]["yard"]
    assert b["type"] == "site" and "plaza" not in b["site"] and b["project"] == "庭院铺装改造工程"
    assert (Y["L"], Y["D"]) == (12000, 9000)
    assert Y["drive"]["w"] == 3000 and Y["drive"]["paving"] == "透水砖车行"
    assert Y["path"]["w"] == 1200 and Y["path"]["paving"] == "花岗岩"
    assert Y["wall"]["kind"] == "矮墙" and Y["wall"]["h"] == 1200
    assert Y["patio"]["paving"].startswith("透水砖") and Y.get("bed") and Y.get("demo")
    Z = Y["zones"]
    assert Z["drive"] == [8760, 240, 11760, 9000] and Z["path"][2] - Z["path"][0] == 1200
    assert len(Y["drains"]) == 2 and not [u for u in b["unknowns"] if u["blocking"]]
    assert {"围墙", "车道", "排水", "标高", "拆除"} <= {u["topic"] for u in b["unknowns"]}
    # a yard job with no size asks for it; the plaza job without a size still asks for the plaza
    assert [u["key"] for u in sw.build_brief("后院做园路和花池，铺透水砖", [])["unknowns"] if u["blocking"]] == ["yard.size"]
    b2 = sw.build_brief("广场铺户外瓷砖，新建两步台阶，周边做排水沟，画施工图", [])
    assert [u["key"] for u in b2["unknowns"] if u["blocking"]] == ["plaza.size"] and "yard" not in b2["site"]


# ------------------------------------------------------------------------------------------------ quantities + sheets

def test_facade_quantities(sw):
    b = sw.build_brief(SHOP, [])
    q = {r["key"]: r for r in b["quantities"]}
    assert q["scaffold"]["qty"] == 66.0                                   # 8 × (8.1 + 0.15)
    # openings and the sign (+3.150～+4.350, across the +3.600 zone line) are deducted from the zone they fall in
    assert q["wall_lower"]["qty"] == round(8 * 3.75 - 2.4 * 2.7 - 1.9 * 2.4 * 2 - 8 * 0.45, 2)
    assert q["wall_upper"]["qty"] == round(8 * 4.5 - 1.5 * 1.5 * 3 - 8 * 0.75, 2)
    assert q["open_M1"]["qty"] == 1 and q["open_C1"]["qty"] == 2 and q["open_C2"]["qty"] == 3
    assert q["canopy"]["qty"] == round(3.6 * 1.2, 2) and q["sign"]["qty"] == 9.6 and q["letters"]["qty"] == 4
    assert "demo_wall" in q and "demo_sign" in q and q["coping"]["qty"] == 8.0
    sheets = sw.plan_sheets(b)
    assert [s["no"] for s in sheets] == [f"WL-{i:02d}" for i in range(8)]
    assert [s["title"] for s in sheets] == ["图纸目录及设计说明", "外立面现状及拆改图", "外立面装修立面图", "门头平面图", "门头剖面图",
                                            "门窗表及门窗大样图", "节点大样图", "工程量表"]
    assert [t for t, _ in sw.TEMPLATES["facade"]] == [s["key"] for s in sheets]


def test_yard_quantities(sw):
    q = {r["key"]: r for r in sw.build_brief(YARD, [])["quantities"]}
    assert q["pave_drive"]["qty"] == round(3 * 8.76, 2) and q["pave_path"]["qty"] == round(1.2 * 6.36, 2)
    assert q["pave_patio"]["qty"] == round(8.52 * 2.4, 2)
    assert q["drain"]["qty"] == 4.2 and q["pit"]["qty"] == 1 and q["wall"]["qty"] == 25.32
    assert q["lawn"]["qty"] > 30 and q["curb"]["qty"] > 20 and "bed_wall" in q and "demo" in q


def test_facade_set_builds_clean(shop_set):
    b, spec, rep = shop_set
    assert rep["ok"], rep["errors"][:10]
    assert spec["job_kind"] == "facade" and len(rep["sheets"]) == 8 and rep["files"]["pdf_pages"] == 8
    req = {r["what"]: r for r in rep["requirements"]}
    assert all(r["ok"] for r in rep["requirements"]), [r for r in rep["requirements"] if not r["ok"]]
    assert req["门窗洞口"]["found"] == 6 and req["每种门窗一个立面大样"]["found"] == 3
    assert req["门头宽 8000 尺寸标注"]["ok"] and req["雨棚出挑 1200"]["ok"] and req["店招字样"]["ok"]
    sh = {s["key"]: s for s in spec["sheets"]}
    tags = {e.get("tag") for e in sh["elev"]["views"][0]["entities"]}
    assert {"finish", "opening", "sign", "canopy", "level"} <= tags
    mats = {e.get("material") for e in sh["elev"]["views"][0]["entities"] if e.get("type") == "hatch"}
    assert {"石材干挂", "真石漆"} <= mats
    assert sh["doors"]["table"]["rows"][0][0] == "M1" and len(sh["doors"]["table"]["rows"]) == 3
    assert len(sh["detail"]["views"]) == 3 and len(sh["section"]["views"]) == 2
    assert all(s["scales"] for s in rep["sheets"] if s["key"] not in ("cover", "qty"))


def test_yard_set_builds_clean(yard_set):
    b, spec, rep = yard_set
    assert rep["ok"], rep["errors"][:10]
    assert spec["job_kind"] == "yard" and [s["no"] for s in rep["sheets"]] == [f"JS-{i:02d}" for i in range(8)]
    assert all(r["ok"] for r in rep["requirements"]), [r for r in rep["requirements"] if not r["ok"]]
    sh = {s["key"]: s for s in spec["sheets"]}
    pav = [e for e in sh["paving"]["views"][0]["entities"] if e.get("tag") == "paving"]
    assert {e["material"] for e in pav} == {"透水砖车行", "透水砖人行", "花岗岩"}
    assert all(not e.get("holes") for v in sh["paving"]["views"] for e in v["entities"] if e.get("type") == "hatch" and e.get("pattern") == "tile")
    assert len(sh["section"]["views"]) == 4 and len(sh["detail"]["views"]) == 3


def test_presentation_pdfs_build(sw, tmp_path):
    for p, name in ((SHOP, "门头"), (YARD, "庭院")):
        b, spec, rep = _build(sw, p, tmp_path / name, name, style="presentation")
        if rep["files"].get("style") != "presentation":
            pytest.skip("matplotlib not available")
        assert rep["ok"] and rep["files"]["pdf_pages"] == 8 and (tmp_path / name / f"{name}-plain.pdf").exists()
    st = _load("sheetstyle")
    assert st.material_tint("石材干挂") and st.material_tint("真石漆") and st.material_tint("透水砖车行")
    assert st.material_tint("C20混凝土垫层") is None and st.material_tint("素土夯实") is None and st.material_tint("面层及结合层") is None


# ------------------------------------------------------------------------------------------------ regression

def test_plaza_path_unchanged(sw):
    """the plaza brief still goes to _SiteGeom: same sheets, same spec as before (no exterior keys)."""
    b = sw.build_brief(PLAZA, [])
    assert "facade" not in b["site"] and "yard" not in b["site"]
    sheets = sw.plan_sheets(b)
    assert [s["no"] for s in sheets][0] == "JS-00" and sheets[4]["title"] == "升旗台平面、立面、剖面图"
    spec = sw.spec_from_brief(b)
    assert "job_kind" not in spec and spec["sheets"][1]["key"] == "site_plan"
    assert any(e.get("tag") == "tree_remove" for e in spec["sheets"][1]["views"][0]["entities"])


def test_plaza_png_byte_identical_to_main(sw, tmp_path):
    import subprocess
    pytest.importorskip("ezdxf")
    base = tmp_path / "base"
    base.mkdir()
    r = subprocess.run(f"git -C {ROOT} archive 3c847d6 skills/cad-drawing | tar -x -C {base}", shell=True)
    if r.returncode:
        pytest.skip("main @3c847d6 not available")
    # 3.9.97: the title block's 说明 no longer says "AI 生成" (user request); apply the same text change to main's copy
    for f in ("sheetset.py", "sheetstyle.py"):
        q = base / "skills/cad-drawing" / f
        q.write_text(q.read_text(encoding="utf-8").replace("AI 生成，须专业人员", "须专业人员"), encoding="utf-8")
    code = ("import sys,json,os;sys.path.insert(0,sys.argv[1]);os.environ['DRAWKIT_DWG']='0';import sitework as sw,sheetset as ss;"
            "b=sw.build_brief(open(sys.argv[3],encoding='utf-8').read(),[]);s=sw.spec_from_brief(b);"
            "json.dump(s,open(sys.argv[2]+'/spec.json','w'),ensure_ascii=False,sort_keys=True);"
            "ss.build_set(s,sys.argv[2],'p',dxf=False,style='plain')")
    pf = tmp_path / "plaza.txt"
    pf.write_text(PLAZA, encoding="utf-8")
    outs = []
    for kit, d in ((base / "skills/cad-drawing", tmp_path / "a"), (KIT, tmp_path / "b")):
        d.mkdir()
        subprocess.run([sys.executable, "-c", code, str(kit), str(d), str(pf)], check=True, env=dict(os.environ, PYTHONHASHSEED="0"),
                       timeout=110)
        outs.append(d)
    a, b = outs
    assert (a / "spec.json").read_bytes() == (b / "spec.json").read_bytes()
    pngs = sorted(p.name for p in a.glob("p-JS-*.png"))
    assert len(pngs) == 9
    for n in pngs:
        assert (a / n).read_bytes() == (b / n).read_bytes(), n


def test_interior_tracing_untouched(tmp_path):
    pytest.importorskip("ezdxf")
    os.environ["DRAWKIT_DWG"] = "0"
    dk = _load("drawkit")
    spec = tmp_path / "spec.json"
    shutil.copy(KIT / "examples" / "xinda-g-108.spec.json", spec)
    rep = dk.run_build(str(spec), str(tmp_path), "plan")
    assert rep.get("kind") != "sheet_set" and (rep.get("files") or {}).get("png")
    for f in ("drawkit.py", "drawauto.py", "drawtrace.py", "sheetset.py"):
        t = (KIT / f).read_text(encoding="utf-8")
        assert "import exterior" not in t and "import facade" not in t and "import yard" not in t and "_ext()" not in t


def test_kit_files_ship_exterior_modules():
    sys.path.insert(0, str(ROOT / "services" / "agent-runtime"))
    from agent_runtime import drawing
    for rel in ("exterior.py", "facade.py", "yard.py"):
        assert rel in drawing.KIT_FILES and (drawing.KIT_DIR / rel).exists(), rel
        assert rel in drawing.install_command("v")
    files = drawing.kit_files()
    assert "def facade_vote" in files["exterior.py"] and "class Geom" in files["facade.py"] and "class Geom" in files["yard.py"]


def test_sitework_loads_by_path_like_the_server(tmp_path):
    """drawing_site loads sitework.py by path under another module name; the exterior modules must still resolve."""
    s = importlib.util.spec_from_file_location("aiw_sitework_x", KIT / "sitework.py")
    m = importlib.util.module_from_spec(s)
    s.loader.exec_module(m)
    b = m.build_brief(SHOP, [])
    assert b["type"] == "facade" and len(m.spec_from_brief(b)["sheets"]) == 8
    (tmp_path / "brief.json").write_text(json.dumps(b, ensure_ascii=False), encoding="utf-8")
    assert m._cmd(["spec", str(tmp_path / "brief.json"), "--out", str(tmp_path / "spec.json")]) == 0


def test_title_block_has_no_ai_wording():
    for f in ("sheetset.py", "sheetstyle.py"):
        t = (KIT / f).read_text(encoding="utf-8")
        assert "AI 生成" not in t and "AI生成" not in t
        assert "须专业人员复核签字后使用" in t
