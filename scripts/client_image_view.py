"""Create bounded view copies or lossless region crops from local screenshots.

Never overwrites the original screenshot. Default view copy constraints:
- max long edge <= 1600 px
- target file size <= 512 KiB (524,288 bytes)
When pixel-exact UI/chat text is needed, use --crop x,y,w,h to emit a lossless
PNG crop of the relevant region.
"""
from __future__ import annotations

import argparse
import io
import json
from pathlib import Path
from PIL import Image


DEFAULT_OUT_DIR = Path(".cache") / "desktop-check" / "view_copies"


def _parse_crop(spec: str) -> tuple[int, int, int, int]:
    parts = [int(p.strip()) for p in spec.split(",")]
    if len(parts) != 4 or parts[2] <= 0 or parts[3] <= 0:
        raise ValueError("crop must be x,y,w,h with positive width and height")
    return parts[0], parts[1], parts[2], parts[3]


def build_view_copy(
    src: Path,
    out: Path | None = None,
    *,
    max_edge: int = 1600,
    max_bytes: int = 524288,
    crop: tuple[int, int, int, int] | None = None,
) -> dict:
    src_resolved = src.resolve()
    if not src_resolved.is_file():
        raise FileNotFoundError(f"Source image not found: {src_resolved}")

    raw_bytes = src_resolved.read_bytes()
    with Image.open(io.BytesIO(raw_bytes)) as img:
        orig_w, orig_h = img.size
        work = img.copy()

    if crop is not None:
        x, y, w, h = crop
        left = max(0, min(orig_w - 1, x))
        top = max(0, min(orig_h - 1, y))
        right = max(left + 1, min(orig_w, x + w))
        bottom = max(top + 1, min(orig_h, y + h))
        work = work.crop((left, top, right, bottom))

    if max(work.size) > max_edge:
        scale = max_edge / float(max(work.size))
        work = work.resize(
            (max(1, int(round(work.size[0] * scale))), max(1, int(round(work.size[1] * scale)))),
            Image.Resampling.LANCZOS,
        )

    # Prefer lossless PNG when within max_bytes (always ideal for crops/UI text).
    png_buf = io.BytesIO()
    work.save(png_buf, format="PNG", optimize=True)
    png_data = png_buf.getvalue()

    if len(png_data) <= max_bytes:
        out_data = png_data
        out_ext = ".png"
        out_mime = "image/png"
        out_size = work.size
    else:
        rgb = work.convert("RGB")
        out_data = None
        out_size = rgb.size
        for shrink in range(5):
            cur = rgb
            if shrink > 0:
                factor = 0.85 ** shrink
                cur = rgb.resize(
                    (max(1, int(round(rgb.size[0] * factor))), max(1, int(round(rgb.size[1] * factor)))),
                    Image.Resampling.LANCZOS,
                )
            for quality in (85, 78, 70, 62, 54, 46):
                buf = io.BytesIO()
                cur.save(buf, format="JPEG", quality=quality, optimize=True)
                jb = buf.getvalue()
                out_data = jb
                out_size = cur.size
                if len(jb) <= max_bytes:
                    break
            if out_data is not None and len(out_data) <= max_bytes:
                break
        out_ext = ".jpg"
        out_mime = "image/jpeg"

    if out is None:
        tag = f"crop_{crop[0]}_{crop[1]}_{crop[2]}x{crop[3]}" if crop else f"view_{max_edge}"
        out = DEFAULT_OUT_DIR / f"{src_resolved.stem}_{tag}{out_ext}"
    else:
        out = Path(out)
        if out.suffix.lower() not in (".png", ".jpg", ".jpeg"):
            out = out.with_suffix(out_ext)

    out_resolved = out.resolve()
    if out_resolved == src_resolved:
        raise ValueError("Refusing to overwrite original screenshot; choose a distinct output path")

    out_resolved.parent.mkdir(parents=True, exist_ok=True)
    out_resolved.write_bytes(out_data)

    return {
        "source": str(src_resolved),
        "output": str(out_resolved),
        "orig_w": orig_w,
        "orig_h": orig_h,
        "orig_bytes": len(raw_bytes),
        "out_w": out_size[0],
        "out_h": out_size[1],
        "out_bytes": len(out_data),
        "media_type": out_mime,
        "crop": list(crop) if crop else None,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("src", type=Path, help="Original screenshot path (read-only)")
    parser.add_argument("--out", type=Path, default=None, help="Distinct output path for view copy")
    parser.add_argument("--max-edge", type=int, default=1600, help="Max long edge in pixels (default 1600)")
    parser.add_argument("--max-bytes", type=int, default=524288, help="Target max bytes (default 512 KiB)")
    parser.add_argument("--crop", type=str, default=None, help="Optional region crop as x,y,w,h")
    args = parser.parse_args(argv)
    crop_tuple = _parse_crop(args.crop) if args.crop else None
    result = build_view_copy(
        args.src,
        args.out,
        max_edge=args.max_edge,
        max_bytes=args.max_bytes,
        crop=crop_tuple,
    )
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
