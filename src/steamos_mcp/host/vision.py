"""Host-side vision vault, image inspection, grid-diffing, and optional OCR."""

from __future__ import annotations

import base64
import io
import shutil
import subprocess
from pathlib import Path
from typing import Any

from PIL import Image

from steamos_mcp.protocol import RpcClientError


def _safe_component(value: str, label: str) -> str:
    if not value or value in (".", "..") or any(c in value for c in ("/", "\\", "\x00")):
        raise RpcClientError("ERR_UNSAFE_PATH", f"Unsafe {label} component: {value!r}")
    return value


class VisionVault:
    """Stores captured frames locally on the host and computes luma, crop, diff, and optional OCR."""

    def __init__(self, cache_dir: Path) -> None:
        self.cache_dir = cache_dir
        self._captures: dict[str, Path] = {}

    def _target_dir(self, target: str) -> Path:
        safe_target = _safe_component(target, "target")
        d = (self.cache_dir / safe_target).resolve()
        if not d.is_relative_to(self.cache_dir.resolve()):
            raise RpcClientError("ERR_UNSAFE_PATH", f"Target path escapes cache_dir: {target!r}")
        d.mkdir(parents=True, exist_ok=True)
        return d

    def store_capture(
        self,
        *,
        target: str,
        capture_id: str,
        image_b64: str,
        fmt: str = "jpeg",
        crop: dict[str, int] | None = None,
        diff_against_id: str | None = None,
        run_ocr: bool = False,
    ) -> tuple[dict[str, Any], bytes, str]:
        raw = base64.b64decode(image_b64)
        img = Image.open(io.BytesIO(raw))
        native_w, native_h = img.size

        if crop is not None:
            x = max(0, int(crop.get("x", 0)))
            y = max(0, int(crop.get("y", 0)))
            w = max(1, int(crop.get("w", native_w - x)))
            h = max(1, int(crop.get("h", native_h - y)))
            img = img.crop((x, y, min(native_w, x + w), min(native_h, y + h)))

        out_fmt = "PNG" if fmt.lower() == "png" else "JPEG"
        ext = "png" if out_fmt == "PNG" else "jpg"
        mime = "image/png" if out_fmt == "PNG" else "image/jpeg"
        if out_fmt == "JPEG" and img.mode not in ("RGB", "L"):
            img = img.convert("RGB")

        buf = io.BytesIO()
        if out_fmt == "JPEG":
            img.save(buf, format="JPEG", quality=82)
        else:
            img.save(buf, format="PNG")
        out_bytes = buf.getvalue()

        safe_capture_id = _safe_component(capture_id, "capture_id")
        local_path = self._target_dir(target) / f"{safe_capture_id}.{ext}"
        local_path.write_bytes(out_bytes)
        self._captures[safe_capture_id] = local_path

        gray = img.convert("L")
        pixels = list(gray.get_flattened_data()) if hasattr(gray, "get_flattened_data") else list(gray.getdata())
        mean_luma = round(sum(pixels) / max(1, len(pixels)), 1)
        is_black = mean_luma < 5.0

        diff_info = None
        if diff_against_id and diff_against_id in self._captures:
            prev_path = self._captures[diff_against_id]
            if prev_path.is_file():
                diff_info = compute_grid_diff(Image.open(prev_path), img)

        ocr_text = None
        if run_ocr and shutil.which("tesseract"):
            proc = subprocess.run(
                ["tesseract", str(local_path), "stdout", "--psm", "11"],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=15.0,
                check=False,
            )
            if proc.returncode == 0:
                ocr_text = proc.stdout.decode("utf-8", errors="replace").strip()

        meta = {
            "capture_id": capture_id,
            "local_path": str(local_path),
            "native_size": [native_w, native_h],
            "image_size": [img.size[0], img.size[1]],
            "mean_luma": mean_luma,
            "is_black_frame": is_black,
            "diff": diff_info,
            "ocr_text": ocr_text,
        }
        return meta, out_bytes, mime


def compute_grid_diff(img_a: Image.Image, img_b: Image.Image, cols: int = 16, rows: int = 10) -> dict[str, Any]:
    """Compute mean absolute difference (%) and changed tile count across a 16x10 luma grid."""
    ga = img_a.convert("L").resize((cols, rows))
    gb = img_b.convert("L").resize((cols, rows))
    pa = list(ga.get_flattened_data()) if hasattr(ga, "get_flattened_data") else list(ga.getdata())
    pb = list(gb.get_flattened_data()) if hasattr(gb, "get_flattened_data") else list(gb.getdata())
    diffs = [abs(a - b) for a, b in zip(pa, pb, strict=True)]
    mad_pct = round(100.0 * (sum(diffs) / max(1, len(diffs))) / 255.0, 2)
    changed_tiles = sum(1 for d in diffs if d >= 10)
    return {"mad_pct": mad_pct, f"changed_tiles_{cols}x{rows}": changed_tiles}
