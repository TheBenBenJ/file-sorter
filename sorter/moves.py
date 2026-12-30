"""Moves the owner asked for (moves.json, optional, beside rules.md): a document filed in the wrong place or under a
wrong name. No model is asked: the server plans each move once, the Mac carries it out and never overwrites a file.

{"moves": [{"from": "40 Logement/2020 bail.pdf", "to": "40 Logement/2020-01-05 Agence - Bail.pdf"}]}, in iCloud.
To undo a move, add the opposite one.
"""

import os
from dataclasses import dataclass

from sorter.config import HERE, ICLOUD, MOVES_SEEN, THEME, is_archive, log, nfc, read_json, write_json

MOVES = os.path.join(HERE, "moves.json")


@dataclass(slots=True, frozen=True)
class Move:
    """One move, by the paths a person writes; `key` remembers that it was dealt with."""

    source: str
    target: str

    @property
    def key(self) -> str:
        return f"{self.source}|{self.target}"


def same_name(name: str) -> str:
    """A name as people read it: the Mac decomposes accents and may curl apostrophes, Linux compares bytes."""
    return nfc(name).replace("\u2019", "'")


def real_path(rel: str) -> str | None:
    """The path in iCloud of a file or folder, however its accents and apostrophes are spelled there."""
    path = ICLOUD
    for wanted in rel.split("/"):
        names = os.listdir(path) if os.path.isdir(path) else []
        real = next((name for name in names if same_name(name) == same_name(wanted)), None)
        if real is None:
            return None
        path = os.path.join(path, real)
    return path


def in_theme(rel: str) -> bool:
    """A document inside a numbered folder, neither an inbox nor the archives."""
    parts = nfc(rel).split("/")
    top = parts[0]
    known = THEME.match(top) and not top.startswith("00 ") and not is_archive(top)
    return bool(known) and len(parts) > 1 and not {"", ".", ".."} & set(parts)


def due() -> tuple[list[tuple[str, Move]], set[str]]:
    """The moves not dealt with yet, each with its real source, and the keys to remember once the plan is written."""
    asked = [Move(raw["from"], raw["to"]) for raw in read_json(MOVES, {}).get("moves", [])]
    seen = set(read_json(MOVES_SEEN, []))
    found: list[tuple[str, Move]] = []
    for move in asked:
        if move.key in seen:
            continue
        seen.add(move.key)
        source = real_path(move.source)
        if not (in_theme(move.source) and in_theme(move.target)):
            log(f"ERREUR  moves: {move.source} -> {move.target} refused: both must be in a folder by theme")
        elif source is None or not os.path.isfile(source):
            log(f"ERREUR  moves: {move.source} not found")
        else:
            found.append((source, move))
    return found, seen & {move.key for move in asked}


def remember(seen: set[str]) -> None:
    write_json(MOVES_SEEN, sorted(seen))
