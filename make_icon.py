"""Generate a sharp modern .ico for PropertyEnrichment_BatchData.

Strategy: render a single 1024x1024 master at high quality, then downsample
to each target size with LANCZOS. This gives crisp results at every size,
including 16 and 32 px (Explorer's most common renderings).
"""
from PIL import Image, ImageDraw, ImageFilter

MASTER = 1024
SIZES = [16, 24, 32, 48, 64, 128, 256]
OUT = "app.ico"


def hex_to_rgb(h: str) -> tuple[int, int, int]:
    h = h.lstrip("#")
    return tuple(int(h[i : i + 2], 16) for i in (0, 2, 4))


def lerp(a: tuple[int, int, int], b: tuple[int, int, int], t: float) -> tuple[int, int, int]:
    return tuple(int(a[i] + (b[i] - a[i]) * t) for i in range(3))


def render_master() -> Image.Image:
    S = MASTER
    img = Image.new("RGBA", (S, S), (0, 0, 0, 0))

    # --- Background: rounded square, vertical gradient (indigo -> sky blue) ---
    top = hex_to_rgb("#4338CA")  # indigo-700
    bot = hex_to_rgb("#0284C7")  # sky-600
    radius = int(S * 0.18)

    grad = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    gd = ImageDraw.Draw(grad)
    for y in range(S):
        c = lerp(top, bot, y / (S - 1))
        gd.line([(0, y), (S, y)], fill=c + (255,))

    mask = Image.new("L", (S, S), 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, S - 1, S - 1], radius=radius, fill=255)
    img.paste(grad, (0, 0), mask)

    # Subtle inner highlight (top-left) for depth
    hl = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    ImageDraw.Draw(hl).rounded_rectangle(
        [int(S * 0.04), int(S * 0.04), int(S * 0.96), int(S * 0.55)],
        radius=int(S * 0.14),
        fill=(255, 255, 255, 28),
    )
    hl = hl.filter(ImageFilter.GaussianBlur(radius=S * 0.02))
    img = Image.alpha_composite(img, hl)

    d = ImageDraw.Draw(img)

    # --- House: bold, simple, centered. Drawn so it stays legible at 16 px. ---
    cx = S / 2
    cy = S / 2 + S * 0.04

    body_w = S * 0.58
    body_h = S * 0.34
    roof_h = S * 0.26
    roof_overhang = S * 0.05

    body_left = cx - body_w / 2
    body_right = cx + body_w / 2
    body_top = cy - body_h / 2 + S * 0.04
    body_bot = cy + body_h / 2

    # Roof triangle (white)
    roof = [
        (body_left - roof_overhang, body_top + S * 0.005),
        (body_right + roof_overhang, body_top + S * 0.005),
        (cx, body_top - roof_h),
    ]
    d.polygon(roof, fill=(255, 255, 255, 255))

    # Body (white, slightly rounded corners)
    body_r = int(S * 0.025)
    d.rounded_rectangle(
        [body_left, body_top, body_right, body_bot],
        radius=body_r,
        fill=(255, 255, 255, 255),
    )

    # Door (accent color, taller proportions read as a door even when tiny)
    door_w = body_w * 0.26
    door_h = body_h * 0.62
    door_left = cx - door_w / 2
    door_right = cx + door_w / 2
    door_top = body_bot - door_h
    accent = lerp(top, bot, 0.55)
    d.rounded_rectangle(
        [door_left, door_top, door_right, body_bot],
        radius=int(S * 0.015),
        fill=accent + (255, ),
    )

    return img


def main() -> None:
    master = render_master()
    # Save a PNG preview at full res for inspection
    master.save("app_icon_1024.png")

    # Pillow's ICO save uses LANCZOS internally when given `sizes=` with a single
    # master image. (append_images is ignored for ICO format.)
    master.save(OUT, format="ICO", sizes=[(s, s) for s in SIZES])
    print(f"wrote {OUT} with sizes {SIZES} (downsampled from {MASTER}x{MASTER})")


if __name__ == "__main__":
    main()
