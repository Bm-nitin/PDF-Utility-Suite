"""Image Compressor regressions for compression, safe outputs, and mixed batches."""

from PIL import Image, PngImagePlugin
import pytest

import image_compress_engine as compressor
from pdf_engine import PDFEngineError


def test_png_batch_saves_lossless_copies_without_overwriting(tmp_path):
    source = tmp_path / "image.png"
    existing = tmp_path / "image_compressed.png"
    existing.write_bytes(b"existing output")
    metadata = PngImagePlugin.PngInfo()
    metadata.add_text("Description", "Sample transparent image")
    with Image.new("RGBA", (96, 64), (200, 80, 20, 100)) as image:
        image.save(source, compress_level=0, pnginfo=metadata)
    original = source.read_bytes()
    result = compressor.compress_images([source], tmp_path)

    assert result["errors"] == result["notices"] == []
    output, = result["paths"]
    assert output == tmp_path / "image_compressed (1).png"
    assert result["sizes"] == [len(original), output.stat().st_size]
    assert result["sizes"][1] < result["sizes"][0]
    assert source.read_bytes() == original
    assert existing.read_bytes() == b"existing output"
    with Image.open(source) as before, Image.open(output) as after:
        assert after.format == "PNG" and after.mode == "RGBA" and after.size == before.size
        assert before.tobytes() == after.tobytes()
        assert after.text == before.text


@pytest.mark.parametrize("extension, format_name", [(".jpg", "JPEG"), (".webp", "WEBP")])
def test_photo_compression_keeps_format_size_and_exif_orientation(tmp_path, extension, format_name):
    source = tmp_path / f"photo{extension}"
    exif = Image.Exif()
    exif[274] = 6
    with Image.effect_noise((240, 160), 55) as noise, noise.convert("RGB") as photo:
        photo.save(source, quality=100, exif=exif)
    result = compressor.compress_images([source], tmp_path, "40")

    assert result["errors"] == result["notices"] == []
    output, = result["paths"]
    with Image.open(source) as before, Image.open(output) as after:
        assert after.format == format_name and after.size == before.size
        assert after.getexif()[274] == before.getexif()[274] == 6
    assert output.stat().st_size < source.stat().st_size


def test_mixed_batch_skips_unreadable_and_unreduced_images(tmp_path):
    already_small = tmp_path / "optimized.png"
    source = tmp_path / "other.png"
    broken = tmp_path / "broken.png"
    with Image.new("RGB", (48, 40), "navy") as image:
        image.save(already_small, optimize=True)
        image.save(source, compress_level=0)
    broken.write_bytes(b"invalid image")

    result = compressor.compress_images([already_small, broken, source], tmp_path)

    assert result["paths"] == [tmp_path / "other_compressed.png"]
    assert "Skipped 1 image" in result["notices"][0]
    assert "broken.png" in result["errors"][0]
    assert not list(tmp_path.glob(".pdf-utility-*"))
    assert not (tmp_path / "optimized_compressed.png").exists()


def test_animated_png_is_rejected_instead_of_discarding_frames(tmp_path):
    source = tmp_path / "animated.png"
    with Image.new("RGBA", (24, 32), "red") as first, Image.new("RGBA", (24, 32), "blue") as second:
        first.save(source, save_all=True, append_images=[second], duration=200)

    with pytest.raises(PDFEngineError, match="Animated images"):
        compressor.get_image_info(source)
