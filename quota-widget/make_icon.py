# Generate the Claude Quota widget icon: a dark rounded tile with a ring "gauge"
# (green->orange->red gradient) and a small Claude-style spark in the middle.
# Produces claude_quota.ico (multi-size) + a preview PNG.
import math
from PIL import Image, ImageDraw

SS = 4                      # supersample for smooth edges
S  = 256
D  = S * SS
CX = CY = D // 2

BG    = (30, 31, 34, 255)
TRACK = (52, 54, 59, 255)
G     = (63, 185, 80)
O     = (210, 153, 34)
R_    = (248, 81, 73)
SPARK = (217, 119, 87)      # Claude orange

PCT = 68                    # arc fill shown on the icon


def lerp(a, b, t):
    return tuple(int(a[i] + (b[i] - a[i]) * t) for i in range(3))


def grad(f):                # 0..1 along the ring -> green->orange->red
    f = max(0.0, min(1.0, f))
    return lerp(G, O, f / 0.7) if f < 0.7 else lerp(O, R_, (f - 0.7) / 0.3)


img = Image.new("RGBA", (D, D), (0, 0, 0, 0))
dr = ImageDraw.Draw(img)

# rounded tile background
m = int(D * 0.045)
dr.rounded_rectangle([m, m, D - m, D - m], radius=int(D * 0.22), fill=BG)

# ring gauge
R = int(D * 0.33)
w = int(D * 0.105)
bbox = [CX - R, CY - R, CX + R, CY + R]
dr.arc(bbox, 0, 360, fill=TRACK, width=w)

start = -90.0
sweep = PCT / 100.0 * 360.0
step = 0.5
a = 0.0
while a < sweep:
    ang = start + a
    f = a / 360.0
    dr.arc(bbox, ang, ang + step + 0.6, fill=grad(f) + (255,), width=w)
    a += step

# rounded caps at both ends of the progress arc
rcap = w // 2
for ang, col in ((start, grad(0.0)), (start + sweep, grad(sweep / 360.0))):
    px = CX + R * math.cos(math.radians(ang))
    py = CY + R * math.sin(math.radians(ang))
    dr.ellipse([px - rcap, py - rcap, px + rcap, py + rcap], fill=col + (255,))

# Claude-style spark in the center: tapered rays
def spark(cx, cy, r_out, r_in, n, width_deg, col):
    for k in range(n):
        ang = math.radians(k * 360.0 / n)
        ox, oy = math.cos(ang), math.sin(ang)
        # perpendicular for the tapered base
        px, py = -oy, ox
        bw = math.radians(width_deg)
        base = r_in
        bx1 = cx + base * math.cos(ang - bw)
        by1 = cy + base * math.sin(ang - bw)
        bx2 = cx + base * math.cos(ang + bw)
        by2 = cy + base * math.sin(ang + bw)
        tx = cx + r_out * ox
        ty = cy + r_out * oy
        dr.polygon([(bx1, by1), (tx, ty), (bx2, by2)], fill=col + (255,))

spark(CX, CY, int(D * 0.165), int(D * 0.045), 8, 11, SPARK)
spark(CX, CY, int(D * 0.115), int(D * 0.04), 8, 9, SPARK)   # offset shorter rays
dr.ellipse([CX - int(D*0.028), CY - int(D*0.028),
            CX + int(D*0.028), CY + int(D*0.028)], fill=SPARK + (255,))

# downsample
icon = img.resize((S, S), Image.LANCZOS)
icon.save("claude_quota_preview.png")
icon.save("claude_quota.ico",
          sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
print("wrote claude_quota.ico + claude_quota_preview.png")
