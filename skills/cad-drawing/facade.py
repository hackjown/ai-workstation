#!/usr/bin/env python3
"""facade: 外立面及门头装修施工图, drawn parametrically from the brief (v3.9.98).

Model (site["facade"], model mm): W frontage, floors + storey heights H[i], parapet, outdoor drop (室外地坪), finish
zones [{name, material, z0, z1}], openings [{mark, kind door|window, type, w, h, sill, x, floor, frame, glass}],
canopy {x0, x1, proj, z0, z1, material, support 悬挑|拉杆}, sign {x0, x1, z0, z1, material, text, light}, steps {n,
riser, tread, w}, ramp, demolition [..]. Elevation coordinates: x along the frontage (0 = left end), z up from ±0.000
(室内地坪). Plan coordinates: x the same, y outward from the outer face of the existing wall (y < 0 is inside).
Section 1-1 (through the door): y outward, z up.

Every value the user did not give is a default listed as 待确认 (unknown with assumption) like the site pipeline.
"""
from __future__ import annotations

import math
import re

from exterior import NUM, UNIT, clean, cnum, dims_in, length_after, mm, r2, window

# ============================================================================================ materials

MATERIALS = [  # canonical name, regex, spec, elevation hatch (pattern, size), section thickness (finish build-up), unit spec
    ("石材干挂", r"石材干挂|干挂石材|干挂花岗岩|花岗岩干挂|石材|花岗岩|大理石|干挂", "30厚芝麻灰花岗岩（火烧面）600×1200，不锈钢挂件＋镀锌角钢龙骨",
     ("tile", [1200, 600]), 110),
    ("铝板", r"铝单板|铝板|氟碳铝板", "2.5厚氟碳喷涂铝单板 1200×2400，镀锌方管龙骨", ("tile", [1200, 2400]), 80),
    ("铝塑板", r"铝塑板", "4厚铝塑复合板（外墙专用，0.5铝皮）1220×2440，镀锌方管龙骨", ("tile", [1220, 2440]), 70),
    ("玻璃幕墙", r"玻璃幕墙|幕墙", "6+12A+6 Low-E 中空钢化玻璃，铝合金框架明框幕墙，分格 1500", ("tile", [1500, 1800]), 150),
    ("外墙砖", r"外墙砖|面砖|劈开砖|文化砖|外墙瓷砖", "45×95 外墙通体砖，专用粘结剂薄贴，5宽勾缝（图示分格示意）", ("tile", [300, 100]), 30),
    ("真石漆", r"真石漆|仿石漆|岩片漆", "真石漆（仿花岗岩色）＋抗碱封闭底漆＋抗裂腻子，水平分格缝 20宽", ("mortar", None), 20),
    ("外墙涂料", r"外墙涂料|氟碳漆|质感涂料|弹性涂料|外墙漆|涂料", "外墙弹性涂料两遍＋抗碱底漆＋耐水腻子", ("mortar", None), 15),
]
MAT_RE = "|".join(m[1] for m in MATERIALS)


def material_of(word: str) -> str | None:
    for name, pat, *_ in MATERIALS:
        if re.fullmatch(pat, word or "") or re.search(pat, word or ""):
            return name
    return None


def mat(name):
    for m in MATERIALS:
        if m[0] == name:
            return m
    return MATERIALS[5]


# ============================================================================================ parse

_EL_STOP = r"店招|招牌|灯箱|雨棚|雨篷|外墙|台阶|坡道|拆除|铲除|女儿墙|层高|[一二三四五]楼|[一二三四五]层|首层|橱窗|窗|门(?!头|面|脸|楣|店)"
_DOOR = re.compile(r"(玻璃地弹门|地弹簧玻璃门|地弹玻璃门|地弹门|地弹簧门|无框玻璃门|玻璃门|平开门|推拉门|卷帘门|自动感应门|感应门|自动门|大门)")
_WIN = re.compile(r"(落地橱窗|橱窗|落地窗|推拉窗|平开窗|固定窗|铝合金窗|断桥铝窗|塑钢窗|窗户|窗)")
_FLOOR_OF = re.compile(r"(一楼|一层|首层|底层|二楼|二层|三楼|三层|四楼|四层|楼上|上层)")


def _floor_no(s):
    m = None
    for m in _FLOOR_OF.finditer(s or ""):
        pass
    if not m:
        return None
    w = m.group(1)
    if w in ("首层", "底层"):
        return 1
    if w in ("楼上", "上层"):
        return 2
    return int(cnum(w[0]) or 1)


def _clause_start(t, i):
    return max([0] + [t.rfind(c, 0, i) + 1 for c in "，,。；;：:\n"])


def _quote(s):
    m = re.search(r"[‘'“\"「『]([^’'”\"」』]{1,24})[’'”\"」』]", s or "")
    return m.group(1).strip() if m else None


def parse(prompt: str):
    """the user's words -> (facade model with only the GIVEN values, facts)."""
    t = clean(prompt)
    F, facts = {"given": []}, []

    def fact(key, value, quote):
        facts.append({"key": f"facade.{key}", "value": value, "source": "用户文字", "quote": (quote or "")[:80], "kind": "given"})
        F["given"].append(key)

    # ---- frontage width
    for rx in (r"(?:门头|门面|门脸|面宽|外立面|立面|临街面|沿街面|建筑|店面|铺面|开间)(?:总)?(?:宽度|宽|长度|长|面宽)\s*(?:约|为|是|：|:)?\s*" + NUM + UNIT,
               r"(?:门头|门面|店面|立面|铺面)\s*(?:约|大约)?\s*" + NUM + UNIT + r"\s*宽",
               r"宽\s*(?:约|为)?\s*" + NUM + UNIT + r"\s*的?(?:门头|门面|店面|立面|铺面|商铺|门店)",
               r"(?:约|大约)?\s*" + NUM + r"\s*(米|m)\s*宽",
               r"面宽\s*(?:约|为|是|：|:)?\s*" + NUM + UNIT,
               r"(?:^|[，,。；;\s])(?:总)?宽(?:度)?\s*(?:约|为|是|：|:)?\s*" + NUM + UNIT):
        m = re.search(rx, t)
        if m and not re.search(r"店招|招牌|雨棚|雨篷|台阶|窗|门(?!头|面|脸)", t[max(0, m.start() - 6):m.start()]):
            F["W"] = round(mm(m.group(1), m.group(2)))
            fact("W", F["W"], m.group(0))
            break
    # ---- storeys
    fl = None
    m = re.search(r"(?:共|总共|有|为)?\s*([一二两三四五六\d])\s*层(?=楼|建筑|商铺|门面|店|高|的|临街|沿街|，|,|。|；|\s|$)", t)
    if m and not re.search(r"层高", t[m.end():m.end() + 2]):
        fl = int(cnum(m.group(1)) or 0)
    m2 = re.search(r"(单层|两层楼|二层楼|三层楼|(\d)\s*-?\s*storey)", t)
    if not fl and m2:
        fl = {"单层": 1, "两层楼": 2, "二层楼": 2, "三层楼": 3}.get(m2.group(1)) or int(m2.group(2) or 0) or None
    if fl:
        F["floors"] = fl
        fact("floors", fl, (m or m2).group(0))
    upper = [int(cnum(x) or 0) for x in re.findall(r"([二三四五])(?:楼|层)(?!高)", t)]
    if upper:
        F["floors_min"] = max(upper)
    # ---- storey heights
    hs = {}
    for m in re.finditer(r"(首层|一层|一楼|底层|二层|二楼|三层|三楼|标准层)?\s*层高\s*(?:为|约|是|：|:)?\s*" + NUM + UNIT, t):
        v = round(mm(m.group(2), m.group(3)))
        k = {"首层": 1, "一层": 1, "一楼": 1, "底层": 1, "二层": 2, "二楼": 2, "三层": 3, "三楼": 3}.get(m.group(1) or "", 0)
        hs[k] = v
        fact(f"storey_h{k or ''}", v, m.group(0))
    for m in re.finditer(r"层高[^。；]*", t):      # 层高一层4.2米，二层3.3米
        for m2 in re.finditer(r"(首层|一层|一楼|底层|二层|二楼|三层|三楼|四层|四楼)\s*(?:为|是)?\s*" + NUM + UNIT, m.group(0)):
            k = {"首层": 1, "底层": 1}.get(m2.group(1)) or int(cnum(m2.group(1)[0]) or 1)
            if k not in hs:
                hs[k] = round(mm(m2.group(2), m2.group(3)))
                fact(f"storey_h{k}", hs[k], m2.group(0))
    if hs:
        F["storey_h"] = hs
    v, m = length_after(t, r"女儿墙(?:高度|高)?")
    if v:
        F["parapet"] = v
        fact("parapet", v, m.group(0))
    # ---- sign (first, so its 铝板 / 发光字 do not become a wall finish)
    taken = []
    ms = re.search(r"(门头招牌|店招|招牌|灯箱招牌|门头字|广告牌)", t)
    if ms:
        seg = window(t, ms.start(), r"雨棚|雨篷|外墙|台阶|坡道|拆除|铲除|[一二三]楼|窗|门(?!头|面|脸)", 70)
        taken.append((ms.start(), ms.start() + len(seg)))
        S = {"given": True}
        d = dims_in(seg)
        if d:
            S["w"], S["h"] = d[0], d[1]
        else:
            v, _ = length_after(seg, r"高|高度")
            if v:
                S["h"] = v
            v, _ = length_after(seg, r"长|宽|通长")
            if v:
                S["w"] = v
        mats = re.findall(r"铝单板|铝板|铝塑板|亚克力|发光字|灯箱|不锈钢|LED|冲孔板|吸塑", seg)
        if mats:
            S["material_words"] = list(dict.fromkeys(mats))
        txt = _quote(seg) or _quote(t)
        if txt:
            S["text"] = txt
        if re.search(r"发光|灯箱|LED|亮", seg):
            S["light"] = True
        if "通长" in seg:
            S["full"] = True
        F["sign"] = S
        fact("sign", {k: v for k, v in S.items() if k != "given"}, seg)
    # ---- canopy
    mc = re.search(r"雨棚|雨篷", t)
    if mc:
        b0 = _clause_start(t, mc.start())
        w_ = window(t, mc.start(), r"店招|招牌|外墙|台阶|坡道|拆除|铲除|窗|[一二三]楼", 60)
        seg = t[b0:mc.start()] + w_
        taken.append((b0, mc.start() + len(w_)))
        C = {"given": True}
        v, mm_ = length_after(seg, r"出挑|挑出|悬挑|外挑|进深|伸出|挑")
        if v:
            C["proj"] = v
        d = dims_in(seg)
        if d and not v:
            C["w"], C["proj"] = d[0], d[1]
        elif d:
            C["w"] = d[0] if d[0] != v else d[1]
        if re.search(r"铝板|铝单板", seg):
            C["material"] = "铝板"
        elif re.search(r"阳光板|PC板", seg):
            C["material"] = "阳光板"
        elif re.search(r"玻璃", seg):
            C["material"] = "钢结构玻璃"
        if re.search(r"拉杆|斜拉|拉索", seg):
            C["support"] = "拉杆"
        elif re.search(r"悬挑|挑梁", seg):
            C["support"] = "悬挑"
        if "通长" in seg:
            C["full"] = True
        F["canopy"] = C
        fact("canopy", {k: v for k, v in C.items() if k != "given"}, seg)
    # ---- doors
    doors = []
    for m in _DOOR.finditer(t):
        if any(a <= m.start() < b for a, b in taken) and not re.search(r"门", t[m.start():m.start() + 1]):
            continue
        b0 = _clause_start(t, m.start())
        pre = t[b0:m.start()]
        seg = window(t, m.end(), r"店招|招牌|雨棚|雨篷|外墙|台阶|拆除|窗|[一二三]楼", 40)
        if re.search(r"拆除|铲除|原", pre[-4:]):
            continue
        D = {"type": _door_type(m.group(1))}
        d = dims_in(seg) or dims_in(pre)
        if d:
            D["w"], D["h"] = d[0], d[1]
        fn = _floor_no(pre)
        D["floor"] = fn or 1
        pos = re.search(r"中间|居中|正中|左侧|左边|右侧|右边", pre + seg)
        if pos:
            D["pos"] = {"中间": "c", "居中": "c", "正中": "c", "左侧": "l", "左边": "l", "右侧": "r", "右边": "r"}[pos.group(0)]
        if any(x["type"] == D["type"] for x in doors):
            continue
        doors.append(D)
        fact(f"door{len(doors)}", D, pre + m.group(1) + seg)
    if doors:
        F["doors"] = doors
    # ---- windows
    wins = []
    for m in _WIN.finditer(t):
        if any(a <= m.start() < b for a, b in taken):
            continue
        b0 = _clause_start(t, m.start())
        pre = t[b0:m.start()]
        if re.search(r"拆除|铲除|原", pre[-4:]) or (m.group(1) == "窗" and re.search(r"[橱推平固落]$", pre)):
            continue
        seg = window(t, m.end(), r"店招|招牌|雨棚|雨篷|外墙|台阶|拆除|门(?!头|面)|[一二三]楼", 40)
        typ = m.group(1)
        Wn = {"type": "橱窗" if "橱窗" in typ or "落地" in typ else ("平开窗" if "平开" in typ else ("固定窗" if "固定" in typ else "推拉窗"))}
        d = dims_in(seg) or dims_in(pre)
        if d:
            Wn["w"], Wn["h"] = d[0], d[1]
        c = re.search(r"(\d+|[一二两三四五六七八九十]+)\s*(樘|扇|个)", seg + pre)
        if c:
            Wn["n"] = int(cnum(c.group(1)) or 1)
        fn = _floor_no(pre) or _floor_no(seg[:4])
        Wn["floor"] = fn or (1 if Wn["type"] == "橱窗" else 2)
        if any(x["floor"] == Wn["floor"] and x["type"] == Wn["type"] for x in wins):
            continue
        wins.append(Wn)
        fact(f"window{len(wins)}", Wn, pre + m.group(1) + seg)
    if wins:
        F["windows"] = wins
    # ---- finish zones (sign / canopy / demolition clauses removed first)
    t2 = list(t)
    for a, b in taken:
        for i in range(a, min(b, len(t2))):
            t2[i] = " "
    t2 = "".join(t2)
    for m in re.finditer(r"[^，。；]*(?:拆除|铲除|拆掉|剔除)[^，。；]*", t2):
        t2 = t2[:m.start()] + " " * (m.end() - m.start()) + t2[m.end():]
    zones = {}
    for side, rx in (("lower", r"(下部|下面|底部|勒脚|一层|一楼|首层|底层)[^，。；、]{0,8}?(" + MAT_RE + ")"),
                     ("upper", r"(上部|上面|顶部|二层及以上|二层以上|二楼及以上|二楼以上|二层|二楼|楼上|上层|其余|其他)[^，。；、]{0,8}?(" + MAT_RE + ")")):
        m = re.search(rx, t2)
        if m:
            zones[side] = material_of(m.group(2))
            fact(f"zone_{side}", zones[side], m.group(0))
    if not zones:
        m = re.search(r"(?:外墙|外立面|立面|墙面)[^，。；]{0,8}?(" + MAT_RE + ")", t2) or re.search(MAT_RE, t2)
        if m:
            zones["all"] = material_of(m.group(m.lastindex or 0) if m.lastindex else m.group(0))
            fact("zone_all", zones["all"], m.group(0))
    if zones:
        F["zones_given"] = zones
    # ---- steps / ramp
    m = re.search(r"(\d+|[一二两三四五])\s*(?:步|级)\s*台阶", t)
    if m:
        F["steps"] = {"n": int(cnum(m.group(1)) or 1)}
        fact("steps", F["steps"], m.group(0))
    elif re.search(r"台阶|踏步", t):
        F["steps"] = {}
    if re.search(r"坡道|无障碍", t):
        F["ramp"] = {}
        v, _ = length_after(t[t.find("坡道"):] if "坡道" in t else "", r"坡道宽|宽")
        if v:
            F["ramp"]["w"] = v
    # ---- demolition
    demo = []
    for m in re.finditer(r"[^，。；]*(?:拆除|铲除|拆掉|剔除)[^，。；]*", t):
        s = m.group(0)
        for key, rx in (("sign", r"招牌|店招|灯箱|广告"), ("canopy", r"雨棚|雨篷"), ("wall", r"外墙|饰面|面砖|瓷砖|涂料|墙砖|马赛克|石材"),
                        ("openings", r"门窗|卷帘|窗|门(?!头)")):
            if re.search(rx, s) and key not in demo:
                demo.append(key)
    if demo:
        F["demolition"] = demo
        fact("demolition", demo, "；".join(re.findall(r"[^，。；]*(?:拆除|铲除|拆掉)[^，。；]*", t))[:80])
    F["renovation"] = bool(re.search(r"改造|翻新|更换|拆除|铲除|旧", t))
    name = re.search(r"(?:工程名称|项目名称|项目|工程)[：:]\s*([^，。；\n]{2,20})", t)
    sign_txt = (F.get("sign") or {}).get("text")
    F["project"] = (name.group(1).strip() if name else ((sign_txt + "门头及外立面") if sign_txt else "门头及外立面"))
    if not F["project"].endswith(("工程", "项目")):
        F["project"] += "改造工程" if F["renovation"] else "装修工程"
    return F, facts


def _door_type(w):
    if "卷帘" in w:
        return "卷帘门"
    if "自动" in w or "感应" in w:
        return "自动感应门"
    if "推拉" in w:
        return "推拉门"
    if "平开" in w:
        return "平开门"
    return "地弹簧玻璃门"


# ============================================================================================ defaults

def defaults(F: dict, unknown, derived, conflicts, site=None) -> None:
    """every number the sheets need; what the user did not give is an assumption (待确认)."""
    g = set(F.get("given") or [])
    if not F.get("W"):
        unknown("facade.W", "门头宽度", "门头 / 外立面的宽度（面宽）是多少米？", "无法出图（先按 8m 示意）", blocking=True)
        F["W"] = 8000
    W = F["W"]
    n = F.get("floors") or F.get("floors_min") or 1
    if F.get("floors_min") and F["floors_min"] > n:
        n = F["floors_min"]
    F["floors"] = n
    hs = F.get("storey_h") or {}
    H = [hs.get(i + 1) or hs.get(0) or (3600 if i else hs.get(0) or 3600) for i in range(n)]
    F["H"] = H
    if "floors" not in g:
        unknown("facade.floors", "层数", "建筑共几层？", f"按 {n} 层出图（文字中提到的楼层）")
    miss = [i + 1 for i in range(n) if hs and not (hs.get(i + 1) or hs.get(0))]
    if miss:
        unknown("facade.storey_h", "层高", f"第 {'、'.join(map(str, miss))} 层层高是多少？", f"未给出的楼层层高按 3600，屋面结构标高 +{sum(H) / 1000:.3f}")
    if not hs:
        unknown("facade.storey_h", "层高", "各层层高是多少？", f"各层层高 {H[0]}（常用商铺层高），屋面结构标高 +{sum(H) / 1000:.3f}")
    F.setdefault("parapet", 900)
    if "parapet" not in g:
        unknown("facade.parapet", "女儿墙", "女儿墙高度？", f"女儿墙高 {F['parapet']}（屋面以上），顶部做 30厚石材/铝板压顶")
    F.setdefault("wall_t", 240)
    st = F.get("steps")
    if st is not None:
        st.setdefault("n", 1); st.setdefault("riser", 150); st.setdefault("tread", 350)
        F["drop"] = st["n"] * st["riser"]
    else:
        F["drop"] = 150
    unknown("facade.levels", "标高", "室内外地坪高差多少？", f"±0.000 为室内地坪，室外地坪 -{F['drop'] / 1000:.3f}"
            + (f"（{st['n']} 步台阶，踏步高 {st['riser']}、宽 {st['tread']}）" if st is not None else "（门口设 150 高门槛石）"))
    unknown("facade.wall", "原墙体", "现状外墙是什么墙体、多厚？有没有梁柱位置图？",
            f"现状外墙按 {F['wall_t']} 厚砌体墙＋钢筋混凝土圈梁/楼板考虑，龙骨锚固点须打在梁、柱或实心砌块上，现场复核")
    # ---- doors
    doors = [dict(d) for d in F.get("doors") or []]
    if not any(d.get("floor", 1) == 1 and d["type"] != "卷帘门" for d in doors):
        doors.insert(0, {"type": "地弹簧玻璃门", "floor": 1})
        unknown("facade.door", "入口门", "一楼入口门的形式和尺寸？", "一楼居中设地弹簧玻璃门 1800×2700（12厚钢化玻璃，不锈钢门夹）")
    main = next(d for d in doors if d.get("floor", 1) == 1 and d["type"] != "卷帘门")
    main.setdefault("w", 1800); main.setdefault("h", 2700); main.setdefault("pos", "c")
    if "w" not in (F.get("doors") or [{}])[0] and F.get("doors"):
        unknown("facade.door_size", "入口门尺寸", "入口门洞口尺寸？", f"{main['type']} {main['w']}×{main['h']}")
    for d in doors:
        d.setdefault("w", main["w"]); d.setdefault("h", main["h"]); d.setdefault("floor", 1); d.setdefault("pos", "c")
        d["sill"] = 0
        d["frame"] = "不锈钢包边＋地弹簧，12厚钢化玻璃" if d["type"] == "地弹簧玻璃门" else (
            "铝合金卷帘，电动卷轴，导轨" if d["type"] == "卷帘门" else "铝合金框，钢化玻璃")
    roll = next((d for d in doors if d["type"] == "卷帘门"), None)
    if roll and roll is not main:
        roll["w"], roll["h"], roll["pos"] = main["w"], main["h"], main["pos"]
        roll["over"] = True      # in front of the glass door, same opening
    F["doors"] = doors
    x_door = {"c": (W - main["w"]) / 2, "l": 600, "r": W - 600 - main["w"]}.get(main["pos"], (W - main["w"]) / 2)
    main["x"] = round(x_door)
    if roll and roll is not main:
        roll["x"] = main["x"]
    # ---- windows
    wins = [dict(w) for w in F.get("windows") or []]
    has_shop = any(w["floor"] == 1 for w in wins)
    if not has_shop and W - main["w"] >= 3800:
        wins.append({"type": "橱窗", "floor": 1, "auto": True})
        unknown("facade.shopwindow", "一层橱窗", "一楼门两侧是落地橱窗还是实墙？", "门两侧设固定玻璃橱窗，窗台高 300（石材窗台），窗顶与门顶齐平")
    if n >= 2 and not any(w["floor"] >= 2 for w in wins):
        wins.append({"type": "推拉窗", "floor": 2, "auto": True})
        unknown("facade.window", "二层窗", "二楼以上窗的形式、尺寸、樘数？", "每层按 1500×1500 铝合金推拉窗、窗台高 900，沿面宽均布（原洞口保留）")
    out = []
    pier, gap = 500, 400
    for w in wins:
        if w["floor"] == 1:
            avail = (main["x"] - pier - gap) if main["pos"] != "l" else 0
            avail_r = W - (main["x"] + main["w"]) - pier - gap
            w.setdefault("h", main["h"] - 300)
            w.setdefault("sill", 300)
            ww = w.get("w") or round(min(avail if main["pos"] == "c" else max(avail, avail_r), 3600) / 100) * 100
            w["w"] = ww
            xs = []
            if main["x"] - gap - ww >= pier - 1:
                xs.append(round(main["x"] - gap - ww))
            if W - (main["x"] + main["w"] + gap + ww) >= pier - 1:
                xs.append(round(main["x"] + main["w"] + gap))
            for k, x in enumerate(xs[: (w.get("n") or len(xs))]):
                out.append(dict(w, x=x, floor=1))
        else:
            w.setdefault("w", 1500); w.setdefault("h", 1500); w.setdefault("sill", 900)
            k = w.get("n") or max(1, int((W - 600) // 2400))
            floors = [w["floor"]] if w.get("n") and not w.get("auto") else list(range(2, n + 1))
            for f in floors:
                for i in range(k):
                    cx = W * (i + 0.5) / k
                    out.append(dict(w, x=round(cx - w["w"] / 2), floor=f))
    marks = {}
    for o in out:
        key = (o["type"], o["w"], o["h"])
        if key not in marks:
            marks[key] = f"C{len(marks) + 1}"
        o["mark"] = marks[key]
        o["kind"] = "window"
        o["frame"] = "铝合金框，6+12A+6 中空钢化玻璃" if o["type"] != "橱窗" else "铝合金框，12厚钢化玻璃（超白）"
    dmarks = {}
    for d in doors:
        key = (d["type"], d["w"], d["h"])
        if key not in dmarks:
            dmarks[key] = f"M{len(dmarks) + 1}"
        d["mark"] = dmarks[key]
        d["kind"] = "door"
    F["openings"] = doors + out
    # ---- canopy
    C = F.get("canopy")
    if C is not None:
        C.setdefault("proj", 1200)
        C.setdefault("material", "钢结构玻璃")
        C.setdefault("support", "拉杆" if C["proj"] > 1500 else "悬挑")
        cw = C.get("w") or (W - 400 if C.get("full") else min(W - 400, main["w"] + 1200))
        C["w"] = round(cw)
        cx = main["x"] + main["w"] / 2
        C["x0"] = round(max(200, min(W - 200 - cw, cx - cw / 2)))
        C["x1"] = C["x0"] + C["w"]
        C["z0"] = main["h"] + 150
        C["z1"] = C["z0"] + 150
        unknown("facade.canopy", "雨棚", "雨棚的长度、出挑、标高和结构形式？",
                f"{C['material']}雨棚 {C['w']}×{C['proj']}（宽×出挑），底标高 +{C['z0'] / 1000:.3f}，"
                + ("□150×100×6 镀锌方钢悬挑主梁＋后置预埋板" if C["support"] == "悬挑" else "钢梁＋Φ20 不锈钢拉杆斜拉，锚于二层楼板梁")
                + "，12+1.52PVB+12 钢化夹胶玻璃（结构由厂家深化计算）")
    # ---- sign
    S = F.get("sign")
    if S is not None:
        sw = S.get("w") or (W if S.get("full") else W)
        if sw > W:
            conflicts.append({"key": "sign.w", "what": f"店招宽 {sw} 大于门头宽 {W}，按门头宽出图", "sources": ["用户文字"]})
            sw = W
        S["w"] = round(sw)
        S.setdefault("h", 1200)
        S["x0"] = round((W - S["w"]) / 2)
        S["x1"] = S["x0"] + S["w"]
        z0 = (C["z1"] + 150) if C is not None else main["h"] + 300
        S["z0"], S["z1"] = round(z0), round(z0 + S["h"])
        mw = S.get("material_words") or []
        S["material"] = ("铝单板底板＋亚克力发光字" if (("铝板" in mw or "铝单板" in mw) and ("发光字" in mw or "亚克力" in mw)) else
                         "灯箱（铝型材框＋UV 喷绘灯布）" if "灯箱" in mw else
                         "铝塑板底板＋亚克力字" if "铝塑板" in mw else
                         "铝单板底板＋不锈钢字" if "不锈钢" in mw else
                         "铝单板底板＋亚克力发光字")
        S.setdefault("text", "店招字样（待定）")
        S["light"] = bool(S.get("light") or "发光" in S["material"] or "灯箱" in S["material"])
        unknown("facade.sign", "店招", "店招尺寸、材质、字样、是否发光？",
                f"店招 {S['w']}×{S['h']}，{S['material']}，字样“{S['text']}”" + ("，LED 内光源" if S["light"] else "")
                + f"，底标高 +{S['z0'] / 1000:.3f}，50×50×4 镀锌方管龙骨后置锚栓固定（离墙 150）")
        if n >= 2:
            up = [o for o in F["openings"] if o.get("floor") == 2]
            need = S["z1"] + 150 - H[0]
            if up and up[0]["sill"] < need:
                for o in F["openings"]:
                    if o.get("floor", 1) >= 2:
                        o["sill"] = int(math.ceil(need / 50.0) * 50)
                unknown("facade.sill", "二层窗台", "二层窗台高度？", f"店招顶 +{S['z1'] / 1000:.3f} 与二层窗冲突，二层窗台按 {up[0]['sill']} 高（店招顶以上 150）")
    # ---- finish zones
    zg = F.get("zones_given") or {}
    top = sum(H) + F["parapet"]
    z_split = H[0] if n >= 2 else (S["z0"] if S else H[0])
    if "lower" in zg or "upper" in zg:
        lo = zg.get("lower") or zg.get("upper")
        up = zg.get("upper") or zg.get("lower")
        zones = [{"name": "lower", "material": lo, "z0": -F["drop"], "z1": z_split},
                 {"name": "upper", "material": up, "z0": z_split, "z1": top}]
        if "lower" not in zg or "upper" not in zg:
            unknown("facade.zones", "外墙分区", "外墙上下部分别做什么饰面？", f"下部 {lo}、上部 {up}")
    else:
        m = zg.get("all")
        if not m:
            m = "真石漆"
            unknown("facade.finish", "外墙饰面", "外墙做什么饰面（真石漆/涂料/外墙砖/石材/铝板）？", "外墙整体真石漆（仿石色），一层勒脚 600 高石材")
            zones = [{"name": "lower", "material": "石材干挂", "z0": -F["drop"], "z1": 600},
                     {"name": "upper", "material": m, "z0": 600, "z1": top}]
        else:
            zones = [{"name": "all", "material": m, "z0": -F["drop"], "z1": top}]
    for z in zones:
        if z["z1"] <= z["z0"]:
            continue
    F["zones"] = [z for z in zones if z["z1"] > z["z0"]]
    F["top"] = top
    unknown("facade.finish_spec", "饰面做法", "各饰面材料的规格、颜色、龙骨做法？",
            "；".join(f"{z['material']}：{mat(z['material'])[2]}" for z in F["zones"]) + "（通用做法，待确认，颜色以样板为准）")
    # ---- ramp
    if F.get("ramp") is not None:
        F["ramp"].setdefault("w", 1200)
        F["ramp"]["slope"] = 12
        unknown("facade.ramp", "坡道", "无障碍坡道的位置和宽度？", f"门口一侧设 {F['ramp']['w']} 宽无障碍坡道，坡度 1:12，防滑石材")
    # ---- demolition
    demo = F.get("demolition")
    if not demo and F.get("renovation"):
        demo = ["wall"] + (["sign"] if S is not None else []) + (["canopy"] if C is not None else [])
        unknown("facade.demolition", "拆除范围", "要拆除哪些现状（原招牌、原雨棚、原外墙饰面、原门窗）？",
                "铲除原外墙饰面至基层；拆除原店招、原雨棚；原门窗洞口保留，门窗按新做更换（待确认）")
    F["demolition"] = demo or []
    F["openings_existing"] = "原洞口保留（位置、尺寸以现场为准）"
    derived.append({"key": "facade.area", "value": r2(W * (top + F["drop"]) / 1e6), "calc": f"{W / 1000:g}×{(top + F['drop']) / 1000:g}"})


# ============================================================================================ quantities

def _overlap(a0, a1, b0, b1):
    return max(0.0, min(a1, b1) - max(a0, b0))


def zone_net(F, z):
    """zone area minus the openings and the sign that fall in it -> (net m², calc)."""
    W = F["W"]
    gross = W * (z["z1"] - z["z0"]) / 1e6
    ded, parts = 0.0, []
    for o in F["openings"]:
        if o.get("over"):
            continue
        zz0 = o["sill"] + (sum(F["H"][:o["floor"] - 1]) if o.get("floor", 1) > 1 else 0)
        a = o["w"] * _overlap(zz0, zz0 + o["h"], z["z0"], z["z1"]) / 1e6
        if a > 0:
            ded += a
            parts.append(f"{o['mark']}")
    S = F.get("sign")
    if S:
        a = S["w"] * _overlap(S["z0"], S["z1"], z["z0"], z["z1"]) / 1e6
        if a > 0:
            ded += a
            parts.append("店招")
    calc = f"{W / 1000:g}×{(z['z1'] - z['z0']) / 1000:g}" + (f"−{r2(ded):g}（{'、'.join(dict.fromkeys(parts))}）" if ded else "")
    return gross - ded, calc


def quantities(F: dict) -> list:
    rows = []

    def row(key, name, spec, unit, qty, calc):
        rows.append({"key": key, "name": name, "spec": spec, "unit": unit, "qty": r2(qty), "calc": calc})
    if not F.get("W") or not F.get("zones"):
        return rows
    W, top, drop = F["W"], F["top"], F["drop"]
    full = W * (top + drop) / 1e6
    demo = F.get("demolition") or []
    if "wall" in demo:
        net = sum(zone_net(F, z)[0] for z in F["zones"])
        row("demo_wall", "铲除原外墙饰面", "铲至基层，基层清理、界面处理，垃圾外运", "㎡", net, f"{W / 1000:g}×{(top + drop) / 1000:g}−门窗洞口")
    if "sign" in demo:
        row("demo_sign", "拆除原店招", "含龙骨、灯具拆除，垃圾外运", "项", 1, "1")
    if "canopy" in demo:
        row("demo_canopy", "拆除原雨棚", "含预埋件割除、墙面修补", "项", 1, "1")
    if "openings" in demo:
        row("demo_openings", "拆除原门窗", "含窗框、玻璃，洞口修整", "樘", len([o for o in F["openings"] if not o.get("over")]), "按新做门窗樘数")
    row("scaffold", "外墙双排脚手架", "含安全网，高度≤15m", "㎡", full, f"{W / 1000:g}×{(top + drop) / 1000:g}")
    seen = {}
    for z in F["zones"]:
        net, calc = zone_net(F, z)
        m = mat(z["material"])
        key = "wall_" + z["name"]
        if z["material"] in seen:
            r = seen[z["material"]]
            r["qty"] = r2(r["qty"] + net); r["calc"] += f"＋{calc}"
            continue
        row(key, f"外墙{z['material']}" if not z["material"].startswith("外墙") else z["material"], m[2], "㎡", net, calc)
        seen[z["material"]] = rows[-1]
    row("coping", "女儿墙压顶", "30厚花岗岩压顶，宽 300，内高外低", "m", W / 1000, f"{W / 1000:g}")
    by_mark = {}
    for o in F["openings"]:
        by_mark.setdefault(o["mark"], []).append(o)
    for mk in sorted(by_mark, key=lambda k: (k[0] != "M", k)):
        os_ = by_mark[mk]
        o = os_[0]
        a = o["w"] * o["h"] / 1e6
        row(f"open_{mk}", f"{mk} {o['type']}", f"{o['w']}×{o['h']}，{o['frame']}", "樘", len(os_), f"{len(os_)}")
        row(f"open_{mk}_a", f"{mk} 面积", f"洞口 {o['w']}×{o['h']}", "㎡", a * len(os_), f"{o['w'] / 1000:g}×{o['h'] / 1000:g}×{len(os_)}")
    C = F.get("canopy")
    if C:
        row("canopy", f"{C['material']}雨棚", f"{C['w']}×{C['proj']}，" + ("悬挑钢梁" if C["support"] == "悬挑" else "钢梁＋拉杆") + "，含预埋件、防腐防火涂装",
            "㎡", C["w"] * C["proj"] / 1e6, f"{C['w'] / 1000:g}×{C['proj'] / 1000:g}")
    S = F.get("sign")
    if S:
        row("sign", "店招", f"{S['w']}×{S['h']}，{S['material']}，镀锌方管龙骨", "㎡", S["w"] * S["h"] / 1e6, f"{S['w'] / 1000:g}×{S['h'] / 1000:g}")
        nch = len([c for c in S.get("text") or "" if "\u4e00" <= c <= "\u9fa5" or c.isalnum()])
        if nch and "待定" not in S.get("text", ""):
            row("letters", "发光字" if S.get("light") else "招牌字", f"“{S['text']}”，字高 {int(S['h'] * 0.6)}，亚克力面板" + ("＋LED 光源" if S.get("light") else ""),
                "个", nch, f"{nch}字")
    st = F.get("steps")
    if st:
        w = (F["doors"][0]["w"] + 600)
        row("steps", "入口台阶", f"{st['n']}步，踏步 {st['tread']}×{st['riser']}，30厚防滑花岗岩", "㎡", w * (st["n"] * (st["tread"] + st["riser"])) / 1e6,
            f"{w / 1000:g}×{st['n']}×({st['tread'] / 1000:g}+{st['riser'] / 1000:g})")
    if F.get("ramp"):
        rw = F["ramp"]["w"]
        L = drop * F["ramp"]["slope"]
        row("ramp", "无障碍坡道", f"宽 {rw}，坡度 1:{F['ramp']['slope']}，防滑石材", "㎡", rw * L / 1e6, f"{rw / 1000:g}×{L / 1000:g}")
    return rows


# ============================================================================================ sheets

def plan(F: dict) -> list:
    out = [{"key": "cover", "title": "图纸目录及设计说明"},
           {"key": "existing", "title": "外立面现状及拆改图"},
           {"key": "elev", "title": "外立面装修立面图"},
           {"key": "plan", "title": "门头平面图"},
           {"key": "section", "title": "门头剖面图"},
           {"key": "doors", "title": "门窗表及门窗大样图"},
           {"key": "detail", "title": "节点大样图"},
           {"key": "qty", "title": "工程量表"}]
    return out


def requirements(F: dict) -> list:
    req = [{"sheet": "elev", "dim": F["W"], "what": f"门头宽 {F['W']} 尺寸标注"},
           {"sheet": "elev", "tag": "finish", "min": len(F.get("zones") or []), "what": "外墙饰面分区填充"},
           {"sheet": "elev", "tag": "opening", "count": len([o for o in F.get("openings") or [] if not o.get("over")]), "what": "门窗洞口"},
           {"sheet": "elev", "tag": "level", "min": 3, "what": "立面标高"},
           {"sheet": "existing", "tag": "demolish", "min": 1 if F.get("demolition") else 0, "what": "拆除范围"},
           {"sheet": "plan", "tag": "door_plan", "min": 1, "what": "门头平面中的入口门"},
           {"sheet": "section", "tag": "wall_section", "min": 1, "what": "墙身剖面"},
           {"sheet": "doors", "tag": "table", "min": 1, "what": "门窗表"},
           {"sheet": "doors", "tag": "opening_elev", "count": len({o["mark"] for o in F.get("openings") or []}), "what": "每种门窗一个立面大样"},
           {"sheet": "detail", "tag": "node", "min": 2, "what": "节点大样"}]
    if F.get("sign"):
        req += [{"sheet": "elev", "tag": "sign", "min": 1, "what": "店招"},
                {"sheet": "elev", "text": F["sign"]["text"][:6], "what": "店招字样"},
                {"sheet": "section", "tag": "sign_section", "min": 1, "what": "店招剖面（龙骨固定）"}]
    if F.get("canopy"):
        req += [{"sheet": "elev", "tag": "canopy", "min": 1, "what": "雨棚"},
                {"sheet": "plan", "tag": "canopy_plan", "min": 1, "what": "雨棚投影"},
                {"sheet": "plan", "dim": F["canopy"]["proj"], "what": f"雨棚出挑 {F['canopy']['proj']}"},
                {"sheet": "section", "tag": "canopy_section", "min": 1, "what": "雨棚剖面"}]
    return [r for r in req if r.get("min", 1) or r.get("count")]


def cover_notes(F, brief) -> list:
    H = F["H"]
    n = F["floors"]
    hs = "、".join(f"{h / 1000:g}" for h in H) if len(set(H)) > 1 else f"{H[0] / 1000:g}"
    zs = "，".join(("下部" if z["name"] == "lower" else "上部" if z["name"] == "upper" else "外墙") + z["material"] for z in F["zones"])
    notes = [f"工程概况：门头（外立面）宽 {F['W'] / 1000:g}m，{n} 层，层高 {hs}m，女儿墙高 {F['parapet'] / 1000:g}m；{zs}"
             + (f"；店招“{F['sign']['text']}” {F['sign']['w'] / 1000:g}×{F['sign']['h'] / 1000:g}m" if F.get("sign") else "")
             + (f"；{F['canopy']['material']}雨棚出挑 {F['canopy']['proj'] / 1000:g}m" if F.get("canopy") else "") + "。",
             f"图中尺寸以毫米（mm）计，标高以米（m）计；±0.000 为室内地坪，室外地坪 -{F['drop'] / 1000:.3f}。",
             "本套图依据：" + (brief.get("sources") or "用户说明") + "。未给出的尺寸、做法为下列假定，施工前须确认。",
             "外墙龙骨、雨棚、店招均须锚固在钢筋混凝土梁、柱或实心砌体上，后置锚栓做现场拉拔试验；雨棚、店招结构由专业厂家深化并出具计算书。",
             "施工前现场复核面宽、层高、原洞口位置和现状墙体，发现与图纸不符及时反馈；外墙施工搭设双排脚手架，做好临街安全防护。",
             "通用做法：图中标“通用做法”的构造层为常规做法，用户/报价未指定，施工前须确认。"]
    return notes


def qty_notes(F, brief) -> list:
    return ["工程量按本套图纸尺寸计算，含假定尺寸的项目随假定确认后调整。",
            "外墙饰面面积已扣除门窗洞口和店招面积；洞口侧边、窗台、损耗另计。"]


# ============================================================================================ geometry

def _lab(at, text, h=3.0, d="free", spec=None):
    e = {"type": "label", "at": [round(at[0]), round(at[1])], "text": text, "h": h, "dir": d}
    if spec:
        e["spec"] = spec
    return e


def _glass_marks(x0, z0, x1, z1, layer="构造"):
    """three short parallel diagonals: the glass symbol."""
    w, h = x1 - x0, z1 - z0
    cx, cz = x0 + w * 0.62, z0 + h * 0.58
    s = min(w, h) * 0.12
    out = []
    for k in (-1, 0, 1):
        dx = k * s * 0.45
        out.append({"type": "line", "a": [cx - s + dx, cz - s * 0.6], "b": [cx + dx, cz + s * 0.4], "layer": layer, "lw": 0.13})
    return out


class Geom:
    def __init__(self, F):
        self.F = F
        self.W = F["W"]
        self.H = F["H"]
        self.n = F["floors"]
        self.levels = [0]
        for h in self.H:
            self.levels.append(self.levels[-1] + h)
        self.roof = self.levels[-1]
        self.top = F["top"]
        self.drop = F["drop"]
        self.main = F["doors"][0]
        self.C = F.get("canopy")
        self.S = F.get("sign")
        self.st = F.get("steps")

    def oz(self, o):
        return self.levels[o.get("floor", 1) - 1] + o["sill"]

    # ---------------------------------------------------------------- elevation pieces
    def _outline(self, existing=False):
        W, top, d = self.W, self.top, self.drop
        lay = "现状" if existing else "构造"
        e = [{"type": "line", "a": [-1500, -d], "b": [W + 1500, -d], "layer": lay, "lw": 0.7},
             {"type": "rect", "box": [0, -d, W, top], "layer": lay, "lw": 0.5, "tag": "facade_outline"}]
        S = None if existing else self.S
        for z in self.levels[1:-1]:
            segs = [(0, W)] if not (S and S["z0"] < z < S["z1"]) else [(0, S["x0"]), (S["x1"], W)]
            for a, b in segs:
                if b - a > 1:
                    e.append({"type": "line", "a": [a, z], "b": [b, z], "layer": "现状" if existing else "构造", "lw": 0.18, "ls": "dashed"})
        e.append({"type": "line", "a": [0, self.roof], "b": [W, self.roof], "layer": lay, "lw": 0.25})
        e.append({"type": "rect", "box": [-60, top, W + 60, top + 60], "layer": lay, "lw": 0.35})
        return e

    def _opening_elev(self, o, existing=False, detail=False, x=None, z=None):
        """one door / window in elevation (frame, leaves, glass marks, opening lines)."""
        x0 = o["x"] if x is None else x
        z0 = self.oz(o) if z is None else z
        w, h = o["w"], o["h"]
        x1, z1 = x0 + w, z0 + h
        lay = "现状" if existing else "构造"
        ls = "dashed" if existing else None
        tag = None if existing else ("opening_elev" if detail else "opening")
        e = [{"type": "rect", "box": [x0, z0, x1, z1], "layer": lay, "lw": 0.5, "tag": tag, **({"ls": ls} if ls else {})}]
        if existing:
            return e
        f = 50 if detail else 60
        typ = o["type"]
        if typ == "卷帘门":
            e.append({"type": "rect", "box": [x0 - 100, z1, x1 + 100, z1 + 350], "layer": lay, "lw": 0.35})
            for k in range(1, int(h / 150)):
                e.append({"type": "line", "a": [x0, z0 + k * 150], "b": [x1, z0 + k * 150], "layer": lay, "lw": 0.09})
            return e
        e.append({"type": "rect", "box": [x0 + f, z0 + (0 if o["kind"] == "door" else f), x1 - f, z1 - f], "layer": lay, "lw": 0.18})
        if o["kind"] == "door":
            xm = (x0 + x1) / 2
            if w >= 1500:
                e.append({"type": "line", "a": [xm, z0], "b": [xm, z1 - f], "layer": lay, "lw": 0.25})
                leaves = [(x0 + f, xm), (xm, x1 - f)]
            else:
                leaves = [(x0 + f, x1 - f)]
            for a, b in leaves:
                e += _glass_marks(a, z0, b, z1 - f)
                hx = b - 120 if a < xm - 1 else a + 120
                e.append({"type": "rect", "box": [hx - 15, z0 + 900, hx + 15, z0 + 1500], "layer": lay, "lw": 0.25})
                if typ in ("地弹簧玻璃门", "平开门"):   # opening lines: from the hinge side corners to the handle side middle
                    hinge = a if a < xm - 1 or len(leaves) == 1 else b
                    hinge = a if (len(leaves) == 2 and a < xm - 1) else (b if len(leaves) == 2 else a)
                    tip = b if hinge == a else a
                    e.append({"type": "line", "a": [tip, z0 + 30], "b": [hinge, (z0 + z1 - f) / 2], "layer": lay, "lw": 0.13, "ls": "dashed"})
                    e.append({"type": "line", "a": [tip, z1 - f - 30], "b": [hinge, (z0 + z1 - f) / 2], "layer": lay, "lw": 0.13, "ls": "dashed"})
            if typ == "推拉门":
                e.append({"type": "arrow", "a": [xm - 300, z0 + h * 0.4], "b": [xm - 700, z0 + h * 0.4], "layer": "标注"})
        else:
            k = 1 if w <= 1800 else 2
            if typ == "推拉窗":
                k = 1
            for i in range(1, k + 1):
                xm = x0 + w * i / (k + 1)
                e.append({"type": "line", "a": [xm, z0 + f], "b": [xm, z1 - f], "layer": lay, "lw": 0.25})
            panes = [x0 + f] + [x0 + w * i / (k + 1) for i in range(1, k + 1)] + [x1 - f]
            for a, b in zip(panes, panes[1:]):
                e += _glass_marks(a, z0 + f, b, z1 - f)
            if typ == "推拉窗":
                xm = (x0 + x1) / 2
                e.append({"type": "arrow", "a": [xm - w * 0.12, z0 + h * 0.25], "b": [xm - w * 0.32, z0 + h * 0.25], "layer": "标注"})
                e.append({"type": "arrow", "a": [xm + w * 0.12, z0 + h * 0.25], "b": [xm + w * 0.32, z0 + h * 0.25], "layer": "标注"})
            if typ == "平开窗":
                e.append({"type": "line", "a": [x1 - f, z0 + f], "b": [x0 + f, (z0 + z1) / 2], "layer": lay, "lw": 0.13, "ls": "dashed"})
                e.append({"type": "line", "a": [x1 - f, z1 - f], "b": [x0 + f, (z0 + z1) / 2], "layer": lay, "lw": 0.13, "ls": "dashed"})
            e.append({"type": "rect", "box": [x0 - 30, z0 - 40, x1 + 30, z0], "layer": lay, "lw": 0.25})   # sill
        return e

    def _zone_hatch(self, z, holes):
        m = mat(z["material"])
        pat, size = m[3]
        e = {"type": "hatch", "pattern": pat, "box": [0, z["z0"], self.W, z["z1"]], "holes": holes, "layer": "铺装", "tag": "finish",
             "material": z["material"]}
        if size:
            e["size"] = size
            e["origin"] = [0, z["z0"]]
        out = [e]
        if z["material"] == "真石漆":   # horizontal 分格缝 every 900 (the 真石漆 look)
            y = z["z0"] + 900
            while y < z["z1"] - 200:
                segs = [(0, self.W)]
                for hb in holes:
                    if hb[1] < y < hb[3]:
                        segs = [s2 for s in segs for s2 in ((s[0], min(s[1], hb[0])), (max(s[0], hb[2]), s[1])) if s2[1] - s2[0] > 50]
                for a, b in segs:
                    out.append({"type": "line", "a": [a, y], "b": [b, y], "layer": "铺装", "lw": 0.13})
                y += 900
        if z["material"] == "玻璃幕墙":
            sx, sz = size
            x = sx * 0.5
            while x < self.W:
                out += _glass_marks(x - sx * 0.3, z["z0"], x + sx * 0.3, min(z["z1"], z["z0"] + sz))
                x += sx * 2
        return out

    def _holes(self):
        hs = []
        for o in self.F["openings"]:
            if o.get("over"):
                continue
            z0 = self.oz(o)
            hs.append([o["x"], z0 - (40 if o["kind"] == "window" else 0), o["x"] + o["w"], z0 + o["h"]])
        if self.S:
            hs.append([self.S["x0"], self.S["z0"], self.S["x1"], self.S["z1"]])
        if self.C:
            hs.append([self.C["x0"], self.C["z0"], self.C["x1"], self.C["z1"]])
        return hs

    def _canopy_elev(self):
        C = self.C
        if not C:
            return []
        e = [{"type": "rect", "box": [C["x0"], C["z0"], C["x1"], C["z1"]], "layer": "构造", "lw": 0.5, "tag": "canopy", "fill": 0.18}]
        k = max(2, int(math.ceil(C["w"] / 1800.0)) + 1)
        for i in range(k):
            x = C["x0"] + 100 + (C["w"] - 200) * i / (k - 1)
            if C["support"] == "拉杆":
                e.append({"type": "line", "a": [x, C["z1"]], "b": [x, self.levels[1] if self.n > 1 else C["z1"] + 1200], "layer": "构造", "lw": 0.25})
            e.append({"type": "rect", "box": [x - 40, C["z0"] - 30, x + 40, C["z1"]], "layer": "构造", "lw": 0.18})
        return e

    def _sign_elev(self, fs=None):
        S = self.S
        if not S:
            return []
        e = [{"type": "rect", "box": [S["x0"], S["z0"], S["x1"], S["z1"]], "layer": "构造", "lw": 0.5, "tag": "sign"},
             {"type": "rect", "box": [S["x0"] + 50, S["z0"] + 50, S["x1"] - 50, S["z1"] - 50], "layer": "构造", "lw": 0.13}]
        txt = S["text"]
        h = fs or min(7.0, max(3.5, S["h"] * 0.42 / 50))
        e.append({"type": "text", "at": [(S["x0"] + S["x1"]) / 2, (S["z0"] + S["z1"]) / 2], "text": txt, "h": round(h, 1), "layer": "文字"})
        return e

    def _levels_elev(self, x, scale=50):
        e = [{"type": "level", "at": [x + 16 * scale, -self.drop], "value": f"-{self.drop / 1000:.3f}", "kind": "elev"},
             {"type": "level", "at": [x, 0], "value": "±0.000", "kind": "elev", "tag": "level"}]
        for z in self.levels[1:]:
            e.append({"type": "level", "at": [x, z], "value": f"+{z / 1000:.3f}", "kind": "elev", "tag": "level"})
        e.append({"type": "level", "at": [x, self.top], "value": f"+{self.top / 1000:.3f}", "kind": "elev", "tag": "level"})
        return e

    def _steps_elev(self):
        st = self.st
        if not st:
            return []
        m = self.main
        x0, x1 = m["x"] - 300, m["x"] + m["w"] + 300
        e = []
        for i in range(st["n"]):
            z = -self.drop + (i + 1) * st["riser"]
            e.append({"type": "rect", "box": [x0 - (st["n"] - 1 - i) * 0, z - st["riser"], x1, z], "layer": "构造", "lw": 0.35})
        return e

    # ---------------------------------------------------------------- sheets
    def sheet_existing(self):
        W, top, d = self.W, self.top, self.drop
        F = self.F
        e = self._outline(existing=True)
        for o in F["openings"]:
            if not o.get("over"):
                e += self._opening_elev(o, existing=True)
        demo = F.get("demolition") or []
        hs = [[o["x"], self.oz(o), o["x"] + o["w"], self.oz(o) + o["h"]] for o in F["openings"] if not o.get("over")]
        if "wall" in demo:
            e.append({"type": "hatch", "pattern": "ansi", "box": [0, -d, W, top], "holes": hs, "layer": "拆除", "tag": "demolish",
                      "material": "拆除"})
            px = min([o["x"] for o in F["openings"] if o.get("floor", 1) == 1] + [W * 0.3]) / 2
            e.append(_lab([px, self.main["h"] * 0.4], "铲除原外墙饰面至基层（满墙）", 3.0, "left"))
        if "sign" in demo or self.S:
            zs0 = self.S["z0"] if self.S else self.main["h"] + 300
            zs1 = self.S["z1"] if self.S else zs0 + 1000
            e.append({"type": "rect", "box": [200, zs0, W - 200, zs1], "layer": "拆除", "lw": 0.35, "ls": "dashed", "tag": "demolish"})
            e.append({"type": "line", "a": [200, zs0], "b": [W - 200, zs1], "layer": "拆除", "lw": 0.35})
            e.append({"type": "line", "a": [200, zs1], "b": [W - 200, zs0], "layer": "拆除", "lw": 0.35})
            e.append(_lab([W - 600, zs1], "拆除原店招（含龙骨、灯具）" if "sign" in demo else "原店招位置（待确认是否拆除）", 3.0, "up"))
        if "canopy" in demo:
            C = self.C or {"x0": self.main["x"] - 600, "x1": self.main["x"] + self.main["w"] + 600, "z0": self.main["h"] + 150}
            e.append({"type": "rect", "box": [C["x0"], C["z0"], C["x1"], C["z0"] + 200], "layer": "拆除", "lw": 0.35, "ls": "dashed", "tag": "demolish"})
            e.append(_lab([C["x0"], C["z0"] + 100], "拆除原雨棚，割除预埋件，墙面修补", 3.0, "left"))
        e.append(_lab([self.main["x"] + self.main["w"] * 0.5, self.main["h"] * 0.5], "原门洞保留（尺寸以现场为准）", 3.0, "down"))
        e += self._levels_elev(W + 900, 50 if max(W, top) <= 12000 else 100)
        dims = [{"a": [0, -d], "b": [W, -d], "offset": -12, "value": W},
                {"chain": [0] + self.levels[1:] + [self.top], "axis": "y", "base": 0, "offset": -12}]
        legend = [{"sym": "dashed", "text": "现状轮廓 / 洞口（保留）"}, {"sym": "tree_remove", "text": "拆除（红色叉线 / 红色斜线范围）"}]
        return {"views": [{"title": "外立面现状及拆改图", "scale": 50 if max(W, top) <= 12000 else 100, "entities": e, "dims": dims}],
                "legend": legend,
                "notes": ["现状尺寸为按用户资料推定，进场后须实测，洞口位置、尺寸以现场为准。",
                          ("拆除范围：" + "、".join({"wall": "原外墙饰面（铲至基层）", "sign": "原店招", "canopy": "原雨棚", "openings": "原门窗"}[k]
                                                 for k in demo) + "。") if demo else "本图无拆除项（现状墙面直接做新饰面，待确认）。",
                          "拆除时做好临街防护，不得损伤主体结构；铲除后基层空鼓、开裂处修补，界面剂处理后再做新饰面。",
                          "原墙体内如有空调洞、管线，拆除前标记并做好保护和改移。"]}

    def sheet_elev(self):
        W, top, d = self.W, self.top, self.drop
        F = self.F
        e = self._outline()
        holes = self._holes()
        for z in F["zones"]:
            e += self._zone_hatch(z, holes)
        for o in F["openings"]:
            if not o.get("over"):
                e += self._opening_elev(o)
        for o in F["openings"]:
            if not o.get("over"):
                e.append({"type": "text", "at": [o["x"] + o["w"] / 2, self.oz(o) + o["h"] - 260], "text": o["mark"], "h": 2.5, "layer": "文字"})
        if len(F["zones"]) > 1:
            zb = F["zones"][0]["z1"]
            S = self.S
            segs = [(-200, W + 200)] if not (S and S["z0"] < zb < S["z1"]) else [(-200, S["x0"]), (S["x1"], W + 200)]
            for a, b in segs:
                if b - a > 1:
                    e.append({"type": "line", "a": [a, zb], "b": [b, zb], "layer": "构造", "lw": 0.35})
        e += self._canopy_elev() + self._sign_elev() + self._steps_elev()
        # labels: each finish zone, sign, canopy, doors
        for z in F["zones"]:
            m = mat(z["material"])
            zx = W - 250 if z["name"] != "upper" else W * 0.94
            zz = z["z0"] + min(1500, (z["z1"] - z["z0"]) * 0.3) if z["name"] != "upper" else z["z1"] - (z["z1"] - z["z0"]) * 0.2
            e.append(_lab([zx, zz], z["material"], 3.0, "right", spec=m[2].split("，")[0]))
        if self.S:
            S = self.S
            e.append(_lab([S["x1"] - 150, S["z1"] - 150], f"店招（{S['w']}×{S['h']} {S['material']}）", 3.0, "right"))
        if self.C:
            C = self.C
            e.append(_lab([C["x1"] - 100, (C["z0"] + C["z1"]) / 2], f"{C['material']}雨棚（出挑 {C['proj']}）", 3.0, "right"))
        e += self._levels_elev(W + 900, 50 if max(W, top) <= 11000 else 100)
        if self.C:
            e.append({"type": "level", "at": [W + 900, self.C["z0"]], "value": f"+{self.C['z0'] / 1000:.3f}", "kind": "elev"})
        if self.S:
            e.append({"type": "level", "at": [W + 900, self.S["z1"]], "value": f"+{self.S['z1'] / 1000:.3f}", "kind": "elev"})
        # dims: openings on floor 1 (bottom), total width, storey chain (left), canopy / sign heights
        f1 = sorted([o for o in F["openings"] if o.get("floor", 1) == 1 and not o.get("over")], key=lambda o: o["x"])
        ch = sorted({0, W} | {o["x"] for o in f1} | {o["x"] + o["w"] for o in f1})
        dims = [{"chain": ch, "axis": "x", "base": -d, "offset": -10},
                {"a": [0, -d], "b": [W, -d], "offset": -18, "value": W},
                {"chain": [-d, 0] + self.levels[1:] + [self.top], "axis": "y", "base": 0, "offset": -14}]
        up = sorted([o for o in F["openings"] if o.get("floor", 1) == 2], key=lambda o: o["x"])
        if up:
            dims.append({"chain": sorted({0, W} | {o["x"] for o in up} | {o["x"] + o["w"] for o in up}), "axis": "x", "base": self.top, "offset": 9})
        zz = sorted({0, self.main["h"]} | ({self.C["z0"], self.C["z1"]} if self.C else set()) | ({self.S["z0"], self.S["z1"]} if self.S else set()))
        dims.append({"chain": zz, "axis": "y", "base": W, "offset": 6})
        sc = 50 if max(W, top) <= 11000 else 100
        e.append({"type": "section_mark", "a": [self.main["x"] + self.main["w"] * 0.3, -d - 27 * sc], "b": [self.main["x"] + self.main["w"] * 0.3, top + 18 * sc],
                  "label": "1"})
        legend = [{"sym": "tile", "text": "石材 / 板材分格（按材料表）"}, {"sym": "level", "text": "完成面标高（m）"}]
        sc = 50 if max(W, top) <= 11000 else 100
        return {"views": [{"title": "外立面装修立面图", "scale": sc, "entities": e, "dims": dims}],
                "legend": legend,
                "notes": [f"饰面分区：" + "；".join(("下部" if z["name"] == "lower" else "上部" if z["name"] == "upper" else "外墙")
                                              + f" {z['material']}（{(z['z0']) / 1000:+.3f}～{z['z1'] / 1000:+.3f}）" for z in F["zones"]) + "。",
                          "石材 / 板材分格以门窗洞口中线和立面中线为准对称排布，分格缝横平竖直，非整板置于两端。",
                          "门窗编号见门窗表；洞口尺寸为结构洞口，门窗加工前须现场复尺。",
                          "店招、雨棚做法见门头剖面图及节点大样；发光字电源、开关位置现场确定，室外线路穿管敷设、做防水接头。"]}

    def sheet_plan(self):
        W, F = self.W, self.F
        t = F["wall_t"]
        m = self.main
        e = []
        f1 = sorted([o for o in F["openings"] if o.get("floor", 1) == 1 and not o.get("over")], key=lambda o: o["x"])
        # wall pieces between the openings (cut at 1.2 m)
        xs = [0]
        for o in f1:
            xs += [o["x"], o["x"] + o["w"]]
        xs.append(W)
        fin = mat(F["zones"][0]["material"])[4]
        for a, b in zip(xs[0::2], xs[1::2]):
            if b - a > 1:
                e.append({"type": "rect", "box": [a, -t, b, 0], "layer": "构造", "lw": 0.5})
                e.append({"type": "hatch", "pattern": "ansi", "box": [a, -t, b, 0], "layer": "填充", "material": "砌体墙"})
                e.append({"type": "rect", "box": [a, 0, b, fin], "layer": "构造", "lw": 0.25, "fill": 0.3})
        e.append({"type": "line", "a": [-800, -t], "b": [0, -t], "layer": "现状", "lw": 0.35, "ls": "dashed"})
        e.append({"type": "line", "a": [W, -t], "b": [W + 800, -t], "layer": "现状", "lw": 0.35, "ls": "dashed"})
        for o in f1:
            x0, x1 = o["x"], o["x"] + o["w"]
            if o["kind"] == "window":
                for yy in (-t * 0.66, -t * 0.33):
                    e.append({"type": "line", "a": [x0, yy], "b": [x1, yy], "layer": "构造", "lw": 0.18})
                e.append({"type": "line", "a": [x0, -t], "b": [x1, -t], "layer": "构造", "lw": 0.25})
                e.append({"type": "line", "a": [x0, 0], "b": [x1, 0], "layer": "构造", "lw": 0.25})
            else:
                if o["type"] in ("地弹簧玻璃门", "平开门"):
                    leaves = [(x0, (x0 + x1) / 2), ((x0 + x1) / 2, x1)] if o["w"] >= 1500 else [(x0, x1)]
                    for k, (a, b) in enumerate(leaves):
                        r = b - a
                        if k == 0:
                            e.append({"type": "line", "a": [a, 0], "b": [a, r], "layer": "构造", "lw": 0.35, "tag": "door_plan"})
                            e.append({"type": "arc", "c": [a, 0], "r": r, "a1": 0, "a2": 90, "layer": "构造", "lw": 0.13})
                        else:
                            e.append({"type": "line", "a": [b, 0], "b": [b, r], "layer": "构造", "lw": 0.35, "tag": "door_plan"})
                            e.append({"type": "arc", "c": [b, 0], "r": r, "a1": 90, "a2": 180, "layer": "构造", "lw": 0.13})
                else:
                    e.append({"type": "line", "a": [x0, -t / 2], "b": [x1, -t / 2], "layer": "构造", "lw": 0.35, "tag": "door_plan"})
                e.append({"type": "line", "a": [x0, -t], "b": [x0, 0], "layer": "构造", "lw": 0.5})
                e.append({"type": "line", "a": [x1, -t], "b": [x1, 0], "layer": "构造", "lw": 0.5})
        for o in F["openings"]:
            if o.get("over"):
                e.append({"type": "line", "a": [o["x"] - 100, 120], "b": [o["x"] + o["w"] + 100, 120], "layer": "构造", "lw": 0.25, "ls": "dashed"})
                e.append(_lab([o["x"] + o["w"] - 200, 120], "卷帘门（门外侧）", 2.5, "down"))
        # steps
        y_out = 0
        if self.st:
            st = self.st
            x0, x1 = m["x"] - 300, m["x"] + m["w"] + 300
            for i in range(st["n"] + 1):
                yy = i * st["tread"]
                e.append({"type": "line", "a": [x0, yy], "b": [x1, yy], "layer": "构造", "lw": 0.35, "tag": "steps_plan" if i == 1 else None})
            y_out = st["n"] * st["tread"]
            e.append({"type": "line", "a": [x0, 0], "b": [x0, y_out], "layer": "构造", "lw": 0.35})
            e.append({"type": "line", "a": [x1, 0], "b": [x1, y_out], "layer": "构造", "lw": 0.35})
        if F.get("ramp"):
            rw = F["ramp"]["w"]
            L = self.drop * F["ramp"]["slope"]
            rx1 = m["x"] - 400
            e.append({"type": "rect", "box": [rx1 - L, 0, rx1, rw], "layer": "构造", "lw": 0.35})
            e.append({"type": "arrow", "a": [rx1 - L + 300, rw / 2], "b": [rx1 - 300, rw / 2], "text": f"坡道 1:{F['ramp']['slope']}", "layer": "标注"})
        # canopy + sign projections
        if self.C:
            C = self.C
            e.append({"type": "rect", "box": [C["x0"], 0, C["x1"], C["proj"]], "layer": "构造", "lw": 0.35, "ls": "dashed", "tag": "canopy_plan"})
            k = max(2, int(math.ceil(C["w"] / 1800.0)) + 1)
            for i in range(k):
                x = C["x0"] + 100 + (C["w"] - 200) * i / (k - 1)
                e.append({"type": "line", "a": [x, 0], "b": [x, C["proj"]], "layer": "构造", "lw": 0.18, "ls": "dashed"})
            e.append(_lab([C["x1"] - 300, C["proj"] - 150], f"雨棚投影线（{C['material']}，出挑 {C['proj']}）", 3.0, "up"))
        if self.S:
            S = self.S
            e.append({"type": "line", "a": [S["x0"], 330], "b": [S["x1"], 330], "layer": "构造", "lw": 0.25, "ls": "dashdot"})
            e.append(_lab([S["x0"] + 300, 330], "店招投影线（离墙 150＋龙骨）", 3.0, "up"))
        yp = max(2600, (self.C["proj"] if self.C else 0) + 900, y_out + 900)
        e.append({"type": "line", "a": [-800, yp], "b": [W + 800, yp], "layer": "现状", "lw": 0.35, "ls": "dashed"})
        e.append({"type": "text", "at": [W * 0.2, yp - 350], "text": "室外人行道（现状）", "h": 3.0})
        psc = 50 if W <= 12000 else 100
        e.append(_lab([W * 0.5, -t - 3 * psc], "室内（店铺）", 3.0, "down"))
        e += [{"type": "level", "at": [W * 0.62, -t - 11 * psc], "value": "±0.000", "note": "室内"},
              {"type": "level", "at": [W * 0.8, yp - 600], "value": f"-{self.drop / 1000:.3f}", "note": "室外"}]
        if self.st:
            e.append({"type": "arrow", "a": [m["x"] + m["w"] + 150, y_out + 150], "b": [m["x"] + m["w"] + 150, 60], "text": "上", "layer": "标注"})
        for o in f1:
            e.append({"type": "text", "at": [o["x"] + o["w"] / 2, -t - 350], "text": o["mark"], "h": 2.5})
        e.append({"type": "section_mark", "a": [m["x"] + m["w"] * 0.3, -t - 34 * psc], "b": [m["x"] + m["w"] * 0.3, yp + 400], "label": "1"})
        ch = sorted(set(xs))
        dims = [{"chain": ch, "axis": "x", "base": -t, "offset": -20},
                {"a": [0, -t], "b": [W, -t], "offset": -28, "value": W}]
        if self.C:
            dims.append({"a": [self.C["x1"], 0], "b": [self.C["x1"], self.C["proj"]], "offset": 10, "value": self.C["proj"], "axis": "y"})
            dims.append({"chain": [self.C["x0"], self.C["x1"]], "axis": "x", "base": self.C["proj"], "offset": 7})
        if self.st:
            dims.append({"chain": [i * self.st["tread"] for i in range(self.st["n"] + 1)], "axis": "y", "base": m["x"] - 300, "offset": -8})
        return {"views": [{"title": "门头平面图", "scale": 50 if W <= 12000 else 100, "entities": e, "dims": dims}],
                "legend": [{"sym": "dashed", "text": "投影线 / 现状"}],
                "notes": [f"平面剖切高度 1.2m；外墙 {t} 厚（现状），一层外贴 {F['zones'][0]['material']}（完成面厚约 {fin}）。",
                          "入口门为地弹簧双开，向外开启时门扇不得超出台阶边缘；地弹簧预留地槽，与门槛石同时施工。" if m["type"] == "地弹簧玻璃门" else
                          f"入口门为{m['type']}，开启方式见门窗表。",
                          "雨棚、店招投影范围内不得设置影响通行的构件，雨棚排水坡向两端，设滴水。" if self.C else "店招龙骨锚固点避开门洞过梁的薄弱位置。",
                          "室外台阶 30厚防滑花岗岩，踏步前沿开防滑槽，与人行道顺接。" if self.st else "门口设 30厚花岗岩门槛石。"]}

    # ---------------------------------------------------------------- section 1-1
    def sheet_section(self):
        F = self.F
        m = self.main
        zcap = (self.S["z1"] if self.S else (self.C["z0"] if self.C else m["h"])) + 700
        zcap = min(zcap, self.top + 200)
        full = self._section(None, overview=True)
        det = self._section(zcap if zcap < self.top else None, overview=False)
        return {"views": [full, det],
                "notes": [f"剖切位置见立面图 / 平面图 1-1（过入口门 {m['mark']}）；左图为整体剖面，右图为门头部位放大。",
                          "一层石材、上部饰面的龙骨及挂件均锚固于梁、柱或实心砌体，砌体部位采用对穿螺栓或化学锚栓，锚栓规格由拉拔试验确定。",
                          ("雨棚主梁与墙内预埋板焊接（预埋件见节点大样），钢构件热镀锌＋氟碳面漆；玻璃为钢化夹胶玻璃，坡度 ≥2%，外沿设滴水。" if self.C else ""),
                          ("店招龙骨离墙 150，后置化学锚栓 M10@600 固定；铝单板折边与龙骨自攻钉连接，板缝打耐候胶；发光字电源设防水接线盒。" if self.S else ""),
                          "女儿墙压顶内高外低，坡度 ≥5%，外挑 60 做滴水。"]}

    def _section(self, zcap, overview):
        """1-1 through the door: y outward from the wall's outer face, z up. zcap: the enlarged view stops there
        (break line); overview: the whole height at 1:100 with levels and dims only."""
        F, t = self.F, self.F["wall_t"]
        m = self.main
        Dt = m["h"]
        H1 = self.levels[1]
        cap = zcap if zcap is not None else 1e9
        e = []

        def box(b, **kw):
            x0, z0, x1, z1 = b
            if z0 >= cap:
                return
            z1 = min(z1, cap)
            if kw.get("type") == "hatch":
                kw = dict(kw); kw.pop("type")
                e.append({"type": "hatch", "box": [x0, z0, x1, z1], **kw})
            else:
                e.append({"type": "rect", "box": [x0, z0, x1, z1], **kw})

        def hatch(b, pattern, material, **kw):
            box(b, type="hatch", pattern=pattern, layer="填充", material=material, **kw)
        inside = -1500 if not overview else -2000
        outside = 2400 if not overview else 2600
        # ground: indoor slab, foundation beam, outdoor build-up
        box([inside, -150, -t, 0], layer="构造", lw=0.35)
        hatch([inside, -150, -t, 0], "concrete", "C20混凝土地面")
        e.append({"type": "hatch", "pattern": "earth", "box": [inside, -650, outside, -150 - max(0, self.drop - 150) - 60],
                  "holes": [[-t - 60, -700, 60, -150]], "layer": "填充", "material": "素土夯实"})
        box([-t - 60, -650, 60, -150], layer="构造", lw=0.35)
        hatch([-t - 60, -650, 60, -150], "concrete", "钢筋混凝土地梁")
        prof = [[0, 0]]
        if self.st:
            st = self.st
            for i in range(st["n"]):
                prof += [[(i + 1) * st["tread"], -i * st["riser"]], [(i + 1) * st["tread"], -(i + 1) * st["riser"]]]
        else:
            prof += [[0, -self.drop]]
        prof += [[outside, prof[-1][1]]]
        e.append({"type": "poly", "points": prof, "layer": "构造", "lw": 0.7})
        e.append({"type": "hatch", "pattern": "concrete", "points": [[60, -150 - 60]] + [[max(60, p[0]), p[1] - 30] for p in prof[1:]]
                  + [[outside, -150 - 60 - max(0, self.drop - 150)]], "layer": "填充", "material": "C20混凝土垫层"})
        # wall above the door, beams, slabs
        beam_h = 500
        box([-t, Dt, 0, Dt + 200], layer="构造", lw=0.5, tag="wall_section")
        hatch([-t, Dt, 0, Dt + 200], "concrete", "钢筋混凝土过梁")
        box([-t, Dt + 200, 0, H1 - beam_h], layer="构造", lw=0.5)
        hatch([-t, Dt + 200, 0, H1 - beam_h], "ansi", "砌体墙")
        for z in self.levels[1:]:
            if z - beam_h >= cap:
                continue
            box([-t, z - beam_h, 0, z], layer="构造", lw=0.5)
            hatch([-t, z - beam_h, 0, z], "concrete", "钢筋混凝土梁")
            if z - 120 < cap:
                box([inside, z - 120, -t, z], layer="构造", lw=0.5)
                hatch([inside, z - 120, -t, z], "concrete", "钢筋混凝土楼板")
                e.append({"type": "break", "a": [inside, z - 300], "b": [inside, z + 180]})
        up = [o for o in F["openings"] if o.get("floor", 1) >= 2]
        for k in range(1, self.n):
            z0, z1 = self.levels[k], self.levels[k + 1]
            o = next((o for o in up if o["floor"] == k + 1), None)
            if o:
                s0, s1 = z0 + o["sill"], z0 + o["sill"] + o["h"]
                box([-t, z0, 0, s0], layer="构造", lw=0.5)
                hatch([-t, z0, 0, s0], "ansi", "砌体墙")
                box([-t, s1, 0, z1 - beam_h], layer="构造", lw=0.5)
                hatch([-t, s1, 0, z1 - beam_h], "ansi", "砌体墙")
                box([-t * 0.6, s0, -t * 0.25, s1], layer="构造", lw=0.35)
            else:
                box([-t, z0, 0, z1 - beam_h], layer="构造", lw=0.5)
                hatch([-t, z0, 0, z1 - beam_h], "ansi", "砌体墙")
        if self.top < cap:
            box([-t, self.roof, 0, self.top - 60], layer="构造", lw=0.5)
            hatch([-t, self.roof, 0, self.top - 60], "ansi", "砌体墙")
            e.append({"type": "poly", "points": [[-t - 60, self.top - 60], [-t - 60, self.top - 30], [80, self.top], [80, self.top - 60]], "closed": True,
                      "layer": "构造", "lw": 0.35, "fill": 0.35})
        else:
            e.append({"type": "break", "a": [-t - 400, cap], "b": [400, cap]})
        # the door in its opening
        box([-t / 2 - 30, 0, -t / 2 + 30, Dt], layer="构造", lw=0.35)
        e.append({"type": "line", "a": [-t / 2, 0], "b": [-t / 2, Dt], "layer": "构造", "lw": 0.13})
        # finishes on the outer face
        fin_segs = []
        for z in F["zones"]:
            th = mat(z["material"])[4]
            segs = [(max(z["z0"], 0), z["z1"])]
            for c0, c1 in [(0, Dt + 200)] + ([(self.S["z0"], self.S["z1"])] if self.S else []):
                segs = [s2 for s in segs for s2 in ((s[0], min(s[1], c0)), (max(s[0], c1), s[1])) if s2[1] - s2[0] > 30]
            fin_segs.append((z, segs))
            for a, b in segs:
                if z["material"] in ("石材干挂", "铝板", "铝塑板", "玻璃幕墙"):
                    box([th - 30, a, th, b], layer="构造", lw=0.35)
                    if not overview:
                        hatch([th - 30, a, th, b], "stone" if z["material"] == "石材干挂" else "solid", z["material"])
                        y = int(a) + 300
                        while y < min(b, cap):
                            e.append({"type": "line", "a": [0, y], "b": [th - 30, y], "layer": "构造", "lw": 0.25})
                            y += 600
                else:
                    box([0, a, th, b], layer="构造", lw=0.25, fill=0.25)
        C, S = self.C, self.S
        if C:
            box([0, C["z0"], C["proj"], C["z0"] + 150], layer="构造", lw=0.5, tag="canopy_section")
            hatch([0, C["z0"], C["proj"], C["z0"] + 150], "solid", "镀锌方钢", shade=0.25)
            box([0, C["z0"] + 150, C["proj"] + 50, C["z0"] + 175], layer="构造", lw=0.35)
            box([-20, C["z0"] - 100, 0, C["z0"] + 250], layer="构造", lw=0.5, fill=0.8)
            if C["support"] == "拉杆":
                za = H1 - 250
                e.append({"type": "line", "a": [C["proj"] - 100, C["z0"] + 150], "b": [0, za], "layer": "构造", "lw": 0.35})
                box([-20, za - 120, 0, za + 120], layer="构造", lw=0.5, fill=0.8)
        if S:
            box([20, S["z0"], 70, S["z1"]], layer="构造", lw=0.35, tag="sign_section")
            box([70, S["z0"] + 50, 120, S["z1"] - 50], layer="构造", lw=0.35)
            for zz in (S["z0"] + 100, S["z1"] - 100):
                e.append({"type": "line", "a": [0, zz], "b": [70, zz], "layer": "构造", "lw": 0.5})
            box([150, S["z0"], 154, S["z1"]], layer="构造", lw=0.5, fill=0.6)
            box([154, S["z0"] + S["h"] * 0.2, 214, S["z1"] - S["h"] * 0.2], layer="构造", lw=0.35)
            e.append({"type": "line", "a": [120, S["z0"] + 50], "b": [154, S["z0"] + 50], "layer": "构造", "lw": 0.25})
            e.append({"type": "line", "a": [120, S["z1"] - 50], "b": [154, S["z1"] - 50], "layer": "构造", "lw": 0.25})
        ylv = outside - 500
        if overview:
            lv = [-self.drop, 0] + self.levels[1:] + [self.top]
            for z in lv:
                e.append({"type": "level", "at": [ylv + (1600 if z < 0 else 0), z], "value": ("±0.000" if z == 0 else f"{z / 1000:+.3f}"), "kind": "elev"})
            dims = [{"chain": [-self.drop, 0] + self.levels[1:] + [self.top], "axis": "y", "base": inside, "offset": -8}]
            return {"title": "1-1 门头剖面图（整体）", "scale": 100, "entities": e, "dims": dims}
        # enlarged: labels, build-up callouts, levels, dims
        e.append(_lab([-t / 2, Dt * 0.35], f"{m['mark']} {m['type']}（{m['w']}×{m['h']}）", 3.0, "left"))
        if C:
            e.append(_lab([C["proj"] * 0.75, C["z0"] + 175], f"{C['material']}雨棚（12+1.52PVB+12 夹胶玻璃）", 3.0, "right"))
            e.append(_lab([C["proj"] * 0.5, C["z0"] + 40], "主梁（□150×100×6 镀锌方钢，预埋件见节点）", 3.0, "down"))
        if S:
            e.append(_lab([214, S["z1"] - S["h"] * 0.3], f"店招（{S['material']}）", 3.0, "right"))
            e.append(_lab([95, S["z0"] + 120], "龙骨（50×50×4 镀锌方管，离墙 150）", 3.0, "right"))
        for z, segs in fin_segs:
            segs = [(a, min(b, cap)) for a, b in segs if min(b, cap) - a >= 200]
            if not segs:
                continue
            a, b = max(segs, key=lambda q: q[1] - q[0])
            if b - a < 600:
                e.append(_lab([mat(z["material"])[4], round((a + b) / 2)], f"{z['material']}（做法见节点大样）", 3.0, "left"))
                continue
            e.append({"type": "layers", "at": [mat(z["material"])[4], round((a + b) / 2)], "items": layers_of(z["material"]), "h": 2.5,
                      "title": f"{z['material']}做法（通用做法，待确认）", "side": "right"})
        lv = sorted({-self.drop, 0} | {z for z in self.levels[1:] if z < cap} | ({C["z0"]} if C else set()) | ({S["z1"]} if S else set()))
        for z in lv:
            e.append({"type": "level", "at": [inside + 250 + (500 if z < 0 else 0), z], "value": ("±0.000" if z == 0 else f"{z / 1000:+.3f}"), "kind": "elev"})
        ch = sorted({0, Dt} | ({C["z0"], C["z0"] + 150} if C else set()) | ({S["z0"], S["z1"]} if S else set()))
        dims = [{"chain": ch, "axis": "y", "base": -t, "offset": -5}]
        if C:
            dims.append({"a": [0, C["z0"] + 175], "b": [C["proj"], C["z0"] + 175], "offset": 6, "value": C["proj"]})
        return {"title": "1-1 门头部位放大剖面", "scale": 30, "entities": e, "dims": dims}

    # ---------------------------------------------------------------- doors / windows
    def sheet_doors(self):
        F = self.F
        by = {}
        for o in F["openings"]:
            by.setdefault(o["mark"], []).append(o)
        rows = []
        marks = sorted(by, key=lambda k: (k[0] != "M", int(re.sub(r"\D", "", k) or 0)))
        for mk in marks:
            o = by[mk][0]
            n = len(by[mk])
            floors = "、".join(sorted({f"{x.get('floor', 1)}F" for x in by[mk]}))
            rows.append([mk, o["type"], f"{o['w']}×{o['h']}", str(n), f"{r2(o['w'] * o['h'] * n / 1e6):g}", o["frame"], floors,
                         f"窗台 {o['sill']}" if o["kind"] == "window" else ("门外侧" if o.get("over") else "")])
        views = []
        for mk in marks:
            o = dict(by[mk][0])
            e = self._opening_elev(o, detail=True, x=0, z=0)
            if o["kind"] == "door":
                e.append({"type": "line", "a": [-300, 0], "b": [o["w"] + 300, 0], "layer": "构造", "lw": 0.5})
            dims = [{"a": [0, 0], "b": [o["w"], 0], "offset": -8, "value": o["w"]},
                    {"a": [0, 0], "b": [0, o["h"]], "offset": -8, "value": o["h"], "axis": "y"}]
            if o["kind"] == "door" and o["w"] >= 1500 and o["type"] != "卷帘门":
                dims.append({"chain": [0, o["w"] / 2, o["w"]], "axis": "x", "base": o["h"], "offset": 6})
            views.append({"title": f"{mk} 立面大样", "scale": 50 if max(o["w"], o["h"]) > 3600 else 30, "entities": e, "dims": dims})
        return {"table": {"title": "门窗表", "cols": ["编号", "类型", "洞口尺寸", "樘数", "面积㎡", "框料 / 玻璃", "楼层", "备注"],
                          "widths": [14, 26, 26, 12, 16, 70, 14, 22], "rows": rows, "tag": "table", "stretch": False},
                "views": views,
                "notes": ["门窗尺寸为结构洞口尺寸，加工前现场复尺；门窗框与洞口间隙 15～20，发泡胶填塞，外侧耐候胶密封。",
                          "外门窗玻璃均为安全玻璃（钢化/夹胶），单块面积 >1.5㎡ 的玻璃必须为钢化玻璃；地弹门玻璃 12 厚钢化。",
                          "门窗型材、颜色与外立面协调（深灰/香槟色，待定），五金选用不锈钢件。",
                          "图中开启线：虚线交点为合页（铰链）侧；箭头为推拉方向。"]}

    # ---------------------------------------------------------------- nodes
    def sheet_detail(self):
        F = self.F
        views = []
        mats = {z["material"] for z in F["zones"]}
        if "石材干挂" in mats or True:
            views.append(self._node_stone())
        if self.S or mats & {"铝板", "铝塑板"}:
            views.append(self._node_panel())
        if self.C:
            views.append(self._node_canopy())
        if len(views) < 3 and mats & {"真石漆", "外墙涂料", "外墙砖"}:
            views.append(self._node_paint(sorted(mats & {"真石漆", "外墙涂料", "外墙砖"})[0]))
        for i, v in enumerate(views):
            v["title"] = "①②③④"[i] + " " + v["title"]
        return {"views": views,
                "notes": ["节点为通用做法（用户/报价未指定），钢材 Q235B 热镀锌，焊缝满焊并补涂防锈漆，施工前须确认。",
                          "后置锚栓采用化学锚栓（M10/M12），进场后做现场拉拔试验，砌体墙上不得使用膨胀螺栓。",
                          "石材六面防护，挂件不锈钢 304；石材开槽深 15，槽内注云石胶/AB 胶。",
                          "雨棚、店招焊接完成后做防腐、防火涂装，并与防雷系统可靠连接。"]}

    def _wall_base(self, z0, z1, x0=-240):
        e = [{"type": "rect", "box": [x0, z0, 0, z1], "layer": "构造", "lw": 0.5},
             {"type": "hatch", "pattern": "concrete", "box": [x0, z0, 0, z1], "layer": "填充", "material": "钢筋混凝土梁 / 柱"},
             {"type": "break", "a": [x0 - 60, z1], "b": [60, z1]}, {"type": "break", "a": [x0 - 60, z0], "b": [60, z0]}]
        return e

    def _node_stone(self):
        e = self._wall_base(0, 700)
        # embedded plate + angle keel + stone
        e += [{"type": "rect", "box": [0, 250, 10, 450], "layer": "构造", "lw": 0.35, "fill": 0.8, "tag": "node"},
              {"type": "line", "a": [-90, 300], "b": [10, 300], "layer": "构造", "lw": 0.35},
              {"type": "line", "a": [-90, 400], "b": [10, 400], "layer": "构造", "lw": 0.35},
              {"type": "poly", "points": [[10, 345], [70, 345], [70, 355], [20, 355], [20, 405], [10, 405]], "closed": True, "layer": "构造", "lw": 0.35, "fill": 0.6},
              {"type": "rect", "box": [70, 0, 80, 700], "layer": "构造", "lw": 0.35},
              {"type": "poly", "points": [[80, 345], [98, 345], [98, 330], [101, 330], [101, 380], [98, 380], [98, 355], [80, 355]], "closed": True,
               "layer": "构造", "lw": 0.25, "fill": 0.6},
              {"type": "rect", "box": [100, 20, 130, 340], "layer": "构造", "lw": 0.5},
              {"type": "rect", "box": [100, 346, 130, 680], "layer": "构造", "lw": 0.5},
              {"type": "hatch", "pattern": "stone", "box": [100, 20, 130, 340], "layer": "填充", "material": "石材"},
              {"type": "hatch", "pattern": "stone", "box": [100, 346, 130, 680], "layer": "填充", "material": "石材"}]
        e += [_lab([5, 440], "后置埋板 200×150×8，M12 化学锚栓 ×2", 2.5, "left"),
              _lab([75, 600], "竖向龙骨 8# 镀锌槽钢", 2.5, "right"),
              _lab([45, 350], "L50×5 镀锌角钢横梁", 2.5, "down"),
              _lab([99, 340], "304 不锈钢挂件（SE 型）", 2.5, "right"),
              _lab([115, 150], "30厚花岗岩（火烧面），六面防护", 2.5, "right"),
              _lab([130, 343], "6宽缝，泡沫棒＋耐候密封胶", 2.5, "right")]
        dims = [{"chain": [0, 70, 100, 130], "axis": "x", "base": 0, "offset": -8},
                {"chain": [20, 340, 346, 680], "axis": "y", "base": 130, "offset": 30}]
        return {"title": "石材干挂节点（竖剖）", "scale": 10, "entities": e, "dims": dims}

    def _node_panel(self):
        S = self.S
        e = self._wall_base(0, 700)
        e += [{"type": "rect", "box": [0, 520, 10, 640], "layer": "构造", "lw": 0.35, "fill": 0.8, "tag": "node"},
              {"type": "rect", "box": [0, 60, 10, 180], "layer": "构造", "lw": 0.35, "fill": 0.8},
              {"type": "line", "a": [-100, 580], "b": [10, 580], "layer": "构造", "lw": 0.35},
              {"type": "line", "a": [-100, 120], "b": [10, 120], "layer": "构造", "lw": 0.35},
              {"type": "rect", "box": [10, 555, 60, 605], "layer": "构造", "lw": 0.35},
              {"type": "rect", "box": [10, 95, 60, 145], "layer": "构造", "lw": 0.35},
              {"type": "rect", "box": [60, 30, 110, 670], "layer": "构造", "lw": 0.35},
              {"type": "rect", "box": [140, 20, 143, 680], "layer": "构造", "lw": 0.5, "fill": 0.6},
              {"type": "line", "a": [110, 40], "b": [143, 40], "layer": "构造", "lw": 0.25},
              {"type": "line", "a": [110, 660], "b": [143, 660], "layer": "构造", "lw": 0.25},
              {"type": "rect", "box": [143, 200, 203, 500], "layer": "构造", "lw": 0.35},
              {"type": "rect", "box": [200, 210, 203, 490], "layer": "构造", "lw": 0.25, "fill": 0.3}]
        e += [_lab([5, 630], "后置埋板 120×120×8，M10 化学锚栓", 2.5, "left"),
              _lab([35, 580], "50×50×4 镀锌方管横龙骨", 2.5, "up"),
              _lab([85, 350], "50×50×4 镀锌方管竖龙骨 @600", 2.5, "down"),
              _lab([141, 610], "3厚铝单板（氟碳喷涂），折边 25", 2.5, "right"),
              _lab([175, 350], "亚克力发光字（LED 模组，字深 60）" if (S and S.get("light")) else "亚克力 / 不锈钢字（字深 60）", 2.5, "right")]
        dims = [{"chain": [0, 60, 110, 140, 203], "axis": "x", "base": 0, "offset": -8},
                {"chain": [20, 680], "axis": "y", "base": 203, "offset": 22}]
        return {"title": "店招 / 铝板龙骨固定节点（竖剖）", "scale": 10, "entities": e, "dims": dims}

    def _node_canopy(self):
        C = self.C
        e = self._wall_base(-250, 450, x0=-300)
        e += [{"type": "rect", "box": [0, -50, 12, 350], "layer": "构造", "lw": 0.5, "fill": 0.8, "tag": "node"}]
        for zz in (0, 100, 200, 300):
            e.append({"type": "line", "a": [-250, zz], "b": [0, zz], "layer": "构造", "lw": 0.5})
            e.append({"type": "line", "a": [-250, zz], "b": [-250, zz + 40], "layer": "构造", "lw": 0.5})
        e += [{"type": "rect", "box": [12, 75, 600, 225], "layer": "构造", "lw": 0.5},
              {"type": "rect", "box": [12, 81, 600, 219], "layer": "构造", "lw": 0.13},
              {"type": "poly", "points": [[12, 225], [80, 225], [12, 300]], "closed": True, "layer": "构造", "lw": 0.35},
              {"type": "poly", "points": [[12, 75], [80, 75], [12, 0]], "closed": True, "layer": "构造", "lw": 0.35},
              {"type": "rect", "box": [12, 250, 600, 275], "layer": "构造", "lw": 0.35, "fill": 0.2},
              {"type": "rect", "box": [200, 225, 240, 250], "layer": "构造", "lw": 0.25},
              {"type": "rect", "box": [450, 225, 490, 250], "layer": "构造", "lw": 0.25},
              {"type": "break", "a": [600, -20], "b": [600, 320]}]
        e += [_lab([6, 330], "预埋钢板 -300×400×12", 2.5, "left"),
              _lab([-125, 0], "4Φ12 锚筋，L=250（塞焊）", 2.5, "down"),
              _lab([300, 150], "□150×100×6 镀锌方钢主梁，与埋板围焊 hf=8", 2.5, "down"),
              _lab([40, 250], "加劲板 -10 厚", 2.5, "up"),
              _lab([520, 262], "12+1.52PVB+12 钢化夹胶玻璃，坡度 2%", 2.5, "up"),
              _lab([220, 238], "不锈钢驳接件 / 硅酮结构胶垫块", 2.5, "up")]
        dims = [{"chain": [-250, 0, 12], "axis": "x", "base": -250, "offset": -8},
                {"chain": [75, 225, 250, 275], "axis": "y", "base": 600, "offset": 18}]
        title = "雨棚预埋件节点（竖剖）" + ("" if C["support"] == "悬挑" else "，拉杆锚点同做")
        return {"title": title, "scale": 10, "entities": e, "dims": dims}

    def _node_paint(self, material):
        e = self._wall_base(0, 500)
        items = layers_of(material)
        e.append({"type": "rect", "box": [0, 0, 20, 500], "layer": "构造", "lw": 0.35, "fill": 0.25, "tag": "node"})
        e.append({"type": "layers", "at": [10, 380], "items": items, "h": 2.5, "title": f"{material}做法", "side": "right"})
        dims = [{"chain": [-240, 0, 20], "axis": "x", "base": 0, "offset": -8}]
        return {"title": f"{material}墙面构造（竖剖）", "scale": 10, "entities": e, "dims": dims}


def layers_of(material: str) -> list:
    return {
        "石材干挂": ["30厚花岗岩（火烧面），不锈钢挂件", "L50×5 角钢横梁 + 8# 槽钢竖龙骨", "后置埋板，化学锚栓", "基层清理、防水砂浆找平", "原墙体"],
        "铝板": ["2.5厚氟碳铝单板，板缝耐候胶", "50×50×4 镀锌方管龙骨 @600", "后置埋板，化学锚栓", "原墙体"],
        "铝塑板": ["4厚外墙铝塑板，板缝耐候胶", "40×40×3 镀锌方管龙骨 @600", "化学锚栓固定", "原墙体"],
        "玻璃幕墙": ["6+12A+6 Low-E 中空钢化玻璃", "铝合金立柱 / 横梁（明框）", "镀锌钢转接件，后置埋板", "层间防火封堵", "原结构"],
        "外墙砖": ["45×95 外墙砖，5宽勾缝", "5厚专用粘结剂", "15厚1:3水泥砂浆找平（掺抗裂纤维）", "界面剂一道", "原墙体"],
        "真石漆": ["罩面清漆一道", "真石漆主涂层（喷涂 2～3 厚）", "抗碱封闭底漆一道", "抗裂腻子两遍（压耐碱网格布）", "原墙基层（铲除后修补找平）"],
        "外墙涂料": ["外墙弹性涂料面漆两遍", "抗碱底漆一道", "耐水腻子两遍", "15厚1:3水泥砂浆找平", "原墙体"],
    }.get(material, ["面层", "基层", "原墙体"])
