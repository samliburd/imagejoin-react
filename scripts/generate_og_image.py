#!/usr/bin/env python3
"""Fetch free nature photos from Wikimedia Commons and capture an OG image of ImageJoin.

Usage:
    uv run --with playwright --with pillow python scripts/generate_og_image.py
    uv run --with playwright --with pillow python scripts/generate_og_image.py --refresh --full-page
"""

from __future__ import annotations

import argparse
import io
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from PIL import Image, ImageFilter
from playwright.sync_api import sync_playwright

REPO_ROOT = Path(__file__).resolve().parent.parent
ASSETS_DIR = REPO_ROOT / "public" / "testimg" / "og"
OUTPUT_PATH = REPO_ROOT / "public" / "img" / "og-image.jpg"

USER_AGENT = "ImageJoinOGGenerator/1.0 (https://imagejoin.app)"
COMMONS_API = "https://commons.wikimedia.org/w/api.php"

TOPICS: list[tuple[str, str]] = [
    ("fox.jpg", "Vulpes vulpes portrait"),
    ("capybara.jpg", "Hydrochoerus hydrochaeris"),
    ("bird.jpg", "Haliaeetus leucocephalus flying"),
    ("waterfall.jpg", "waterfall forest river"),
]

ALLOWED_MIMES = {"image/jpeg", "image/png", "image/webp"}


def fetch_commons_image(query: str, dest: Path, refresh: bool = False) -> Path:
    """Download one suitable image for `query` from Wikimedia Commons into `dest`."""
    if dest.exists() and not refresh:
        print(f"Using cached {dest.relative_to(REPO_ROOT)}")
        return dest

    params = urllib.parse.urlencode(
        {
            "action": "query",
            "generator": "search",
            "gsrnamespace": "6",
            "gsrsearch": f"{query} filetype:bitmap",
            "gsrlimit": "12",
            "prop": "imageinfo",
            "iiprop": "url|mime|size",
            "iiurlwidth": "1200",
            "format": "json",
        }
    )
    req = urllib.request.Request(
        f"{COMMONS_API}?{params}",
        headers={"User-Agent": USER_AGENT},
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = json.loads(resp.read().decode("utf-8"))

    pages = list((data.get("query") or {}).get("pages", {}).values())
    # Prefer landscape-ish bitmaps >= 600px wide
    candidates: list[tuple[int, str]] = []
    for page in pages:
        info_list = page.get("imageinfo") or []
        if not info_list:
            continue
        info = info_list[0]
        if info.get("mime") not in ALLOWED_MIMES:
            continue
        width = info.get("width", 0)
        height = info.get("height", 0)
        if width < 600 or height < 400:
            continue
        url = info.get("thumburl") or info.get("url")
        if url:
            score = width - abs(width - 1200)
            candidates.append((score, url))

    if not candidates:
        raise RuntimeError(
            f"No suitable Wikimedia Commons image found for query: {query!r}"
        )

    candidates.sort(key=lambda item: item[0], reverse=True)
    last_err: Exception | None = None
    for _, url in candidates[:4]:
        try:
            img_req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(img_req, timeout=30) as img_resp:
                dest.write_bytes(img_resp.read())
            print(f"Downloaded {dest.relative_to(REPO_ROOT)} <- {url}")
            return dest
        except (urllib.error.URLError, TimeoutError) as err:
            last_err = err
            continue

    raise RuntimeError(f"Failed to download image for {query!r}: {last_err}")


def wait_for_server(url: str, timeout_s: float = 20.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1.5) as resp:
                if resp.status < 500:
                    return True
        except Exception:
            time.sleep(0.25)
    return False


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Generate ImageJoin OG image with Playwright."
    )
    parser.add_argument(
        "--url", default="http://localhost:5173", help="Localhost app URL"
    )
    parser.add_argument(
        "--output", type=Path, default=OUTPUT_PATH, help="Output JPEG path"
    )
    parser.add_argument(
        "--refresh", action="store_true", help="Re-download Wikimedia images"
    )
    parser.add_argument(
        "--full-page",
        action="store_true",
        help="Capture full scrollable page instead of 1200x630 (@2x = 2400x1260) OG frame",
    )
    parser.add_argument(
        "--orientation",
        choices=("portrait", "landscape", "grid"),
        default="landscape",
        help="Canvas orientation (default: landscape/Row)",
    )
    parser.add_argument(
        "--prod",
        action="store_true",
        help="Downscale final OG image to standard 1200x630 (default is 2400x1260 @2x)",
    )
    args = parser.parse_args()

    ASSETS_DIR.mkdir(parents=True, exist_ok=True)
    args.output.parent.mkdir(parents=True, exist_ok=True)

    image_paths = [
        fetch_commons_image(query, ASSETS_DIR / filename, refresh=args.refresh)
        for filename, query in TOPICS
    ]

    dev_proc: subprocess.Popen[bytes] | None = None
    target_url = args.url
    if not wait_for_server(target_url, timeout_s=1.0):
        port = urllib.parse.urlparse(target_url).port or 5173
        print(f"Starting Vite dev server on port {port}...")
        dev_proc = subprocess.Popen(
            ["yarn", "dev", "--port", str(port), "--strictPort"],
            cwd=REPO_ROOT,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if not wait_for_server(target_url, timeout_s=20.0):
            dev_proc.terminate()
            print(f"Timed out waiting for {target_url}", file=sys.stderr)
            return 1

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch()
            context = browser.new_context(
                viewport={"width": 1400, "height": 800},
                device_scale_factor=2,
            )
            page = context.new_page()
            page.goto(target_url, wait_until="networkidle")

            # Dismiss cookie banner if visible so it doesn't cover the bottom-right corner
            cookie_no = page.locator(".cookie-btn-no")
            if cookie_no.is_visible():
                cookie_no.click()

            # Upload nature photos into the canvas
            page.locator("#upload").set_input_files([str(path) for path in image_paths])

            # Select desired orientation
            aria_by_orientation = {
                "portrait": "Portrait (vertical stack)",
                "landscape": "Landscape (horizontal row)",
                "grid": "Grid (multi-column collage)",
            }
            page.get_by_role(
                "button", name=aria_by_orientation[args.orientation]
            ).click()

            # Wait for canvas to render non-zero dimensions
            page.wait_for_function(
                """() => {
                    const c = document.getElementById('canvas');
                    return c && c.width > 0 && c.height > 0;
                }""",
                timeout=15000,
            )
            # Clear hover/focus so no tooltip lingers in the OG screenshot
            page.evaluate(
                "() => { if (document.activeElement instanceof HTMLElement) document.activeElement.blur(); }"
            )
            page.mouse.move(0, 0)
            page.wait_for_timeout(350)

            png_bytes = page.screenshot(
                type="png",
                full_page=args.full_page,
            )
            browser.close()
    finally:
        if dev_proc is not None:
            dev_proc.terminate()
            try:
                dev_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                dev_proc.kill()

    shot = Image.open(io.BytesIO(png_bytes)).convert("RGB")
    og_w, og_h = (1200, 630) if args.prod else (2400, 1260)
    scale = min(og_w / shot.width, og_h / shot.height)
    fitted_w = round(shot.width * scale)
    fitted_h = round(shot.height * scale)
    resized = shot.resize((fitted_w, fitted_h), Image.Resampling.LANCZOS)
    if args.prod:
        # Subtle sharpening after 2.5x downscale keeps small UI text crisp at 1200x630
        resized = resized.filter(ImageFilter.UnsharpMask(radius=0.6, percent=55, threshold=2))
    else:
        # Light sharpening after 0.7875x downscale keeps 1px borders and text edges crisp at 2400x1260
        resized = resized.filter(ImageFilter.UnsharpMask(radius=0.5, percent=40, threshold=2))

    canvas = Image.new("RGB", (og_w, og_h))
    left_pad = (og_w - fitted_w) // 2
    right_pad = og_w - fitted_w - left_pad
    top_pad = (og_h - fitted_h) // 2
    bottom_pad = og_h - fitted_h - top_pad

    # Extend outer edge strips seamlessly to match the page's exact background gradient
    if left_pad > 0:
        left_strip = resized.crop((0, 0, 1, fitted_h)).resize((left_pad, fitted_h), Image.Resampling.NEAREST)
        canvas.paste(left_strip, (0, top_pad))
    if right_pad > 0:
        right_strip = resized.crop((fitted_w - 1, 0, fitted_w, fitted_h)).resize((right_pad, fitted_h), Image.Resampling.NEAREST)
        canvas.paste(right_strip, (left_pad + fitted_w, top_pad))
    if top_pad > 0:
        top_strip = canvas.crop((0, top_pad, og_w, top_pad + 1)).resize((og_w, top_pad), Image.Resampling.NEAREST)
        canvas.paste(top_strip, (0, 0))
    if bottom_pad > 0:
        bottom_strip = canvas.crop((0, top_pad + fitted_h - 1, og_w, top_pad + fitted_h)).resize((og_w, bottom_pad), Image.Resampling.NEAREST)
        canvas.paste(bottom_strip, (0, top_pad + fitted_h))

    canvas.paste(resized, (left_pad, top_pad))
    canvas.save(
        args.output,
        format="JPEG",
        quality=98,
        subsampling=0,
        optimize=True,
        progressive=True,
    )

    size_kb = os.path.getsize(args.output) / 1024
    display_path = args.output.relative_to(REPO_ROOT) if args.output.is_relative_to(REPO_ROOT) else args.output
    print(f"Saved OG image to {display_path} ({og_w}x{og_h}, {size_kb:.1f} KiB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
