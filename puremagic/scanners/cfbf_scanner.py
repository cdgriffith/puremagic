import os
import struct
from typing import IO

from puremagic.scanners.helpers import Match

match_bytes = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
match_bytes_short = b"\xd0\xcf\x11\xe0"

_MAX_REG_SECT = 0xFFFFFFFA
_HEADER_SIZE = 512
_MAX_DIR_ENTRIES = 1024
_MAX_DIFAT_SECTORS = 1024

# Stream names that identify specific CFBF-based formats, checked in priority order.
# Each entry: (stream_name, extension, name, mime_type)
# Using startswith for prefix matching where noted.
_STREAM_MATCHES = [
    ("__nameid_version1.0", ".msg", "Outlook Message", "application/vnd.ms-outlook"),
    ("PowerPoint Document", ".ppt", "PowerPoint Presentation", "application/vnd.ms-powerpoint"),
    ("Current User", ".ppt", "PowerPoint Presentation", "application/vnd.ms-powerpoint"),
    ("Workbook", ".xls", "Excel Spreadsheet", "application/vnd.ms-excel"),
    ("Book", ".xls", "Excel Spreadsheet", "application/vnd.ms-excel"),
    ("WordDocument", ".doc", "Word Document", "application/msword"),
    ("VisioDocument", ".vsd", "Visio Drawing", "application/x-visio"),
    ("Quill", ".pub", "Publisher Document", "application/x-mspublisher"),
]

_PREFIX_MATCHES = [
    ("__substg1.0_", ".msg", "Outlook Message", "application/vnd.ms-outlook"),
]

# Multi-stream detection: all listed streams must be present.
# Each entry: (required_streams, extension, name, mime_type)
_MULTI_STREAM_MATCHES = [
    (("_StringPool", "_StringData"), ".msi", "Windows Installer Package", "application/x-msi"),
]

# Root directory entry CLSIDs that identify specific formats.
# CLSIDs are stored in mixed-endian format in CFBF files.
# Each entry: (clsid_bytes, extension, name, mime_type)
_CLSID_MATCHES = [
    # Microsoft Project 98/2000/2002/2003: {74b78f3a-c8c8-11d1-be11-00c04fb6faf1}
    (
        b"\x3a\x8f\xb7\x74\xc8\xc8\xd1\x11\xbe\x11\x00\xc0\x4f\xb6\xfa\xf1",
        ".mpp",
        "Microsoft Project",
        "application/vnd.ms-project",
    ),
    # Microsoft Project 4.x: {72fd3320-9a05-11cf-85a4-00a0c904de5f}
    (
        b"\x20\x33\xfd\x72\x05\x9a\xcf\x11\x85\xa4\x00\xa0\xc9\x04\xde\x5f",
        ".mpp",
        "Microsoft Project",
        "application/vnd.ms-project",
    ),
]


def _parse_entry_name(entry: bytes) -> str | None:
    """Decode the stream/storage name from a 128-byte CFBF directory entry."""
    name_size = struct.unpack_from("<H", entry, 64)[0]
    if name_size < 2 or name_size > 64:
        return None
    obj_type = entry[66]
    # obj_type: 0=unknown, 1=storage, 2=stream, 5=root
    if obj_type not in (1, 2, 5):
        return None
    name = entry[: name_size - 2].decode("utf-16-le", errors="ignore")
    return name or None


def _extract_stream_names(dir_data: bytes) -> set[str]:
    """Parse CFBF directory entries and return the set of stream/storage names."""
    names: set[str] = set()
    for i in range(0, len(dir_data), 128):
        entry = dir_data[i : i + 128]
        if len(entry) < 128:
            break
        name = _parse_entry_name(entry)
        if name:
            names.add(name)
    return names


def _extract_root_stream_names(dir_data: bytes) -> set[str]:
    """Extract names of direct children of the root storage via its sibling tree."""
    num_entries = len(dir_data) // 128
    root_idx = None
    child_id = None
    for idx in range(num_entries):
        entry = dir_data[idx * 128 : (idx + 1) * 128]
        if entry[66] == 5:  # Root storage
            root_idx = idx
            child_id = struct.unpack_from("<I", entry, 76)[0]
            break

    if root_idx is None or child_id is None or child_id >= num_entries or child_id == root_idx:
        return set()

    names: set[str] = set()
    visited: set[int] = {root_idx}
    stack = [child_id]
    while stack:
        idx = stack.pop()
        if idx >= num_entries or idx in visited:
            continue
        visited.add(idx)
        entry = dir_data[idx * 128 : (idx + 1) * 128]
        name = _parse_entry_name(entry)
        if name:
            names.add(name)
        left_id, right_id = struct.unpack_from("<2I", entry, 68)
        if left_id < num_entries:
            stack.append(left_id)
        if right_id < num_entries:
            stack.append(right_id)
    return names


def _extract_root_clsid(dir_data: bytes) -> bytes | None:
    """Extract the CLSID from the root directory entry (obj_type 5)."""
    for i in range(0, len(dir_data), 128):
        entry = dir_data[i : i + 128]
        if len(entry) < 96:
            break
        if entry[66] == 5:  # Root storage
            return entry[80:96]
    return None


def _identify_format(stream_names: set[str], dir_data: bytes) -> Match | None:
    """Match stream names and CLSIDs against known CFBF format signatures."""
    # Check prefix matches first (e.g. __substg1.0_ for MSG)
    for name in stream_names:
        for prefix, ext, fmt_name, mime in _PREFIX_MATCHES:
            if name.startswith(prefix):
                return Match(ext, fmt_name, mime)

    # Check exact stream name matches in priority order
    for stream_name, ext, fmt_name, mime in _STREAM_MATCHES:
        if stream_name in stream_names:
            return Match(ext, fmt_name, mime)

    # Check multi-stream matches (all required streams must be present)
    for required_streams, ext, fmt_name, mime in _MULTI_STREAM_MATCHES:
        if all(s in stream_names for s in required_streams):
            return Match(ext, fmt_name, mime)

    # Check root CLSID
    root_clsid = _extract_root_clsid(dir_data)
    if root_clsid:
        for clsid, ext, fmt_name, mime in _CLSID_MATCHES:
            if root_clsid == clsid:
                return Match(ext, fmt_name, mime)

    return None


def _read_sector(file_obj: IO[bytes], secid: int, sector_size: int) -> bytes:
    """Read a single CFBF sector by sector ID."""
    file_obj.seek((secid + 1) * sector_size)
    return file_obj.read(sector_size)


def _read_directory_chain(file_obj: IO[bytes], head: bytes, sector_size: int, first_dir_secid: int) -> bytes:
    """Read the CFBF directory stream by following its FAT sector chain."""
    first_sector = _read_sector(file_obj, first_dir_secid, sector_size)
    if not first_sector or len(first_sector) < sector_size:
        return first_sector

    header = head[:_HEADER_SIZE]
    if len(header) < _HEADER_SIZE:
        file_obj.seek(0)
        header = file_obj.read(_HEADER_SIZE)
        if len(header) < _HEADER_SIZE:
            return first_sector

    difat = list(struct.unpack_from("<109I", header, 76))
    next_difat = struct.unpack_from("<I", header, 68)[0]
    remaining_difat = min(struct.unpack_from("<I", header, 72)[0], _MAX_DIFAT_SECTORS)
    visited_difat: set[int] = set()

    entries_per_fat = sector_size // 4
    entries_per_difat = entries_per_fat - 1
    fat_cache: dict[int, tuple[int, ...]] = {}
    max_sectors = (_MAX_DIR_ENTRIES * 128) // sector_size

    chunks = [first_sector]
    visited_dir: set[int] = {first_dir_secid}
    secid = first_dir_secid

    while len(chunks) < max_sectors:
        fat_idx, entry_idx = divmod(secid, entries_per_fat)

        while fat_idx >= len(difat):
            if remaining_difat <= 0 or next_difat > _MAX_REG_SECT or next_difat in visited_difat:
                break
            visited_difat.add(next_difat)
            difat_raw = _read_sector(file_obj, next_difat, sector_size)
            if len(difat_raw) < sector_size:
                remaining_difat = 0
                break
            difat_values = struct.unpack_from(f"<{entries_per_fat}I", difat_raw, 0)
            difat.extend(difat_values[:entries_per_difat])
            next_difat = difat_values[entries_per_difat]
            remaining_difat -= 1

        if fat_idx >= len(difat):
            break
        fat_secid = difat[fat_idx]
        if fat_secid > _MAX_REG_SECT:
            break

        fat_entries = fat_cache.get(fat_secid)
        if fat_entries is None:
            fat_raw = _read_sector(file_obj, fat_secid, sector_size)
            if len(fat_raw) < sector_size:
                break
            fat_entries = struct.unpack_from(f"<{entries_per_fat}I", fat_raw, 0)
            fat_cache[fat_secid] = fat_entries

        next_secid = fat_entries[entry_idx]
        if next_secid > _MAX_REG_SECT or next_secid in visited_dir:
            break
        visited_dir.add(next_secid)

        sector_data = _read_sector(file_obj, next_secid, sector_size)
        if not sector_data:
            break
        chunks.append(sector_data)
        if len(sector_data) < sector_size:
            break
        secid = next_secid

    return b"".join(chunks)


def main(file_path: os.PathLike, head: bytes, foot: bytes) -> Match | None:
    if len(head) < 76:
        return None

    # Verify magic bytes
    if head[:8] != match_bytes and head[:4] != match_bytes_short:
        return None

    # Parse CFBF header
    sector_shift = struct.unpack_from("<H", head, 30)[0]
    if sector_shift not in (9, 12):
        return None
    sector_size = 1 << sector_shift

    first_dir_secid = struct.unpack_from("<i", head, 48)[0]
    if first_dir_secid < 0:
        return None

    try:
        with open(file_path, "rb") as f:
            dir_data = _read_directory_chain(f, head, sector_size, first_dir_secid)
    except (OSError, ValueError, OverflowError):
        return None

    if not dir_data:
        return None

    stream_names = _extract_root_stream_names(dir_data) or _extract_stream_names(dir_data)
    return _identify_format(stream_names, dir_data)
