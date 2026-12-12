"""v4.0.38: 视频工作台 as a "/" skill that opens the page."""
import pathlib

from agent_runtime import skills

ROOT = pathlib.Path(__file__).resolve().parents[1]


def test_listed_with_open():
    s = next(x for x in skills.listing([]) if x["id"] == "video-studio")
    assert s["open"] == "studio" and s["title"] == "视频工作台" and not s.get("path")


def test_no_preflight_and_not_mentioned_by_android_studio():
    assert skills.preflight("【技能：video-studio】\n做个视频") == []
    assert "video-studio" not in skills.used("用 Android Studio 打包")


def test_clients_open_instead_of_token():
    assert "skillOpens(id)" in (ROOT / "apps/web/home.js").read_text()
    assert "skillOpens(id)" in (ROOT / "apps/web/bots.js").read_text()
    assert "function skillOpens" in (ROOT / "apps/web/ui.js").read_text()
    for f in ("HomeChat.swift", "EngineView.swift"):
        t = (ROOT / "apps/ios/Sources" / f).read_text()
        assert 'showStudio = true' in t and "StudioSheet()" in t
