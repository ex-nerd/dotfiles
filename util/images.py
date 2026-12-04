import subprocess
from pathlib import Path

from .app import App

# Used to append "[0]" to the end of a path when checking for greyscale or bit depth on multi-frame formats (PSD, TIFF, etc.)
FRAME_ZERO = f"{chr(91)}0{chr(93)}"


def is_greyscale_image(src: Path, frame_zero: bool = False) -> bool:
    """
    Return True if the image uses a greyscale colorspace.

    Needed because I don't want to convert any greyscale files until the
    MacOS quicklook "only show a black box" bug is fixed.
    """
    target = f"{src}{FRAME_ZERO}" if frame_zero else str(src)
    result = subprocess.run(
        ["magick", "identify", "-format", "%[colorspace]\n", target],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        check=False,
        start_new_session=True,
    )
    if result.returncode != 0:
        return False

    return any(
        "gray" in line.strip().lower()
        for line in result.stdout.splitlines()
        if line.strip()
    )


def get_bit_depth(src: Path, frame_zero: bool = False) -> int:
    """Return the image's bit depth per channel (defaults to 8 if unknown)."""
    target = f"{src}{FRAME_ZERO}" if frame_zero else str(src)
    result = subprocess.run(
        ["magick", "identify", "-format", "%[bit-depth]\n", target],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        check=False,
        start_new_session=True,
    )
    if result.returncode != 0:
        return 8

    depths: list[int] = []
    for line in result.stdout.splitlines():
        token = line.strip().split("/")[0]
        if token.isdigit():
            depths.append(int(token))

    return max(depths) if depths else 8


def is_photoshop_tiff(src: Path) -> bool:
    """Return True if the TIFF embeds Photoshop's layered ImageSourceData (TIFF tag 37724)."""
    result = subprocess.run(
        ["exiftool", "-s3", "-ImageSourceData", str(src)],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        check=False,
        start_new_session=True,
    )
    return bool(result.stdout.strip())


def _magick_png_cmd(*args: str, out: Path, depth: int = 8) -> list[str]:
    """Build an ImageMagick command writing an uncompressed PNG, preserving 16-bit depth."""
    cmd = ["magick", *args]
    if depth > 8:
        cmd.extend(["-depth", "16", "-define", "png:bit-depth=16"])
    cmd.extend(["-define", "png:compression-level=0", str(out)])
    return cmd


def decode_to_png(src: Path, tmp_dir: Path, idx: int, app: App) -> Path | None:
    """Decode formats that cjxl cannot read directly into a lossless PNG intermediate."""
    ext = src.suffix.lower()
    out = tmp_dir / f"{idx}.png"

    if ext == ".psd":
        depth = get_bit_depth(src, frame_zero=True)
        cmd = _magick_png_cmd(f"{src}{FRAME_ZERO}", out=out, depth=depth)
    elif ext in {".tif", ".tiff"}:
        if is_photoshop_tiff(src):
            depth = get_bit_depth(src, frame_zero=True)
            cmd = _magick_png_cmd(f"{src}{FRAME_ZERO}", out=out, depth=depth)
        else:
            depth = get_bit_depth(src, frame_zero=False)
            cmd = _magick_png_cmd(
                str(src),
                "-background",
                "none",
                "-layers",
                "merge",
                "+repage",
                out=out,
                depth=depth,
            )
    elif ext == ".webp":
        depth = get_bit_depth(src, frame_zero=False)
        cmd = _magick_png_cmd(str(src), out=out, depth=depth)
    elif ext in {".heic", ".dng"}:
        cmd = ["/usr/bin/sips", "-s", "format", "png", str(src), "--out", str(out)]
    else:
        return None

    return out if app.run_cmd(cmd) else None


def copy_exif(
    meta_src: Path, dst: Path, app: App, exclude_tags: list[str] | None = None
) -> None:
    """Copy EXIF/XMP/IPTC/GPS metadata without overwriting cjxl's valid codestream color profile."""
    if exclude_tags is None:
        exclude_tags = []
    app.run_cmd(
        [
            "exiftool",
            "-overwrite_original",
            "-TagsFromFile",
            str(meta_src),
            "-all:all",
            *[f"--{tag}" for tag in exclude_tags],
            str(dst),
        ],
        quiet=True,
    )
