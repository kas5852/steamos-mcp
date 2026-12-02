"""Steam artwork sourcing (SteamGridDB v2 / local / URL), validation, and 2x2 verification sheet."""

from __future__ import annotations

import base64
import hashlib
import io
import os
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from PIL import Image, ImageDraw

SLOT_SPECS: dict[str, dict[str, Any]] = {
    "cover": {
        "slot": 0,
        "min_w": 300,
        "min_h": 450,
        "aspect_min": 0.55,
        "aspect_max": 0.80,  # 600x900 = 0.667
        "require_alpha": False,
        "sgdb_endpoint": "grids",
        "sgdb_params": {"dimensions": "600x900", "nsfw": "false", "humor": "false"},
    },
    "hero": {
        "slot": 1,
        "min_w": 960,
        "min_h": 300,
        "aspect_min": 2.2,
        "aspect_max": 4.2,  # 3840x1240 = 3.097, 1920x620 = 3.097
        "require_alpha": False,
        "sgdb_endpoint": "heroes",
        "sgdb_params": {"nsfw": "false", "humor": "false"},
    },
    "logo": {
        "slot": 2,
        "min_w": 128,
        "min_h": 64,
        "aspect_min": 0.4,
        "aspect_max": 10.0,
        "require_alpha": True,
        "sgdb_endpoint": "logos",
        "sgdb_params": {"nsfw": "false", "humor": "false"},
    },
    "header": {
        "slot": 3,
        "min_w": 460,
        "min_h": 215,
        "aspect_min": 1.5,
        "aspect_max": 2.6,  # 920x430 = 2.14, 1920x1080 = 1.78
        "require_alpha": False,
        "sgdb_endpoint": "grids",
        "sgdb_params": {"dimensions": "920x430,460x215", "nsfw": "false", "humor": "false"},
    },
}


class ArtworkValidationError(ValueError):
    """Raised when an artwork candidate fails magic-byte, dimension, aspect, or alpha checks."""


@dataclass
class ValidatedArtwork:
    slot_name: str
    slot: int
    fmt: str  # "png" | "jpg"
    width: int
    height: int
    sha256: str
    source: str
    raw_bytes: bytes
    transparent_pct: float
    local_preview_path: Path | None = None

    def to_rpc_slot(self) -> dict[str, Any]:
        return {
            "slot": self.slot,
            "format": self.fmt,
            "data_b64": base64.b64encode(self.raw_bytes).decode("ascii"),
        }

    def to_meta(self) -> dict[str, Any]:
        return {
            "slot_name": self.slot_name,
            "slot": self.slot,
            "format": self.fmt,
            "dimensions": [self.width, self.height],
            "sha256": self.sha256,
            "source": self.source,
            "transparent_pct": self.transparent_pct,
            "local_preview_path": str(self.local_preview_path) if self.local_preview_path else None,
        }


def sniff_image_magic(raw: bytes) -> str | None:
    """Detect PNG, JPEG, or WebP magic bytes (explicitly rejecting HTML/JSON error responses)."""
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "webp"
    return None


def validate_artwork_bytes(
    slot_name: str,
    raw: bytes,
    source: str = "local",
    *,
    strict_dimensions: bool = True,
) -> ValidatedArtwork:
    """Validate image magic bytes, dimensions, aspect ratio, and RGBA transparency for a Steam slot."""
    if slot_name not in SLOT_SPECS:
        raise ArtworkValidationError(f"Unknown artwork slot '{slot_name}'")
    spec = SLOT_SPECS[slot_name]
    magic = sniff_image_magic(raw)
    if magic is None:
        head = raw[:48].decode("utf-8", errors="replace").replace("\n", " ")
        raise ArtworkValidationError(
            f"Slot '{slot_name}' from '{source}' is not a valid PNG/JPEG/WebP image (magic={head!r})"
        )

    try:
        img = Image.open(io.BytesIO(raw))
        img.load()
    except Exception as exc:
        raise ArtworkValidationError(f"Slot '{slot_name}' failed to decode image: {exc}") from exc

    w, h = img.size
    if w <= 0 or h <= 0:
        raise ArtworkValidationError(f"Slot '{slot_name}' has invalid dimensions {w}x{h}")
    if strict_dimensions:
        if w < spec["min_w"] or h < spec["min_h"]:
            raise ArtworkValidationError(
                f"Slot '{slot_name}' too small ({w}x{h}; minimum {spec['min_w']}x{spec['min_h']})"
            )
        aspect = w / h
        if not (spec["aspect_min"] <= aspect <= spec["aspect_max"]):
            raise ArtworkValidationError(
                f"Slot '{slot_name}' aspect ratio {aspect:.2f} ({w}x{h}) outside "
                f"[{spec['aspect_min']}, {spec['aspect_max']}]"
            )

    transparent_pct = 0.0
    if "A" in img.getbands():
        alpha = img.getchannel("A")
        alpha_vals = (
            list(alpha.get_flattened_data()) if hasattr(alpha, "get_flattened_data") else list(alpha.getdata())
        )
        transparent_pixels = sum(1 for a in alpha_vals if a < 250)
        transparent_pct = round(100.0 * transparent_pixels / max(1, len(alpha_vals)), 1)

    if spec["require_alpha"]:
        if "A" not in img.getbands() or transparent_pct < 5.0:
            raise ArtworkValidationError(
                f"Slot 'logo' requires a transparent PNG with alpha channel (transparent_pct={transparent_pct}%)"
            )

    # Convert WebP -> PNG so Steam SetCustomArtworkForApp always receives png or jpg
    out_fmt = magic
    out_bytes = raw
    if magic == "webp" or (spec["require_alpha"] and magic != "png"):
        buf = io.BytesIO()
        img.convert("RGBA" if spec["require_alpha"] else "RGB").save(buf, format="PNG")
        out_bytes = buf.getvalue()
        out_fmt = "png"

    return ValidatedArtwork(
        slot_name=slot_name,
        slot=spec["slot"],
        fmt=out_fmt,
        width=w,
        height=h,
        sha256=hashlib.sha256(out_bytes).hexdigest(),
        source=source,
        raw_bytes=out_bytes,
        transparent_pct=transparent_pct,
    )


def build_contact_sheet(
    items: list[ValidatedArtwork],
    output_path: Path,
    *,
    cell_w: int = 480,
    cell_h: int = 300,
) -> bytes:
    """Build a 2x2 visual verification sheet of applied Steam artwork slots."""
    sheet = Image.new("RGB", (cell_w * 2, cell_h * 2), (24, 26, 32))
    draw = ImageDraw.Draw(sheet)
    positions = {
        "cover": (0, 0),
        "header": (cell_w, 0),
        "hero": (0, cell_h),
        "logo": (cell_w, cell_h),
    }

    for item in items:
        if item.slot_name not in positions:
            continue
        ox, oy = positions[item.slot_name]
        # Draw subtle checkerboard behind logo so transparency is visibly verifiable
        if item.slot_name == "logo":
            for y in range(oy, oy + cell_h, 20):
                for x in range(ox, ox + cell_w, 20):
                    c = (44, 48, 58) if ((x // 20 + y // 20) % 2 == 0) else (32, 35, 44)
                    draw.rectangle([x, y, x + 19, y + 19], fill=c)

        img = Image.open(io.BytesIO(item.raw_bytes)).convert("RGBA")
        img.thumbnail((cell_w - 24, cell_h - 40))
        px = ox + (cell_w - img.size[0]) // 2
        py = oy + 28 + (cell_h - 36 - img.size[1]) // 2
        sheet.paste(img, (px, py), img)
        label = f"slot {item.slot}: {item.slot_name} ({item.width}x{item.height})"
        draw.rectangle([ox, oy, ox + cell_w, oy + 24], fill=(16, 18, 22))
        draw.text((ox + 8, oy + 6), label, fill=(235, 240, 248))

    output_path.parent.mkdir(parents=True, exist_ok=True)
    buf = io.BytesIO()
    sheet.save(buf, format="PNG")
    png_bytes = buf.getvalue()
    output_path.write_bytes(png_bytes)
    return png_bytes


class SteamGridDbClient:
    """Official SteamGridDB API v2 client using STEAMGRIDDB_API_KEY."""

    BASE_URL = "https://www.steamgriddb.com/api/v2"

    def __init__(self, api_key: str | None = None, http_client: httpx.Client | None = None) -> None:
        self.api_key = api_key if api_key is not None else os.environ.get("STEAMGRIDDB_API_KEY", "")
        self._client = http_client

    def _get_json(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        if not self.api_key:
            raise ArtworkValidationError(
                "STEAMGRIDDB_API_KEY is not set; supply local_overrides/URLs or export STEAMGRIDDB_API_KEY."
            )
        headers = {"Authorization": f"Bearer {self.api_key}"}
        if self._client is not None:
            resp = self._client.get(f"{self.BASE_URL}{path}", params=params, headers=headers, timeout=15.0)
        else:
            with httpx.Client(timeout=15.0, follow_redirects=True) as client:
                resp = client.get(f"{self.BASE_URL}{path}", params=params, headers=headers)
        resp.raise_for_status()
        data = resp.json()
        if not data.get("success"):
            raise ArtworkValidationError(f"SteamGridDB API error on {path}: {data}")
        return data

    def search_game_id(self, query: str) -> int:
        encoded = urllib.parse.quote(query.strip(), safe="")
        if not encoded:
            raise ArtworkValidationError("SteamGridDB search query cannot be empty")
        data = self._get_json(f"/search/autocomplete/{encoded}")
        results = data.get("data") or []
        if not results:
            raise ArtworkValidationError(f"No SteamGridDB game found for query '{query}'")
        return int(results[0]["id"])

    def fetch_slot_url(self, game_id: int, slot_name: str) -> str:
        spec = SLOT_SPECS[slot_name]
        data = self._get_json(f"/{spec['sgdb_endpoint']}/game/{game_id}", params=spec["sgdb_params"])
        items = data.get("data") or []
        if not items:
            raise ArtworkValidationError(f"No SteamGridDB '{slot_name}' artwork found for game_id={game_id}")
        return str(items[0]["url"])


def load_artwork_source(source: str, http_client: httpx.Client | None = None) -> bytes:
    """Load artwork bytes from a local file path or HTTP(S) URL."""
    if source.startswith(("http://", "https://")):
        if http_client is not None:
            resp = http_client.get(source, timeout=20.0)
        else:
            with httpx.Client(timeout=20.0, follow_redirects=True) as client:
                resp = client.get(source)
        resp.raise_for_status()
        return resp.content
    p = Path(source).expanduser()
    if not p.is_file():
        raise ArtworkValidationError(f"Artwork file not found: {source}")
    return p.read_bytes()


def prepare_artwork_bundle(
    *,
    appid: int,
    output_dir: Path,
    sgdb_query: str | None = None,
    sgdb_game_id: int | None = None,
    local_overrides: dict[str, str | None] | None = None,
    sgdb_client: SteamGridDbClient | None = None,
    http_client: httpx.Client | None = None,
    strict_dimensions: bool = True,
) -> tuple[list[ValidatedArtwork], Path, bytes]:
    """Fetch, validate, save previews, and build a 2x2 contact sheet for Steam artwork slots."""
    overrides = local_overrides or {}
    game_id = sgdb_game_id
    client = sgdb_client or SteamGridDbClient(http_client=http_client)

    slot_dir = output_dir / f"art_{appid}"
    slot_dir.mkdir(parents=True, exist_ok=True)
    validated: list[ValidatedArtwork] = []

    for slot_name in ("cover", "hero", "logo", "header"):
        src = overrides.get(slot_name)
        if not src and (game_id is not None or sgdb_query):
            if game_id is None and sgdb_query:
                game_id = client.search_game_id(sgdb_query)
            if game_id is not None:
                src = client.fetch_slot_url(game_id, slot_name)
        if not src:
            continue
        raw = load_artwork_source(src, http_client=http_client)
        item = validate_artwork_bytes(slot_name, raw, source=src, strict_dimensions=strict_dimensions)
        preview_path = slot_dir / f"{slot_name}.{item.fmt}"
        preview_path.write_bytes(item.raw_bytes)
        item.local_preview_path = preview_path
        validated.append(item)

    if not validated:
        raise ArtworkValidationError("No artwork slots supplied (provide local_overrides or sgdb_query/sgdb_game_id)")

    sheet_path = slot_dir / "contact_sheet_2x2.png"
    sheet_bytes = build_contact_sheet(validated, sheet_path)
    return validated, sheet_path, sheet_bytes
