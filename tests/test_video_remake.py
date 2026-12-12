"""复刻视频 (video-remake) built-in skill: registration, auto-pick, and the prompt validator / JSON converter."""
import importlib.util
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from agent_runtime import skills

ROOT = Path(__file__).resolve().parents[1]
SK = ROOT / "skills" / "video-remake"
_spec = importlib.util.spec_from_file_location("remake", SK / "remake.py")
remake = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(remake)
EXAMPLE = (SK / "example-麻将局.md").read_text(encoding="utf-8")


def _final(text=EXAMPLE):
    return remake.final_region(text)[0]


def test_registered_and_listed():
    sk = next(s for s in skills.CATALOG if s["id"] == "video-remake")
    assert sk["title"] == "复刻视频" and sk["path"] == "~/.claude/skills/video-remake"
    assert "video-remake-setup.sh" in sk["setup"]
    assert any(s["id"] == "video-remake" and s["builtin"] for s in skills.listing([]))
    b = skills.brief("【技能：video-remake】 这个视频")
    assert "~/.claude/skills/video-remake/SKILL.md" in b and "remake.py check" in b and "@图片" in b


@pytest.mark.parametrize("prompt", [
    "复刻这个视频", "这条短片复刻一下", "帮我仿拍一下\n\n附件（已放到电脑上）：\n- ~/workspace/uploads/video-1.mp4",
    "继续分析这个视频，给我最终视屏提示词\n\n附件（已放到电脑上）：\n- ~/workspace/uploads/video-1793071858.mp4",
    "拉片分析这个视频，出提示词", "Remake this video for me"])
def test_auto_picked(prompt):
    assert "video-remake" in skills.auto(prompt)
    assert "video-remake" in skills.brief(prompt)


@pytest.mark.parametrize("prompt", ["帮我写一段视频提示词：一只猫在跑", "把PPT做成讲解视频", "复刻一个登录页面", "剪一下这个视频"])
def test_not_auto_picked(prompt):
    assert "video-remake" not in skills.auto(prompt)


def test_api_lists_it(tmp_path):
    from fastapi.testclient import TestClient
    from aiw_api.config import Settings
    from aiw_api.main import build_app
    s = Settings(api_token="t", agent_token="a", db_path=str(tmp_path / "a.db"), artifacts_dir=str(tmp_path / "art"))
    s.scheduler_enabled = False
    with TestClient(build_app(s)) as cl:
        r = cl.get("/api/skills", headers={"Authorization": "Bearer t"})
        sk = next(x for x in r.json() if x["id"] == "video-remake")
        assert sk["title"] == "复刻视频" and sk["builtin"] is True


def test_skill_files_shipped_by_setup():
    names = {p.name for p in SK.iterdir() if p.is_file() and not p.name.startswith(".")}
    assert {"SKILL.md", "template.md", "checklist.md", "remake.py", "example-麻将局.md"} <= names
    script = (ROOT / "deploy" / "vm" / "video-remake-setup.sh").read_text(encoding="utf-8")
    from urllib.parse import quote
    for n in names:
        assert (n if n.isascii() else quote(n)) in script, n


def test_example_passes():
    r = remake.check_text(EXAMPLE, 15)
    assert r["ok"], r["errors"]
    assert r["deliverable"] and r["shots"] == 15 and r["total"] == 15
    assert r["slots"] == [f"@图片{i}" for i in range(1, 6)]
    assert not r["warnings"], r["warnings"]


def test_parse_slots_and_shots():
    p = remake.parse_prompt(_final())
    types = {s["slot"]: s["type"] for s in p["slots"]}
    assert types == {"@图片1": "character", "@图片2": "character", "@图片3": "character", "@图片4": "group",
                     "@图片5": "scene"}
    assert p["shots"][0]["start"] == 0 and p["shots"][-1]["end"] == 15
    assert p["shots"][6]["title"].startswith("切：手部特写") and p["shots"][6]["slots"] == ["@图片5"]
    assert remake.duration_hint(p) == 15


def _broken(old, new, text=EXAMPLE):
    assert old in text, old
    return remake.check_text(text.replace(old, new, 1), 15)


def test_unbound_and_unused_slots():
    r = _broken("背景@图片4站立观局", "背景@图片6站立观局")
    assert not r["ok"] and any("@图片6 被引用但没有" in e for e in r["errors"])
    fin = _final()
    body = fin.split("逐秒提示词", 1)[1].replace("@图片4", "背景人物")
    r = remake.check_text(fin.split("逐秒提示词", 1)[0] + "逐秒提示词" + body, 15)
    assert any("@图片4（背景4女）已绑定，但没有任何一个镜头引用它" in e for e in r["errors"])


def test_timing_errors():
    r = _broken("第 5 秒（0:04–0:05）", "第 5 秒（0:04–0:06）")
    assert any("不衔接" in e for e in r["errors"]) and any("秒号与时间码不一致" in e for e in r["errors"])
    r = remake.check_text(EXAMPLE, 16)
    assert any("与视频时长 0:16 不一致" in e for e in r["errors"])
    r = _broken("第 3 秒（0:02–0:03）", "第 3 秒（0:02.5–0:03）")
    assert not r["ok"]


def test_naming_and_vague_words():
    r = _broken("中央@图片2微笑望向右侧", "中央女A微笑望向右侧")
    assert any("别名「女A」" in e for e in r["errors"])
    r = _broken("场景道具：深色麻将桌，麻将牌，骰子，酒杯，毛绒皮草装饰。", "场景道具：深色麻将桌、麻将牌等。")
    assert any("等" in e for e in r["errors"])
    r = _broken("烟雾缭绕。", "烟雾缭绕之类的氛围，4K高清。")
    assert any("之类" in e for e in r["errors"]) and any("4K" in w for w in r["warnings"])
    r = _broken("@图片2眼神轻微移动", "女子眼神轻微移动")
    assert any("泛称" in w for w in r["warnings"])


def test_deliverable_needs_table_row_and_prompt_section():
    r = _broken("| @图片5 | 场景1 |", "| 场景图 | 场景1 |")
    assert any("槽位表里没有 @图片5" in e for e in r["errors"])
    r = _broken("### @图片3 · 男B", "### 男B")
    assert any("没有 @图片3（男B）的生成提示词小节" in e for e in r["errors"])


def test_old_agent_style_fails():
    old = ("# 最终视频提示词\n\n## 一、全片统一设定\n- **风格**：写实生活喜剧短片，AI生成质感\n\n## 二、逐秒提示词\n\n"
           "| 秒 | 提示词 |\n|---|---|\n| 1 | 中景，女子站在木桌左侧，男子手持木擀面杖。 |\n")
    r = remake.check_text(old, 15)
    assert not r["ok"]
    assert any("参考图绑定" in e for e in r["errors"]) and any("镜头标题" in e for e in r["errors"])


def test_json_deliverable():
    d = remake.to_json(EXAMPLE, 15, {"video": {"duration": 15}, "cuts": [6, 8]})
    assert d["duration"] == 15 and d["cuts"] == [6, 8] and d["check"]["ok"]
    s3 = next(s for s in d["slots"] if s["slot"] == "@图片3")
    assert s3["id"] == "男B" and "黑框方形眼镜" in s3["prompt"] and "纯浅灰背景" in s3["upload"]
    assert d["final_prompt"].startswith("参考图绑定") and "```" not in d["final_prompt"]
    assert len(d["shots"]) == 15 and d["shots"][0]["slots"] == ["@图片1", "@图片2", "@图片3", "@图片4", "@图片5"]


def test_cut_picking():
    flat = [(i / 25, 0.01) for i in range(200)]
    hard = list(flat)
    hard[75] = (3.0, 0.6)          # a classic hard cut
    hard[150] = (6.0, 0.12)        # a cut between two dark shots: low score but a lone spike
    cuts, maybe = remake.pick_cuts(hard)
    assert cuts == [3.0, 6.0]
    motion = [(i / 25, 0.2 if 100 <= i < 130 else 0.01) for i in range(200)]  # fast motion, no cut
    assert remake.pick_cuts(motion)[0] == []
    assert remake.shots_from_cuts([3.0, 6.0], 7.5) == [
        {"index": 1, "start": 0.0, "end": 3.0}, {"index": 2, "start": 3.0, "end": 6.0}, {"index": 3, "start": 6.0, "end": 7.5}]


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not installed")
def test_frames_end_to_end(tmp_path):
    v = tmp_path / "cuts.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=size=320x180:rate=25:duration=2",
                    "-f", "lavfi", "-i", "color=c=red:size=320x180:rate=25:duration=2", "-filter_complex",
                    "[0][1]concat=n=2:v=1[v]", "-map", "[v]", str(v)], check=True, timeout=60)
    out = tmp_path / "out"
    assert remake.main(["frames", str(v), "--out", str(out)]) == 0
    import json
    a = json.loads((out / "analysis.json").read_text(encoding="utf-8"))
    assert a["video"]["aspect"] == "16:9" and abs(a["video"]["duration"] - 4) < 0.1
    assert a["cuts"] == [2.0] and len(a["shots"]) == 2 and len(a["seconds"]) == 4
    assert all((out / "frames" / Path(f["frame"]).name).exists() for f in a["seconds"])
    assert re.search(r"cut02_", " ".join(a["shots"][1]["frames"]))
    assert re.search(r"pre01_", " ".join(a["shots"][0]["frames"]))


def test_version_and_preflight_check():
    assert remake.VERSION == "2.0"
    pf = skills.preflight("复刻这个视频")
    vr = next(x for x in pf if x["id"] == "video-remake")
    assert 'VERSION = "2.0"' in vr["check"]
    script = (ROOT / "deploy" / "vm" / "video-remake-setup.sh").read_text(encoding="utf-8")
    assert 'VER="2.0"' in script


def test_ratio_not_flagged_as_alternative():
    r = _broken("黑色丝绒旗袍+珍珠项链+复古盘发红唇", "3/4袖黑色丝绒旗袍+珍珠项链+复古盘发红唇")
    assert r["ok"] and not any("二选一" in w for w in r["warnings"]), r["warnings"]
    r2 = _broken("黑色丝绒旗袍+珍珠项链+复古盘发红唇", "黑色丝绒旗袍/白衬衫+珍珠项链+复古盘发红唇")
    assert any("二选一" in w for w in r2["warnings"])


def test_suggest_clips_cut_aligned():
    short = remake.suggest_clips([4.0], 12.0)
    assert len(short) == 1 and short[0]["start"] == 0.0 and short[0]["end"] == 12.0

    aligned = remake.suggest_clips([5.0, 12.0, 19.0], 24.0)
    assert [(c["start"], c["end"], c["at_cut"], c["bridge_from_prev"]) for c in aligned] == [
        (0.0, 12.0, True, False),
        (12.0, 24.0, False, False),
    ]

    unaligned = remake.suggest_clips([], 24.0)
    assert [(c["start"], c["end"], c["at_cut"], c["bridge_from_prev"]) for c in unaligned] == [
        (0.0, 15.0, False, False),
        (15.0, 24.0, False, True),
    ]


def test_shot_level_concise_mode():
    prompt = """参考图绑定
@图片1是人物A（28岁女性，黑色齐肩直发，米白亚麻衬衫配深蓝牛仔裤）
@图片2是场景1（木质咖啡馆吧台，暖黄吊灯，无人物）

参考图使用规则
所有角色按参考图执行，不得变装；@图片2仅参考空间陈设与色调。

全片统一设定
时长与画幅：12 秒，16:9，30 fps。
风格：写实自然光，色温约 3400K。
声音：无对白，轻柔咖啡馆环境音。

逐秒提示词
镜头 1（0:00–0:06）· 开场中景推镜
中景，平视机位，缓慢前推，场景@图片2。画面中央@图片1站在木质吧台后微笑倒咖啡，左手扶稳玻璃壶，右手持瓷杯，暖黄吊灯在肩头形成轮廓光，浅景深，全程不得移出画框。

镜头 2（0:06–0:12）· 切：近景递杯
近景，平视微仰，固定机位，场景@图片2。@图片1将装满拿铁的白色瓷杯轻推向镜头前景桌面，眼神温和注视镜头，嘴角自然上扬，右侧窗光勾勒发丝，背景咖啡机虚化。

输出约束
@图片1米白亚麻衬衫配深蓝牛仔裤全程不得变装，面部一致。
全程无文字、无字幕、无水印。
"""
    r = remake.check_text(prompt, 12)
    assert r["ok"], r["errors"]
    assert r["shots"] == 2 and r["total"] == 12 and not r["warnings"], r["warnings"]


def test_multi_clip_check_and_json():
    doc = """# 复刻视频：双段示例

## 二、图片槽位表

| 槽位 | ID | 类型 | 需要准备的参考图 | 提示词 |
|---|---|---|---|---|
| @图片1 | 人物A | 人物 | 28岁女性米白衬衫设定图，纯浅灰背景 | 见 三、@图片1 |
| @图片2 | 场景1 | 场景 | 咖啡馆吧台空景，16:9，无人物 | 见 四、@图片2 |

## 三、人物生成提示词

### @图片1 · 人物A
```text
角色设定参考图，女性，28岁，黑色齐肩直发，米白亚麻衬衫，纯浅灰背景。
```

## 四、场景生成提示词

### @图片2 · 场景1
```text
空场景参考图，木质咖啡馆吧台，16:9，画面中没有任何人物。
```

## 五、最终视频提示词

### 片段 1（0:00–0:10）· 上半段

```text
参考图绑定
@图片1是人物A（28岁女性，黑色齐肩直发，米白亚麻衬衫配深蓝牛仔裤）
@图片2是场景1（木质咖啡馆吧台，暖黄吊灯，无人物）

参考图使用规则
所有角色按参考图执行，不得变装；@图片2仅参考空间陈设与色调。

全片统一设定
时长与画幅：10 秒，16:9，30 fps。

逐秒提示词
镜头 1（0:00–0:10）· 吧台冲煮
中景，平视机位，缓慢前推，场景@图片2。画面中央@图片1站在木质吧台后微笑倒咖啡，左手扶稳玻璃壶，暖黄吊灯照亮肩头，浅景深，全程不得移出画框。

输出约束
@图片1米白亚麻衬衫配深蓝牛仔裤全程不得变装。
全程无文字、无字幕、无水印。
```

### 片段 2（0:10–0:20）· 下半段

```text
参考图绑定
@图片1是人物A（28岁女性，黑色齐肩直发，米白亚麻衬衫配深蓝牛仔裤）
@图片2是场景1（木质咖啡馆吧台，暖黄吊灯，无人物）

参考图使用规则
所有角色按参考图执行，不得变装；@图片2仅参考空间陈设与色调。

全片统一设定
时长与画幅：10 秒，16:9，30 fps。

逐秒提示词
镜头 1（0:00–0:10）· 切：近景递杯
近景，平视固定机位，场景@图片2。@图片1将白色瓷杯轻推向镜头前景桌面，眼神温和注视镜头，背景咖啡机自然虚化，不得出现多余手部。

输出约束
@图片1米白亚麻衬衫配深蓝牛仔裤全程不得变装。
全程无文字、无字幕、无水印。
```
"""
    r = remake.check_text(doc, 20)
    assert r["ok"], r["errors"]
    assert r["clips"] == 2 and r["total"] == 20 and r["shots"] == 2 and not r["warnings"], r["warnings"]
    j = remake.to_json(doc, 20)
    assert len(j["clips"]) == 2 and j["duration"] == 20 and j["check"]["ok"]
    assert j["clips"][0]["start"] == 0 and j["clips"][1]["start"] == 10 and j["clips"][1]["end"] == 20

    # Gap between clips is caught
    bad_gap = doc.replace("片段 2（0:10–0:20）", "片段 2（0:12–0:22）")
    rg = remake.check_text(bad_gap, 20)
    assert not rg["ok"] and any("不衔接" in e for e in rg["errors"])

    # Slot ID mismatch across clips is caught
    bad_id = doc.replace("@图片1是人物A", "@图片1是人物B", 1)
    ri = remake.check_text(bad_id, 20)
    assert not ri["ok"] and any("不一致" in e for e in ri["errors"])


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not installed")
def test_audio_peaks_and_compare_end_to_end(tmp_path):
    import json
    orig = tmp_path / "orig.mp4"
    gen = tmp_path / "gen.mp4"
    # 4s video with quiet background and a sharp 0.3s 440Hz beep at t=1.5s
    subprocess.run([
        "ffmpeg", "-v", "error", "-y",
        "-f", "lavfi", "-i", "testsrc=size=320x180:rate=25:duration=4",
        "-f", "lavfi", "-i", "aevalsrc='if(between(t,1.45,1.75),0.8*sin(2*PI*440*t),0.01*sin(2*PI*100*t))':s=16000:d=4",
        "-shortest", "-c:v", "libx264", "-c:a", "aac", str(orig),
    ], check=True, timeout=60)
    subprocess.run([
        "ffmpeg", "-v", "error", "-y",
        "-f", "lavfi", "-i", "color=c=blue:size=320x180:rate=25:duration=3.5",
        str(gen),
    ], check=True, timeout=60)

    out_f = tmp_path / "frames_out"
    assert remake.main(["frames", str(orig), "--out", str(out_f)]) == 0
    a = json.loads((out_f / "analysis.json").read_text(encoding="utf-8"))
    assert a["version"] == "2.0"
    assert a["audio"]["has_sound"] is True
    assert (out_f / "audio.wav").exists()
    assert any(1.2 <= p["t"] <= 2.0 for p in a["audio"]["peaks"]), a["audio"]["peaks"]

    out_c = tmp_path / "cmp_out"
    assert remake.main(["compare", str(orig), str(gen), "--out", str(out_c)]) == 0
    c = json.loads((out_c / "compare.json").read_text(encoding="utf-8"))
    assert c["aspect_match"] is True and abs(c["duration_diff"] - (-0.5)) < 0.2
    assert (out_c / "orig_sheet.jpg").exists() and (out_c / "gen_sheet.jpg").exists() and (out_c / "compare.jpg").exists()


def test_loop_remake_skips_huashu_brief():
    from agent_runtime.loop import AgentLoop
    from aiw_protocols import Task
    loop = AgentLoop(task=Task(id="t1", prompt="复刻这个讲解视频，给我逐秒提示词\n~/workspace/uploads/a.mp4"),
                     session_id="s1", computer=None, llm=None, tools=None)
    assert loop._remake_task is True
    assert not any("huashu-motion" in h for h in loop.history)

