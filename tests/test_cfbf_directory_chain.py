import struct
from pathlib import Path

import pytest

import puremagic
from puremagic.scanners import cfbf_scanner

_NOSTREAM = 0xFFFFFFFF
_ENDOFCHAIN = 0xFFFFFFFE
_FATSECT = 0xFFFFFFFD
_FREESECT = 0xFFFFFFFF


def _dir_entry(
    name: str,
    obj_type: int = 2,
    left: int = _NOSTREAM,
    right: int = _NOSTREAM,
    child: int = _NOSTREAM,
) -> bytes:
    entry = bytearray(128)
    if name:
        encoded = name.encode("utf-16-le") + b"\x00\x00"
        entry[: len(encoded)] = encoded
        struct.pack_into("<H", entry, 64, len(encoded))
    entry[66] = obj_type
    struct.pack_into("<3I", entry, 68, left, right, child)
    return bytes(entry)


def _build_cfbf(
    dir_entries: list[bytes],
    *,
    sector_order: list[int] | None = None,
    cyclic: bool = False,
) -> bytes:
    """Build a minimal valid CFBF v3 (512-byte sector) file with a FAT-linked directory."""
    sector_size = 512
    entries_per_sector = sector_size // 128

    dir_chunks: list[bytes] = []
    for i in range(0, len(dir_entries), entries_per_sector):
        chunk = b"".join(dir_entries[i : i + entries_per_sector]).ljust(sector_size, b"\x00")
        dir_chunks.append(chunk)

    if sector_order is None:
        # Sector 0 is the FAT sector; directory sectors default to 1, 2, ...
        sector_order = list(range(1, 1 + len(dir_chunks)))
    assert len(sector_order) == len(dir_chunks)

    total_sectors = max(sector_order) + 1
    header = bytearray(sector_size)
    header[0:8] = cfbf_scanner.match_bytes
    struct.pack_into("<H", header, 24, 0x003E)
    struct.pack_into("<H", header, 26, 0x0003)
    struct.pack_into("<H", header, 28, 0xFFFE)
    struct.pack_into("<H", header, 30, 9)  # 512-byte sectors
    struct.pack_into("<H", header, 32, 6)
    struct.pack_into("<I", header, 44, 1)  # 1 FAT sector
    struct.pack_into("<i", header, 48, sector_order[0])
    struct.pack_into("<I", header, 56, 4096)
    struct.pack_into("<I", header, 60, _ENDOFCHAIN)
    struct.pack_into("<I", header, 68, _ENDOFCHAIN)
    struct.pack_into("<I", header, 76, 0)  # FAT is in sector 0
    for i in range(1, 109):
        struct.pack_into("<I", header, 76 + i * 4, _FREESECT)

    fat = [_FREESECT] * (sector_size // 4)
    fat[0] = _FATSECT
    for idx, secid in enumerate(sector_order):
        if idx + 1 < len(sector_order):
            fat[secid] = sector_order[idx + 1]
        else:
            fat[secid] = sector_order[0] if cyclic else _ENDOFCHAIN

    sectors = [b"\x00" * sector_size] * total_sectors
    sectors[0] = struct.pack(f"<{len(fat)}I", *fat)
    for secid, chunk in zip(sector_order, dir_chunks, strict=True):
        sectors[secid] = chunk

    return bytes(header) + b"".join(sectors)


def _linked_root_entries(names: list[tuple[str, int]]) -> list[bytes]:
    """Create a Root Entry linked to a right-chained list of direct child entries."""
    entries = [_dir_entry("Root Entry", obj_type=5, child=1 if names else _NOSTREAM)]
    for idx, (name, obj_type) in enumerate(names, start=1):
        right = idx + 1 if idx < len(names) else _NOSTREAM
        entries.append(_dir_entry(name, obj_type=obj_type, right=right))
    return entries


@pytest.mark.parametrize(
    ("later_streams", "expected_ext", "expected_mime"),
    [
        ([("WordDocument", 2)], ".doc", "application/msword"),
        ([("Workbook", 2)], ".xls", "application/vnd.ms-excel"),
        ([("PowerPoint Document", 2)], ".ppt", "application/vnd.ms-powerpoint"),
        ([("__nameid_version1.0", 1)], ".msg", "application/vnd.ms-outlook"),
        ([("VisioDocument", 2)], ".vsd", "application/x-visio"),
        ([("Quill", 1)], ".pub", "application/x-mspublisher"),
    ],
)
def test_cfbf_identifies_streams_beyond_first_directory_sector(
    tmp_path: Path,
    later_streams: list[tuple[str, int]],
    expected_ext: str,
    expected_mime: str,
):
    # Sector 0 holds Root Entry + 3 metadata streams (4 entries = full 512B sector).
    # The format-identifying stream lands in the second directory sector.
    entries = _linked_root_entries(
        [
            ("\x05SummaryInformation", 2),
            ("\x05DocumentSummaryInformation", 2),
            ("\x01CompObj", 2),
            *later_streams,
        ]
    )
    sample = tmp_path / "sample.bin"
    sample.write_bytes(_build_cfbf(entries, sector_order=[2, 1]))

    assert puremagic.from_file(sample) == expected_ext
    assert puremagic.from_file(sample, mime=True) == expected_mime
    assert puremagic.magic_file(sample)[0].extension == expected_ext


def test_cfbf_identifies_msi_split_across_directory_sectors(tmp_path: Path):
    # Real MSI files have many table streams; _StringPool and _StringData can land
    # in separate directory sectors beyond the first 4 entries.
    entries = _linked_root_entries(
        [
            ("\x05SummaryInformation", 2),
            ("_Tables", 2),
            ("_Columns", 2),
            ("_StringPool", 2),
            ("_Validation", 2),
            ("_Property", 2),
            ("_Feature", 2),
            ("_StringData", 2),
        ]
    )
    sample = tmp_path / "installer.bin"
    sample.write_bytes(_build_cfbf(entries, sector_order=[3, 1, 2]))

    assert puremagic.from_file(sample) == ".msi"
    assert puremagic.from_file(sample, mime=True) == "application/x-msi"


def test_cfbf_embedded_substorage_does_not_override_root_document(tmp_path: Path):
    # A Word .doc with an embedded Excel Workbook inside an ObjectPool substorage
    # should still be identified as .doc rather than .xls.
    entries = [
        _dir_entry("Root Entry", obj_type=5, child=1),  # 0
        _dir_entry("\x05SummaryInformation", obj_type=2, right=2),  # 1
        _dir_entry("\x05DocumentSummaryInformation", obj_type=2, right=3),  # 2
        _dir_entry("ObjectPool", obj_type=1, right=4, child=5),  # 3 (substorage)
        _dir_entry("WordDocument", obj_type=2),  # 4 (in 2nd directory sector)
        _dir_entry("Workbook", obj_type=2),  # 5 (child of ObjectPool, not Root)
    ]
    sample = tmp_path / "doc_with_embedded_sheet.bin"
    sample.write_bytes(_build_cfbf(entries))

    assert puremagic.from_file(sample) == ".doc"
    assert puremagic.from_file(sample, mime=True) == "application/msword"


def test_cfbf_cyclic_fat_chain_terminates(tmp_path: Path):
    entries = _linked_root_entries(
        [
            ("\x05SummaryInformation", 2),
            ("\x05DocumentSummaryInformation", 2),
            ("\x01CompObj", 2),
            ("UnrecognizedStream", 2),
        ]
    )
    sample = tmp_path / "cyclic.bin"
    raw = _build_cfbf(entries, cyclic=True)
    sample.write_bytes(raw)

    assert cfbf_scanner.main(sample, raw[:512], b"") is None


def test_cfbf_unlinked_directory_entries_fallback(tmp_path: Path):
    # Minimal/synthetic CFBF without sibling tree links still scans all directory sectors.
    entries = [
        _dir_entry("Root Entry", obj_type=5),
        _dir_entry("\x05SummaryInformation", obj_type=2),
        _dir_entry("\x05DocumentSummaryInformation", obj_type=2),
        _dir_entry("\x01CompObj", obj_type=2),
        _dir_entry("WordDocument", obj_type=2),
    ]
    sample = tmp_path / "unlinked.bin"
    sample.write_bytes(_build_cfbf(entries))

    assert puremagic.from_file(sample) == ".doc"
    assert puremagic.from_file(sample, mime=True) == "application/msword"
