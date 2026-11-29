#!/usr/bin/env python3
"""
Build every app icon from electron/assets/icon.svg (the source of truth).

The design: a violet tile with its top-right corner folded over (the "fold"), holding a film reel with a
play mark (the "reel").

    py scripts/make-icon.py

Needs Pillow and Playwright with Microsoft Edge (the SVG is rasterised by the browser, which handles the
gradients and shadows), and writes:
    electron/assets/icon.png        512 px, window and Linux/macOS builds
    electron/assets/icon.ico        16..256, tray, window, installer
    frontend/public/icon.png|ico    in-app logo and favicon
    build/appx/*.png                Microsoft Store tiles and logos
    extension/icons/icon*.png       the browser extension's toolbar and Web Store icons
    dist/store-assets/*.png         icons to upload to the Microsoft Store and Chrome Web Store listings (not tracked)
"""
import io
import os

from PIL import Image
from playwright.sync_api import sync_playwright

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ASSETS = os.path.join(ROOT, "electron", "assets")
PUBLIC = os.path.join(ROOT, "frontend", "public")
APPX = os.path.join(ROOT, "build", "appx")
SVG = os.path.join(ASSETS, "icon.svg")
STORE_BG = (0x0F, 0x0F, 0x12, 255)  # "backgroundColor" in package.json's appx block


def rasterise(size):
    svg = open(SVG, encoding="utf-8").read().replace("<svg ", f'<svg width="{size}" height="{size}" ', 1)
    with sync_playwright() as p:
        browser = p.chromium.launch(channel="msedge", headless=True)
        page = browser.new_page(viewport={"width": size, "height": size})
        page.set_content(f'<html><body style="margin:0;background:transparent">{svg}</body></html>')
        png = page.screenshot(omit_background=True, clip={"x": 0, "y": 0, "width": size, "height": size})
        browser.close()
    return Image.open(io.BytesIO(png)).convert("RGBA")


master = rasterise(1024)


def at(size):
    return master.resize((size, size), Image.LANCZOS)


os.makedirs(APPX, exist_ok=True)
at(512).save(os.path.join(ASSETS, "icon.png"))
at(256).save(os.path.join(ASSETS, "icon.ico"), sizes=[(s, s) for s in (16, 24, 32, 48, 64, 128, 256)])
if os.path.isdir(PUBLIC):
    at(256).save(os.path.join(PUBLIC, "icon.png"))
    at(256).save(os.path.join(PUBLIC, "icon.ico"), sizes=[(s, s) for s in (16, 32, 48)])

# Store tiles: the tile itself with no empty margin, on its own or centred on the Store background.
tile = master.crop(master.getchannel("A").point(lambda a: 255 if a > 8 else 0).getbbox())


def square(size, pad=0.0):
    out = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    s = int(size * (1 - 2 * pad))
    t = tile.resize((s, s), Image.LANCZOS)
    out.paste(t, ((size - s) // 2, (size - s) // 2), t)
    return out


def wide(w, h):
    out = Image.new("RGBA", (w, h), STORE_BG)
    s = int(h * 0.78)
    t = tile.resize((s, s), Image.LANCZOS)
    out.paste(t, ((w - s) // 2, (h - s) // 2), t)
    return out


square(100).save(os.path.join(APPX, "StoreLogo.png"))
square(88).save(os.path.join(APPX, "Square44x44Logo.png"))
square(300, 0.06).save(os.path.join(APPX, "Square150x150Logo.png"))
wide(620, 300).save(os.path.join(APPX, "Wide310x150Logo.png"))
square(142, 0.06).save(os.path.join(APPX, "SmallTile.png"))
square(620, 0.06).save(os.path.join(APPX, "LargeTile.png"))
# The browser extension uses the same mark.
EXT = os.path.join(ROOT, "extension", "icons")
os.makedirs(EXT, exist_ok=True)
for size in (16, 32, 48, 128):
    at(size).save(os.path.join(EXT, f"icon{size}.png"))

# Listing icons for the two Stores (dist/ is not tracked).
LIST = os.path.join(ROOT, "dist", "store-assets")
os.makedirs(LIST, exist_ok=True)
at(1080).save(os.path.join(LIST, "microsoft-store-icon-1080.png"))
at(300).save(os.path.join(LIST, "microsoft-store-icon-300.png"))
at(128).save(os.path.join(LIST, "chrome-web-store-icon-128.png"))
print("icons written")
