"""File classification for coverage-honest scanning (Spec 3, Dec 23 2026).

A clean repo with a logo must be able to earn SAFE_TO_SHIP: known binary
files (images, fonts, media, archives) are listed in the report but are not
part of the text-coverage denominator, and are never claimed as scanned.
What still forces INCONCLUSIVE: executable-format binaries, unknown
binaries, embedded payloads after an image's end marker, oversize or
truncated text, and fetch failures.

Classification uses magic bytes when content is available, not extension
alone: text content in a binary-named file (evil.py renamed logo.png) is
scanned as text and the mismatch is recorded. SVG is text and is scanned
as text (script-bearing SVG is a finding, in scanner._run_checks).
"""
from __future__ import annotations

TEXT = "TEXT_EXAMINABLE"
BINARY_KNOWN = "BINARY_KNOWN"
BINARY_UNKNOWN = "BINARY_UNKNOWN"
EXECUTABLE = "BINARY_EXECUTABLE"
EMBEDDED = "EMBEDDED_PAYLOAD"

KNOWN_BINARY_EXTENSIONS = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".bmp", ".tif",
    ".tiff", ".avif", ".pdf", ".woff", ".woff2", ".ttf", ".otf", ".eot",
    ".mp3", ".mp4", ".mov", ".avi", ".mkv", ".wav", ".flac", ".ogg",
    ".webm", ".zip", ".gz", ".bz2", ".xz", ".7z", ".rar", ".tar",
}
EXECUTABLE_EXTENSIONS = {
    ".exe", ".dll", ".so", ".dylib", ".wasm", ".class", ".jar", ".pyc",
    ".o", ".a", ".msi", ".dmg", ".deb", ".rpm", ".com", ".scr", ".elf",
    ".bin", ".apk", ".ipa",
}
# Data containers that can hide arbitrary content: not "known safe" binaries.
UNKNOWN_BINARY_EXTENSIONS = {".db", ".sqlite", ".sqlite3", ".parquet", ".npy", ".npz"}

_MAGIC = [
    (b"\x89PNG\r\n\x1a\n", BINARY_KNOWN, "png"),
    (b"\xff\xd8\xff", BINARY_KNOWN, "jpeg"),
    (b"GIF87a", BINARY_KNOWN, "gif"),
    (b"GIF89a", BINARY_KNOWN, "gif"),
    (b"%PDF-", BINARY_KNOWN, "pdf"),
    (b"PK\x03\x04", BINARY_KNOWN, "zip"),
    (b"\x1f\x8b", BINARY_KNOWN, "gzip"),
    (b"RIFF", BINARY_KNOWN, "riff"),
    (b"\x00\x00\x01\x00", BINARY_KNOWN, "ico"),
    (b"wOFF", BINARY_KNOWN, "woff"),
    (b"wOF2", BINARY_KNOWN, "woff2"),
    (b"\x7fELF", EXECUTABLE, "elf"),
    (b"MZ", EXECUTABLE, "pe"),
    (b"\x00asm", EXECUTABLE, "wasm"),
    (b"\xfe\xed\xfa\xce", EXECUTABLE, "macho"),
    (b"\xfe\xed\xfa\xcf", EXECUTABLE, "macho"),
    (b"\xce\xfa\xed\xfe", EXECUTABLE, "macho"),
    (b"\xcf\xfa\xed\xfe", EXECUTABLE, "macho"),
    (b"\xca\xfe\xba\xbe", EXECUTABLE, "class-or-macho-fat"),
]


def extension_of(path: str) -> str:
    name = path.rsplit("/", 1)[-1].lower()
    return "." + name.rsplit(".", 1)[-1] if "." in name[1:] else ""


def classify_by_extension(path: str) -> str:
    """Extension-only classification (no content available, e.g. tree API)."""
    ext = extension_of(path)
    if ext in EXECUTABLE_EXTENSIONS:
        return EXECUTABLE
    if ext in UNKNOWN_BINARY_EXTENSIONS:
        return BINARY_UNKNOWN
    if ext in KNOWN_BINARY_EXTENSIONS:
        return BINARY_KNOWN
    return TEXT


def _embedded_payload(kind: str, data: bytes) -> bool:
    """Non-trivial bytes after an image's end marker suggest an appended payload."""
    if kind == "png":
        end = data.rfind(b"IEND")
        return end >= 0 and len(data) > end + 8 and any(data[end + 8:])
    if kind == "jpeg":
        end = data.rfind(b"\xff\xd9")
        return end >= 0 and len(data) > end + 2 and any(data[end + 2:])
    if kind == "gif":
        end = data.rfind(b"\x3b")
        return end >= 0 and end < len(data) - 1 and any(data[end + 1:])
    return False


def classify_content(path: str, data: bytes) -> tuple[str, bool]:
    """(classification, extension_mismatch) from magic bytes + content sniff.

    Text content is examinable whatever the filename says. Binary content
    with known magic is a known binary; executable magic is executable;
    anything else binary is unknown. Empty files are examinable text.
    """
    ext_class = classify_by_extension(path)
    if not data:
        return TEXT, False
    for magic, cls, kind in _MAGIC:
        if data.startswith(magic):
            if cls == BINARY_KNOWN and _embedded_payload(kind, data):
                return EMBEDDED, ext_class == TEXT
            return cls, ext_class != cls
    if b"\x00" in data[:8192]:
        # Binary with no recognized magic: never waved through, whatever
        # the extension claims (a renamed executable stays unknown).
        return BINARY_UNKNOWN, ext_class != BINARY_UNKNOWN
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return BINARY_UNKNOWN, ext_class != BINARY_UNKNOWN
    return TEXT, ext_class != TEXT


def new_coverage(files_total: int = 0) -> dict:
    return {
        "files_examined": 0, "files_total": files_total, "truncated": False,
        "skipped_binary": 0, "skipped_oversize": 0, "fetch_failed": 0,
        # Spec 3: denominator is examinable text; binaries are listed.
        "text_total": 0, "binary_files": [], "executable_binaries": [],
        "unknown_binaries": [], "embedded_payload_files": [],
        "extension_mismatches": [],
    }


def record_binary(coverage: dict, path: str, classification: str) -> None:
    coverage["skipped_binary"] = int(coverage.get("skipped_binary") or 0) + 1
    key = {
        BINARY_KNOWN: "binary_files",
        EXECUTABLE: "executable_binaries",
        BINARY_UNKNOWN: "unknown_binaries",
        EMBEDDED: "embedded_payload_files",
    }[classification]
    coverage.setdefault(key, []).append(path)


def coverage_note(coverage) -> str | None:
    """Honest one-liner: what was examined, what was listed-not-scanned."""
    if not isinstance(coverage, dict):
        return None
    binaries = coverage.get("binary_files") or []
    if not binaries:
        return None
    shown = ", ".join(binaries[:5]) + (f", +{len(binaries) - 5} more" if len(binaries) > 5 else "")
    return (f"{coverage.get('files_examined')} of {coverage.get('text_total')} text files examined; "
            f"{len(binaries)} binary file(s) present, listed, not code-scanned: {shown}")
