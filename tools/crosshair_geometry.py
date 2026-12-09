"""Measure crosshair geometry in a frame, for the capture-resolution A/B.

Capture now renders at the POV aspect's machine maximum instead of the pro's
own resolution. At a fixed aspect the view and FOV are identical, but the
crosshair is drawn from pixel-valued CVars, so it may or may not keep its
apparent size when the backbuffer grows. This tool measures it:

    python tools/crosshair_geometry.py OLD.mp4 NEW.mp4 --old-time 12.5 --new-time 12.5

Inputs can be videos (a frame is grabbed with ffmpeg at the given time) or
images. For each frame it reports the crosshair's horizontal/vertical span and
thickness in pixels and normalised by frame height (per-mille), then the
new/old ratio. A ratio near 1.0 means the crosshair is resolution-relative
(the max-res capture is equivalent to the pro-res one); a ratio near the
resolution ratio means it is pixel-absolute and needs compensating before the
capture policy is trusted.

The crosshair is isolated in a small square around the frame centre: mask
pixels that differ from the crop's median (background) colour, keep the
connected component crossing the centre, and measure its bounding box. Pass
--color RRGGBB to pin the crosshair colour instead of the contrast heuristic.
"""
from __future__ import annotations

import argparse
import io
import subprocess
import sys
from pathlib import Path

from PIL import Image

VIDEO_SUFFIXES = {".mp4", ".mkv", ".webm", ".mov", ".avi"}


def grab(source: Path, time_s: float, ffmpeg: str) -> Image.Image:
    """A frame at ``time_s``: ffmpeg for videos, Pillow for images."""
    if source.suffix.lower() in VIDEO_SUFFIXES:
        proc = subprocess.run(
            [ffmpeg, "-v", "error", "-ss", f"{time_s:.3f}", "-i", str(source),
             "-frames:v", "1", "-f", "image2pipe", "-vcodec", "png", "-"],
            capture_output=True, check=False,
        )
        if proc.returncode != 0 or not proc.stdout:
            raise SystemExit(
                f"ffmpeg could not grab a frame at {time_s}s from {source}: "
                f"{proc.stderr.decode(errors='replace').strip()}")
        return Image.open(io.BytesIO(proc.stdout)).convert("RGB")
    return Image.open(source).convert("RGB")


def _center_crop(img: Image.Image, half: int) -> tuple[Image.Image, int, int]:
    w, h = img.size
    cx, cy = w // 2, h // 2
    box = (max(0, cx - half), max(0, cy - half),
           min(w, cx + half), min(h, cy + half))
    return img.crop(box), cx - box[0], cy - box[1]


def _median_color(img: Image.Image) -> tuple[int, int, int]:
    med = []
    for band in img.split():
        hist = band.histogram()
        total = sum(hist)
        acc = 0
        for value, count in enumerate(hist):
            acc += count
            if acc * 2 >= total:
                med.append(value)
                break
    return med[0], med[1], med[2]


def _color_distance(a: tuple[int, int, int], b: tuple[int, int, int]) -> int:
    return max(abs(a[0] - b[0]), abs(a[1] - b[1]), abs(a[2] - b[2]))


def _mask(crop: Image.Image, color: tuple[int, int, int] | None,
          background: tuple[int, int, int], threshold: int) -> set[tuple[int, int]]:
    target = color or background
    w, h = crop.size
    px = crop.load()
    out: set[tuple[int, int]] = set()
    for y in range(h):
        for x in range(w):
            p = px[x, y]
            p = (int(p[0]), int(p[1]), int(p[2]))
            if color is not None:
                hit = _color_distance(p, target) <= threshold
            else:
                hit = _color_distance(p, background) > threshold
            if hit:
                out.add((x, y))
    return out


def _component(mask: set[tuple[int, int]], start: tuple[int, int]) -> set[tuple[int, int]]:
    """4-connected component containing ``start`` (or empty when absent)."""
    if start not in mask:
        return set()
    seen = {start}
    stack = [start]
    while stack:
        x, y = stack.pop()
        for nb in ((x + 1, y), (x - 1, y), (x, y + 1), (x, y - 1)):
            if nb in mask and nb not in seen:
                seen.add(nb)
                stack.append(nb)
    return seen


def _bbox_distance(comp: set[tuple[int, int]], cx: int, cy: int) -> int:
    xs = [x for x, _ in comp]
    ys = [y for _, y in comp]
    dx = max(min(xs) - cx, 0, cx - max(xs))
    dy = max(min(ys) - cy, 0, cy - max(ys))
    return max(dx, dy)


def _center_component(mask: set[tuple[int, int]], cx: int, cy: int,
                      max_gap: int = 16) -> set[tuple[int, int]]:
    """Union of the components within ``max_gap`` of the centre.

    A crosshair with a centre gap is several disconnected arms; they are all
    within the gap distance of the centre, while background blobs elsewhere in
    the crop are not.
    """
    comps: list[set[tuple[int, int]]] = []
    seen: set[tuple[int, int]] = set()
    for p in mask:
        if p in seen:
            continue
        comp = _component(mask, p)
        seen |= comp
        comps.append(comp)
    near = [c for c in comps if _bbox_distance(c, cx, cy) <= max_gap]
    if near:
        out: set[tuple[int, int]] = set()
        for c in near:
            out |= c
        return out
    return max(comps, key=len, default=set())


def measure(img: Image.Image, color: tuple[int, int, int] | None,
            threshold: int, crop_half: int | None = None) -> dict[str, float]:
    """Crosshair span/thickness in pixels and per-mille of frame height.

    ``crop_half`` pins the centre crop in pixels; the default scales it with
    the frame. Pin it when comparing two resolutions: a proportional crop
    would count a different amount of background at each one.
    """
    half = crop_half or max(24, min(img.size) // 12)
    crop, cx, cy = _center_crop(img, half)
    bg = _median_color(crop)
    mask = _mask(crop, color, bg, threshold)
    comp = _center_component(mask, cx, cy)

    xs = {x for x, _ in comp}
    ys = {y for _, y in comp}
    span_x = (max(xs) - min(xs) + 1) if xs else 0
    span_y = (max(ys) - min(ys) + 1) if ys else 0

    # Thickness: the widest perpendicular run at a column/row just inside the
    # arm's outer edge (avoids the centre gap and the outline corners).
    thickness = 0
    if xs:
        col = min(xs) + 1
        run = [y for x, y in comp if x == col]
        thickness = (max(run) - min(run) + 1) if run else 0
    if not thickness and ys:
        row = min(ys) + 1
        run = [x for x, y in comp if y == row]
        thickness = (max(run) - min(run) + 1) if run else 0

    h = img.size[1]
    return {
        "height": float(h),
        "span_x": float(span_x),
        "span_y": float(span_y),
        "thickness": float(thickness),
        "pixels": float(len(comp)),
        "span_x_pm": span_x * 1000.0 / h,
        "span_y_pm": span_y * 1000.0 / h,
        "thickness_pm": thickness * 1000.0 / h,
    }


def _fmt(m: dict[str, float]) -> str:
    return (f"frame h={int(m['height'])}  "
            f"span_x={int(m['span_x'])}px ({m['span_x_pm']:.2f}/1000)  "
            f"span_y={int(m['span_y'])}px ({m['span_y_pm']:.2f}/1000)  "
            f"thickness={int(m['thickness'])}px ({m['thickness_pm']:.2f}/1000)  "
            f"mass={int(m['pixels'])}px")


def _parse_color(text: str | None) -> tuple[int, int, int] | None:
    if not text:
        return None
    t = text.strip().lstrip("#")
    if len(t) != 6:
        raise SystemExit(f"--color wants RRGGBB, got {text!r}")
    return int(t[0:2], 16), int(t[2:4], 16), int(t[4:6], 16)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("old", type=Path, help="pro-res footage (image or video)")
    ap.add_argument("new", nargs="?", type=Path,
                    help="max-res footage; omit to measure one frame")
    ap.add_argument("--old-time", type=float, default=0.0)
    ap.add_argument("--new-time", type=float, default=0.0)
    ap.add_argument("--color", help="crosshair colour RRGGBB (default: contrast heuristic)")
    ap.add_argument("--threshold", type=int, default=90,
                    help="channel tolerance for --color, contrast cut otherwise (default 90)")
    ap.add_argument("--crop-half", type=int, default=None,
                    help="centre crop half-size in pixels (default: scales with frame)")
    ap.add_argument("--ffmpeg", default="ffmpeg")
    args = ap.parse_args(argv)

    color = _parse_color(args.color)
    old = measure(grab(args.old, args.old_time, args.ffmpeg), color,
                  args.threshold, args.crop_half)
    print(f"old  {args.old}: {_fmt(old)}")
    if args.new is None:
        return 0
    new = measure(grab(args.new, args.new_time, args.ffmpeg), color,
                  args.threshold, args.crop_half)
    print(f"new  {args.new}: {_fmt(new)}")
    for key in ("span_x_pm", "span_y_pm", "thickness_pm"):
        o, n = old[key], new[key]
        ratio = (n / o) if o else float("inf")
        print(f"  {key}: new/old = {ratio:.3f}")
    if old["pixels"]:
        print(f"  mass: new/old = {new['pixels'] / old['pixels']:.3f} "
              f"(~1.0 = pixel-absolute, ~{(new['height'] / old['height']) ** 2:.2f} "
              f"= resolution-relative)")
    print("  ~1.0 = crosshair is resolution-relative (equivalent); "
          "~frame-height ratio = pixel-absolute (needs compensation)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
