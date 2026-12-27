"""Content-addressed, immutable local media for review and delivery."""
import asyncio
import hashlib
import io
import re
import tempfile
from pathlib import Path

from PIL import Image, ImageOps

MAX_BYTES = 120 * 1024 * 1024


class Library:
    def __init__(self, root, studio):
        self.root = Path(root) / "social"
        self.studio = studio
        self.sem = asyncio.Semaphore(2)

    def path(self, asset):
        if not re.fullmatch(r"[0-9a-f]{64}\.(jpg|mp4)", asset):
            raise ValueError("素材标识无效")
        return self.root / asset

    def check(self, assets, verify=False):
        for key in assets:
            path = self.path(key)
            if path.is_symlink() or not path.is_file():
                raise ValueError("找不到已选素材")
            if verify:
                with path.open("rb") as f:
                    if hashlib.file_digest(f, "sha256").hexdigest() != path.stem:
                        raise ValueError("素材已变化，请重新审核")

    def save(self, data, video=False):
        if not 0 < len(data) <= MAX_BYTES:
            raise ValueError("请选择 120 MB 以内的素材")
        if video:
            if data[4:8] != b"ftyp" or not all(x in data for x in (b"moov", b"mdat", b"vide")):
                raise ValueError("需要有效的 MP4 文件")
        else:
            try:
                with Image.open(io.BytesIO(data)) as im:
                    if im.width * im.height > 40_000_000:
                        raise ValueError()
                    im = ImageOps.exif_transpose(im).convert("RGB")
                    im.thumbnail((2400, 2400))
                    buf = io.BytesIO()
                    im.save(buf, format="JPEG", quality=90, optimize=True)
                    data = buf.getvalue()
            except Exception:
                raise ValueError("图片无法读取或超过 4000 万像素")
        key = hashlib.sha256(data).hexdigest() + (".mp4" if video else ".jpg")
        self.root.mkdir(parents=True, exist_ok=True)
        dest = self.path(key)
        if not dest.exists():
            with tempfile.NamedTemporaryFile(dir=self.root, delete=False) as f:
                f.write(data)
            Path(f.name).replace(dest)
        return key

    async def render(self, platform, title, script):
        from agent_runtime import image_edit, video_gen
        async with self.sem:
            if platform == "douyin":
                cfg = self.studio.cfg().get("video")
                if not cfg:
                    raise ValueError("请配置视频工作台的生视频接口，或上传现成视频")
                model = video_gen.model_for(cfg["model"], 10, "portrait", 0)
                raw, _ = await video_gen.generate(cfg["base_url"], cfg["key"], model,
                                                  f"竖屏短视频《{title}》。{script}", [], 900, cfg.get("proxy") or None)
                return await asyncio.to_thread(self.save, raw, True)
            out, _ = await image_edit.generate_chain(self.studio.image_cfg({}),
                f"创作一张无水印的原创文章封面，主题《{title}》。{script[:700]}",
                "3:4" if platform == "xhs" else "16:9", 1, 300, [])
            raw = await asyncio.to_thread(image_edit.to_png, out[0])
            return await asyncio.to_thread(self.save, raw)

