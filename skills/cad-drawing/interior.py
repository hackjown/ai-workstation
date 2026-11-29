#!/usr/bin/env python3
"""interior: 装修施工图 (interior renovation construction drawings), fully parametric (v3.9.97).

Until now an interior 施工图 job got the cover, the quantity table and EMPTY sheet slots the model filled freehand
(hand-placed coordinates, no walls, no dims). This module is the interior counterpart of sitework._SiteGeom:

  parse(prompt)                 -> rooms (name, W×D, 层高, finishes, ceiling, windows/doors), 拆除/新砌 walls, wall
                                   thicknesses, 户型 counts (两室一厅) - each fact with the words it came from
  from_plan(spec)               -> the same model from a traced floor-plan spec (drawkit / drawtrace kind floor_plan:
                                   rooms, walls, doors, windows, furniture); read only, the tracer is not touched
  build(prompt, plan=None)      -> brief["interior"] + unknowns / derived / conflicts (every default 待确认)
  InteriorGeom(it)              -> walls (existing / demolish / new), openings, furniture, electrical + water points,
                                   ceilings; sheet_plan / sheet_layout / sheet_floor / sheet_ceiling / sheet_elec /
                                   sheet_elev / sheet_elev2 / sheet_detail -> sheetset views (model mm, y up)
  quantities(it) / requirements(it) / plan_sheets(brief) / spec_from_brief(brief)

Pure stdlib (the server imports it through sitework for the brief and the drafted spec). Geometry is model mm with
y up (north up): text layouts put the living room and the bedrooms on the south band, a corridor in the middle and
kitchen / entry / bath on the north band; a traced plan keeps its own geometry.
"""
from __future__ import annotations

import math
import re

VERSION = "1.0"

# ============================================================================================ vocabulary

ROOM_WORDS = [("客餐厅", "living"), ("起居室", "living"), ("客厅", "living"), ("餐厅", "dining"), ("主卧室", "bed"), ("主卧", "bed"),
              ("次卧室", "bed"), ("次卧", "bed"), ("儿童房", "bed"), ("老人房", "bed"), ("客卧", "bed"), ("卧室", "bed"),
              ("书房", "study"), ("厨房", "kitchen"), ("主卫", "bath"), ("次卫", "bath"), ("公卫", "bath"), ("卫生间", "bath"),
              ("洗手间", "bath"), ("生活阳台", "balcony"), ("景观阳台", "balcony"), ("阳台", "balcony"), ("入户花园", "entry"),
              ("入户", "entry"), ("玄关", "entry"), ("过道", "corridor"), ("走廊", "corridor"), ("衣帽间", "storage"),
              ("储藏间", "storage"), ("储物间", "storage")]
_ROOM_RE = re.compile("|".join(re.escape(w) for w, _ in sorted(ROOM_WORDS, key=lambda x: -len(x[0]))))
TYPE_OF = dict(ROOM_WORDS)
PUBLIC = ("living", "dining", "entry", "corridor")
WET = ("kitchen", "bath", "balcony")
TYPE_CN = {"living": "客厅", "dining": "餐厅", "bed": "卧室", "study": "书房", "kitchen": "厨房", "bath": "卫生间",
           "balcony": "阳台", "entry": "玄关", "corridor": "过道", "storage": "储藏间"}

# default finishes per room type: floor (key, name, size), wall, ceiling - always listed as 待确认 when used
DEFAULTS = {
    "living": {"floor": ("tile", "玻化砖", [800, 800]), "wall": ("paint", "白色乳胶漆", None),
               "ceiling": {"type": "drop", "drop": 200, "strip": True}},
    "dining": {"floor": ("tile", "玻化砖", [800, 800]), "wall": ("paint", "白色乳胶漆", None),
               "ceiling": {"type": "cornice", "strip": False}},
    "entry": {"floor": ("tile", "玻化砖", [800, 800]), "wall": ("paint", "白色乳胶漆", None),
              "ceiling": {"type": "flat", "strip": False}},
    "corridor": {"floor": ("tile", "玻化砖", [800, 800]), "wall": ("paint", "白色乳胶漆", None),
                 "ceiling": {"type": "flat", "strip": False}},
    "bed": {"floor": ("wood", "实木复合地板", [1210, 165]), "wall": ("paint", "白色乳胶漆", None),
            "ceiling": {"type": "cornice", "strip": False}},
    "study": {"floor": ("wood", "实木复合地板", [1210, 165]), "wall": ("paint", "白色乳胶漆", None),
              "ceiling": {"type": "cornice", "strip": False}},
    "storage": {"floor": ("wood", "实木复合地板", [1210, 165]), "wall": ("paint", "白色乳胶漆", None),
                "ceiling": {"type": "flat", "strip": False}},
    "kitchen": {"floor": ("tile", "防滑砖", [300, 600]), "wall": ("tile", "墙砖", [300, 600]),
                "ceiling": {"type": "alu", "strip": False, "level": 2400}},
    "bath": {"floor": ("tile", "防滑砖", [300, 300]), "wall": ("tile", "墙砖", [300, 600]),
             "ceiling": {"type": "alu", "strip": False, "level": 2400}},
    "balcony": {"floor": ("tile", "防滑砖", [300, 300]), "wall": ("paint", "外墙涂料", None),
                "ceiling": {"type": "flat", "strip": False}},
}
DEFAULT_SIZE = {"living": (4000, 4500), "dining": (3000, 2800), "bed": (3300, 3600), "study": (2700, 3000),
                "kitchen": (2400, 3000), "bath": (1800, 2400), "balcony": (3600, 1500), "entry": (1500, 2400),
                "corridor": (1200, 1200), "storage": (1500, 1500)}
CEIL_CN = {"flat": "平顶", "drop": "跌级吊顶", "cornice": "石膏线平顶", "alu": "铝扣板吊顶"}

GENERIC = {
    "floor_tile": ["地砖面层（按材料表），专用勾缝剂", "30厚1:3干硬性水泥砂浆结合层", "素水泥浆一道", "原结构楼板"],
    "floor_wood": ["实木复合地板（锁扣）", "3厚防潮垫", "20厚1:2.5水泥砂浆找平", "原结构楼板"],
    "floor_wet": ["防滑地砖面层", "30厚1:3干硬性水泥砂浆", "1.5厚JS防水涂料（墙面上翻300，淋浴区1800）", "1:3水泥砂浆找坡（≥1%坡向地漏）",
                  "原结构楼板"],
    "ceiling_drop": ["9.5厚纸面石膏板（满刮腻子、乳胶漆两遍）", "轻钢龙骨 C50 主龙骨@900，副龙骨@400", "Φ8 镀锌吊杆@1200", "原结构楼板"],
    "wall_paint": ["白色乳胶漆两遍", "耐水腻子两遍", "原墙基层处理（拉毛/界面剂）"],
}

_UNIT = r"(mm|cm|m|米|毫米|厘米)?"
_DIM = re.compile(r"(\d+(?:\.\d+)?)\s*" + _UNIT + r"\s*[×xX*＊]\s*(\d+(?:\.\d+)?)\s*" + _UNIT)
_MATWORD = re.compile(r"^\s*(?:的)?\s*(?:mm)?\s*(?:浅|深|白|灰|米|暖)?[\u4e00-\u9fa5]{0,3}?(砖|瓷|石|岩板|板|地板|格|饰面)")
_CN = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5}


def _f(v):
    return float(v)


def _mm(v, unit):
    u = (unit or "").lower()
    if u in ("mm", "毫米"):
        return v
    if u in ("cm", "厘米"):
        return v * 10
    if u in ("m", "米"):
        return v * 1000
    return v * 1000 if v < 30 else v


def _r2(x):
    return round(float(x) + 1e-9, 2)


# ============================================================================================ text parsing

def _room_dims(seg):
    """the room's W×D in a segment of text (metres or mm); tile sizes ('800×800 玻化砖') are skipped."""
    for m in _DIM.finditer(seg):
        a, ua, b, ub = _f(m.group(1)), m.group(2), _f(m.group(3)), m.group(4)
        unit = ua or ub
        after = seg[m.end():m.end() + 8]
        if not unit and a >= 100 and _MATWORD.match(after):
            continue
        if not unit and a >= 100 and b >= 100 and (a < 1500 or b < 1500):
            continue
        W, D = _mm(a, ua or unit), _mm(b, ub or unit)
        if 600 <= W <= 20000 and 600 <= D <= 20000:
            return round(W), round(D), m
    return None


def _material(seg, wall=False):
    """floor (or wall) material in a room segment -> {key, name, size} or None."""
    if wall:
        m = re.search(r"墙(?:面|砖)\s*(?:做|采用|为|用|贴|铺)?\s*(?:(\d{3,4})\s*[×xX*]\s*(\d{3,4})\s*)?(?:的)?"
                      r"(乳胶漆|墙纸|壁纸|墙布|硅藻泥|艺术漆|瓷砖|墙砖|釉面砖|护墙板|木饰面|岩板)?", seg)
        if m and (m.group(3) or m.group(1)):
            name = m.group(3) or "墙砖"
            key = "tile" if re.search(r"砖|瓷|岩板", name) else ("wood" if re.search(r"木|护墙", name) else "paint")
            size = [int(m.group(1)), int(m.group(2))] if m.group(1) else None
            if not size and m.group(3):
                m2 = re.match(r"\s*(\d{3,4})\s*[×xX*]\s*(\d{3,4})", seg[m.end():])
                size = [int(m2.group(1)), int(m2.group(2))] if m2 else None
            size = size or ([300, 600] if key == "tile" else None)
            return {"key": key, "name": name, "size": size, "quote": m.group(0)}
        return None
    s = re.sub(r"墙(?:面|砖)[^，,；;。]*", "", seg)
    s = re.sub(r"(电视|背景|床头|沙发)(背景)?墙[^，,；;。]*", "", s)
    m = re.search(r"((?:实木复合|多层实木|实木|强化复合|强化|复合|SPC|木)?(?:木)?地板)(?!砖)", s)
    if m:
        return {"key": "wood", "name": m.group(1) if len(m.group(1)) > 2 else "实木复合地板", "size": [1210, 165], "quote": m.group(0)}
    m = re.search(r"(?:(\d{3,4})\s*[×xX*]\s*(\d{3,4})\s*(?:mm)?\s*)?(?:的)?(?:浅灰|米白|白色|灰色|暖色)?"
                  r"(玻化砖|瓷砖|地砖|防滑砖|大理石|岩板|仿古砖|木纹砖|通体砖|地板砖|水磨石|微水泥)", s)
    if m:
        name = m.group(3)
        size = [int(m.group(1)), int(m.group(2))] if m.group(1) else None
        if not size:
            m2 = re.match(r"\s*(?:规格)?\s*(\d{3,4})\s*[×xX*]\s*(\d{3,4})", s[m.end():])
            if m2:
                size = [int(m2.group(1)), int(m2.group(2))]
        key = "stone" if name in ("大理石",) else ("terrazzo" if name in ("水磨石", "微水泥") else "tile")
        return {"key": key, "name": name, "size": size, "quote": m.group(0)}
    if "地毯" in s:
        return {"key": "carpet", "name": "地毯", "size": None, "quote": "地毯"}
    return None


def _ceiling(seg):
    c, q = {}, []
    if re.search(r"不吊顶|无吊顶|原顶|平顶", seg):
        c["type"] = "flat"; q.append("平顶")
    if re.search(r"铝扣板|集成吊顶", seg):
        c["type"] = "alu"; q.append("铝扣板")
    if "石膏线" in seg and c.get("type") in (None, "flat"):
        c["type"] = "cornice"; q.append("石膏线")
    m = re.search(r"(跌级|二级|边吊|回字|吊顶)\D{0,4}?(\d{2,3})\s*(?:mm)?(?!\d)", seg)
    if re.search(r"跌级|二级|边吊|回字", seg) or (m and m.group(1) == "吊顶"):
        c["type"] = "drop"
        if m and 50 <= int(m.group(2)) <= 600:
            c["drop"] = int(m.group(2)); q.append(m.group(0))
        else:
            q.append("跌级")
    elif "吊顶" in seg and "type" not in c:
        c["type"] = "drop"; q.append("吊顶")
    if re.search(r"无灯带|不要灯带|不做灯带", seg):
        c["strip"] = False
    elif "灯带" in seg:
        c["strip"] = True; q.append("灯带")
    m = re.search(r"吊顶(?:后)?(?:净高|标高|高度?)\s*(\d(?:\.\d+)?)\s*(m|米)?", seg)
    if m:
        c["level"] = round(_mm(_f(m.group(1)), m.group(2) or "m")); q.append(m.group(0))
    if c:
        c["quote"] = "、".join(q)
    return c or None


def _height(seg):
    m = re.search(r"(?:层高|净高|室内高度?)\s*(?:为|是)?\s*(\d+(?:\.\d+)?)\s*" + _UNIT, seg)
    if m:
        v = _mm(_f(m.group(1)), m.group(2))
        if 2000 <= v <= 6000:
            return round(v), m.group(0)
    return None


def _between(t, verbs):
    """'拆除厨房与过道之间的隔墙，改为玻璃推拉门1800' / '入户与过道之间新砌100厚轻钢龙骨隔墙' -> [{a, b, t, what, tail, quote}]"""
    out = []
    R = r"((?:" + _ROOM_RE.pattern + r")\d?)"
    pats = [re.compile(r"(?:" + verbs + r")\s*" + R + r"\s*(?:与|和|及|跟)\s*" + R + r"\s*(?:之间|中间)?\s*的?"
                       r"\s*(\d{2,3})?\s*(?:厚|mm厚)?\s*([^，,；;。]{0,12}?)(隔墙|墙体|墙)([^；;。]*)"),
            re.compile(R + r"\s*(?:与|和|及|跟)\s*" + R + r"\s*(?:之间|中间)?\s*的?(?:" + verbs + r")\s*(?:一道)?"
                       r"\s*(\d{2,3})?\s*(?:厚|mm厚)?\s*([^，,；;。]{0,12}?)(隔墙|墙体|墙)([^；;。]*)")]
    for pat in pats:
        for m in pat.finditer(t):
            if any(m.start() < o["_end"] and o["_start"] < m.end() for o in out):
                continue
            out.append({"a": m.group(1), "b": m.group(2), "t": int(m.group(3)) if m.group(3) else None, "what": m.group(4) or "",
                        "tail": m.group(6) or "", "quote": m.group(0), "_start": m.start(), "_end": m.end()})
    for o in out:
        o.pop("_start"); o.pop("_end")
    return out


def parse(prompt: str) -> dict:
    """the interior facts in the user's words. -> {rooms, demolish, new, walls, counts, H, project, facts}"""
    t = re.sub(r"【[^】]*】", " ", prompt or "")
    t = t.split("附件（", 1)[0]
    facts = []

    def fact(key, value, quote):
        facts.append({"key": key, "value": value, "source": "用户文字", "quote": quote, "kind": "given"})
    demo = _between(t, r"拆除|拆掉|打掉|敲掉|拆")
    new = _between(t, r"新砌|新建|新做|加砌|砌筑|新增")
    for d in demo:
        door = re.search(r"(玻璃)?(推拉门|移门|折叠门|门洞|垭口|平开门)\D{0,4}(\d{3,4})?", d["tail"])
        if door:
            d["door"] = {"type": "sliding" if re.search(r"推拉|移门|折叠", door.group(2)) else ("opening" if re.search(r"门洞|垭口", door.group(2)) else "swing"),
                         "w": int(door.group(3)) if door.group(3) else None, "name": (door.group(1) or "") + door.group(2)}
        elif re.search(r"开放|打通", d["tail"]):
            d["open"] = True
        fact(f"demolish:{d['a']}-{d['b']}", {k: v for k, v in d.items() if k != "quote"}, d["quote"])
    for d in new:
        mt = re.search(r"轻钢龙骨|轻质|加气块|砌块|红砖|石膏板|玻璃", d["what"] + d["tail"])
        d["material"] = mt.group(0) if mt else None
        dw = re.search(r"(?:留|开)?(门洞|门)\D{0,3}(\d{3,4})", d["tail"])
        if dw:
            d["door"] = {"type": "swing" if dw.group(1) == "门" else "opening", "w": int(dw.group(2)), "name": dw.group(1)}
        fact(f"new_wall:{d['a']}-{d['b']}", {k: v for k, v in d.items() if k != "quote"}, d["quote"])
    clean = t
    for d in demo + new:
        clean = clean.replace(d["quote"], " ")
    walls = {}
    m = re.search(r"外墙\D{0,3}(\d{3})", clean)
    if m:
        walls["exterior"] = int(m.group(1)); fact("walls.exterior", walls["exterior"], m.group(0))
    m = re.search(r"内墙\D{0,3}(\d{2,3})", clean)
    if m:
        walls["interior"] = int(m.group(1)); fact("walls.interior", walls["interior"], m.group(0))
    counts = {}
    m = re.search(r"([1-5一二两三四五])\s*室\s*([0-3一二两三])\s*厅(?:\s*([1-3一二两三])\s*卫)?", clean)
    if m:
        g = lambda v: int(v) if v and v.isdigit() else _CN.get(v or "", 0)   # noqa: E731
        counts = {"bed": g(m.group(1)), "hall": g(m.group(2)), "bath": g(m.group(3)) if m.group(3) else None}
        fact("counts", counts, m.group(0))
    area = re.search(r"(?:建筑面积|面积|约)\s*(\d{2,3}(?:\.\d+)?)\s*(?:㎡|m²|m2|平方米|平米|平)", clean)
    # room segments: from a room word to the next one
    ms = [m for m in _ROOM_RE.finditer(clean)]
    rooms = []
    gH = None
    head = clean[:ms[0].start()] if ms else clean
    h = _height(head)
    if h:
        gH = h[0]; fact("H", gH, h[1])
    for i, m in enumerate(ms):
        end = ms[i + 1].start() if i + 1 < len(ms) else len(clean)
        seg = clean[m.end():end]
        cut = re.search(r"[。\n]", seg)
        seg_c = seg[:cut.start()] if cut else seg
        name = m.group(0)
        if name in ("主卧室", "次卧室"):
            name = name[:2]
        d = _room_dims(seg_c)
        rec = {"name": name, "type": TYPE_OF[m.group(0)], "quote": (name + seg_c).strip(" ，,；;")[:80]}
        if d:
            rec["W"], rec["D"] = d[0], d[1]
        hh = _height(seg_c)
        if hh:
            rec["H"] = hh[0]
        fl = _material(seg_c)
        if fl:
            rec["floor"] = fl
        wl = _material(seg_c, wall=True)
        if wl:
            rec["wall"] = wl
        fw = re.search(r"(电视|背景|床头|沙发)(?:背景)?墙\s*(?:做|采用|为|用|贴)?\s*(岩板|大理石|木饰面|护墙板|硬包|软包|墙纸|壁纸|艺术漆|乳胶漆|瓷砖|石材)", seg_c)
        if fw:
            rec["feature"] = {"wall": fw.group(1), "name": fw.group(2), "quote": fw.group(0)}
        c = _ceiling(seg_c)
        if c:
            rec["ceiling"] = c
        w = re.search(r"(飘窗|落地窗|窗)\s*(?:宽|洞)?\s*(\d+(?:\.\d+)?)\s*(m|米|mm)?", seg_c)
        if w:
            rec["window"] = {"w": round(_mm(_f(w.group(2)), w.group(3))), "kind": w.group(1)}
        dd = re.search(r"门\s*(?:宽|洞)?\s*(\d{3,4})", seg_c)
        if dd:
            rec["door"] = {"w": int(dd.group(1))}
        lv = re.search(r"(?:地面)?(?:降低|下沉|低)\s*(\d{1,3})\s*(?:mm)?", seg_c)
        if lv:
            rec["drop_floor"] = int(lv.group(1))
        has = [k for k in ("W", "H", "floor", "wall", "ceiling", "feature", "window", "door") if k in rec]
        if not has:
            continue
        rooms.append(rec)
        fact(f"room:{name}", {k: v for k, v in rec.items() if k != "quote"}, rec["quote"])
    # the same name twice: 卧室 -> 卧室1 / 卧室2
    seen = {}
    for r in rooms:
        seen[r["name"]] = seen.get(r["name"], 0) + 1
    k = {}
    for r in rooms:
        if seen[r["name"]] > 1:
            k[r["name"]] = k.get(r["name"], 0) + 1
            r["name"] = f"{r['name']}{k[r['name']]}"
    name = None
    mm = re.search(r"(?:工程名称|项目名称|项目|工程)[：:]\s*([^，。；\n]{2,20})", t)
    if mm:
        name = mm.group(1).strip()
    elif counts:
        name = f"{counts['bed']}室{counts['hall']}厅住宅装修工程"
    elif rooms:
        name = "住宅装修工程"
    return {"rooms": rooms, "demolish": demo, "new": new, "walls": walls, "counts": counts, "H": gH,
            "area_m2": _f(area.group(1)) if area else None, "project": name, "facts": facts}


def has_geometry(px: dict) -> bool:
    return sum(1 for r in px.get("rooms") or [] if r.get("W")) >= 2


# ============================================================================================ layout from text

def layout_rooms(px: dict, unknown, derived, conflicts) -> list:
    """rooms with W×D (and defaults for the rooms 「N室N厅」 names but the text does not size) -> polygons.
    South band: living + bedrooms (+ study); middle: corridor; north band: entry, kitchen, bath(s), storage; the dining
    room above the living room; balconies outside the south wall."""
    rooms = [dict(r) for r in px.get("rooms") or []]
    sized = [r for r in rooms if r.get("W")]
    by_type = lambda tp: [r for r in sized if r["type"] == tp]   # noqa: E731
    cnt = px.get("counts") or {}
    added = []

    def add(tp, name, why):
        W, D = DEFAULT_SIZE[tp]
        r = {"name": name, "type": tp, "W": W, "D": D, "default_size": True}
        sized.append(r); added.append(r)
        unknown(f"room.{name}", f"{name}的尺寸（开间×进深）是多少？", f"{name} {W / 1000:g}×{D / 1000:g}m（{why}，常规尺寸）")
    if not by_type("living"):
        add("living", "客厅", "文字未给出客厅尺寸")
    nbed = len(by_type("bed"))
    for i in range(nbed, cnt.get("bed") or 0):
        add("bed", "次卧" if i else "主卧", f"户型为{cnt['bed']}室")
    if not by_type("kitchen"):
        add("kitchen", "厨房", "文字未给出厨房尺寸")
    for i in range(len(by_type("bath")), max(1, cnt.get("bath") or 1)):
        add("bath", "卫生间" if not i else f"卫生间{i + 1}", "文字未给出卫生间尺寸")
    if not by_type("entry"):
        add("entry", "玄关", "入户玄关")
    living = by_type("living")[0]
    beds = sorted(by_type("bed") + by_type("study"), key=lambda r: (0 if r["name"].startswith("主") else 1, -(r["W"] * r["D"])))
    north = by_type("entry") + by_type("kitchen") + by_type("bath") + by_type("storage")
    dining = by_type("dining")
    corr = by_type("corridor")
    balc = by_type("balcony")
    Wl = living["W"]
    south = [living] + beds
    X = sum(r["W"] for r in south)
    Ds = max(r["D"] for r in south)
    Dn = max([r["D"] for r in north] or [2400])
    Dm = corr[0]["D"] if corr else (1200 if beds else 0)
    if not corr and beds:
        unknown("corridor", "卧室门前的过道多宽？", f"过道净宽按 {Dm} 布置（卧室门开向过道）")

    def note_fit(r, W, D):
        dw, dd = W - r["W"], D - r["D"]
        if abs(dw) > 100 or abs(dd) > 100:
            msg = f"{r['name']} {r['W'] / 1000:g}×{r['D'] / 1000:g}m 按户型排布调整为 {W / 1000:g}×{D / 1000:g}m（与相邻房间对齐）"
            (derived if r.get("default_size") else conflicts).append(
                {"key": f"fit:{r['name']}", "what": msg, "value": [W, D], "sources": ["用户文字", "户型排布"]})
        r["W"], r["D"] = W, D
    out = []
    x = 0
    for r in south:
        note_fit(r, r["W"], Ds)
        r["box"] = [x, 0, x + r["W"], Ds]
        x += r["W"]
    R = X - Wl
    if north:
        Rn = sum(r["W"] for r in north)
        if R <= 0:
            R = Rn
            X = Wl + R
        stretch = next((r for r in north if r["type"] == "entry"), north[-1])
        if Rn != R:
            note_fit(stretch, stretch["W"] + (R - Rn), stretch["D"])
        x = Wl
        for r in north:
            note_fit(r, r["W"], Dn)
            r["box"] = [x, Ds + Dm, x + r["W"], Ds + Dm + Dn]
            x += r["W"]
    if Dm and R > 0:
        if corr:
            c = corr[0]
        else:
            c = {"name": "过道", "type": "corridor", "W": R, "D": Dm, "default_size": True}
        c["W"], c["D"] = R, Dm
        c["box"] = [Wl, Ds, X, Ds + Dm]
        out.append(c)
    top = Ds + Dm + Dn if north else Ds + Dm
    if dining:
        dn = dining[0]
        note_fit(dn, Wl, top - Ds)
        dn["box"] = [0, Ds, Wl, top]
    elif top > Ds:
        dn = {"name": "餐厅", "type": "dining", "W": Wl, "D": top - Ds, "default_size": True}
        dn["box"] = [0, Ds, Wl, top]
        unknown("room.餐厅", "餐厅在哪里、多大？", f"客厅北侧设餐厅 {Wl / 1000:g}×{(top - Ds) / 1000:g}m（与客厅开敞相连）")
        out.append(dn)
    x = 0
    for b in balc:
        W = min(b["W"], X - x)
        note_fit(b, W, b["D"])
        b["box"] = [x, -b["D"], x + W, 0]
        x += W
    rooms_out = south + north + dining + balc + out
    for r in rooms_out:
        x0, y0, x1, y1 = r.pop("box")
        r["poly"] = [[x0, y0], [x1, y0], [x1, y1], [x0, y1]]
    derived.append({"key": "layout", "value": f"{X / 1000:g}×{top / 1000:g}m",
                    "calc": "南侧：客厅＋卧室；中部：过道；北侧：玄关、厨房、卫生间；餐厅在客厅北侧；阳台在南外墙外"})
    unknown("layout", "各房间的相对位置（朝向、哪两个房间相邻）是怎样的？有原始户型图请一并提供。",
            "按常规南北通透户型自动排布（客厅、卧室朝南，厨卫在北），房间尺寸按轴线尺寸，位置示意")
    return rooms_out


# ============================================================================================ traced floor-plan spec

def _grid_h(spec):
    ys = set()
    for c in (spec.get("chains") or []):
        if isinstance(spec.get("chains"), dict):
            break
        if c.get("side") in ("left", "right"):
            v = float(c.get("start", 0))
            ys.add(v)
            for d in c.get("values") or []:
                v += float(d); ys.add(v)
    ys |= {float(v) for v in (spec.get("grid") or {}).get("y", [])}
    return max(ys) if ys else float(spec.get("height") or 0)


FURN_MAP = {"bed": "bed", "sofa": "sofa", "table": "coffee_table", "dining_table": "dining_table", "desk": "desk", "tv": "tv_cabinet",
            "wardrobe": "wardrobe", "counter": "counter", "stove": "stove", "sink": "sink", "toilet": "toilet", "basin": "basin",
            "shower": "shower", "bath": "bathtub", "cabinet": "cabinet"}


def from_plan(spec: dict) -> dict:
    """a traced floor-plan spec (drawkit kind floor_plan, y down) -> rooms / walls / openings / furniture in y-up
    model mm. Read only: the spec is not changed."""
    y_down = bool(spec.get("y_down", True))
    H = _grid_h(spec)
    if not H:
        H = max((p[1] for r in spec.get("rooms") or [] for p in (r.get("poly") or [[0, r["box"][1]], [0, r["box"][3]]])), default=0)
    Y = (lambda y: H - float(y)) if y_down else (lambda y: float(y))
    P = lambda p: [float(p[0]), Y(p[1])]   # noqa: E731
    rooms = []
    for r in spec.get("rooms") or []:
        if r.get("poly"):
            pts = [P(p) for p in r["poly"]]
        elif r.get("box"):
            x0, y0, x1, y1 = r["box"]
            pts = [P((x0, y0)), P((x1, y0)), P((x1, y1)), P((x0, y1))]
        else:
            continue
        if _area(pts) < 0:
            pts.reverse()
        if abs(_area(pts)) < 0.3e6:
            continue
        name = r.get("name") or r.get("id") or "房间"
        m = _ROOM_RE.search(name)
        tp = {"kitchen": "kitchen", "bath": "bath", "balcony": "balcony"}.get(r.get("type") or "") or (TYPE_OF[m.group(0)] if m else "storage")
        if name in ("管井", "烟道", "风井"):
            tp = "shaft"
        rooms.append({"id": r.get("id") or name, "name": name, "type": tp, "poly": pts, "zone": r.get("zone"), "from_plan": True})
    w = spec.get("walls") or {}
    out = {"rooms": rooms, "walls": {"exterior": float(w.get("exterior", 240)), "interior": float(w.get("interior", 120)),
                                       "railing": float(w.get("railing", 100))},
           "no_wall": [[P(n["a"]), P(n["b"])] for n in spec.get("no_wall") or []],
           "extra_walls": [{"a": P(e["a"]), "b": P(e["b"]), "t": e.get("t")} for e in spec.get("extra_walls") or []],
           "openings": [], "furniture": [], "source": "plan", "title": spec.get("title") or spec.get("project")}
    if spec.get("wall_mode") == "traced" and spec.get("walls_traced"):
        out["walls_traced"] = [{"a": P(e["a"]), "b": P(e["b"]), "t": e.get("t")} for e in spec["walls_traced"]]
    for kind in ("doors", "windows"):
        for o in spec.get(kind) or []:
            if "a" in o and "b" in o:
                a, b = P(o["a"]), P(o["b"])
                at = [(a[0] + b[0]) / 2, (a[1] + b[1]) / 2]; wd = math.hypot(b[0] - a[0], b[1] - a[1])
            elif o.get("at"):
                at = P(o["at"]); wd = float(o.get("width", 900 if kind == "doors" else 1500))
            else:
                continue
            out["openings"].append({"kind": kind[:-1], "at": at, "w": wd, "type": o.get("type", "swing"), "into": o.get("into"),
                                    "hinge": o.get("hinge"), "name": o.get("name"), "id": o.get("id")})
    for f in spec.get("furniture") or []:
        if not f.get("box"):
            continue
        x0, y0, x1, y1 = [float(v) for v in f["box"]]
        ya, yb = Y(y0), Y(y1)
        out["furniture"].append({"type": FURN_MAP.get(f.get("type"), "cabinet"), "box": [min(x0, x1), min(ya, yb), max(x0, x1), max(ya, yb)]})
    return out


# ============================================================================================ brief

def _finish(room, key, unknown, given):
    """the room's floor / wall / ceiling from the text, else the type's default (listed once per type as 待确认)."""
    tp = room["type"] if room["type"] in DEFAULTS else "storage"
    d = DEFAULTS[tp]
    if key == "ceiling":
        c = dict(d["ceiling"])
        g = given.get("ceiling") or {}
        c.update({k: v for k, v in g.items() if k != "quote"})
        if c.get("type") == "drop":
            c.setdefault("drop", 200)
            c.setdefault("strip", True)
            c.setdefault("band", 450)
        c["given"] = bool(g)
        return c
    g = given.get(key)
    if g:
        out = {k: v for k, v in g.items() if k != "quote"}
        if out.get("key") == "tile" and not out.get("size"):
            out["size"] = list(d[key][2] or [600, 600])
        out["given"] = True
        return out
    k, name, size = d[key]
    return {"key": k, "name": name, "size": list(size) if size else None, "given": False}


def build(prompt: str, plan: dict | None = None) -> dict | None:
    """-> {"interior": model, "unknowns", "derived", "conflicts", "facts", "project"} or None (no geometry: the job keeps
    the old route - blocking main_dims)."""
    px = parse(prompt)
    if not plan and not has_geometry(px):
        return None
    unknowns, derived, conflicts = [], [], []

    def unknown(key, q, assume, blocking=False):
        unknowns.append({"key": key, "topic": TOPICS.get(key, key.split(".")[-1] if key.startswith("room.") else key), "question": q,
                         "assumption": assume, "blocking": blocking, "value": None})
    walls = {"exterior": 240.0, "interior": 120.0, "railing": 100.0}
    src = "text"
    extra = {}
    if plan:
        pp = from_plan(plan)
        rooms = pp["rooms"]
        walls.update(pp["walls"])
        extra = {k: pp[k] for k in ("no_wall", "extra_walls", "walls_traced", "openings", "furniture") if pp.get(k)}
        src = "plan"
        given_by = {}
        for r in px["rooms"]:
            given_by.setdefault(r["name"], r)
        for r in rooms:   # the text's finishes for a room the plan names
            g = given_by.get(r["name"]) or next((v for k, v in given_by.items() if k in r["name"] or r["name"] in k), None)
            if g:
                r.update({k: g[k] for k in ("floor", "wall", "ceiling", "feature", "H", "drop_floor") if k in g})
        derived.append({"key": "plan", "value": pp.get("title") or "户型图", "calc": "墙体、房间、门窗取自已描绘的平面图（drawkit spec）"})
    else:
        rooms = layout_rooms(px, unknown, derived, conflicts)
    walls.update({k: float(v) for k, v in (px.get("walls") or {}).items()})
    if not (px.get("walls") or {}).get("exterior") and src == "text":
        unknown("walls", "墙体厚度（外墙、内墙）？", f"外墙 {walls['exterior']:g}、内墙 {walls['interior']:g}（常规砖混/剪力墙住宅）")
    H = px.get("H") or 2800
    if not px.get("H") and not any(r.get("H") for r in rooms):
        unknown("H", "层高（地面到原顶）是多少？", f"层高按 {H}（原顶），完成面 ±0.000")
    ids = set()
    types_def = {"floor": set(), "wall": set(), "ceiling": set()}
    for r in rooms:
        base = r.get("id") or r["name"]
        rid = base
        k = 2
        while rid in ids:
            rid = f"{base}{k}"; k += 1
        ids.add(rid)
        r["id"] = rid
        r.setdefault("H", H)
        if r["type"] in PUBLIC and r.get("zone") is None:
            r["zone"] = "public"
        for key in ("floor", "wall", "ceiling"):
            g = {key: r.get(key)} if r.get(key) else {}
            r[key] = _finish(r, key, unknown, g)
            if not r[key].get("given") and r["type"] != "shaft":
                types_def[key].add(r["type"])
        lvl = -(r.get("drop_floor") or (15 if r["type"] == "bath" else 20 if r["type"] == "balcony" else 0))
        r["level"] = lvl
    tn = lambda s: "、".join(sorted({TYPE_CN.get(x, x) for x in s}))   # noqa: E731
    if types_def["floor"]:
        unknown("finish.floor", f"{tn(types_def['floor'])}的地面材料？",
                "；".join(f"{TYPE_CN[t]}：{DEFAULTS[t]['floor'][1]}" + (f" {DEFAULTS[t]['floor'][2][0]}×{DEFAULTS[t]['floor'][2][1]}"
                                                                     if DEFAULTS[t]["floor"][0] == "tile" else "")
                         for t in sorted(types_def["floor"]) if t in DEFAULTS))
    if types_def["wall"]:
        unknown("finish.wall", f"{tn(types_def['wall'])}的墙面做法？",
                "厨卫墙砖 300×600 通铺到吊顶，其余白色乳胶漆" if types_def["wall"] & {"kitchen", "bath"} else "白色乳胶漆")
    if types_def["ceiling"]:
        unknown("finish.ceiling", f"{tn(types_def['ceiling'])}的吊顶形式？",
                "；".join(f"{TYPE_CN[t]}：{CEIL_CN[DEFAULTS[t]['ceiling']['type']]}" for t in sorted(types_def["ceiling"]) if t in DEFAULTS)
                + "；跌级吊顶下沉 200、宽 450，内藏灯带")
    unknown("levels", "卫生间、阳台地面比室内低多少？", "卫生间完成面 −0.015、阳台 −0.020，门口设门槛石挡水")
    unknown("furniture", "家具和洁具的位置有没有要求？", "家具、洁具按常规尺寸和动线自动布置（示意），以深化设计为准")
    unknown("points", "插座、开关、给排水点位有没有特别要求？", "点位按住宅常规配置自动布置（插座 H300、台面插座 H1100、空调 H2200、开关 H1300），施工前现场交底")
    if px["demolish"] or px["new"]:
        unknown("demolish", "拆改墙体是否承重？", "拆除墙体按非承重轻质隔墙考虑，施工前须物业/结构确认")
    it = {"source": src, "walls": walls, "H": H, "rooms": rooms, "demolish": px["demolish"], "new": px["new"],
          "counts": px.get("counts"), "area_m2": px.get("area_m2"), **extra}
    return {"interior": it, "unknowns": unknowns, "derived": derived, "conflicts": conflicts, "facts": px["facts"],
            "project": (re.sub(r"\s*平面图$", "", str(plan.get("title") or "户型")) + "装修工程") if plan else (px.get("project") or "装修工程")}


TOPICS = {"layout": "户型排布", "corridor": "过道", "walls": "墙厚", "H": "层高", "finish.floor": "地面材料", "finish.wall": "墙面做法",
          "finish.ceiling": "吊顶", "levels": "地面标高", "furniture": "家具布置", "points": "水电点位", "demolish": "拆改墙体"}


# ============================================================================================ geometry helpers

def _area(pts):
    return sum(pts[i][0] * pts[(i + 1) % len(pts)][1] - pts[(i + 1) % len(pts)][0] * pts[i][1] for i in range(len(pts))) / 2


def _pip(x, y, pts):
    inside = False
    j = len(pts) - 1
    for i in range(len(pts)):
        xi, yi = pts[i]; xj, yj = pts[j]
        if ((yi > y) != (yj > y)) and x < (xj - xi) * (y - yi) / ((yj - yi) or 1e-12) + xi:
            inside = not inside
        j = i
    return inside


def _bbox(pts):
    xs = [p[0] for p in pts]; ys = [p[1] for p in pts]
    return (min(xs), min(ys), max(xs), max(ys))


def _hit(a, b, pad=0.0):
    return not (a[2] + pad <= b[0] or b[2] + pad <= a[0] or a[3] + pad <= b[1] or b[3] + pad <= a[1])


def _seg_dist(px, py, a, b):
    dx, dy = b[0] - a[0], b[1] - a[1]
    L2 = dx * dx + dy * dy or 1e-9
    t = max(0.0, min(1.0, ((px - a[0]) * dx + (py - a[1]) * dy) / L2))
    return math.hypot(px - a[0] - t * dx, py - a[1] - t * dy)


def _merge_iv(iv):
    out = []
    for a, b in sorted(iv):
        if out and a <= out[-1][1] + 1e-6:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return out


def _minus(span, cuts):
    lo, hi = span
    out, cur = [], lo
    for a, b in _merge_iv([c for c in cuts if c[1] > lo and c[0] < hi]):
        if a > cur:
            out.append((cur, min(a, hi)))
        cur = max(cur, b)
    if cur < hi:
        out.append((cur, hi))
    return out


def rect_union(rects, holes):
    """rectangles minus hole boxes -> (filled cells, merged outline edges). Port of the floor-plan kit's routine."""
    if not rects:
        return [], []
    xs = sorted({v for r in rects + holes for v in (r[0], r[2])})
    ys = sorted({v for r in rects + holes for v in (r[1], r[3])})
    nx, ny = len(xs) - 1, len(ys) - 1
    ix = {v: i for i, v in enumerate(xs)}; iy = {v: i for i, v in enumerate(ys)}
    grid = [[False] * nx for _ in range(ny)]
    for r in rects:
        for j in range(iy[r[1]], iy[r[3]]):
            for i in range(ix[r[0]], ix[r[2]]):
                grid[j][i] = True
    for r in holes:
        for j in range(iy[r[1]], iy[r[3]]):
            for i in range(ix[r[0]], ix[r[2]]):
                grid[j][i] = False
    cells = []
    for j in range(ny):
        i = 0
        while i < nx:
            if grid[j][i]:
                k = i
                while k < nx and grid[j][k]:
                    k += 1
                cells.append((xs[i], ys[j], xs[k], ys[j + 1])); i = k
            else:
                i += 1
    edges = []
    for j in range(ny):
        for i in range(nx):
            if not grid[j][i]:
                continue
            if j == 0 or not grid[j - 1][i]:
                edges.append(("h", ys[j], xs[i], xs[i + 1]))
            if j == ny - 1 or not grid[j + 1][i]:
                edges.append(("h", ys[j + 1], xs[i], xs[i + 1]))
            if i == 0 or not grid[j][i - 1]:
                edges.append(("v", xs[i], ys[j], ys[j + 1]))
            if i == nx - 1 or not grid[j][i + 1]:
                edges.append(("v", xs[i + 1], ys[j], ys[j + 1]))
    edges.sort()
    merged = []
    for e in edges:
        p = merged[-1] if merged else None
        if p and p[0] == e[0] and abs(p[1] - e[1]) < 1e-6 and abs(p[3] - e[2]) < 1e-6:
            merged[-1] = (p[0], p[1], p[2], e[3])
        else:
            merged.append(e)
    out = []
    for o, c, u, v in merged:
        out.append(((u, c), (v, c)) if o == "h" else ((c, u), (c, v)))
    return cells, out


# ============================================================================================ the model

SIDES = ("S", "W", "N", "E")          # clockwise as the viewer turns right (facing S the right hand is W)


def _resolve(name, rooms):
    """a room named in the text ('厨房', '主卧', '过道') -> its id."""
    if not name:
        return None
    for r in rooms:
        if r["name"] == name:
            return r["id"]
    for r in rooms:
        if name in r["name"] or r["name"] in name:
            return r["id"]
    m = _ROOM_RE.search(name)
    tp = TYPE_OF.get(m.group(0)) if m else None
    for r in rooms:
        if tp and r["type"] == tp:
            return r["id"]
    return None


class _Model:
    """walls, openings, furniture, points and ceilings of one apartment (model mm, y up) and its sheets."""

    def __init__(self, it: dict):
        self.it = it
        w = it.get("walls") or {}
        self.t_ext, self.t_int, self.t_rail = float(w.get("exterior", 240)), float(w.get("interior", 120)), float(w.get("railing", 100))
        self.text_src = it.get("source") != "plan"
        self.rooms = []
        for r in it["rooms"]:
            pts = [tuple(map(float, p)) for p in r["poly"]]
            if _area(pts) < 0:
                pts.reverse()
            self.rooms.append(dict(r, pts=pts, bb=_bbox(pts)))
        self.by_id = {r["id"]: r for r in self.rooms}
        self.H = float(it.get("H") or 2800)
        self.warns = []
        self.segs = self._segments()
        self._alterations()
        self.segs = self._merge(self.segs)
        self.ops = self._openings()
        for r in self.rooms:
            r["net"] = self._net(r)
            r["area"] = self._net_area(r)
        self.furn = self._furniture()
        self.points = self._points()
        self.lights = self._lights()
        bb = [r["bb"] for r in self.rooms]
        self.ext = (min(b[0] for b in bb), min(b[1] for b in bb), max(b[2] for b in bb), max(b[3] for b in bb))
        self.elevs = self._pick_elevations()

    # ---------------------------------------------------------------- walls
    def _segments(self):
        it = self.it
        if it.get("walls_traced"):
            out = []
            for e in it["walls_traced"]:
                a, b = e["a"], e["b"]
                t = float(e.get("t") or self.t_int)
                if abs(a[1] - b[1]) < 1:
                    out.append({"o": "h", "c": a[1], "u": min(a[0], b[0]), "v": max(a[0], b[0]), "t": t})
                elif abs(a[0] - b[0]) < 1:
                    out.append({"o": "v", "c": a[0], "u": min(a[1], b[1]), "v": max(a[1], b[1]), "t": t})
            for s in out:
                s.update(rooms=self._rooms_beside(s), open=False, status="existing")
                s["ext"] = len(s["rooms"]) < 2
            return out
        xs = sorted({p[0] for r in self.rooms for p in r["pts"]})
        ys = sorted({p[1] for r in self.rooms for p in r["pts"]})
        pieces = {}
        for r in self.rooms:
            pts = r["pts"]
            for i in range(len(pts)):
                a, b = pts[i], pts[(i + 1) % len(pts)]
                if abs(a[1] - b[1]) < 1e-6:
                    lo, hi = sorted((a[0], b[0]))
                    cuts = [lo] + [x for x in xs if lo < x < hi] + [hi]
                    for u, v in zip(cuts, cuts[1:]):
                        pieces.setdefault(("h", a[1], u, v), []).append(r)
                elif abs(a[0] - b[0]) < 1e-6:
                    lo, hi = sorted((a[1], b[1]))
                    cuts = [lo] + [y for y in ys if lo < y < hi] + [hi]
                    for u, v in zip(cuts, cuts[1:]):
                        pieces.setdefault(("v", a[0], u, v), []).append(r)
        nowall = it.get("no_wall") or []
        out = []
        for (o, c, u, v), rs in pieces.items():
            mid = ((u + v) / 2, c) if o == "h" else (c, (u + v) / 2)
            if any(_seg_dist(mid[0], mid[1], a, b) < 1 for a, b in nowall):
                continue
            ids = sorted({r["id"] for r in rs})
            if len(ids) >= 2:
                z = {self.by_id[i].get("zone") for i in ids}
                opn = len(z) == 1 and None not in z
                bal = [self.by_id[i]["type"] == "balcony" for i in ids]
                t = self.t_ext if (any(bal) and not all(bal) and self.text_src) else self.t_int
                ext = False
            else:
                opn = False
                t = self.t_rail if self.by_id[ids[0]]["type"] == "balcony" else self.t_ext
                ext = True
            out.append({"o": o, "c": c, "u": u, "v": v, "t": t, "rooms": ids, "open": opn, "status": "existing", "ext": ext})
        for e in it.get("extra_walls") or []:
            a, b = e["a"], e["b"]
            t = float(e.get("t") or self.t_int)
            s = ({"o": "h", "c": a[1], "u": min(a[0], b[0]), "v": max(a[0], b[0]), "t": t} if abs(a[1] - b[1]) < 1 else
                 {"o": "v", "c": a[0], "u": min(a[1], b[1]), "v": max(a[1], b[1]), "t": t})
            s.update(rooms=self._rooms_beside(s), open=False, status="existing", ext=False)
            out.append(s)
        return out

    def _rooms_beside(self, s):
        mid = (s["u"] + s["v"]) / 2
        ids = []
        for k in (-1, 1):
            p = (mid, s["c"] + k * (s["t"] / 2 + 120)) if s["o"] == "h" else (s["c"] + k * (s["t"] / 2 + 120), mid)
            for r in self.rooms:
                if _pip(p[0], p[1], r["pts"]):
                    ids.append(r["id"]); break
        return sorted(set(ids))

    def _alterations(self):
        """拆除 / 新砌 between two named rooms, with the new door the text asks for."""
        self.new_doors = []
        self.alter = {"demolish": [], "new": []}
        for kind in ("demolish", "new"):
            for d in self.it.get(kind) or []:
                A, B = _resolve(d.get("a"), self.rooms), _resolve(d.get("b"), self.rooms)
                hit = [s for s in self.segs if A and B and set(s["rooms"]) == {A, B}]
                if not hit:
                    self.warns.append(f"{'拆除' if kind == 'demolish' else '新砌'}：没找到{d.get('a')}与{d.get('b')}之间的墙（按文字列入说明）")
                    continue
                L = sum(s["v"] - s["u"] for s in hit)
                rec = {"a": A, "b": B, "len": L, "door": d.get("door"), "material": d.get("material"), "quote": d.get("quote")}
                if kind == "demolish":
                    if all(s["open"] for s in hit):
                        self.warns.append(f"拆除：{d.get('a')}与{d.get('b')}之间本来没有墙")
                        continue
                    for s in hit:
                        s["status"] = "demolish"
                    if d.get("door"):   # a new door frame (门垛) where the wall was
                        for s in hit:
                            ns = dict(s, status="new", t=min(s["t"], 120.0), new_of="door")
                            self.segs.append(ns)
                        dw = d["door"].get("w") or (1800 if d["door"]["type"] == "sliding" else 900)
                        self.new_doors.append({"rooms": {A, B}, "w": min(dw, L - 240), "type": d["door"]["type"],
                                               "name": d["door"].get("name") or "门"})
                        rec["new_door"] = self.new_doors[-1]
                    else:
                        for s in hit:   # the two rooms become one open space at this edge
                            s["open_after"] = True
                    self.alter["demolish"].append(rec)
                else:
                    t = float(d.get("t") or 100)
                    for s in hit:
                        s.update(open=False, status="new", t=t)
                    if d.get("door"):
                        self.new_doors.append({"rooms": {A, B}, "w": d["door"]["w"], "type": d["door"]["type"], "name": d["door"].get("name")})
                    rec["t"] = t
                    self.alter["new"].append(rec)

    @staticmethod
    def _merge(segs):
        segs = sorted(segs, key=lambda s: (s["o"], s["c"], s["t"], s["status"], s["open"], s.get("new_of") or "", s["u"]))
        out = []
        for s in segs:
            p = out[-1] if out else None
            if (p and p["o"] == s["o"] and abs(p["c"] - s["c"]) < 1e-6 and p["t"] == s["t"] and p["status"] == s["status"]
                    and p["open"] == s["open"] and p.get("new_of") == s.get("new_of") and abs(p["v"] - s["u"]) < 1e-6
                    and p.get("ext") == s.get("ext") and p["rooms"] == s["rooms"]):
                p["v"] = s["v"]; p["rooms"] = sorted(set(p["rooms"]) | set(s["rooms"]))
            else:
                out.append(dict(s))
        return out

    def walls(self, state="after"):
        """solid walls of a state: before (existing + demolish), after (existing + new), all."""
        keep = {"before": ("existing", "demolish"), "after": ("existing", "new"), "all": ("existing", "demolish", "new")}[state]
        return [s for s in self.segs if not s["open"] and s["status"] in keep]

    def wall_rects(self, segs, ref=None):
        ref = ref or segs

        def touches(pt, me):
            for s in ref:
                if s is me:
                    continue
                if s["o"] == "h" and abs(pt[1] - s["c"]) < 1 and s["u"] - 1 <= pt[0] <= s["v"] + 1:
                    return True
                if s["o"] == "v" and abs(pt[0] - s["c"]) < 1 and s["u"] - 1 <= pt[1] <= s["v"] + 1:
                    return True
            return False
        out = []
        for s in segs:
            h = s["t"] / 2
            if s["o"] == "h":
                eu = h if touches((s["u"], s["c"]), s) else 0
                ev = h if touches((s["v"], s["c"]), s) else 0
                out.append((s["u"] - eu, s["c"] - h, s["v"] + ev, s["c"] + h))
            else:
                eu = h if touches((s["c"], s["u"]), s) else 0
                ev = h if touches((s["c"], s["v"]), s) else 0
                out.append((s["c"] - h, s["u"] - eu, s["c"] + h, s["v"] + ev))
        return out

    def _find_seg(self, p, pool, tol=None):
        best = None
        for s in pool:
            if s["o"] == "h":
                d = abs(p[1] - s["c"]) if s["u"] - 1 <= p[0] <= s["v"] + 1 else 1e9
            else:
                d = abs(p[0] - s["c"]) if s["u"] - 1 <= p[1] <= s["v"] + 1 else 1e9
            if best is None or d < best[0]:
                best = (d, s)
        if best and best[0] <= (tol if tol is not None else max(best[1]["t"], 150)):
            return best[1]
        return None

    # ---------------------------------------------------------------- openings
    def _op(self, kind, s, center, w, **kw):
        L = s["v"] - s["u"]
        w = min(w, L - 100)
        if w < 300:
            return None
        lo = min(max(center - w / 2, s["u"] + 50), s["v"] - 50 - w)
        o = {"kind": kind, "seg": s, "lo": lo, "hi": lo + w, "w": w}
        o.update(kw)
        if kind == "door":
            o.setdefault("h", 2100 if w < 1500 else 2400)
            o.setdefault("type", "swing")
            o["into"] = o.get("into") or self._into(s, (lo + w / 2), o)
        else:
            o.setdefault("sill", 900); o.setdefault("h", 1500)
        return o

    def _into(self, s, along, o):
        ids = s["rooms"]
        if len(ids) == 1:
            return ids[0]
        pri = {"bath": 0, "kitchen": 1, "bed": 2, "study": 2, "storage": 3, "balcony": 4, "entry": 5, "dining": 6, "living": 7, "corridor": 8}
        return sorted(ids, key=lambda i: pri.get(self.by_id[i]["type"], 9))[0]

    def _side_of(self, s, rid):
        """+1 when the room lies on the +normal side of the segment."""
        mid = (s["u"] + s["v"]) / 2
        r = self.by_id.get(rid)
        if not r:
            return 1
        p = (mid, s["c"] + (s["t"] / 2 + 100)) if s["o"] == "h" else (s["c"] + (s["t"] / 2 + 100), mid)
        return 1 if _pip(p[0], p[1], r["pts"]) else -1

    def _openings(self):
        out = []
        after = self.walls("after")
        if not self.text_src:
            for o in self.it.get("openings") or []:
                pool = [s for s in self.segs if not s["open"] and s["status"] != "new"]
                s = self._find_seg(o["at"], pool)
                if not s:
                    self.warns.append(f"{o['kind']} at {o['at']}: not on a wall, left out")
                    continue
                along = o["at"][0] if s["o"] == "h" else o["at"][1]
                into = o.get("into") if o.get("into") in self.by_id else None
                typ = o.get("type") or "swing"
                if o["kind"] == "door":
                    op = self._op("door", s, along, o["w"], type=typ, into=into, hinge=None)
                else:
                    tps = {self.by_id[i]["type"] for i in s["rooms"]}
                    op = self._op("window", s, along, o["w"], sill=1400 if "bath" in tps else 900, h=600 if "bath" in tps else 1500)
                if op:
                    out.append(op)
        else:
            out += self._auto_openings(after)
        for nd in self.new_doors:
            s = next((s for s in self.segs if s["status"] == "new" and set(s["rooms"]) == nd["rooms"]), None)
            if s:
                op = self._op("door", s, (s["u"] + s["v"]) / 2, nd["w"] or 900, type=nd["type"], new=True, name=nd.get("name"))
                if op:
                    out.append(op)
        for o in out:
            if o["kind"] == "door" and o.get("type") == "swing" and not o.get("hinge"):
                s = o["seg"]
                mid = (o["lo"] + o["hi"]) / 2
                o["hinge"] = "lo" if (mid - s["u"]) < (s["v"] - mid) else "hi"
        return out

    def _auto_openings(self, after):
        out = []
        rooms = self.rooms
        used = set()

        def shared(r, kinds):
            c = [s for s in after if r["id"] in s["rooms"] and len(s["rooms"]) == 2 and s["status"] == "existing"
                 and self.by_id[[i for i in s["rooms"] if i != r["id"]][0]]["type"] in kinds]
            return sorted(c, key=lambda s: -(s["v"] - s["u"]))
        door_w = {"bed": 900, "study": 900, "bath": 800, "kitchen": 800, "storage": 800}
        has_new_door = {i for nd in self.new_doors for i in nd["rooms"]}
        for r in rooms:
            tp = r["type"]
            if tp == "entry":
                ex = sorted([s for s in after if s["rooms"] == [r["id"]] and s["ext"]], key=lambda s: -(s["v"] - s["u"]))
                if ex:
                    s = ex[0]
                    out.append(self._op("door", s, (s["u"] + s["v"]) / 2, 1000, into=r["id"], name="入户门", entrance=True))
            elif tp in door_w and r["id"] not in has_new_door:
                cand = shared(r, ("corridor",)) or shared(r, PUBLIC) or shared(r, ("bed",))
                if cand:
                    s = cand[0]
                    w = (r.get("door") or {}).get("w") or door_w[tp]
                    # near the end of the wall closest to the public space's middle
                    other = [i for i in s["rooms"] if i != r["id"]][0]
                    ob = self.by_id[other]["bb"]
                    oc = ((ob[0] + ob[2]) / 2) if s["o"] == "h" else ((ob[1] + ob[3]) / 2)
                    at = s["u"] + 180 + w / 2 if abs(oc - s["u"]) < abs(oc - s["v"]) else s["v"] - 180 - w / 2
                    op = self._op("door", s, at, w, into=r["id"])
                    if op:
                        op["hinge"] = "lo" if abs(at - s["u"]) < abs(at - s["v"]) else "hi"
                        out.append(op)
            elif tp == "balcony":
                cand = [s for s in after if r["id"] in s["rooms"] and len(s["rooms"]) == 2]
                if cand:
                    s = max(cand, key=lambda s: s["v"] - s["u"])
                    L = s["v"] - s["u"]
                    w = max(1500, min(2700, L - 900))
                    other = [i for i in s["rooms"] if i != r["id"]][0]
                    out.append(self._op("door", s, (s["u"] + s["v"]) / 2, w, type="sliding", into=other))
        for r in rooms:
            tp = r["type"]
            ex = sorted([s for s in after if s["rooms"] == [r["id"]] and s["ext"] and (s["v"] - s["u"]) >= 900],
                        key=lambda s: (0 if (s["o"] == "h" and abs(s["c"] - r["bb"][1]) < 1) else 1, -(s["v"] - s["u"])))
            if tp == "balcony":
                for s in [s for s in after if s["rooms"] == [r["id"]] and s["ext"]]:
                    L = s["v"] - s["u"]
                    if L >= 900:
                        out.append(self._op("window", s, (s["u"] + s["v"]) / 2, L - 200, sill=900, h=1500, balcony=True))
                continue
            if tp in ("entry", "corridor", "storage") or not ex:
                continue
            s = next((x for x in ex if not any(o["seg"] is x for o in out if o)), ex[0])
            L = s["v"] - s["u"]
            want = (r.get("window") or {}).get("w") or {"bed": 1800, "study": 1500, "kitchen": 1200, "bath": 600, "living": 2100,
                                                        "dining": 1500}.get(tp, 1200)
            w = min(want, L - 600)
            if w >= 500:
                sill, h = (1400, 600) if tp == "bath" else ((1000, 1200) if tp == "kitchen" else (900, 1500))
                out.append(self._op("window", s, (s["u"] + s["v"]) / 2, w, sill=sill, h=h))
        return [o for o in out if o]

    # ---------------------------------------------------------------- rooms: net rect, area, sides
    def _edge_t(self, r, side):
        """the wall thickness on a side of a room's bounding box (0 where it is open)."""
        x0, y0, x1, y1 = r["bb"]
        o, c, lo, hi = {"S": ("h", y0, x0, x1), "N": ("h", y1, x0, x1), "W": ("v", x0, y0, y1), "E": ("v", x1, y0, y1)}[side]
        ts = [s["t"] for s in self.walls("after") if s["o"] == o and abs(s["c"] - c) < 1 and min(s["v"], hi) - max(s["u"], lo) > 200]
        return max(ts) if ts else 0.0

    def _net(self, r):
        x0, y0, x1, y1 = r["bb"]
        return (x0 + self._edge_t(r, "W") / 2, y0 + self._edge_t(r, "S") / 2, x1 - self._edge_t(r, "E") / 2, y1 - self._edge_t(r, "N") / 2)

    def _net_area(self, r):
        a = abs(_area(r["pts"]))
        pts = r["pts"]
        for i in range(len(pts)):
            p, q = pts[i], pts[(i + 1) % len(pts)]
            o = "h" if abs(p[1] - q[1]) < 1e-6 else "v"
            c = p[1] if o == "h" else p[0]
            lo, hi = sorted((p[0], q[0])) if o == "h" else sorted((p[1], q[1]))
            for s in self.walls("after"):
                if s["o"] == o and abs(s["c"] - c) < 1:
                    ov = min(s["v"], hi) - max(s["u"], lo)
                    if ov > 0:
                        a -= ov * s["t"] / 2
        return _r2(a / 1e6)

    def side_info(self, r, side, state="after"):
        """openings and open parts along one side of a room's net rect: {"c", "lo", "hi", "doors", "windows", "open"}."""
        x0, y0, x1, y1 = r["net"]
        bx = r["bb"]
        o, c_ax = {"S": ("h", bx[1]), "N": ("h", bx[3]), "W": ("v", bx[0]), "E": ("v", bx[2])}[side]
        lo, hi = (x0, x1) if o == "h" else (y0, y1)
        c = {"S": y0, "N": y1, "W": x0, "E": x1}[side]
        doors, wins, opn = [], [], []
        for op in self.ops:
            s = op["seg"]
            if s["o"] == o and abs(s["c"] - c_ax) < s["t"] / 2 + 1 and op["hi"] > lo and op["lo"] < hi:
                (doors if op["kind"] == "door" else wins).append((max(op["lo"], lo), min(op["hi"], hi), op))
        ref = self.walls(state)
        cover = [(max(s["u"], lo), min(s["v"], hi)) for s in ref if s["o"] == o and abs(s["c"] - c_ax) < 1 and min(s["v"], hi) > max(s["u"], lo)]
        opn = _minus((lo, hi), cover)
        return {"side": side, "o": o, "c": c, "lo": lo, "hi": hi, "doors": doors, "windows": wins, "open": [x for x in opn if x[1] - x[0] > 50]}

    def runs(self, r, side, tall=False, pad=60):
        si = self.side_info(r, side)
        cuts = [(a - pad, b + pad) for a, b, _ in si["doors"]] + [(a - pad, b + pad) for a, b in si["open"]]
        if tall:
            cuts += [(a - pad, b + pad) for a, b, _ in si["windows"]]
        return [x for x in _minus((si["lo"], si["hi"]), cuts) if x[1] - x[0] > 300]

    def swing_boxes(self, r):
        out = []
        for op in self.ops:
            if op["kind"] != "door":
                continue
            s = op["seg"]
            if r["id"] not in s["rooms"] and not _pip(*self._probe(op, 1), r["pts"]) and not _pip(*self._probe(op, -1), r["pts"]):
                continue
            for k in (1, -1):
                p = self._probe(op, k)
                if not _pip(p[0], p[1], r["pts"]):
                    continue
                depth = op["w"] if (op.get("type") == "swing" and op.get("into") == r["id"]) else 700
                if op.get("type") == "swing" and op.get("into") != r["id"]:
                    depth = 600
                f = s["c"] + k * s["t"] / 2
                if s["o"] == "h":
                    out.append((op["lo"] - 50, min(f, f + k * depth), op["hi"] + 50, max(f, f + k * depth)))
                else:
                    out.append((min(f, f + k * depth), op["lo"] - 50, max(f, f + k * depth), op["hi"] + 50))
        return out

    def _probe(self, op, k):
        s = op["seg"]
        mid = (op["lo"] + op["hi"]) / 2
        return (mid, s["c"] + k * (s["t"] / 2 + 150)) if s["o"] == "h" else (s["c"] + k * (s["t"] / 2 + 150), mid)

    # ---------------------------------------------------------------- furniture
    @staticmethod
    def box_on(net, side, a, length, depth):
        """a box backed onto a side of a net rect, from along-coordinate a, length along the wall, depth into the room."""
        x0, y0, x1, y1 = net
        if side == "S":
            return (a, y0, a + length, y0 + depth)
        if side == "N":
            return (a, y1 - depth, a + length, y1)
        if side == "W":
            return (x0, a, x0 + depth, a + length)
        return (x1 - depth, a, x1, a + length)

    def _fits(self, r, box, taken, pad=0):
        n = r["net"]
        if box[0] < n[0] - 1 or box[1] < n[1] - 1 or box[2] > n[2] + 1 or box[3] > n[3] + 1:
            return False
        if r.get("from_plan") and not all(_pip(x, y, r["pts"]) for x in (box[0] + 5, box[2] - 5) for y in (box[1] + 5, box[3] - 5)):
            return False
        return not any(_hit(box, t, pad) for t in taken)

    def _place(self, r, typ, side, length, depth, taken, where="center", tall=False, pad=0, runs=None, **kw):
        for lo, hi in (runs if runs is not None else self.runs(r, side, tall=tall)):
            if hi - lo < length:
                continue
            for pos in ([where] if where != "any" else ["center", "lo", "hi"]):
                a = {"center": (lo + hi - length) / 2, "lo": lo, "hi": hi - length}.get(pos, pos if isinstance(pos, (int, float)) else lo)
                b = self.box_on(r["net"], side, a, length, depth)
                if self._fits(r, b, taken, pad):
                    f = {"type": typ, "box": b, "side": side, "room": r["id"]}
                    f.update(kw)
                    taken.append(b)
                    return f
        return None

    @staticmethod
    def _opp(side):
        return {"S": "N", "N": "S", "W": "E", "E": "W"}[side]

    @staticmethod
    def _adj(side):
        return {"S": ("W", "E"), "N": ("W", "E"), "W": ("S", "N"), "E": ("S", "N")}[side]

    def _furniture(self):
        out = []
        plan_f = self.it.get("furniture") or []
        if plan_f and not self.text_src:
            for f in plan_f:
                b = tuple(f["box"])
                cx, cy = (b[0] + b[2]) / 2, (b[1] + b[3]) / 2
                r = next((r for r in self.rooms if _pip(cx, cy, r["pts"])), None)
                if not r:
                    continue
                n = r["net"]
                d = {"S": b[1] - n[1], "N": n[3] - b[3], "W": b[0] - n[0], "E": n[2] - b[2]}
                side = min(d, key=d.get)
                out.append({"type": f["type"], "box": b, "side": side, "room": r["id"]})
            return out
        for r in self.rooms:
            fn = getattr(self, "_f_" + r["type"], None)
            if fn:
                taken = list(self.swing_boxes(r))
                try:
                    out += [f for f in fn(r, taken) if f]
                except (ValueError, IndexError, KeyError) as ex:   # a room too small or odd for the default layout
                    self.warns.append(f"{r['name']}：家具未能自动布置（{type(ex).__name__}）")
        return out

    def _len(self, r, side):
        n = r["net"]
        return (n[2] - n[0]) if side in ("S", "N") else (n[3] - n[1])

    def _f_living(self, r, taken):
        best = None
        for tv in SIDES:
            so = self._opp(tv)
            depth = self._len(r, self._adj(tv)[0])
            if depth < 2800:
                continue
            rt = max((b - a for a, b in self.runs(r, tv, tall=True)), default=0)
            rs = max((b - a for a, b in self.runs(r, so)), default=0)
            score = min(rt, rs) + (300 if tv in ("E", "W") and not self.side_info(r, tv)["windows"] else 0)
            if rt >= 1600 and rs >= 1800 and (best is None or score > best[0]):
                best = (score, tv, so)
        if not best:
            raise ValueError("no TV / sofa walls")
        _, tv, so = best
        out = []
        sofa_len = min(2600, max(b - a for a, b in self.runs(r, so)) - 200)
        sofa = self._place(r, "sofa", so, sofa_len, 900, taken, label="三人沙发")
        out.append(sofa)
        tvl = min(2200, max(b - a for a, b in self.runs(r, tv, tall=True)) - 200)
        tvc = self._place(r, "tv_cabinet", tv, tvl, 400, taken, tall=True, label="电视柜")
        out.append(tvc)
        if sofa:
            b = sofa["box"]
            gap, tw, td = 450, 1200, 600
            cx, cy = (b[0] + b[2]) / 2, (b[1] + b[3]) / 2
            if so == "S":
                tb = (cx - tw / 2, b[3] + gap, cx + tw / 2, b[3] + gap + td)
            elif so == "N":
                tb = (cx - tw / 2, b[1] - gap - td, cx + tw / 2, b[1] - gap)
            elif so == "W":
                tb = (b[2] + gap, cy - tw / 2, b[2] + gap + td, cy + tw / 2)
            else:
                tb = (b[0] - gap - td, cy - tw / 2, b[0] - gap, cy + tw / 2)
            if self._fits(r, tb, taken):
                taken.append(tb)
                out.append({"type": "coffee_table", "box": tb, "side": so, "room": r["id"], "label": "茶几"})
        return out

    def _f_dining(self, r, taken):
        n = r["net"]
        w, h = n[2] - n[0], n[3] - n[1]
        long_x = w >= h
        tl, td = (1400, 800) if min(w, h) >= 2400 else (1200, 700)
        cx, cy = (n[0] + n[2]) / 2, (n[1] + n[3]) / 2
        ex, ey = (tl / 2 + 0, td / 2 + 520) if long_x else (td / 2 + 520, tl / 2)
        b = (cx - ex, cy - ey, cx + ex, cy + ey)
        if not self._fits(r, b, taken):
            return []
        taken.append(b)
        return [{"type": "dining_table", "box": b, "side": "S" if long_x else "W", "room": r["id"], "label": "餐桌", "table": [tl, td]}]

    def _f_bed(self, r, taken):
        master = r["name"].startswith("主") or r["area"] >= 13
        n = r["net"]
        out = []
        cand = []
        for side in SIDES:
            si = self.side_info(r, side)
            depth = self._len(r, self._adj(side)[0])
            run = max((b - a for a, b in self.runs(r, side, tall=True)), default=0)
            score = run - (2000 if si["windows"] else 0) - (3000 if si["doors"] else 0) + (500 if depth >= 2600 + 600 else -2000)
            cand.append((score, side))
        cand.sort(reverse=True)
        for _, side in cand:
            for bw in ((1800, 1500) if master else (1500, 1200)):
                run = [x for x in self.runs(r, side) if x[1] - x[0] >= bw + 100]
                bed = self._place(r, "bed", side, bw, 2000, taken, runs=run, label=f"{bw / 1000:g}m 双人床" if bw > 1200 else "单人床")
                if bed:
                    out.append(bed)
                    b = bed["box"]
                    for k in (0, 1):
                        a = (b[0] - 470 if k == 0 else b[2] + 20) if side in ("S", "N") else (b[1] - 470 if k == 0 else b[3] + 20)
                        nb = self.box_on(n, side, a, 450, 420)
                        if self._fits(r, nb, taken, 0):
                            taken.append(nb)
                            out.append({"type": "nightstand", "box": nb, "side": side, "room": r["id"]})
                    break
            if out:
                break
        bed = out[0] if out else None
        if bed:
            bb = bed["box"]
            clear = (bb[0] - 550, bb[1] - 550, bb[2] + 550, bb[3] + 550)
            sides = [self._opp(bed["side"])] + list(self._adj(bed["side"]))
            for side in sides:
                runs = self.runs(r, side, tall=True)
                for lo, hi in sorted(runs, key=lambda x: -(x[1] - x[0])):
                    L = min(2400, hi - lo)
                    if L < 1200:
                        continue
                    for pos in ("hi", "lo", "center"):
                        a = {"center": (lo + hi - L) / 2, "lo": lo, "hi": hi - L}[pos]
                        b = self.box_on(n, side, a, L, 600)
                        if self._fits(r, b, taken) and not _hit(b, clear):
                            taken.append(b)
                            out.append({"type": "wardrobe", "box": b, "side": side, "room": r["id"], "label": "衣柜"})
                            return out
        return out

    def _f_study(self, r, taken):
        out = []
        for side in sorted(SIDES, key=lambda s: 0 if self.side_info(r, s)["windows"] else 1):
            d = self._place(r, "desk", side, 1200, 1100, taken, label="书桌")
            if d:
                out.append(d)
                break
        for side in SIDES:
            b = self._place(r, "bookshelf", side, 1200, 350, taken, tall=True, label="书柜")
            if b:
                out.append(b)
                break
        return out

    def _fit_run(self, r, typ, side, lo, hi, depth, taken, minlen=600, keep=None, **kw):
        """the longest box on [lo, hi] of a side that fits (shrunk from either end past door swings / furniture)."""
        L = hi - lo
        while L >= minlen:
            for a in ((lo, hi - L) if keep != "hi" else (hi - L, lo)):
                b = self.box_on(r["net"], side, a, L, depth)
                if self._fits(r, b, taken):
                    f = {"type": typ, "box": b, "side": side, "room": r["id"]}
                    f.update(kw)
                    taken.append(b)
                    return f
            L -= 50
        return None

    def _f_kitchen(self, r, taken):
        out, legs = [], []
        n = r["net"]
        order = sorted(SIDES, key=lambda s: (-max((b - a for a, b in self.runs(r, s, pad=0)), default=0)))
        s1 = order[0]
        lo, hi = max(self.runs(r, s1, pad=0), key=lambda x: x[1] - x[0])
        c1 = self._fit_run(r, "counter", s1, lo, hi, 600, taken, 1200, label="橱柜")
        if not c1:
            return out
        legs.append(c1)
        b1 = c1["box"]
        for s2 in sorted(self._adj(s1), key=lambda s: 0 if self.side_info(r, s)["windows"] else 1):
            runs = [x for x in self.runs(r, s2, pad=0) if x[1] - x[0] >= 1200]
            if not runs:
                continue
            lo2, hi2 = max(runs, key=lambda x: x[1] - x[0])
            # leg 2 starts at the corner leg 1 occupies (the corner cabinet belongs to leg 1)
            if s2 in ("S", "N"):
                if b1[0] <= n[0] + 1 and lo2 <= n[0] + 1:
                    lo2 = b1[2]
                elif b1[2] >= n[2] - 1 and hi2 >= n[2] - 1:
                    hi2 = b1[0]
                else:
                    continue
            else:
                if b1[1] <= n[1] + 1 and lo2 <= n[1] + 1:
                    lo2 = b1[3]
                elif b1[3] >= n[3] - 1 and hi2 >= n[3] - 1:
                    hi2 = b1[1]
                else:
                    continue
            c2 = self._fit_run(r, "counter", s2, lo2, hi2, 600, taken, 900, label="橱柜")
            if c2:
                legs.append(c2)
            break
        # fridge: a free 700 square on a tall run
        for side in SIDES:
            fr = self._place(r, "fridge", side, 700, 700, taken, tall=True, where="any", label="冰箱")
            if fr:
                out.append(fr)
                break
        out = legs + out
        win_leg = None
        for c in legs:
            si = self.side_info(r, c["side"])
            if si["windows"]:
                win_leg = (c, (si["windows"][0][0] + si["windows"][0][1]) / 2)
                break
        c_s = win_leg[0] if win_leg else legs[0]
        b = c_s["box"]
        lo, hi = (b[0], b[2]) if c_s["side"] in ("S", "N") else (b[1], b[3])
        at = win_leg[1] if win_leg else lo + (hi - lo) * 0.3
        at = min(max(at, lo + 450), hi - 450)
        out.append({"type": "sink", "box": self._sub_box(c_s, at, 800), "side": c_s["side"], "room": r["id"]})
        c_t = next((c for c in legs if c is not c_s), c_s)
        b = c_t["box"]
        lo, hi = (b[0], b[2]) if c_t["side"] in ("S", "N") else (b[1], b[3])
        if c_t is c_s:
            at2 = hi - 450 if at - lo < hi - at else lo + 450
        else:
            at2 = (lo + hi) / 2
        out.append({"type": "stove", "box": self._sub_box(c_t, at2, 760), "side": c_t["side"], "room": r["id"]})
        return out

    @staticmethod
    def _sub_box(counter, at, length):
        b = counter["box"]
        side = counter["side"]
        if side in ("S", "N"):
            y0, y1 = (b[1] + 60, b[3] - 60)
            return (at - length / 2, y0, at + length / 2, y1)
        return (b[0] + 60, at - length / 2, b[2] - 60, at + length / 2)

    def _f_bath(self, r, taken):
        out = []
        n = r["net"]
        door = next((op for op in self.ops if op["kind"] == "door" and r["id"] in op["seg"]["rooms"]), None)
        dside = None
        if door:
            for s in SIDES:
                if any(d[2] is door for d in self.side_info(r, s)["doors"]):
                    dside = s
        far = self._opp(dside) if dside else "N"
        dmid = ((door["lo"] + door["hi"]) / 2) if door else None
        # the corner of the far wall away from the door: shower there
        a1, a2 = self._adj(far)
        # pick the adjacent side farther from the door
        def dist(side):
            if dmid is None:
                return 0
            return abs({"W": n[0], "E": n[2], "S": n[1], "N": n[3]}[side] - dmid)
        corner = max((a1, a2), key=dist)
        L_far = self._len(r, far)
        shw = 900 if min(n[2] - n[0], n[3] - n[1]) >= 1500 else 800
        lo_far, hi_far = (n[0], n[2]) if far in ("S", "N") else (n[1], n[3])
        at_hi = corner in ("E", "N")
        sb = self.box_on(n, far, hi_far - shw if at_hi else lo_far, shw, shw)
        if self._fits(r, sb, taken):
            taken.append(sb)
            out.append({"type": "shower", "box": sb, "side": far, "room": r["id"], "label": "淋浴区", "corner": corner})
        # toilet on the far wall next to the shower, else on the side wall
        tl = None
        if L_far >= shw + 100 + 800:
            a = (hi_far - shw - 150 - 400) if at_hi else (lo_far + shw + 150)
            tl = self._place(r, "toilet", far, 400, 700, taken, runs=[(a - 1, a + 401)], where="lo", label="坐便器")
        if not tl:
            tl = self._place(r, "toilet", corner, 400, 700, taken, where="any", label="坐便器")
        out.append(tl)
        other = a1 if corner == a2 else a2
        bs = None
        for side in (other, corner, far):
            bs = self._place(r, "basin", side, 700 if self._len(r, side) >= 1600 else 600, 480, taken, where="any", label="浴室柜")
            if bs:
                break
        out.append(bs)
        return out

    def _f_entry(self, r, taken):
        for side in sorted(SIDES, key=lambda s: -max((b - a for a, b in self.runs(r, s, tall=True)), default=0)):
            runs = self.runs(r, side, tall=True)
            if not runs:
                continue
            lo, hi = max(runs, key=lambda x: x[1] - x[0])
            L = min(1800, hi - lo)
            if L < 800:
                continue
            f = self._place(r, "shoe_cabinet", side, L, 350, taken, runs=[(lo, hi)], where="lo", label="鞋柜")
            if f:
                return [f]
        return []

    def _f_balcony(self, r, taken):
        out = []
        for side in ("W", "E", "S", "N"):
            si = self.side_info(r, side)
            if si["doors"]:
                continue
            L = self._len(r, side)
            if L < 1150:
                continue
            w = self._place(r, "washer", side, 600, 600, taken, where="lo", label="洗衣机")
            if w:
                out.append(w)
                m = self._place(r, "mop_sink", side, 500, 450, taken, where="hi", label="拖把池")
                if m:
                    out.append(m)
                break
        return out

    def _f_storage(self, r, taken):
        for side in SIDES:
            f = self._place(r, "shelf", side, min(1500, self._len(r, side) - 200), 400, taken, tall=True, where="any", label="储物架")
            if f:
                return [f]
        return []

    # ---------------------------------------------------------------- electrical / water points
    @staticmethod
    def wall_pt(net, side, along):
        x0, y0, x1, y1 = net
        return {"S": ((along, y0), (0, 1)), "N": ((along, y1), (0, -1)), "W": ((x0, along), (1, 0)), "E": ((x1, along), (-1, 0))}[side]

    def _pt(self, out, r, kind, side, along, h, **kw):
        si = self.side_info(r, side)
        along = min(max(along, si["lo"] + 120), si["hi"] - 120)
        for a, b, _ in si["doors"]:
            if a - 80 < along < b + 80:
                return None
        for a, b in si["open"]:
            if a - 80 < along < b + 80:
                return None
        if h > 1000:
            pass
        else:
            for a, b, op in si["windows"]:
                if a - 50 < along < b + 50 and h > op.get("sill", 900) - 100:
                    return None
        at, n = self.wall_pt(r["net"], side, along)
        p = {"kind": kind, "at": at, "n": n, "h": h, "room": r["id"], "side": side, "along": along}
        p.update(kw)
        out.append(p)
        return p

    def _entrance(self):
        e = next((o for o in self.ops if o.get("entrance")), None)
        if e is None:
            e = next((o for o in self.ops if o["kind"] == "door" and any(self.by_id[i]["type"] == "entry" for i in o["seg"]["rooms"])), None)
        if e is None:
            return None
        s = e["seg"]
        m = (e["lo"] + e["hi"]) / 2
        return (m, s["c"]) if s["o"] == "h" else (s["c"], m)

    def _near_corner(self, r, target, inset=250, tall=False):
        """the end of a solid run on any side of the room closest to a target point -> (side, along)."""
        best = None
        n = r["net"]
        for side in SIDES:
            for lo, hi in self.runs(r, side, tall=tall):
                if hi - lo < 2 * inset + 100:
                    continue
                for a in (lo + inset, hi - inset):
                    p, _ = self.wall_pt(n, side, a)
                    d = math.hypot(p[0] - target[0], p[1] - target[1]) if target else 0
                    if best is None or d < best[0]:
                        best = (d, side, a)
        return (best[1], best[2]) if best else None

    def _points(self):
        out = []
        ent = self._entrance()
        F = {}
        for f in self.furn:
            F.setdefault(f["room"], []).append(f)
        for r in self.rooms:
            tp = r["type"]
            if tp == "shaft":
                continue
            fs = F.get(r["id"], [])
            # switch at the latch side of the room's door, else near the corner closest to the entrance
            dr = [op for op in self.ops if op["kind"] == "door" and op.get("into") == r["id"] and op.get("type") != "sliding"]
            placed = False
            for op in dr[:1]:
                for s in SIDES:
                    if any(d[2] is op for d in self.side_info(r, s)["doors"]):
                        along = op["hi"] + 180 if op.get("hinge") == "lo" else op["lo"] - 180
                        placed = bool(self._pt(out, r, "switch2" if tp in ("bed", "bath") else "switch", s, along, 1300))
                        if not placed:
                            along = op["lo"] - 180 if op.get("hinge") == "lo" else op["hi"] + 180
                            placed = bool(self._pt(out, r, "switch", s, along, 1300))
            if not placed and tp != "corridor" or (tp == "corridor" and not placed and ent):
                nc = self._near_corner(r, ent or ((r["bb"][0] + r["bb"][2]) / 2, (r["bb"][1] + r["bb"][3]) / 2))
                if nc:
                    self._pt(out, r, "switch2" if tp == "living" else "switch", nc[0], nc[1], 1300)
            for f in fs:
                b, side = f["box"], f["side"]
                lo, hi = (b[0], b[2]) if side in ("S", "N") else (b[1], b[3])
                t = f["type"]
                if t == "bed":
                    self._pt(out, r, "socket", side, lo - 250, 700)
                    self._pt(out, r, "socket", side, hi + 250, 700)
                    self._pt(out, r, "net", side, hi + 450, 700)
                elif t == "sofa":
                    self._pt(out, r, "socket", side, lo - 150, 300)
                    self._pt(out, r, "socket", side, hi + 150, 300)
                elif t == "tv_cabinet":
                    c = (lo + hi) / 2
                    self._pt(out, r, "socket", side, c - 450, 300)
                    self._pt(out, r, "socket", side, c + 450, 300)
                    self._pt(out, r, "tv", side, c - 150, 300)
                    self._pt(out, r, "net", side, c + 150, 300)
                elif t == "desk":
                    self._pt(out, r, "socket", side, hi - 200, 300)
                    self._pt(out, r, "net", side, hi - 450, 300)
                elif t == "fridge":
                    self._pt(out, r, "socket", side, (lo + hi) / 2, 300)
                elif t == "counter":
                    sinks = [g for g in fs if g["type"] in ("sink", "stove") and g["side"] == side]
                    k = 0
                    for a in [lo + 300 + i * 600 for i in range(int((hi - lo - 300) // 600) + 1)]:
                        if k >= 2 or any(((g["box"][0] + g["box"][2]) / 2 if side in ("S", "N") else (g["box"][1] + g["box"][3]) / 2) - 600 < a <
                                         ((g["box"][0] + g["box"][2]) / 2 if side in ("S", "N") else (g["box"][1] + g["box"][3]) / 2) + 600 for g in sinks):
                            continue
                        if self._pt(out, r, "socket_counter", side, a, 1100):
                            k += 1
                elif t == "stove":
                    self._pt(out, r, "socket_counter", side, (lo + hi) / 2, 2100, note="油烟机")
                    self._pt(out, r, "gas", side, (lo + hi) / 2 + 300, 700, note="燃气")
                elif t == "sink":
                    c = (lo + hi) / 2
                    self._pt(out, r, "cold", side, c - 100, 500)
                    self._pt(out, r, "hot", side, c + 100, 500)
                    self._pt(out, r, "socket", side, c + 350, 500, note="厨宝/净水")
                    out.append(self._floor(r, "waste", self._inset(f, 0.5, 0.35)))
                elif t == "basin":
                    c = (lo + hi) / 2
                    self._pt(out, r, "cold", side, c - 100, 500)
                    self._pt(out, r, "hot", side, c + 100, 500)
                    self._pt(out, r, "socket_wp", side, hi + 150, 1400)
                    out.append(self._floor(r, "waste", self._inset(f, 0.5, 0.35)))
                elif t == "toilet":
                    c = (lo + hi) / 2
                    self._pt(out, r, "cold", side, c - 300, 250)
                    self._pt(out, r, "socket_wp", side, c + 350, 350)
                    out.append(self._floor(r, "waste", self._inset(f, 0.5, 0.45)))
                elif t == "shower":
                    c = (lo + hi) / 2
                    self._pt(out, r, "cold", side, c - 100, 1100)
                    self._pt(out, r, "hot", side, c + 100, 1100)
                    out.append(self._floor(r, "drain_floor", self._inset(f, 0.5, 0.5)))
                elif t == "washer":
                    c = (lo + hi) / 2
                    self._pt(out, r, "cold", side, c, 1100)
                    self._pt(out, r, "socket_wp", side, c + 250, 1300)
                    out.append(self._floor(r, "drain_floor", self._inset(f, 0.5, 1.15)))
                elif t == "mop_sink":
                    self._pt(out, r, "cold", side, (lo + hi) / 2, 700)
                    out.append(self._floor(r, "waste", self._inset(f, 0.5, 0.4)))
                elif t == "dining_table":
                    pass
            if tp == "bath":
                tl = next((f for f in fs if f["type"] == "toilet"), None)
                if tl:
                    out.append(self._floor(r, "drain_floor", self._free_floor(r, fs, tl)))
                nc = self._near_corner(r, None, 300, tall=True)
                wh = [p for p in out if p["room"] == r["id"] and p["kind"] in ("cold", "hot") and p["h"] == 1100]
                if wh:
                    p = wh[0]
                    self._pt(out, r, "socket_wp", p["side"], p["along"] + 450, 2100, note="电热水器")
            if tp in ("living", "bed"):
                ex = [s for s in SIDES if self._edge_t(r, s) >= self.t_ext - 1 and self.side_info(r, s)["windows"] == [] and self.runs(r, s, tall=True)]
                ex = ex or [s for s in SIDES if self.runs(r, s, tall=True)]
                for s in ex[:1]:
                    lo, hi = max(self.runs(r, s, tall=True), key=lambda x: x[1] - x[0])
                    self._pt(out, r, "socket_ac", s, hi - 200, 2200)
            if tp == "dining":
                tb = next((f for f in fs if f["type"] == "dining_table"), None)
                if tb:
                    for s in SIDES:
                        runs = self.runs(r, s)
                        if runs:
                            lo, hi = max(runs, key=lambda x: x[1] - x[0])
                            self._pt(out, r, "socket", s, (lo + hi) / 2, 300)
                            break
            if tp == "entry":
                nc = self._near_corner(r, ent, 400, tall=True)
                if nc:
                    a = self._pt(out, r, "box_strong", nc[0], nc[1], 1800)
                    if a:
                        si = self.side_info(r, nc[0])
                        a2 = nc[1] + 600 if nc[1] + 600 < si["hi"] - 200 else nc[1] - 600
                        self._pt(out, r, "box_weak", nc[0], a2, 500)
        return [p for p in out if p]

    def _inset(self, f, ku, kv):
        """a point inside a furniture box in its wall frame: ku along the wall (0..1), kv away from it (0..1)."""
        b, side = f["box"], f["side"]
        if side == "S":
            return (b[0] + ku * (b[2] - b[0]), b[1] + kv * (b[3] - b[1]))
        if side == "N":
            return (b[0] + ku * (b[2] - b[0]), b[3] - kv * (b[3] - b[1]))
        if side == "W":
            return (b[0] + kv * (b[2] - b[0]), b[1] + ku * (b[3] - b[1]))
        return (b[2] - kv * (b[2] - b[0]), b[1] + ku * (b[3] - b[1]))

    def _free_floor(self, r, fs, near):
        n = r["net"]
        b = near["box"]
        cands = [((b[0] + b[2]) / 2 + dx, (b[1] + b[3]) / 2 + dy) for dx in (0, -500, 500, -700, 700) for dy in (0, -500, 500, -700, 700)]
        for p in cands:
            if n[0] + 200 < p[0] < n[2] - 200 and n[1] + 200 < p[1] < n[3] - 200 and not any(
                    g["box"][0] - 100 < p[0] < g["box"][2] + 100 and g["box"][1] - 100 < p[1] < g["box"][3] + 100 for g in fs):
                return p
        return ((n[0] + n[2]) / 2, (n[1] + n[3]) / 2)

    @staticmethod
    def _floor(r, kind, at):
        return {"kind": kind, "at": tuple(at), "n": (0, 1), "h": 0, "room": r["id"], "floor": True}

    # ---------------------------------------------------------------- lights
    def _lights(self):
        out = []
        F = {}
        for f in self.furn:
            F.setdefault(f["room"], []).append(f)
        for r in self.rooms:
            n = r["net"]
            cx, cy = (n[0] + n[2]) / 2, (n[1] + n[3]) / 2
            w, h = n[2] - n[0], n[3] - n[1]
            c = r["ceiling"]
            tp = r["type"]
            if tp == "shaft":
                continue
            if tp == "living" and c["type"] == "drop":
                out.append({"kind": "pendant", "at": (cx, cy), "room": r["id"]})
            elif tp == "dining":
                tb = next((f for f in F.get(r["id"], []) if f["type"] == "dining_table"), None)
                p = ((tb["box"][0] + tb["box"][2]) / 2, (tb["box"][1] + tb["box"][3]) / 2) if tb else (cx, cy)
                out.append({"kind": "pendant", "at": p, "room": r["id"]})
            elif tp in ("kitchen",):
                out.append({"kind": "panel", "at": (cx, cy), "room": r["id"], "size": (600, 300) if w >= h else (300, 600)})
            elif tp == "bath":
                out.append({"kind": "heater", "at": (cx, cy), "room": r["id"]})
                bs = next((f for f in F.get(r["id"], []) if f["type"] == "basin"), None)
                if bs:
                    out.append({"kind": "downlight", "at": self._inset(bs, 0.5, 0.8), "room": r["id"]})
            elif tp in ("entry", "corridor"):
                long_x = w >= h
                L = w if long_x else h
                k = max(1, int(L // 1200))
                for i in range(k):
                    t = (i + 0.5) / k
                    out.append({"kind": "downlight", "at": (n[0] + t * w, cy) if long_x else (cx, n[1] + t * h), "room": r["id"]})
            elif tp == "balcony":
                out.append({"kind": "ceiling_light", "at": (cx, cy), "room": r["id"]})
                long_x = w >= h
                L = min(2400, (w if long_x else h) - 400)
                if long_x:
                    out.append({"kind": "rack", "at": (cx, n[1] + 350), "room": r["id"], "size": (L, 120)})
                else:
                    out.append({"kind": "rack", "at": (n[0] + 350, cy), "room": r["id"], "size": (120, L)})
            else:
                out.append({"kind": "ceiling_light", "at": (cx, cy), "room": r["id"]})
            if c["type"] == "drop":
                band = c.get("band", 450)
                bx = (n[0] + band / 2, n[1] + band / 2, n[2] - band / 2, n[3] - band / 2)
                for (a, b) in (((bx[0], bx[1]), (bx[2], bx[1])), ((bx[2], bx[1]), (bx[2], bx[3])), ((bx[2], bx[3]), (bx[0], bx[3])),
                               ((bx[0], bx[3]), (bx[0], bx[1]))):
                    L = math.hypot(b[0] - a[0], b[1] - a[1])
                    k = max(1, int(round(L / 1300)))
                    for i in range(k):
                        t = (i + 0.5) / k
                        out.append({"kind": "downlight", "at": (a[0] + t * (b[0] - a[0]), a[1] + t * (b[1] - a[1])), "room": r["id"]})
        return out

    # ---------------------------------------------------------------- elevations
    def _pick_elevations(self):
        out = []
        F = {}
        for f in self.furn:
            F.setdefault(f["room"], []).append(f)
        for r in self.rooms:
            fs = F.get(r["id"], [])
            if r["type"] == "living":
                tv = next((f for f in fs if f["type"] == "tv_cabinet"), None)
                so = next((f for f in fs if f["type"] == "sofa"), None)
                if tv:
                    out.append({"room": r["id"], "sides": [tv["side"]], "title": f"{r['name']}电视背景墙立面", "feature": True})
                if so:
                    out.append({"room": r["id"], "sides": [so["side"]], "title": f"{r['name']}沙发背景墙立面"})
        beds = [r for r in self.rooms if r["type"] == "bed"]
        beds.sort(key=lambda r: (0 if r["name"].startswith("主") else 1, -r["area"]))
        for r in beds[:1]:
            bd = next((f for f in F.get(r["id"], []) if f["type"] == "bed"), None)
            if bd:
                out.append({"room": r["id"], "sides": [bd["side"]], "title": f"{r['name']}床头背景墙立面"})
        for tp, kinds in (("kitchen", ("counter", "fridge")), ("bath", ("toilet", "basin", "shower"))):
            for r in [x for x in self.rooms if x["type"] == tp][:1]:
                ss = {f["side"] for f in F.get(r["id"], []) if f["type"] in kinds}
                if not ss:
                    continue
                seq = _cyc(ss)
                out.append({"room": r["id"], "sides": seq, "title": f"{r['name']}展开立面", "unfold": True})
        for i, e in enumerate(out):
            e["letter"] = "ABCDEFGH"[i]
        return out


def _cyc(ss):
    """sides in clockwise order, contiguous (S W N E cycle), starting after the gap."""
    ss = list(ss)
    if len(ss) >= 4:
        return list(SIDES)
    for k in range(4):
        seq = [SIDES[(k + i) % 4] for i in range(4)]
        sel = [s for s in seq if s in ss]
        if seq[:len(sel)] == sel:
            return sel
    return sorted(ss, key=SIDES.index)


# ============================================================================================ drawing helpers (entities)

def _L(a, b, layer="构造", lw=0.25, **kw):
    e = {"type": "line", "a": [round(a[0], 1), round(a[1], 1)], "b": [round(b[0], 1), round(b[1], 1)], "layer": layer, "lw": lw}
    e.update({k: v for k, v in kw.items() if v is not None})
    return e


def _R(box, layer="构造", lw=0.25, **kw):
    e = {"type": "rect", "box": [round(v, 1) for v in box], "layer": layer, "lw": lw}
    e.update({k: v for k, v in kw.items() if v is not None})
    return e


def _P(pts, closed=True, layer="构造", lw=0.25, **kw):
    e = {"type": "poly", "points": [[round(p[0], 1), round(p[1], 1)] for p in pts], "closed": closed, "layer": layer, "lw": lw}
    e.update({k: v for k, v in kw.items() if v is not None})
    return e


def _C(c, r, layer="构造", lw=0.25, **kw):
    e = {"type": "circle", "c": [round(c[0], 1), round(c[1], 1)], "r": round(r, 1), "layer": layer, "lw": lw}
    e.update({k: v for k, v in kw.items() if v is not None})
    return e


def _T(at, text, h=3.0, **kw):
    e = {"type": "text", "at": [round(at[0], 1), round(at[1], 1)], "text": text, "h": h}
    e.update({k: v for k, v in kw.items() if v is not None})
    return e


def _H(pattern, box=None, points=None, **kw):
    e = {"type": "hatch", "pattern": pattern, "layer": kw.pop("layer", "填充")}
    if box is not None:
        e["box"] = [round(v, 1) for v in box]
    else:
        e["points"] = [[round(p[0], 1), round(p[1], 1)] for p in points]
    e.update({k: v for k, v in kw.items() if v is not None})
    return e


def _lab(at, text, h=2.5, d="free", **kw):
    e = {"type": "label", "at": [round(at[0], 1), round(at[1], 1)], "text": text, "h": h, "dir": d}
    e.update(kw)
    return e


def _tw(s, h):
    return sum(1.2 * h if (0x2E80 <= ord(c) <= 0x9FFF or 0xFF00 <= ord(c) <= 0xFFEF) else 0.72 * h for c in str(s))


def _ell(c, rx, ry, n=20):
    return [(c[0] + rx * math.cos(2 * math.pi * i / n), c[1] + ry * math.sin(2 * math.pi * i / n)) for i in range(n)]


def frame(box, side):
    """local wall frame of a box backed onto `side`: u along the wall, v away from it -> world (x, y); and (L, D)."""
    b0, b1, b2, b3 = box
    if side == "S":
        return (lambda u, v: (b0 + u, b1 + v)), b2 - b0, b3 - b1
    if side == "N":
        return (lambda u, v: (b2 - u, b3 - v)), b2 - b0, b3 - b1
    if side == "W":
        return (lambda u, v: (b0 + v, b3 - u)), b3 - b1, b2 - b0
    return (lambda u, v: (b2 - v, b1 + u)), b3 - b1, b2 - b0


def furn_entities(f, layer="构造", lw=0.18, tag="furniture"):
    """a furniture / fixture block drawn parametrically in its wall frame."""
    t, side = f["type"], f.get("side") or "S"
    F, L, D = frame(f["box"], side)
    E = []

    def rect(u0, v0, u1, v1, w=lw, **kw):
        E.append(_P([F(u0, v0), F(u1, v0), F(u1, v1), F(u0, v1)], True, layer, w, **kw))

    def line(u0, v0, u1, v1, w=0.13):
        E.append(_L(F(u0, v0), F(u1, v1), layer, w))

    def ell(cu, cv, ru, rv, w=lw):
        E.append(_P([F(cu + ru * math.cos(2 * math.pi * i / 20), cv + rv * math.sin(2 * math.pi * i / 20)) for i in range(20)], True, layer, w))
    if t == "dining_table":
        b = f["box"]
        tl, td = f.get("table") or [1400, 800]
        cx, cy = (b[0] + b[2]) / 2, (b[1] + b[3]) / 2
        long_x = side in ("S", "N")
        hx, hy = (tl / 2, td / 2) if long_x else (td / 2, tl / 2)
        E.append(_R((cx - hx, cy - hy, cx + hx, cy + hy), layer, lw, tag=tag))
        n = 3 if tl >= 1400 else 2
        for i in range(n):
            a = -tl / 2 + tl * (i + 0.5) / n
            for k in (-1, 1):
                if long_x:
                    y0 = cy + k * (hy + 60) if k > 0 else cy - hy - 60 - 420
                    E.append(_R((cx + a - 210, y0, cx + a + 210, y0 + 420), layer, 0.13))
                else:
                    x0 = cx + hx + 60 if k > 0 else cx - hx - 60 - 420
                    E.append(_R((x0, cy + a - 210, x0 + 420, cy + a + 210), layer, 0.13))
        return E
    rect(0, 0, L, D, tag=tag)
    if t == "bed":
        rect(0, 0, L, 70, 0.13)
        if L >= 1400:
            rect(0.08 * L, 140, 0.47 * L, 520, 0.13); rect(0.53 * L, 140, 0.92 * L, 520, 0.13)
        else:
            rect(0.15 * L, 140, 0.85 * L, 520, 0.13)
        line(0, 0.4 * D, L, 0.4 * D)
        line(0.62 * L, D, L, D - 0.38 * L if D - 0.38 * L > 0.4 * D else 0.42 * D)
    elif t == "nightstand":
        rect(50, 50, L - 50, D - 50, 0.13)
    elif t == "sofa":
        rect(0, 0, L, 200, 0.13); rect(0, 0, 200, D, 0.13); rect(L - 200, 0, L, D, 0.13)
        for i in (1, 2):
            u = 200 + (L - 400) * i / 3
            line(u, 200, u, D)
    elif t == "coffee_table":
        rect(60, 60, L - 60, D - 60, 0.13)
    elif t == "tv_cabinet":
        rect(0.18 * L, 40, 0.82 * L, 110, 0.13)
    elif t == "wardrobe" or t == "shelf" or t == "bookshelf":
        line(40, D / 2, L - 40, D / 2, 0.13)
        if t == "wardrobe":
            u = 220
            while u < L - 150:
                line(u - 70, D / 2 - 150, u + 70, D / 2 + 150, 0.09)
                u += 260
    elif t == "sink":
        rect(60, 70, L / 2 - 20, D - 50, 0.13); rect(L / 2 + 20, 70, L - 60, D - 50, 0.13)
        E.append(_C(F(L / 2, 40), 22, layer, 0.13))
    elif t == "stove":
        for k in (0.27, 0.73):
            E.append(_C(F(k * L, D / 2), min(L, D) * 0.2, layer, 0.13))
            E.append(_C(F(k * L, D / 2), min(L, D) * 0.08, layer, 0.13))
    elif t == "fridge":
        line(0, 0, L, D, 0.09); line(0, D, L, 0, 0.09)
    elif t == "toilet":
        rect(20, 0, L - 20, 190, 0.13)
        ell(L / 2, 190 + (D - 190) * 0.5, L * 0.45, (D - 190) * 0.5)
        ell(L / 2, 190 + (D - 190) * 0.52, L * 0.3, (D - 190) * 0.34, 0.13)
    elif t == "basin":
        ell(L / 2, D * 0.55, L * 0.33, D * 0.3)
        E.append(_C(F(L / 2, 70), 25, layer, 0.13))
    elif t == "shower":
        line(0, 0, L, D, 0.09)
        E.append(_C(F(L / 2, D / 2), 60, layer, 0.13))
    elif t == "shoe_cabinet" or t == "cabinet":
        line(0, 0, L, D, 0.09)
    elif t == "washer":
        E.append(_C(F(L / 2, D / 2), min(L, D) * 0.36, layer, 0.13))
    elif t == "mop_sink":
        rect(50, 50, L - 50, D - 50, 0.13)
        E.append(_C(F(L / 2, D / 2), 35, layer, 0.13))
    elif t == "desk":
        line(0, 600, L, 600, 0.13)
        rect(L / 2 - 230, 680, L / 2 + 230, min(D, 1100), 0.13)
    elif t == "bathtub":
        rect(60, 60, L - 60, D - 60, 0.13)
    return E


# point symbols: (kind) -> name in the legend, mounting note
SYM = {"socket": ("五孔插座", "H=300（床头 H=700）"), "socket_counter": ("台面/油烟机插座（16A 防溅）", "H=1100（油烟机 H=2100）"),
       "socket_ac": ("空调插座（16A）", "H=2200"), "socket_wp": ("防溅插座（带开关）", "H=1400 / 坐便 H=350 / 热水器 H=2100"),
       "switch": ("单联开关", "H=1300"), "switch2": ("双联开关", "H=1300"), "tv": ("电视信号点", "H=300"), "net": ("网络信息点", "H=300 / 床头 H=700"),
       "box_strong": ("强电配电箱", "底边 H=1800"), "box_weak": ("弱电箱（多媒体箱）", "底边 H=500"), "gas": ("燃气接口", "H=700（燃气公司施工）"),
       "cold": ("冷水给水点", "按洁具：洗手盆/水槽 H=500，坐便 H=250，淋浴 H=1100，洗衣机 H=1100"), "hot": ("热水给水点", "同冷水，左热右冷"),
       "drain_floor": ("地漏（防臭）", "DN50，地面找坡 ≥1%"), "waste": ("排水口", "坐便 DN110，其余 DN50")}
LIGHT = {"pendant": "吊灯", "ceiling_light": "吸顶灯", "downlight": "筒灯（LED 7W）", "panel": "集成吊顶平板灯 300×600", "heater": "风暖浴霸（带排风）",
         "rack": "电动晾衣架", "strip": "LED 灯带（暗藏）"}


def sym_entities(p, s):
    """one point symbol at a wall face (or on the floor), sized in paper mm (s = view scale)."""
    k = p["kind"]
    x, y = p["at"]
    nx, ny = p["n"]
    tx, ty = -ny, nx
    F = lambda u, v: (x + (u * tx + v * nx) * s, y + (u * ty + v * ny) * s)   # noqa: E731
    E = []
    tag = {"socket": "socket", "socket_counter": "socket", "socket_ac": "socket", "socket_wp": "socket", "switch": "switch",
           "switch2": "switch", "tv": "weak", "net": "weak", "box_strong": "box_strong", "box_weak": "box_weak", "gas": "gas",
           "cold": "water", "hot": "water", "drain_floor": "drain", "waste": "waste"}[k]
    lay = "排水" if tag in ("water", "drain", "waste") else "构造"
    if k.startswith("socket"):
        r = 1.1
        arc = [F(r * math.cos(math.pi * i / 10), 0.25 + r * math.sin(math.pi * i / 10)) for i in range(11)]
        E.append(_P(arc, True, lay, 0.25, tag=tag, fill=0.85 if k in ("socket_counter", "socket_wp") else None))
        E.append(_L(F(0, 0.25 + r), F(0, 0.25 + r + 0.9), lay, 0.25))
        E.append(_L(F(-0.7, 0.25 + r + 0.9), F(0.7, 0.25 + r + 0.9), lay, 0.25))
        if k in ("socket_ac", "socket_wp"):
            E.append(_L(F(-0.5, 0.25 + r + 1.4), F(0.5, 0.25 + r + 1.4), lay, 0.25))
    elif k in ("switch", "switch2"):
        c = F(0, 1.2)
        E.append(_C(c, 0.6 * s, lay, 0.25, tag=tag, fill=0.85))
        for j in range((2 if k == "switch2" else 1)):
            a = F(0.3 + 0.0 * j, 1.5)
            b = F(1.5 + 0.6 * j, 2.8 - 0.3 * j)
            E.append(_L(F(0.4, 1.6), F(1.6, 2.8 + 0.5 * j), lay, 0.25))
            E.append(_L(F(1.6, 2.8 + 0.5 * j), F(2.1, 2.3 + 0.5 * j), lay, 0.25))
    elif k in ("tv", "net"):
        E.append(_P([F(-1.1, 0.25), F(1.1, 0.25), F(0, 2.0)], True, lay, 0.25, tag=tag, fill=0.85 if k == "tv" else None))
    elif k in ("box_strong", "box_weak"):
        pts = [F(-2.2, 0.2), F(2.2, 0.2), F(2.2, 1.6), F(-2.2, 1.6)]
        E.append(_P(pts, True, lay, 0.35, tag=tag))
        if k == "box_strong":
            E.append(_P([F(-2.2, 0.2), F(2.2, 0.2), F(2.2, 1.6)], True, lay, 0.13, fill=0.85))
        else:
            E.append(_L(F(-2.2, 0.2), F(2.2, 1.6), lay, 0.18)); E.append(_L(F(-2.2, 1.6), F(2.2, 0.2), lay, 0.18))
    elif k == "gas":
        E.append(_P([F(-0.9, 0.3), F(0.9, 0.3), F(0.9, 2.1), F(-0.9, 2.1)], True, lay, 0.25, tag=tag))
        E.append(_L(F(-0.9, 2.1), F(0.9, 0.3), lay, 0.18))
    elif k in ("cold", "hot"):
        c = F(0, 1.3)
        E.append(_C(c, 0.85 * s, lay, 0.25, tag=tag, fill=0.85 if k == "hot" else None))
        E.append(_L(F(0, 0), F(0, 0.45), lay, 0.25))
    elif k == "drain_floor":
        E.append(_C((x, y), 1.3 * s, lay, 0.25, tag=tag))
        for d in (-0.5, 0, 0.5):
            E.append(_L((x - 1.1 * s, y + d * s), (x + 1.1 * s, y + d * s), lay, 0.13))
    elif k == "waste":
        E.append(_C((x, y), 0.9 * s, lay, 0.35, tag=tag, fill=0.85))
    return E


def light_entities(l, s):
    k = l["kind"]
    x, y = l["at"]
    E = []
    if k == "pendant":
        E += [_C((x, y), 3.0 * s, tag="light"), _C((x, y), 1.8 * s, lw=0.18)]
        for a in (45, 135):
            c, d = math.cos(math.radians(a)) * 3.0 * s, math.sin(math.radians(a)) * 3.0 * s
            E.append(_L((x - c, y - d), (x + c, y + d), lw=0.18))
    elif k == "ceiling_light":
        E.append(_C((x, y), 2.4 * s, tag="light"))
        for a in (45, 135):
            c, d = math.cos(math.radians(a)) * 2.4 * s, math.sin(math.radians(a)) * 2.4 * s
            E.append(_L((x - c, y - d), (x + c, y + d), lw=0.18))
    elif k == "downlight":
        E.append(_C((x, y), 1.0 * s, tag="light"))
        E.append(_C((x, y), 0.35 * s, lw=0.18, fill=0.85))
    elif k == "panel":
        w, h = l.get("size", (600, 300))
        E.append(_R((x - w / 2, y - h / 2, x + w / 2, y + h / 2), tag="light"))
        E.append(_L((x - w / 2, y - h / 2), (x + w / 2, y + h / 2), lw=0.13))
        E.append(_L((x - w / 2, y + h / 2), (x + w / 2, y - h / 2), lw=0.13))
    elif k == "heater":
        E.append(_R((x - 150, y - 150, x + 150, y + 150), tag="light"))
        E.append(_C((x, y), 100, lw=0.18))
        for a in (0, 120, 240):
            E.append(_L((x, y), (x + 95 * math.cos(math.radians(a)), y + 95 * math.sin(math.radians(a))), lw=0.13))
    elif k == "rack":
        w, h = l["size"]
        E.append(_R((x - w / 2, y - h / 2, x + w / 2, y + h / 2), lw=0.18, tag="rack"))
        E.append(_L((x - w / 2, y), (x + w / 2, y), lw=0.13, ls="dashed"))
    return E


def _legend_sym(kind, s=1.0):
    """legend entities (paper mm around (0, 0)) for a point / light kind."""
    if kind in SYM:
        p = {"kind": kind, "at": (0, -1.2 if kind not in ("drain_floor", "waste") else 0), "n": (0, 1)}
        return sym_entities(p, 1.0)
    if kind in ("pendant", "ceiling_light", "downlight"):
        return light_entities({"kind": kind, "at": (0, 0)}, 0.8)
    if kind == "panel":
        return [_R((-2.6, -1.3, 2.6, 1.3)), _L((-2.6, -1.3), (2.6, 1.3), lw=0.13), _L((-2.6, 1.3), (2.6, -1.3), lw=0.13)]
    if kind == "heater":
        return [_R((-1.8, -1.8, 1.8, 1.8)), _C((0, 0), 1.2, lw=0.18)]
    if kind == "rack":
        return [_R((-5, -0.6, 5, 0.6), lw=0.18), _L((-5, 0), (5, 0), lw=0.13, ls="dashed")]
    if kind == "strip":
        return [_L((-5, 0), (5, 0), "标注", 0.35, ls="dashed")]
    return [_R((-3, -1.5, 3, 1.5))]


# ============================================================================================ sheets

class InteriorGeom(_Model):
    """the parametric sheets (sitework's spec_from_brief calls sheet_<key>)."""

    def __init__(self, it):
        super().__init__(it)
        X, Y = self.ext[2] - self.ext[0], self.ext[3] - self.ext[1]
        self.scale = next((s for s in (50, 60, 75, 100) if (X + 3600) / s <= 268 and (Y + 3000) / s <= 210), 100)
        self.wall_rect_all = self.wall_rects(self.walls("all"))

    # ---------------------------------------------------------------- shared plan pieces
    def _holes(self, seg_pool):
        out = []
        ids = {id(s) for s in seg_pool}
        for op in self.ops:
            s = op["seg"]
            if id(s) not in ids:
                continue
            h = s["t"] / 2 + 1
            out.append((op["lo"], s["c"] - h, op["hi"], s["c"] + h) if s["o"] == "h" else (s["c"] - h, op["lo"], s["c"] + h, op["hi"]))
        return out

    def _walls_e(self, mode="after"):
        """walls as entities. mode plan: existing solid + demolish dashed red + new hatched; after: existing + new;
        light: outlines only (electrical / ceiling backgrounds)."""
        E = []
        allw = self.walls("all")
        ex = [s for s in self.segs if not s["open"] and s["status"] == "existing"]
        nw = [s for s in self.segs if not s["open"] and s["status"] == "new"]
        dm = [s for s in self.segs if not s["open"] and s["status"] == "demolish"]
        ref = ex + nw + (dm if mode == "plan" else [])
        ex_r = self.wall_rects(ex, ref)
        holes = self._holes(ex + nw)
        cells, edges = rect_union(ex_r, holes)
        for c in cells:
            if mode != "light":
                E.append(_H("solid", c, shade=0.55, layer="填充", material="原墙体"))
        for a, b in edges:
            E.append(_L(a, b, "构造", 0.5 if mode != "light" else 0.35, tag="wall"))
        if nw:
            nr = self.wall_rects(nw, ref)
            cells, edges = rect_union(nr, holes)
            for c in cells:
                E.append(_H("ansi", c, layer="构造", material="新砌墙体"))
                E.append({"type": "zone", "box": list(c), "material": "new_wall"})
            for a, b in edges:
                E.append(_L(a, b, "构造", 0.5, tag="wall_new"))
        if mode == "plan" and dm:
            dr = self.wall_rects(dm, ref)
            for c in dr:
                E.append(_R(c, "拆除", 0.35, ls="dashed", tag="wall_demolish"))
                E.append(_H("ansi", c, layer="拆除", material="拆除墙体"))
                E.append({"type": "zone", "box": list(c), "material": "demolish"})
        return E

    def _door_e(self, op, light=False):
        s = op["seg"]
        t, c = s["t"], s["c"]
        lo, hi = op["lo"], op["hi"]
        horiz = s["o"] == "h"
        typ = op.get("type", "swing")
        E = []
        if typ == "opening":
            return E
        if typ == "sliding":
            mid = (lo + hi) / 2
            for k, (a0, a1) in enumerate(((lo, mid + 60), (mid - 60, hi))):
                off = (k - 0.5) * t / 3
                E.append(_R((a0, c + off - 20, a1, c + off + 20) if horiz else (c + off - 20, a0, c + off + 20, a1), "构造", 0.18,
                            tag="door"))
            return E
        sgn = self._side_of(s, op.get("into"))
        face = c + sgn * t / 2
        L = hi - lo
        hp = lo if op.get("hinge", "lo") == "lo" else hi
        far = hi if hp == lo else lo
        if horiz:
            H = (hp, face); tip = (hp, face + sgn * L)
            a_tip = 90 if sgn > 0 else 270
            a_jam = 0 if far > hp else 180
        else:
            H = (face, hp); tip = (face + sgn * L, hp)
            a_tip = 0 if sgn > 0 else 180
            a_jam = 90 if far > hp else 270
        a1, a2 = (a_tip, a_jam) if (a_jam - a_tip) % 360 == 90 else (a_jam, a_tip)
        E.append(_L(H, tip, "构造", 0.25, tag="door"))
        E.append({"type": "arc", "c": [round(H[0], 1), round(H[1], 1)], "r": round(L, 1), "a1": a1, "a2": a2, "layer": "构造", "lw": 0.13})
        return E

    def _window_e(self, op):
        s = op["seg"]
        t, c = s["t"], s["c"]
        E = []
        for off in (-t / 2, -t / 6, t / 6, t / 2):
            E.append(_L((op["lo"], c + off), (op["hi"], c + off)) if s["o"] == "h" else _L((c + off, op["lo"]), (c + off, op["hi"])))
            E[-1].update(lw=0.18, tag="window")
        for v in (op["lo"], op["hi"]):
            E.append(_L((v, c - t / 2), (v, c + t / 2), lw=0.18) if s["o"] == "h" else _L((c - t / 2, v), (c + t / 2, v), lw=0.18))
        return E

    def _openings_e(self, doors=True, windows=True, plan_state=False):
        E = []
        for op in self.ops:
            if plan_state and op.get("new") and op["kind"] == "door":
                pass
            if op["kind"] == "door" and doors:
                E += self._door_e(op)
            elif op["kind"] == "window" and windows:
                E += self._window_e(op)
        return E

    def _dims(self, offs=(12, 21)):
        """outer dimension chains: the wall axes met along each side (bottom / left with the overall size outside)."""
        X0, Y0, X1, Y1 = self.ext
        segs = self.walls("all")

        def clean(v):
            v = sorted(v)
            return [x for i, x in enumerate(v) if i == 0 or x - v[i - 1] > 50]
        yb = min((r["bb"][1] for r in self.rooms if r["type"] != "balcony"), default=Y0)
        xl = min((r["bb"][0] for r in self.rooms if r["type"] != "balcony"), default=X0)
        xr = max((r["bb"][2] for r in self.rooms if r["type"] != "balcony"), default=X1)
        bot = clean({round(s["c"]) for s in segs if s["o"] == "v" and s["u"] <= yb + 1} | {round(X0), round(X1)})
        top = clean({round(s["c"]) for s in segs if s["o"] == "v" and s["v"] >= Y1 - 1} | {round(X0), round(X1)})
        lef = clean({round(s["c"]) for s in segs if s["o"] == "h" and s["u"] <= xl + 1} | {round(Y0), round(Y1)})
        rig = clean({round(s["c"]) for s in segs if s["o"] == "h" and s["v"] >= xr - 1} | {round(Y0), round(Y1)})
        return [{"chain": bot, "axis": "x", "base": Y0, "offset": -offs[0]},
                {"a": [X0, Y0], "b": [X1, Y0], "offset": -offs[1], "value": round(X1 - X0)},
                {"chain": lef, "axis": "y", "base": X0, "offset": -offs[0]},
                {"a": [X0, Y0], "b": [X0, Y1], "offset": -offs[1], "value": round(Y1 - Y0)},
                {"chain": top, "axis": "x", "base": Y1, "offset": offs[0]},
                {"chain": rig, "axis": "y", "base": X1, "offset": offs[0]}]

    def _north(self):
        X0, Y0, X1, Y1 = self.ext
        return [{"type": "north", "at": [X1 + 34 * self.scale, Y1 - 6 * self.scale], "r": 7}]

    def _room_texts(self, avoid, area=True, h=3.2, extra=None, hard=None):
        """room name (and net area) at a free spot inside each room: not on furniture, index marks or other names."""
        s = self.scale
        E, placed = [], []
        for r in self.rooms:
            if r["type"] == "shaft":
                lines = [r["name"]]
            else:
                lines = [r["name"]] + ([f"{r['area']:.2f}㎡"] if area else []) + ((extra or {}).get(r["id"]) or [])
            hs = [h] + [2.5] * (len(lines) - 1)
            w = max(_tw(t, hh) for t, hh in zip(lines, hs)) * s + 200
            ht = sum(hh * 1.5 for hh in hs) * s
            n = r["net"]
            best = None
            for attempt in range(3):
                if attempt == 2:   # a small room: the name alone, smaller (its area is in the 工程量表)
                    lines, hs = [lines[0]], [2.5]
                    w = _tw(lines[0], 2.5) * s + 100
                    ht = 2.5 * 1.5 * s
                pool = (avoid + (hard or [])) if attempt == 0 else (hard or [])
                best = self._free_spot(r, n, w, ht, pool + placed)
                if best:
                    break
            if not best:
                cx, cy = (n[0] + n[2]) / 2, (n[1] + n[3]) / 2
                best = (cx, cy, (cx - w / 2, cy - ht / 2, cx + w / 2, cy + ht / 2))
            cx, cy, b = best
            placed.append(b)
            y = cy + ht / 2
            for k, (t, hh) in enumerate(zip(lines, hs)):
                y -= hh * 1.5 * s
                E.append(_T((cx, y + hh * 0.75 * s), t, hh, tag="room_label" if k == 0 else None, layer="文字"))
        return E

    @staticmethod
    def _free_spot(r, n, w, ht, pool):
        for fy in (0.5, 0.4, 0.6, 0.3, 0.7, 0.22, 0.78, 0.15, 0.85):
            for fx in (0.5, 0.38, 0.62, 0.28, 0.72, 0.2, 0.8):
                cx, cy = n[0] + fx * (n[2] - n[0]), n[1] + fy * (n[3] - n[1])
                b = (cx - w / 2, cy - ht / 2, cx + w / 2, cy + ht / 2)
                if b[0] < n[0] or b[2] > n[2] or b[1] < n[1] or b[3] > n[3]:
                    continue
                if r.get("from_plan") and not all(_pip(x, y, r["pts"]) for x in (b[0], b[2]) for y in (b[1], b[3])):
                    continue
                if any(_hit(b, a) for a in pool):
                    continue
                return (cx, cy, b)
        return None

    def _furn_boxes(self):
        return [f["box"] for f in self.furn]

    def _index_e(self):
        """立面索引 marks (circle + letter + pointer to each wall it looks at)."""
        s = self.scale
        E, boxes = [], []
        for e in self.elevs:
            r = self.by_id[e["room"]]
            n = r["net"]
            cx, cy = (n[0] + n[2]) / 2, (n[1] + n[3]) / 2
            # a free spot (no furniture, no other mark), nearest to the wall it looks at
            side = e["sides"][0] if not e.get("unfold") else None
            want = {"S": (cx, n[1]), "N": (cx, n[3]), "W": (n[0], cy), "E": (n[2], cy), None: (cx, cy)}[side]
            cands = []
            for fx in [i / 12 for i in range(1, 12)]:
                for fy in [i / 12 for i in range(1, 12)]:
                    px, py = n[0] + fx * (n[2] - n[0]), n[1] + fy * (n[3] - n[1])
                    bb = (px - 4.5 * s, py - 4.5 * s, px + 4.5 * s, py + 4.5 * s)
                    if bb[0] < n[0] or bb[2] > n[2] or bb[1] < n[1] or bb[3] > n[3]:
                        continue
                    if any(_hit(bb, f) for f in self._furn_boxes() + boxes):
                        continue
                    d = math.hypot(px - want[0], py - want[1]) if side else math.hypot(px - cx, py - cy)
                    cands.append((d, px, py))
            if cands:
                _, cx, cy = min(cands)
            R = 3.2 * s
            E.append(_C((cx, cy), R, "索引", 0.35, tag="elev_index"))
            E.append(_T((cx, cy), e["letter"], 2.8, layer="索引"))
            for side in e["sides"]:
                ux, uy = {"S": (0, -1), "N": (0, 1), "W": (-1, 0), "E": (1, 0)}[side]
                px, py = -uy, ux
                tip = (cx + ux * 5.6 * s, cy + uy * 5.6 * s)
                b1 = (cx + ux * R * 0.72 + px * R * 0.7, cy + uy * R * 0.72 + py * R * 0.7)
                b2 = (cx + ux * R * 0.72 - px * R * 0.7, cy + uy * R * 0.72 - py * R * 0.7)
                E.append(_P([tip, b1, b2], True, "索引", 0.25, fill=0.9))
            boxes.append((cx - 6 * s, cy - 6 * s, cx + 6 * s, cy + 6 * s))
        return E, boxes

    def _common_notes(self):
        return [f"图中尺寸以毫米（mm）计，标高以米（m）计；±0.000 为室内地面完成面，层高 {self.H:g}。",
                "房间尺寸为轴线尺寸，面积为扣除墙体后的套内净面积（按图计算）。"]

    # ---------------------------------------------------------------- 原始平面及拆改图
    def sheet_plan(self):
        s = self.scale
        E = self._walls_e("plan") + self._openings_e()
        avoid = []
        E += self._room_texts(avoid, area=False, h=3.2)
        for d in self.alter["demolish"]:
            seg = next((x for x in self.segs if x["status"] == "demolish" and set(x["rooms"]) == {d["a"], d["b"]}), None)
            if seg:
                p = ((seg["u"] + seg["v"]) / 2, seg["c"]) if seg["o"] == "h" else (seg["c"], (seg["u"] + seg["v"]) / 2)
                nd = d.get("new_door")
                txt = f"拆除墙体（长{d['len']:g}）" + (f"，新做{nd['name']} {nd['w']:g}" if nd else "")
                E.append(_lab((p[0] - (seg["v"] - seg["u"]) * 0.3, p[1]) if seg["o"] == "h" else p, txt, 2.5, "up", tag="demolish_label"))
        for d in self.alter["new"]:
            seg = next((x for x in self.segs if x["status"] == "new" and set(x["rooms"]) == {d["a"], d["b"]} and not x.get("new_of")), None)
            if seg:
                p = ((seg["u"] + seg["v"]) / 2, seg["c"]) if seg["o"] == "h" else (seg["c"], (seg["u"] + seg["v"]) / 2)
                E.append(_lab(p, f"新砌{d['t']:g}厚{d.get('material') or '轻质'}隔墙（{d['len']:g}）", 2.5, "up", tag="new_label"))
        for r in self.rooms:
            if r["type"] == "shaft":
                continue
        E += self._north()
        legend = [{"sym": "entities", "entities": [_R((-5, -1.6, 5, 1.6), lw=0.5), _H("solid", (-5, -1.6, 5, 1.6), shade=0.55)], "text": "原有墙体（保留）"},
                  {"sym": "entities", "entities": [_R((-5, -1.6, 5, 1.6), "拆除", 0.35, ls="dashed"),
                                                   _H("ansi", (-5, -1.6, 5, 1.6), layer="拆除")], "text": "拆除墙体"},
                  {"sym": "entities", "entities": [_R((-5, -1.6, 5, 1.6), lw=0.5), _H("ansi", (-5, -1.6, 5, 1.6), layer="构造")], "text": "新砌墙体"}]
        notes = self._common_notes()
        if self.alter["demolish"]:
            notes.append("拆除：" + "；".join(f"{self.by_id[d['a']]['name']}与{self.by_id[d['b']]['name']}之间墙体 {d['len']:g}" +
                                           (f"（改{d['new_door']['name']} {d['new_door']['w']:g}）" if d.get("new_door") else "")
                                           for d in self.alter["demolish"]) + "。拆除前须确认为非承重墙，严禁破坏承重墙、梁柱及外墙。")
        if self.alter["new"]:
            notes.append("新砌：" + "；".join(f"{self.by_id[d['a']]['name']}与{self.by_id[d['b']]['name']}之间 {d['t']:g}厚"
                                           f"{d.get('material') or '轻质'}隔墙 {d['len']:g}" for d in self.alter["new"]) +
                         "；轻钢龙骨隔墙内填50厚岩棉，双面9.5厚石膏板，与原墙、楼板连接牢固。")
        if not (self.alter["demolish"] or self.alter["new"]):
            notes.append("本户未提出拆改墙体，原有墙体全部保留（如有拆改请标注）。")
        notes.append("门窗洞口按原状；施工前复核原始尺寸、管井、烟道和梁的位置。")
        return {"views": [{"title": "原始平面及拆改图", "scale": s, "entities": E, "dims": self._dims()}], "legend": legend, "notes": notes}

    # ---------------------------------------------------------------- 平面布置图
    def sheet_layout(self):
        s = self.scale
        E = self._walls_e("after") + self._openings_e()
        for r in self.rooms:
            if r["type"] in PUBLIC:
                E.append({"type": "zone", "points": [list(p) for p in r["pts"]], "material": "public"})
            elif r["type"] in WET:
                E.append({"type": "zone", "points": [list(p) for p in r["pts"]], "material": "wet"})
            elif r["type"] in ("bed", "study", "storage"):
                E.append({"type": "zone", "points": [list(p) for p in r["pts"]], "material": "wood"})
        for f in self.furn:
            E += furn_entities(f)
        ix, boxes = self._index_e()
        E += ix
        E += self._room_texts(self._furn_boxes(), area=True, hard=boxes)
        E += self._north()
        legend = [{"sym": "entities", "entities": [_C((0, 0), 2.6, "索引", 0.35), _T((0, 0), "A", 2.2, layer="索引"),
                                                   _P([(0, 4.6), (1.9, 1.9), (-1.9, 1.9)], True, "索引", 0.25, fill=0.9)],
                   "text": "立面索引（字母 = 立面编号）"}]
        notes = self._common_notes() + [
            "家具、洁具按常规尺寸自动布置（示意）：双人床 1800×2000 / 1500×2000，衣柜深 600，橱柜深 600，沙发深 900。",
            "立面索引所指墙面见立面图（" + "、".join(f"{e['letter']} {e['title']}" for e in self.elevs) + "）。",
            "定制柜体以现场复尺为准，深化图由厂家出具。"]
        return {"views": [{"title": "平面布置图", "scale": s, "entities": E, "dims": self._dims()}], "legend": legend, "notes": notes}

    # ---------------------------------------------------------------- 地面铺装图
    def _thresholds(self):
        E = []
        for op in self.ops:
            if op["kind"] != "door" or op.get("entrance") and False:
                continue
            s = op["seg"]
            h = s["t"] / 2
            b = (op["lo"], s["c"] - h, op["hi"], s["c"] + h) if s["o"] == "h" else (s["c"] - h, op["lo"], s["c"] + h, op["hi"])
            E.append(_H("stone", b, layer="填充", material="门槛石"))
            E.append(_R(b, "构造", 0.25, tag="threshold"))
        return E

    def groups(self):
        """rooms joined by open edges in the finished state (an open-plan 客餐厅 + 过道 + 玄关 is one group)."""
        par = {r["id"]: r["id"] for r in self.rooms}

        def f(x):
            while par[x] != x:
                par[x] = par[par[x]]; x = par[x]
            return x
        solid = self.walls("after")
        for s_ in self.segs:
            if len(s_["rooms"]) == 2 and (s_["open"] or (s_["status"] == "demolish" and not any(
                    w["o"] == s_["o"] and abs(w["c"] - s_["c"]) < 1 and w["u"] < s_["v"] and s_["u"] < w["v"] for w in solid))):
                par[f(s_["rooms"][0])] = f(s_["rooms"][1])
        out = {}
        for r in self.rooms:
            out.setdefault(f(r["id"]), []).append(r)
        return list(out.values())

    def sheet_floor(self):
        s = self.scale
        E = self._walls_e("after") + self._openings_e(doors=False) + self._thresholds()
        holes = [list(b) for b in self.wall_rect_all]
        mats = {}
        labels, levels = [], []
        for grp in self.groups():
            grp = [r for r in grp if r["type"] != "shaft"]
            if not grp:
                continue
            sub = {}
            for r in grp:
                fl = r["floor"]
                sub.setdefault((fl["key"], fl["name"], tuple(fl.get("size") or [])), []).append(r)
            lv_done = set()
            for (key, nm, sz), rs in sub.items():
                main = max(rs, key=lambda r: r["area"])
                n0 = main["net"]
                cx, cy = (n0[0] + n0[2]) / 2, (n0[1] + n0[3]) / 2
                for r in rs:
                    n = r["net"]
                    pts = [[n[0], n[1]], [n[2], n[1]], [n[2], n[3]], [n[0], n[3]]] if not r.get("from_plan") else [list(p) for p in r["pts"]]
                    fl = r["floor"]
                    if key == "wood":
                        E.append(_H("parquet", points=pts, size=list(sz) or [1210, 165], holes=holes if r.get("from_plan") else None,
                                    layer="铺装", tag="floor_wood", material=nm, origin=[n0[0], n0[1]],
                                    dir="x" if (n0[2] - n0[0]) >= (n0[3] - n0[1]) else "y"))
                    elif key in ("tile", "stone"):
                        t = list(sz) or [600, 600]
                        E.append(_H("tile", points=pts, size=t, origin=[cx - t[0] / 2, cy - t[1] / 2], holes=holes if r.get("from_plan") else None,
                                    layer="铺装", tag="floor_tile", material=nm))
                    else:
                        E.append(_H("solid", points=pts, shade=0.12, layer="铺装", material=nm))
                    E.append({"type": "zone", "points": pts, "material": "wet" if r["type"] in ("bath", "balcony") else key})
                    if r["type"] in ("bath", "kitchen", "balcony"):
                        ins = 60
                        E.append(_R((n[0] + ins, n[1] + ins, n[2] - ins, n[3] - ins), "排水", 0.35, ls="dashed", tag="waterproof"))
                    mats.setdefault((key, nm, sz), []).append(r["name"])
                    lvl = r["level"]
                    if lvl not in lv_done:
                        lv_done.add(lvl)
                        levels.append((r, lvl))
                if key in ("tile", "stone"):
                    E.append(_C((cx, cy), 0.9 * s, "标注", 0.25, tag="start_point"))
                    E.append(_L((cx - 1.8 * s, cy), (cx + 1.8 * s, cy), "标注", 0.18))
                    E.append(_L((cx, cy - 1.8 * s), (cx, cy + 1.8 * s), "标注", 0.18))
                spec = f"{nm}（{sz[0]}×{sz[1]}）" if (sz and key != "wood") else (f"{nm}（顺长向铺）" if key == "wood" else nm)
                labels.append((main, spec))
        slope_done = set()
        for p in self.points:
            if p["kind"] == "drain_floor":
                E += sym_entities(p, s)
                if p["room"] in slope_done:
                    continue
                slope_done.add(p["room"])
                r = self.by_id[p["room"]]
                n = r["net"]
                right = p["at"][0] > (n[0] + n[2]) / 2
                fx = p["at"][0] - (0.4 if right else -0.4) * (n[2] - n[0])
                E.append({"type": "slope", "at": [fx, p["at"][1]], "dir": 0 if right else 180, "text": "i=1%", "len": 8})
        for r, lvl in levels:
            n = r["net"]
            v = lvl / 1000
            E.append({"type": "level", "at": [n[0] + 3.2 * s, n[1] + 2.0 * s], "value": "±0.000" if v == 0 else f"{v:.3f}"})
        for r, spec in labels:
            n = r["net"]
            E.append(_lab(((n[0] + n[2]) / 2, n[1] + 0.6 * (n[3] - n[1])), spec, 2.5, "up", tag="floor_label"))
        E += self._north()
        legend = []
        for (key, nm, sz), rs in mats.items():
            sym = "parquet" if key == "wood" else ("tile" if key in ("tile", "stone") else "box")
            legend.append({"sym": sym, "text": f"{nm}" + (f" {sz[0]}×{sz[1]}" if sz and key != "wood" else "") + f"（{'、'.join(rs[:3])}{'等' if len(rs) > 3 else ''}）"})
        legend += [{"sym": "stone", "text": "门槛石（20厚 大理石）"},
                   {"sym": "entities", "entities": [_L((-5, 0), (5, 0), "排水", 0.35, ls="dashed")], "text": "防水范围（厨卫阳台满做）"},
                   {"sym": "entities", "entities": sym_entities({"kind": "drain_floor", "at": (0, 0), "n": (0, 1)}, 1.0), "text": "地漏"},
                   {"sym": "entities", "entities": [_C((0, 0), 0.9, "标注", 0.25), _L((-1.8, 0), (1.8, 0), "标注", 0.18),
                                                    _L((0, -1.8), (0, 1.8), "标注", 0.18)], "text": "起铺点（居中排砖）"}]
        notes = self._common_notes() + [
            "地砖：自起铺点向四周排砖，开敞相连的空间（客餐厅、过道、玄关）同一排砖网格；非整砖≥1/2 砖并置于家具遮挡处；缝宽 1.5。",
            "木地板：顺房间长向铺设，下设 3 厚防潮垫；与地砖交接处设门槛石或不锈钢收口条。",
            "卫生间完成面 −0.015、阳台 −0.020（低于相邻房间），地面找坡 1% 坡向地漏；门口设门槛石挡水。",
            "厨房、卫生间、阳台地面满做 1.5 厚 JS 防水，墙面上翻 300（淋浴区 1800），闭水试验 48 小时。"]
        return {"views": [{"title": "地面铺装图", "scale": s, "entities": E, "dims": self._dims()}], "legend": legend, "notes": notes}

    # ---------------------------------------------------------------- 天花布置图
    def sheet_ceiling(self):
        s = self.scale
        E = self._walls_e("after") + self._openings_e(doors=False)
        for r in self.rooms:
            if r["type"] == "shaft":
                continue
            c = r["ceiling"]
            n = r["net"]
            H = r.get("H") or self.H
            typ = c["type"]
            cx, cy = (n[0] + n[2]) / 2, (n[1] + n[3]) / 2
            if typ == "drop":
                b = c.get("band", 450)
                inner = (n[0] + b, n[1] + b, n[2] - b, n[3] - b)
                E.append(_R(inner, "构造", 0.35, tag="ceiling_drop"))
                E.append({"type": "zone", "box": list(n), "material": "ceiling_drop"})
                if c.get("strip"):
                    E.append(_R((inner[0] - 60, inner[1] - 60, inner[2] + 60, inner[3] + 60), "标注", 0.35, ls="dashed", tag="strip"))
                lvl_band, lvl_in = (H - c.get("drop", 200)) / 1000, (H - 0) / 1000
                E.append({"type": "level", "at": [n[0] + b * 0.5 + 2.6 * s, n[1] + b * 0.25], "value": f"{lvl_band:.3f}"})
                E.append({"type": "level", "at": [inner[0] + 0.12 * (inner[2] - inner[0]) + 2.6 * s, inner[1] + 0.12 * (inner[3] - inner[1])],
                          "value": f"{lvl_in:.3f}", "note": "原顶"})
                E.append(_lab((cx, inner[1] + 0.62 * (inner[3] - inner[1])), "跌级吊顶" + ("（暗藏灯带）" if c.get("strip") else "（石膏板）"), 2.5, "up",
                              tag="ceiling_label"))
            elif typ == "cornice":
                for k in (60, 140):
                    E.append(_R((n[0] + k, n[1] + k, n[2] - k, n[3] - k), "构造", 0.18 if k == 60 else 0.13, tag="cornice" if k == 60 else None))
                E.append({"type": "level", "at": [n[0] + 0.12 * (n[2] - n[0]) + 2.6 * s, n[1] + 0.16 * (n[3] - n[1])], "value": f"{H / 1000:.3f}"})
                E.append(_lab((cx, n[1] + 0.62 * (n[3] - n[1])), "石膏线平顶", 2.5, "up",
                              tag="ceiling_label"))
            elif typ == "alu":
                lv = (c.get("level") or 2400)
                E.append(_H("tile", box=n, size=[300, 300], origin=[n[0], n[1]], layer="铺装", material="铝扣板"))
                E.append({"type": "zone", "box": list(n), "material": "alu"})
                E.append({"type": "level", "at": [n[0] + 0.1 * (n[2] - n[0]) + 2.6 * s, n[1] + 0.12 * (n[3] - n[1])], "value": f"{lv / 1000:.3f}"})
                E.append(_lab((cx, n[1] + 0.6 * (n[3] - n[1])), "铝扣板（300×300）", 2.5, "up", tag="ceiling_label"))
            else:
                lx = n[2] - 0.3 * (n[2] - n[0]) if r["type"] == "balcony" else n[0] + 0.12 * (n[2] - n[0]) + 2.6 * s
                E.append({"type": "level", "at": [lx, n[1] + 0.5 * (n[3] - n[1]) if r["type"] == "balcony" else n[1] + 0.16 * (n[3] - n[1])],
                          "value": f"{H / 1000:.3f}"})
                E.append(_lab((cx, n[1] + 0.6 * (n[3] - n[1])), "原顶刷白", 2.5, "up", tag="ceiling_label"))
        for l in self.lights:
            E += light_entities(l, s)
        E += self._north()
        kinds = []
        for l in self.lights:
            if l["kind"] not in kinds:
                kinds.append(l["kind"])
        legend = [{"sym": "entities", "entities": _legend_sym(k), "text": LIGHT[k]} for k in kinds]
        if any(r["ceiling"].get("strip") for r in self.rooms):
            legend.append({"sym": "entities", "entities": _legend_sym("strip"), "text": LIGHT["strip"]})
        legend.append({"sym": "level", "text": "吊顶完成面标高（m）"})
        notes = [f"标高为吊顶完成面距室内地面（±0.000）高度，单位 m；层高 {self.H:g}。",
                 "跌级吊顶：9.5 厚纸面石膏板，轻钢龙骨 C50 主龙骨@900、副龙骨@400，Φ8 吊杆@1200；接缝贴绷带，满刮腻子刷乳胶漆。",
                 "厨卫：300×300 铝扣板集成吊顶，完成面 2.400，预留浴霸、排风、平板灯位置。",
                 "灯具位置以本图为准，筒灯开孔 Φ75；灯带槽宽 150，深 100。"]
        return {"views": [{"title": "天花布置图", "scale": s, "entities": E, "dims": self._dims()}], "legend": legend, "notes": notes}

    # ---------------------------------------------------------------- 水电点位图
    def sheet_elec(self):
        s = self.scale
        E = self._walls_e("after") + self._openings_e()
        for f in self.furn:
            E += furn_entities(f, layer="现状", lw=0.13, tag="furniture_ref")
        for p in self.points:
            E += sym_entities(p, s * 1.45)
        E += self._north()
        kinds = []
        for p in self.points:
            if p["kind"] not in kinds:
                kinds.append(p["kind"])
        order = list(SYM)
        legend = [{"sym": "entities", "entities": _legend_sym(k), "text": f"{SYM[k][0].split('（')[0]} {SYM[k][1].split('，')[0].split(' /')[0].split('（')[0].replace('按洁具：', '')}"}
                  for k in sorted(kinds, key=order.index)]
        cnt = {}
        for p in self.points:
            cnt[p["kind"]] = cnt.get(p["kind"], 0) + 1
        notes = ["点位高度为面板底边（中心）距地面完成面高度：" + "；".join(f"{SYM[k][0]} {SYM[k][1]}" for k in sorted(kinds, key=order.index)
                                                     if k in ("socket", "socket_counter", "socket_ac", "socket_wp", "switch")) + "。",
                 "强电：照明回路 BV2.5，普通插座回路 BV4，空调、厨房、卫生间插座各设独立回路 BV4（30mA 漏电保护）；线管 PVC Φ20。",
                 "弱电：网络 CAT6，电视 SYV-75-5，与强电间距≥300，交叉处加屏蔽。",
                 "给水：PPR 管，冷水 S5、热水 S3.2，左热右冷，打压 0.8MPa 保压 30 分钟；排水 PVC，坐便 DN110，其余 DN50。",
                 "点位按住宅常规配置自动布置，施工前现场交底确认。"]
        return {"views": [{"title": "水电点位图", "scale": s, "entities": E, "dims": self._dims()}], "legend": legend, "notes": notes}

    # ---------------------------------------------------------------- 立面图
    def _proj(self, r, side, lo, hi):
        n = r["net"]
        return {"S": (n[2] - hi, n[2] - lo), "N": (lo - n[0], hi - n[0]), "W": (lo - n[1], hi - n[1]), "E": (n[3] - hi, n[3] - lo)}[side]

    def _ceil_at_wall(self, r):
        c = r["ceiling"]
        H = r.get("H") or self.H
        if c["type"] == "drop":
            return H - c.get("drop", 200)
        if c["type"] == "alu":
            return c.get("level") or 2400
        return H

    def _feature(self, r, e):
        """the feature finish of an elevation (TV wall / bed head), from the text or the TV-wall default."""
        g = r.get("feature")
        if g and (e.get("feature") and g["wall"] in ("电视", "背景") or (not e.get("feature") and g["wall"] in ("床头", "沙发")
                                                                    and (("床头" in e["title"]) == (g["wall"] == "床头")))):
            return {"name": g["name"], "given": True}
        if e.get("feature"):
            return {"name": "岩板", "given": False}
        return None

    def _elev_side(self, r, side, ox, e, first, last):
        E, dims_x, labels = [], [], []
        n = r["net"]
        H = r.get("H") or self.H
        L = self._len(r, side)
        ceil = self._ceil_at_wall(r)
        si = self.side_info(r, side)
        X = lambda u: ox + u   # noqa: E731
        wall_tile = r["wall"]["key"] == "tile"
        holes, tall = [], []
        # openings
        for a, b, op in si["doors"] + si["windows"]:
            u0, u1 = self._proj(r, side, a, b)
            if op["kind"] == "door":
                h = op.get("h", 2100)
                if op.get("type") == "sliding":
                    E.append(_R((X(u0), 0, X(u1), h), lw=0.35, tag="opening"))
                    m = (u0 + u1) / 2
                    E.append(_L((X(m), 0), (X(m), h), lw=0.18))
                    for uu in (u0 + 60, m + 60):
                        E.append(_R((X(uu), 60, X(uu + (u1 - u0) / 2 - 120), h - 60), lw=0.13))
                else:
                    E.append(_R((X(u0), 0, X(u1), h), lw=0.35, tag="opening"))
                    E.append(_R((X(u0 + 50), 0, X(u1 - 50), h - 50), lw=0.13))
                    hinge_left = True
                    E.append(_L((X(u1 - 50), 0), (X(u0 + 50), h / 2), lw=0.09, ls="dashed"))
                    E.append(_L((X(u0 + 50), h / 2), (X(u1 - 50), h - 50), lw=0.09, ls="dashed"))
                holes.append([X(u0), 0, X(u1), h])
                tall.append((u0, u1))
                dims_x += [u0, u1]
            else:
                s0, h = op.get("sill", 900), op.get("h", 1500)
                E.append(_R((X(u0), s0, X(u1), s0 + h), lw=0.35, tag="opening"))
                E.append(_R((X(u0 + 50), s0 + 50, X(u1 - 50), s0 + h - 50), lw=0.13))
                m = (u0 + u1) / 2
                E.append(_L((X(m), s0 + 50), (X(m), s0 + h - 50), lw=0.13))
                holes.append([X(u0), s0, X(u1), s0 + h])
                dims_x += [u0, u1]
        for a, b in si["open"]:
            u0, u1 = self._proj(r, side, a, b)
            E.append(_L((X(u0), 0), (X(u0), ceil), "构造", 0.25, ls="dashed"))
            E.append(_L((X(u1), 0), (X(u1), ceil), "构造", 0.25, ls="dashed"))
            holes.append([X(u0), 0, X(u1), ceil])
            tall.append((u0, u1))
        # furniture against this wall
        for f in [f for f in self.furn if f["room"] == r["id"] and f["side"] == side]:
            b = f["box"]
            a0, a1 = (b[0], b[2]) if side in ("S", "N") else (b[1], b[3])
            u0, u1 = self._proj(r, side, a0, a1)
            c = (u0 + u1) / 2
            t = f["type"]
            Rr = lambda x0, z0, x1, z1, w=0.25, **kw: E.append(_R((X(x0), z0, X(x1), z1), "构造", w, **kw))   # noqa: E731
            Ll = lambda x0, z0, x1, z1, w=0.13: E.append(_L((X(x0), z0), (X(x1), z1), "构造", w))   # noqa: E731
            if t == "bed":
                Rr(u0, 0, u1, 1100, tag="elev_furn"); Rr(u0 - 30, 250, u1 + 30, 550, 0.18)
                labels.append(((X(u1 - 120), 900), f"床头板（H1100）"))
                holes.append([X(u0), 0, X(u1), 1100])
            elif t == "nightstand":
                Rr(u0, 0, u1, 550); Ll(u0, 300, u1, 300)
                holes.append([X(u0), 0, X(u1), 550])
            elif t == "sofa":
                Rr(u0, 0, u1, 820, tag="elev_furn"); Ll(u0 + 200, 420, u1 - 200, 420); Rr(u0, 0, u0 + 200, 620, 0.18); Rr(u1 - 200, 0, u1, 620, 0.18)
                labels.append(((X(u0 + 300), 700), "三人沙发（H820）"))
                holes.append([X(u0), 0, X(u1), 820])
            elif t == "tv_cabinet":
                Rr(u0, 150, u1, 550, tag="elev_furn")
                k = max(2, int(round((u1 - u0) / 600)))
                for i in range(1, k):
                    Ll(u0 + (u1 - u0) * i / k, 150, u0 + (u1 - u0) * i / k, 550)
                w = min(1450, u1 - u0 - 200)
                Rr(c - w / 2, 1000, c + w / 2, 1000 + 0.57 * w, 0.35, tag="tv")
                Rr(c - w / 2 + 30, 1030, c + w / 2 - 30, 1000 + 0.57 * w - 30, 0.13)
                labels.append(((X(u1 - 100), 350), "悬空电视柜（H400，离地150）"))
                holes.append([X(u0), 150, X(u1), 550])
            elif t in ("wardrobe", "bookshelf", "shelf"):
                top = 2400 if t == "wardrobe" else 2000
                Rr(u0, 0, u1, top, tag="elev_furn")
                k = max(2, int(round((u1 - u0) / 500)))
                for i in range(1, k):
                    Ll(u0 + (u1 - u0) * i / k, 0, u0 + (u1 - u0) * i / k, top)
                labels.append(((X(c), top * 0.7), "定制衣柜（H2400）" if t == "wardrobe" else "定制书柜"))
                holes.append([X(u0), 0, X(u1), top])
                tall.append((u0, u1))
            elif t == "counter":
                Rr(u0, 100, u1, 800, tag="elev_furn"); Rr(u0, 800, u1, 840, 0.35)
                k = max(1, int(round((u1 - u0) / 600)))
                for i in range(1, k):
                    Ll(u0 + (u1 - u0) * i / k, 100, u0 + (u1 - u0) * i / k, 800)
                spans = _minus((u0, u1), [self._proj(r, side, a, b)[0:2] for a, b, _ in si["windows"]])
                for s0, s1 in spans:
                    if s1 - s0 >= 400:
                        Rr(s0, 1550, s1, min(2300, ceil - 50), 0.25, tag="wall_cabinet")
                        holes.append([X(s0), 1550, X(s1), min(2300, ceil - 50)])
                labels.append(((X(u0 + 200), 450), "地柜（H840，石英石台面）"))
                holes.append([X(u0), 100, X(u1), 840])
            elif t == "stove":
                E.append(_P([(X(c - 450), 1550), (X(c + 450), 1550), (X(c + 160), 1900), (X(c - 160), 1900)], True, "构造", 0.25))
                Rr(c - 150, 1900, c + 150, ceil, 0.18)
                labels.append(((X(c + 300), 1700), "油烟机"))
            elif t == "sink":
                Ll(c, 840, c, 1050, 0.25); Ll(c, 1050, c + 120, 1050, 0.25)
            elif t == "fridge":
                Rr(u0, 0, u1, 1850, tag="elev_furn"); Ll(u0, 1150, u1, 1150)
                labels.append(((X(c), 1500), "冰箱位（700×700×1850）"))
                holes.append([X(u0), 0, X(u1), 1850])
                tall.append((u0, u1))
            elif t == "toilet":
                Rr(c - 190, 400, c + 190, 780, tag="elev_furn"); Rr(c - 170, 0, c + 170, 400, 0.18)
                labels.append(((X(c + 150), 600), "坐便器（坑距400）"))
                holes.append([X(c - 190), 0, X(c + 190), 780])
            elif t == "basin":
                Rr(u0, 150, u1, 800, tag="elev_furn"); Rr(u0, 800, u1, 830, 0.35)
                Rr(u0 + 40, 1150, u1 - 40, 1900, 0.25, tag="mirror")
                labels.append(((X(c), 1500), "镜柜（H750）"))
                labels.append(((X(c), 450), "浴室柜（H800）"))
                holes.append([X(u0), 150, X(u1), 830]); holes.append([X(u0 + 40), 1150, X(u1 - 40), 1900])
            elif t == "shower":
                Rr(u0, 0, u1, 2000, 0.18, ls="dashed", tag="elev_furn")
                Ll(c, 900, c, 2050, 0.25)
                E.append(_C((X(c), 2080), 60, "构造", 0.25))
                labels.append(((X(c), 1300), "淋浴区（钢化玻璃隔断 H2000）"))
            elif t == "shoe_cabinet":
                Rr(u0, 0, u1, 1050, tag="elev_furn")
                k = max(2, int(round((u1 - u0) / 450)))
                for i in range(1, k):
                    Ll(u0 + (u1 - u0) * i / k, 0, u0 + (u1 - u0) * i / k, 1050)
                holes.append([X(u0), 0, X(u1), 1050])
            elif t == "washer":
                Rr(u0, 0, u1, 850, tag="elev_furn"); E.append(_C((X(c), 450), 0.3 * (u1 - u0), "构造", 0.18))
                holes.append([X(u0), 0, X(u1), 850])
            elif t == "mop_sink":
                Rr(u0, 0, u1, 600, tag="elev_furn")
                holes.append([X(u0), 0, X(u1), 600])
            elif t == "desk":
                Rr(u0, 720, u1, 760, 0.25, tag="elev_furn"); Ll(u0 + 40, 0, u0 + 40, 720); Ll(u1 - 40, 0, u1 - 40, 720)
            elif t == "dining_table" or t == "coffee_table":
                pass
            dims_x += [u0, u1] if t in ("bed", "tv_cabinet", "wardrobe", "counter", "basin", "sofa") else []
        # feature finish
        ft = self._feature(r, e) if first and len(e["sides"]) == 1 else None
        if ft:
            if e.get("feature"):
                tvs = [f for f in self.furn if f["room"] == r["id"] and f["side"] == side and f["type"] == "tv_cabinet"]
                if tvs:
                    b = tvs[0]["box"]
                    a0, a1 = (b[0], b[2]) if side in ("S", "N") else (b[1], b[3])
                    p0, p1 = self._proj(r, side, a0, a1)
                    cc = (p0 + p1) / 2
                else:
                    cc = L / 2
                fw = min(L - 400, max(2400, (p1 - p0) + 800 if tvs else 2400))
            else:
                bb = [f for f in self.furn if f["room"] == r["id"] and f["side"] == side and f["type"] in ("bed", "nightstand", "sofa")]
                us = [self._proj(r, side, *((f["box"][0], f["box"][2]) if side in ("S", "N") else (f["box"][1], f["box"][3]))) for f in bb]
                p0 = min(u[0] for u in us) if us else 400
                p1 = max(u[1] for u in us) if us else L - 400
                cc, fw = (p0 + p1) / 2, min(L - 200, p1 - p0 + 200)
            f0, f1 = max(0, cc - fw / 2), min(L, cc + fw / 2)
            nm = ft["name"]
            pat = {"岩板": ("tile", [600, 1200]), "大理石": ("tile", [800, 1600]), "瓷砖": ("tile", [600, 1200]), "石材": ("tile", [800, 1600]),
                   "木饰面": ("parquet", [2400, 300]), "护墙板": ("parquet", [2400, 300]), "硬包": ("tile", [600, 800]),
                   "软包": ("tile", [500, 500])}.get(nm, ("ansi", None))
            fbox = [X(f0), 80, X(f1), ceil]
            E.append(_R(fbox, "构造", 0.35, tag="feature"))
            E.append(_H(pat[0], box=fbox, size=pat[1], origin=[X(cc - (pat[1] or [600, 0])[0] / 2), 80], holes=[h for h in holes], layer="铺装",
                        material=nm, dir="y"))
            E.append({"type": "zone", "box": fbox, "material": "feature"})
            spec = {"岩板": "600×1200，留缝2", "大理石": "800×1600 干挂", "硬包": "600×800 分格", "软包": "500×500 分格",
                    "木饰面": "成品木饰面 V 缝"}.get(nm, "")
            labels.append(((X(f0 + 250), ceil - 450), f"{nm}背景墙（{spec}{'' if ft['given'] else '，待确认'}）" if spec else f"{nm}背景墙"))
            dims_x += [f0, f1]
        elif wall_tile:
            sz = r["wall"].get("size") or [300, 600]
            E.append(_H("tile", box=[X(0), 0, X(L), ceil], size=[sz[0], sz[1]], origin=[X(0), 0], holes=holes, layer="铺装", material=r["wall"]["name"],
                        tag="wall_tile"))
            E.append({"type": "zone", "box": [X(0), 0, X(L), ceil], "material": "wet"})
        # skirting (not on tiled walls, not under doors / tall cabinets)
        if not wall_tile:
            spans = _minus((0, L), tall + [(h[0] - ox, h[2] - ox) for h in holes if h[1] < 80])
            for a, b in spans:
                if b - a > 100:
                    E.append(_R((X(a), 0, X(b), 80), "构造", 0.18, tag="skirting"))
        # wall face outline and the ceiling line
        E.append(_L((X(0), ceil), (X(L), ceil), "构造", 0.35, tag="ceiling_line"))
        if r["ceiling"]["type"] == "drop" and r["ceiling"].get("strip"):
            E.append(_L((X(0), ceil + 60), (X(L), ceil + 60), "标注", 0.25, ls="dashed"))
        if not first:
            E.append({"type": "centerline", "a": [X(0), -150], "b": [X(0), H + 150]})
        lab_wall = f"{r['wall']['name']}（{(r['wall'].get('size') or [300, 600])[0]}×{(r['wall'].get('size') or [300, 600])[1]}）" if wall_tile else r["wall"]["name"]
        wx = next((u for u in (L * 0.12, L * 0.5, L * 0.85) if not any(h[0] - ox - 150 < u < h[2] - ox + 150 for h in holes)), L * 0.12)
        if first:
            labels.append(((X(wx), ceil * 0.82), lab_wall))
        return E, sorted({round(v) for v in dims_x if 0 < v < L}), labels, L, ceil

    def _elev_view(self, e):
        r = self.by_id[e["room"]]
        H = r.get("H") or self.H
        E, labels = [], []
        ox = 0
        xs_all = [0]
        sides = e["sides"]
        widths = []
        ceil = H
        for i, side in enumerate(sides):
            ent, dx, lb, L, ceil = self._elev_side(r, side, ox, e, i == 0, i == len(sides) - 1)
            E += ent
            labels += lb
            xs_all += [ox + v for v in dx] + [ox + L]
            widths.append((ox, L, side))
            ox += L
        W = ox
        tl = self._edge_t(r, sides[0]) and self._edge_t(r, self._adj(sides[0])[0]) or 120
        tl = max(120.0, min(240.0, float(tl)))
        # cut side walls, floor and roof slabs
        for x0, x1 in ((-tl, 0), (W, W + tl)):
            E.append(_H("solid", box=[x0, -120, x1, H + 120], shade=0.55, layer="填充", material="原墙体"))
            E.append(_R((x0, -120, x1, H + 120), "构造", 0.5))
        E.append(_H("concrete", box=[-tl, -120, W + tl, 0], layer="填充", material="钢筋混凝土楼板"))
        E.append(_H("concrete", box=[-tl, H, W + tl, H + 120], layer="填充", material="钢筋混凝土楼板"))
        E.append(_L((-tl, 0), (W + tl, 0), "构造", 0.5, tag="floor_line"))
        E.append(_L((-tl, H), (W + tl, H), "构造", 0.5))
        E.append(_L((-tl, -120), (W + tl, -120), "构造", 0.25))
        E.append(_L((-tl, H + 120), (W + tl, H + 120), "构造", 0.25))
        if len(sides) > 1:
            for ox_, L_, sd in widths:
                E.append(_T((ox_ + L_ / 2, H + 420), TYPE_CN.get(r['type'], '') + {'S': '南', 'N': '北', 'W': '西', 'E': '东'}[sd] + '墙', 2.5))
        for (p, t) in labels[:6]:
            E.append(_lab(p, t, 2.5, "free", tag="elev_label"))
        if not r["wall"]["key"] == "tile":
            E.append(_lab((W * 0.3, 40), "踢脚线（80高，同地面色）", 2.5, "down", tag="elev_label"))
        cl = {"drop": "纸面石膏板吊顶（白色乳胶漆）", "alu": "铝扣板吊顶", "cornice": "石膏线（白色乳胶漆）", "flat": "原顶（白色乳胶漆）"}[r["ceiling"]["type"]]
        E.append(_lab((W * 0.62, ceil + (H - ceil) / 2 if H - ceil > 50 else ceil - 40), cl, 2.5, "up", tag="elev_label"))
        E += [{"type": "level", "at": [W + tl + 300, 0], "value": "±0.000", "kind": "elev"},
              {"type": "level", "at": [W + tl + 300, ceil], "value": f"{ceil / 1000:.3f}", "kind": "elev"}]
        if H - ceil > 60:
            E.append({"type": "level", "at": [W + tl + 300, H], "value": f"{H / 1000:.3f}", "kind": "elev"})
        xs = sorted({round(v) for v in xs_all})
        xs = [v for i, v in enumerate(xs) if i == 0 or v - xs[i - 1] >= 60]
        zs = sorted({0, round(ceil), round(H)} | ({80} if r["wall"]["key"] != "tile" else set()))
        zs = [v for i, v in enumerate(zs) if i == 0 or v - zs[i - 1] >= 60]
        dims = [{"chain": xs, "axis": "x", "base": -120, "offset": -8},
                {"a": [0, -120], "b": [W, -120], "offset": -16, "value": round(W)},
                {"chain": zs, "axis": "y", "base": W + tl, "offset": 16}]
        return {"title": f"{e['letter']} {e['title']}", "scale": 50, "entities": E, "dims": dims, "tag": "elev_view"}

    def _elev_sheet(self, which):
        es = [e for e in self.elevs if (not e.get("unfold")) == (which == 1)]
        if which == 1 and not [e for e in self.elevs if e.get("unfold")] and len(es) > 3:
            es = es[:3]
        views = [self._elev_view(e) for e in es]
        notes = ["立面图为从房间内看向墙面；尺寸单位 mm，标高单位 m（±0.000 为该房间地面完成面）。",
                 "墙面：乳胶漆两遍（耐水腻子两遍找平）；厨卫墙砖通铺至吊顶，阳角做 45° 碰角或不锈钢阳角条。",
                 "踢脚线 80 高，与门套交接处断开收口；定制柜体与墙面留缝 3~5 打胶。"]
        if which == 1:
            ft = [e for e in es if e.get("feature")]
            if ft:
                r = self.by_id[ft[0]["room"]]
                g = self._feature(r, ft[0])
                notes.append(f"电视背景墙：{g['name']}" + ("（文字给定）" if g["given"] else "（默认，待确认）") + "，底部留 80 踢脚收口，插座、线盒位置见水电点位图。")
        return {"views": views, "notes": notes, "paper": "A3"}

    def sheet_elev(self):
        return self._elev_sheet(1)

    def sheet_elev2(self):
        return self._elev_sheet(2)

    # ---------------------------------------------------------------- 节点大样
    def sheet_detail(self):
        views = [self._d_ceiling(), self._d_threshold(), self._d_waterproof(), self._d_skirting()]
        return {"views": views, "notes": [
            "节点为通用做法（用户未指定），施工前确认；尺寸单位 mm。",
            "吊顶：跌级侧板与底板 90° 拼接，阴角加 L 形龙骨；灯槽内侧刷白，灯带距侧板≥50。",
            "门槛石：宽同墙厚，高出卫生间完成面 15，与走廊/卧室地面齐平；底部满浆，防水层在门槛石下连续。",
            "防水：JS 防水涂料 1.5 厚，墙面上翻 300、淋浴区 1800，阴角加附加层（宽 300）。",
            "踢脚：与地板之间留 8~10 伸缩缝，踢脚线压住缝隙，不得与地板钉接。"]}

    def _d_ceiling(self):
        drop = next((r["ceiling"].get("drop", 200) for r in self.rooms if r["ceiling"]["type"] == "drop"), 200)
        band = next((r["ceiling"].get("band", 450) for r in self.rooms if r["ceiling"]["type"] == "drop"), 450)
        E = []
        W = band + 550
        E.append(_H("concrete", box=[-200, 0, W, 120], material="原结构楼板"))
        E.append(_R((-200, 0, W, 120), "构造", 0.5))
        E.append(_H("solid", box=[-200, -drop - 300, 0, 0], shade=0.55, material="原墙体"))
        E.append(_R((-200, -drop - 300, 0, 0), "构造", 0.5))
        z0 = -drop
        E.append(_R((0, z0 - 10, band, z0), "构造", 0.5, tag="detail"))                         # bottom board
        E.append(_R((band - 10, z0 - 10, band, -90), "构造", 0.5))                              # side board
        E.append(_R((band - 160, -100, band + 60, -90), "构造", 0.35))                          # trough lip
        E.append(_R((band - 120, -90, band - 70, -65), "标注", 0.35))                           # LED strip
        for x in (120, band - 220):
            E.append(_L((x, 0), (x, -90), "构造", 0.25))                                       # hangers
        E.append(_R((60, -90, band - 160, -60), "构造", 0.25))                                  # main keel
        E.append(_R((0, z0, band - 10, z0 + 30), "构造", 0.18))                                 # secondary keel
        E.append(_L((band, -10), (W, -10), "构造", 0.25, ls="dashed"))
        E.append(_lab((band * 0.35, z0 - 5), "9.5厚纸面石膏板（白色乳胶漆）", 2.5, "down"))
        E.append(_lab((band - 95, -78), "LED灯带（暗藏）", 2.5, "right"))
        E.append(_lab((120, -45), "Φ8镀锌吊杆@1200", 2.5, "left"))
        E.append(_lab((band * 0.4, -75), "C50主龙骨@900", 2.5, "up"))
        E.append(_lab((W * 0.75, 60), "原结构楼板", 2.5, "up"))
        dims = [{"chain": [z0 - 10, 0], "axis": "y", "base": W, "offset": 10, "values": [drop]},
                {"chain": [0, band - 160, band], "axis": "x", "base": z0 - 10, "offset": -9}]
        return {"title": "① 跌级吊顶节点", "scale": 10, "entities": E, "dims": dims}

    def _d_threshold(self):
        E = []
        E.append(_H("concrete", box=[-300, -100, 300, 0], material="原结构楼板"))
        E.append(_R((-300, -100, 300, 0), "构造", 0.5))
        # left: bath (lower 15), right: corridor
        E.append(_H("mortar", box=[-300, 3, -60, 25], material="水泥砂浆"))
        E.append(_H("tile_section", box=[-300, 25, -60, 35], material="防滑地砖"))
        E.append(_R((-300, 25, -60, 35), "构造", 0.25))
        E.append(_H("mortar", box=[60, 0, 300, 40], material="水泥砂浆"))
        E.append(_H("tile_section", box=[60, 40, 300, 50], material="地砖"))
        E.append(_R((60, 40, 300, 50), "构造", 0.25))
        E.append(_H("mortar", box=[-60, 3, 60, 30], material="水泥砂浆"))
        E.append(_H("stone", box=[-60, 30, 60, 50], material="门槛石"))
        E.append(_R((-60, 30, 60, 50), "构造", 0.5, tag="detail"))
        E.append(_P([(-300, 2), (-60, 2), (60, 2), (60, -0.1)], False, "排水", 0.6, tag="waterproof"))
        E.append(_lab((0, 45), "门槛石（20厚大理石）", 2.5, "up"))
        E.append(_lab((-200, 30), "卫生间防滑砖", 2.5, "up"))
        E.append(_lab((200, 45), "走廊地砖", 2.5, "up"))
        E.append(_lab((-150, 2), "1.5厚JS防水层（门槛下连续）", 2.5, "down"))
        E += [{"type": "level", "at": [-280, 35], "value": "-0.015", "kind": "elev"}, {"type": "level", "at": [180, 50], "value": "±0.000", "kind": "elev"}]
        dims = [{"chain": [-60, 60], "axis": "x", "base": -100, "offset": -8},
                {"chain": [35, 50], "axis": "y", "base": -60, "offset": -14, "values": [15]}]
        return {"title": "② 门槛石节点", "scale": 5, "entities": E, "dims": dims}

    def _d_waterproof(self):
        E = []
        E.append(_H("solid", box=[-120, -120, 0, 1900], shade=0.55, material="原墙体"))
        E.append(_R((-120, -120, 0, 1900), "构造", 0.5))
        E.append(_H("concrete", box=[0, -120, 900, 0], material="原结构楼板"))
        E.append(_R((0, -120, 900, 0), "构造", 0.5))
        E.append(_P([(0, 1800), (0, 2), (900, 2)], False, "排水", 0.6, tag="waterproof"))
        E.append(_H("mortar", box=[3, 3, 900, 30], material="找坡砂浆"))
        E.append(_H("tile_section", box=[15, 30, 900, 40], material="防滑地砖"))
        E.append(_R((15, 30, 900, 40), "构造", 0.25))
        E.append(_H("mortar", box=[3, 40, 12, 1900], material="粘结层"))
        E.append(_H("tile_section", box=[12, 40, 22, 1900], material="墙砖"))
        E.append(_R((12, 40, 22, 1900), "构造", 0.25, tag="detail"))
        E.append({"type": "layers", "at": [600, 35], "items": GENERIC["floor_wet"], "h": 2.5, "title": "卫生间地面（通用做法）", "side": "right"})
        E.append(_lab((10, 1500), "墙面防水上翻：淋浴区1800，其余300", 2.5, "right"))
        E.append(_lab((20, 1000), "墙砖（300×600）", 2.5, "right"))
        dims = [{"chain": [0, 300, 1800], "axis": "y", "base": -120, "offset": -10}]
        return {"title": "③ 卫生间防水上翻节点", "scale": 20, "entities": E, "dims": dims}

    def _d_skirting(self):
        E = []
        E.append(_H("solid", box=[-120, -80, 0, 300], shade=0.55, material="原墙体"))
        E.append(_R((-120, -80, 0, 300), "构造", 0.5))
        E.append(_H("concrete", box=[0, -80, 400, 0], material="原结构楼板"))
        E.append(_R((0, -80, 400, 0), "构造", 0.5))
        E.append(_H("mortar", box=[0, 0, 400, 20], material="找平砂浆"))
        E.append(_R((10, 20, 400, 23), "构造", 0.18))
        E.append(_H("parquet", box=[10, 23, 400, 38], size=[1210, 15], layer="铺装", material="实木复合地板", dir="x"))
        E.append(_R((10, 23, 400, 38), "构造", 0.35))
        E.append(_R((0, 38, 12, 118), "构造", 0.5, tag="detail"))
        E.append(_H("solid", box=[0, 38, 12, 118], shade=0.35, material="踢脚线"))
        E.append(_lab((6, 100), "实木踢脚线（80高）", 2.5, "right"))
        E.append(_lab((250, 30), "实木复合地板（15厚）", 2.5, "up"))
        E.append(_lab((300, 21), "3厚防潮垫", 2.5, "down"))
        E.append(_lab((5, 30), "伸缩缝（8~10）", 2.5, "left"))
        dims = [{"chain": [38, 118], "axis": "y", "base": 12, "offset": 9}, {"chain": [0, 10], "axis": "x", "base": -80, "offset": -6}]
        return {"title": "④ 踢脚节点", "scale": 5, "entities": E, "dims": dims}


# ============================================================================================ quantities

def quantities(it: dict, G: InteriorGeom | None = None) -> list:
    G = G or InteriorGeom(it)
    rows = []

    def row(key, name, spec, unit, qty, calc):
        if qty:
            rows.append({"key": key, "name": name, "spec": spec, "unit": unit, "qty": _r2(qty), "calc": calc})
    by = {}
    for r in G.rooms:
        if r["type"] == "shaft":
            continue
        fl = r["floor"]
        k = (fl["key"], fl["name"], tuple(fl.get("size") or []))
        by.setdefault(k, []).append(r)
    for (key, nm, sz), rs in by.items():
        A = sum(r["area"] for r in rs)
        spec = (f"{sz[0]}×{sz[1]}，" if sz and key != "wood" else "") + ("锁扣安装，3厚防潮垫" if key == "wood" else "30厚干硬性水泥砂浆铺贴")
        row(f"floor_{key}" + (f":{nm}" + (f"{sz[0]}x{sz[1]}" if sz else "") if key != "wood" else f":{nm}"), f"地面 {nm}", spec, "㎡", A, "＋".join(f"{r['name']}{r['area']:g}" for r in rs))
    paint, tile, skirt, base = [], [], [], []
    for r in G.rooms:
        if r["type"] == "shaft":
            continue
        n = r["net"]
        per = 2 * ((n[2] - n[0]) + (n[3] - n[1])) / 1000
        open_len = sum((b - a) for s in SIDES for a, b in G.side_info(r, s)["open"]) / 1000
        ceil = G._ceil_at_wall(r) / 1000
        ops = 0.0
        door_w = 0.0
        for s in SIDES:
            si = G.side_info(r, s)
            for a, b, op in si["doors"]:
                ops += (b - a) / 1000 * op.get("h", 2100) / 1000
                door_w += (b - a) / 1000
            for a, b, op in si["windows"]:
                ops += (b - a) / 1000 * op.get("h", 1500) / 1000
        wall = max(0.0, (per - open_len) * ceil - ops)
        (tile if r["wall"]["key"] == "tile" else paint).append((r, wall, per - open_len, ceil))
        if r["wall"]["key"] != "tile" and r["type"] != "balcony":
            skirt.append((r, max(0.0, per - open_len - door_w)))
    pg = {}
    for x in paint:
        pg.setdefault(x[0]["wall"]["name"], []).append(x)
    for nm, xs in pg.items():
        row("wall_paint" if nm == "白色乳胶漆" else "wall_" + nm, f"墙面 {nm}", "耐水腻子两遍，面漆两遍", "㎡", sum(w for _, w, _, _ in xs),
            "净周长×净高−洞口（" + "、".join(r["name"] for r, _, _, _ in xs) + "）")
    if tile:
        row("wall_tile", "墙面 墙砖", "300×600，通铺至吊顶", "㎡", sum(w for _, w, _, _ in tile), "、".join(f"{r['name']}{w:.1f}" for r, w, _, _ in tile))
    drop = [r for r in G.rooms if r["ceiling"]["type"] == "drop"]
    if drop:
        row("ceil_drop", "吊顶 纸面石膏板跌级", "9.5厚石膏板，轻钢龙骨，含侧板", "㎡",
            sum((r["area"] - (r["net"][2] - r["net"][0] - 2 * r["ceiling"].get("band", 450)) * (r["net"][3] - r["net"][1] - 2 * r["ceiling"].get("band", 450)) / 1e6)
                + 2 * ((r["net"][2] - r["net"][0]) + (r["net"][3] - r["net"][1]) - 4 * r["ceiling"].get("band", 450)) / 1000 * r["ceiling"].get("drop", 200) / 1000
                for r in drop), "跌级带面积＋侧板展开")
        row("ceil_paint_in", "顶面 乳胶漆（跌级内原顶）", "腻子两遍、乳胶漆两遍", "㎡",
            sum((r["net"][2] - r["net"][0] - 2 * r["ceiling"].get("band", 450)) * (r["net"][3] - r["net"][1] - 2 * r["ceiling"].get("band", 450)) / 1e6 for r in drop),
            "跌级内框面积")
        strips = [r for r in drop if r["ceiling"].get("strip")]
        row("strip", "LED 灯带", "暗藏灯槽内", "m", sum(2 * ((r["net"][2] - r["net"][0]) + (r["net"][3] - r["net"][1]) - 4 * r["ceiling"].get("band", 450)) / 1000 for r in strips),
            "跌级内框周长")
    flat = [r for r in G.rooms if r["ceiling"]["type"] in ("flat", "cornice") and r["type"] != "shaft"]
    if flat:
        row("ceil_paint", "顶面 乳胶漆（平顶）", "腻子两遍、乳胶漆两遍", "㎡", sum(r["area"] for r in flat), "＋".join(f"{r['name']}{r['area']:g}" for r in flat))
    cor = [r for r in G.rooms if r["ceiling"]["type"] == "cornice"]
    if cor:
        row("cornice", "石膏线", "80宽", "m", sum(2 * ((r["net"][2] - r["net"][0]) + (r["net"][3] - r["net"][1])) / 1000 for r in cor), "净周长")
    alu = [r for r in G.rooms if r["ceiling"]["type"] == "alu"]
    if alu:
        row("ceil_alu", "吊顶 铝扣板", "300×300，含龙骨", "㎡", sum(r["area"] for r in alu), "＋".join(f"{r['name']}{r['area']:g}" for r in alu))
    if skirt:
        row("skirting", "踢脚线", "80高", "m", sum(v for _, v in skirt), "净周长−门洞−开敞边")
    wet = [r for r in G.rooms if r["type"] in ("bath", "kitchen", "balcony")]
    if wet:
        wp = 0.0
        for r in wet:
            n = r["net"]
            per = 2 * ((n[2] - n[0]) + (n[3] - n[1])) / 1000
            up = 0.3 * per
            if any(f["type"] == "shower" for f in G.furn if f["room"] == r["id"]):
                up += 1.5 * 1.8
            wp += r["area"] + up
        row("waterproof", "防水 JS 涂料", "1.5厚，墙面上翻300，淋浴区1800", "㎡", wp, "地面＋上翻")
    th = [op for op in G.ops if op["kind"] == "door"]
    row("threshold", "门槛石", "20厚大理石，宽同墙厚", "m", sum(op["w"] for op in th) / 1000, f"{len(th)}樘门宽合计")
    doors = {}
    for op in th:
        k = {"sliding": "推拉门", "swing": "平开门", "opening": "门洞"}.get(op.get("type", "swing"), "门")
        if op.get("entrance"):
            k = "入户门(保留)"
        doors.setdefault(k, []).append(op)
    row("doors", "门", "、".join(f"{k}{len(v)}" for k, v in doors.items()), "樘", len(th),
        "、".join(sorted({f"{int(o['w'])}×{int(o.get('h', 2100))}" for o in th})))
    wins = [op for op in G.ops if op["kind"] == "window"]
    row("window", "窗（原窗保留，复核）", "窗台板按窗宽", "樘", len(wins), f"{len(wins)}")
    for d in G.alter["demolish"]:
        row("demolish", f"拆除墙体（{G.by_id[d['a']]['name']}—{G.by_id[d['b']]['name']}）", "含垃圾清运", "㎡", d["len"] / 1000 * G.H / 1000,
            f"{d['len'] / 1000:g}×{G.H / 1000:g}")
    for d in G.alter["new"]:
        row("new_wall", f"新砌隔墙（{G.by_id[d['a']]['name']}—{G.by_id[d['b']]['name']}）", f"{d['t']:g}厚{d.get('material') or '轻质隔墙'}", "㎡",
            d["len"] / 1000 * G.H / 1000, f"{d['len'] / 1000:g}×{G.H / 1000:g}")
    cnt = {}
    for p in G.points:
        cnt[p["kind"]] = cnt.get(p["kind"], 0) + 1
    grp = [("socket_all", "插座", ("socket", "socket_counter", "socket_ac", "socket_wp")), ("switch", "开关", ("switch", "switch2")),
           ("weak", "弱电点位（电视/网络）", ("tv", "net")), ("water", "给水点位（冷/热）", ("cold", "hot")), ("drain", "地漏/排水点位", ("drain_floor", "waste")), ("box", "配电箱/弱电箱", ("box_strong", "box_weak"))]
    for key, nm, ks in grp:
        row("pt_" + key, nm, "、".join(f"{SYM[k][0].split('（')[0]}{cnt[k]}" for k in ks if cnt.get(k)), "个", sum(cnt.get(k, 0) for k in ks), "按点位图计数")
    row("lights", "灯具", "、".join(f"{LIGHT[k].split('（')[0].split(' ')[0]}{sum(1 for l in G.lights if l['kind'] == k)}" for k in dict.fromkeys(l["kind"] for l in G.lights)),
        "个", len([l for l in G.lights if l["kind"] != "rack"]), "按天花图计数")
    return rows


# ============================================================================================ requirements / sheets / spec

def requirements(it: dict, G: InteriorGeom | None = None) -> list:
    G = G or InteriorGeom(it)
    X0, Y0, X1, Y1 = G.ext
    req = [{"sheet": "plan", "dim": round(X1 - X0), "what": f"总开间 {round(X1 - X0)} 尺寸"},
           {"sheet": "plan", "dim": round(Y1 - Y0), "what": f"总进深 {round(Y1 - Y0)} 尺寸"},
           {"sheet": "plan", "tag": "door", "min": 1, "what": "门"}, {"sheet": "plan", "tag": "window", "min": 1, "what": "窗"}]
    if G.alter["demolish"]:
        req.append({"sheet": "plan", "tag": "wall_demolish", "min": 1, "what": "拆除墙体（虚线）"})
    if G.alter["new"] or any(s["status"] == "new" for s in G.segs):
        req.append({"sheet": "plan", "tag": "wall_new", "min": 1, "what": "新砌墙体（填充）"})
    nb = sum(1 for f in G.furn if f["type"] == "bed")
    req += [{"sheet": "layout", "tag": "room_label", "count": len([r for r in G.rooms]), "what": "房间名称及面积"},
            {"sheet": "layout", "tag": "furniture", "min": max(1, len(G.furn) - 2), "what": "家具洁具布置"},
            {"sheet": "layout", "tag": "elev_index", "count": len(G.elevs), "what": "立面索引"}]
    if nb:
        req.append({"sheet": "layout", "tag": "furniture", "min": nb, "what": f"{nb} 张床"})
    keys = {r["floor"]["key"] for r in G.rooms}
    if keys & {"tile", "stone"}:
        req.append({"sheet": "floor", "tag": "floor_tile", "min": 1, "what": "地砖排版"})
    if "wood" in keys:
        req.append({"sheet": "floor", "tag": "floor_wood", "min": 1, "what": "木地板铺装"})
    wet = [r for r in G.rooms if r["type"] in ("bath", "kitchen", "balcony")]
    if wet:
        req.append({"sheet": "floor", "tag": "waterproof", "count": len(wet), "what": "厨卫阳台防水范围"})
    req.append({"sheet": "floor", "tag": "threshold", "min": 1, "what": "门槛石"})
    req.append({"sheet": "ceiling", "tag": "light", "min": len([r for r in G.rooms if r["type"] != "shaft"]), "what": "灯具"})
    if any(r["ceiling"]["type"] == "drop" for r in G.rooms):
        req.append({"sheet": "ceiling", "tag": "ceiling_drop", "min": 1, "what": "跌级吊顶"})
    if any(r["ceiling"].get("strip") for r in G.rooms if r["ceiling"]["type"] == "drop"):
        req.append({"sheet": "ceiling", "tag": "strip", "min": 1, "what": "灯带"})
    req += [{"sheet": "elec", "tag": "socket", "min": 10, "what": "插座"}, {"sheet": "elec", "tag": "switch", "min": 3, "what": "开关"},
            {"sheet": "elec", "tag": "box_strong", "count": 1, "what": "强电箱"}, {"sheet": "elec", "tag": "water", "min": 4, "what": "给水点位"},
            {"sheet": "elec", "tag": "drain", "min": 1, "what": "地漏"}]
    single = [e for e in G.elevs if not e.get("unfold")]
    if single:
        req.append({"sheet": "elev", "tag": "ceiling_line", "min": len(single[:3]), "what": "立面吊顶线"})
        req.append({"sheet": "elev", "tag": "skirting", "min": 1, "what": "踢脚线"})
        req.append({"sheet": "elev", "tag": "floor_line", "min": 1, "what": "地面线"})
    if any(e.get("unfold") for e in G.elevs):
        req.append({"sheet": "elev2", "tag": "wall_tile", "min": 1, "what": "厨卫墙砖"})
    req.append({"sheet": "detail", "tag": "detail", "count": 4, "what": "4 个节点大样"})
    req.append({"sheet": "qty", "tag": "table", "min": 1, "what": "工程量表"})
    req.append({"sheet": "cover", "tag": "table", "min": 1, "what": "图纸目录表"})
    return req


def plan_sheets(brief: dict) -> list:
    it = brief.get("interior") or {}
    tpl = [("cover", "图纸目录及设计说明"), ("plan", "原始平面及拆改图"), ("layout", "平面布置图"), ("floor", "地面铺装图"),
           ("ceiling", "天花布置图"), ("elec", "水电点位图"), ("elev", "立面图（一）"), ("elev2", "立面图（二）"), ("detail", "节点大样图"),
           ("qty", "工程量表")]
    G = InteriorGeom(it)
    has_unfold = any(e.get("unfold") for e in G.elevs)
    has_single = any(not e.get("unfold") for e in G.elevs)
    out = []
    for k, t in tpl:
        if k == "elev2" and not (has_unfold and has_single):
            continue
        if k == "elev" and not (has_unfold and has_single):
            t = "立面图"
            if not has_single and has_unfold:
                k = "elev2"
        out.append({"key": k, "title": t})
    for i, s in enumerate(out):
        s["no"] = f"ZS-{i:02d}"
    return out


def cover(brief: dict, sheets: list, G: InteriorGeom) -> dict:
    rows = [[str(i + 1), s["no"], s["title"], "A3", ""] for i, s in enumerate(sheets)]
    X0, Y0, X1, Y1 = G.ext
    rooms = [r for r in G.rooms if r["type"] != "shaft"]
    area = sum(r["area"] for r in rooms)
    names = "、".join(f"{r['name']}{r['area']:g}㎡" for r in rooms)
    it = brief.get("interior") or {}
    notes = [f"工程概况：{brief.get('project') or '住宅装修工程'}，套内净面积约 {area:.1f}㎡（按图计算" +
             (f"，用户所述建筑面积约 {it['area_m2']:g}㎡" if it.get("area_m2") else "") + f"），层高 {G.H:g}；房间：{names}。",
             "设计依据：" + (brief.get("sources") or "用户文字说明") + "；" + ("墙体、门窗取自已描绘的户型平面图。" if not G.text_src else
                                                                     "房间尺寸取自用户文字，户型排布为自动排布（示意）。"),
             "本套图尺寸以毫米（mm）计，标高以米（m）计；±0.000 为室内地面完成面（卫生间 −0.015，阳台 −0.020）。",
             "施工顺序：拆除 → 新砌 → 水电开槽布管 → 防水（闭水 48h）→ 吊顶 → 墙地砖 → 木作 → 油漆 → 地板 → 灯具洁具安装 → 保洁。",
             "图中家具、洁具、点位为常规配置，施工前现场交底确认；拆改墙体须物业/结构确认为非承重墙。"]
    if brief.get("conflicts"):
        notes.append("资料调整：" + "；".join(c["what"] for c in brief["conflicts"]) + "。")
    assume = [f"{u.get('topic') or u['key']}：{u['assumption']}" for u in brief.get("unknowns") or [] if not u.get("blocking")]
    return {"table": {"title": "图纸目录", "cols": ["序号", "图号", "图名", "图幅", "备注"], "widths": [14, 26, 70, 16, 24], "rows": rows, "at": "left"},
            "notes_title": "设计说明", "notes": notes, "notes2_title": "假定及待确认（施工前确认）", "notes2": assume, "layout": "cover"}


def qty_sheet(brief: dict) -> dict:
    rows = []
    for i, r in enumerate(brief.get("quantities") or [], 1):
        q = r.get("quote_qty")
        diff = "" if q is None else ("一致" if abs(q - r["qty"]) <= max(0.05 * r["qty"], 0.5) else f"差 {_r2(q - r['qty'])}")
        calc = r.get("calc", "")
        rows.append([str(i), r["name"], r.get("spec", ""), r["unit"], calc[:34] + ("…" if len(calc) > 34 else ""), f"{r['qty']:g}",
                     "—" if q is None else f"{q:g}", diff or ("未提供报价" if q is None else "")])
    return {"table": {"title": "工程量表（图纸计算，与报价对照）", "cols": ["序号", "项目", "做法/规格", "单位", "计算式", "工程量", "报价量", "对照"],
                      "widths": [10, 40, 72, 10, 96, 16, 16, 22], "rows": rows, "at": "left", "tag": "table"},
            "notes": ["工程量按本套图纸尺寸计算（套内净尺寸），含假定的项目随假定确认后调整；损耗另计。"] +
                     ([] if brief.get("quote") else ["未提供报价/清单：报价量一栏留空，供报价核对。"])}


def spec_from_brief(brief: dict) -> dict:
    it = brief["interior"]
    G = InteriorGeom(it)
    sheets = plan_sheets(brief)
    out = []
    for s in sheets:
        if s["key"] == "cover":
            body = cover(brief, sheets, G)
        elif s["key"] == "qty":
            body = qty_sheet(brief)
        else:
            body = getattr(G, "sheet_" + s["key"])()
        out.append({"no": s["no"], "key": s["key"], "title": s["title"], "paper": body.pop("paper", "A3"), **body})
    return {"schema": "aiw-drawing/1", "kind": "sheet_set", "project": brief.get("project") or "装修施工图",
            "source_note": brief.get("sources") or "", "job_type": "interior", "brief": "cad/brief.json", "sheets": out,
            "requirements": requirements(it, G), "quantities": brief.get("quantities") or [],
            "assumptions": [f"{u.get('topic') or u['key']}：{u['assumption']}" for u in brief.get("unknowns") or [] if not u.get("blocking")],
            "conflicts": [c["what"] for c in brief.get("conflicts") or []], "warnings": G.warns}
