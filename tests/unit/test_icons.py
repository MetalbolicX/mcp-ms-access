"""S1-S3: server and prompt icons are loaded from the packaged assets and are safe."""

from __future__ import annotations

import asyncio
import base64
import re
import struct
import xml.etree.ElementTree as ET
from importlib.resources import files

import pytest
from mcp.client import Client

from ms_access_mcp.server import build_server

_ASSETS = files("ms_access_mcp").joinpath("assets")

#: The approved icon set in spec order: (filename, MIME type, declared size).
EXPECTED_ICONS = (
    ("icon.svg", "image/svg+xml", "any"),
    ("icon-48.png", "image/png", "48x48"),
    ("icon-128.png", "image/png", "128x128"),
)


def _asset_bytes(filename: str) -> bytes:
    return _ASSETS.joinpath(filename).read_bytes()


def _assert_icons(icons) -> None:
    assert icons is not None
    assert len(icons) == len(EXPECTED_ICONS)
    for icon, (filename, mime_type, size) in zip(icons, EXPECTED_ICONS, strict=True):
        assert icon.mime_type == mime_type
        assert icon.sizes == [size]
        prefix = f"data:{mime_type};base64,"
        assert icon.src.startswith(prefix)
        payload = icon.src[len(prefix) :]
        assert "\n" not in payload
        assert "\r" not in payload
        assert base64.b64decode(payload, validate=True) == _asset_bytes(filename)


def _observe(profile: str):
    """Drive a real in-memory legacy client session and return its public results."""

    async def run():
        server = build_server(profile)
        async with Client(server, mode="legacy") as client:
            initialize_result = client.session.initialize_result
            assert initialize_result is not None
            prompts = await client.list_prompts()
            tools = await client.list_tools()
            return initialize_result, prompts, tools

    return asyncio.run(run())


@pytest.mark.parametrize("profile", ["core", "full"])
def test_initialize_server_info_icons_come_from_packaged_assets(profile):
    """S1/S2: serverInfo.icons carries the SVG and two PNG fallbacks in order."""
    result, _prompts, _tools = _observe(profile)

    _assert_icons(result.server_info.icons)


@pytest.mark.parametrize("profile", ["core", "full"])
def test_prompts_list_every_prompt_carries_the_same_icons(profile):
    """S2: every prompt in prompts/list publishes the same three icons."""
    _result, prompts, _tools = _observe(profile)

    assert len(prompts.prompts) == 5
    for prompt in prompts.prompts:
        _assert_icons(prompt.icons)


@pytest.mark.parametrize("profile", ["core", "full"])
def test_tools_carry_no_icons(profile):
    """S2: tools publish no icons, so tools/list is unchanged."""
    _result, _prompts, tools = _observe(profile)

    assert tools.tools
    assert all(not tool.icons for tool in tools.tools)


def test_packaged_svg_is_well_formed_and_has_no_active_content():
    """S3: the approved SVG parses as XML and contains no script, events or links."""
    raw = _ASSETS.joinpath("icon.svg").read_text(encoding="utf-8")
    root = ET.fromstring(raw)
    lowered = raw.lower()

    assert "<script" not in lowered
    assert "<foreignobject" not in lowered
    assert "<!doctype" not in lowered
    assert "<!entity" not in lowered
    assert "xlink:href" not in lowered
    assert not re.search(r"\son[a-z]+\s*=", lowered)

    for element in root.iter():
        tag = element.tag.rsplit("}", 1)[-1].lower()
        assert tag not in {"script", "foreignobject"}
        for name, value in element.attrib.items():
            attribute = name.rsplit("}", 1)[-1].lower()
            assert attribute != "href"
            assert not re.fullmatch(r"on[a-z]+", attribute)
            lowered_value = value.lower()
            assert "http://" not in lowered_value
            assert "https://" not in lowered_value
            assert "javascript:" not in lowered_value

    without_namespace = lowered.replace('xmlns="http://www.w3.org/2000/svg"', "")
    assert "http://" not in without_namespace
    assert "https://" not in without_namespace


@pytest.mark.parametrize(
    ("filename", "size"),
    [("icon-48.png", 48), ("icon-128.png", 128)],
)
def test_packaged_png_signature_and_ihdr_match_declared_size(filename, size):
    """S3: each PNG has a valid signature and an IHDR width/height of its declared size."""
    data = _asset_bytes(filename)

    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    assert int.from_bytes(data[8:12], "big") == 13
    assert data[12:16] == b"IHDR"
    width, height = struct.unpack(">II", data[16:24])
    assert (width, height) == (size, size)
