"""Content-addressed, immutable local media for review and delivery."""
import asyncio
import hashlib
import io
import re
import subprocess
import tempfile
from pathlib import Path

from PIL import Image, ImageOps

from .content import split_video_segments, video_plan

MAX_BYTES = 120 * 1024 * 1024


def _has_audio(path: Path) -> bool:
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries", "stream=codec_type",
             "-of", "csv=p=0", str(path)],
            capture_output=True, text=True, timeout=15,
        )
        return "audio" in (r.stdout or "")
    except Exception:
        return False


def _clip_duration(path: Path, default: float = 10.0) -> float:
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
            capture_output=True, text=True, timeout=15,
        )
        v = float((r.stdout or "").strip())
        return v if v > 0 else default
    except Exception:
        return default


def concat_mp4s(clips: list[bytes]) -> bytes:
    """Stitch multiple portrait MP4 clips into one seamless H.264/AAC MP4 with uniform 720x1280@30fps + 48kHz audio."""
    if len(clips) == 1:
        return clips[0]
    with tempfile.TemporaryDirectory(prefix="social_concat_") as td:
        tmp = Path(td)
        cmd = ["ffmpeg", "-y", "-v", "error"]
        filters = []
        concat_inputs = []
        for idx, raw in enumerate(clips):
            p = tmp / f"clip_{idx}.mp4"
            p.write_bytes(raw)
            cmd += ["-i", str(p)]
            filters.append(
                f"[{idx}:v]scale=720:1280:force_original_aspect_ratio=decrease,"
                f"pad=720:1280:(ow-iw)/2:(oh-ih)/2:black,fps=30,format=yuv420p,setsar=1[v{idx}]"
            )
            if _has_audio(p):
                filters.append(
                    f"[{idx}:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo[a{idx}]"
                )
            else:
                dur = _clip_duration(p)
                filters.append(
                    f"anullsrc=channel_layout=stereo:sample_rate=48000,atrim=duration={dur:.3f}[a{idx}]"
                )
            concat_inputs.append(f"[v{idx}][a{idx}]")
        n = len(clips)
        filters.append(f"{''.join(concat_inputs)}concat=n={n}:v=1:a=1[outv][outa]")
        out_path = tmp / "merged.mp4"
        cmd += [
            "-filter_complex", ";".join(filters),
            "-map", "[outv]", "-map", "[outa]",
            "-c:v", "libx264", "-preset", "fast", "-crf", "22",
            "-c:a", "aac", "-b:a", "128k",
            "-movflags", "+faststart",
            str(out_path),
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        if res.returncode != 0 or not out_path.is_file():
            raise RuntimeError("视频分段拼接失败：" + (res.stderr or "ffmpeg error")[-200:])
        return out_path.read_bytes()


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

    async def render(self, platform, title, script, *, video_seconds=30, persona_photos=None):
        from agent_runtime import image_edit, video_gen
        async with self.sem:
            if platform == "douyin":
                cfg = self.studio.cfg().get("video")
                if not cfg:
                    raise ValueError("请配置视频工作台的生视频接口，或上传现成视频")
                refs = []
                for key in (persona_photos or [])[:video_gen.MAX_REFS]:
                    p = self.path(key)
                    if p.is_file():
                        refs.append(p.read_bytes())
                clips, clip_sec, _ = video_plan(int(video_seconds or 30))
                segments = split_video_segments(script, clips)
                model = video_gen.model_for(cfg["model"], clip_sec, "portrait", len(refs))
                if refs:
                    ref_span = "参考图1" if len(refs) == 1 else f"参考图1至参考图{len(refs)}"
                    style_lock = (
                        f"【出镜真人锁定】{ref_span}为同一位真人出镜主角。全片所有镜头必须严格保持该真人的五官、脸型、发型和整体神态完全一致不变，"
                        "绝不换脸，不得生成第二张相似人脸；服装与配饰可根据本段分镜场景自然切换；"
                        f"9:16 竖屏高清实拍质感，本段时长严格 {clip_sec} 秒，中文口播语速平稳自然、口型同步，必须在结束前 1.5 秒完整说完并自然收尾停顿，严禁截断口播。"
                    )
                else:
                    style_lock = (
                        f"9:16 竖屏高清实拍质感短视频，本段时长严格 {clip_sec} 秒。"
                        "中文口播语速平稳清晰，必须在结束前 1.5 秒完整说完最后一句话并自然微笑或画面收尾，严禁话没说完被截断。"
                    )
                rendered = []
                total = len(segments)
                for i, seg in enumerate(segments):
                    seg_tag = f"（第 {i + 1}/{total} 段，本段 {clip_sec} 秒）" if total > 1 else f"（全片 {clip_sec} 秒）"
                    prompt = f"竖屏短视频《{title}》{seg_tag}。\n{style_lock}\n本段分镜与口播：\n{seg}"
                    raw, _ = await video_gen.generate(
                        cfg["base_url"], cfg["key"], model, prompt, refs, 900, cfg.get("proxy") or None
                    )
                    rendered.append(raw)
                merged = await asyncio.to_thread(concat_mp4s, rendered) if len(rendered) > 1 else rendered[0]
                return await asyncio.to_thread(self.save, merged, True)
            out, _ = await image_edit.generate_chain(self.studio.image_cfg({}),
                f"创作一张无水印的原创文章封面，主题《{title}》。{script[:700]}",
                "3:4" if platform == "xhs" else "16:9", 1, 300, [])
            raw = await asyncio.to_thread(image_edit.to_png, out[0])
            return await asyncio.to_thread(self.save, raw)

