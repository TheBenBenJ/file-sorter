"""Screenshots of a topic: recognised by the text on them, read on this machine (tesseract), never sent to a model.

A full screen shows whatever is open next to the matter (mails, accounts): it must not leave the house to be sorted.
Only the sizes the topic names are read, and only after `min_age_hours`: a programme that watches the screenshots
folder has read them by then. They keep their names; the Mac moves them through the plan, like any other file.
"""

import os
import re
import struct
import subprocess
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import datetime

from sorter.config import ICLOUD, SCREENS_SEEN, TOPICS, log, nfc, read_json, write_json
from sorter.topics import Screens, Topic, with_screens

PASS_SCREENS = 25  # read in one pass: about three seconds each
PASS_SECONDS = 150
READ_SECONDS = 60
PNG_MARK = b"\x89PNG\r\n\x1a\n"
TAKEN = re.compile(r"(\d{4})-(\d\d)-(\d\d)\D+(\d\d)[.:h](\d\d)")


@dataclass(slots=True)
class Found:
    """A screenshot recognised, and the words that did it."""

    path: str
    topic: Topic
    into: str
    words: str


@dataclass(slots=True)
class Seen:
    """The screenshots already read under the present topics (screens.json)."""

    names: set[str] = field(default_factory=set)

    @classmethod
    def load(cls) -> Seen:
        raw = read_json(SCREENS_SEEN, {})
        return cls(set(raw.get("seen", [])) if raw.get("topics") == TOPICS.fingerprint else set())

    def save(self) -> None:
        write_json(SCREENS_SEEN, {"topics": TOPICS.fingerprint, "seen": sorted(self.names)})


def png_size(path: str) -> tuple[int, int] | None:
    """Width and height from a PNG's header."""
    with open(path, "rb") as handle:
        head = handle.read(24)
    if len(head) < 24 or not head.startswith(PNG_MARK):
        return None
    width, height = struct.unpack(">II", head[16:24])
    return width, height


def taken_at(path: str) -> float:
    """When the screenshot was taken: the time macOS writes in its name, else the file's date."""
    found = TAKEN.search(os.path.basename(path))
    if found:
        try:
            return datetime(*(int(part) for part in found.groups())).timestamp()  # type: ignore[arg-type]
        except ValueError:
            pass
    return os.stat(path).st_mtime


def read_text(path: str) -> str:
    """The text on a screenshot. Low priority, one core: the server has other work."""
    done = subprocess.run(
        ["nice", "-n", "10", "tesseract", path, "stdout", "-l", "fra", "--psm", "11"],
        capture_output=True,
        text=True,
        timeout=READ_SECONDS,
        env=dict(os.environ, OMP_THREAD_LIMIT="1"),
    )
    if done.returncode:
        raise RuntimeError(f"tesseract failed ({done.returncode}): {done.stderr.strip()[-200:]}")
    return done.stdout


def _same_name(name: str) -> str:
    """A folder name as people read it: the Mac decomposes accents and may curl apostrophes, Linux compares bytes."""
    return nfc(name).replace("\u2019", "'")


def source_folder(source: str) -> str:
    """The real path of a topic's screenshots folder. One that is missing is said: silence would look like no match."""
    path = ICLOUD
    for wanted in source.split("/"):
        real = next((name for name in os.listdir(path) if _same_name(name) == _same_name(wanted)), None)
        if real is None:
            raise FileNotFoundError(f"no folder « {source} » in iCloud")
        path = os.path.join(path, real)
    return path


def _to_read(screens: Screens, seen: Seen) -> Iterator[tuple[str, str]]:
    """(path, name|size) of the screenshots old enough and not read yet; those of another size count as read."""
    folder, other_sizes = source_folder(screens.source), 0
    since = datetime.fromisoformat(screens.since).timestamp()
    latest = time.time() - screens.min_age_hours * 3600
    for name in sorted(os.listdir(folder)):
        path = os.path.join(folder, name)
        if name.startswith(".") or not name.lower().endswith(".png") or not os.path.isfile(path):
            continue
        key = f"{nfc(name)}|{os.path.getsize(path)}"
        if key in seen.names or not since <= taken_at(path) <= latest:
            continue
        if png_size(path) in screens.sizes:
            yield path, key
        else:
            seen.names.add(key)
            other_sizes += 1
    if other_sizes:
        log(f"screens: {other_sizes} of another size left alone")


def _words(path: str, screens: Screens, read: Callable[[str], str]) -> str | None:
    """The words that recognise a screenshot; one that cannot be read is left where it is, for good."""
    try:
        return screens.recognise(read(path))
    except (RuntimeError, subprocess.TimeoutExpired) as exc:
        log(f"screens: {os.path.basename(path)} not read: {type(exc).__name__} {str(exc)[:150]}")
        return None


def look(read: Callable[[str], str] = read_text) -> tuple[list[Found], Seen]:
    """The screenshots of this pass that belong to a topic, and what was read, to save() once the plan is written."""
    found: list[Found] = []
    seen, count, stop = Seen.load(), 0, time.time() + PASS_SECONDS
    for topic, screens in with_screens(TOPICS.topics):
        for path, key in _to_read(screens, seen):
            if count >= PASS_SCREENS or time.time() > stop:
                break
            count += 1
            words = _words(path, screens, read)
            seen.names.add(key)
            if words:
                found.append(Found(path, topic, screens.into, words))
    if count:
        log(f"screens: {count} read, {len(found)} for a topic")
    return found, seen
