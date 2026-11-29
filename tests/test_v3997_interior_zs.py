"""3.9.97: interior 装修施工图 drawn parametrically (skills/cad-drawing/interior.py).

An interior job with geometry (rooms with W×D in the text, or a traced floor-plan spec) gets every ZS sheet drawn from
the brief - 原始平面及拆改 / 平面布置 / 地面铺装 / 天花 / 水电点位 / 立面 / 节点 / 工程量 - instead of empty slots the model filled
freehand. Jobs without geometry keep the old route (blocking main_dims). The floor-plan tracer and the site route are
untouched.
"""
import hashlib
import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
KIT = ROOT / "skills" / "cad-drawing"

PROMPT = ("两室一厅住宅装修施工图，建筑面积约85㎡，层高2.8m，外墙240、内墙120。\n"
          "客厅 4.0×4.2，玻化砖800×800，吊顶跌级200，带灯带，电视墙做岩板；\n"
          "餐厅 4.0×3.8，玻化砖800×800，石膏线平顶；\n"
          "主卧 3.6×4.2，实木复合地板，石膏线，床头墙做硬包；\n"
          "次卧 3.0×4.2，实木复合地板，石膏线平顶；\n"
          "厨房 2.4×2.6，防滑砖300×600，墙面瓷砖300×600，铝扣板吊顶；\n"
          "卫生间 2.4×2.6，防滑砖300×300，墙砖300×600，铝扣板吊顶；\n"
          "入户 1.8×2.6，玻化砖800×800；\n"
          "阳台 4.0×1.5，防滑砖300×300。\n"
          "拆除厨房与过道之间的隔墙，改为玻璃推拉门1500；入户与过道之间新砌100厚轻钢龙骨隔墙。")

PLAZA = ("图1是设计，图2是原图，工程概况：移除左右两边6棵椰子树，广场长27.9m×宽15.8m＝440.82㎡（含与篮球场斜接面积），"
         "原地面为红土。做法：地面基础处理→铺贴户外瓷砖→新建升旗台（围栏为大理石柱子）、（广场整体抬高，临水泥路一侧设2步通宽台阶）；"
         "广场后斜坡（长13.5m×宽5m×高1.6m）回填后铺草坪，游泳池和广场、广场和篮球场的连接处做排水，根据以上情况绘制施工图")


def _load(name):
    sys.path.insert(0, str(KIT))
    s = importlib.util.spec_from_file_location(name, KIT / f"{name}.py")
    m = importlib.util.module_from_spec(s)
    s.loader.exec_module(m)
    return m


@pytest.fixture(scope="module")
def sw():
    return _load("sitework")


@pytest.fixture(scope="module")
def it_mod():
    return _load("interior")


@pytest.fixture(scope="module")
def brief(sw):
    return sw.build_brief(PROMPT, [])


@pytest.fixture(scope="module")
def geom(it_mod, brief):
    return it_mod.InteriorGeom(brief["interior"])


@pytest.fixture(scope="module")
def spec(sw, brief):
    return sw.spec_from_brief(brief)


@pytest.fixture(scope="module")
def built(spec, tmp_path_factory):
    pytest.importorskip("ezdxf")
    pytest.importorskip("PIL")
    os.environ["DRAWKIT_DWG"] = "0"
    ss = _load("sheetset")
    out = tmp_path_factory.mktemp("zs")
    return ss.build_set(json.loads(json.dumps(spec)), out, "装修施工图", style="plain"), out


# ------------------------------------------------------------------------------------------------ parser

def test_parse_rooms_finishes_alterations(it_mod):
    px = it_mod.parse(PROMPT)
    by = {r["name"]: r for r in px["rooms"]}
    assert set(by) >= {"客厅", "餐厅", "主卧", "次卧", "厨房", "卫生间", "入户", "阳台"}
    assert (by["客厅"]["W"], by["客厅"]["D"]) == (4000, 4200)
    assert by["客厅"]["floor"]["key"] == "tile" and by["客厅"]["floor"]["size"] == [800, 800]
    assert by["客厅"]["ceiling"]["type"] == "drop" and by["客厅"]["ceiling"]["drop"] == 200 and by["客厅"]["ceiling"]["strip"]
    assert by["客厅"]["feature"]["name"] == "岩板"
    assert by["餐厅"]["ceiling"]["type"] == "cornice"
    assert by["主卧"]["floor"]["key"] == "wood"
    assert by["厨房"]["wall"]["key"] == "tile" and by["厨房"]["wall"]["size"] == [300, 600]
    assert by["卫生间"]["floor"]["size"] == [300, 300] and by["厨房"]["ceiling"]["type"] == "alu"
    assert px["H"] == 2800 and px["walls"] == {"exterior": 240, "interior": 120}
    assert px["counts"]["bed"] == 2
    d = px["demolish"][0]
    assert (d["a"], d["b"]) == ("厨房", "过道") and d["door"] == {"type": "sliding", "w": 1500, "name": "玻璃推拉门"}
    n = px["new"][0]
    assert (n["a"], n["b"], n["t"], n["material"]) == ("入户", "过道", 100, "轻钢龙骨")
    assert all(f["source"] == "用户文字" and f["quote"] for f in px["facts"])


def test_tile_size_is_not_a_room_size(it_mod):
    px = it_mod.parse("卧室装修：主卧 3600×4200 铺 800×800 地砖，次卧 3.0×3.3，木地板")
    by = {r["name"]: r for r in px["rooms"]}
    assert (by["主卧"]["W"], by["主卧"]["D"]) == (3600, 4200)
    assert by["主卧"]["floor"]["size"] == [800, 800]
    assert (by["次卧"]["W"], by["次卧"]["D"]) == (3000, 3300)


def test_routing_interior_and_no_geometry_keeps_old_route(sw, it_mod):
    assert sw.classify(PROMPT)["type"] == "interior"
    b = sw.build_brief("客厅吊顶和卫生间墙面翻新，出装修施工图", [])
    assert b["type"] == "interior" and "interior" not in b
    assert [u["key"] for u in b["unknowns"] if u["blocking"]] == ["main_dims"]
    assert it_mod.build("客厅吊顶和卫生间墙面翻新") is None


def test_brief_unknowns_defaults_listed(brief):
    assert brief["type"] == "interior" and brief["interior"]["source"] == "text"
    assert not [u for u in brief["unknowns"] if u["blocking"]]
    keys = {u["key"] for u in brief["unknowns"]}
    assert {"layout", "corridor", "levels", "furniture", "points", "demolish"} <= keys
    assert "walls" not in keys and "H" not in keys          # given in the text
    assert brief["project"] == "2室1厅住宅装修工程"


# ------------------------------------------------------------------------------------------------ geometry

def test_layout_walls_and_alterations(geom):
    names = {r["name"]: r for r in geom.rooms}
    assert set(names) >= {"客厅", "餐厅", "主卧", "次卧", "厨房", "卫生间", "入户", "阳台", "过道"}
    assert geom.ext == (0.0, -1500.0, 10600.0, 8000.0)
    st = {s["status"] for s in geom.segs}
    assert st == {"existing", "demolish", "new"}
    dm = [s for s in geom.segs if s["status"] == "demolish"]
    assert len(dm) == 1 and set(dm[0]["rooms"]) == {names["厨房"]["id"], names["过道"]["id"]}
    nw = [s for s in geom.segs if s["status"] == "new" and not s.get("new_of")]
    assert nw and nw[0]["t"] == 100
    ext = [s for s in geom.segs if s["ext"] and geom.by_id[s["rooms"][0]]["type"] != "balcony"]
    assert all(s["t"] == 240 for s in ext)
    # living / dining / corridor / entry are one open space: no wall between them
    assert all(s["open"] for s in geom.segs if set(s["rooms"]) == {names["客厅"]["id"], names["餐厅"]["id"]})
    assert names["客厅"]["area"] == pytest.approx(15.56, abs=0.05)


def test_openings_furniture_points(geom):
    doors = [o for o in geom.ops if o["kind"] == "door"]
    assert sum(1 for o in doors if o.get("entrance")) == 1
    assert any(o.get("new") and o["type"] == "sliding" and o["w"] == 1500 for o in doors)
    for r in geom.rooms:
        if r["type"] in ("bed", "bath"):
            assert any(o.get("into") == r["id"] for o in doors), r["name"]
    types = [f["type"] for f in geom.furn]
    for t in ("bed", "wardrobe", "sofa", "tv_cabinet", "dining_table", "counter", "sink", "stove", "fridge", "toilet", "basin", "shower",
              "washer", "shoe_cabinet"):
        assert t in types, t
    assert types.count("bed") == 2
    for f in geom.furn:     # inside its room
        n = geom.by_id[f["room"]]["net"]
        b = f["box"]
        assert n[0] - 1 <= b[0] and n[1] - 1 <= b[1] and b[2] <= n[2] + 1 and b[3] <= n[3] + 1, f
    k = [p["kind"] for p in geom.points]
    assert k.count("box_strong") == 1 and k.count("box_weak") == 1
    assert k.count("socket_ac") == 3 and k.count("cold") >= 5 and k.count("drain_floor") >= 2
    assert all(p["h"] > 0 for p in geom.points if not p.get("floor"))


def test_elevations_match_plan(geom):
    t = [e["title"] for e in geom.elevs]
    assert t == ["客厅电视背景墙立面", "客厅沙发背景墙立面", "主卧床头背景墙立面", "厨房展开立面", "卫生间展开立面"]
    assert [e["letter"] for e in geom.elevs] == list("ABCDE")
    tv = next(f for f in geom.furn if f["type"] == "tv_cabinet")
    assert geom.elevs[0]["sides"] == [tv["side"]]
    assert geom.elevs[3]["unfold"] and len(geom.elevs[3]["sides"]) >= 2


# ------------------------------------------------------------------------------------------------ sheets

EXPECT_TAGS = {"plan": ("wall", "wall_demolish", "wall_new", "door", "window"), "layout": ("furniture", "room_label", "elev_index"),
               "floor": ("floor_tile", "floor_wood", "waterproof", "threshold", "start_point", "drain"),
               "ceiling": ("ceiling_drop", "strip", "cornice", "light"), "elec": ("socket", "switch", "box_strong", "water", "weak"),
               "elev": ("ceiling_line", "skirting", "feature", "opening", "elev_furn"), "elev2": ("wall_tile", "elev_furn"), "detail": ("detail", "waterproof")}


def _tags(view):
    return {e.get("tag") for e in view["entities"] if e.get("tag")}


def test_every_sheet_has_views_with_expected_tags(spec):
    keys = [s["key"] for s in spec["sheets"]]
    assert keys == ["cover", "plan", "layout", "floor", "ceiling", "elec", "elev", "elev2", "detail", "qty"]
    assert [s["no"] for s in spec["sheets"]] == [f"ZS-{i:02d}" for i in range(10)]
    by = {s["key"]: s for s in spec["sheets"]}
    for k, tags in EXPECT_TAGS.items():
        got = set().union(*[_tags(v) for v in by[k]["views"]])
        assert set(tags) <= got, (k, set(tags) - got)
    assert len(by["elev"]["views"]) == 3 and len(by["elev2"]["views"]) == 2 and len(by["detail"]["views"]) == 4
    assert by["elev"]["views"][0]["title"].startswith("A ")
    # material keys for 精排: zones + hatch materials
    zones = {e.get("material") for v in by["floor"]["views"] for e in v["entities"] if e["type"] == "zone"}
    assert {"tile", "wood", "wet"} <= zones
    mats = {e.get("material") for v in by["floor"]["views"] for e in v["entities"] if e["type"] == "hatch"}
    assert {"玻化砖", "实木复合地板", "门槛石"} <= mats
    assert any("（" in e["text"] for v in by["floor"]["views"] for e in v["entities"] if e["type"] == "label")   # 名称（规格）
    assert by["cover"]["layout"] == "cover" and by["cover"]["notes2"]


def test_quantities(sw, brief, geom):
    q = {r["key"]: r for r in brief["quantities"]}
    assert len(q) == len(brief["quantities"])                     # one row per key (quote matching)
    assert q["floor_tile:玻化砖800x800"]["unit"] == "㎡" and q["floor_wood:实木复合地板"]["qty"] == pytest.approx(25.27, abs=0.1)
    for k in ("wall_paint", "wall_tile", "ceil_drop", "strip", "cornice", "ceil_alu", "skirting", "waterproof", "threshold", "doors",
              "window", "demolish", "new_wall", "pt_socket_all", "pt_switch", "pt_water", "lights"):
        assert k in q and q[k]["qty"] > 0, k
    assert q["demolish"]["qty"] == pytest.approx(2.4 * 2.8, abs=0.01)
    assert q["new_wall"]["qty"] == pytest.approx(1.8 * 2.8, abs=0.01)
    floor_total = sum(r["qty"] for k, r in q.items() if k.startswith("floor_"))
    assert floor_total == pytest.approx(sum(r["area"] for r in geom.rooms), abs=0.05)
    assert q["pt_socket_all"]["qty"] == sum(1 for p in geom.points if p["kind"].startswith("socket"))


def test_set_builds_clean_and_requirements_pass(built):
    rep, out = built
    assert rep["ok"], rep["errors"][:5]
    assert all(r["ok"] for r in rep["requirements"])
    assert {s["paper"] for s in rep["sheets"]} == {"A3"}
    assert len(rep["files"]["pngs"]) == 10 and Path(rep["files"]["dxf"]).exists()


def test_presentation_render(spec, tmp_path):
    pytest.importorskip("matplotlib")
    pytest.importorskip("ezdxf")
    os.environ["DRAWKIT_DWG"] = "0"
    ss = _load("sheetset")
    sp = json.loads(json.dumps(spec))
    sp["sheets"] = [s for s in sp["sheets"] if s["key"] in ("layout", "floor")]
    rep = ss.build_set(sp, tmp_path, "zs")
    assert rep["files"].get("style") == "presentation" and rep["files"]["pdf_pages"] == 2


def test_traced_floor_plan_as_geometry(sw, it_mod, tmp_path):
    plan = json.loads((KIT / "examples" / "xinda-g-108.spec.json").read_text(encoding="utf-8"))
    before = json.dumps(plan, sort_keys=True)
    b = sw.build_brief("按这张户型图出装修施工图：客厅吊顶跌级200带灯带，卧室木地板，厨卫铝扣板吊顶。", [], plan=plan)
    assert json.dumps(plan, sort_keys=True) == before            # the spec is read, not changed
    assert b["type"] == "interior" and b["interior"]["source"] == "plan"
    G = it_mod.InteriorGeom(b["interior"])
    assert G.ext == (0.0, 0.0, 10100.0, 13700.0)
    by = {r["name"]: r for r in G.rooms}
    assert by["客厅"]["ceiling"]["type"] == "drop" and by["主卧"]["floor"]["key"] == "wood"
    assert len([o for o in G.ops if o["kind"] == "door"]) >= 7 and len(G.furn) >= 15
    spec = sw.spec_from_brief(b)
    pytest.importorskip("ezdxf")
    os.environ["DRAWKIT_DWG"] = "0"
    rep = _load("sheetset").build_set(spec, tmp_path, "xinda", style="plain")
    assert rep["ok"], rep["errors"][:5]


# ------------------------------------------------------------------------------------------------ regressions

def test_site_route_unchanged(sw):
    b = sw.build_brief(PLAZA, [])
    assert b["type"] == "site" and "interior" not in b
    assert [s["key"] for s in sw.plan_sheets(b)][:3] == ["cover", "site_plan", "paving"]
    sp = sw.spec_from_brief(b)
    assert sp["job_type"] == "site" and sp["sheets"][1]["views"][0]["title"] == "总平面及拆除平面图"
    assert sw.classify("户型照片照着描图，三室两厅")["type"] == "floor_plan"


def test_floor_plan_tracer_untouched():
    for f in ("drawkit.py", "drawauto.py", "drawtrace.py"):
        assert "import interior" not in (KIT / f).read_text(encoding="utf-8")


def test_floor_plan_build_byte_identical_to_reference(tmp_path):
    """the xinda floor plan built by drawkit is the same as the 3.9.96 build (PNG hash recorded on main 3c847d6)."""
    pytest.importorskip("ezdxf")
    pytest.importorskip("PIL")
    ref = os.environ.get("AIW_XINDA_REF_PNG")
    if not ref or not Path(ref).exists():
        pytest.skip("reference PNG from main not provided (AIW_XINDA_REF_PNG)")
    import shutil
    import subprocess
    sp = tmp_path / "x.spec.json"
    shutil.copy(KIT / "examples" / "xinda-g-108.spec.json", sp)
    shutil.copy(KIT / "examples" / "12-031de1aca2dd.JPG", tmp_path)
    env = dict(os.environ, PYTHONHASHSEED="0", DRAWKIT_DWG="0")
    subprocess.run([sys.executable, str(KIT / "drawkit.py"), "build", str(sp), "--out", str(tmp_path / "o"), "--name", "plan"],
                   env=env, capture_output=True, timeout=110)
    h = lambda p: hashlib.md5(Path(p).read_bytes()).hexdigest()   # noqa: E731
    assert h(tmp_path / "o" / "plan.png") == h(ref)


def test_kit_files_ship_interior():
    sys.path.insert(0, str(ROOT / "services" / "agent-runtime"))
    from agent_runtime import drawing
    assert "interior.py" in drawing.KIT_FILES and (drawing.KIT_DIR / "interior.py").exists()
    assert "interior.py" in drawing.install_command("v")
    assert "interior.py" in drawing.kit_files()


def test_sitework_loads_interior_by_path(sw):
    """the server loads sitework.py by path as aiw_sitework; interior.py must be found next to it."""
    s = importlib.util.spec_from_file_location("aiw_sitework_t", KIT / "sitework.py")
    m = importlib.util.module_from_spec(s)
    s.loader.exec_module(m)
    b = m.build_brief(PROMPT, [])
    assert b.get("interior") and m.spec_from_brief(b)["job_type"] == "interior"
