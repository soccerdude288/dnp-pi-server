#!/usr/bin/env python3
"""4x6 @ 300 dpi edge-test target. Each edge has 1 mm colour bands (red = outermost 0-1 mm,
then orange, yellow, green, cyan, blue, purple). The outermost colour you can see on the print
tells how much the cut took off that edge; white paper outside red means a gap (not borderless).
Usage: edge-test.py out.png"""
import sys
from PIL import Image, ImageDraw, ImageFont

DPI = 300
W, H = 4 * DPI, 6 * DPI            # portrait 4x6
MM = DPI / 25.4
BANDS = [("red", (230, 0, 0)), ("orange", (255, 140, 0)), ("yellow", (255, 225, 0)),
         ("green", (0, 170, 60)), ("cyan", (0, 200, 230)), ("blue", (0, 60, 220)),
         ("purple", (150, 0, 180))]

img = Image.new("RGB", (W, H), "white")
d = ImageDraw.Draw(img)
for i, (_, rgb) in enumerate(BANDS):          # outer band first, nested rectangles inward
    o = round(i * MM)
    d.rectangle([o, o, W - 1 - o, H - 1 - o], fill=rgb)
inner = round(len(BANDS) * MM)
d.rectangle([inner, inner, W - 1 - inner, H - 1 - inner], fill="white")

def font(size):
    for p in ("/System/Library/Fonts/Supplemental/Arial Bold.ttf", "/System/Library/Fonts/Helvetica.ttc",
              "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"):
        try: return ImageFont.truetype(p, size)
        except OSError: pass
    return ImageFont.load_default()

big, mid, small = font(70), font(46), font(36)
def centre(xy, text, f, fill="black"):
    d.text(xy, text, font=f, fill=fill, anchor="mm")

centre((W / 2, inner + 70), "TOP", big)
centre((W / 2, H - inner - 70), "BOTTOM", big)
for x, label in ((inner + 60, "LEFT"), (W - inner - 60, "RIGHT")):
    t = Image.new("RGBA", (300, 90), (0, 0, 0, 0))
    ImageDraw.Draw(t).text((150, 45), label, font=big, fill="black", anchor="mm")
    t = t.rotate(90 if label == "LEFT" else -90, expand=True)
    img.paste(t, (int(x - t.width / 2), int(H / 2 - t.height / 2)), t)

# crosshair and a 1-inch square (should measure 25.4 mm if scale is 1:1)
cx, cy = W // 2, H // 2 + 250
d.line([cx - 150, cy, cx + 150, cy], fill="black", width=3)
d.line([cx, cy - 150, cx, cy + 150], fill="black", width=3)
d.rectangle([cx - DPI // 2, cy - DPI // 2, cx + DPI // 2, cy + DPI // 2], outline="black", width=3)
centre((cx, cy + DPI // 2 + 40), "1 inch square", small)

# legend
y = 330
centre((cx, y), "DNP 4x6 edge test", mid); y += 80
for i, (name, rgb) in enumerate(BANDS):
    d.rectangle([cx - 260, y - 20, cx - 200, y + 20], fill=rgb, outline="black")
    d.text((cx - 180, y), f"{i}-{i + 1} mm from edge", font=small, fill="black", anchor="lm")
    y += 55
centre((cx, H - 380), "Outermost colour visible = mm trimmed", small)
centre((cx, H - 330), "White outside red = gap (not edge-to-edge)", small)

img.save(sys.argv[1], dpi=(DPI, DPI))
print(sys.argv[1], img.size)
