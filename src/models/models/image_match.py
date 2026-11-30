"""Conservative matching of static collector images, using Pillow's native image operations."""

from io import BytesIO

from PIL import Image, ImageChops, ImageFilter, ImageOps, ImageStat

from models.news_image import MAX_IMAGE_BYTES, MAX_IMAGE_PIXELS


def inspect_capture(data: bytes) -> tuple[str, bytes]:
    if len(data) > MAX_IMAGE_BYTES:
        raise ValueError("Image too large")
    with Image.open(BytesIO(data), formats=("JPEG", "PNG", "WEBP")) as image:
        if image.width * image.height > MAX_IMAGE_PIXELS or getattr(image, "is_animated", False):
            raise ValueError("Unsupported image dimensions or animation")
        assert image.format is not None
        image.load()
        return Image.MIME[image.format], color_signature(image)


def color_signature(image: Image.Image) -> bytes:
    # A 192-byte shortlist key. Only candidates with similar colors in the same places need their bytes opened.
    if image.mode in {"P", "1"} or "transparency" in image.info:
        image = image.convert("RGBA")
    # Sample the full extent. Integer pre-reduction shifts bins for differently sized copies.
    sample = ImageOps.exif_transpose(image.resize((8, 8), Image.Resampling.BILINEAR)).convert("RGBA")
    return Image.alpha_composite(Image.new("RGBA", (8, 8), "white"), sample).convert("RGB").tobytes()


def source_key(colors: bytes) -> int:
    # A 49-bit difference hash plus coarse RGB means keeps flat graphics out of a single bucket.
    gray = Image.frombytes("RGB", (8, 8), colors).convert("L").tobytes()
    key = 0
    for channel in range(3):
        key = (key << 4) | (sum(colors[channel::3]) // (64 * 16))
    for row in range(7):
        for col in range(7):
            i = 8 * row + col
            key = (key << 1) | (gray[i] > gray[i + 1])
    return key


def close_colors(first: bytes, second: bytes) -> bool:
    return all(abs(a - b) <= 8 for a, b in zip(first, second, strict=True))


def possible_article_colors(first: bytes, second: bytes) -> bool:
    # Removing a quarter of a picture can shift a channel mean by 64 levels, plus codec noise.
    return all(abs(sum(first[c::3]) - sum(second[c::3])) <= 68 * 64 for c in range(3))


def _thumbnail_pixels(image: Image.Image) -> Image.Image:
    # CDN sharpening, JPEG ringing and subpixel sampling differ most at edges.
    return image.convert("RGBA").convert("RGBa").filter(ImageFilter.GaussianBlur(1))


def _close_thumbnail_pixels(first: Image.Image, second: Image.Image) -> bool:
    stats = ImageStat.Stat(ImageChops.difference(first, second))
    return max(high for _, high in stats.extrema) <= 48 and stats.extrema[3][1] <= 32 and sum(stats.mean) <= 9


def _matches_thumbnail_crop(small: Image.Image, large: Image.Image) -> bool:
    # A publisher's cover thumbnail fills one axis and trims the other. Compare every
    # possible offset on a small preview, including off-centre editorial crops.
    if min(small.size) < 32 or small.width > large.width or small.height > large.height:
        return False
    spans = (small.width * large.height, small.height * large.width)
    if min(spans) < 0.75 * max(spans):
        return False
    if small.mode not in {"RGB", "RGBA"} or "transparency" in small.info:
        small = small.convert("RGBA")
    if large.mode not in {"RGB", "RGBA"} or "transparency" in large.info:
        large = large.convert("RGBA")
    small.thumbnail((192, 192), Image.Resampling.LANCZOS, reducing_gap=None)
    if min(small.size) < 16:
        return False
    thumb = _thumbnail_pixels(small)
    if max(ImageStat.Stat(thumb).stddev[:3]) < 12:
        return False
    w, h = thumb.size
    scale = max(w / large.width, h / large.height)
    size = (round(large.width * scale), round(large.height * scale))
    field = _thumbnail_pixels(large.resize(size, Image.Resampling.LANCZOS))
    for y in range(field.height - h + 1):
        for x in range(field.width - w + 1):
            if _close_thumbnail_pixels(thumb, field.crop((x, y, x + w, y + h))):
                return True
    return False


def same_picture(first: bytes, second: bytes, colors: bytes, *, same_article: bool) -> bool:
    try:
        with (
            Image.open(BytesIO(first), formats=("JPEG", "PNG", "WEBP")) as left,
            Image.open(BytesIO(second), formats=("JPEG", "PNG", "WEBP")) as right,
        ):
            return _compare_pixels(left, right, colors, same_article)
    except (ValueError, OSError, EOFError, SyntaxError, IndexError, Image.DecompressionBombError):
        # An older stored file may no longer be decodable. Keep the incoming file in that case.
        return False


def _compare_pixels(left: Image.Image, right: Image.Image, colors: bytes, same_article: bool) -> bool:
    if any(image.mode not in {"1", "L", "LA", "P", "RGB", "RGBA"} for image in (left, right)):
        return False
    left.load()
    right.load()
    # Different color profiles or rendering metadata can change the displayed colors.
    if any(left.info.get(key) != right.info.get(key) for key in ("icc_profile", "gamma", "chromaticity", "srgb")):
        return False
    # A reused source file must not introduce another article's embedded captions, EXIF or XMP.
    if not same_article:
        codec_fields = {"jfif", "jfif_version", "jfif_unit", "jfif_density", "dpi", "progressive", "progression", "background", "loop"}
        if any(left.info.get(key) != value for key, value in right.info.items() if key not in codec_fields):
            return False
    ImageOps.exif_transpose(left, in_place=True)
    ImageOps.exif_transpose(right, in_place=True)
    small, large = sorted((left, right), key=lambda image: image.width * image.height)
    aspect_tolerance = 0.01 if same_article else 0.002
    aspect_slack = aspect_tolerance * small.width * large.height
    if same_article and min(small.size) >= 8:
        # A proportional thumbnail can round one dimension by half a pixel.
        aspect_slack = max(aspect_slack, 0.5 * max(large.size))
    if abs(small.width * large.height - large.width * small.height) > aspect_slack:
        return same_article and _matches_thumbnail_crop(small, large)
    resized = large.size != small.size
    lossy = left.format in {"JPEG", "WEBP"} or right.format in {"JPEG", "WEBP"}
    # Keep subtly different solid swatches distinct, even when one is a JPEG.
    has_contrast = any(max(colors[c::3]) - min(colors[c::3]) >= 24 for c in range(3))
    min_side = 8 if same_article and resized else 32
    allow_noise = (resized or lossy) and min(small.size) >= min_side and has_contrast
    if same_article and allow_noise:
        # Reduce JPEG edge ringing and differences between publishers' thumbnail resamplers.
        if small.mode not in {"RGB", "RGBA"} or "transparency" in small.info:
            small = small.convert("RGBA")
        small.thumbnail((192, 192), Image.Resampling.LANCZOS, reducing_gap=None)
    if large.size != small.size:
        if large.mode not in {"RGB", "RGBA"} or "transparency" in large.info:
            large = large.convert("RGBA")
        large = large.resize(small.size, Image.Resampling.LANCZOS, reducing_gap=None if same_article else 3)
    if same_article and resized and allow_noise:
        return _close_thumbnail_pixels(_thumbnail_pixels(small), _thumbnail_pixels(large))
    total_error = 0.0
    for y in range(0, small.height, 128):
        box = (0, y, small.width, min(y + 128, small.height))
        original = small.crop(box).convert("RGBA").convert("RGBa")
        difference = ImageChops.difference(original, large.crop(box).convert("RGBA").convert("RGBa"))
        if not difference.getbbox(alpha_only=False):
            continue
        if not allow_noise:
            return False
        stats = ImageStat.Stat(difference)
        if stats.extrema[3][1] > 0 or max(high for _, high in stats.extrema) > (48 if same_article else 24):
            return False
        total_error += sum(stats.sum)
    return total_error <= (3 if same_article else 1) * 3 * small.width * small.height
