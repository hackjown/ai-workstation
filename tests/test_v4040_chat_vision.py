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
