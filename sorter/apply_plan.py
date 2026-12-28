#!/usr/bin/env python3
"""Applies a tidying plan (JSON produced by the audit of a folder) in iCloud.

  python3 -m sorter.apply_plan verify tidy-plan.json [tidy-plan2.json …]  -> checks, touches nothing
  python3 -m sorter.apply_plan apply tidy-plan.json [tidy-plan2.json …]
      -> moves / renames / sends to the Trash, writes an undo journal in data/
  python3 -m sorter.apply_plan undo data/undo-tidy-<date>.json            -> puts the moved files back
ROOT=<folder> works on another root than iCloud (the Drive, for example).
"""

import json
import os
import shutil
import subprocess
import sys
import unicodedata
from datetime import datetime
from typing import Any

ROOT = os.path.expanduser(
    os.environ.get("ROOT", "~/Library/Mobile Documents/com~apple~CloudDocs")
)  # ROOT=… for the Drive
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def nfc(text: str) -> str:
    return unicodedata.normalize("NFC", text)


def resolve(rel: str) -> str:
    p = os.path.normpath(os.path.join(ROOT, rel))
    if not p.startswith(ROOT + os.sep):
        raise ValueError(f"outside iCloud: {rel}")
    return p


def find(rel: str) -> str | None:
    """The Mac stores decomposed names: compare in NFC."""
    p = resolve(rel)
    if os.path.exists(p):
        return p
    d, f = os.path.split(p)
    if os.path.isdir(d):
        for x in os.listdir(d):
            if nfc(x) == nfc(f):
                return os.path.join(d, x)
    return None


def load(files: list[str]) -> list[dict[str, Any]]:
    ops = []
    for f in files:
        with open(f, encoding="utf-8") as handle:
            ops += json.load(handle)["operations"]
    return ops


def check(ops: list[dict[str, Any]]) -> list[str]:
    errors, dsts, srcs = [], set(), set()
    for o in ops:
        s = nfc(o["src"])
        if s in srcs:
            errors.append(f"duplicate source: {s}")
        srcs.add(s)
        if not find(o["src"]):
            errors.append(f"missing source: {s}")
        if o["op"] == "move":
            d = nfc(o["dst"])
            if d in dsts:
                errors.append(f"duplicate destination: {d}")
            dsts.add(d)
            if (
                find(o["dst"]) and nfc(o["dst"]).lower() != s.lower() and nfc(o["dst"]) not in srcs
            ):  # a mere change of case: not a conflict
                errors.append(f"would overwrite: {d}")
        elif o["op"] != "trash":
            errors.append(f"unknown operation: {o}")
    return errors


def to_trash(p: str) -> None:
    subprocess.run(["trash", p], capture_output=True)
    if os.path.exists(p):
        target = os.path.join(os.path.expanduser("~/.Trash"), os.path.basename(p))
        if os.path.exists(target):
            target += f" {datetime.now():%H%M%S}"
        shutil.move(p, target)


def apply_ops(ops: list[dict[str, Any]]) -> None:
    journal = []  # undo journal; its French keys (corbeille, de, vers) are read back by `undo`
    # 1. Trash, 2. moves through a temporary name (avoids conflicts when two names are swapped)
    for o in ops:
        if o["op"] == "trash":
            p = find(o["src"])
            if p:
                to_trash(p)
                journal.append({"corbeille": o["src"]})
    temp = []
    for i, o in enumerate(ops):
        if o["op"] == "move":
            p = find(o["src"])
            if not p:
                continue
            t = p + f".moving-{i}"
            os.rename(p, t)
            temp.append((t, o))
    for t, o in temp:
        d = resolve(o["dst"])
        os.makedirs(os.path.dirname(d), exist_ok=True)
        os.rename(t, d)
        journal.append({"de": o["src"], "vers": o["dst"]})
    # emptied folders
    for r, ds, fs in sorted(os.walk(ROOT), key=lambda x: -len(x[0])):
        if r == ROOT or "/." in r or os.path.dirname(r) == ROOT or os.path.basename(r).startswith("00 "):
            continue  # never a first-level folder nor a « 00 … » inbox, even empty
        left = [f for f in os.listdir(r) if f not in (".DS_Store",)]
        if not left:
            if os.path.exists(os.path.join(r, ".DS_Store")):
                os.remove(os.path.join(r, ".DS_Store"))
            os.rmdir(r)
    name = os.path.join(HERE, "data", f"undo-tidy-{datetime.now():%Y%m%d-%H%M%S}.json")
    with open(name, "w", encoding="utf-8") as handle:
        json.dump(journal, handle, ensure_ascii=False, indent=1)
    print(
        f"{sum('vers' in j for j in journal)} moved/renamed, "
        f"{sum('corbeille' in j for j in journal)} sent to the Trash; undo: {name}"
    )


def undo(journal: str) -> None:
    with open(journal, encoding="utf-8") as handle:
        entries = json.load(handle)
    for j in reversed(entries):
        src = find(j["vers"]) if "vers" in j else None
        if src:
            d = resolve(j["de"])
            os.makedirs(os.path.dirname(d), exist_ok=True)
            os.rename(src, d)
    print("undone (the Trash is not restored automatically)")


if __name__ == "__main__":
    command, args = sys.argv[1], sys.argv[2:]
    if command not in ("verify", "apply", "undo"):  # anything else would only check, and look like a success
        sys.exit("usage: python3 -m sorter.apply_plan verify|apply <plan.json>… | undo <journal.json>")
    if command == "undo":
        undo(args[0])
        sys.exit()
    ops = load(args)
    errors = check(ops)
    print(f"{len(ops)} operations, {len(errors)} problem(s)")
    for e in errors:
        print("  ", e)
    if command == "apply":
        if errors:
            sys.exit("plan refused: fix it first")
        apply_ops(ops)
