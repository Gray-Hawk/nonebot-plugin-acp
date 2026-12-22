"""图站检索（booru_search）与多引擎以图搜图（reverse_image_search）扩展工具。

安全与凭据设计：
- 凭据统一从环境变量读取，不写入明文 YAML：
  - AGENT_MCP_GELBOORU_API_KEY / AGENT_MCP_GELBOORU_USER_ID
  - AGENT_MCP_SAUCENAO_API_KEY
  - AGENT_MCP_GOOGLE_VISION_API_KEY
- booru_search 下载目标受固定域名白名单 + SSRF 校验约束，产物仅落盘于插件 scratch/booru/ 目录；
- reverse_image_search 仅接受当前会话 CallerScope 权限内的 m:id 图片字节，禁止读取任意本地磁盘路径。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import html
import io
import json
import os
from pathlib import Path
import random
import re
import tempfile
from typing import Any, Callable, Literal
from urllib.parse import quote_plus, urlencode

import httpx
from mcp.types import ImageContent, TextContent
from nonebot import logger
from pydantic import BaseModel, Field

from ...config import resolve_custom_dir
from ...core.routing import CallerScope
from .vision_utils import decode_frame_rgb, load_scoped_message_image
from .web_read import fetch_public_response


def _read_mcp_secret(name: str, env: dict[str, str] | None = None) -> str:
    """读取扩展工具外部凭据：显式 env > 进程 os.environ > NoneBot .env (driver.config)。"""
    if env is not None:
        return str(env.get(name) or "").strip()
    val = (os.environ.get(name) or "").strip()
    if val:
        return val
    try:
        from nonebot import get_driver

        cfg_val = getattr(get_driver().config, name.lower(), None)
        if cfg_val is None:
            return ""
        if hasattr(cfg_val, "get_secret_value"):
            cfg_val = cfg_val.get_secret_value()
        return str(cfg_val or "").strip()
    except Exception:
        return ""

_BOORU_ALLOWED_HOSTS = (
    "gelbooru.com",
    "*.gelbooru.com",
    "danbooru.donmai.us",
    "cdn.donmai.us",
    "*.donmai.us",
)
_STATIC_IMAGE_EXTS = frozenset({".jpg", ".jpeg", ".png", ".webp", ".bmp"})
_BOORU_MAX_IMAGE_BYTES = 12 * 1024 * 1024
_SEARCH_UPLOAD_MAX_BYTES = 2 * 1024 * 1024
_SEARCH_TIMEOUT_S = 20.0
_PREVIEW_MAX_EDGE = 1280

_GELBOORU_RATING = {
    "general": "rating:general",
    "sensitive": "rating:sensitive",
    "questionable": "rating:questionable",
    "explicit": "rating:explicit",
}
_DANBOORU_RATING = {
    "general": "rating:g",
    "sensitive": "rating:s",
    "questionable": "rating:q",
    "explicit": "rating:e",
}


class BooruSearchInput(BaseModel):
    tags: str = Field(..., min_length=1, max_length=256)
    source: Literal["auto", "gelbooru", "danbooru"] = "auto"
    rating: Literal["general", "sensitive", "questionable", "explicit"] = "general"
    limit: int = Field(default=10, ge=1, le=20)
    download_index: int | None = Field(default=None, ge=0, le=19)
    perturb: bool = True


class ReverseImageSearchInput(BaseModel):
    adapter: str = Field(..., min_length=1)
    message_id: int = Field(..., ge=1)
    idx: int = Field(default=0, ge=0)
    group_id: str | None = None
    engine: Literal["auto", "saucenao", "iqdb", "tracemoe", "google_vision"] = "auto"
    frame: int | None = Field(default=None, ge=0)


def _file_ext(url: str) -> str:
    clean = (url or "").split("?", 1)[0].split("#", 1)[0]
    dot = clean.rfind(".")
    return clean[dot:].lower() if dot != -1 else ""


def _parse_gelbooru_posts(payload: Any) -> list[dict[str, Any]]:
    posts = payload.get("post") if isinstance(payload, dict) else (payload if isinstance(payload, list) else [])
    out: list[dict[str, Any]] = []
    for item in posts or ():
        if not isinstance(item, dict):
            continue
        file_url = str(item.get("file_url") or "").strip()
        if not file_url or _file_ext(file_url) not in _STATIC_IMAGE_EXTS:
            continue
        out.append({
            "source": "gelbooru",
            "id": item.get("id"),
            "score": int(item.get("score") or 0),
            "rating": str(item.get("rating") or ""),
            "width": int(item.get("width") or 0),
            "height": int(item.get("height") or 0),
            "file_url": file_url,
            "preview_url": str(item.get("preview_url") or item.get("sample_url") or ""),
            "tags": str(item.get("tags") or "")[:300],
        })
    return out


def _parse_danbooru_posts(payload: Any) -> list[dict[str, Any]]:
    if not isinstance(payload, list):
        return []
    out: list[dict[str, Any]] = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        file_url = str(item.get("file_url") or item.get("large_file_url") or "").strip()
        if not file_url or _file_ext(file_url) not in _STATIC_IMAGE_EXTS:
            continue
        out.append({
            "source": "danbooru",
            "id": item.get("id"),
            "score": int(item.get("score") or 0),
            "rating": str(item.get("rating") or ""),
            "width": int(item.get("image_width") or 0),
            "height": int(item.get("image_height") or 0),
            "file_url": file_url,
            "preview_url": str(item.get("preview_file_url") or ""),
            "character_tags": str(item.get("tag_string_character") or "")[:200],
            "copyright_tags": str(item.get("tag_string_copyright") or "")[:200],
        })
    out.sort(key=lambda r: r.get("score", 0), reverse=True)
    return out


def _save_and_preview_image_sync(
    raw_bytes: bytes,
    *,
    out_path: Path,
    perturb: bool,
) -> tuple[bytes, int, int, int]:
    """把下载图片整理为 JPEG 落盘（可选边缘单像素微扰）并返回缩略预览字节。"""
    from PIL import Image, ImageOps

    out_path.parent.mkdir(parents=True, exist_ok=True)
    with Image.open(io.BytesIO(raw_bytes)) as im:
        rgb = ImageOps.exif_transpose(im).convert("RGB")
    w, h = rgb.size
    if perturb and w > 1 and h > 1:
        edge = (
            [(x, 0) for x in range(w)]
            + [(x, h - 1) for x in range(w)]
            + [(0, y) for y in range(h)]
            + [(w - 1, y) for y in range(h)]
        )
        px, py = random.choice(edge)
        r, g, b = rgb.getpixel((px, py))
        delta = lambda: random.choice((-3, -2, -1, 1, 2, 3))
        clamp = lambda v: max(0, min(255, v))
        rgb.putpixel((px, py), (clamp(r + delta()), clamp(g + delta()), clamp(b + delta())))

    fd, tmp_name = tempfile.mkstemp(prefix=f".{out_path.stem}.", suffix=".tmp", dir=out_path.parent)
    try:
        with os.fdopen(fd, "wb") as fp:
            rgb.save(fp, format="JPEG", quality=90, optimize=True)
        os.replace(tmp_name, out_path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    saved_size = out_path.stat().st_size

    preview = rgb.copy()
    if max(w, h) > _PREVIEW_MAX_EDGE:
        preview.thumbnail((_PREVIEW_MAX_EDGE, _PREVIEW_MAX_EDGE), Image.LANCZOS)
    pbuf = io.BytesIO()
    preview.save(pbuf, format="JPEG", quality=82, optimize=True)
    return pbuf.getvalue(), w, h, saved_size


async def booru_search_impl(
    inp: BooruSearchInput,
    *,
    resolver: Callable[..., Any] | None = None,
    http_client: httpx.AsyncClient | None = None,
    env: dict[str, str] | None = None,
    scratch_root: Path | None = None,
) -> list:
    """检索图站静态图候选；传入 download_index 时落插件 scratch 目录并附带预览图供核验。"""
    gb_key = _read_mcp_secret("AGENT_MCP_GELBOORU_API_KEY", env)
    gb_uid = _read_mcp_secret("AGENT_MCP_GELBOORU_USER_ID", env)
    has_gb_auth = bool(gb_key and gb_uid)

    raw_tags = [t for t in inp.tags.strip().split() if t]
    if not raw_tags:
        return [TextContent(type="text", text=json.dumps({"ok": False, "error": "empty_tags"}, ensure_ascii=False))]

    chosen_source = inp.source
    note = ""
    if chosen_source == "auto":
        if has_gb_auth:
            chosen_source = "gelbooru"
        else:
            chosen_source = "danbooru"
            note = "未配置 Gelbooru 凭据，已自动降级到 Danbooru"
    elif chosen_source == "gelbooru" and not has_gb_auth:
        return [
            TextContent(
                type="text",
                text=json.dumps(
                    {
                        "ok": False,
                        "source": "gelbooru",
                        "error": "missing_gelbooru_credentials",
                        "hint": "需要环境变量 AGENT_MCP_GELBOORU_API_KEY 与 AGENT_MCP_GELBOORU_USER_ID，或改用 source=danbooru",
                    },
                    ensure_ascii=False,
                ),
            )
        ]

    if chosen_source == "gelbooru":
        gb_tags = " ".join([*raw_tags, _GELBOORU_RATING[inp.rating], "sort:score:desc"])
        query = urlencode({
            "page": "dapi",
            "s": "post",
            "q": "index",
            "json": "1",
            "tags": gb_tags,
            "limit": str(inp.limit),
            "api_key": gb_key,
            "user_id": gb_uid,
        })
        api_url = f"https://gelbooru.com/index.php?{query}"
    else:
        # Danbooru 匿名查询上限 2 个 tag（含 rating），超出时先保主 tag + rating，客户端按 score 排序。
        db_tags = [*raw_tags[:1], _DANBOORU_RATING[inp.rating]]
        api_url = (
            f"https://danbooru.donmai.us/posts.json?"
            f"tags={quote_plus(' '.join(db_tags))}&limit={inp.limit}"
        )

    fetched, err = await fetch_public_response(
        api_url,
        allowed_hosts=_BOORU_ALLOWED_HOSTS,
        max_bytes=2 * 1024 * 1024,
        timeout_s=_SEARCH_TIMEOUT_S,
        resolver=resolver,
        http_client=http_client,
    )
    if err is not None or fetched is None:
        return [
            TextContent(
                type="text",
                text=json.dumps({"ok": False, "source": chosen_source, "error": err or "api_fetch_failed"}, ensure_ascii=False),
            )
        ]
    if int(fetched["status_code"]) >= 400:
        return [
            TextContent(
                type="text",
                text=json.dumps(
                    {"ok": False, "source": chosen_source, "error": f"http_status_{fetched['status_code']}"},
                    ensure_ascii=False,
                ),
            )
        ]

    try:
        payload = json.loads(fetched["body"].decode("utf-8", errors="replace"))
    except ValueError:
        return [
            TextContent(
                type="text",
                text=json.dumps({"ok": False, "source": chosen_source, "error": "invalid_json"}, ensure_ascii=False),
            )
        ]

    posts = _parse_gelbooru_posts(payload) if chosen_source == "gelbooru" else _parse_danbooru_posts(payload)
    header: dict[str, Any] = {
        "ok": True,
        "source": chosen_source,
        "count": len(posts),
        "posts": posts,
    }
    if note:
        header["note"] = note

    if inp.download_index is None:
        return [TextContent(type="text", text=json.dumps(header, ensure_ascii=False))]

    if inp.download_index >= len(posts):
        header["download"] = {"ok": False, "error": "download_index_out_of_range"}
        return [TextContent(type="text", text=json.dumps(header, ensure_ascii=False))]

    chosen = posts[inp.download_index]
    dl_headers = {"Referer": "https://gelbooru.com/"} if chosen_source == "gelbooru" else {}
    img_resp, img_err = await fetch_public_response(
        chosen["file_url"],
        headers=dl_headers,
        allowed_hosts=_BOORU_ALLOWED_HOSTS,
        max_bytes=_BOORU_MAX_IMAGE_BYTES + 1,
        timeout_s=_SEARCH_TIMEOUT_S,
        resolver=resolver,
        http_client=http_client,
    )
    if img_err is not None or img_resp is None or int(img_resp["status_code"]) >= 400:
        header["download"] = {"ok": False, "error": img_err or f"http_status_{img_resp['status_code'] if img_resp else 0}"}
        return [TextContent(type="text", text=json.dumps(header, ensure_ascii=False))]

    img_body = img_resp["body"]
    if img_resp.get("truncated_bytes") or len(img_body) > _BOORU_MAX_IMAGE_BYTES:
        header["download"] = {"ok": False, "error": "image_too_large"}
        return [TextContent(type="text", text=json.dumps(header, ensure_ascii=False))]

    base_dir = scratch_root
    if base_dir is None:
        custom = resolve_custom_dir()
        if custom is None:
            header["download"] = {"ok": False, "error": "scratch_dir_unavailable"}
            return [TextContent(type="text", text=json.dumps(header, ensure_ascii=False))]
        base_dir = custom / "scratch"

    digest = hashlib.sha256(img_body).hexdigest()[:12]
    out_path = base_dir / "booru" / f"{chosen_source}_{chosen.get('id') or 'img'}_{digest}.jpg"
    try:
        preview_bytes, w, h, saved_size = await asyncio.to_thread(
            _save_and_preview_image_sync,
            img_body,
            out_path=out_path,
            perturb=inp.perturb,
        )
    except Exception as exc:
        logger.warning(f"[ACP MCP] booru_search 图片处理失败: {exc}")
        header["download"] = {"ok": False, "error": "image_decode_failed"}
        return [TextContent(type="text", text=json.dumps(header, ensure_ascii=False))]

    header["download"] = {
        "ok": True,
        "index": inp.download_index,
        "local_path": str(out_path),
        "width": w,
        "height": h,
        "byte_size": saved_size,
        "perturbed": inp.perturb,
    }
    return [
        TextContent(type="text", text=json.dumps(header, ensure_ascii=False)),
        TextContent(type="text", text=f"[booru preview #{inp.download_index} saved={out_path}]"),
        ImageContent(
            type="image",
            data=base64.b64encode(preview_bytes).decode("ascii"),
            mimeType="image/jpeg",
        ),
    ]


def _prepare_upload_jpeg_sync(raw_bytes: bytes, *, frame: int | None) -> tuple[bytes, int, int]:
    from PIL import Image

    rgb, used_frame, total_frames = decode_frame_rgb(raw_bytes, frame=frame, rotate=0)
    for max_edge, quality in ((1600, 90), (1200, 82), (800, 72)):
        im = rgb.copy()
        if max(im.size) > max_edge:
            im.thumbnail((max_edge, max_edge), Image.LANCZOS)
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=quality, optimize=True)
        out = buf.getvalue()
        if len(out) <= _SEARCH_UPLOAD_MAX_BYTES:
            return out, used_frame, total_frames
    raise ValueError("image_too_large_for_upload")


def _parse_saucenao_response(data: dict[str, Any]) -> list[dict[str, Any]]:
    hits: list[dict[str, Any]] = []
    for item in data.get("results") or ():
        if not isinstance(item, dict):
            continue
        hdr = item.get("header") or {}
        body = item.get("data") or {}
        try:
            sim = float(hdr.get("similarity") or 0.0)
        except (TypeError, ValueError):
            sim = 0.0
        hits.append({
            "similarity": round(sim, 2),
            "index_name": str(hdr.get("index_name") or ""),
            "title": str(body.get("title") or body.get("source") or ""),
            "author": str(body.get("member_name") or body.get("creator") or body.get("author_name") or ""),
            "characters": str(body.get("characters") or ""),
            "material": str(body.get("material") or ""),
            "urls": list(body.get("ext_urls") or [])[:4],
        })
    hits.sort(key=lambda r: r["similarity"], reverse=True)
    return hits[:6]


def _parse_iqdb_html(raw_html: str) -> list[dict[str, Any]]:
    hits: list[dict[str, Any]] = []
    # IQDB 每个候选结果包在一个 <table> 中，提取匹配链接与相似度百分比。
    for block in re.findall(r"<table[^>]*>.*?</table>", raw_html, flags=re.S | re.I):
        sim_m = re.search(r"(\d{1,3})%\s*similarity", block, flags=re.I)
        if not sim_m:
            continue
        sim = float(sim_m.group(1))
        urls = re.findall(
            r'href="(https?:[^"]+|//(?:danbooru|gelbooru|konachan|yande\.re|sankakucomplex|zerochan)[^"]+)"',
            block,
            flags=re.I,
        )
        norm_urls = [
            html.unescape(("https:" + u) if u.startswith("//") else u)
            for u in urls
        ]
        dedup_urls = list(dict.fromkeys(norm_urls))[:3]
        if not dedup_urls:
            continue
        dims_m = re.search(r"(\d+\s*[×x]\s*\d+)", block)
        hits.append({
            "similarity": sim,
            "urls": dedup_urls,
            "resolution": dims_m.group(1) if dims_m else "",
        })
    hits.sort(key=lambda r: r["similarity"], reverse=True)
    return hits[:6]


def _parse_tracemoe_response(data: dict[str, Any]) -> list[dict[str, Any]]:
    hits: list[dict[str, Any]] = []
    for item in (data.get("result") or [])[:6]:
        if not isinstance(item, dict):
            continue
        anilist = item.get("anilist")
        titles = anilist.get("title") if isinstance(anilist, dict) else {}
        hits.append({
            "similarity": round(float(item.get("similarity") or 0.0) * 100.0, 2),
            "anime_native": str(titles.get("native") or ""),
            "anime_romaji": str(titles.get("romaji") or ""),
            "anime_english": str(titles.get("english") or ""),
            "episode": item.get("episode"),
            "from_sec": round(float(item.get("from") or 0.0), 1),
            "filename": str(item.get("filename") or ""),
        })
    return hits


def _parse_google_vision_response(data: dict[str, Any]) -> dict[str, Any]:
    responses = data.get("responses") or []
    first = responses[0] if responses and isinstance(responses[0], dict) else {}
    web = first.get("webDetection") or {}
    return {
        "best_guess_labels": [
            str(x.get("label") or "") for x in (web.get("bestGuessLabels") or []) if isinstance(x, dict) and x.get("label")
        ][:5],
        "web_entities": [
            {"description": str(x.get("description") or ""), "score": round(float(x.get("score") or 0.0), 3)}
            for x in (web.get("webEntities") or [])
            if isinstance(x, dict) and x.get("description")
        ][:8],
        "pages": [
            {"url": str(x.get("url") or ""), "title": str(x.get("pageTitle") or "")}
            for x in (web.get("pagesWithMatchingImages") or [])
            if isinstance(x, dict) and x.get("url")
        ][:6],
        "full_matching_images": [
            str(x.get("url") or "") for x in (web.get("fullMatchingImages") or []) if isinstance(x, dict) and x.get("url")
        ][:4],
        "partial_matching_images": [
            str(x.get("url") or "") for x in (web.get("partialMatchingImages") or []) if isinstance(x, dict) and x.get("url")
        ][:4],
    }


async def _query_saucenao(client: httpx.AsyncClient, jpeg_bytes: bytes, api_key: str) -> dict[str, Any]:
    resp = await client.post(
        "https://saucenao.com/search.php",
        params={"output_type": "2", "numres": "6", "api_key": api_key},
        files={"file": ("query.jpg", jpeg_bytes, "image/jpeg")},
    )
    if resp.status_code >= 400:
        return {"engine": "saucenao", "ok": False, "error": f"http_status_{resp.status_code}"}
    hits = _parse_saucenao_response(resp.json())
    return {"engine": "saucenao", "ok": True, "hits": hits}


async def _query_iqdb(client: httpx.AsyncClient, jpeg_bytes: bytes) -> dict[str, Any]:
    resp = await client.post(
        "https://iqdb.org/",
        files={"file": ("query.jpg", jpeg_bytes, "image/jpeg")},
    )
    if resp.status_code >= 400:
        return {"engine": "iqdb", "ok": False, "error": f"http_status_{resp.status_code}"}
    hits = _parse_iqdb_html(resp.text)
    return {"engine": "iqdb", "ok": True, "hits": hits}


async def _query_tracemoe(client: httpx.AsyncClient, jpeg_bytes: bytes) -> dict[str, Any]:
    resp = await client.post(
        "https://api.trace.moe/search",
        params={"anilistInfo": ""},
        files={"image": ("query.jpg", jpeg_bytes, "image/jpeg")},
    )
    if resp.status_code >= 400:
        return {"engine": "tracemoe", "ok": False, "error": f"http_status_{resp.status_code}"}
    hits = _parse_tracemoe_response(resp.json())
    return {"engine": "tracemoe", "ok": True, "hits": hits}


async def _query_google_vision(client: httpx.AsyncClient, jpeg_bytes: bytes, api_key: str) -> dict[str, Any]:
    payload = {
        "requests": [
            {
                "image": {"content": base64.b64encode(jpeg_bytes).decode("ascii")},
                "features": [{"type": "WEB_DETECTION", "maxResults": 8}],
            }
        ]
    }
    resp = await client.post(
        "https://vision.googleapis.com/v1/images:annotate",
        params={"key": api_key},
        json=payload,
    )
    if resp.status_code >= 400:
        return {"engine": "google_vision", "ok": False, "error": f"http_status_{resp.status_code}"}
    parsed = _parse_google_vision_response(resp.json())
    return {"engine": "google_vision", "ok": True, **parsed}


async def reverse_image_search_impl(
    inp: ReverseImageSearchInput,
    *,
    store,
    cache,
    scope: CallerScope | None,
    http_client: httpx.AsyncClient | None = None,
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """按当前会话 m:id 执行多引擎以图搜图，禁止传入任意本地磁盘路径。"""
    raw_bytes, _meta, err = load_scoped_message_image(
        store=store,
        cache=cache,
        scope=scope,
        adapter=inp.adapter,
        message_id=inp.message_id,
        idx=inp.idx,
        group_id=inp.group_id,
    )
    if err is not None or raw_bytes is None:
        return {
            "ok": False,
            "message_id": inp.message_id,
            "image_idx": inp.idx,
            "error": err or "not_found",
        }

    try:
        jpeg_bytes, used_frame, total_frames = await asyncio.to_thread(
            _prepare_upload_jpeg_sync, raw_bytes, frame=inp.frame
        )
    except Exception:
        return {
            "ok": False,
            "message_id": inp.message_id,
            "image_idx": inp.idx,
            "error": "image_prepare_failed",
        }

    sn_key = _read_mcp_secret("AGENT_MCP_SAUCENAO_API_KEY", env)
    gv_key = _read_mcp_secret("AGENT_MCP_GOOGLE_VISION_API_KEY", env)

    if inp.engine == "saucenao" and not sn_key:
        return {"ok": False, "error": "missing_saucenao_api_key", "hint": "需要环境变量 AGENT_MCP_SAUCENAO_API_KEY"}
    if inp.engine == "google_vision" and not gv_key:
        return {"ok": False, "error": "missing_google_vision_api_key", "hint": "需要环境变量 AGENT_MCP_GOOGLE_VISION_API_KEY"}

    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(timeout=_SEARCH_TIMEOUT_S, follow_redirects=False)
    results: list[dict[str, Any]] = []
    try:
        async def _run_one(name: str) -> dict[str, Any]:
            try:
                if name == "saucenao":
                    return await _query_saucenao(client, jpeg_bytes, sn_key)
                if name == "iqdb":
                    return await _query_iqdb(client, jpeg_bytes)
                if name == "tracemoe":
                    return await _query_tracemoe(client, jpeg_bytes)
                if name == "google_vision":
                    return await _query_google_vision(client, jpeg_bytes, gv_key)
                return {"engine": name, "ok": False, "error": "unknown_engine"}
            except httpx.TimeoutException:
                return {"engine": name, "ok": False, "error": "request_timeout"}
            except Exception as exc:
                return {"engine": name, "ok": False, "error": f"request_error:{type(exc).__name__}"}

        if inp.engine != "auto":
            results.append(await _run_one(inp.engine))
        else:
            settled = False
            if sn_key:
                sn = await _run_one("saucenao")
                results.append(sn)
                top = max((h.get("similarity", 0.0) for h in sn.get("hits") or ()), default=0.0)
                if sn.get("ok") and top >= 60.0:
                    settled = True
            if not settled:
                iq = await _run_one("iqdb")
                results.append(iq)
                top = max((h.get("similarity", 0.0) for h in iq.get("hits") or ()), default=0.0)
                if iq.get("ok") and top >= 60.0:
                    settled = True
            if not settled and gv_key:
                results.append(await _run_one("google_vision"))
    finally:
        if owns_client:
            await client.aclose()

    any_ok = any(r.get("ok") for r in results)
    return {
        "ok": any_ok,
        "message_id": inp.message_id,
        "image_idx": inp.idx,
        "frame": used_frame,
        "total_frames": total_frames,
        "engines_tried": [r.get("engine") for r in results],
        "results": results,
        "notice": "外部图搜结果仅作线索参考，请结合原图画面交叉核验后再下结论",
    }
