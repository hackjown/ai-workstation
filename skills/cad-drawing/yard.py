#!/usr/bin/env python3
"""yard: 院子 / 庭院 / 车道 / 停车位 / 园路 / 围墙 / 花池 铺装改造施工图 without a plaza (v3.9.98).

Model (site["yard"], model mm, plan y up): the yard is x 0..L along the house front, y 0..D from the street / gate
(y = 0) to the house wall (y = D). Zones are boxes: walls (front + sides, with gate openings), driveway, patio
(paving along the house), path (gate -> patio), flower bed, lawn (the rest, holes cut), curbs on the lawn edges,
linear drains across the paved strips at the gate, a rainwater pit with a pipe to the municipal well.
Levels: ±0.000 = indoor floor; the yard falls 1% from the house (-0.150) to the gate.

Every value the user did not give is a default listed as 待确认 like the site pipeline.
"""
from __future__ import annotations

import math
import re

from exterior import NUM, UNIT, clean, cnum, dims_in, length_after, mm, r2, window

# paving types: name -> (spec, plan hatch (pattern, size), build-up [(layer text, thickness, pattern, material)])
PAVING = {
    "透水砖车行": ("200×100×80 透水砖（人字铺）", ("tile", [200, 100]),
               [("80厚透水砖 200×100，人字铺", 80, "solid", "透水砖"), ("30厚中粗砂找平", 30, "mortar", "中粗砂"),
                ("150厚C20透水混凝土", 150, "concrete", "C20透水混凝土"), ("200厚级配碎石", 200, "gravel", "级配碎石"),
                ("素土夯实（压实系数≥0.93）", 150, "earth", "素土夯实")]),
    "透水砖人行": ("200×100×60 透水砖（错缝铺）", ("tile", [200, 100]),
               [("60厚透水砖 200×100，错缝铺", 60, "solid", "透水砖"), ("30厚中粗砂找平", 30, "mortar", "中粗砂"),
                ("100厚C20透水混凝土", 100, "concrete", "C20透水混凝土"), ("150厚级配碎石", 150, "gravel", "级配碎石"),
                ("素土夯实（压实系数≥0.93）", 150, "earth", "素土夯实")]),
    "花岗岩": ("30厚芝麻灰花岗岩 600×300（火烧面）", ("tile", [600, 300]),
            [("30厚花岗岩 600×300，火烧面", 30, "solid", "花岗岩"), ("30厚1:3干硬性水泥砂浆", 30, "mortar", "水泥砂浆"),
             ("100厚C20混凝土", 100, "concrete", "C20混凝土"), ("150厚级配碎石", 150, "gravel", "级配碎石"),
             ("素土夯实（压实系数≥0.93）", 150, "earth", "素土夯实")]),
    "混凝土": ("150厚C25混凝土（拉毛 / 压花）", ("concrete", None),
            [("150厚C25混凝土面层，拉毛，分仓≤4m", 150, "concrete", "C25混凝土"), ("200厚级配碎石", 200, "gravel", "级配碎石"),
             ("素土夯实（压实系数≥0.93）", 150, "earth", "素土夯实")]),
    "植草砖": ("80厚植草砖 400×200（孔内填种植土播草）", ("tile", [400, 200]),
            [("80厚植草砖，孔内种植土", 80, "solid", "植草砖"), ("30厚中粗砂", 30, "mortar", "中粗砂"),
             ("200厚级配碎石", 200, "gravel", "级配碎石"), ("素土夯实", 150, "earth", "素土夯实")]),
    "汀步": ("50厚花岗岩汀步 600×400，间距 650，嵌草", ("tile", [600, 400]),
           [("50厚花岗岩汀步", 50, "solid", "花岗岩"), ("30厚1:3水泥砂浆", 30, "mortar", "水泥砂浆"),
            ("100厚C15混凝土垫块", 100, "concrete", "C15混凝土"), ("素土夯实", 150, "earth", "素土夯实")]),
}
LAWN = ["草坪（满铺草皮）", "300厚种植土", "素土夯实（压实系数≥0.90）"]


def _paving_of(s, default):
    if re.search(r"植草砖|植草格", s or ""):
        return "植草砖"
    if re.search(r"透水砖|透水铺装|透水", s or ""):
        return default if default.startswith("透水砖") else "透水砖人行"
    if re.search(r"汀步", s or ""):
        return "汀步"
    if re.search(r"花岗岩|石材|青石板|石板|大理石", s or ""):
        return "花岗岩"
    if re.search(r"混凝土|水泥", s or ""):
        return "混凝土"
    return None


# ============================================================================================ parse

_STOP = r"车道|停车位|车位|园路|小路|汀步|花池|花坛|矮墙|围墙|草坪|草皮|排水|树池|拆除|破除|铲除|台阶|入户|大门"


def parse(prompt: str):
    t = clean(prompt)
    Y, facts = {"given": []}, []

    def fact(key, value, quote):
        facts.append({"key": f"yard.{key}", "value": value, "source": "用户文字", "quote": (quote or "")[:80], "kind": "given"})
        Y["given"].append(key)
    # ---- overall size
    m = re.search(r"(院子|庭院|院落|前院|后院|小院|场地|院)[^，。；\d]{0,6}?" + NUM + UNIT + r"\s*[×xX*＊]\s*" + NUM + UNIT, t)
    if m:
        u = m.group(3) or m.group(5)
        Y["L"], Y["D"] = round(mm(m.group(2), m.group(3) or u)), round(mm(m.group(4), m.group(5) or u))
        fact("size", [Y["L"], Y["D"]], m.group(0))
    else:
        m = re.search(r"(?:院子|庭院|院落|场地|院)[^，。；]{0,6}?(?:长|面宽)\s*" + NUM + UNIT + r"[^，。；\d]{0,4}?(?:宽|进深|深)\s*" + NUM + UNIT, t)
        if m:
            Y["L"], Y["D"] = round(mm(m.group(1), m.group(2))), round(mm(m.group(3), m.group(4)))
            fact("size", [Y["L"], Y["D"]], m.group(0))
        else:
            d = dims_in(t)
            if d and d[0] >= 3000 and d[1] >= 3000:
                Y["L"], Y["D"] = d[0], d[1]
                fact("size", [Y["L"], Y["D"]], d[2].group(0))
    m = re.search(r"(?:面积|共)\s*(?:约)?\s*" + NUM + r"\s*(㎡|m²|m2|平方米|平米|平方)", t)
    if m:
        Y["area_given"] = float(m.group(1))

    def elem(key, rx, span=40):
        mm_ = re.search(rx, t)
        if not mm_:
            return None, ""
        b0 = max([0] + [t.rfind(c, 0, mm_.start()) + 1 for c in "，,。；;：:\n"])
        seg = t[b0:mm_.start()] + window(t, mm_.start(), _STOP, span)
        return mm_, seg
    # ---- driveway / parking
    m, seg = elem("drive", r"车道|停车位|车位|停车")
    if m:
        Dv = {"parking": bool(re.search(r"停车位|车位|停车", seg)) and "车道" not in seg}
        v, _ = length_after(seg, r"宽|宽度")
        if v:
            Dv["w"] = v
        d = dims_in(seg)
        if d:
            Dv["w"], Dv["len"] = min(d[0], d[1]), max(d[0], d[1])
        p = _paving_of(seg, "透水砖车行")
        if p:
            Dv["paving"] = "透水砖车行" if p.startswith("透水砖") else p
        Y["drive"] = Dv
        fact("drive", Dv, seg)
    # ---- path
    m, seg = elem("path", r"园路|小路|步道|汀步|入户路|人行道")
    if m:
        P = {}
        v, _ = length_after(seg, r"宽|宽度")
        if v:
            P["w"] = v
        p = _paving_of(seg, "透水砖人行")
        if p:
            P["paving"] = p
        Y["path"] = P
        fact("path", P, seg)
    # ---- flower bed
    m, seg = elem("bed", r"花池|花坛|种植池")
    if m:
        B = {}
        d = dims_in(seg)
        if d:
            B["len"], B["w"] = max(d[0], d[1]), min(d[0], d[1])
        v, _ = length_after(seg, r"高|高度")
        if v:
            B["h"] = v
        v, _ = length_after(seg, r"宽")
        if v and "w" not in B:
            B["w"] = v
        Y["bed"] = B
        fact("bed", B, seg)
    # ---- wall
    m, seg = elem("wall", r"矮墙|院墙|低墙|挡土墙")
    if not m:
        m, seg = elem("wall", r"(?<!沿)围墙")
    if m:
        Wl = {"kind": "挡土墙" if "挡土墙" in seg else ("矮墙" if re.search(r"矮|低", seg) else "围墙")}
        v, _ = length_after(seg, r"高|高度")
        if v:
            Wl["h"] = v
        if re.search(r"真石漆|涂料", seg):
            Wl["finish"] = "真石漆" if "真石漆" in seg else "外墙涂料"
        elif re.search(r"文化石|石材|外墙砖|面砖", seg):
            Wl["finish"] = "文化石" if "文化石" in seg else "外墙砖"
        Y["wall"] = Wl
        fact("wall", Wl, seg)
    # ---- patio / main paving (透水砖 anywhere not already used)
    if re.search(r"透水砖|透水铺装|铺装|铺地|地砖|平台", t):
        Pt = {}
        m2 = re.search(r"[^，。；]*(?:透水砖|透水铺装|平台|铺地)[^，。；]*", t)
        p = _paving_of(m2.group(0) if m2 else "", "透水砖人行")
        Pt["paving"] = p or "透水砖人行"
        v, _ = length_after(m2.group(0) if m2 else "", r"进深|宽")
        if v:
            Pt["d"] = v
        Y["patio"] = Pt
        fact("patio", Pt, m2.group(0) if m2 else "铺装")
    if re.search(r"草坪|草皮|绿化|种草", t):
        Y["lawn"] = {}
    if re.search(r"树池", t):
        Y["tree_pit"] = {}
    if re.search(r"排水|雨水|积水|排水沟", t):
        m3 = re.search(r"[^，。；]*(?:排水|雨水|积水)[^，。；]*", t)
        Y["drain"] = {"linear": bool(re.search(r"线性|排水沟|截水沟", m3.group(0) if m3 else ""))}
        fact("drain", Y["drain"], m3.group(0) if m3 else "排水")
    if re.search(r"路缘石|侧石|道牙|收边石", t):
        Y["curb"] = {}
    if re.search(r"台阶", t):
        Y["steps"] = {}
    demo = re.findall(r"[^，。；]*(?:拆除|破除|铲除|清除|拆掉)[^，。；]*", t)
    if demo:
        Y["demolition"] = demo
        fact("demolition", demo, "；".join(demo))
    Y["renovation"] = bool(re.search(r"改造|翻新|拆除|破除|旧", t))
    name = re.search(r"(?:工程名称|项目名称|项目|工程)[：:]\s*([^，。；\n]{2,20})", t)
    word = re.search(r"院子|庭院|院落|前院|后院|小院", t)
    base = name.group(1).strip() if name else ("庭院" if not word or word.group(0) in ("院子", "小院") else word.group(0)) + "铺装"
    Y["project"] = base + ("" if base.endswith(("工程", "项目")) else ("改造工程" if Y["renovation"] else "工程"))
    return Y, facts


# ============================================================================================ defaults

def defaults(Y: dict, unknown, derived, conflicts, site=None) -> None:
    g = set(Y.get("given") or [])
    pl = (site or {}).get("plaza") or {}
    if not Y.get("L") and pl.get("L"):
        Y["L"], Y["D"] = pl["L"], pl["W"]
    if not Y.get("L"):
        unknown("yard.size", "院子尺寸", "院子的长（沿房屋面宽）和进深各多少米？", "无法出图（先按 12×9m 示意）", blocking=True)
        Y["L"], Y["D"] = 12000, 9000
    L, D = Y["L"], Y["D"]
    calc = r2(L * D / 1e6)
    derived.append({"key": "yard.area", "value": calc, "calc": f"{L / 1000:g}×{D / 1000:g}"})
    if Y.get("area_given") and abs(Y["area_given"] - calc) > max(0.5, 0.03 * calc):
        conflicts.append({"key": "yard.area", "what": f"用户写面积 {Y['area_given']}㎡，长×宽算得 {calc}㎡", "sources": ["用户文字"]})
    unknown("yard.layout", "平面布局", "院门、房屋入口、车道在院子哪一侧？",
            f"房屋在院子后侧（上方），院门临街在前侧；车道靠右侧通到房屋（车库），园路自左侧人行门直通房前平台（布局示意，按现场调整）")
    # wall
    Wl = Y.get("wall")
    if Wl is None:
        Wl = Y["wall"] = {"kind": "矮墙", "assumed": True}
    Wl.setdefault("t", 240)
    Wl.setdefault("h", 1200 if Wl["kind"] == "矮墙" else (1800 if Wl["kind"] == "围墙" else 900))
    Wl.setdefault("finish", "真石漆")
    unknown("yard.wall", "围墙", "围墙 / 矮墙的位置、高度、做法？",
            f"沿前侧及左右两侧设 {Wl['t']} 厚{Wl['kind']}，高 {Wl['h']}，MU10 砖砌（M7.5 砂浆），构造柱 @≤3000，"
            f"30厚花岗岩压顶，墙面{Wl['finish']}，条形基础 600 宽" + ("（原资料未提，按常规补设，待确认）" if Wl.get("assumed") else ""))
    t = Wl["t"]
    # driveway
    Dv = Y.get("drive")
    if Dv is not None:
        Dv.setdefault("w", 3000)
        Dv.setdefault("paving", "透水砖车行")
        Dv.setdefault("len", 5500 if Dv.get("parking") else D - t)
        Dv["len"] = min(Dv["len"], D - t)
        unknown("yard.drive", "车道", "车道（停车位）宽度、长度和面层？",
                f"{'停车位' if Dv.get('parking') else '车道'} {Dv['w']}×{Dv['len']}，{PAVING[Dv['paving']][0]}，车行荷载基层（150厚透水混凝土＋200厚级配碎石）")
    # patio along the house
    Pt = Y.get("patio") or {}
    Pt.setdefault("paving", "透水砖人行")
    Pt.setdefault("d", 2400)
    Y["patio"] = Pt
    unknown("yard.patio", "房前铺装", "房前铺装平台的进深和面层？", f"沿房屋设 {Pt['d']} 进深铺装平台，{PAVING[Pt['paving']][0]}")
    # path
    P = Y.get("path")
    if P is None and Dv is not None:
        P = Y["path"] = {"assumed": True}
    if P is not None:
        P.setdefault("w", 1200)
        P.setdefault("paving", "花岗岩")
        unknown("yard.path", "园路", "园路宽度、走向、面层？", f"园路宽 {P['w']}，自人行门直通房前平台，{PAVING[P['paving']][0]}")
    # flower bed
    B = Y.get("bed")
    if B is not None:
        B.setdefault("w", 1200)
        B.setdefault("h", 450)
        B.setdefault("len", max(2000, D - t - Pt["d"] - 1500 - 300))
        unknown("yard.bed", "花池", "花池位置、尺寸、池壁高度和做法？",
                f"沿左侧围墙设花池 {B['w']}×{B['len']}，池壁 240 砖砌高出地面 {B['h']}，30厚花岗岩压顶，内填种植土，底部设排水孔")
    # lawn / curbs
    Y.setdefault("lawn", {})
    Y.setdefault("curb", {})
    Y["curb"].setdefault("spec", "花岗岩平缘石 100×300×500，高出草坪 50")
    unknown("yard.lawn", "绿地", "铺装以外是否做草坪？", "其余部分为草坪（满铺草皮，300厚种植土），铺装与草坪交界设花岗岩路缘石 100×300")
    # drainage
    Dr = Y.get("drain")
    if Dr is None:
        Dr = Y["drain"] = {"assumed": True}
    Dr.setdefault("w", 200)
    Dr.setdefault("slope", 1.0)
    unknown("yard.drain", "排水", "排水方式和出口？",
            f"院内铺装坡度 {Dr['slope']:g}% 坡离房屋、坡向院门；院门内侧沿铺装通长设 {Dr['w']} 宽成品线性排水沟（树脂沟体＋镀锌缝隙盖板），"
            "接雨水口，DN150 UPVC 管排至市政雨水井（位置现场确定）")
    unknown("yard.levels", "标高", "室内地坪与院子、院外道路的高差？",
            "±0.000 为室内地坪；房前平台 -0.150，坡向院门 1%，院外道路按 -0.300（待现场测量）")
    if Y.get("demolition") or Y.get("renovation"):
        unknown("yard.demo", "拆除", "需要破除哪些现状（原地面、原花池、原围墙）？",
                "破除院内原硬化地面（按 100 厚混凝土考虑）及原面层，清理外运；现状房屋、管线、窨井保留并保护" +
                ("（用户说明：" + "；".join(Y["demolition"])[:40] + "）" if Y.get("demolition") else "（待确认）"))
        Y["demo"] = True
    unknown("yard.base", "基层做法", "铺装基层做法有没有指定？", "各铺装基层为通用做法（见铺装剖面图），待确认")
    layout(Y)


def layout(Y):
    """the boxes (model mm) of every zone."""
    L, D = Y["L"], Y["D"]
    t = Y["wall"]["t"]
    Z = {}
    Pt = Y["patio"]
    Dv = Y.get("drive")
    B = Y.get("bed")
    P = Y.get("path")
    x_right = L - t
    if Dv:
        Z["drive"] = [L - t - Dv["w"], t, L - t, t + Dv["len"]]
        x_right = Z["drive"][0]
    Z["patio"] = [t, D - Pt["d"], x_right if (not Dv or Dv["len"] >= D - t - 1) else L - t, D]
    if Dv and Dv["len"] < D - t - 1:   # parking only: patio runs the full width behind it
        Z["patio"] = [t, D - Pt["d"], L - t, D]
    x_bed1 = t
    if B:
        y1 = D - Pt["d"] - 300
        y0 = max(t + 600, y1 - B["len"])
        Z["bed"] = [t, y0, t + B["w"], y1]
        x_bed1 = t + B["w"]
    if P:
        x0 = x_bed1 + (900 if B else 1200)
        Z["path"] = [x0, t, x0 + P["w"], Z["patio"][1]]
    Z["lawn"] = [t, t, x_right, Z["patio"][1]]
    if Dv and Dv["len"] < D - t - 1:
        Z["lawn2"] = [x_right, Z["drive"][3], L - t, Z["patio"][1]]
    # walls: front (with gates), left, right
    gates = []
    if P:
        gates.append((Z["path"][0], Z["path"][2], "人行门"))
    if Dv:
        gates.append((Z["drive"][0], Z["drive"][2], "车行门"))
    gates.sort()
    fw, x = [], 0
    for a, b, _ in gates:
        if a - x > 1:
            fw.append([x, 0, a, t])
        x = b
    if L - x > 1:
        fw.append([x, 0, L, t])
    Z["walls"] = fw + [[0, t, t, D], [L - t, t, L, D]]
    Z["gates"] = gates
    # curbs (100 wide) on the lawn side of the paving edges
    cw = 100
    curbs = []
    lz = Z["lawn"]
    if P:
        curbs += [[Z["path"][0] - cw, lz[1], Z["path"][0], lz[3]], [Z["path"][2], lz[1], Z["path"][2] + cw, lz[3]]]
    if Dv:
        curbs.append([Z["drive"][0] - cw, lz[1], Z["drive"][0], min(Z["drive"][3], lz[3])])
    curbs.append([lz[0], lz[3] - cw, lz[2], lz[3]])
    Y["curbs"] = curbs
    # drains across the paved strips at the gate
    Dr = Y["drain"]
    dr = []
    yd = t + 400
    if P:
        dr.append([Z["path"][0], yd, Z["path"][2], yd + Dr["w"]])
    if Dv:
        dr.append([Z["drive"][0], yd, Z["drive"][2], yd + Dr["w"]])
    if not dr:
        dr.append([t, yd, L - t, yd + Dr["w"]])
    Y["drains"] = dr
    Y["pit"] = [dr[0][0] - 600, t + 150, dr[0][0] - 200, t + 550] if P else [dr[-1][0] - 600, t + 150, dr[-1][0] - 200, t + 550]
    if Y.get("tree_pit") is not None:
        c = ((lz[0] + lz[2]) / 2 + (600 if P else 0), (lz[1] + lz[3]) / 2)
        if P and Z["path"][0] - 800 < c[0] < Z["path"][2] + 800:
            c = (Z["path"][2] + (lz[2] - Z["path"][2]) / 2, c[1])
        Z["tree"] = [c[0] - 600, c[1] - 600, c[0] + 600, c[1] + 600]
    Y["zones"] = Z


# ============================================================================================ quantities

def _area(b):
    return (b[2] - b[0]) * (b[3] - b[1]) / 1e6


def _bstr(b):
    return f"{(b[2] - b[0]) / 1000:g}×{(b[3] - b[1]) / 1000:g}"


def lawn_area(Y):
    Z = Y["zones"]
    a = _area(Z["lawn"]) + (_area(Z["lawn2"]) if Z.get("lawn2") else 0)
    holes = [Z[k] for k in ("path", "bed", "tree") if Z.get(k)] + Y["curbs"]
    if Z.get("drive") and Z["drive"][0] < Z["lawn"][2]:
        pass
    for h in holes:
        ov = _inter(h, Z["lawn"])
        a -= _area(ov) if ov else 0
    return a, holes


def split_box(box, holes):
    """box minus hole boxes -> hole-free rectangles (vertical strips), so a tint never covers a hole."""
    xs = sorted({box[0], box[2]} | {min(max(v, box[0]), box[2]) for h in holes for v in (h[0], h[2])})
    out = []
    for a, b in zip(xs, xs[1:]):
        if b - a < 1:
            continue
        cuts = sorted((max(h[1], box[1]), min(h[3], box[3])) for h in holes if h[0] < b - 0.5 and h[2] > a + 0.5 and h[3] > box[1] and h[1] < box[3])
        y = box[1]
        for c0, c1 in cuts:
            if c0 - y > 1:
                out.append([a, y, b, c0])
            y = max(y, c1)
        if box[3] - y > 1:
            out.append([a, y, b, box[3]])
    return out


def _inter(a, b):
    x0, y0, x1, y1 = max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3])
    return [x0, y0, x1, y1] if x1 > x0 and y1 > y0 else None


def quantities(Y: dict) -> list:
    rows = []

    def row(key, name, spec, unit, qty, calc):
        rows.append({"key": key, "name": name, "spec": spec, "unit": unit, "qty": r2(qty), "calc": calc})
    if not Y.get("zones"):
        return rows
    Z = Y["zones"]
    L, D, t = Y["L"], Y["D"], Y["wall"]["t"]
    inner = (L - 2 * t) * (D - t) / 1e6
    if Y.get("demo"):
        row("demo", "破除原地面并外运", "按 100 厚混凝土考虑，含清理、外运", "㎡", inner, f"{(L - 2 * t) / 1000:g}×{(D - t) / 1000:g}")
    paved = []
    for key, label in (("drive", "车道" if not (Y.get("drive") or {}).get("parking") else "停车位"), ("patio", "房前平台"), ("path", "园路")):
        b = Z.get(key)
        if not b:
            continue
        pv = (Y.get(key) or {}).get("paving") or Y["patio"]["paving"]
        a = _area(b)
        calc = _bstr(b)
        if key == "patio" and Z.get("path") and False:
            pass
        paved.append((key, label, pv, a, calc))
    for key, label, pv, a, calc in paved:
        spec, _, layers = PAVING[pv]
        row(f"pave_{key}", f"{label}铺装", spec, "㎡", a, calc)
    base_rows = {}
    for key, label, pv, a, calc in paved:
        for txt, th, pat, matl in PAVING[pv][2][1:]:
            if pat in ("gravel", "concrete"):
                k = (matl, th)
                base_rows.setdefault(k, [0.0, []])
                base_rows[k][0] += a * th / 1000
                base_rows[k][1].append(f"{r2(a):g}×{th / 1000:g}")
    for (matl, th), (v, parts) in sorted(base_rows.items(), key=lambda q: (q[0][0], q[0][1])):
        row(f"base_{matl}_{th}", f"{matl}垫层", f"{th}厚", "m³", v, "＋".join(parts))
    tot = sum(p[3] for p in paved)
    row("compact", "素土夯实", "铺装范围，压实系数≥0.93", "㎡", tot, "＋".join(f"{r2(p[3]):g}" for p in paved))
    la, _ = lawn_area(Y)
    row("lawn", "草坪", "满铺草皮", "㎡", la, "绿地范围扣除园路、花池、路缘石" + ("、树池" if Z.get("tree") else ""))
    row("soil", "种植土回填", "草坪 300 厚", "m³", la * 0.3, f"{r2(la):g}×0.3")
    cl = sum(max(c[2] - c[0], c[3] - c[1]) for c in Y["curbs"]) / 1000
    row("curb", "花岗岩路缘石", Y["curb"]["spec"] + "，C15混凝土靠背", "m", cl, "＋".join(f"{max(c[2] - c[0], c[3] - c[1]) / 1000:g}" for c in Y["curbs"]))
    B = Y.get("bed")
    if B:
        b = Z["bed"]
        per = (2 * (b[3] - b[1]) + (b[2] - b[0])) / 1000 - (b[3] - b[1]) / 1000   # the side against the wall is the wall
        row("bed_wall", "花池池壁", f"240 砖砌，高出地面 {B['h']}，30厚花岗岩压顶", "m", per, f"{(b[3] - b[1]) / 1000:g}＋{(b[2] - b[0]) / 1000:g}×2（靠墙一侧利用围墙）")
        row("bed_soil", "花池种植土", f"深 {B['h'] + 300}", "m³", _area(b) * (B["h"] + 300) / 1000, f"{_bstr(b)}×{(B['h'] + 300) / 1000:g}")
    Wl = Y["wall"]
    wl = sum(max(w[2] - w[0], w[3] - w[1]) for w in Z["walls"]) / 1000
    row("wall", f"{Wl['kind']}", f"{Wl['t']}厚砖砌，高 {Wl['h']}，构造柱 @≤3000，条形基础", "m", wl, "＋".join(f"{max(w[2] - w[0], w[3] - w[1]) / 1000:g}" for w in Z["walls"]))
    row("wall_finish", f"{Wl['kind']}墙面{Wl['finish']}", "双面，含抹灰找平", "㎡", wl * Wl["h"] / 1000 * 2, f"{r2(wl):g}×{Wl['h'] / 1000:g}×2")
    row("wall_cap", f"{Wl['kind']}压顶", "30厚花岗岩，宽 300", "m", wl, f"{r2(wl):g}")
    dl = sum(d[2] - d[0] for d in Y["drains"]) / 1000
    row("drain", "线性排水沟", f"{Y['drain']['w']}宽成品树脂排水沟＋镀锌缝隙盖板", "m", dl, "＋".join(f"{(d[2] - d[0]) / 1000:g}" for d in Y["drains"]))
    row("pit", "雨水口", "400×400 砖砌雨水口，铸铁箅子", "个", 1, "1")
    pipe = (Y["pit"][1] + 1500) / 1000 + sum(abs(d[0] - Y["pit"][2]) for d in Y["drains"][1:]) / 1000
    row("pipe", "排水管", "DN150 UPVC，坡度≥1%，接市政雨水井", "m", pipe, "按图示长度（接市政段另计）")
    if Z.get("tree"):
        row("tree_pit", "树池", "1200×1200，花岗岩树池边框，透水盖板", "个", 1, "1")
    return rows


# ============================================================================================ sheets

def plan(Y):
    out = [{"key": "cover", "title": "图纸目录及设计说明"}, {"key": "site_plan", "title": "总平面及拆除平面图"},
           {"key": "paving", "title": "铺装平面图"}, {"key": "grading", "title": "竖向及排水平面图"},
           {"key": "section", "title": "铺装剖面及做法图"},
           {"key": "detail", "title": "路缘石、花池、围墙大样图" if Y.get("bed") else "路缘石、围墙大样图"},
           {"key": "drain", "title": "排水沟节点大样图"}, {"key": "qty", "title": "工程量表"}]
    return out


def requirements(Y):
    Z = Y["zones"]
    req = [{"sheet": "site_plan", "dim": Y["L"], "what": f"院子长 {Y['L']} 尺寸标注"},
           {"sheet": "site_plan", "dim": Y["D"], "what": f"院子进深 {Y['D']} 尺寸标注"},
           {"sheet": "paving", "tag": "paving", "min": len([k for k in ("drive", "patio", "path") if Z.get(k)]), "what": "各铺装分区填充"},
           {"sheet": "paving", "tag": "start", "min": 1, "what": "排砖起点"},
           {"sheet": "paving", "tag": "lawn", "min": 1, "what": "草坪"},
           {"sheet": "grading", "tag": "drain", "count": len(Y["drains"]), "what": f"{len(Y['drains'])} 段线性排水沟"},
           {"sheet": "grading", "tag": "slope", "min": 2, "what": "排水坡向"},
           {"sheet": "section", "tag": "buildup", "min": len([k for k in ("drive", "patio", "path") if Z.get(k)]), "what": "各铺装做法剖面"},
           {"sheet": "detail", "tag": "curb_detail", "min": 1, "what": "路缘石大样"},
           {"sheet": "detail", "tag": "wall_detail", "min": 1, "what": "围墙大样"},
           {"sheet": "drain", "tag": "drain_detail", "min": 1, "what": "排水沟节点"}]
    if Y.get("bed"):
        req.append({"sheet": "detail", "tag": "bed_detail", "min": 1, "what": "花池大样"})
    if Y.get("drive"):
        req.append({"sheet": "paving", "dim": Y["drive"]["w"], "what": f"车道宽 {Y['drive']['w']}"})
    return req


def cover_notes(Y, brief):
    L, D = Y["L"], Y["D"]
    Z = Y["zones"]
    parts = []
    if Z.get("drive"):
        parts.append(("停车位" if Y["drive"].get("parking") else "车道") + f" {Y['drive']['w'] / 1000:g}m 宽")
    if Z.get("path"):
        parts.append(f"园路 {Y['path']['w'] / 1000:g}m 宽")
    if Z.get("bed"):
        parts.append("花池")
    parts.append(f"{Y['wall']['kind']}高 {Y['wall']['h'] / 1000:g}m")
    return [f"工程概况：院子 {L / 1000:g}m×{D / 1000:g}m＝{r2(L * D / 1e6):g}㎡，" + "、".join(parts) + "，房前透水铺装平台，其余草坪，院门内侧线性排水。",
            "图中尺寸以毫米（mm）计，标高以米（m）计；±0.000 为室内地坪。",
            "本套图依据：" + (brief.get("sources") or "用户说明") + "。未给出的尺寸、做法为下列假定，施工前须确认。",
            "施工前现场复核院子尺寸、房屋入口与院门位置、现状标高、地下管线和窨井位置，与图纸不符及时反馈。",
            "透水铺装基层不得使用不透水材料；车道基层按小型车荷载设计，压实度≥0.93。",
            "通用做法：图中标“通用做法”的构造层为常规做法，用户/报价未指定，施工前须确认。"]


def qty_notes(Y, brief):
    return ["工程量按本套图纸尺寸计算，含假定尺寸的项目随假定确认后调整。", "铺装面积未扣除排水沟；损耗、切割、勾缝另计。"]


# ============================================================================================ geometry

def _lab(at, text, h=3.0, d="free", spec=None):
    e = {"type": "label", "at": [round(at[0]), round(at[1])], "text": text, "h": h, "dir": d}
    if spec:
        e["spec"] = spec
    return e


def _mid(b):
    return ((b[0] + b[2]) / 2, (b[1] + b[3]) / 2)


class Geom:
    def __init__(self, Y):
        self.Y = Y
        self.Z = Y["zones"]
        self.L, self.D = Y["L"], Y["D"]
        self.t = Y["wall"]["t"]
        self.slope = Y["drain"]["slope"] / 100.0
        self.sc = 50 if max(self.L, self.D) <= 9000 else 100

    def z_at(self, y):
        """finish level (m) at distance y from the gate: -0.150 at the house, falling 1% to the gate."""
        return -0.150 - self.slope * (self.D - y) / 1000.0

    # ---------------------------------------------------------------- shared plan pieces
    def _house(self):
        L, D = self.L, self.D
        return [{"type": "rect", "box": [-600, D, L + 600, D + 1500], "layer": "现状", "lw": 0.5},
                {"type": "hatch", "pattern": "ansi", "box": [-600, D, L + 600, D + 1500], "layer": "现状填充"},
                {"type": "text", "at": [L / 2, D + 750], "text": "现状房屋（保留）±0.000", "h": 3.5, "layer": "文字"},
                {"type": "line", "a": [-1500, -1500], "b": [L + 1500, -1500], "layer": "现状", "lw": 0.35, "ls": "dashed"},
                {"type": "text", "at": [L / 2, -900], "text": "院外道路（现状）", "h": 3.0, "layer": "文字"}]

    def _walls(self, hatch=True):
        e = []
        for w in self.Z["walls"]:
            e.append({"type": "rect", "box": w, "layer": "构造", "lw": 0.5, "tag": "wall"})
            if hatch:
                e.append({"type": "hatch", "pattern": "ansi", "box": w, "layer": "填充", "material": "砖砌体"})
        for a, b, name in self.Z["gates"]:
            e.append({"type": "line", "a": [a, self.t / 2], "b": [b, self.t / 2], "layer": "构造", "lw": 0.18, "ls": "dashed"})
        return e

    def _outlines(self, lw=0.35):
        e = []
        for k in ("drive", "patio", "path", "bed"):
            if self.Z.get(k):
                e.append({"type": "rect", "box": self.Z[k], "layer": "铺装", "lw": lw})
        if self.Z.get("bed"):
            b = self.Z["bed"]
            e.append({"type": "rect", "box": [b[0] + 240, b[1] + 240, b[2] - 240, b[3] - 240], "layer": "构造", "lw": 0.25})
            e.append({"type": "rect", "box": [b[0], b[1], b[2], b[3]], "layer": "构造", "lw": 0.5, "tag": "bed"})
        for c in self.Y["curbs"]:
            e.append({"type": "rect", "box": c, "layer": "构造", "lw": 0.18})
        if self.Z.get("tree"):
            tb = self.Z["tree"]
            e.append({"type": "rect", "box": tb, "layer": "构造", "lw": 0.35})
            e.append({"type": "tree", "c": list(_mid(tb)), "r": 1400})
        return e

    def _dims_main(self, base_off=-10):
        L, D = self.L, self.D
        Z = self.Z
        xs = {0, L, self.t, L - self.t}
        for k in ("path", "drive", "bed"):
            if Z.get(k):
                xs |= {Z[k][0], Z[k][2]}
        ys = {0, D, Z["patio"][1], self.t}
        return [{"chain": sorted(xs), "axis": "x", "base": -1500, "offset": base_off},
                {"a": [0, -1500], "b": [L, -1500], "offset": base_off - 8, "value": L},
                {"chain": sorted(ys), "axis": "y", "base": L, "offset": 10},
                {"a": [L, 0], "b": [L, D], "offset": 18, "value": D, "axis": "y"}]

    def _paper(self, sc):
        w, h = (self.L + 3000) / sc, (self.D + 4500) / sc
        return "A3" if w <= 250 and h <= 200 else "A2"

    # ---------------------------------------------------------------- sheets
    def sheet_site_plan(self):
        L, D, Z = self.L, self.D, self.Z
        e = self._house() + self._walls() + self._outlines()
        if self.Y.get("demo"):
            inner = [self.t, self.t, L - self.t, D]
            e.append({"type": "hatch", "pattern": "ansi", "box": inner, "layer": "拆除", "material": "拆除", "spacing": 6})
            e.append(_lab([L * 0.45, self.t + 300], "破除原硬化地面（清理外运）", 3.0, "down"))
        e.append(_lab(_mid(Z["patio"]), "房前铺装平台（透水砖）", 3.0, "down"))
        if Z.get("drive"):
            e.append(_lab([_mid(Z["drive"])[0], Z["drive"][1] + 2200], "停车位" if self.Y["drive"].get("parking") else "车道（通车库）", 3.0, "left"))
        if Z.get("path"):
            e.append(_lab([_mid(Z["path"])[0], Z["path"][1] + 1800], "园路", 3.0, "right"))
        if Z.get("bed"):
            e.append(_lab(_mid(Z["bed"]), "花池", 3.0, "right"))
        e.append(_lab([Z["walls"][0][0] + 600, self.t / 2], f"{self.Y['wall']['kind']}（H={self.Y['wall']['h']}）", 3.0, "down"))
        for a, b, name in Z["gates"]:
            e.append({"type": "text", "at": [(a + b) / 2, -450], "text": name, "h": 2.5, "layer": "文字"})
        e.append({"type": "north", "at": [L + 2400, D - 1000], "r": 7})
        e.append({"type": "level", "at": [L * 0.45, D - 600], "value": "-0.150", "kind": "plan"})
        return {"views": [{"title": "总平面及拆除平面图", "scale": 100, "entities": e, "dims": self._dims_main(-8)}],
                "legend": [{"sym": "dashed", "text": "现状 / 院门开口"}] + ([{"sym": "tree_remove", "text": "拆除范围（红色斜线）"}] if self.Y.get("demo") else []),
                "notes": [f"院子 {L / 1000:g}m×{D / 1000:g}m，房屋在后侧（上方），院门临街在前侧（布局示意，按现场调整）。",
                          "拆除：破除院内原硬化地面及面层，清理外运；保护现状房屋、窨井、管线。" if self.Y.get("demo") else "现状地面清表后夯实，再做新铺装。",
                          f"{self.Y['wall']['kind']}沿前侧及左右两侧设置，院门开口宽同车道 / 园路，门扇另行选型。",
                          "施工放线以房屋外墙为基准。"]}

    def sheet_paving(self):
        L, D, Z, Y = self.L, self.D, self.Z, self.Y
        e = self._walls(hatch=True)
        e.append({"type": "rect", "box": [0, D, L, D + 600], "layer": "现状", "lw": 0.5})
        e.append({"type": "text", "at": [L / 2, D + 300], "text": "现状房屋外墙", "h": 2.5})
        holes_patio = [Z["drive"]] if Z.get("drive") and _inter(Z["drive"], Z["patio"]) else []
        for key in ("drive", "patio", "path"):
            b = Z.get(key)
            if not b:
                continue
            pv = (Y.get(key) or {}).get("paving") or Y["patio"]["paving"]
            pat, size = PAVING[pv][1]
            hz = {"type": "hatch", "pattern": pat, "box": b, "layer": "铺装", "tag": "paving", "material": pv,
                  "holes": [d for d in Y["drains"] if _inter(d, b)] + (holes_patio if key == "patio" else [])}
            if size:
                hz["size"] = size
                hz["origin"] = [b[0], b[1]] if key != "patio" else [b[0], b[3]]
            e.append(hz)
            e.append({"type": "rect", "box": b, "layer": "铺装", "lw": 0.5})
        la, holes = lawn_area(Y)
        for lk in ("lawn", "lawn2"):
            if Z.get(lk):
                for k, r in enumerate(split_box(Z[lk], [h for h in holes if _inter(h, Z[lk])])):
                    e.append({"type": "hatch", "pattern": "grass", "box": r, "layer": "绿化", "tag": "lawn" if k == 0 else None})
        if Z.get("bed"):
            b = Z["bed"]
            e.append({"type": "hatch", "pattern": "grass", "box": [b[0] + 240, b[1] + 240, b[2] - 240, b[3] - 240], "layer": "绿化", "spacing": 2.5})
            e.append({"type": "hatch", "pattern": "stone", "box": [b[2] - 240, b[1], b[2], b[3]], "layer": "填充"})
        e += self._outlines(0.5)
        for d in Y["drains"]:
            e.append({"type": "rect", "box": d, "layer": "排水", "lw": 0.35})
            e.append({"type": "hatch", "pattern": "grate", "box": d, "layer": "排水"})
        # 排砖起点 marks
        for key in ("drive", "path"):
            b = Z.get(key)
            if b:
                e.append({"type": "circle", "c": [b[0] + 150, Y["drains"][0][3] + 150], "r": 90, "layer": "标注", "lw": 0.35, "fill": 0.9, "tag": "start"})
        pb = Z["patio"]
        e.append({"type": "circle", "c": [pb[0] + 150, pb[3] - 150], "r": 90, "layer": "标注", "lw": 0.35, "fill": 0.9, "tag": "start"})
        # labels
        for key in ("drive", "patio", "path"):
            b = Z.get(key)
            if not b:
                continue
            pv = (Y.get(key) or {}).get("paving") or Y["patio"]["paving"]
            name = {"drive": "停车位" if (Y.get("drive") or {}).get("parking") else "车道", "patio": "房前平台", "path": "园路"}[key]
            at = _mid(b) if key != "path" else (_mid(b)[0], b[1] + (b[3] - b[1]) * 0.62)
            e.append(_lab(at, name, 3.0, {"drive": "left", "patio": "up", "path": "right"}[key], spec=PAVING[pv][0]))
        e.append(_lab([_mid(Z["lawn"])[0] + (900 if Z.get("path") else 0), Z["lawn"][1] + (Z["lawn"][3] - Z["lawn"][1]) * 0.3],
                      "草坪", 3.0, "down", spec="满铺草皮，300厚种植土"))
        if Z.get("bed"):
            e.append(_lab([_mid(Z["bed"])[0], Z["bed"][1] + 900], "花池", 3.0, "right", spec=f"池壁 240 砖砌 H={Y['bed']['h']}，花岗岩压顶"))
        c = Y["curbs"][0]
        e.append(_lab([(c[0] + c[2]) / 2, c[1] + (c[3] - c[1]) * 0.25], "路缘石", 3.0, "right", spec=Y["curb"]["spec"]))
        e.append(_lab([Y["drains"][0][2] - 100, _mid(Y["drains"][0])[1]], "线性排水沟", 3.0, "down", spec=f"{Y['drain']['w']} 宽，镀锌缝隙盖板"))
        e.append(_lab([pb[0] + 150, pb[3] - 150], "排砖起点", 2.5, "down"))
        # slope arrows
        for key in ("drive", "patio", "path"):
            b = Z.get(key)
            if b:
                cx = b[0] + (b[2] - b[0]) * 0.8
                e.append({"type": "slope", "at": [cx, b[1] + (b[3] - b[1]) * 0.55], "dir": 270, "text": f"i={Y['drain']['slope']:g}%", "len": 10})
        dims = self._dims_main(-6)
        dims[0]["base"] = 0
        dims[1]["a"], dims[1]["b"] = [0, 0], [L, 0]
        dims[1]["offset"] = -14
        dims[0]["offset"] = -6
        sc = 50 if self._paper(50) == "A3" else (50 if self.L <= 16000 else 100)
        return {"views": [{"title": "铺装平面图", "scale": sc, "entities": e, "dims": dims}],
                "paper": "A3" if sc == 100 else self._paper(sc),
                "legend": [{"sym": "tile", "text": "块材铺装（规格见标注）"}, {"sym": "grass", "text": "草坪 / 花池种植"},
                           {"sym": "grate", "text": "线性排水沟"}, {"sym": "slope", "text": "排水坡向"}],
                "notes": ["排砖起点：车道、园路自院门排水沟内侧起铺，房前平台自房屋外墙边起铺（图中实心圆点），非整砖置于草坪 / 路缘石一侧，≥1/2 砖。",
                          "车道透水砖人字铺，园路花岗岩通缝铺，留缝 3～5，扫填中粗砂 / 勾缝；透水砖不得用水泥砂浆勾缝。",
                          "铺装与草坪交界设花岗岩路缘石，路缘石顶高出草坪 50、与铺装齐平。",
                          "铺装面坡度 1% 坡离房屋，坡向院门排水沟。"]}

    def sheet_grading(self):
        L, D, Z, Y = self.L, self.D, self.Z, self.Y
        e = self._house() + self._walls(hatch=False) + self._outlines(0.35)
        for d in Y["drains"]:
            e.append({"type": "rect", "box": d, "layer": "排水", "lw": 0.35, "tag": "drain"})
            e.append({"type": "hatch", "pattern": "grate", "box": d, "layer": "排水"})
        pit = Y["pit"]
        e.append({"type": "rect", "box": pit, "layer": "排水", "lw": 0.5, "tag": "pit"})
        e.append({"type": "line", "a": [pit[0], pit[1]], "b": [pit[2], pit[3]], "layer": "排水", "lw": 0.18})
        e.append({"type": "line", "a": [pit[0], pit[3]], "b": [pit[2], pit[1]], "layer": "排水", "lw": 0.18})
        ds = Y["drains"]
        for d in ds:
            e.append({"type": "line", "a": [d[0], _mid(d)[1]], "b": [pit[2], _mid(d)[1]], "layer": "排水", "lw": 0.35, "ls": "dashed"}) if d[0] > pit[2] else None
        e = [x for x in e if x]
        e.append({"type": "line", "a": [_mid(pit)[0], pit[1]], "b": [_mid(pit)[0], -750], "layer": "排水", "lw": 0.5, "ls": "dashed"})
        e.append({"type": "circle", "c": [_mid(pit)[0], -1050], "r": 300, "layer": "排水", "lw": 0.35})
        e.append(_lab([_mid(pit)[0] - 300, -1050], "接市政雨水井（位置现场确定）", 3.0, "left"))
        e.append(_lab([_mid(pit)[0], _mid(pit)[1]], "雨水口（400×400，铸铁箅子）", 3.0, "up"))
        # levels
        lv = [(Z["patio"][0] + 600, D - 300), (L / 2, D - 300)]
        e.append({"type": "level", "at": [Z["patio"][0] + 900, D - 900], "value": f"{self.z_at(D):+.3f}"})
        for key in ("drive", "path"):
            b = Z.get(key)
            if b:
                e.append({"type": "level", "at": [b[0] + 150, ds[0][3] + 700], "value": f"{self.z_at(ds[0][3]):+.3f}"})
        e.append({"type": "level", "at": [L * 0.3, -600], "value": "-0.300", "note": "院外道路（待测）"})
        for key in ("drive", "patio", "path"):
            b = Z.get(key)
            if b:
                e.append({"type": "slope", "at": [b[0] + (b[2] - b[0]) * 0.75, b[1] + (b[3] - b[1]) * 0.6], "dir": 270,
                          "text": f"i={Y['drain']['slope']:g}%", "len": 10, "tag": "slope"})
        e.append({"type": "slope", "at": [Z["lawn"][0] + (Z["lawn"][2] - Z["lawn"][0]) * 0.55, Z["lawn"][1] + (Z["lawn"][3] - Z["lawn"][1]) * 0.8], "dir": 270, "text": "i=2%（草坪）", "len": 10, "tag": "slope"})
        e.append(_lab([ds[-1][2] - 200, _mid(ds[-1])[1]], f"线性排水沟 {Y['drain']['w']} 宽（沟底 0.5% 坡向雨水口）", 3.0, "up"))
        gd = self._dims_main(-12)[:2]
        return {"views": [{"title": "竖向及排水平面图", "scale": 100, "entities": e, "dims": gd}],
                "legend": [{"sym": "level", "text": "完成面标高（m）"}, {"sym": "slope", "text": "排水坡向"}, {"sym": "grate", "text": "线性排水沟"}],
                "notes": [f"房前平台完成面 -0.150（低于室内 150），院内铺装 {Y['drain']['slope']:g}% 坡向院门，草坪 2% 坡向铺装 / 路缘石。",
                          "院门内侧设线性排水沟截水，沟底 0.5% 坡向雨水口，雨水口经 DN150 UPVC 管（坡度≥1%）接市政雨水井。",
                          "房屋外墙根部铺装不得高于室内防潮层，散水坡离墙面。",
                          "标高为设计控制标高，施工前实测现状标高后调整，保证院外道路低于院门排水沟。"]}

    def _buildup(self, x0, w, layers, top=0, tag="buildup", side="right", title=None):
        e = []
        z = top
        for txt, th, pat, matl in layers:
            b = [x0, z - th, x0 + w, z]
            e.append({"type": "rect", "box": b, "layer": "构造", "lw": 0.35 if pat != "earth" else 0.13, "tag": tag if z == top else None})
            if pat == "solid":
                e.append({"type": "hatch", "pattern": "tile_section", "box": b, "layer": "填充", "material": matl})
            else:
                e.append({"type": "hatch", "pattern": pat, "box": b, "layer": "填充", "material": matl})
            z -= th
        e.append({"type": "layers", "at": [x0 + w * (0.82 if side == "right" else 0.18), top - 10], "items": [l[0] for l in layers], "h": 2.5,
                  "title": title, "side": side})
        return e

    def sheet_section(self):
        Y, Z = self.Y, self.Z
        views = []
        # A-A across the yard (x) through the lawn
        L, t = self.L, self.t
        lz = Z["lawn"]
        e = []
        zl = 0
        spans = []
        for key in ("bed", "path", "drive"):
            b = Z.get(key)
            if b:
                spans.append((b[0], b[2], key))
        spans.sort()
        e.append({"type": "rect", "box": [0, -600, t, Y["wall"]["h"]], "layer": "构造", "lw": 0.5})
        e.append({"type": "hatch", "pattern": "ansi", "box": [0, -600, t, Y["wall"]["h"]], "layer": "填充", "material": "砖砌体"})
        e.append({"type": "rect", "box": [L - t, -600, L, Y["wall"]["h"]], "layer": "构造", "lw": 0.5})
        e.append({"type": "hatch", "pattern": "ansi", "box": [L - t, -600, L, Y["wall"]["h"]], "layer": "填充", "material": "砖砌体"})
        e.append({"type": "hatch", "pattern": "earth", "box": [t, -900, L - t, -300], "layer": "填充", "material": "素土夯实"})
        x = t
        for a, b, key in spans + [(L - t, L - t, "end")]:
            if a > x + 1:
                e.append({"type": "rect", "box": [x, -300, a, 50], "layer": "构造", "lw": 0.13})
                e.append({"type": "hatch", "pattern": "earth", "box": [x, -300, a, 0], "layer": "填充", "material": "种植土"})
                e.append({"type": "hatch", "pattern": "grass_section", "box": [x, 0, a, 60], "layer": "绿化", "tag": "lawn"})
            if key == "bed":
                hb = Y["bed"]["h"]
                e.append({"type": "rect", "box": [b - 240, -300, b, hb], "layer": "构造", "lw": 0.5})
                e.append({"type": "hatch", "pattern": "ansi", "box": [b - 240, -300, b, hb], "layer": "填充", "material": "砖砌体"})
                e.append({"type": "hatch", "pattern": "earth", "box": [a, -300, b - 240, hb - 100], "layer": "填充", "material": "种植土"})
                e.append({"type": "hatch", "pattern": "grass_section", "box": [a, hb - 100, b - 240, hb - 40], "layer": "绿化"})
            elif key in ("path", "drive"):
                pv = Y[key]["paving"]
                lay = PAVING[pv][2]
                tot = sum(l[1] for l in lay[:-1])
                e.append({"type": "rect", "box": [a, -tot, b, 0], "layer": "构造", "lw": 0.5, "tag": "paving_section"})
                e.append({"type": "hatch", "pattern": "concrete", "box": [a, -tot, b, -lay[0][1]], "layer": "填充", "material": "混凝土垫层"})
                e.append({"type": "hatch", "pattern": "tile_section", "box": [a, -lay[0][1], b, 0], "layer": "填充"})
                for cx in ((a - 100, a),) + (((b, b + 100),) if key == "path" else ()):
                    e.append({"type": "rect", "box": [cx[0], -300, cx[1], 0], "layer": "构造", "lw": 0.35})
            x = max(x, b)
        e.append({"type": "line", "a": [t, 0], "b": [L - t, 0], "layer": "构造", "lw": 0.18, "ls": "dashed"})
        for a, b, key in spans:
            name = {"bed": "花池", "path": "园路"}.get(key) or ("停车位" if Y["drive"].get("parking") else "车道")
            e.append({"type": "text", "at": [(a + b) / 2, Y["wall"]["h"] * 0.55 + (Y["bed"]["h"] if key == "bed" else 0)], "text": name, "h": 3.0})
        gx = [x for x in (lz[0], lz[2]) ]
        e.append({"type": "text", "at": [(spans[0][1] + (spans[1][0] if len(spans) > 1 else L - t)) / 2 if spans else L / 2, 600], "text": "草坪", "h": 3.0})
        e.append({"type": "text", "at": [t / 2, Y["wall"]["h"] + 350], "text": Y["wall"]["kind"], "h": 2.5})
        ch = sorted({0, t, L - t, L} | {v for a, b, k in spans for v in (a, b)})
        views.append({"title": "A-A 剖面图（横穿院子）", "scale": 50 if L <= 14000 else 100, "entities": e,
                      "dims": [{"chain": ch, "axis": "x", "base": -900, "offset": -6}]})
        # build-ups per paving type at 1:20
        seen = []
        for key, name in (("drive", "车道" if not (Y.get("drive") or {}).get("parking") else "停车位"), ("patio", "房前平台"), ("path", "园路")):
            if not Z.get(key):
                continue
            pv = (Y.get(key) or {}).get("paving") or Y["patio"]["paving"]
            lay = PAVING[pv][2]
            e = self._buildup(0, 1000, lay, title=f"{name}做法（通用做法，待确认）")
            if key != "patio":
                e.append({"type": "rect", "box": [-100, -300, 0, 0], "layer": "构造", "lw": 0.5})
                e.append({"type": "hatch", "pattern": "stone", "box": [-100, -300, 0, 0], "layer": "填充"})
                e.append({"type": "poly", "points": [[-100, -300], [-250, -300], [-100, -150]], "closed": True, "layer": "构造", "lw": 0.25})
                e.append({"type": "hatch", "pattern": "grass_section", "box": [-700, 0, -100, 50], "layer": "绿化"})
                e.append({"type": "hatch", "pattern": "earth", "points": [[-700, -300], [-250, -300], [-100, -150], [-100, 0], [-700, 0]], "layer": "填充",
                          "material": "种植土"})
            tot = sum(l[1] for l in lay)
            dims = [{"chain": [-sum(l[1] for l in lay[:i]) for i in range(len(lay), -1, -1)], "axis": "y", "base": 1000, "offset": 6}]
            views.append({"title": f"{name}铺装做法", "scale": 20, "entities": e, "dims": dims})
        return {"views": views,
                "notes": ["铺装基层为通用做法（用户/报价未指定），施工前确认；车道按小型车荷载。",
                          "透水铺装：透水砖、找平层、基层均须透水，不得用水泥砂浆找平；基层下素土压实度≥0.93。",
                          "园路、车道两侧路缘石后背浇 C15 混凝土靠背。", "剖切位置：A-A 横穿院子（草坪中部）。"]}

    def sheet_detail(self):
        Y = self.Y
        views = []
        # curb
        e = [{"type": "rect", "box": [0, -300, 100, 0], "layer": "构造", "lw": 0.5, "tag": "curb_detail"},
             {"type": "hatch", "pattern": "stone", "box": [0, -300, 100, 0], "layer": "填充"},
             {"type": "poly", "points": [[0, -300], [-150, -300], [0, -150]], "closed": True, "layer": "构造", "lw": 0.25},
             {"type": "hatch", "pattern": "concrete", "points": [[0, -300], [-150, -300], [0, -150]], "layer": "填充", "material": "C15混凝土靠背"},
             {"type": "rect", "box": [-150, -400, 250, -300], "layer": "构造", "lw": 0.35},
             {"type": "hatch", "pattern": "concrete", "box": [-150, -400, 250, -300], "layer": "填充", "material": "C15混凝土垫层"},
             {"type": "hatch", "pattern": "earth", "box": [-500, -550, 600, -400], "layer": "填充", "material": "素土夯实"},
             {"type": "hatch", "pattern": "grass_section", "box": [-500, -50, -150, 0], "layer": "绿化"},
             {"type": "hatch", "pattern": "earth", "box": [-500, -300, -150, -50], "layer": "填充", "material": "种植土"},
             {"type": "hatch", "pattern": "tile_section", "box": [100, -60, 600, 0], "layer": "填充"},
             {"type": "hatch", "pattern": "mortar", "box": [100, -90, 600, -60], "layer": "填充"},
             {"type": "hatch", "pattern": "concrete", "box": [100, -240, 600, -90], "layer": "填充", "material": "透水混凝土"}]
        e += [_lab([50, -150], "花岗岩平缘石", 2.5, "up", spec="100×300×500，倒角 10"),
              _lab([-60, -260], "C15混凝土靠背", 2.5, "left"), _lab([300, -30], "铺装面层", 2.5, "up"),
              _lab([-300, -20], "草坪", 2.5, "up"), _lab([100, -350], "100厚C15混凝土垫层", 2.5, "down")]
        views.append({"title": "路缘石大样", "scale": 10, "entities": e,
                      "dims": [{"chain": [0, 100], "axis": "x", "base": -550, "offset": -5}, {"chain": [-400, -300, 0], "axis": "y", "base": 600, "offset": 6}]})
        B = Y.get("bed")
        if B:
            h = B["h"]
            e = [{"type": "rect", "box": [0, -500, 240, h - 30], "layer": "构造", "lw": 0.5, "tag": "bed_detail"},
                 {"type": "hatch", "pattern": "ansi", "box": [0, -500, 240, h - 30], "layer": "填充", "material": "砖砌体"},
                 {"type": "rect", "box": [-30, h - 30, 270, h], "layer": "构造", "lw": 0.5},
                 {"type": "hatch", "pattern": "stone", "box": [-30, h - 30, 270, h], "layer": "填充"},
                 {"type": "rect", "box": [-100, -600, 340, -500], "layer": "构造", "lw": 0.35},
                 {"type": "hatch", "pattern": "concrete", "box": [-100, -600, 340, -500], "layer": "填充", "material": "C15混凝土垫层"},
                 {"type": "hatch", "pattern": "earth", "box": [-700, -500, 0, h - 100], "layer": "填充", "material": "种植土"},
                 {"type": "hatch", "pattern": "grass_section", "box": [-700, h - 100, 0, h - 50], "layer": "绿化"},
                 {"type": "hatch", "pattern": "gravel", "box": [-700, -500, 0, -350], "layer": "填充", "material": "碎石排水层"},
                 {"type": "rect", "box": [240, -60, 800, 0], "layer": "构造", "lw": 0.25},
                 {"type": "hatch", "pattern": "tile_section", "box": [240, -60, 800, 0], "layer": "填充"},
                 {"type": "hatch", "pattern": "earth", "box": [240, -700, 800, -60], "holes": [[240, -600, 340, -500]], "layer": "填充", "material": "素土夯实"},
                 {"type": "circle", "c": [120, -250], "r": 25, "layer": "构造", "lw": 0.35}]
            e += [_lab([120, h - 15], "30厚花岗岩压顶", 2.5, "up", spec="宽 300，外挑 30"),
                  _lab([180, h * 0.4], "240 砖砌池壁", 2.5, "right", spec="MU10 砖，M7.5 砂浆，外贴文化石 / 真石漆"),
                  _lab([-350, h * 0.3], "种植土", 2.5, "left"), _lab([-350, -420], "150厚碎石排水层＋土工布", 2.5, "left"),
                  _lab([120, -250], "Φ50 排水孔 @1500", 2.5, "right")]
            views.append({"title": "花池剖面大样", "scale": 20, "entities": e,
                          "dims": [{"chain": [-600, -500, 0, h], "axis": "y", "base": 800, "offset": 8}, {"chain": [0, 240], "axis": "x", "base": -600, "offset": -6}]})
        Wl = Y["wall"]
        h, t = Wl["h"], Wl["t"]
        e = [{"type": "rect", "box": [0, -600, t, h - 30], "layer": "构造", "lw": 0.5, "tag": "wall_detail"},
             {"type": "hatch", "pattern": "ansi", "box": [0, -300, t, h - 30], "layer": "填充", "material": "砖砌体"},
             {"type": "rect", "box": [0, -300, t, -60], "layer": "构造", "lw": 0.35},
             {"type": "hatch", "pattern": "concrete", "box": [0, -600, t, -300], "layer": "填充", "material": "钢筋混凝土地圈梁"},
             {"type": "rect", "box": [-180, -900, t + 180, -600], "layer": "构造", "lw": 0.5},
             {"type": "hatch", "pattern": "concrete", "box": [-180, -900, t + 180, -600], "layer": "填充", "material": "C20混凝土条形基础"},
             {"type": "rect", "box": [-280, -1000, t + 280, -900], "layer": "构造", "lw": 0.35},
             {"type": "hatch", "pattern": "concrete", "box": [-280, -1000, t + 280, -900], "layer": "填充", "material": "C15混凝土垫层"},
             {"type": "rect", "box": [-30, h - 30, t + 30, h], "layer": "构造", "lw": 0.5},
             {"type": "hatch", "pattern": "stone", "box": [-30, h - 30, t + 30, h], "layer": "填充"},
             {"type": "rect", "box": [-20, -60, 0, h - 30], "layer": "构造", "lw": 0.18, "fill": 0.2},
             {"type": "rect", "box": [t, -60, t + 20, h - 30], "layer": "构造", "lw": 0.18, "fill": 0.2},
             {"type": "line", "a": [-700, 0], "b": [0, 0], "layer": "构造", "lw": 0.7},
             {"type": "line", "a": [t, 0], "b": [t + 700, 0], "layer": "构造", "lw": 0.7},
             {"type": "hatch", "pattern": "earth", "box": [-700, -1100, t + 700, 0], "holes": [[-280, -1000, t + 280, 0]], "layer": "填充", "material": "素土夯实"}]
        e += [_lab([t / 2, h - 15], "30厚花岗岩压顶", 2.5, "up", spec=f"宽 {t + 60}，内高外低"),
              _lab([t + 10, h * 0.5], f"墙面{Wl['finish']}", 2.5, "right", spec="15厚1:3水泥砂浆找平＋面层"),
              _lab([t / 2, h * 0.25], f"{t} 砖墙", 2.5, "left", spec="MU10 砖，M7.5 砂浆，构造柱 @≤3000"),
              _lab([t / 2, -450], "地圈梁 240×300", 2.5, "right", spec="4Φ12，Φ6@200"),
              _lab([t + 100, -750], "C20 条形基础 600×300", 2.5, "right"),
              _lab([-100, -950], "100厚C15垫层", 2.5, "left")]
        views.append({"title": f"{Wl['kind']}剖面大样", "scale": 20, "entities": e,
                      "dims": [{"chain": [-1000, -900, -600, -300, 0, h], "axis": "y", "base": -700, "offset": -6},
                               {"chain": [-280, -180, 0, t, t + 180, t + 280], "axis": "x", "base": -1100, "offset": -6}]})
        return {"views": views,
                "notes": ["路缘石、压顶石材为花岗岩（火烧面），六面防护。",
                          f"{Wl['kind']}每隔≤3000 设 240×240 构造柱（4Φ12，Φ6@200），每 10～12m 设伸缩缝 20 宽。",
                          "花池内侧做 JS 防水涂料两遍，底部碎石排水层，排水孔接院内排水。" if B else "围墙基础持力层须为原状土，遇回填土须换填。",
                          "大样为通用做法（用户/报价未指定），施工前确认。"]}

    def sheet_drain(self):
        Y = self.Y
        w = Y["drain"]["w"]
        tw = 100
        dep = 250
        e = [{"type": "poly", "points": [[-tw, 0], [-tw, -dep - 150], [w + tw, -dep - 150], [w + tw, 0]], "layer": "构造", "lw": 0.5, "tag": "drain_detail"},
             {"type": "hatch", "pattern": "concrete", "points": [[-tw, -30], [-tw, -dep - 150], [w + tw, -dep - 150], [w + tw, -30], [w, -30], [w, -dep], [0, -dep], [0, -30]],
              "layer": "填充", "material": "C20混凝土包封"},
             {"type": "poly", "points": [[0, -25], [0, -dep + 40], [w / 2, -dep], [w, -dep + 40], [w, -25]], "layer": "构造", "lw": 0.5},
             {"type": "rect", "box": [-5, -25, w + 5, 0], "layer": "构造", "lw": 0.35}]
        for k in range(1, 8):
            e.append({"type": "line", "a": [k * w / 8, -25], "b": [k * w / 8, 0], "layer": "构造", "lw": 0.18})
        lay = PAVING[Y["drive"]["paving"] if Y.get("drive") else Y["patio"]["paving"]][2]
        z = 0
        for txt, th, pat, matl in lay:
            for x0, x1 in ((-tw - 600, -tw), (w + tw, w + tw + 600)):
                if z - th < -dep - 150 - 200 and pat == "earth":
                    continue
                e.append({"type": "hatch", "pattern": "tile_section" if pat == "solid" else pat, "box": [x0, z - th, x1, z], "layer": "填充", "material": matl})
                e.append({"type": "line", "a": [x0, z - th], "b": [x1, z - th], "layer": "构造", "lw": 0.13})
            z -= th
        e.append({"type": "hatch", "pattern": "earth", "box": [-tw - 600, -dep - 450, w + tw + 600, max(z, -dep - 150)], "holes": [[-tw, -dep - 150, w + tw, 0]],
                  "layer": "填充", "material": "素土夯实"})
        e += [_lab([w / 2, -12], "镀锌钢缝隙盖板", 2.5, "up", spec="承载 C250（车行）"),
              _lab([w * 0.8, -dep + 60], "成品树脂混凝土排水沟", 2.5, "right", spec=f"内宽 {w}，沟底 0.5% 坡向雨水口"),
              _lab([-tw / 2, -dep], "C20混凝土包封 100厚", 2.5, "left"),
              {"type": "layers", "at": [w + tw + 300, -5], "items": [l[0] for l in lay], "h": 2.5, "title": "两侧铺装做法（通用做法）", "side": "right"}]
        dims = [{"chain": [-tw, 0, w, w + tw], "axis": "x", "base": -dep - 450, "offset": -6},
                {"chain": [-dep - 150, -dep, 0], "axis": "y", "base": -tw - 600, "offset": -6}]
        v1 = {"title": "线性排水沟剖面大样", "scale": 10, "entities": e, "dims": dims}
        # rainwater pit
        e = [{"type": "rect", "box": [0, -800, 640, 0], "layer": "构造", "lw": 0.5},
             {"type": "rect", "box": [120, -680, 520, -30], "layer": "构造", "lw": 0.35},
             {"type": "hatch", "pattern": "ansi", "box": [0, -680, 120, 0], "layer": "填充", "material": "砖砌体"},
             {"type": "hatch", "pattern": "ansi", "box": [520, -680, 640, 0], "layer": "填充", "material": "砖砌体"},
             {"type": "hatch", "pattern": "concrete", "box": [0, -800, 640, -680], "layer": "填充", "material": "C20混凝土底板"},
             {"type": "rect", "box": [100, -30, 540, 0], "layer": "构造", "lw": 0.5, "fill": 0.3},
             {"type": "circle", "c": [580, -480], "r": 80, "layer": "排水", "lw": 0.35},
             {"type": "line", "a": [640, -400], "b": [1100, -420], "layer": "排水", "lw": 0.5},
             {"type": "line", "a": [640, -560], "b": [1100, -580], "layer": "排水", "lw": 0.5},
             {"type": "hatch", "pattern": "earth", "box": [-400, -900, 1100, 0], "holes": [[0, -800, 640, 0], [640, -580, 1100, -400]], "layer": "填充", "material": "素土夯实"}]
        e += [_lab([320, -15], "铸铁箅子 400×400", 2.5, "up"), _lab([60, -350], "120 砖砌井壁，内抹 20 厚防水砂浆", 2.5, "left"),
              _lab([900, -490], "DN150 UPVC 出水管 i≥1%", 2.5, "down"), _lab([320, -740], "100厚C20底板，沉泥 300", 2.5, "down")]
        v2 = {"title": "雨水口剖面大样", "scale": 20, "entities": e,
              "dims": [{"chain": [-800, -680, 0], "axis": "y", "base": -400, "offset": -6}, {"chain": [0, 120, 520, 640], "axis": "x", "base": -900, "offset": -6}]}
        return {"views": [v1, v2],
                "notes": [f"线性排水沟内宽 {w}，盖板顶低于铺装面 3～5，车行段盖板承载等级≥C250。",
                          "排水沟沟底纵坡 0.5% 坡向雨水口，与雨水口用 DN150 管连接；雨水口出水管接市政雨水井。",
                          "节点为通用做法，排水沟规格、出水位置待确认。"]}
