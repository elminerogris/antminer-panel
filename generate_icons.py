#!/usr/bin/env python3
"""Generate all Android launcher icon variants from the source image."""
import os
from PIL import Image, ImageDraw, ImageFilter, ImageOps

SRC = r"C:\Users\giova\AppData\Local\Temp\Gemini_Generated_Image_kopyaakopyaakopy.png"
ROOT = r"c:\Users\giova\ElMineroGris"

# Density sizes (pixels) for legacy mipmaps
MIPMAP_SIZES = {
    "mdpi": 48,
    "hdpi": 72,
    "xhdpi": 96,
    "xxhdpi": 144,
    "xxxhdpi": 192,
}

# Adaptive icon foreground: 108dp at xxxhdpi = 432px
ADAPTIVE_SIZE = 432
# Safe zone: 72dp out of 108dp = 66.7%
# We'll use 70% to give a tiny bit more room while keeping content visible
ADAPTIVE_SAFE_RATIO = 0.70

# In-app logo size
LOGO_SIZE = 512


def ensure_dir(path):
    os.makedirs(os.path.dirname(path), exist_ok=True)


def resize_square(img, size):
    """Resize image to a square of the given size, maintaining aspect ratio, centering on transparent bg."""
    img = img.convert("RGBA")
    # Fit within the square, maintaining aspect ratio
    img = ImageOps.fit(img, (size, size), Image.LANCZOS, centering=(0.5, 0.5))
    return img


def make_round(img, size):
    """Create a circular version of the image at the given size."""
    img = resize_square(img, size)
    # Create circular mask
    mask = Image.new("L", (size, size), 0)
    draw = ImageDraw.Draw(mask)
    draw.ellipse([0, 0, size, size], fill=255)
    # Apply mask
    rounded = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    rounded.paste(img, (0, 0), mask)
    return rounded


def make_adaptive_foreground(img, size):
    """Create adaptive icon foreground: content centered in safe zone, transparent border."""
    img = img.convert("RGBA")
    # Target size for the icon content (70% of canvas)
    content_size = int(size * ADAPTIVE_SAFE_RATIO)
    # Resize the icon to fit within content_size
    icon = ImageOps.fit(img, (content_size, content_size), Image.LANCZOS, centering=(0.5, 0.5))
    # Create transparent canvas
    canvas = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    # Center the icon
    offset = (size - content_size) // 2
    canvas.paste(icon, (offset, offset), icon)
    return canvas


def main():
    # Load source
    src = Image.open(SRC)
    print(f"Source: {src.size[0]}x{src.size[1]} {src.mode}")
    src = src.convert("RGBA")

    files_written = []

    # --- Main app mipmaps (square + round) ---
    for density, size in MIPMAP_SIZES.items():
        base = os.path.join(ROOT, "el-minero-gris-android", "app", "src", "main", "res", f"mipmap-{density}")
        sq_path = os.path.join(base, "ic_launcher.png")
        rd_path = os.path.join(base, "ic_launcher_round.png")
        ensure_dir(sq_path)
        ensure_dir(rd_path)
        resize_square(src, size).save(sq_path, "PNG")
        make_round(src, size).save(rd_path, "PNG")
        files_written.append(sq_path)
        files_written.append(rd_path)
        print(f"  mipmap-{density}: {size}x{size} (square + round)")

    # --- Main app adaptive foreground ---
    fg_path = os.path.join(ROOT, "el-minero-gris-android", "app", "src", "main", "res", "drawable-nodpi", "ic_launcher_foreground.png")
    ensure_dir(fg_path)
    make_adaptive_foreground(src, ADAPTIVE_SIZE).save(fg_path, "PNG")
    files_written.append(fg_path)
    print(f"  adaptive foreground: {ADAPTIVE_SIZE}x{ADAPTIVE_SIZE}")

    # --- Main app in-app logo ---
    logo_path = os.path.join(ROOT, "el-minero-gris-android", "app", "src", "main", "res", "drawable", "logo_minergris.png")
    ensure_dir(logo_path)
    resize_square(src, LOGO_SIZE).save(logo_path, "PNG")
    files_written.append(logo_path)
    print(f"  logo_minergris: {LOGO_SIZE}x{LOGO_SIZE}")

    # --- Beta app mipmaps (all densities, square + round) ---
    for density, size in MIPMAP_SIZES.items():
        base = os.path.join(ROOT, "el-minero-gris-android-beta", "app", "src", "main", "res", f"mipmap-{density}")
        sq_path = os.path.join(base, "ic_launcher.png")
        rd_path = os.path.join(base, "ic_launcher_round.png")
        ensure_dir(sq_path)
        ensure_dir(rd_path)
        resize_square(src, size).save(sq_path, "PNG")
        make_round(src, size).save(rd_path, "PNG")
        files_written.append(sq_path)
        files_written.append(rd_path)
        print(f"  beta mipmap-{density}: {size}x{size} (square + round)")

    # --- Beta app in-app logo ---
    beta_logo = os.path.join(ROOT, "el-minero-gris-android-beta", "app", "src", "main", "res", "drawable", "logo_elminerogris.png")
    ensure_dir(beta_logo)
    resize_square(src, LOGO_SIZE).save(beta_logo, "PNG")
    files_written.append(beta_logo)
    print(f"  beta logo_elminerogris: {LOGO_SIZE}x{LOGO_SIZE}")

    # --- Beta app adaptive foreground ---
    beta_fg = os.path.join(ROOT, "el-minero-gris-android-beta", "app", "src", "main", "res", "drawable-nodpi", "ic_launcher_foreground.png")
    ensure_dir(beta_fg)
    make_adaptive_foreground(src, ADAPTIVE_SIZE).save(beta_fg, "PNG")
    files_written.append(beta_fg)
    print(f"  beta adaptive foreground: {ADAPTIVE_SIZE}x{ADAPTIVE_SIZE}")

    # --- Beta app adaptive icon XMLs ---
    beta_res = os.path.join(ROOT, "el-minero-gris-android-beta", "app", "src", "main", "res")

    bg_xml = os.path.join(beta_res, "drawable", "ic_launcher_background.xml")
    os.makedirs(os.path.dirname(bg_xml), exist_ok=True)
    with open(bg_xml, "w", encoding="utf-8") as f:
        f.write(
            '<?xml version="1.0" encoding="utf-8"?>\n'
            '<vector xmlns:android="http://schemas.android.com/apk/res/android"\n'
            '    xmlns:aapt="http://schemas.android.com/aapt"\n'
            '    android:width="108dp"\n'
            '    android:height="108dp"\n'
            '    android:viewportWidth="108"\n'
            '    android:viewportHeight="108">\n'
            '    <path android:pathData="M0,0h108v108h-108z">\n'
            '        <aapt:attr name="android:fillColor">\n'
            '            <gradient\n'
            '                android:type="radial"\n'
            '                android:centerX="54"\n'
            '                android:centerY="45"\n'
            '                android:gradientRadius="68"\n'
            '                android:startColor="#1E2B4D"\n'
            '                android:centerColor="#111625"\n'
            '                android:endColor="#0A0D16" />\n'
            '        </aapt:attr>\n'
            '    </path>\n'
            '</vector>\n'
        )
    files_written.append(bg_xml)
    print(f"  beta ic_launcher_background.xml")

    mono_xml = os.path.join(beta_res, "drawable", "ic_launcher_monochrome.xml")
    os.makedirs(os.path.dirname(mono_xml), exist_ok=True)
    with open(mono_xml, "w", encoding="utf-8") as f:
        f.write(
            '<?xml version="1.0" encoding="utf-8"?>\n'
            '<vector xmlns:android="http://schemas.android.com/apk/res/android"\n'
            '    android:width="108dp"\n'
            '    android:height="108dp"\n'
            '    android:viewportWidth="108"\n'
            '    android:viewportHeight="108">\n'
            '    <path\n'
            '        android:fillColor="#FFFFFFFF"\n'
            '        android:pathData="M54,23 L38,34 L34,58 L41,65 L40,51 L54,36 L68,51 L67,65 L74,58 L70,34 Z" />\n'
            '    <path\n'
            '        android:fillColor="#FFFFFFFF"\n'
            '        android:pathData="M34,63 L25,73 L46,79 L54,84 L62,79 L83,73 L74,63 L65,67 L54,71 L43,67 Z" />\n'
            '</vector>\n'
        )
    files_written.append(mono_xml)
    print(f"  beta ic_launcher_monochrome.xml")

    anydpi = os.path.join(beta_res, "mipmap-anydpi-v26")
    os.makedirs(anydpi, exist_ok=True)
    for name in ("ic_launcher.xml", "ic_launcher_round.xml"):
        adaptive_xml = os.path.join(anydpi, name)
        with open(adaptive_xml, "w", encoding="utf-8") as f:
            f.write(
                '<?xml version="1.0" encoding="utf-8"?>\n'
                '<adaptive-icon xmlns:android="http://schemas.android.com/apk/res/android">\n'
                '    <background android:drawable="@drawable/ic_launcher_background" />\n'
                '    <foreground android:drawable="@drawable/ic_launcher_foreground" />\n'
                '    <monochrome android:drawable="@drawable/ic_launcher_monochrome" />\n'
                '</adaptive-icon>\n'
            )
        files_written.append(adaptive_xml)
        print(f"  beta {name}")

    print(f"\nDone! Wrote {len(files_written)} files.")
    for f in files_written:
        size = os.path.getsize(f)
        print(f"  {size:>8} bytes  {f}")


if __name__ == "__main__":
    main()
