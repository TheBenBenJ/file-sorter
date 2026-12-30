"""Filesystem helpers: inbox discovery, text extraction, deduplication, safe paths, and plan actions."""

import hashlib
import json
import os
import re
import shutil
import subprocess
import time
import zipfile
import zlib
from collections import Counter
from collections.abc import Callable, Collection, Iterable
from typing import Any

from sorter.config import (
    CHROME_INBOXES,
    DOCUMENTS,
    DOWNLOADS,
    DRIVE,
    DRIVE_INBOX,
    DRY,
    HOME,
    ICLOUD,
    INBOX,
    KEPT,
    MAC,
    MAX_AGAIN,
    MAX_FILES,
    MAX_FOLDER,
    MAX_SIZE,
    MIN_AGE,
    PARTIAL_EXT,
    ROLE,
    ROOT_DOCUMENTS,
    TEXT_EXT,
    TEXTUTIL_EXT,
    UNREADABLE,
    ZIP_OFFICE_EXT,
    log,
    nfc,
    notify,
)

TOO_BIG: set[str] = set()


def relative(path: str) -> tuple[str, str]:
    """Return (root, nfc-relative-path) for a path inside Google Drive or iCloud."""
    if path == DRIVE or path.startswith(DRIVE + os.sep):
        return ("drive", nfc(os.path.relpath(path, DRIVE)))
    return ("icloud", nfc(os.path.relpath(path, ICLOUD)))


def place(root: str, rel: str = "") -> str:
    """Human-readable location label ('Google Drive/...' or 'iCloud/...')."""
    prefix = "Google Drive" if root == "drive" else "iCloud"
    return f"{prefix}/{'' if rel == '.' else rel}".rstrip("/")


def where(path: str) -> str:
    """Human-readable location label for a full path in iCloud or Google Drive."""
    return place(*relative(path))


def twin(orig: str) -> str:
    """Human-readable location label for a duplicate's original (relative to iCloud)."""
    return where(os.path.normpath(os.path.join(ICLOUD, orig)))


def materialize(path: str, wait: int = 120) -> bool:
    """Ensure a cloud-only file is downloaded on macOS; always True on Linux mounts."""
    if not MAC:
        return True
    for attempt in range(wait // 3):
        try:
            with open(path, "rb") as handle:
                handle.read(1)
            return True
        except OSError:
            if attempt == 0:
                subprocess.run(["brctl", "download", path], capture_output=True)
            time.sleep(3)
    return False


def sig(path: str) -> str:
    """Signature of a file left in place (name|size on server; name|size|mtime on Mac)."""
    st = os.stat(path)
    if ROLE == "decide":
        return f"{nfc(os.path.basename(path))}|{st.st_size}"
    return f"{os.path.basename(path)}|{st.st_size}|{int(st.st_mtime)}"


def load_kept() -> set[str]:
    try:
        with open(KEPT, encoding="utf-8") as handle:
            return set(json.load(handle))
    except OSError, ValueError, TypeError:
        return set()


def save_kept(path: str, signature: str | None = None) -> None:
    kept = load_kept()
    kept.add(signature or sig(path))
    with open(KEPT, "w", encoding="utf-8") as handle:
        json.dump(sorted(kept), handle, ensure_ascii=False, indent=0)


def inbox_of(path: str) -> str:
    """The inbox a file waits in, whether it lies there or in a folder dropped there."""
    folder = os.path.dirname(path)
    above = os.path.dirname(folder)
    return above if nfc(above) in (nfc(INBOX), nfc(DRIVE_INBOX)) else folder


def _folder_files(folder: str) -> list[str]:
    """The files of a folder dropped into "00 À trier" (« transfer-… », a few photos): only documents, few of them,
    none still arriving, no folder inside. Anything else is a folder the owner put there for himself: left alone."""
    name = os.path.basename(folder)
    if name.startswith(".") or name.lower().endswith(DOCUMENTS) or not os.path.isdir(folder):
        return []
    names = sorted(n for n in os.listdir(folder) if not n.startswith("."))
    paths = [os.path.join(folder, n) for n in names]
    if len(paths) > MAX_FOLDER or not all(p.lower().endswith(DOCUMENTS) and os.path.isfile(p) for p in paths):
        return []
    recent = time.time() - MIN_AGE
    return paths if all(max(os.stat(p).st_mtime, os.stat(p).st_ctime) < recent for p in paths) else []


def _entries(src: str) -> list[str]:
    """What waits in an inbox, relative to it: its own files first, then those of the folders dropped there."""
    names = sorted(os.listdir(src)) if os.path.isdir(src) else []
    if src not in (INBOX, DRIVE_INBOX):
        return names
    return names + [os.path.relpath(p, src) for name in names for p in _folder_files(os.path.join(src, name))]


def pending(
    sources: Iterable[str], skip: Callable[[str], bool] = lambda p: False, again: Collection[str] = ()
) -> list[str]:
    """Collect up to MAX_FILES ready files across sources in priority order; then, in the room left, kept files whose
    signature is in `again`, the latest dates first: what arrived this week matters more than a pile of ten years."""
    now = time.time()
    kept = load_kept()
    files: list[str] = []
    once_more: list[str] = []
    for src in sources:
        try:
            entries = _entries(src)
        except OSError as exc:
            log(f"ATTENTE source unreadable for now: {os.path.basename(src)} ({exc.strerror})")
            UNREADABLE.append(where(src))
            continue
        for entry in entries:
            path, name = os.path.join(src, entry), os.path.basename(entry)
            if name.startswith(".") or name.lower().endswith(PARTIAL_EXT) or not os.path.isfile(path):
                continue
            st = os.stat(path)
            signature = sig(path)
            known = signature in kept
            if now - max(st.st_mtime, st.st_ctime) < MIN_AGE or (known and signature not in again) or skip(path):
                continue
            if src == DOWNLOADS and (st.st_size > MAX_SIZE or not name.lower().endswith(DOCUMENTS)):
                if path not in TOO_BIG and st.st_size > MAX_SIZE and name.lower().endswith(DOCUMENTS):
                    TOO_BIG.add(path)
                    log(f"TROP GROS {name}  ({st.st_size // 2**20} MB) left in Downloads")
                    notify(f"{name} ({st.st_size // 2**20} Mo) trop gros, laissé dans Téléchargements")
                continue
            if (src == DRIVE and not name.lower().endswith(ROOT_DOCUMENTS)) or (
                src in CHROME_INBOXES and not name.lower().endswith(DOCUMENTS)
            ):
                continue
            (once_more if known else files).append(path)
    files = files[:MAX_FILES]
    once_more.sort(key=os.path.basename, reverse=True)
    return files + once_more[: min(MAX_AGAIN, MAX_FILES - len(files))]


def extract(path: str) -> str | None:
    """Extract up to 2,500 chars of clean text from a document, or None if visual reading is needed."""
    ext = os.path.splitext(path)[1].lower()
    try:
        if ext == ".pdf":
            text = subprocess.run(
                ["pdftotext", "-l", "3", "-enc", "UTF-8", path, "-"],
                capture_output=True,
                text=True,
                timeout=60,
            ).stdout
        elif ext in ZIP_OFFICE_EXT:
            with zipfile.ZipFile(path) as zf:
                parts = [
                    name
                    for name in zf.namelist()
                    if re.match(r"(ppt/slides/slide\d+|xl/sharedStrings|word/document|content)\.xml$", name)
                ]
                text = " ".join(
                    re.sub(r"<[^>]+>", " ", zf.read(name).decode("utf-8", "replace")) for name in sorted(parts)[:30]
                )
        elif ext in TEXTUTIL_EXT and MAC:
            text = subprocess.run(
                ["textutil", "-convert", "txt", "-stdout", path],
                capture_output=True,
                text=True,
                timeout=60,
            ).stdout
        elif ext in TEXT_EXT:
            with open(path, encoding="utf-8", errors="replace") as handle:
                text = handle.read(6000)
        else:
            return None
    except OSError, subprocess.SubprocessError, zipfile.BadZipFile, KeyError, RuntimeError, ValueError, zlib.error:
        return None
    text = re.sub(r"\s+", " ", text.replace("\x00", "")).strip()
    return text[:2500] if len(text) > 40 else None


def jpeg_preview(path: str, jpg: str) -> None:
    """Render a JPEG preview for HEIC/TIFF images (sips on macOS, heif-convert on Linux)."""
    if MAC:
        subprocess.run(["sips", "-s", "format", "jpeg", "-Z", "1600", path, "--out", jpg], capture_output=True)
    else:
        subprocess.run(["heif-convert", "-q", "85", path, jpg], capture_output=True, timeout=120)


def safe_dest(rel: str, tree: Collection[str]) -> str | None:
    rel = nfc(os.path.normpath(rel.strip().strip("/")))
    if rel.startswith("..") or os.path.isabs(rel) or rel.startswith("00 ") or rel == ".":
        return None
    if rel in tree:
        return rel
    parent = os.path.dirname(rel)
    return rel if parent in tree else None


def clean_name(new: str, old: str) -> str:
    ext = os.path.splitext(old)[1]
    new = re.sub(r'[/:\\\n\r\t"*?<>|]', " ", new).strip()
    new = re.sub(r"\s+", " ", new)
    if not new:
        return old
    if not new.lower().endswith(ext.lower()):
        new = os.path.splitext(new)[0] + ext
    return new[:120]


def unique(path: str) -> str:
    if not os.path.exists(path):
        return path
    base, ext = os.path.splitext(path)
    idx = 2
    while os.path.exists(f"{base} ({idx}){ext}"):
        idx += 1
    return f"{base} ({idx}){ext}"


def sha(path: str) -> str:
    digest = hashlib.sha1()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def to_trash(path: str) -> None:
    subprocess.run(["trash", path], capture_output=True)
    if os.path.exists(path):
        shutil.move(path, unique(os.path.join(HOME, ".Trash", os.path.basename(path))))


def dedupe(files: list[str]) -> tuple[list[str], list[tuple[str, str]]]:
    """Split inbox files into (unique files to keep, [(duplicate, iCloud-relative original)])."""
    waiting = Counter(os.path.getsize(p) for p in files)
    sizes, filed_sizes = set(waiting), set()
    known: dict[str, str] = {}
    for root, dirs, names in os.walk(ICLOUD):
        dirs[:] = [d for d in dirs if not d.startswith(".") and not d.startswith("00 ")]
        for name in names:
            candidate = os.path.join(root, name)
            if not name.startswith(".") and os.path.getsize(candidate) in sizes and materialize(candidate, 30):
                filed_sizes.add(os.path.getsize(candidate))
                try:
                    known.setdefault(sha(candidate), candidate)
                except OSError:
                    pass
    keep, duplicates = [], []
    for path in sorted(files, key=lambda x: (bool(re.search(r"\(\d+\)", x)), len(x))):
        size = os.path.getsize(path)
        if size not in filed_sizes and waiting[size] == 1:  # nothing of that size: no need to read it whole
            keep.append(path)
            continue
        digest = sha(path)
        if digest in known:
            duplicates.append((path, os.path.relpath(known[digest], ICLOUD)))
            if ROLE == "full" and not DRY:
                to_trash(path)
            if ROLE != "decide":
                log(
                    f"DOUBLON {os.path.basename(path)}  "
                    f"(identical to {os.path.relpath(known[digest], ICLOUD)}) -> Trash"
                )
        else:
            known[digest] = path
            keep.append(path)
    return keep, duplicates


def make_action(kind: str, src: str, **extra: Any) -> dict[str, Any]:
    """Build a plan.json action dict (preserving the French contract keys)."""
    root, rel_path = relative(src)
    size = os.path.getsize(src)
    ident = hashlib.sha1(f"{kind}|{root}|{rel_path}|{size}".encode()).hexdigest()[:16]
    return {
        "id": ident,
        "type": kind,
        "source": {"racine": root, "chemin": rel_path},
        "taille": size,
        "cree_le": time.time(),
        **extra,
    }
