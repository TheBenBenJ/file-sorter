"""The files left in the inboxes because the model was unsure (kept.json), and when they deserve another look.

kept.json stays a plain list of signatures (the installers convert it from one machine to the other); what this module
adds stands beside it, in kept-again.json: the mark of the rules they were judged under, the signatures still to ask
again since those rules changed, and the day they were last compared with the filed documents.
"""

import time
from collections.abc import Iterable
from dataclasses import dataclass, field

from sorter.config import CONVENTION, KEPT_AGAIN, RULES, TOPICS, read_json, write_json
from sorter.files import load_kept, sig
from sorter.topics import fingerprint

DUPLICATES_EVERY = 86400  # seconds between two comparisons of the kept files with the filed documents


def rules_mark() -> str:
    """Changes with anything the filing question tells the model."""
    return fingerprint((CONVENTION, RULES, TOPICS.prompt()))


@dataclass(slots=True)
class KeptFiles:
    """What to ask again among the kept files."""

    rules: str
    again: set[str] = field(default_factory=set)
    compared_at: float = 0

    @classmethod
    def load(cls) -> KeptFiles:
        """Every kept file is to be asked again under rules that changed (or that were never noted)."""
        raw = read_json(KEPT_AGAIN, {})
        mark = rules_mark()
        waiting = set(raw.get("again", [])) if raw.get("rules") == mark else load_kept()
        return cls(mark, waiting, float(raw.get("compared_at", 0)))

    def save(self) -> None:
        write_json(KEPT_AGAIN, {"rules": self.rules, "again": sorted(self.again), "compared_at": self.compared_at})

    def asked(self, files: Iterable[str]) -> None:
        """These files were judged under the present rules, whatever the answer."""
        self.again -= {sig(path) for path in files}

    def comparison_due(self) -> bool:
        return time.time() - self.compared_at > DUPLICATES_EVERY
