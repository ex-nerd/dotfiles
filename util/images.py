import json
import re
import subprocess
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .app import App

# Used to append "[0]" to the end of a path when checking for greyscale or bit depth on multi-frame formats (PSD, TIFF, etc.)
FRAME_ZERO = f"{chr(91)}0{chr(93)}"

# List of metadata keys I care about (including location & ExifTool Geolocation tags)
XMP_METADATA_KEYS: tuple[str, ...] = (
    "DateTimeOriginal",
    "OffsetTimeOriginal",
    "SubSecDateTimeOriginal",
    "GPSLatitude",
    "GPSLongitude",
    "GPSAltitude",
    "GPSAltitudeRef",
    "GPSVersionID",
    "Description",
    "ImageDescription",
    "Rating",
    "ColorLabel",
    "Subject",
    "City",
    "State",
    "ProvinceState",
    "Country",
    "CountryCode",
    "Country-Code",
    "GeolocationCity",
    "GeolocationRegion",
    "GeolocationCountry",
    "GeolocationTimeZone",
)


def parse_datetime_string(dt_str: object) -> tuple[str, str, str]:
    """Parse a composite or standard datetime string into (base_dt, subsec, tz)."""
    if not dt_str:
        return "", "", ""

    s = str(dt_str).strip()
    if not s:
        return "", "", ""

    s = s.replace("T", " ")

    match = re.match(r"^(\d{4})-(\d{2})-(\d{2})(.*)$", s)
    if match:
        s = f"{match.group(1)}:{match.group(2)}:{match.group(3)}{match.group(4)}"

    tz_match = re.search(r"([+-]\d{2}:\d{2}|Z)$", s)
    tz = tz_match.group(1) if tz_match else ""
    if tz:
        s = s[: -len(tz)].strip()

    subsec_match = re.search(r"\.(\d+)$", s)
    subsec = subsec_match.group(1) if subsec_match else ""
    if subsec:
        s = s[: -len(subsec) - 1].strip()

    base_dt = s.strip()
    return base_dt, subsec, tz


def calculate_offset_from_timezone(
    tz_name: str, base_dt_str: str, app: App | None = None
) -> str:
    """Calculate numeric timezone offset (e.g., '+02:00') for IANA tz_name and datetime."""
    if not tz_name or not base_dt_str:
        return ""
    try:
        dt_naive = datetime.strptime(base_dt_str, "%Y:%m:%d %H:%M:%S")
        tz = ZoneInfo(tz_name.strip())
        dt_aware = dt_naive.replace(tzinfo=tz)
        offset = dt_aware.utcoffset()
        if offset is not None:
            total_seconds = int(offset.total_seconds())
            sign = "+" if total_seconds >= 0 else "-"
            total_seconds = abs(total_seconds)
            hours = total_seconds // 3600
            minutes = (total_seconds % 3600) // 60
            return f"{sign}{hours:02d}:{minutes:02d}"
    except Exception as exc:  # noqa: BLE001
        msg = f"Failed to calculate timezone offset for {tz_name}: {exc}"
        if app is not None:
            app.warn(msg)
        else:
            print(f"  [Warning] {msg}")
    return ""


def find_meta_value(meta_dict: Mapping[str, Any], key: str) -> Any:
    """Find a metadata key in `meta_dict` ignoring case and namespace prefixes."""
    lower_key = key.lower()
    suffix_key = f":{key}"
    for k, v in meta_dict.items():
        if k.lower() == lower_key or k.endswith(suffix_key) or lower_key in k.lower():
            return v
    return None


def get_metadata_dict(file_path: Path, app: App) -> dict[str, Any]:
    """Extract metadata tags and evaluate ExifTool's built-in Geolocation API into a dict."""
    cmd = (
        ["exiftool", "-j", "-api", "geolocation"]
        + [f"-{key}" for key in XMP_METADATA_KEYS]
        + [str(file_path)]
    )
    ok, stdout = app.run_cmd(cmd, quiet=True, capture_output=True)
    if not ok:
        app.warn(f"Failed to read metadata from {file_path}")
        return {}

    try:
        data = json.loads(stdout)
        if data and isinstance(data, list) and isinstance(data[0], dict):
            return data[0]
    except Exception as exc:  # noqa: BLE001
        app.warn(f"Failed to parse metadata JSON from {file_path}: {exc}")
    return {}


def is_altitude_zero(alt_val: object) -> bool:
    """Return True if GPS altitude is zero, empty, or a zero-value string."""
    if alt_val is None:
        return True

    val_str = str(alt_val).strip()
    if not val_str:
        return True

    numeric_match = re.match(r"^([\d\.]+)(?:/(\d+))?", val_str)
    if numeric_match:
        try:
            num = float(numeric_match.group(1))
            den = float(numeric_match.group(2)) if numeric_match.group(2) else 1.0
            if den != 0 and (num / den) == 0.0:
                return True
        except ValueError:
            pass

    lower_str = val_str.lower()
    return bool(
        lower_str in {"0", "0.0", "0/1", "above sea level", "0 m above sea level"}
    )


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
