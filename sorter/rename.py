#!/usr/bin/env python3
"""Renames existing iCloud documents according to convention.md.

  python3 -m sorter.rename plan [<folder prefix>]
      -> proposes names (Claude), writes data/rename-plan.json + .tsv, touches nothing
  python3 -m sorter.rename apply                   -> applies the plan, undo journal in data/rename-undo.json
  python3 -m sorter.rename undo                    -> restores the old names
Environment: ROOT (another folder than iCloud, e.g. the Drive), SUFFIX (separate plan and undo files, e.g. "-drive"),
EXCLUDED (folders to skip, separated by "|"), DOCS_ONLY (rename documents only).
"""

import concurrent.futures
import json
import os
import re
import subprocess
import sys
import tempfile
import unicodedata
from collections.abc import Callable, Iterator
from typing import Any

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from sorter.config import CLAUDE, CONVENTION, ICLOUD, MODEL, SETTINGS  # noqa: E402
from sorter.files import clean_name, extract, materialize, sha, to_trash, unique  # noqa: E402

SUFFIX = os.environ.get("SUFFIX", "")  # e.g. "-drive": separate plan and undo files
PLAN = os.path.join(HERE, "data", f"rename-plan{SUFFIX}.json")
UNDO = os.path.join(HERE, "data", f"rename-undo{SUFFIX}.json")
ROOT = os.path.expanduser(os.environ.get("ROOT", ICLOUD))  # iCloud by default, or another folder (Drive)
EXCLUDED = tuple(os.environ["EXCLUDED"].split("|")) if os.environ.get("EXCLUDED") else ("00 À trier", "80 Images")
DOCS = (
    ".pdf",
    ".doc",
    ".docx",
    ".odt",
    ".ppt",
    ".pptx",
    ".jpg",
    ".jpeg",
    ".png",
    ".heic",
    ".txt",
    ".rtf",
    ".mp4",
    ".mov",
    ".kmz",
)
DOCS_ONLY = bool(os.environ.get("DOCS_ONLY"))  # Drive: rename documents only
CODE_MARKERS = {
    "package.json",
    "composer.json",
    "pom.xml",
    "build.gradle",
    ".git",
    "angular.json",
    "Makefile",
    ".idea",
    "src",
    "app",
    "www",
    "vendor",
    "node_modules",
}
BUNDLES = ("_files", "kit-de-modeles", "retours-recette")  # folders whose files reference each other
BATCH = 20

# Answer format imposed on Claude; its French keys are part of the exchange with the model.
SCHEMA = {
    "type": "object",
    "properties": {
        "fichiers": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"fichier": {"type": "string"}, "nouveau_nom": {"type": "string"}},
                "required": ["fichier", "nouveau_nom"],
            },
        }
    },
    "required": ["fichiers"],
}


def batches() -> Iterator[tuple[str, list[str]]]:
    for r, ds, fs in os.walk(ROOT):
        if CODE_MARKERS & set(ds + fs) or any(x.endswith((".sln", ".csproj", ".xcodeproj")) for x in ds + fs):
            ds[:] = []  # code project: left alone
            continue
        ds[:] = sorted(d for d in ds if not d.startswith(".") and not d.endswith(BUNDLES))
        rel = os.path.relpath(r, ROOT)
        if rel == "." or rel.startswith(EXCLUDED):
            continue
        fs = sorted(f for f in fs if not f.startswith(".") and (not DOCS_ONLY or f.lower().endswith(DOCS)))
        for i in range(0, len(fs), BATCH):
            yield rel, [os.path.join(r, f) for f in fs[i : i + BATCH]]


def propose(rel: str, files: list[str]) -> list[dict[str, Any]]:
    # The prompt stays in French: the convention it applies produces French names.
    blocks = []
    for p in files:
        materialize(p)
        txt = extract(p)
        name = os.path.basename(p)
        blocks.append(
            f"### {name}\n"
            + (
                f"Extrait :\n{txt}"
                if txt
                else "(pas de texte : déduis du nom, ou lis-le avec Read si c'est un PDF ou une image : " + p + ")"
            )
        )
    prompt = f"""Renomme les fichiers du dossier "{rel}" (documents de {SETTINGS["proprietaire"]}) \
selon cette convention :

{CONVENTION}
Le dossier donne le thème : ne répète pas son nom dans le fichier sauf si c'est l'émetteur.
Si le nom respecte déjà la convention, renvoie-le à l'identique. N'invente pas de date : prends-la dans le contenu \
ou dans le nom actuel, sinon utilise la forme sans date.
Le champ "fichier" reprend EXACTEMENT le nom donné après "###". Réponds pour chaque fichier.

{chr(10).join(blocks)}
"""
    cmd = [
        CLAUDE,
        "-p",
        prompt,
        "--model",
        MODEL,
        "--output-format",
        "json",
        "--json-schema",
        json.dumps(SCHEMA),
        "--tools",
        "Read",
        "--allowedTools",
        "Read",
        "--add-dir",
        ROOT,
        "--strict-mcp-config",
        "--setting-sources",
        "project",
        "--no-session-persistence",
    ]
    env = dict(os.environ, PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin")
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=900, cwd=tempfile.gettempdir(), env=env)
    data = json.loads(r.stdout)
    res = data.get("structured_output") or json.loads(data["result"])
    by = {re.sub(r"[^0-9a-z]", "", unicodedata.normalize("NFKD", os.path.basename(p)).lower()): p for p in files}
    out = []
    for d in res["fichiers"]:
        src = by.get(re.sub(r"[^0-9a-z]", "", unicodedata.normalize("NFKD", d["fichier"]).lower()))
        if src:
            new = clean_name(d["nouveau_nom"], os.path.basename(src))
            out.append({"de": os.path.relpath(src, ROOT), "vers": os.path.join(rel, new)})
    return out


def plan(prefix: str | None = None) -> None:
    todo = [b for b in batches() if not prefix or b[0].startswith(prefix)]
    print(f"{sum(len(f) for _, f in todo)} files in {len(todo)} batches", flush=True)
    res = []
    with concurrent.futures.ThreadPoolExecutor(4) as ex:
        for i, r in enumerate(ex.map(lambda a: propose(*a), todo)):
            res += r
            print(f"batch {i + 1}/{len(todo)}", flush=True)
    if prefix and os.path.exists(PLAN):  # replaces only the part planned again
        with open(PLAN, encoding="utf-8") as handle:
            existing = json.load(handle)
        res = [e for e in existing if not e["de"].startswith(prefix)] + res
    for e in res:
        e.pop("collision_avec", None)
        e.pop("doublon_exact", None)
    # collisions and exact duplicates
    seen: dict[str, dict[str, Any]] = {}
    for e in res:
        e["identique"] = e["de"] == e["vers"]
        k = e["vers"].lower()
        if k in seen:
            a, b = os.path.join(ROOT, seen[k]["de"]), os.path.join(ROOT, e["de"])
            e["collision_avec"] = seen[k]["de"]
            e["doublon_exact"] = sha(a) == sha(b)
        else:
            seen[k] = e
    with open(PLAN, "w", encoding="utf-8") as handle:
        json.dump(res, handle, ensure_ascii=False, indent=1)
    with open(PLAN.replace(".json", ".tsv"), "w", encoding="utf-8") as f:
        for e in res:
            if not e["identique"]:
                flag = " [DOUBLON]" if e.get("doublon_exact") else (" [COLLISION]" if e.get("collision_avec") else "")
                f.write(f"{e['de']}\t{os.path.basename(e['vers'])}{flag}\n")
    n = sum(not e["identique"] for e in res)
    print(
        f"plan: {n} renames, {sum(1 for e in res if e.get('doublon_exact'))} duplicates, "
        f"{sum(1 for e in res if e.get('collision_avec') and not e.get('doublon_exact'))} collisions"
    )


def _norm_lower(text: str) -> str:
    return unicodedata.normalize("NFC", text).lower()


def apply() -> None:
    with open(PLAN, encoding="utf-8") as handle:
        res = json.load(handle)
    undo_log = []
    # collisions: the most recent file is kept, the other one goes to the Trash
    losers = set()
    for e in res:
        if e.get("collision_avec") and not e.get("doublon_exact"):
            a, b = os.path.join(ROOT, e["de"]), os.path.join(ROOT, e["collision_avec"])
            if os.path.exists(a) and os.path.exists(b):
                losers.add(e["de"] if os.path.getmtime(a) < os.path.getmtime(b) else e["collision_avec"])
    for rel in losers:
        to_trash(os.path.join(ROOT, rel))
        undo_log.append({"corbeille": rel})
    for e in res:
        if e["de"] in losers:
            continue
        if e["identique"]:
            continue
        src = os.path.join(ROOT, e["de"])
        if not os.path.exists(src):
            continue
        if e.get("doublon_exact"):
            to_trash(src)
            undo_log.append({"corbeille": e["de"]})
            continue
        dst = os.path.join(ROOT, e["vers"])
        if _norm_lower(dst) != _norm_lower(src):  # a mere change of case or accents: not a conflict
            dst = unique(dst)
        os.rename(src, dst)
        undo_log.append({"de": e["de"], "vers": os.path.relpath(dst, ROOT)})
    with open(UNDO, "w", encoding="utf-8") as handle:
        json.dump(undo_log, handle, ensure_ascii=False, indent=1)
    print(
        f"{sum('vers' in u for u in undo_log)} renamed, "
        f"{sum('corbeille' in u for u in undo_log)} duplicates sent to the Trash"
    )


def undo() -> None:
    with open(UNDO, encoding="utf-8") as handle:
        entries = json.load(handle)
    for u in reversed(entries):
        if "vers" in u and os.path.exists(os.path.join(ROOT, u["vers"])):
            os.rename(os.path.join(ROOT, u["vers"]), os.path.join(ROOT, u["de"]))
    print("undone (the duplicates are in the Trash)")


if __name__ == "__main__":
    commands: dict[str, Callable[..., None]] = {"plan": plan, "apply": apply, "undo": undo}
    commands[sys.argv[1]](*sys.argv[2:])
