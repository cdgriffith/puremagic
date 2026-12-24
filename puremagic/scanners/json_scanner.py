import json
import os

from puremagic.scanners.helpers import Match

match_bytes = b"{"
utf8_bom = b"\xef\xbb\xbf"


def main(file_path: os.PathLike | str, head: bytes, foot: bytes) -> Match | None:
    head = head.removeprefix(utf8_bom).strip()
    foot = foot.strip()
    if not (head.startswith(b"{") and foot.endswith(b"}")) and not (head.startswith(b"[") and foot.endswith(b"]")):
        return None
    try:
        with open(file_path, "rb") as file:
            json.load(file)
    except (json.decoder.JSONDecodeError, OSError):
        return None
    return Match(
        extension=".json",
        name="JSON File",
        mime_type="application/json",
        confidence=1.0,
    )
