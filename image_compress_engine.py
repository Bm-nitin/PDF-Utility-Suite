"""Compress standalone images while preserving their format and dimensions."""

from __future__ import annotations

import os
import struct
from collections.abc import Callable, Sequence
from contextlib import contextmanager
from itertools import count
from pathlib import Path
from tempfile import TemporaryDirectory

from PIL import Image, PngImagePlugin

from file_manager import sanitize_windows_filename
from pdf_engine import PDFEngineError


FORMATS = {".jpg": "JPEG", ".jpeg": "JPEG", ".png": "PNG", ".webp": "WEBP"}
DEFAULT_QUALITY = 80
QUALITY_CHOICES = (40, 60, 80, 90, 95)
QUALITY_LABEL = "JPEG and WebP quality (%)"


@contextmanager
def _open_image(path: Path):
    expected = FORMATS.get(path.suffix.lower())
    if expected is None:
        raise PDFEngineError("Choose a JPEG, PNG, or WebP image.")

    with path.open("rb") as stream, Image.open(stream) as image:
        if image.format != expected:
            raise PDFEngineError("The image format does not match the file extension.")
        if getattr(image, "is_animated", False) or (expected == "PNG" and "loop" in image.info):
            raise PDFEngineError("Animated images are unsupported.")

        depth = None
        if expected == "PNG":
            # IHDR stores the bit depth and color type after the width and height.
            # Pillow reduces 16-bit multichannel PNGs to 8 bits per channel.
            position = stream.tell()
            stream.seek(24)
            depth, color_type = stream.read(2)
            stream.seek(position)
            if depth == 16 and color_type != 0:
                raise PDFEngineError("16-bit PNGs with multiple channels are unsupported.")
        image.load()
        yield image, depth, os.fstat(stream.fileno()).st_size


def get_image_info(path: Path) -> dict:
    try:
        with _open_image(path) as (image, _, size):
            width, height = image.size
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
        raise PDFEngineError("The image could not be read.") from exc
    return {"path": path, "name": path.name, "size": size, "width": width, "height": height}


def _png_options(image: Image.Image, depth: int) -> dict:
    info = image.info
    chunks = PngImagePlugin.PngInfo()
    if "gamma" in info:
        chunks.add(b"gAMA", struct.pack(">I", round(info["gamma"] * 100_000)))
    if "chromaticity" in info:
        chunks.add(b"cHRM", struct.pack(">8I", *(round(value * 100_000) for value in info["chromaticity"])))
    if "srgb" in info:
        chunks.add(b"sRGB", bytes((info["srgb"],)))
    for key, value in image.text.items():
        if isinstance(value, str):
            chunks.add_text(key, value, zip=True)

    options = {"optimize": True, "pnginfo": chunks}
    if image.mode == "P":
        options["bits"] = depth
    if image.mode == "L" and depth < 8 and "transparency" in info:
        options["transparency"] = info["transparency"] * (255 // ((1 << depth) - 1))
    if image.mode == "1" and "transparency" in info:
        options["transparency"] = int(bool(info["transparency"]))
    return options


def _save_image(image: Image.Image, depth: int | None, output: Path, quality: int) -> None:
    metadata = ("exif", "icc_profile")
    if depth is not None:
        options = _png_options(image, depth)
        metadata += ("dpi",)
    elif image.format == "JPEG":
        options = {"quality": quality, "optimize": True}
        metadata += ("dpi", "comment")
    else:
        options = {"quality": quality, "exact": True}
        metadata += ("xmp",)
    options.update({key: image.info[key] for key in metadata if image.info.get(key) is not None})
    image.save(output, format=image.format, **options)


def _publish(output: Path, folder: Path, source: Path) -> Path:
    stem = sanitize_windows_filename(source.stem) + "_compressed"
    for number in count():
        suffix = f" ({number})" if number else ""
        target = folder / f"{stem}{suffix}{source.suffix}"
        try:
            # Publish atomically without replacing an existing output on either platform.
            if os.name == "nt":
                output.rename(target)
            else:
                os.link(output, target)
                output.unlink()
            return target
        except FileExistsError:
            continue


def compress_images(
    paths: Sequence[Path], folder: Path, quality: int | str = DEFAULT_QUALITY,
    progress: Callable[[str], None] | None = None,
) -> dict:
    try:
        quality = int(str(quality))
    except ValueError:
        quality = 0
    if not 1 <= quality <= 100:
        raise PDFEngineError("Enter a JPEG and WebP quality from 1 to 100.")
    if not folder.is_dir():
        raise PDFEngineError("Choose an existing output folder.")

    outputs, errors = [], []
    skipped = 0
    total_before = total_after = 0
    with TemporaryDirectory(prefix=".pdf-utility-", dir=folder) as temp_dir:
        temporary_output = Path(temp_dir) / "image"
        for index, path in enumerate(paths, 1):
            if progress:
                progress(f"Compressing image {index} of {len(paths)}…")
            try:
                with _open_image(path) as (image, depth, before):
                    _save_image(image, depth, temporary_output, quality)
                after = temporary_output.stat().st_size
                if after >= before:
                    skipped += 1
                    continue
                outputs.append(_publish(temporary_output, folder, path))
                total_before += before
                total_after += after
            except (PDFEngineError, OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
                errors.append(f"{path.name} — {exc}")
    notices = []
    if skipped:
        label = "image" if skipped == 1 else "images"
        notices.append(f"Skipped {skipped} {label} because compression did not reduce the file size.")
    return {
        "paths": outputs, "sizes": [total_before, total_after] if outputs else [],
        "errors": errors, "notices": notices,
    }
