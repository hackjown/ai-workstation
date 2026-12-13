"""v4.0.40: a photo sent in the chat reaches the model as a picture (or as the vision model's reading), never only
as its file name."""
import io

from PIL import Image

from aiw_api import chat_vision as cv
from test_chat import FakeChat, stack, wait_for  # noqa: F401


def _photo(tmp_path, name="photo-1.jpg"):
    up = tmp_path / "artifacts" / "uploads"
    up.mkdir(parents=True, exist_ok=True)
    f = up / f"1700000000-{name}"
    Image.new("RGB", (3000, 2000), (200, 30, 30)).save(f, "JPEG")
    return {"name": name, "artifact": str(f)}


def test_jpeg_is_shrunk(tmp_path):
    a = _photo(tmp_path)
    b = cv.jpeg_b64(a["artifact"])
    im = Image.open(io.BytesIO(__import__("base64").b64decode(b)))
    assert max(im.size) == cv.MAX_SIDE


def test_pick_uses_earlier_only_when_words_point_at_a_picture():
    earlier = lambda: [{"name": "r.png"}]  # noqa: E731
    assert [a["name"] for a in cv.pick([], "解读看看这份报告", earlier)] == ["r.png"]
    assert cv.pick([], "今天天气怎样", earlier) == []
    assert cv.pick([{"name": "v.mov", "kind": "video"}], "看看", lambda: []) == []


def test_with_images_and_text():
    msgs = [{"role": "system", "content": "s"}, {"role": "user", "content": "看看"}]
    m = cv.with_images(msgs, ["AAA"])
    assert m[-1]["content"][1]["image_url"]["url"].endswith("AAA") and msgs[-1]["content"] == "看看"
    t = cv.with_text(m, "［图片］文字")
    assert isinstance(t[-1]["content"], str) and "［图片］文字" in t[-1]["content"]


async def test_chat_model_gets_the_picture(stack, tmp_path):
    client, app, scripts, fake = stack
    fake.route = "chat"
    fake.replies = ["这是一张红色的图。"]
    await client.post("/api/chat/send", json={"text": "这是什么", "attachments": [_photo(tmp_path)], "stream": False})
    user = [m for m in fake.chats[-1]["messages"] if m["role"] == "user"][-1]
    assert isinstance(user["content"], list)
    assert any(p.get("type") == "image_url" for p in user["content"])


# ---------------------------------------------------------------- v4.0.41 videos
import shutil  # noqa: E402
import subprocess  # noqa: E402

import pytest  # noqa: E402


def test_frame_times_and_pick():
    assert cv.frame_times(60, 12)[0] == 2.5 and len(cv.frame_times(60, 12)) == 12
    assert len(cv.frame_times(3, 12)) == 3
    assert cv.pick_videos([{"name": "a.mov"}, {"name": "b.jpg"}], "", lambda: []) == [{"name": "a.mov"}]
    assert cv.pick_videos([], "视频里说了什么", lambda: [{"name": "c.mp4"}]) == [{"name": "c.mp4"}]
    assert cv.pick([{"name": "a.mov"}], "看看", lambda: []) == []


def test_video_block_words():
    b = cv.video_block("a.mov", {"duration": 75, "frames": 12, "visual": "[00:01] 一只猫", "transcript": "你好",
                                 "audio": True})
    assert "01:15" in b and "一只猫" in b and "你好" in b


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="no ffmpeg")
async def test_digest_real_clip(tmp_path):
    clip = tmp_path / "c.mp4"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=duration=6:size=320x240:rate=10",
                    "-pix_fmt", "yuv420p", str(clip)], check=True)
    rec = await cv.digest_video(None, None, str(clip))
    assert rec["frames"] == 5 and rec["sheet"] and not rec["audio"] and rec["duration"] > 5


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="no ffmpeg")
async def test_chat_model_gets_the_video_sheet(stack, tmp_path):
    client, app, scripts, fake = stack
    up = tmp_path / "artifacts" / "uploads"
    up.mkdir(parents=True, exist_ok=True)
    clip = up / "1700000000-v.mp4"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=duration=4:size=320x240:rate=10",
                    "-pix_fmt", "yuv420p", str(clip)], check=True)
    fake.route = "chat"
    fake.replies = ["是测试画面。"]
    await client.post("/api/chat/send", json={"text": "这是什么", "attachments": [
        {"name": "v.mp4", "artifact": str(clip), "kind": "video"}], "stream": False})
    user = [m for m in fake.chats[-1]["messages"] if m["role"] == "user"][-1]
    assert any(p.get("type") == "image_url" for p in user["content"])
    assert any("视频 v.mp4" in (p.get("text") or "") for p in user["content"])
