from __future__ import annotations

from pathlib import Path

from pyneolink.core.bc import find_text
from pyneolink.core.const import msg


def snapshot_stream_type(quality: str) -> str:
    """Map a public snapshot quality to the stream type of the Snap request."""
    if quality == "high":
        return "main"
    if quality == "low":
        return "sub"
    raise ValueError(msg.Error.InvalidQuality)


def snapshot_channel(channel_id: int) -> int:
    """Return the channel unchanged if it fits the one-byte field of the message header."""
    if isinstance(channel_id, bool) or not isinstance(channel_id, int) or not 0 <= channel_id <= 255:
        raise ValueError(msg.Error.ChannelIdValue)
    return channel_id


def parse_snapshot_info(root) -> tuple[str | None, int | None]:
    """Extract the optional camera filename and expected picture byte count."""
    file_name = find_text(root, "fileName")
    picture_size = int_or_none(find_text(root, "pictureSize"))
    return file_name, picture_size


def int_or_none(value: str | None) -> int | None:
    """Parse an optional integer, returning None when it is invalid."""
    if value in (None, ""):
        return None
    try:
        return int(value)
    except ValueError:
        return None


def snapshot_output_path(out: str | Path, file_name: str | None = None) -> Path:
    """Resolve a snapshot destination using only the camera filename's basename."""
    path = Path(out)
    safe_name = Path(file_name).name if file_name else ""
    if path.exists() and path.is_dir():
        path = path / (safe_name or "snapshot.jpg")
    elif str(out).endswith(("/", "\\")):
        path = path / (safe_name or "snapshot.jpg")
    elif not path.suffix:
        path = path.with_suffix(".jpg")
    return path
