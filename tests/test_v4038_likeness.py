"""v4.0.38: uploaded reference photos lock the person's identity (photo beats the words' looks), pictures go first."""
from aiw_api.studio import ref_prompt


def test_people_get_identity_lock_front_and_back():
    p = ref_prompt("lead", "25岁男生，长卷发，穿黑色风衣", 2)
    assert p.startswith("【身份锁定】这 2 张参考照片是同一个人")
    assert "以照片为准" in p and "不要美化" in p and "半身" in p and "写实" in p
    assert "25岁男生，长卷发，穿黑色风衣" in p
    assert p.rstrip().endswith("五官和脸型不变。")


def test_group_has_no_sheet_layout_and_scene_keeps_space():
    g = ref_prompt("group", "三人在街头", 1)
    assert "这张参考照片里的人" in g and "半身" not in g
    s = ref_prompt("scene", "雨夜的老街", 1)
    assert s.startswith("【参考图锁定】") and "空间结构" in s and "身份" not in s
