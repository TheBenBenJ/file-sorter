"""Topics: folders that gather one matter whatever the document is (topics.json beside settings.json, optional).

The tree files a document by its nature: an act goes with the identity papers, a scan of a register nowhere. A topic
takes them by their subject. Keys of a topic: `folder` (in iCloud); `tag` (what the mail sorter writes in the name of
an attachment whose mail belongs to the topic, « [Name] »); `threshold` (confidence enough to file there: a mistake
between two personal folders costs little); `rules` (what the model must know, naming included; it wins over rules.md
and convention.md); `screens` (screenshots recognised by their text, see sorter/screens.py).
"""

import hashlib
import json
import re
import unicodedata
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any


def plain(text: str) -> str:
    """Lower-case ASCII words separated by single spaces."""
    decomposed = unicodedata.normalize("NFD", text).lower()
    letters = "".join(c for c in decomposed if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9]+", " ", letters).strip()


@dataclass(slots=True, frozen=True)
class Screens:
    """Which screenshots of `source` join the topic: their size, their age, the words read on them.

    `sizes` are whole screens; with `selections`, the parts of a screen, of any size, are read too.
    One weak word is enough within `series_minutes` of a screenshot recognised: register pages follow each other."""

    source: str
    into: str
    sizes: tuple[tuple[int, int], ...]
    since: str
    min_age_hours: float
    strong: tuple[str, ...]
    weak: tuple[str, ...]
    selections: bool = False
    series_minutes: float = 0

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> Screens:
        return cls(
            source=raw["source"],
            into=raw["into"],
            sizes=tuple((int(size["width"]), int(size["height"])) for size in raw["sizes"]),
            since=raw["since"],
            min_age_hours=float(raw.get("min_age_hours", 48)),
            strong=tuple(plain(word) for word in raw.get("strong", [])),
            weak=tuple(plain(word) for word in raw.get("weak", [])),
            selections=bool(raw.get("selections")),
            series_minutes=float(raw.get("series_minutes", 0)),
        )

    def recognise(self, text: str) -> str | None:
        """The words that place a screenshot in the topic: a strong one, or two different weak ones."""
        padded = f" {plain(text)} "
        strong = next((word for word in self.strong if f" {word} " in padded), None)
        if strong:
            return strong
        weak = [word for word in self.weak if f" {word} " in padded]
        return ", ".join(weak[:2]) if len(weak) >= 2 else None

    def hint(self, text: str) -> str | None:
        """The lone weak word of a screenshot left aside: what the journal may quote of a private screen, no more."""
        padded = f" {plain(text)} "
        return next((word for word in self.weak if f" {word} " in padded), None)


@dataclass(slots=True, frozen=True)
class Topic:
    """One topic of topics.json."""

    folder: str
    tag: str = ""
    threshold: float = 0.5
    rules: str = ""
    screens: Screens | None = None

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> Topic:
        return cls(
            folder=unicodedata.normalize("NFC", raw["folder"]),
            tag=unicodedata.normalize("NFC", raw.get("tag", "")),
            threshold=float(raw.get("threshold", 0.5)),
            rules=raw.get("rules", ""),
            screens=Screens.from_dict(raw["screens"]) if raw.get("screens") else None,
        )

    def holds(self, folder: str) -> bool:
        return folder == self.folder or folder.startswith(self.folder + "/")


@dataclass(slots=True, frozen=True)
class TopicTable:
    """Everything topics.json says; `fingerprint` changes with its content."""

    topics: tuple[Topic, ...] = ()
    fingerprint: str = ""

    def threshold(self, folder: str, default: float) -> float:
        """The confidence a file needs to go into a folder."""
        return next((min(topic.threshold, default) for topic in self.topics if topic.holds(folder)), default)

    def untagged(self, name: str) -> str:
        """A file name without the topics' tags: they are for the sorting, not for the owner."""
        for tag in (topic.tag for topic in self.topics if topic.tag):
            name = name.replace(f"{tag} ", "").replace(tag, "")
        return name

    def prompt(self) -> str:
        """The part of the filing question about the topics, in the prompt's French; empty without any."""
        if not self.topics:
            return ""
        lines = ["Dossiers par sujet (ils l'emportent sur les règles et la convention ci-dessus) :"]
        for topic in self.topics:
            tag = (
                f' Le mot "{topic.tag}" dans un nom de fichier dit que le mail venait de ce sujet : un indice fort, '
                "pas une obligation ; ne le recopie pas dans le nouveau nom."
                if topic.tag
                else ""
            )
            lines.append(f'- "{topic.folder}" : {topic.rules}{tag}')
        lines.append("Un document qui ne parle pas d'un de ces sujets n'y va pas : il suit les règles ordinaires.")
        return "\n".join(lines) + "\n"


def load(path: str) -> TopicTable:
    """The table of topics.json, or an empty one without the file."""
    try:
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
    except FileNotFoundError:
        return TopicTable()
    return TopicTable(tuple(Topic.from_dict(raw) for raw in json.loads(text)["topics"]), fingerprint([text]))


def fingerprint(texts: Iterable[str]) -> str:
    """A short mark that changes with any of the texts."""
    digest = hashlib.sha1()
    for text in texts:
        digest.update(text.encode() + b"\0")
    return digest.hexdigest()[:16]


def with_screens(topics: Sequence[Topic]) -> list[tuple[Topic, Screens]]:
    return [(topic, topic.screens) for topic in topics if topic.screens]
