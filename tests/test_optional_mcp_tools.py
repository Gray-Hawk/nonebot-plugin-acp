"""可选扩展 MCP 工具（mcp_tools.yaml + vision_utils / anime_media / web_read）单元测试。"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

import httpx
from PIL import Image

_SCRATCH = tempfile.TemporaryDirectory()
_ROOT = Path(_SCRATCH.name)
os.environ["LOCALSTORE_DATA_DIR"] = str(_ROOT / "data")
os.environ["AGENT_PLUGIN_CUSTOM_DIR"] = str(_ROOT / "cfg")
(_ROOT / "cfg").mkdir(exist_ok=True)

from tests import _bootstrap  # noqa: F401,E402
from nonebot_plugin_acp.core.mcp_tools import (  # noqa: E402
    NBMCP_AUTO_ALLOW_TOOL_NAMES,
    NBMCP_CORE_TOOL_NAMES,
    NBMCP_NETWORK_OPTIONAL_TOOLS,
    NBMCP_TOOL_NAMES,
    expand_optional_tools,
)
from nonebot_plugin_acp.core.mcp_tools_config import (  # noqa: E402
    McpToolsConfig,
    parse_mcp_tools_config,
)
from nonebot_plugin_acp.core.routing import CallerScope  # noqa: E402
from nonebot_plugin_acp.mcp import server  # noqa: E402
from nonebot_plugin_acp.mcp.tools.anime_media import (  # noqa: E402
    BooruSearchInput,
    ReverseImageSearchInput,
    booru_search_impl,
    reverse_image_search_impl,
)
from nonebot_plugin_acp.mcp.tools.vision_utils import (  # noqa: E402
    DecodeQrCodeInput,
    InspectImageRegionInput,
    _SessionCropRateLimiter,
    decode_qr_code_impl,
    inspect_image_region_impl,
)
from nonebot_plugin_acp.mcp.tools.web_read import (  # noqa: E402
    WebFetchImageInput,
    WebFetchInput,
    validate_public_http_url,
    web_fetch_image_impl,
    web_fetch_impl,
)


def _make_test_png(size: tuple[int, int] = (200, 100), color: tuple[int, int, int] = (220, 40, 40)) -> bytes:
    buf = io.BytesIO()
    im = Image.new("RGB", size, color)
    im.save(buf, format="PNG")
    return buf.getvalue()


def _make_test_gif() -> bytes:
    f0 = Image.new("RGB", (80, 60), (255, 0, 0))
    f1 = Image.new("RGB", (80, 60), (0, 255, 0))
    f2 = Image.new("RGB", (80, 60), (0, 0, 255))
    buf = io.BytesIO()
    f0.save(buf, format="GIF", save_all=True, append_images=[f1, f2], duration=100, loop=0)
    return buf.getvalue()


class _FakeStore:
    def __init__(self, targets: dict[int, tuple[str, str | None, str]], metas: dict[int, list[dict]]) -> None:
        self._targets = targets
        self._metas = metas

    def get_message_targets(self, ids: list[int]) -> dict[int, tuple[str, str | None, str]]:
        return {mid: self._targets[mid] for mid in ids if mid in self._targets}

    def get_message_images_meta(self, ids: list[int]) -> dict[int, list[dict]]:
        return {mid: self._metas.get(mid, []) for mid in ids}


class _FakeCache:
    def __init__(self, blobs: dict[str, tuple[bytes, str]]) -> None:
        self._blobs = blobs

    def get_bytes(self, sha: str):
        return self._blobs.get(sha)


def _group_scope(group_id: str = "1001", adapter: str = "milky") -> CallerScope:
    from types import SimpleNamespace

    cred = SimpleNamespace(
        session_key=f"{adapter}:group:{group_id}",
        session_id=f"sid-{group_id}",
        route=(adapter, False, "9001", group_id),
    )
    return CallerScope(kind="acp", acp=cred)


async def _public_resolver(host: str, port: int):
    return ["93.184.216.34"]


class McpToolsConfigAndRegistrationTests(unittest.TestCase):
    def test_expand_bundles_and_unknowns(self) -> None:
        resolved, unknown = expand_optional_tools(["vision_utils", "web_fetch", "no_such_tool"])
        self.assertEqual(resolved, frozenset({"inspect_image_region", "decode_qr_code", "web_fetch"}))
        self.assertEqual(unknown, ("no_such_tool",))

    def test_security_decoupling_network_tools_not_auto_allowed(self) -> None:
        self.assertTrue(NBMCP_CORE_TOOL_NAMES.issubset(NBMCP_AUTO_ALLOW_TOOL_NAMES))
        self.assertIn("inspect_image_region", NBMCP_AUTO_ALLOW_TOOL_NAMES)
        self.assertIn("decode_qr_code", NBMCP_AUTO_ALLOW_TOOL_NAMES)
        for net_tool in NBMCP_NETWORK_OPTIONAL_TOOLS:
            self.assertNotIn(net_tool, NBMCP_AUTO_ALLOW_TOOL_NAMES)
            self.assertIn(net_tool, NBMCP_TOOL_NAMES)

    def test_parse_empty_and_default(self) -> None:
        self.assertEqual(parse_mcp_tools_config({}).resolved_tools, frozenset({"inspect_image_region", "decode_qr_code"}))
        self.assertEqual(parse_mcp_tools_config({"enabled": []}).resolved_tools, frozenset())
        self.assertEqual(
            parse_mcp_tools_config({"enabled": ["anime_media", "web_read"]}).resolved_tools,
            frozenset({"booru_search", "reverse_image_search", "web_fetch", "web_fetch_image"}),
        )

    def test_server_registration_follows_config_snapshot(self) -> None:
        real_factory = server.FastMCP

        def build_and_list(cfg: McpToolsConfig) -> set[str]:
            holder: dict = {}

            def capture(*args, **kwargs):
                inst = real_factory(*args, **kwargs)
                holder["mcp"] = inst
                return inst

            with patch.object(server, "FastMCP", new=capture), patch.object(
                server, "load_mcp_tools_config", return_value=cfg
            ):
                server.build_mcp_app(
                    message_buffer=None,
                    active_sessions=None,
                    bot_registry=None,
                    message_store=None,
                    image_cache=None,
                )
            return {t.name for t in asyncio.run(holder["mcp"].list_tools())}

        empty_tools = build_and_list(McpToolsConfig(enabled=(), resolved_tools=frozenset()))
        self.assertIn("send_file", empty_tools)
        self.assertNotIn("push_message", empty_tools)
        self.assertNotIn("list_active_sessions", empty_tools)
        self.assertNotIn("inspect_image_region", empty_tools)
        self.assertNotIn("web_fetch", empty_tools)
        self.assertNotIn("web_fetch_image", empty_tools)

        all_cfg = parse_mcp_tools_config({"enabled": ["vision_utils", "anime_media", "web_read"]})
        all_tools = build_and_list(all_cfg)
        for name in ("inspect_image_region", "decode_qr_code", "booru_search", "reverse_image_search", "web_fetch", "web_fetch_image"):
            self.assertIn(name, all_tools)


class VisionUtilsTests(unittest.IsolatedAsyncioTestCase):
    async def test_inspect_image_region_norm_pixel_rotate_and_scope(self) -> None:
        png = _make_test_png((200, 100), (10, 20, 230))
        store = _FakeStore(
            targets={42: ("milky", "1001", "9001")},
            metas={42: [{"idx": 0, "sha256": "sha_png", "mime_type": "image/png", "kind": "image"}]},
        )
        cache = _FakeCache({"sha_png": (png, "image/png")})
        limiter = _SessionCropRateLimiter(window_sec=60.0, max_calls=2)

        # 跨群越权按 not_found
        denied = await inspect_image_region_impl(
            InspectImageRegionInput(adapter="milky", message_id=42, group_id="9999"),
            store=store,
            cache=cache,
            scope=_group_scope("9999"),
            limiter=limiter,
        )
        self.assertEqual(json.loads(denied[0].text)["error"], "not_found")

        # 正常 90° 旋转（200x100 -> 100x200）+ 双区域裁切
        blocks = await inspect_image_region_impl(
            InspectImageRegionInput(
                adapter="milky",
                message_id=42,
                group_id="1001",
                regions=[[0, 0, 500, 500], [500, 500, 1000, 1000]],
                coord_mode="norm1000",
                rotate=90,
            ),
            store=store,
            cache=cache,
            scope=_group_scope("1001"),
            limiter=limiter,
        )
        header = json.loads(blocks[0].text)
        self.assertTrue(header["ok"])
        self.assertEqual(header["orig_size"], [100, 200])
        self.assertEqual(len(header["crops"]), 2)
        self.assertEqual(header["crops"][0]["pixel_box"], [0, 0, 50, 100])
        self.assertEqual(sum(1 for b in blocks if type(b).__name__ == "ImageContent"), 2)

        # 触发同会话滑窗限流（max_calls=2，再呼 2 次后第 3 次被拦）
        await inspect_image_region_impl(
            InspectImageRegionInput(adapter="milky", message_id=42, group_id="1001"),
            store=store,
            cache=cache,
            scope=_group_scope("1001"),
            limiter=limiter,
        )
        throttled = await inspect_image_region_impl(
            InspectImageRegionInput(adapter="milky", message_id=42, group_id="1001"),
            store=store,
            cache=cache,
            scope=_group_scope("1001"),
            limiter=limiter,
        )
        self.assertEqual(json.loads(throttled[0].text)["error"], "rate_limit_exceeded")

    async def test_inspect_animated_frame_selection(self) -> None:
        gif = _make_test_gif()
        store = _FakeStore(
            targets={55: ("milky", "1001", "9001")},
            metas={55: [{"idx": 0, "sha256": "sha_gif", "mime_type": "image/gif", "kind": "image"}]},
        )
        cache = _FakeCache({"sha_gif": (gif, "image/gif")})
        blocks = await inspect_image_region_impl(
            InspectImageRegionInput(adapter="milky", message_id=55, group_id="1001", frame=2),
            store=store,
            cache=cache,
            scope=_group_scope("1001"),
            limiter=_SessionCropRateLimiter(),
        )
        header = json.loads(blocks[0].text)
        self.assertTrue(header["ok"])
        self.assertEqual(header["frame"], 2)
        self.assertEqual(header["total_frames"], 3)

    async def test_inspect_metadata_exif_sanitization_scale_and_region_limit(self) -> None:
        from PIL import PngImagePlugin
        from pydantic import ValidationError

        # 1) 构造含安全 EXIF 与敏感 EXIF（GPSInfo、BodySerialNumber、Artist）的 JPEG
        exif = Image.Exif()
        exif[0x010F] = "Canon"  # Make
        exif[0x0110] = "EOS R5"  # Model
        exif[0x0131] = "Adobe Photoshop"  # Software
        exif[0x0132] = "2026:12:15 15:00:00"  # DateTime
        exif[0x013B] = "Private Photographer"  # Artist -> 应被过滤
        exif[0x8825] = {1: "N", 2: (39, 54, 0)}  # GPSInfo -> 应被过滤
        exif[0xA431] = "SN-99999999"  # BodySerialNumber -> 应被过滤

        jpg_buf = io.BytesIO()
        Image.new("RGB", (1000, 800), (40, 120, 200)).save(jpg_buf, format="JPEG", exif=exif.tobytes())
        jpg_bytes = jpg_buf.getvalue()

        # 2) 构造含 AI 生成 parameters 文本块的 PNG
        png_info = PngImagePlugin.PngInfo()
        png_info.add_text("parameters", "masterpiece, best quality, Steps: 28")
        png_info.add_text("ignored_private_blob", "should-not-appear")
        png_buf = io.BytesIO()
        Image.new("RGB", (600, 600), (90, 90, 90)).save(png_buf, format="PNG", pnginfo=png_info)
        png_bytes = png_buf.getvalue()

        store = _FakeStore(
            targets={60: ("milky", "1001", "9001"), 61: ("milky", "1001", "9001")},
            metas={
                60: [{"idx": 0, "sha256": "sha_exif", "mime_type": "image/jpeg", "kind": "image"}],
                61: [{"idx": 0, "sha256": "sha_pngmeta", "mime_type": "image/png", "kind": "image"}],
            },
        )
        cache = _FakeCache({
            "sha_exif": (jpg_bytes, "image/jpeg"),
            "sha_pngmeta": (png_bytes, "image/png"),
        })

        # 显式 scale=2.0 + 单次 6 个区域（验证上限已从 4 放宽）
        six_regions = [[i * 100, 0, i * 100 + 300, 400] for i in range(6)]
        blocks = await inspect_image_region_impl(
            InspectImageRegionInput(
                adapter="milky",
                message_id=60,
                group_id="1001",
                regions=six_regions,
                coord_mode="norm1000",
                scale=2.0,
                max_edge=2048,
            ),
            store=store,
            cache=cache,
            scope=_group_scope("1001"),
            limiter=_SessionCropRateLimiter(),
        )
        header = json.loads(blocks[0].text)
        self.assertTrue(header["ok"])
        self.assertEqual(header["scale"], 2.0)
        self.assertEqual(len(header["crops"]), 6)
        # 裁切原尺寸 300x320 -> scale=2.0 后应为 600x640
        self.assertEqual(header["crops"][0]["pixel_box"], [0, 0, 300, 320])
        self.assertEqual(header["crops"][0]["output_size"], [600, 640])

        meta = header["metadata"]
        self.assertEqual(meta["format"], "JPEG")
        self.assertEqual(meta["raw_size"], [1000, 800])
        self.assertEqual(meta["exif"]["Make"], "Canon")
        self.assertEqual(meta["exif"]["Model"], "EOS R5")
        self.assertEqual(meta["exif"]["Software"], "Adobe Photoshop")
        self.assertNotIn("GPSInfo", meta["exif"])
        self.assertNotIn("Artist", meta["exif"])
        self.assertNotIn("BodySerialNumber", meta["exif"])

        # 验证 PNG parameters 文本块保留且未知键过滤，同时验证 scale 封顶到 max_edge
        blocks_png = await inspect_image_region_impl(
            InspectImageRegionInput(
                adapter="milky",
                message_id=61,
                group_id="1001",
                scale=3.0,
                max_edge=1000,
            ),
            store=store,
            cache=cache,
            scope=_group_scope("1001"),
            limiter=_SessionCropRateLimiter(),
        )
        header_png = json.loads(blocks_png[0].text)
        self.assertTrue(header_png["ok"])
        self.assertEqual(header_png["crops"][0]["output_size"], [1000, 1000])
        self.assertEqual(header_png["metadata"]["info"]["parameters"], "masterpiece, best quality, Steps: 28")
        self.assertNotIn("ignored_private_blob", header_png["metadata"]["info"])

        # 超过 12 个区域应触发模型校验失败
        with self.assertRaises(ValidationError):
            InspectImageRegionInput(
                adapter="milky",
                message_id=60,
                regions=[[0, 0, 100, 100]] * 13,
            )

    async def test_decode_qr_scope_and_local_zbar(self) -> None:
        png = _make_test_png((120, 120), (255, 255, 255))
        store = _FakeStore(
            targets={70: ("milky", "1001", "9001")},
            metas={70: [{"idx": 0, "sha256": "sha_blank", "mime_type": "image/png", "kind": "image"}]},
        )
        cache = _FakeCache({"sha_blank": (png, "image/png")})

        # 越权拒绝
        denied = await decode_qr_code_impl(
            DecodeQrCodeInput(adapter="milky", message_id=70, group_id="2002"),
            store=store,
            cache=cache,
            scope=_group_scope("2002"),
        )
        self.assertFalse(denied.ok)
        self.assertEqual(denied.error, "not_found")

        # 解码器缺失降级
        missing = await decode_qr_code_impl(
            DecodeQrCodeInput(adapter="milky", message_id=70, group_id="1001"),
            store=store,
            cache=cache,
            scope=_group_scope("1001"),
            zbar_binary="",
        )
        self.assertFalse(missing.ok)
        self.assertEqual(missing.error, "qr_decoder_unavailable")

        # 若本机装了 zbarimg，实跑一次空白图应正常返回 ok=True 且 codes=[]
        if shutil.which("zbarimg"):
            real = await decode_qr_code_impl(
                DecodeQrCodeInput(adapter="milky", message_id=70, group_id="1001"),
                store=store,
                cache=cache,
                scope=_group_scope("1001"),
            )
            self.assertTrue(real.ok)
            self.assertEqual(real.engine, "zbarimg")
            self.assertEqual(real.codes, [])


class WebReadTests(unittest.IsolatedAsyncioTestCase):
    async def test_ssrf_blocks_private_loopback_and_schemes(self) -> None:
        for bad_url in (
            "file:///etc/passwd",
            "http://127.0.0.1:8643/mcp",
            "http://localhost:3080/",
            "http://169.254.169.254/latest/meta-data/",
            "http://10.0.0.1/admin",
            "http://192.168.1.1/",
            "http://[::1]:8080/",
            "https://user:pass@example.com/",
        ):
            _, err = await validate_public_http_url(bad_url)
            self.assertIsNotNone(err, f"should block {bad_url}")

        async def evil_dns(host: str, port: int):
            return ["127.0.0.1"]

        _, err = await validate_public_http_url("https://rebind.example.com/", resolver=evil_dns)
        self.assertEqual(err, "private_or_loopback_ip")

    async def test_web_fetch_blocks_redirect_to_loopback(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(302, headers={"Location": "http://127.0.0.1:8643/mcp"})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            res = await web_fetch_impl(
                WebFetchInput(url="https://example.com/start"),
                resolver=_public_resolver,
                http_client=client,
            )
        self.assertFalse(res.ok)
        self.assertEqual(res.error, "private_or_loopback_ip")

    async def test_web_fetch_extracts_clean_html_and_truncates(self) -> None:
        html_doc = (
            "<html><head><title>测试  标题</title><style>body{color:red}</style></head>"
            "<body><nav>导航栏忽略</nav><main><h1>章节一</h1><p>正文段落内容</p>"
            "<script>alert(1)</script></main><footer>页脚忽略</footer></body></html>"
        )

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, headers={"Content-Type": "text/html; charset=utf-8"}, text=html_doc)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            res = await web_fetch_impl(
                WebFetchInput(url="https://example.com/page", max_chars=500),
                resolver=_public_resolver,
                http_client=client,
            )
        self.assertTrue(res.ok)
        self.assertEqual(res.title, "测试 标题")
        self.assertIn("章节一", res.text)
        self.assertIn("正文段落内容", res.text)
        self.assertNotIn("导航栏忽略", res.text)
        self.assertNotIn("alert(1)", res.text)
        self.assertNotIn("页脚忽略", res.text)
        self.assertEqual(res.images, [])
        self.assertIn("不可信", res.notice)

    async def test_web_fetch_extract_images_prioritizes_meta_and_filters_noise(self) -> None:
        html_doc = (
            "<html><head>"
            "<meta property='og:image' content='https://cdn.example.com/cover.jpg'>"
            "<meta name='twitter:image' content='/tw.png'>"
            "</head><body>"
            "<nav><img src='/nav-logo.png'></nav>"
            "<main>"
            "<img src='data:image/gif;base64,R0lGODlh' data-src='/screenshots/01.webp' alt='  游戏实机截图 1  '>"
            "<img src='https://cdn.example.com/cover.jpg' alt='重复图'>"
            "<img src='/pixel.png' width='1' height='1'>"
            "<img src='/icon.svg'>"
            "<img src='https://cdn.example.com/shot2.png' alt='截图二'>"
            "</main></body></html>"
        )

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, headers={"Content-Type": "text/html; charset=utf-8"}, text=html_doc)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            res = await web_fetch_impl(
                WebFetchInput(url="https://example.com/game/123", extract_images=True),
                resolver=_public_resolver,
                http_client=client,
            )
        self.assertTrue(res.ok)
        urls = [img.url for img in res.images]
        self.assertEqual(
            urls,
            [
                "https://cdn.example.com/cover.jpg",
                "https://example.com/tw.png",
                "https://example.com/screenshots/01.webp",
                "https://cdn.example.com/shot2.png",
            ],
        )
        self.assertEqual(res.images[0].source, "meta")
        self.assertEqual(res.images[2].alt, "游戏实机截图 1")

    async def test_web_fetch_image_saves_verified_image_and_enforces_guards(self) -> None:
        png_bytes = _make_test_png((320, 180), (40, 140, 220))
        seen_referers: list[str | None] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen_referers.append(request.headers.get("referer"))
            path = request.url.path
            if path == "/ok.png":
                return httpx.Response(200, headers={"Content-Type": "image/png"}, content=png_bytes)
            if path == "/html.png":
                return httpx.Response(200, headers={"Content-Type": "text/html"}, text="<html>nope</html>")
            if path == "/fake.png":
                return httpx.Response(200, headers={"Content-Type": "image/png"}, content=b"not-a-real-image")
            if path == "/huge.png":
                return httpx.Response(200, headers={"Content-Type": "image/png"}, content=b"x" * (5 * 1024 * 1024 + 32))
            if path == "/redirect-local":
                return httpx.Response(302, headers={"Location": "http://127.0.0.1:3080/secret.png"})
            return httpx.Response(404)

        scratch = _ROOT / "web_img_scratch"
        scratch.mkdir(exist_ok=True)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            # 1) 正常下载、带 referer、落盘 scratch/web_images 并带缩略预览
            blocks = await web_fetch_image_impl(
                WebFetchImageInput(url="https://cdn.example.com/ok.png", referer="https://store.example.com/app/1"),
                resolver=_public_resolver,
                http_client=client,
                scratch_root=scratch,
            )
            header = json.loads(blocks[0].text)
            self.assertTrue(header["ok"])
            self.assertEqual(header["width"], 320)
            self.assertEqual(header["height"], 180)
            self.assertEqual(header["format"], "png")
            saved = Path(header["local_path"])
            self.assertTrue(saved.is_file())
            self.assertEqual(saved.parent.name, "web_images")
            self.assertEqual(header["media_tag"], f"MEDIA:{saved}")
            self.assertEqual(sum(1 for b in blocks if type(b).__name__ == "ImageContent"), 1)
            self.assertEqual(seen_referers[0], "https://store.example.com/app/1")

            # 2) 非法 referer（私网/回环）被拦截
            bad_ref = await web_fetch_image_impl(
                WebFetchImageInput(url="https://cdn.example.com/ok.png", referer="http://127.0.0.1/admin"),
                resolver=_public_resolver,
                http_client=client,
                scratch_root=scratch,
            )
            self.assertFalse(json.loads(bad_ref[0].text)["ok"])
            self.assertIn("invalid_referer", json.loads(bad_ref[0].text)["error"])

            # 3) HTML 响应 / 假图字节 / 超 5MB / 重定向私网均被拦截
            for path, expected_err in (
                ("/html.png", "unsupported_content_type"),
                ("/fake.png", "image_decode_failed"),
                ("/huge.png", "image_too_large"),
                ("/redirect-local", "private_or_loopback_ip"),
                ("/missing.png", "http_status_404"),
            ):
                res = await web_fetch_image_impl(
                    WebFetchImageInput(url=f"https://cdn.example.com{path}"),
                    resolver=_public_resolver,
                    http_client=client,
                    scratch_root=scratch,
                )
                body = json.loads(res[0].text)
                self.assertFalse(body["ok"], f"expected failure for {path}")
                self.assertEqual(body["error"], expected_err)


class AnimeMediaTests(unittest.IsolatedAsyncioTestCase):
    async def test_booru_search_fallback_and_download_preview(self) -> None:
        sample_png = _make_test_png((64, 64), (80, 160, 240))
        seen_headers: dict[str, str] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == "danbooru.donmai.us":
                return httpx.Response(
                    200,
                    json=[
                        {"id": 1, "score": 99, "rating": "g", "file_url": "https://cdn.donmai.us/a.mp4"},
                        {"id": 2, "score": 50, "rating": "g", "image_width": 64, "image_height": 64,
                         "file_url": "https://cdn.donmai.us/b.png", "tag_string_character": "atri"},
                    ],
                )
            if request.url.host == "cdn.donmai.us":
                seen_headers.update(dict(request.headers))
                return httpx.Response(200, content=sample_png, headers={"Content-Type": "image/png"})
            return httpx.Response(404)

        with tempfile.TemporaryDirectory() as tmp:
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                blocks = await booru_search_impl(
                    BooruSearchInput(tags="atri", source="auto", download_index=0, perturb=True),
                    resolver=_public_resolver,
                    http_client=client,
                    env={},
                    scratch_root=Path(tmp),
                )
            header = json.loads(blocks[0].text)
            self.assertTrue(header["ok"])
            self.assertEqual(header["source"], "danbooru")
            self.assertEqual(header["count"], 1)  # mp4 已过滤
            self.assertTrue(header["download"]["ok"])
            saved = Path(header["download"]["local_path"])
            self.assertTrue(saved.is_file())
            self.assertEqual(list(saved.parent.glob("*.tmp")), [])
            self.assertEqual(sum(1 for b in blocks if type(b).__name__ == "ImageContent"), 1)

    async def test_booru_search_rejects_oversized_image_without_decoding(self) -> None:
        from nonebot_plugin_acp.mcp.tools import anime_media

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == "danbooru.donmai.us":
                return httpx.Response(
                    200,
                    json=[
                        {"id": 9, "score": 88, "rating": "g", "image_width": 2000, "image_height": 2000,
                         "file_url": "https://cdn.donmai.us/huge.png"},
                    ],
                )
            if request.url.host == "cdn.donmai.us":
                return httpx.Response(
                    200,
                    content=b"x" * 2048,
                    headers={"Content-Type": "image/png"},
                )
            return httpx.Response(404)

        with tempfile.TemporaryDirectory() as tmp, \
             patch.object(anime_media, "_BOORU_MAX_IMAGE_BYTES", 1024), \
             patch.object(
                 anime_media,
                 "_save_and_preview_image_sync",
                 side_effect=AssertionError("超限图片不得送入 Pillow 解码"),
             ):
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                blocks = await booru_search_impl(
                    BooruSearchInput(tags="atri", source="danbooru", download_index=0),
                    resolver=_public_resolver,
                    http_client=client,
                    env={},
                    scratch_root=Path(tmp),
                )
        header = json.loads(blocks[0].text)
        self.assertTrue(header["ok"])
        self.assertFalse(header["download"]["ok"])
        self.assertEqual(header["download"]["error"], "image_too_large")

    async def test_reverse_image_search_engines_and_google_vision(self) -> None:
        png = _make_test_png((90, 90), (20, 120, 60))
        store = _FakeStore(
            targets={88: ("milky", "1001", "9001")},
            metas={88: [{"idx": 0, "sha256": "sha_rev", "mime_type": "image/png", "kind": "image"}]},
        )
        cache = _FakeCache({"sha_rev": (png, "image/png")})
        gv_payloads: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == "iqdb.org":
                return httpx.Response(
                    200,
                    text="<table><tr><td>35% similarity</td><td><a href='//danbooru.donmai.us/posts/1'>x</a></td></tr></table>",
                )
            if request.url.host == "vision.googleapis.com":
                body = json.loads(request.content.decode("utf-8"))
                gv_payloads.append(body)
                return httpx.Response(
                    200,
                    json={
                        "responses": [{
                            "webDetection": {
                                "bestGuessLabels": [{"label": "golden retriever"}],
                                "webEntities": [{"description": "Dog", "score": 0.91}],
                                "pagesWithMatchingImages": [{"url": "https://example.com/dog", "pageTitle": "Dog Page"}],
                            }
                        }]
                    },
                )
            if request.url.host == "api.trace.moe":
                return httpx.Response(
                    200,
                    json={
                        "result": [{
                            "similarity": 0.9412,
                            "episode": 3,
                            "from": 120.5,
                            "filename": "ep3.mp4",
                            "anilist": {"title": {"native": "测试番", "romaji": "Test", "english": "Test"}},
                        }]
                    },
                )
            return httpx.Response(404)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            # auto：无 SauceNAO -> 先 IQDB（35% < 60%）-> 自动补跑 google_vision 直传字节
            res = await reverse_image_search_impl(
                ReverseImageSearchInput(adapter="milky", message_id=88, group_id="1001", engine="auto"),
                store=store,
                cache=cache,
                scope=_group_scope("1001"),
                http_client=client,
                env={"AGENT_MCP_GOOGLE_VISION_API_KEY": "fake-gv-key"},
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["engines_tried"], ["iqdb", "google_vision"])
            gv_res = res["results"][1]
            self.assertEqual(gv_res["best_guess_labels"], ["golden retriever"])
            self.assertEqual(gv_res["pages"][0]["url"], "https://example.com/dog")
            # 确认直传 base64 字节而非公网 URL
            img_obj = gv_payloads[0]["requests"][0]["image"]
            self.assertIn("content", img_obj)
            self.assertNotIn("source", img_obj)
            self.assertTrue(len(base64.b64decode(img_obj["content"])) > 0)

            # 显式 tracemoe
            tm = await reverse_image_search_impl(
                ReverseImageSearchInput(adapter="milky", message_id=88, group_id="1001", engine="tracemoe"),
                store=store,
                cache=cache,
                scope=_group_scope("1001"),
                http_client=client,
                env={},
            )
            self.assertTrue(tm["ok"])
            self.assertEqual(tm["results"][0]["hits"][0]["anime_native"], "测试番")

            # 越权隔离
            denied = await reverse_image_search_impl(
                ReverseImageSearchInput(adapter="milky", message_id=88, group_id="9999", engine="iqdb"),
                store=store,
                cache=cache,
                scope=_group_scope("9999"),
                http_client=client,
                env={},
            )
            self.assertFalse(denied["ok"])
            self.assertEqual(denied["error"], "not_found")

    def test_read_mcp_secret_falls_back_to_nonebot_driver_config(self) -> None:
        from types import SimpleNamespace
        from nonebot_plugin_acp.mcp.tools.anime_media import _read_mcp_secret

        fake_driver = SimpleNamespace(config=SimpleNamespace(agent_mcp_gelbooru_api_key="from-nb-dotenv"))
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AGENT_MCP_GELBOORU_API_KEY", None)
            with patch("nonebot.get_driver", return_value=fake_driver):
                self.assertEqual(_read_mcp_secret("AGENT_MCP_GELBOORU_API_KEY"), "from-nb-dotenv")


if __name__ == "__main__":
    unittest.main()
