"""Tests for artwork magic-byte sniffing, dimension/aspect/alpha validation, and 2x2 verification sheet."""

from __future__ import annotations

import io
from pathlib import Path

import pytest
from PIL import Image

from steamos_mcp.host.artwork import (
    ArtworkValidationError,
    prepare_artwork_bundle,
    sniff_image_magic,
    validate_artwork_bytes,
)


def _img_bytes(size: tuple[int, int], mode: str = "RGB", color: tuple = (40, 80, 140), fmt: str = "PNG") -> bytes:
    img = Image.new(mode, size, color)
    buf = io.BytesIO()
    img.save(buf, format=fmt)
    return buf.getvalue()


def test_sniff_magic_rejects_html_404() -> None:
    assert sniff_image_magic(b"\x89PNG\r\n\x1a\nrest") == "png"
    assert sniff_image_magic(b"\xff\xd8\xff\xe0rest") == "jpg"
    assert sniff_image_magic(b"RIFF1234WEBPdata") == "webp"
    assert sniff_image_magic(b"<!DOCTYPE html><html>404 Not Found</html>") is None


def test_artwork_validation_rules_and_transparent_logo() -> None:
    # Valid cover 600x900
    cov = validate_artwork_bytes("cover", _img_bytes((600, 900)), "cover.png")
    assert cov.slot == 0 and cov.width == 600 and cov.height == 900

    # Wrong aspect ratio on cover (landscape instead of portrait) -> rejected
    with pytest.raises(ArtworkValidationError, match="aspect ratio"):
        validate_artwork_bytes("cover", _img_bytes((1920, 1080)), "bad_cover.png")

    # Opaque logo (no transparency) -> rejected
    with pytest.raises(ArtworkValidationError, match="transparent PNG"):
        validate_artwork_bytes("logo", _img_bytes((512, 256), mode="RGB"), "opaque_logo.png")

    # Transparent RGBA logo (half transparent) -> accepted
    logo_img = Image.new("RGBA", (512, 256), (0, 0, 0, 0))
    for x in range(100, 400):
        for y in range(80, 180):
            logo_img.putpixel((x, y), (255, 220, 60, 255))
    buf = io.BytesIO()
    logo_img.save(buf, format="PNG")
    logo = validate_artwork_bytes("logo", buf.getvalue(), "logo.png")
    assert logo.slot == 2
    assert logo.transparent_pct > 50.0


def test_prepare_artwork_bundle_builds_2x2_contact_sheet(tmp_path: Path) -> None:
    src = tmp_path / "src"
    src.mkdir()
    (src / "cover.png").write_bytes(_img_bytes((600, 900), color=(200, 50, 50)))
    (src / "hero.png").write_bytes(_img_bytes((1920, 620), color=(50, 180, 70)))
    (src / "header.png").write_bytes(_img_bytes((920, 430), color=(50, 80, 210)))

    logo_img = Image.new("RGBA", (512, 256), (0, 0, 0, 0))
    for x in range(120, 390):
        for y in range(90, 170):
            logo_img.putpixel((x, y), (255, 255, 255, 255))
    logo_img.save(src / "logo.png", format="PNG")

    validated, sheet_path, sheet_bytes = prepare_artwork_bundle(
        appid=3412865662,
        output_dir=tmp_path / "out",
        local_overrides={
            "cover": str(src / "cover.png"),
            "hero": str(src / "hero.png"),
            "logo": str(src / "logo.png"),
            "header": str(src / "header.png"),
        },
    )
    assert [v.slot for v in validated] == [0, 1, 2, 3]
    assert sheet_path.is_file()
    sheet_img = Image.open(io.BytesIO(sheet_bytes))
    assert sheet_img.size == (960, 600)
