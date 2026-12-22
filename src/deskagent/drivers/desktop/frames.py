"""Window screenshot frames, exact pixel transforms and safe overview images.

Coordinates are kept in three separate spaces:

* window screenshot pixels ``(W, H)`` from the exact authorized window,
* driver coordinate extent ``(Dw, Dh)`` in the driver's window-local units,
* encoded image pixels ``(w, h)`` after optional crop, letterbox and resize.

The forward transform is integer-exact using rational arithmetic::

    floor((cx + (x + 0.5) * cw / w) * Dw / W)

DPI is never applied a second time; ``scale`` is tracked as session metadata
only.  Unknown units, rotation, aspect/letterbox inconsistencies, bounds
errors and scale changes fail closed.
"""

from __future__ import annotations

import hashlib
import math
import struct
import zlib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from fractions import Fraction
from typing import Any

from ...contracts.errors import DeskAgentError, ErrorCode
from ...contracts.types import Frame
from ...safety.redact import RawImage

__all__ = [
    "MAX_OVERVIEW_HEIGHT",
    "MAX_OVERVIEW_WIDTH",
    "FrameBoundsError",
    "FrameError",
    "FrameImageError",
    "FrameLetterboxError",
    "FrameRotationError",
    "FrameScaleError",
    "FrameTransform",
    "FrameUnitsError",
    "MaskedOverview",
    "RawImage",
    "SourceCrop",
    "WindowMetrics",
    "check_anchor",
    "coerce_region",
    "decode_png",
    "encode_png",
    "mask_image",
    "prepare_overview",
    "resize_image",
    "validate_transform",
]

MAX_OVERVIEW_WIDTH = 1600
MAX_OVERVIEW_HEIGHT = 900
_ALLOWED_UNITS = frozenset({"window_pixels"})
_MAX_IMAGE_PIXELS = 16_000_000
_MAX_IMAGE_BYTES = 64 * 1024 * 1024
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


class FrameError(DeskAgentError):
    """A frame coordinate or image transform failed closed."""

    code = ErrorCode.INVALID


class FrameBoundsError(FrameError):
    """A point, crop or region lies outside its declared frame."""


class FrameRotationError(FrameError):
    """Rotated captures are not supported for point transforms."""


class FrameScaleError(FrameError):
    """Device scale changed or is not a known positive value."""


class FrameLetterboxError(FrameError):
    """An encoded image has letterboxing without consistent metadata."""


class FrameUnitsError(FrameError):
    """Driver coordinate units are unknown or unsupported."""


class FrameImageError(FrameError):
    """Encoded or raw image data is malformed or exceeds limits."""


def _int(value: Any, *, label: str) -> int:
    if type(value) is not int:
        raise FrameBoundsError(f"{label} must be an integer")
    return value


def _positive_int(value: Any, *, label: str) -> int:
    number = _int(value, label=label)
    if number <= 0:
        raise FrameBoundsError(f"{label} must be positive")
    return number


@dataclass(frozen=True)
class SourceCrop:
    """Source window-screenshot crop rectangle in screenshot pixels."""

    x: int
    y: int
    width: int
    height: int

    def __post_init__(self) -> None:
        _int(self.x, label="crop x")
        _int(self.y, label="crop y")
        _positive_int(self.width, label="crop width")
        _positive_int(self.height, label="crop height")
        if self.x < 0 or self.y < 0:
            raise FrameBoundsError("crop origin must be non-negative")

    @property
    def right(self) -> int:
        return self.x + self.width

    @property
    def bottom(self) -> int:
        return self.y + self.height


@dataclass(frozen=True)
class WindowMetrics:
    """Window screenshot/driver metrics stored for one MCP session window."""

    session_id: str
    window_id: str
    snapshot_id: str
    window_width: int  # W
    window_height: int  # H
    driver_width: int  # Dw
    driver_height: int  # Dh
    scale: float = 1.0
    rotation: int = 0
    driver_units: str = "window_pixels"

    def __post_init__(self) -> None:
        if not isinstance(self.session_id, str) or not self.session_id:
            raise FrameError("session_id must be non-empty")
        if not isinstance(self.window_id, str) or not self.window_id:
            raise FrameError("window_id must be non-empty")
        if not isinstance(self.snapshot_id, str) or not self.snapshot_id:
            raise FrameError("snapshot_id must be non-empty")
        _positive_int(self.window_width, label="window_width")
        _positive_int(self.window_height, label="window_height")
        _positive_int(self.driver_width, label="driver_width")
        _positive_int(self.driver_height, label="driver_height")
        validate_scale(self.scale)
        validate_rotation(self.rotation)
        validate_units(self.driver_units)

    def fingerprint(self) -> str:
        payload = (
            f"{self.session_id}|{self.window_id}|{self.window_width}x{self.window_height}|"
            f"{self.driver_width}x{self.driver_height}|{self.scale!r}|{self.rotation}|"
            f"{self.driver_units}"
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def validate_scale(scale: float) -> float:
    """Reject booleans, non-finite, zero and negative scale values."""
    if isinstance(scale, bool) or not isinstance(scale, (int, float)):
        raise FrameScaleError("scale must be a positive finite number")
    value = float(scale)
    if not math.isfinite(value) or value <= 0.0:
        raise FrameScaleError("scale must be a positive finite number")
    return value


def validate_rotation(rotation: int) -> int:
    """Only unrotated captures are allowed for point coordinates."""
    if type(rotation) is not int:
        raise FrameRotationError("rotation must be an integer number of degrees")
    if rotation % 360 != 0:
        raise FrameRotationError("rotated captures are not supported")
    return rotation % 360


def validate_units(units: str) -> str:
    if not isinstance(units, str) or units not in _ALLOWED_UNITS:
        raise FrameUnitsError("unknown driver coordinate units")
    return units


def _ratio_matches(width: int, height: int, crop_width: int, crop_height: int) -> bool:
    # Allow at most one pixel of rounding drift from integer resize.
    tolerance = max(1, max(width, height) // 200)
    return abs(width * crop_height - height * crop_width) <= tolerance * max(
        crop_width, crop_height
    ) // max(1, min(crop_width, crop_height))


@dataclass(frozen=True)
class FrameTransform:
    """One encoded image mapped back into window-local driver coordinates."""

    window_width: int
    window_height: int
    driver_width: int
    driver_height: int
    encoded_width: int
    encoded_height: int
    crop_x: int = 0
    crop_y: int = 0
    crop_width: int | None = None
    crop_height: int | None = None
    scale: float = 1.0
    rotation: int = 0
    driver_units: str = "window_pixels"
    session_id: str = ""
    window_id: str = ""
    snapshot_id: str = ""
    letterbox: tuple[int, int, int, int] | None = None

    def __post_init__(self) -> None:
        _positive_int(self.window_width, label="window_width")
        _positive_int(self.window_height, label="window_height")
        _positive_int(self.driver_width, label="driver_width")
        _positive_int(self.driver_height, label="driver_height")
        _positive_int(self.encoded_width, label="encoded_width")
        _positive_int(self.encoded_height, label="encoded_height")
        _int(self.crop_x, label="crop_x")
        _int(self.crop_y, label="crop_y")
        crop_width = (
            self.crop_width if self.crop_width is not None else self.window_width - self.crop_x
        )
        crop_height = (
            self.crop_height if self.crop_height is not None else self.window_height - self.crop_y
        )
        _positive_int(crop_width, label="crop_width")
        _positive_int(crop_height, label="crop_height")
        object.__setattr__(self, "crop_width", crop_width)
        object.__setattr__(self, "crop_height", crop_height)
        if (
            self.crop_x < 0
            or self.crop_y < 0
            or self.crop_x + crop_width > self.window_width
            or self.crop_y + crop_height > self.window_height
        ):
            raise FrameBoundsError("crop lies outside the window screenshot")
        validate_scale(self.scale)
        validate_rotation(self.rotation)
        validate_units(self.driver_units)
        if self.letterbox is not None:
            if len(self.letterbox) != 4:
                raise FrameLetterboxError("letterbox metadata must be (left, top, right, bottom)")
            left, top, right, bottom = self.letterbox
            for value in (left, top, right, bottom):
                _int(value, label="letterbox edge")
                if value < 0:
                    raise FrameLetterboxError("letterbox edges must be non-negative")
            if left + right >= self.encoded_width or top + bottom >= self.encoded_height:
                raise FrameLetterboxError("letterbox leaves no content area")
        left, top, right, bottom = self._edges()
        content_width = self.encoded_width - left - right
        content_height = self.encoded_height - top - bottom
        if not _ratio_matches(content_width, content_height, crop_width, crop_height):
            raise FrameLetterboxError(
                "encoded aspect ratio differs from the source crop; letterboxing metadata "
                "is required and must describe the exact content area"
            )

    def _edges(self) -> tuple[int, int, int, int]:
        return self.letterbox if self.letterbox is not None else (0, 0, 0, 0)

    @property
    def crop(self) -> SourceCrop:
        assert self.crop_width is not None and self.crop_height is not None
        return SourceCrop(self.crop_x, self.crop_y, self.crop_width, self.crop_height)

    @property
    def content_width(self) -> int:
        left, _top, right, _bottom = self._edges()
        return self.encoded_width - left - right

    @property
    def content_height(self) -> int:
        _left, top, _right, bottom = self._edges()
        return self.encoded_height - top - bottom

    @property
    def metrics(self) -> WindowMetrics:
        return WindowMetrics(
            session_id=self.session_id or "session",
            window_id=self.window_id or "window",
            snapshot_id=self.snapshot_id or "snapshot",
            window_width=self.window_width,
            window_height=self.window_height,
            driver_width=self.driver_width,
            driver_height=self.driver_height,
            scale=self.scale,
            rotation=self.rotation,
            driver_units=self.driver_units,
        )

    def map_pixel(self, x: int, y: int) -> tuple[int, int]:
        """Map an encoded image pixel to driver window coordinates exactly."""
        validate_rotation(self.rotation)
        validate_units(self.driver_units)
        ix = _int(x, label="x")
        iy = _int(y, label="y")
        left, top, right, bottom = self._edges()
        if not (0 <= ix < self.encoded_width and 0 <= iy < self.encoded_height):
            raise FrameBoundsError("image pixel lies outside encoded bounds")
        if not (left <= ix < self.encoded_width - right):
            raise FrameBoundsError("image pixel lies in the letterbox margin")
        if not (top <= iy < self.encoded_height - bottom):
            raise FrameBoundsError("image pixel lies in the letterbox margin")
        assert self.crop_width is not None and self.crop_height is not None
        content_width = self.encoded_width - left - right
        content_height = self.encoded_height - top - bottom
        px = Fraction(self.crop_x) + (Fraction(ix - left) + Fraction(1, 2)) * Fraction(
            self.crop_width, content_width
        )
        py = Fraction(self.crop_y) + (Fraction(iy - top) + Fraction(1, 2)) * Fraction(
            self.crop_height, content_height
        )
        dx = math.floor(px * Fraction(self.driver_width, self.window_width))
        dy = math.floor(py * Fraction(self.driver_height, self.window_height))
        return (dx, dy)

    def to_contract_frame(self, frame_id: str) -> Frame:
        """Build the ticket-01 Frame metadata for this transform."""
        return Frame(
            v=1,
            id=frame_id,
            encoded_width=self.encoded_width,
            encoded_height=self.encoded_height,
            crop_origin=[self.crop_x, self.crop_y],
            source_width=self.window_width,
            source_height=self.window_height,
            window_id=self.window_id or "window",
            scale=float(self.scale),
        )

    def same_geometry(self, other: FrameTransform) -> bool:
        return (
            self.window_width == other.window_width
            and self.window_height == other.window_height
            and self.driver_width == other.driver_width
            and self.driver_height == other.driver_height
            and self.scale == other.scale
            and self.rotation == other.rotation
            and self.driver_units == other.driver_units
            and self.session_id == other.session_id
            and self.window_id == other.window_id
        )


def validate_transform(
    transform: FrameTransform,
    *,
    expected_scale: float | None = None,
    expected_units: str = "window_pixels",
    max_width: int = MAX_OVERVIEW_WIDTH,
    max_height: int = MAX_OVERVIEW_HEIGHT,
) -> FrameTransform:
    """Validate a transform against cached session scale, units and overview limits."""
    validate_scale(transform.scale)
    validate_rotation(transform.rotation)
    validate_units(transform.driver_units)
    if expected_scale is not None and not math.isclose(
        transform.scale, validate_scale(expected_scale), rel_tol=1e-9, abs_tol=1e-9
    ):
        raise FrameScaleError("device scale changed")
    if transform.driver_units != expected_units:
        raise FrameUnitsError("driver units do not match the session")
    if transform.encoded_width > max_width or transform.encoded_height > max_height:
        raise FrameBoundsError("encoded image exceeds overview limits")
    return transform


def check_anchor(
    transform: FrameTransform,
    image_point: tuple[int, int],
    expected_driver_point: tuple[int, int],
    *,
    tolerance: int = 1,
) -> bool:
    """Return True when a known fixture anchor maps within tolerance."""
    if type(tolerance) is not int or tolerance < 0:
        raise ValueError("tolerance must be a non-negative integer")
    mapped = transform.map_pixel(image_point[0], image_point[1])
    return (
        abs(mapped[0] - expected_driver_point[0]) <= tolerance
        and abs(mapped[1] - expected_driver_point[1]) <= tolerance
    )


@dataclass(frozen=True)
class _Region:
    x: int
    y: int
    width: int
    height: int


def coerce_region(value: Any) -> _Region:
    """Accept Region-like objects, mappings or four-item sequences."""
    if all(hasattr(value, name) for name in ("x", "y", "width", "height")):
        raw = (value.x, value.y, value.width, value.height)
    elif isinstance(value, Mapping) and all(key in value for key in ("x", "y", "width", "height")):
        raw = (value["x"], value["y"], value["width"], value["height"])
    elif isinstance(value, (tuple, list)) and len(value) == 4:
        raw = tuple(value)
    else:
        raise FrameBoundsError("region must provide integer x, y, width and height")
    x, y, width, height = (_int(item, label="region coordinate") for item in raw)
    if width <= 0 or height <= 0:
        raise FrameBoundsError("region dimensions must be positive")
    return _Region(x=x, y=y, width=width, height=height)


def _coerce_regions(regions: Iterable[Any]) -> tuple[_Region, ...]:
    return tuple(coerce_region(region) for region in regions)


def mask_image(image: RawImage, regions: Iterable[Any]) -> RawImage | None:
    """Black out sensitive regions in source pixels; None when uncertain."""
    if not isinstance(image, RawImage):
        raise FrameImageError("image must be a RawImage")
    try:
        coerced = _coerce_regions(regions)
    except FrameError:
        return None
    width, height, channels = image.width, image.height, image.channels
    output = bytearray(image.pixels)
    fill = b"\x00\x00\x00\xff" if channels == 4 else b"\x00\x00\x00"
    for region in coerced:
        if region.x < 0 or region.y < 0:
            return None
        if region.x >= width or region.y >= height:
            return None
        x1 = min(width, region.x + region.width)
        y1 = min(height, region.y + region.height)
        if x1 <= region.x or y1 <= region.y:
            return None
        block = fill * (x1 - region.x)
        row_length = (x1 - region.x) * channels
        for y in range(region.y, y1):
            start = (y * width + region.x) * channels
            output[start : start + row_length] = block
        del block
    return RawImage(width=width, height=height, pixels=bytes(output), channels=channels)


def resize_image(image: RawImage, width: int, height: int) -> RawImage:
    """Downscale/nearest-neighbour resize preserving exact black masks."""
    _positive_int(width, label="resize width")
    _positive_int(height, label="resize height")
    if width > image.width or height > image.height:
        raise FrameBoundsError("overview resize never upscales")
    if width == image.width and height == image.height:
        return image
    channels = image.channels
    source = image.pixels
    out = bytearray(width * height * channels)
    src_stride = image.width * channels
    dst_stride = width * channels
    for y in range(height):
        src_y = min(image.height - 1, (y * image.height) // height)
        src_row = src_y * src_stride
        dst_row = y * dst_stride
        for x in range(width):
            src_x = min(image.width - 1, (x * image.width) // width)
            s = src_row + src_x * channels
            d = dst_row + x * channels
            out[d : d + channels] = source[s : s + channels]
    return RawImage(width=width, height=height, pixels=bytes(out), channels=channels)


def _png_chunk(tag: bytes, data: bytes) -> bytes:
    return (
        struct.pack(">I", len(data))
        + tag
        + data
        + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    )


def encode_png(image: RawImage) -> bytes:
    """Encode an 8-bit RGB/RGBA RawImage as PNG (filter 0)."""
    if not isinstance(image, RawImage):
        raise FrameImageError("image must be a RawImage")
    if image.width * image.height > _MAX_IMAGE_PIXELS:
        raise FrameImageError("image exceeds pixel limit")
    channels = image.channels
    color_type = 6 if channels == 4 else 2
    stride = image.width * channels
    raw_rows = bytearray()
    for y in range(image.height):
        raw_rows.append(0)
        raw_rows.extend(image.pixels[y * stride : (y + 1) * stride])
    header = struct.pack(">IIBBBBB", image.width, image.height, 8, color_type, 0, 0, 0)
    return (
        _PNG_SIGNATURE
        + _png_chunk(b"IHDR", header)
        + _png_chunk(b"IDAT", zlib.compress(bytes(raw_rows), 6))
        + _png_chunk(b"IEND", b"")
    )


def _paeth(left: int, above: int, upper_left: int) -> int:
    estimate = left + above - upper_left
    pa = abs(estimate - left)
    pb = abs(estimate - above)
    pc = abs(estimate - upper_left)
    if pa <= pb and pa <= pc:
        return left
    if pb <= pc:
        return above
    return upper_left


def decode_png(data: bytes) -> RawImage:
    """Decode a non-interlaced 8-bit PNG into an RGB/RGBA RawImage."""
    if not isinstance(data, (bytes, bytearray)):
        raise FrameImageError("PNG payload must be bytes")
    raw = bytes(data)
    if len(raw) > _MAX_IMAGE_BYTES:
        raise FrameImageError("PNG payload exceeds size limit")
    if not raw.startswith(_PNG_SIGNATURE):
        raise FrameImageError("missing PNG signature")
    offset = len(_PNG_SIGNATURE)
    header: tuple[int, int, int, int, int] | None = None
    idat = bytearray()
    while offset + 8 <= len(raw):
        length = struct.unpack(">I", raw[offset : offset + 4])[0]
        tag = raw[offset + 4 : offset + 8]
        start = offset + 8
        end = start + length
        if end + 4 > len(raw):
            raise FrameImageError("truncated PNG chunk")
        payload = raw[start:end]
        expected_crc = struct.unpack(">I", raw[end : end + 4])[0]
        if zlib.crc32(tag + payload) & 0xFFFFFFFF != expected_crc:
            raise FrameImageError("PNG chunk checksum mismatch")
        offset = end + 4
        if tag == b"IHDR":
            if length != 13:
                raise FrameImageError("malformed PNG header")
            width, height, depth, color_type, compression, filter_method, interlace = struct.unpack(
                ">IIBBBBB", payload
            )
            if (
                width <= 0
                or height <= 0
                or width * height > _MAX_IMAGE_PIXELS
                or depth != 8
                or compression != 0
                or filter_method != 0
                or interlace != 0
                or color_type not in (2, 6)
            ):
                raise FrameImageError("unsupported or malformed PNG header")
            header = (width, height, depth, color_type, interlace)
        elif tag == b"IDAT":
            idat.extend(payload)
        elif tag == b"IEND":
            break
    if header is None or not idat:
        raise FrameImageError("PNG is missing header or image data")
    width, height, _depth, color_type, _interlace = header
    channels = 4 if color_type == 6 else 3
    stride = width * channels
    try:
        decompressed = zlib.decompress(bytes(idat))
    except zlib.error as exc:
        raise FrameImageError("PNG image data is corrupt") from exc
    expected_length = height * (stride + 1)
    if len(decompressed) != expected_length:
        raise FrameImageError("PNG image data has an unexpected length")
    output = bytearray(height * stride)
    previous = bytearray(stride)
    cursor = 0
    for y in range(height):
        filter_type = decompressed[cursor]
        cursor += 1
        row = bytearray(decompressed[cursor : cursor + stride])
        cursor += stride
        if filter_type == 0:
            pass
        elif filter_type == 1:
            for i in range(channels, stride):
                row[i] = (row[i] + row[i - channels]) & 0xFF
        elif filter_type == 2:
            for i in range(stride):
                row[i] = (row[i] + previous[i]) & 0xFF
        elif filter_type == 3:
            for i in range(stride):
                left = row[i - channels] if i >= channels else 0
                row[i] = (row[i] + ((left + previous[i]) >> 1)) & 0xFF
        elif filter_type == 4:
            for i in range(stride):
                left = row[i - channels] if i >= channels else 0
                above = previous[i]
                upper_left = previous[i - channels] if i >= channels else 0
                row[i] = (row[i] + _paeth(left, above, upper_left)) & 0xFF
        else:
            raise FrameImageError("unsupported PNG filter type")
        output[y * stride : (y + 1) * stride] = row
        previous = row
    return RawImage(width=width, height=height, pixels=bytes(output), channels=channels)


def _crop_image(image: RawImage, crop: SourceCrop) -> RawImage:
    if crop.x < 0 or crop.y < 0 or crop.right > image.width or crop.bottom > image.height:
        raise FrameBoundsError("crop lies outside source image")
    if crop.x == 0 and crop.y == 0 and crop.width == image.width and crop.height == image.height:
        return image
    channels = image.channels
    stride = image.width * channels
    out = bytearray(crop.width * crop.height * channels)
    for row_index in range(crop.height):
        source_start = (crop.y + row_index) * stride + crop.x * channels
        target_start = row_index * crop.width * channels
        out[target_start : target_start + crop.width * channels] = image.pixels[
            source_start : source_start + crop.width * channels
        ]
    return RawImage(width=crop.width, height=crop.height, pixels=bytes(out), channels=channels)


@dataclass(frozen=True)
class MaskedOverview:
    """Masked overview image and its exact transform back to driver coordinates."""

    image: RawImage
    png: bytes
    transform: FrameTransform
    masked_regions: int

    def map_pixel(self, x: int, y: int) -> tuple[int, int]:
        return self.transform.map_pixel(x, y)


def prepare_overview(
    metrics: WindowMetrics,
    image: RawImage,
    *,
    max_size: tuple[int, int] = (MAX_OVERVIEW_WIDTH, MAX_OVERVIEW_HEIGHT),
    sensitive_regions: Iterable[Any] = (),
    crop: SourceCrop | None = None,
) -> MaskedOverview | None:
    """Mask sensitive source pixels before resize and return None if uncertain."""
    try:
        validate_scale(metrics.scale)
        validate_rotation(metrics.rotation)
        validate_units(metrics.driver_units)
        max_width, max_height = max_size
        _positive_int(max_width, label="max width")
        _positive_int(max_height, label="max height")
        if image.width != metrics.window_width or image.height != metrics.window_height:
            return None
        if image.width * image.height > _MAX_IMAGE_PIXELS:
            return None
        try:
            regions = _coerce_regions(sensitive_regions)
        except FrameError:
            return None
        masked = mask_image(image, regions)
        if masked is None:
            return None
        source_crop = (
            crop
            if crop is not None
            else SourceCrop(0, 0, metrics.window_width, metrics.window_height)
        )
        cropped = _crop_image(masked, source_crop)
        scale_factor = min(
            1.0,
            max_width / cropped.width,
            max_height / cropped.height,
        )
        target_width = max(1, int(cropped.width * scale_factor))
        target_height = max(1, int(cropped.height * scale_factor))
        while target_width > max_width:
            target_width -= 1
        while target_height > max_height:
            target_height -= 1
        resized = resize_image(cropped, target_width, target_height)
        transform = FrameTransform(
            window_width=metrics.window_width,
            window_height=metrics.window_height,
            driver_width=metrics.driver_width,
            driver_height=metrics.driver_height,
            encoded_width=resized.width,
            encoded_height=resized.height,
            crop_x=source_crop.x,
            crop_y=source_crop.y,
            crop_width=source_crop.width,
            crop_height=source_crop.height,
            scale=metrics.scale,
            rotation=metrics.rotation,
            driver_units=metrics.driver_units,
            session_id=metrics.session_id,
            window_id=metrics.window_id,
            snapshot_id=metrics.snapshot_id,
        )
        encoded = encode_png(resized)
        return MaskedOverview(
            image=resized,
            png=encoded,
            transform=transform,
            masked_regions=len(regions),
        )
    except (FrameError, ValueError, TypeError):
        return None
