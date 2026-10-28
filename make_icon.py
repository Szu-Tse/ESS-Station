import math
from PIL import Image, ImageDraw

S = 1024                                   # 先畫大圖再縮小 (抗鋸齒)
img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
d = ImageDraw.Draw(img)

# 圓角底板
d.rounded_rectangle([40, 40, S - 40, S - 40], radius=200, fill=(30, 41, 59, 255))
d.rounded_rectangle([40, 40, S - 40, S - 40], radius=200, outline=(71, 85, 105, 255), width=24)

# 錶面
cx, cy, R = S // 2, int(S * 0.56), 330
d.ellipse([cx - R, cy - R, cx + R, cy + R], fill=(241, 245, 249, 255))

# 刻度色帶：藍 (低溫) → 綠 → 橘 → 紅 (高溫)，角度 200°~340° 為上半弧
bands = [((59, 130, 246), 200, 240), ((46, 173, 91), 240, 290), ((245, 158, 11), 290, 315), ((214, 69, 69), 315, 340)]
r_out, r_in = R - 40, R - 110
for color, a0, a1 in bands:
    d.pieslice([cx - r_out, cy - r_out, cx + r_out, cy + r_out], a0, a1, fill=color + (255,))
d.ellipse([cx - r_in, cy - r_in, cx + r_in, cy + r_in], fill=(241, 245, 249, 255))

# 刻度線
for i in range(9):
    a = math.radians(200 + i * 140 / 8)
    r1, r2 = r_in - 10, r_in - (60 if i % 2 == 0 else 35)
    d.line([cx + r1 * math.cos(a), cy + r1 * math.sin(a), cx + r2 * math.cos(a), cy + r2 * math.sin(a)],
           fill=(51, 65, 85, 255), width=18 if i % 2 == 0 else 10)

# 指針 (指向 ~300°)
a = math.radians(298)
tip = (cx + (r_in - 20) * math.cos(a), cy + (r_in - 20) * math.sin(a))
perp = a + math.pi / 2
w = 26
base1 = (cx + w * math.cos(perp), cy + w * math.sin(perp))
base2 = (cx - w * math.cos(perp), cy - w * math.sin(perp))
d.polygon([tip, base1, base2], fill=(214, 69, 69, 255))
d.ellipse([cx - 55, cy - 55, cx + 55, cy + 55], fill=(30, 41, 59, 255))
d.ellipse([cx - 22, cy - 22, cx + 22, cy + 22], fill=(148, 163, 184, 255))

# 下方數位顯示窗
d.rounded_rectangle([cx - 170, cy + 120, cx + 170, cy + 230], radius=24, fill=(15, 23, 42, 255))
for i, x in enumerate(range(cx - 130, cx + 131, 65)):
    d.rounded_rectangle([x - 20, cy + 150, x + 20, cy + 200], radius=6,
                        fill=(46, 173, 91, 255) if i < 4 else (71, 85, 105, 255))

img.save("ess_preview.png")
sizes = [16, 20, 24, 32, 40, 48, 64, 128, 256]
img.resize((256, 256), Image.LANCZOS).save("ess.ico", sizes=[(s, s) for s in sizes])
img.resize((256, 256), Image.LANCZOS).save("ess_icon.png")
# 小尺寸預覽
strip = Image.new("RGBA", (16 + 32 + 48 + 64 + 40, 64), (255, 255, 255, 255))
x = 0
for s in (16, 32, 48, 64):
    strip.paste(img.resize((s, s), Image.LANCZOS), (x, 64 - s), img.resize((s, s), Image.LANCZOS)); x += s + 10
strip.save("sizes_preview.png")
print("ok")
