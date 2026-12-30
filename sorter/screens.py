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
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime

from sorter.config import SCREENS_SEEN, TOPICS, log, nfc, read_json, write_json
from sorter.moves import real_path
from sorter.topics import Screens, Topic, with_screens

PASS_SCREENS = 25  # read in one pass: about three seconds each
PASS_SECONDS = 150
READ_SECONDS = 60
PNG_MARK = b"\x89PNG\r\n\x1a\n"
NUMBERED = re.compile(r" ?\(\d+\)\.png$", re.I)  # « Capture … (2).png »: another screen of the same shot
TAKEN = re.compile(r"(\d{4})-(\d\d)-(\d\d)\D+(\d\d)[.:h](\d\d)")


@dataclass(slots=True)
class Found:
    """A screenshot recognised, and why (French: the activity journal shows it)."""

    path: str
    topic: Topic
    into: str
    reason: str


@dataclass(slots=True)
class Seen:
    """The screenshots already read under the present topics (screens.json)."""

    names: set[str] = field(default_factory=set)
    census: dict[str, str] = field(default_factory=dict)  # what the journal last said of each folder
    doubts: dict[str, dict[str, str]] = field(default_factory=dict)  # topic folder -> name|size -> its lone word

    @classmethod
    def load(cls) -> Seen:
        raw = read_json(SCREENS_SEEN, {})
        if raw.get("topics") != TOPICS.fingerprint:
            return cls()
        return cls(set(raw.get("seen", [])), raw.get("census", {}), raw.get("doubts", {}))

    def save(self) -> None:
        state = {"seen": sorted(self.names), "census": self.census, "doubts": self.doubts}
        write_json(SCREENS_SEEN, {"topics": TOPICS.fingerprint, **state})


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


def source_folder(source: str) -> str:
    """The real path of a topic's screenshots folder. One that is missing is said: silence would look like no match."""
    path = real_path(source)
    if path is None:
        raise FileNotFoundError(f"no folder « {source} » in iCloud")
    return path


def _to_read(screens: Screens, seen: Seen) -> list[tuple[str, str]]:
    """(path, name|size) of the screenshots old enough, of a size the topic names, not read yet.

    Says how many are in each case when that changes: a folder where nothing is ever read must explain itself."""
    folder = source_folder(screens.source)
    since = datetime.fromisoformat(screens.since).timestamp()
    latest = time.time() - screens.min_age_hours * 3600
    ready: list[tuple[str, str]] = []
    census: Counter[str] = Counter()
    names = os.listdir(folder)
    several = {NUMBERED.sub("", name) for name in names if NUMBERED.search(name)}
    for name in sorted(names):
        path = os.path.join(folder, name)
        if name.startswith(".") or not os.path.isfile(path):
            continue
        key = f"{nfc(name)}|{os.path.getsize(path)}"
        alone = NUMBERED.sub("", name).removesuffix(".png") not in several
        case = _case(path, screens, since, latest, selection=screens.selections and alone)
        if case == "to read" and key in seen.names:
            case = "read"
        census[case] += 1
        if case == "to read":
            ready.append((path, key))
    said = ", ".join(f"{count} {case}" for case, count in sorted(census.items())) or "empty folder"
    if said != seen.census.get(screens.source):
        seen.census[screens.source] = said
        log(f"screens: {said}")
    return ready


def _case(path: str, screens: Screens, since: float, latest: float, *, selection: bool) -> str:
    """Why a screenshot is to read or not, in the journal's words; a size left out is named, for topics.json.

    `selection`: taken on its own and wanted whatever its size. A shot of whole screens makes a file for each."""
    if not path.lower().endswith(".png"):
        return "not PNG"
    taken = taken_at(path)
    if taken < since:
        return "too old"
    if taken > latest:
        return "too recent"
    size = png_size(path)
    if size is None:
        return "not PNG"
    return "to read" if selection or size in screens.sizes else f"of {size[0]}x{size[1]}"


def _recognise(path: str, screens: Screens, read: Callable[[str], str]) -> tuple[str | None, str | None]:
    """(the words that recognise a screenshot, else its lone weak word); one that cannot be read stays, for good."""
    try:
        text = read(path)
    except (RuntimeError, subprocess.TimeoutExpired) as exc:
        log(f"screens: {os.path.basename(path)} not read: {type(exc).__name__} {str(exc)[:150]}")
        return None, None
    words = screens.recognise(text)
    if words:
        return words, None
    hint = screens.hint(text)
    log(
        f"screens: {os.path.basename(path)} left: {hint or "none of the topic's words"}, {len(text.split())} words read"
    )
    return None, hint


def _series(topic: Topic, screens: Screens, seen: Seen, found: list[Found]) -> list[Found]:
    """The doubtful screenshots taken within minutes of one recognised, at this pass or before (it is in the folder)."""
    doubts = seen.doubts.get(topic.folder, {})
    if not doubts or not screens.series_minutes:
        return []
    into, folder = real_path(screens.into), source_folder(screens.source)
    filed = [os.path.join(into, name) for name in os.listdir(into) if TAKEN.search(name)] if into else []
    times = [taken_at(path) for path in filed + [one.path for one in found if one.topic is topic]]
    names = {nfc(name): name for name in os.listdir(folder)}
    joined: list[Found] = []
    for key, word in list(doubts.items()):
        name = names.get(key.rpartition("|")[0])
        if name is None:
            del doubts[key]
            continue
        path = os.path.join(folder, name)
        if any(abs(taken_at(path) - time_) <= screens.series_minutes * 60 for time_ in times):
            del doubts[key]
            reason = f"« {word} » lu sur la capture, prise juste avant ou après une autre de ce sujet"
            joined.append(Found(path, topic, screens.into, reason))
    return joined


def look(read: Callable[[str], str] = read_text) -> tuple[list[Found], Seen]:
    """The screenshots of this pass that belong to a topic, and what was read, to save() once the plan is written."""
    found: list[Found] = []
    seen, count, stop = Seen.load(), 0, time.time() + PASS_SECONDS
    for topic, screens in with_screens(TOPICS.topics):
        for path, key in _to_read(screens, seen):
            if count >= PASS_SCREENS or time.time() > stop:
                break
            count += 1
            words, hint = _recognise(path, screens, read)
            seen.names.add(key)
            if words:
                found.append(Found(path, topic, screens.into, f"« {words} » lu sur la capture"))
            elif hint:
                seen.doubts.setdefault(topic.folder, {})[key] = hint
        found += _series(topic, screens, seen, found)
    if count or found:
        log(f"screens: {count} read, {len(found)} for a topic")
    return found, seen
