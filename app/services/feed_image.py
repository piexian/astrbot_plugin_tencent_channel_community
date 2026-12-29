import asyncio
import io
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp
from astrbot.core.utils.astrbot_path import get_astrbot_temp_path
from PIL import Image

from ..core.errors import TencentChannelError


def encode(blob):
    with Image.open(io.BytesIO(blob), formats=["JPEG", "PNG", "WEBP", "GIF"]) as im:
        if im.width * im.height > 16000000:
            raise ValueError()
        im.thumbnail((2048, 4096))
        rgb = im.convert("RGB")
        rgb.info.clear()
        root = Path(get_astrbot_temp_path()) / "txcm_previews"
        root.mkdir(mode=0o700, exist_ok=True)
        for p in root.glob("*.jpg"):
            try:
                if time.time() - p.stat().st_mtime > 3600:
                    p.unlink(missing_ok=True)
            except OSError:
                pass
        with tempfile.NamedTemporaryFile(dir=root, suffix=".jpg", delete=False) as f:
            rgb.save(f, "JPEG", quality=92)
            return f.name


async def preview(raw, index):
    rows = raw.get("images") or []
    if not isinstance(rows, list) or not 1 <= index <= len(rows):
        raise TencentChannelError("未找到该序号的原帖配图。")
    try:
        row = rows[index - 1]
        if not isinstance(row, dict):
            raise ValueError()
        candidates = [row.get("picUrl")] + [
            v.get("url")
            for v in reversed(row.get("vecImageUrl") or [])
            if isinstance(v, dict)
        ]
        url = next(
            u
            for u in candidates
            if isinstance(u, str)
            and u.startswith("https://channel.qpic.cn/")
            and urlsplit(u).netloc == "channel.qpic.cn"
        )
        buf = bytearray()
        async with (
            aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=15),
                auto_decompress=False,
                trust_env=False,
            ) as session,
            session.get(url, allow_redirects=False) as r,
        ):
            if r.status != 200:
                raise ValueError()
            async for chunk in r.content.iter_chunked(65536):
                buf.extend(chunk)
                if len(buf) > 10 * 1024 * 1024:
                    raise ValueError()
        path = await asyncio.to_thread(encode, buf)
        asyncio.get_running_loop().call_later(
            3600, lambda: Path(path).unlink(missing_ok=True)
        )
        return path
    except Exception:
        raise TencentChannelError("图片未提供可信地址、下载失败或超出限制。") from None
