"""
Builds every StormCast icon from one drawing:
  assets/stormcast-icon.svg, assets/stormcast-banner.svg      (README, source art)
  assets/stormcast.png, assets/stormcast.ico                  (Windows app)
  android/.../drawable/ic_launcher*.xml                       (Android vector + adaptive icon)
  android/.../drawable-xhdpi/banner.png                       (Android TV launcher banner)

PNG files are rendered with headless Microsoft Edge or Chrome, so no Python packages are needed.
Run:  python tools/make_icons.py
"""
import os
import struct
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RES = os.path.join(ROOT, "android", "app", "src", "main", "res")

# ----------------------------------------------------------------------------- the drawing
# Each item: (kind, data). kind = "path" | "group". Paths: d, fill, stroke, width, opacity, cap/join.
# Gradients are defined once and written for both SVG and Android vector drawables.

GRADIENTS = {
    "storm": ("radial", dict(cx=54, cy=50, r=70), [(0, "#FFF59D"), (0.35, "#FFD600"), (0.7, "#FFAB00"), (1, "#E65100")]),
    "screen": ("linear", dict(x1=28, y1=32, x2=80, y2=63), [(0, "#0A1440"), (1, "#1D4ED8")]),
    "glow": ("radial", dict(cx=51, cy=47, r=21), [(0, "#D97DD3FC"), (1, "#007DD3FC")]),
    "steel": ("linear", dict(x1=44, y1=0, x2=68, y2=0), [(0, "#78909C"), (0.5, "#ECEFF1"), (1, "#90A4AE")]),
    "wood": ("linear", dict(x1=52, y1=0, x2=56, y2=0), [(0, "#5D3A1A"), (0.5, "#A0522D"), (1, "#4E2E12")]),
}


def rrect(x, y, w, h, r):
    return (f"M{x + r},{y} H{x + w - r} A{r},{r} 0 0 1 {x + w},{y + r} V{y + h - r} "
            f"A{r},{r} 0 0 1 {x + w - r},{y + h} H{x + r} A{r},{r} 0 0 1 {x},{y + h - r} "
            f"V{y + r} A{r},{r} 0 0 1 {x + r},{y} Z")


def circle(cx, cy, r):
    return f"M{cx - r},{cy} A{r},{r} 0 1 0 {cx + r},{cy} A{r},{r} 0 1 0 {cx - r},{cy} Z"


def P(d, fill=None, stroke=None, width=0, opacity=1.0, cap=None, join=None):
    return ("path", dict(d=d, fill=fill, stroke=stroke, width=width, opacity=opacity, cap=cap, join=join))


SWIRL = "#B45309"
BACKGROUND = [
    P(rrect(0, 0, 108, 108, 0.01), fill="url(storm)"),
    P("M14,46 A40,40 0 0 1 70,12", stroke=SWIRL, width=3, opacity=0.55, cap="round"),
    P("M94,62 A40,40 0 0 1 38,96", stroke=SWIRL, width=3, opacity=0.55, cap="round"),
    P("M20,30 A46,46 0 0 1 88,22", stroke=SWIRL, width=2, opacity=0.55, cap="round"),
    P("M88,78 A46,46 0 0 1 20,86", stroke=SWIRL, width=2, opacity=0.55, cap="round"),
    P("M10,66 A44,44 0 0 1 12,40", stroke=SWIRL, width=2.4, opacity=0.55, cap="round"),
    P("M98,42 A44,44 0 0 1 96,68", stroke=SWIRL, width=2.4, opacity=0.55, cap="round"),
] + [P(d, fill="#FFFDE7", stroke=SWIRL, width=0.6, join="round") for d in (
    "M27,14 L36,14 L31,23 L37,23 L24,40 L27,27 L21,27 Z",
    "M84,16 L76,16 L80,24 L74,24 L86,38 L83,27 L89,27 Z",
    "M22,72 L29,72 L26,79 L31,79 L20,94 L22,83 L17,83 Z",
    "M86,72 L79,72 L82,79 L77,79 L88,93 L86,83 L91,83 Z")]

AXE = [  # drawn upright around (54, 48); the group tilts and enlarges it
    P(rrect(52.6, 37, 2.8, 24, 1), fill="url(wood)"),
    P("M52.6,52 L55.4,53.2 M52.6,54 L55.4,55.2 M52.6,56 L55.4,57.2 M52.6,58 L55.4,59.2", stroke="#2E1A08", width=0.7),
    P(rrect(52.2, 60.5, 3.6, 1.8, 0.7), fill="#CFD8DC"),
    P("M56.5,37.5 C59.5,36.4 61.8,34.6 63.2,32.6 C67.8,37 67.8,44.2 63.2,48.6 C61.8,46.6 59.5,44.8 56.5,43.7 Z",
      fill="url(steel)", stroke="#37474F", width=0.6),
    P("M63.6,33.6 C67,37.6 67,43.4 63.6,47.6", stroke="#E0F7FF", width=0.9, cap="round"),
    P(rrect(46.2, 37.2, 5.6, 6.4, 0.8), fill="url(steel)", stroke="#37474F", width=0.6),
    P(rrect(45, 36.6, 1.6, 7.6, 0.5), fill="#B0BEC5", stroke="#37474F", width=0.5),
    P(rrect(51.4, 35.8, 5.2, 9.4, 1), fill="#CFD8DC", stroke="#37474F", width=0.6),
    P("M52.6,38.4 L55.4,38.4 M52.6,40.5 L55.4,40.5 M52.6,42.6 L55.4,42.6", stroke="#78909C", width=0.5),
]

FOREGROUND = [
    P("M49,66 L59,66 L61.5,75.5 L46.5,75.5 Z", fill="#2B2F45"),
    P(rrect(39, 75, 30, 4.5, 2), fill="#1C1F2E"),
    P(rrect(24.5, 28.5, 59, 39, 4), fill="#1C1F2E", stroke="#0B0D16", width=1),
    P(rrect(28, 32, 52, 31, 1.5), fill="url(screen)"),
    P(circle(54, 65.4, 0.9), fill="#FFD600"),
    P(circle(51, 47, 21), fill="url(glow)"),
    ("group", dict(pivot=(54, 48), rotation=32, scale=1.15, translate=(-5, 1.5), items=AXE)),
    P("M31,39 L35,42 L33,44 L38,47", stroke="#BAE6FD", width=0.9, cap="round", join="round"),
    P("M76,52 L72,50 L74,48 L69,46", stroke="#BAE6FD", width=0.9, cap="round", join="round"),
]


# ----------------------------------------------------------------------------- SVG writer
def _svg_color(c):
    if c and c.startswith("#") and len(c) == 9:  # #AARRGGBB -> rgba
        a = int(c[1:3], 16) / 255
        return f"#{c[3:]}", a
    return c, 1.0


def svg_defs():
    out = ["<defs>"]
    for gid, (kind, g, stops) in GRADIENTS.items():
        attrs = " ".join(f'{k}="{v}"' for k, v in g.items())
        tag = "radialGradient" if kind == "radial" else "linearGradient"
        out.append(f'<{tag} id="{gid}" {attrs} gradientUnits="userSpaceOnUse">')
        for off, col in stops:
            c, a = _svg_color(col)
            out.append(f'<stop offset="{off}" stop-color="{c}" stop-opacity="{a:.3f}"/>')
        out.append(f"</{tag}>")
    out.append("</defs>")
    return "\n".join(out)


def svg_items(items):
    out = []
    for kind, p in items:
        if kind == "group":
            (px, py), (tx, ty) = p["pivot"], p["translate"]
            out.append(f'<g transform="translate({px + tx} {py + ty}) scale({p["scale"]}) rotate({p["rotation"]}) '
                       f'translate({-px} {-py})">')
            out.append(svg_items(p["items"]))
            out.append("</g>")
            continue
        fill = p["fill"] or "none"
        if fill.startswith("url("):
            fill = f"url(#{fill[4:-1]})"
        a = [f'd="{p["d"]}"', f'fill="{fill}"']
        if p["stroke"]:
            a += [f'stroke="{p["stroke"]}"', f'stroke-width="{p["width"]}"']
        if p["opacity"] != 1:
            a.append(f'opacity="{p["opacity"]}"')
        if p["cap"]:
            a.append(f'stroke-linecap="{p["cap"]}"')
        if p["join"]:
            a.append(f'stroke-linejoin="{p["join"]}"')
        out.append(f"<path {' '.join(a)}/>")
    return "\n".join(out)


def icon_svg(size=512):
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 108 108" width="{size}" height="{size}">\n'
            f"{svg_defs()}\n{svg_items(BACKGROUND)}\n{svg_items(FOREGROUND)}\n</svg>\n")


def banner_svg(w=320, h=180):
    # icon on the left, name on the right, over the same yellow storm
    return f'''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 320 180" width="{w}" height="{h}">
{svg_defs().replace('id="storm" cx="54" cy="50" r="70"', 'id="storm" cx="160" cy="90" r="190"')}
<rect width="320" height="180" fill="url(#storm)"/>
<g transform="translate(0 36) scale(1)"><g opacity="0.55" fill="none" stroke="{SWIRL}" stroke-linecap="round">
<path d="M120,30 A150,150 0 0 1 310,12" stroke-width="5"/><path d="M200,130 A150,150 0 0 1 20,140" stroke-width="5"/></g></g>
<g transform="translate(14 36) scale(1)">
<svg viewBox="0 0 108 108" width="108" height="108">{svg_items(BACKGROUND[1:])}{svg_items(FOREGROUND)}</svg></g>
<text x="124" y="100" font-family="Segoe UI, Arial, sans-serif" font-weight="800" font-size="35" fill="#1C1F2E">Storm<tspan fill="#1D4ED8">Cast</tspan></text>
<text x="126" y="124" font-family="Segoe UI, Arial, sans-serif" font-weight="600" font-size="13.5" fill="#3E2723">Screen sharing over Wi-Fi</text>
</svg>
'''


# ----------------------------------------------------------------------------- Android vector writer
def _vd_color(c):
    return c


def vd_gradient(gid):
    kind, g, stops = GRADIENTS[gid]
    if kind == "radial":
        head = (f'<gradient android:type="radial" android:centerX="{g["cx"]}" android:centerY="{g["cy"]}" '
                f'android:gradientRadius="{g["r"]}">')
    else:
        head = (f'<gradient android:type="linear" android:startX="{g["x1"]}" android:startY="{g["y1"]}" '
                f'android:endX="{g["x2"]}" android:endY="{g["y2"]}">')
    items = "".join(f'<item android:offset="{o}" android:color="{_vd_color(c)}"/>' for o, c in stops)
    return f"{head}{items}</gradient>"


def vd_items(items, indent="    "):
    out = []
    for kind, p in items:
        if kind == "group":
            (px, py), (tx, ty) = p["pivot"], p["translate"]
            out.append(f'{indent}<group android:pivotX="{px}" android:pivotY="{py}" android:rotation="{p["rotation"]}" '
                       f'android:scaleX="{p["scale"]}" android:scaleY="{p["scale"]}" '
                       f'android:translateX="{tx}" android:translateY="{ty}">')
            out.append(vd_items(p["items"], indent + "    "))
            out.append(f"{indent}</group>")
            continue
        a = [f'android:pathData="{p["d"]}"']
        inner = ""
        if p["fill"] and p["fill"].startswith("url("):
            inner += f'<aapt:attr name="android:fillColor">{vd_gradient(p["fill"][4:-1])}</aapt:attr>'
        elif p["fill"]:
            a.append(f'android:fillColor="{p["fill"]}"')
        if p["stroke"]:
            a += [f'android:strokeColor="{p["stroke"]}"', f'android:strokeWidth="{p["width"]}"']
        if p["opacity"] != 1:
            a += [f'android:fillAlpha="{p["opacity"]}"', f'android:strokeAlpha="{p["opacity"]}"']
        if p["cap"]:
            a.append(f'android:strokeLineCap="{p["cap"]}"')
        if p["join"]:
            a.append(f'android:strokeLineJoin="{p["join"]}"')
        attrs = " ".join(a)
        out.append(f"{indent}<path {attrs}>{inner}</path>" if inner else f"{indent}<path {attrs}/>")
    return "\n".join(out)


def vector(items, wrap_scale=None):
    body = vd_items(items)
    if wrap_scale:
        body = (f'    <group android:pivotX="54" android:pivotY="54" android:scaleX="{wrap_scale}" '
                f'android:scaleY="{wrap_scale}">\n{vd_items(items, "        ")}\n    </group>')
    return ('<?xml version="1.0" encoding="utf-8"?>\n'
            '<!-- Generated by tools/make_icons.py - edit the drawing there. -->\n'
            '<vector xmlns:android="http://schemas.android.com/apk/res/android"\n'
            '    xmlns:aapt="http://schemas.android.com/aapt"\n'
            '    android:width="108dp" android:height="108dp"\n'
            '    android:viewportWidth="108" android:viewportHeight="108">\n'
            f"{body}\n</vector>\n")


ADAPTIVE = ('<?xml version="1.0" encoding="utf-8"?>\n'
            '<adaptive-icon xmlns:android="http://schemas.android.com/apk/res/android">\n'
            '    <background android:drawable="@drawable/ic_launcher_background"/>\n'
            '    <foreground android:drawable="@drawable/ic_launcher_foreground"/>\n'
            '</adaptive-icon>\n')


# ----------------------------------------------------------------------------- PNG / ICO
def find_browser():
    for p in (r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
              r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
              r"C:\Program Files\Google\Chrome\Application\chrome.exe"):
        if os.path.isfile(p):
            return p
    return None


def render_png(svg_text, w, h, out_png):
    browser = find_browser()
    if not browser:
        print("  (no Edge/Chrome found - skipping", os.path.basename(out_png), ")")
        return False
    if os.path.exists(out_png):
        os.remove(out_png)
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        src = os.path.join(tmp, "art.html")
        with open(src, "w", encoding="utf-8") as f:
            f.write("<html><body style='margin:0;background:transparent'>" + svg_text + "</body></html>")
        subprocess.run([browser, "--headless=new", "--disable-gpu", "--hide-scrollbars",
                        f"--user-data-dir={os.path.join(tmp, 'profile')}", "--default-background-color=00000000",
                        f"--window-size={w},{h}", f"--screenshot={out_png}", "file:///" + src.replace("\\", "/")],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60)
        for _ in range(100):  # the browser may finish writing after its launcher exits
            if os.path.isfile(out_png) and os.path.getsize(out_png) > 0:
                time.sleep(0.3)
                return True
            time.sleep(0.2)
    return False


def write_ico(pngs, out_ico):
    """ICO with embedded PNG images (Windows Vista+)."""
    data = [open(p, "rb").read() for _, p in pngs]
    header = struct.pack("<HHH", 0, 1, len(pngs))
    offset = 6 + 16 * len(pngs)
    entries = b""
    for (size, _), blob in zip(pngs, data):
        s = 0 if size >= 256 else size
        entries += struct.pack("<BBBBHHII", s, s, 0, 0, 1, 32, len(blob), offset)
        offset += len(blob)
    with open(out_ico, "wb") as f:
        f.write(header + entries + b"".join(data))


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    print("  wrote", os.path.relpath(path, ROOT))


def main():
    assets = os.path.join(ROOT, "assets")
    write(os.path.join(assets, "stormcast-icon.svg"), icon_svg())
    write(os.path.join(assets, "stormcast-banner.svg"), banner_svg())
    # Android: full icon for Android 7.x, adaptive icon (storm behind, monitor in front) for 8+
    write(os.path.join(RES, "drawable", "ic_launcher.xml"), vector(BACKGROUND + FOREGROUND))
    write(os.path.join(RES, "drawable", "ic_launcher_background.xml"), vector(BACKGROUND))
    write(os.path.join(RES, "drawable", "ic_launcher_foreground.xml"), vector(FOREGROUND, wrap_scale=0.8))
    write(os.path.join(RES, "drawable-anydpi-v26", "ic_launcher.xml"), ADAPTIVE)
    old = os.path.join(RES, "drawable", "banner.xml")
    if os.path.exists(old):
        os.remove(old)
    banner = os.path.join(RES, "drawable-xhdpi", "banner.png")
    os.makedirs(os.path.dirname(banner), exist_ok=True)
    if render_png(banner_svg(320, 180), 320, 180, banner):
        print("  wrote", os.path.relpath(banner, ROOT))
    # Windows: window/taskbar icon
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        pngs = []
        for s in (16, 24, 32, 48, 64, 128, 256):
            p = os.path.join(tmp, f"i{s}.png")
            if render_png(icon_svg(s), s, s, p):
                pngs.append((s, p))
        if pngs:
            write_ico(pngs, os.path.join(assets, "stormcast.ico"))
            print("  wrote assets/stormcast.ico")
    if render_png(icon_svg(256), 256, 256, os.path.join(assets, "stormcast.png")):
        print("  wrote assets/stormcast.png")


if __name__ == "__main__":
    sys.exit(main())
