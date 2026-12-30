"""Execution modes: full Mac sorting, server --decide, Mac --apply, and --deposit."""

import fcntl
import hashlib
import http.client
import os
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from types import FrameType
from typing import Any

from sorter import activity, moves, screens
from sorter.config import (
    APPLIED,
    ATTACH_INBOX,
    CAPTURES,
    CHROME_INBOXES,
    CLEANUP,
    DATA,
    DOCUMENTS,
    DOWNLOADS,
    DRIVE,
    DRIVE_INBOX,
    DRIVE_INBOXES,
    DRIVE_RCLONE,
    DRY,
    EXTERNAL,
    GMAIL_INBOX,
    HERE,
    ICLOUD,
    INBOX,
    LOCK,
    MAX_SIZE,
    MIN_AGE,
    OFFICE,
    PARTIAL_EXT,
    PLAN,
    REPORT,
    RESULTS,
    REVIEW_BILAN,
    REVIEW_KINDS,
    REVIEW_NO_TRASH,
    REVIEW_PAUSE,
    ROLE,
    SETTINGS,
    THEME,
    THRESHOLD,
    TOPICS,
    UNREADABLE,
    archive_of,
    is_archive,
    log,
    nfc,
    notify,
    read_json,
    write_json,
)
from sorter.drive import DriveError, drive_move, rclone
from sorter.files import (
    dedupe,
    inbox_of,
    load_kept,
    make_action,
    materialize,
    pending,
    place,
    relative,
    save_kept,
    sig,
    to_trash,
    twin,
    unique,
    where,
)
from sorter.journal import DRIVE_WHAT, MAC_FINE, downloads_events, filed, kept_why, mac_event, public_reason
from sorter.kept import KeptFiles
from sorter.models import choose
from sorter.review import PHOTOS, Review

DOWNLOADS_SEEN = os.path.join(DATA, "downloads.json")
_RUNTIME_ERRORS = (
    OSError,
    subprocess.SubprocessError,
    http.client.HTTPException,
    shutil.Error,
    DriveError,
    RuntimeError,
    ValueError,
    KeyError,
    TypeError,
    AttributeError,
)


@dataclass
class _DecideContext:
    """Mutable state shared across phases of a server `--decide` pass."""

    actions: list[dict[str, Any]] = field(default_factory=list)
    done: dict[str, list[Any]] = field(default_factory=dict)
    later: list[tuple[Any, ...]] = field(default_factory=list)
    in_drive: list[str] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)
    kept: KeptFiles = field(default_factory=KeptFiles.load)

    def server_side(self, path: str) -> bool:
        """Return True if the server can act directly on `path` inside Google Drive."""
        return bool(DRIVE_RCLONE) and inbox_of(path) in DRIVE_INBOXES

    def by_server(self, path: str, what: str, act: Callable[[], str]) -> str | None:
        """Execute a server-side Drive operation via rclone, logging failures without raising."""
        REPORT.running("drive")
        try:
            result = act()
            self.done["|".join(relative(path))] = [f"ok (serveur) : {result}", time.time()]
            self.in_drive.append(path)
            _drop_emptied_in_drive(path)
            return result
        except DriveError as exc:
            self.failures.append(os.path.basename(path))
            log(f"ERREUR  {what} {os.path.basename(path)} : {exc}")
            activity.log(
                "échec",
                os.path.basename(path),
                src=where(os.path.dirname(path)),
                detail=f"{DRIVE_WHAT.get(what, what)} impossible, nouvel essai au prochain passage : {exc}",
            )
            return None


def _drop_emptied_in_drive(path: str) -> None:
    """The folder dropped into the Drive's "00 À trier" goes with its last file; rclone refuses to remove a full one."""
    folder = os.path.dirname(path)
    if folder == inbox_of(path) or not DRIVE_RCLONE:
        return
    try:
        rclone("rmdir", DRIVE_RCLONE + os.path.relpath(folder, DRIVE))
    except DriveError:
        pass  # files are left in it: a later pass empties it


def audit() -> None:
    """Run tidiness audit for the Dashboard (no AI, names and dates only)."""
    subprocess.run([sys.executable, "-I", os.path.join(HERE, "sorter", "audit.py")], capture_output=True, timeout=300)


def batch(files: list[str], moved: list[str], kept: list[str]) -> None:
    choices, failure, _ = choose(files)
    for src, dest, new, conf, answer, _ai in choices:
        name = os.path.basename(src)
        if dest is None:
            if os.path.dirname(src) != ATTACH_INBOX:
                kept.append(name)
            if not DRY and os.path.dirname(src) in EXTERNAL:
                os.makedirs(DRIVE_INBOX, exist_ok=True)
                target = unique(os.path.join(DRIVE_INBOX, name))
                shutil.move(src, target)
                save_kept(target)
            elif not DRY:
                save_kept(src)
            log(
                f"GARDÉ   {name}  (confidence {conf:.2f}, "
                f"proposed: {answer.get('destination')}) — {answer.get('raison')}"
            )
            continue
        base = DRIVE if name.lower().endswith(OFFICE) else ICLOUD
        target = unique(os.path.join(base, dest, new))
        if DRY:
            log(f"[dry run] {name}  ->  {os.path.relpath(target, ICLOUD)}  ({conf:.2f}) — {answer.get('raison')}")
            continue
        os.makedirs(os.path.dirname(target), exist_ok=True)
        shutil.move(src, target)
        moved.append(f"{new} → {dest}")
        prefix = "Drive/" if base == DRIVE else ""
        log(f"RANGÉ   {name}  ->  {prefix}{os.path.relpath(target, base)}  ({conf:.2f}) — {answer.get('raison')}")
    if failure:
        raise failure


def main() -> None:
    lock = open(LOCK, "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return
    try:
        moved: list[str] = []
        kept: list[str] = []
        done: set[str] = set()
        while True:
            files = pending(
                (DOWNLOADS, GMAIL_INBOX, DRIVE_INBOX) + CHROME_INBOXES + (DRIVE, INBOX, ATTACH_INBOX),
                skip=lambda p: p in done,
            )
            if not files:
                break
            done.update(files)
            ready = []
            for path in files:
                if materialize(path):
                    ready.append(path)
                else:
                    log(f"ATTENTE {os.path.basename(path)}  (not downloaded from iCloud yet, retried on the next pass)")
            files = dedupe(ready)[0]
            if files:
                batch(files, moved, kept)
        if moved or kept:
            msg = f"{len(moved)} rangé(s)" + (f", {len(kept)} laissé(s) dans À trier" if kept else "")
            if len(moved) == 1:
                msg = moved[0]
            notify(msg)
    except _RUNTIME_ERRORS as exc:
        log(f"ERREUR  {exc}")
        notify(f"Erreur du tri : {exc}"[:200])
    finally:
        lock.close()
    audit()


def stopped(signum: int, _frame: FrameType | None) -> None:
    REPORT.fail("arrêté avant la fin : délai dépassé ou arrêt du serveur")
    activity.failed("passage du tri", "passage arrêté avant la fin : délai dépassé ou arrêt du serveur")
    sys.exit(128 + signum)


def _reconcile_plan(
    plan: dict[str, Any], returned: dict[str, Any], withdrawn: dict[str, Any], ctx: _DecideContext
) -> list[tuple[dict[str, Any], str]]:
    """Reconcile Mac results and withdrawn review actions, updating the icloud step report."""
    came_back: list[str] = []
    reviewed: list[tuple[dict, str]] = []

    def record_returned(action: dict[str, Any]) -> None:
        status = returned[action["id"]]
        ctx.done[f"{action['source']['racine']}|{action['source']['chemin']}"] = [status, time.time()]
        log(f"MAC     {action['type']} {action['source']['chemin']} : {status}")
        came_back.append(status)
        ctx.later.append(mac_event(action, status))
        if action.get("type") in REVIEW_KINDS:
            reviewed.append((action, status))
        withdrawn.pop(action["id"], None)

    for action in plan.get("actions", []):
        if action["id"] in returned:
            record_returned(action)
        elif action.get("type") in REVIEW_KINDS and CLEANUP != "on":
            withdrawn[action["id"]] = {"action": action, "time": time.time()}
            ctx.later.append(
                (
                    "annulé",
                    os.path.basename(action["source"]["chemin"]),
                    {
                        "src": place(action["source"]["racine"], os.path.dirname(action["source"]["chemin"])),
                        "detail": (
                            f"relecture {'arrêtée' if CLEANUP == 'off' else 'revenue à son essai'} : "
                            "retiré du plan, le Mac ne le fera pas"
                        ),
                    },
                )
            )
            log(
                f"review: {action['type']} {action['source']['chemin']} withdrawn from the Mac's plan "
                f"(FILE_SORTER_CLEANUP={CLEANUP})"
            )
        elif time.time() - action.get("cree_le", 0) < 7 * 86400:
            ctx.actions.append(action)
            withdrawn.pop(action["id"], None)

    plan_ids = {a["id"] for a in plan.get("actions", [])}
    for ident, item in list(withdrawn.items()):
        if ident in returned and ident not in plan_ids:
            record_returned(item["action"])
        elif time.time() - item.get("time", 0) > 8 * 86400:
            del withdrawn[ident]

    if came_back:
        errors = sum(status not in MAC_FINE for status in came_back)
        REPORT.set(
            "icloud",
            *(("failed", f"le Mac n'a pas pu appliquer {errors} action(s) du plan") if errors else ("ok",)),
        )
    elif not ctx.actions:
        REPORT.set("icloud", "skipped")
    return reviewed


def _handle_duplicates(duplicates: list[tuple[str, str]], ctx: _DecideContext) -> None:
    """Trash inbox duplicates directly in Drive via rclone or enqueue Mac trash actions."""
    for path, orig in duplicates:
        name = os.path.basename(path)
        if ctx.server_side(path):
            assert DRIVE_RCLONE is not None
            remote = DRIVE_RCLONE + os.path.relpath(path, DRIVE)

            def _trash_dup(r: str = remote) -> str:
                return rclone("deletefile", "--drive-use-trash", r) or "corbeille du Drive"

            trashed = ctx.by_server(path, "doublon", _trash_dup)
            if trashed:
                log(f"DOUBLON {name}  (identical to {orig}) -> the Drive's trash, by the server")
                activity.log(
                    "doublon",
                    name,
                    src=where(os.path.dirname(path)),
                    dst="corbeille du Drive",
                    detail=f"identique à {twin(orig)} : mis à la corbeille du Drive par le serveur",
                )
            continue
        ctx.actions.append(make_action("doublon", path, original=nfc(orig)))
        log(f"DOUBLON {name}  (identical to {orig}) -> Trash, by the Mac")
        ctx.later.append(
            (
                "doublon",
                name,
                {
                    "src": where(os.path.dirname(path)),
                    "dst": "Corbeille du Mac",
                    "detail": f"identique à {twin(orig)} : le Mac le met à la Corbeille à son prochain passage",
                },
            )
        )


def _handle_kept_choice(src: str, conf: float, answer: dict[str, Any], ai: dict[str, Any], ctx: _DecideContext) -> None:
    """Leave a doubtful file in place or relocate it into Drive 00 À trier."""
    name, origin = os.path.basename(src), where(os.path.dirname(src))
    signature = sig(src)
    why = kept_why(conf, answer, TOPICS.threshold(str(answer.get("destination") or ""), THRESHOLD))
    if os.path.dirname(src) in (GMAIL_INBOX,) + CHROME_INBOXES + (DRIVE,):
        if ctx.server_side(src):
            inbox_rel = os.path.relpath(DRIVE_INBOX, DRIVE)

            def _move_to_inbox(s: str = src, n: str = name) -> str:
                return drive_move(s, inbox_rel, n)

            moved = ctx.by_server(src, "vers 00 À trier", _move_to_inbox)
            if not moved:
                return
            activity.log(
                "à trier",
                name,
                src=origin,
                dst=place("drive", moved),
                detail=f"{why} ; mis dans 00 À trier par le serveur",
                **ai,
            )
        else:
            ctx.actions.append(make_action("vers_a_trier", src))
            ctx.later.append(
                (
                    "à trier",
                    name,
                    {
                        "src": origin,
                        "dst": where(DRIVE_INBOX),
                        "detail": f"{why} ; le Mac le met dans 00 À trier à son prochain passage",
                        **ai,
                    },
                )
            )
    elif signature not in load_kept():  # one asked again and still doubtful is no news
        activity.log("gardé", name, src=origin, detail=why, **ai)
    save_kept(src, signature)
    log(f"GARDÉ   {name}  (confidence {conf:.2f}, proposed: {answer.get('destination')}) — {answer.get('raison')}")


def _handle_filing_choices(choices: list[tuple[Any, ...]], ctx: _DecideContext) -> None:
    """Apply or enqueue filing decisions produced by `choose()`."""
    for src, dest, new, conf, answer, model in choices:
        name, origin = os.path.basename(src), where(os.path.dirname(src))
        ai = {**model, "confidence": conf}
        if dest is None:
            _handle_kept_choice(src, conf, answer, ai, ctx)
            continue
        base = "drive" if name.lower().endswith(OFFICE) else "icloud"
        if base == "drive" and ctx.server_side(src):

            def _file_in_drive(s: str = src, d: str = dest, n: str = new) -> str:
                return drive_move(s, d, n)

            target = ctx.by_server(src, "rangement", _file_in_drive)
            if target:
                log(f"RANGÉ   {name}  ->  Drive/{target}  ({conf:.2f}) — {answer.get('raison')} (by the server)")
                for act_name, obj, fields in filed(
                    name, origin, place("drive", target), answer, ai, "rangé par le serveur dans le Drive"
                ):
                    activity.log(act_name, obj, **fields)
            continue
        ctx.actions.append(
            make_action(
                "ranger",
                src,
                cible={"racine": base, "chemin": nfc(os.path.join(dest, new))},
                confiance=conf,
                raison=answer.get("raison", ""),
            )
        )
        prefix = "Drive/" if base == "drive" else ""
        log(f"PLAN    {name}  ->  {prefix}{os.path.join(dest, new)}  ({conf:.2f}) — {answer.get('raison')}")
        ctx.later += filed(
            name,
            origin,
            place(base, nfc(os.path.join(dest, new))),
            answer,
            ai,
            "le Mac le range à son prochain passage",
        )


def _run_review_pass(
    review: Review, reviewed: list[tuple[dict[str, Any], str]], has_inbox_files: bool, ctx: _DecideContext
) -> None:
    """Run pending review actions, folder walk (when inboxes are idle), and bilan logging."""
    try:
        review.planned = {f"{a['source']['racine']}|{a['source']['chemin']}" for a in ctx.actions}
        review.by_server = ctx.by_server
        for action, status in reviewed:
            review.returned(action, status)
        if CLEANUP == "on":
            review.apply_pending()
        if CLEANUP in ("trial", "on") and not has_inbox_files:
            review.walk()
        if CLEANUP in ("trial", "on"):
            try:
                review.bilan()
            except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
                review.state["bilan"] = REVIEW_BILAN
                log(f"ERREUR  review: bilan {type(exc).__name__} {exc}")
    except _RUNTIME_ERRORS as exc:
        review.state["pause_until"] = time.time() + REVIEW_PAUSE
        log(f"ERREUR  review: {type(exc).__name__} {exc}")
        REPORT.set("decide", "failed", f"relecture des dossiers en pause une heure : erreur {type(exc).__name__}")
        activity.log("échec", "relecture des dossiers", detail=f"en pause une heure : {type(exc).__name__} : {exc}")


def _persist_decide_outputs(ctx: _DecideContext, review: Review | None, results: dict[str, Any]) -> None:
    """Update Drive/plan step reports, persist plan.json and review.json, and flush activity logs."""
    REPORT.set(
        "drive",
        *(
            ("failed", f"{len(ctx.failures)} déplacement(s) dans le Drive en échec, nouvel essai au prochain passage")
            if ctx.failures
            else ("ok",)
            if ctx.in_drive
            else ("skipped",)
        ),
    )
    REPORT.running("plan")
    write_json(
        PLAN, {"genere_a": datetime.now().isoformat(timespec="seconds"), "actions": ctx.actions, "faites": ctx.done}
    )
    if review and review.changed():
        try:
            review.save()
        except OSError as exc:
            log(f"ERREUR  review.json not written: {exc}")
    REPORT.set("plan", "ok" if ctx.actions else "skipped")
    for act_name, obj, fields in ctx.later + downloads_events(results.get("telechargements") or []):
        activity.log(act_name, obj, **fields)


def _kept_duplicates(sources: tuple[str, ...], skip: Callable[[str], bool]) -> list[tuple[str, str]]:
    """The kept files whose twin was filed since they were left there. Bytes only, no model is asked."""
    kept = load_kept()
    folders = [folder for folder in sources if os.path.isdir(folder) and folder != DRIVE]
    paths = [os.path.join(folder, name) for folder in folders for name in sorted(os.listdir(folder))]
    left = [p for p in paths if os.path.isfile(p) and sig(p) in kept and not skip(p)]
    return dedupe(left)[1] if left else []


def _collect_inbox_files(ctx: _DecideContext) -> list[str]:
    """Scan inboxes, remove byte-identical duplicates, report inbox health, and return files to classify."""
    planned = {f"{a['source']['racine']}|{a['source']['chemin']}" for a in ctx.actions} | set(ctx.done)
    sources = (GMAIL_INBOX, DRIVE_INBOX) + CHROME_INBOXES + (DRIVE, INBOX, ATTACH_INBOX)

    def skip(path: str) -> bool:
        return "|".join(relative(path)) in planned

    files = pending(sources, skip, ctx.kept.again)
    found = bool(files)
    duplicates: list[tuple[str, str]] = []
    if files:
        files, duplicates = dedupe(files)
    elif ctx.kept.comparison_due() and not UNREADABLE:
        duplicates = _kept_duplicates(sources, skip)
        ctx.kept.compared_at = time.time()
    ctx.kept.asked(path for path, _ in duplicates)
    if not found and not UNREADABLE:
        ctx.kept.again.clear()  # the signatures left are of files gone since
    REPORT.set(
        "inboxes",
        *(
            ("failed", "arrivée illisible pour l'instant : " + ", ".join(UNREADABLE))
            if UNREADABLE
            else ("ok",)
            if found
            else ("skipped",)
        ),
    )
    _handle_duplicates(duplicates, ctx)
    return files


def _classify_inbox_files(files: list[str], ctx: _DecideContext) -> Exception | None:
    """Classify ready inbox files, update the decide step report, and apply/plan choices."""
    if not files:
        REPORT.set("decide", "skipped")
        return None
    REPORT.running("decide")
    choices, failure, waiting = choose(files)
    REPORT.set(
        "decide",
        *(
            (
                "failed",
                f"le modèle local n'a pas répondu pour {waiting} fichier(s) : nouvel essai au prochain passage",
            )
            if waiting
            else ("ok",)
        ),
    )
    if not failure:  # signatures are read before the files move
        ctx.kept.asked(files)
    _handle_filing_choices(choices, ctx)
    return failure


def _plan_screens(ctx: _DecideContext) -> screens.Seen | None:
    """Plan the move of the screenshots a topic recognises; a failure here never stops the sorting."""
    try:
        found, seen = screens.look()
    except _RUNTIME_ERRORS as exc:
        log(f"ERREUR  screens: {type(exc).__name__} {exc}")
        return None
    for screen in found:
        name = nfc(os.path.basename(screen.path))
        target = {"racine": "icloud", "chemin": f"{screen.into}/{name}"}
        reason = f"« {screen.words} » lu sur la capture"
        ctx.actions.append(make_action("ranger", screen.path, cible=target, confiance=1.0, raison=reason))
        log(f"PLAN    {name}  ->  {target['chemin']} — {reason}")
        ctx.later += filed(
            name,
            where(os.path.dirname(screen.path)),
            place("icloud", target["chemin"]),
            {"raison": reason},
            {},
            "le Mac la range à son prochain passage",
        )
    return seen


def _plan_moves(ctx: _DecideContext) -> set[str] | None:
    """Plan the moves the owner asked for (moves.json); -> what to remember once the plan is written."""
    try:
        found, seen = moves.due()
    except _RUNTIME_ERRORS as exc:
        log(f"ERREUR  moves: {type(exc).__name__} {exc}")
        return None
    for source, move in found:
        target = {"racine": "icloud", "chemin": nfc(move.target)}
        ctx.actions.append(make_action("deplacer", source, cible=target, confiance=1.0, raison="demandé par toi"))
        log(f"PLAN    {move.source}  ->  {move.target} — asked by the owner")
    return seen


def decide() -> None:
    """Server mode: decide inbox filing, execute Drive moves via rclone, run folder review, write plan.json."""
    lock = open(LOCK, "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return
    signal.signal(signal.SIGTERM, stopped)
    ctx = _DecideContext()
    try:
        REPORT.running("inboxes")
        plan = read_json(PLAN, {"actions": [], "faites": {}})
        results = read_json(RESULTS, {})
        ctx.done = {k: v for k, v in plan.get("faites", {}).items() if time.time() - v[1] < 3600}
        try:
            review = Review(ctx.actions, ctx.later)
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            review = None
            log(f"ERREUR  review: {type(exc).__name__} {exc}")
        reviewed = _reconcile_plan(plan, results.get("appliques", {}), review.withdrawn if review else {}, ctx)
        files = _collect_inbox_files(ctx)
        failure = _classify_inbox_files(files, ctx)
        if review:
            _run_review_pass(review, reviewed, bool(files), ctx)
        seen = _plan_screens(ctx)
        asked_moves = _plan_moves(ctx)
        _persist_decide_outputs(ctx, review, results)
        ctx.kept.save()
        if asked_moves is not None:
            moves.remember(asked_moves)
        if seen:
            seen.save()
        if failure:
            REPORT.running("decide")
            raise failure
        activity.recovered("passage du tri")
    except Exception as exc:
        log(f"ERREUR  {exc}")
        reason = public_reason(exc, REPORT.current())
        REPORT.fail(reason)
        activity.failed("passage du tri", f"{reason} ; {type(exc).__name__} : {exc}")
        notify("Erreur du tri des fichiers sur le serveur : voir son journal")
        raise
    finally:
        lock.close()
    REPORT.finish()
    if ctx.failures:
        log(
            f"ERREUR  {len(ctx.failures)} move(s) in the Drive failed, "
            f"retried on the next pass: {', '.join(ctx.failures)}"
        )
        sys.exit(1)


def prune(folder: str, base: str) -> None:
    """Remove folders emptied by archiving or deletion (never top-level or level-2 theme folders)."""
    while len(nfc(os.path.relpath(folder, base)).split(os.sep)) > 2 and not os.path.relpath(folder, base).startswith(
        ".."
    ):
        try:
            if [f for f in os.listdir(folder) if f != ".DS_Store"]:
                return
            ds_store = os.path.join(folder, ".DS_Store")
            if os.path.exists(ds_store):
                os.remove(ds_store)
            os.rmdir(folder)
        except OSError:
            return
        log(f"VIDÉ    {os.path.relpath(folder, base)} (empty folder removed)")
        folder = os.path.dirname(folder)


def _resolve_action_path(spec: dict[str, Any], roots: dict[str, str]) -> str:
    """Resolve and confine a plan action path specification inside iCloud or Google Drive."""
    base = roots[spec["racine"]]
    resolved = os.path.normpath(os.path.join(base, nfc(spec["chemin"])))
    if not resolved.startswith(base + os.sep) or ".." in spec["chemin"].split("/"):
        raise ValueError("chemin hors d'iCloud et du Drive")
    return resolved


def _validate_action_source(action: dict[str, Any], src: str) -> None:
    """Verify that an action's source path belongs to an allowed theme folder or inbox."""
    if action["type"] in REVIEW_KINDS:
        top = nfc(action["source"]["chemin"]).split("/")
        if len(top) < 2 or not THEME.match(top[0]) or top[0].startswith("00 ") or is_archive(top[0]):
            raise ValueError("source hors des dossiers par thèmes")
        if any(b in "/" + "/".join(top[:-1]) for b in tuple(SETTINGS.get("paquets") or ()) + (PHOTOS,)):
            raise ValueError("source dans un dossier que la relecture ne touche pas")
        return
    if action["type"] == "deplacer":
        paths = (action["source"], action["cible"])
        if any(path["racine"] != "icloud" or not moves.in_theme(path["chemin"]) for path in paths):
            raise ValueError("déplacement hors des dossiers par thèmes d'iCloud")
        return
    allowed = tuple(nfc(x) for x in (INBOX, GMAIL_INBOX, DRIVE_INBOX, ATTACH_INBOX) + CHROME_INBOXES + (DRIVE,))
    capture = action["type"] == "ranger" and nfc(relative(src)[1]).startswith(CAPTURES) and src.lower().endswith(".png")
    if nfc(inbox_of(src)) not in allowed and not capture:
        raise ValueError("source hors des boîtes d'arrivée")


def _drop_emptied(folder: str) -> None:
    """Remove a folder dropped into "00 À trier" once its last file left it."""
    if nfc(os.path.dirname(folder)) not in (nfc(INBOX), nfc(DRIVE_INBOX)):
        return
    if any(name != ".DS_Store" for name in os.listdir(folder)):
        return
    shutil.rmtree(folder)
    log(f"VIDÉ    {os.path.basename(folder)} (empty folder removed)")


def _apply_deposit(action: dict[str, Any], roots: dict[str, str], moved: list[str]) -> str:
    """Write a server-provided text file into iCloud or Google Drive."""
    if action["cible"]["chemin"].startswith("00 "):
        raise ValueError("destination dans une boîte d'arrivée")
    target = unique(_resolve_action_path(action["cible"], roots))
    os.makedirs(os.path.dirname(target), exist_ok=True)
    with open(target, "w", encoding="utf-8") as handle:
        handle.write(action["contenu"])
    moved.append(f"{os.path.basename(target)} → {os.path.dirname(action['cible']['chemin'])}")
    log(f"DÉPOSÉ  {os.path.relpath(target, roots[action['cible']['racine']])}")
    return "ok"


def _apply_ranger(action: dict[str, Any], src: str, roots: dict[str, str], moved: list[str]) -> None:
    """Move a validated inbox file into its chosen destination folder."""
    if action["cible"]["chemin"].startswith("00 "):
        raise ValueError("destination dans une boîte d'arrivée")
    target = unique(_resolve_action_path(action["cible"], roots))
    os.makedirs(os.path.dirname(target), exist_ok=True)
    shutil.move(src, target)
    dest = os.path.dirname(action["cible"]["chemin"])
    moved.append(f"{os.path.basename(target)} → {dest}")
    prefix = "Drive/" if action["cible"]["racine"] == "drive" else ""
    log(
        f"RANGÉ   {os.path.basename(src)}  ->  "
        f"{prefix}{os.path.relpath(target, roots[action['cible']['racine']])}  "
        f"({action.get('confiance', 0):.2f}) — {action.get('raison', '')}"
    )


def _apply_deplacer(action: dict[str, Any], src: str, roots: dict[str, str]) -> None:
    """Carry out a move the owner asked for; a name already taken is an error to read, not a « (2) » to discover."""
    target = _resolve_action_path(action["cible"], roots)
    if os.path.exists(target) and not os.path.samefile(src, target):
        raise ValueError("un fichier porte déjà ce nom")
    os.makedirs(os.path.dirname(target), exist_ok=True)
    shutil.move(src, target)
    log(f"DÉPLACÉ {os.path.basename(src)}  ->  {action['cible']['chemin']}")


def _apply_archiver(action: dict[str, Any], src: str, roots: dict[str, str]) -> None:
    """Move a reviewed theme-folder document into its root's archive and prune empty parents."""
    if action["cible"]["racine"] != action["source"]["racine"] or not is_archive(
        nfc(action["cible"]["chemin"]).split("/")[0]
    ):
        raise ValueError("destination hors des archives")
    target = unique(_resolve_action_path(action["cible"], roots))
    os.makedirs(os.path.dirname(target), exist_ok=True)
    shutil.move(src, target)
    prune(os.path.dirname(src), roots[action["source"]["racine"]])
    prefix = "Drive/" if action["cible"]["racine"] == "drive" else ""
    log(
        f"ARCHIVÉ {os.path.basename(src)}  ->  "
        f"{prefix}{os.path.relpath(target, roots[action['cible']['racine']])} — {action.get('raison', '')}"
    )


def _apply_supprimer(action: dict[str, Any], src: str, roots: dict[str, str]) -> None:
    """Send a reviewed document to the Mac's Trash after verifying no-trash and kept-copy guards."""
    if action["source"]["racine"] in REVIEW_NO_TRASH:
        msg = (
            "rien n'est mis à la corbeille dans le Drive"
            if action["source"]["racine"] == "drive"
            else "rien n'est mis à la corbeille par la relecture"
        )
        raise ValueError(msg)
    kept_copy = action.get("garde")
    if kept_copy and not any(
        os.path.exists(os.path.join(roots[kept_copy["racine"]], *prefix, nfc(kept_copy["chemin"])))
        for prefix in ((), (archive_of(roots[kept_copy["racine"]]),))
    ):
        raise ValueError("l'exemplaire gardé à sa place n'est plus là")
    to_trash(src)
    prune(os.path.dirname(src), roots[action["source"]["racine"]])
    log(f"SUPPRIMÉ {os.path.basename(src)}  -> Trash — {action.get('raison', '')}")


def apply_action(action: dict[str, Any], moved: list[str], kept: list[str]) -> str | None:
    """Execute one validated action from plan.json on the Mac."""
    roots = {"icloud": ICLOUD, "drive": DRIVE}
    if action["type"] == "deposer":
        return _apply_deposit(action, roots, moved)

    src = _resolve_action_path(action["source"], roots)
    _validate_action_source(action, src)
    if not os.path.exists(src):
        return "absent"
    if action["type"] not in REVIEW_KINDS and not materialize(src):
        return None
    if os.path.getsize(src) != action["taille"]:
        return "modifié depuis la décision"

    kind, name = action["type"], os.path.basename(src)
    if kind == "doublon":
        to_trash(src)
        log(f"DOUBLON {name}  (identical to {action.get('original')}) -> Trash")
    elif kind == "vers_a_trier":
        shutil.move(src, unique(os.path.join(DRIVE_INBOX, name)))
        kept.append(name)
        log(f"GARDÉ   {name}  -> 00 À trier (server's decision)")
    elif kind == "ranger":
        _apply_ranger(action, src, roots, moved)
    elif kind == "deplacer":
        _apply_deplacer(action, src, roots)
    elif kind == "archiver":
        _apply_archiver(action, src, roots)
    elif kind == "supprimer":
        _apply_supprimer(action, src, roots)
    else:
        raise ValueError(f"action inconnue : {kind}")
    _drop_emptied(os.path.dirname(src))
    return "ok"


def note_download(action: str, name: str, size: int, dest: str, detail: str = "") -> None:
    seen = [x for x in read_json(DOWNLOADS_SEEN, []) if time.time() - x.get("t", 0) < 7 * 86400]
    when = datetime.now().isoformat(timespec="seconds")
    seen.append(
        {
            "id": hashlib.sha1(f"{name}|{size}|{when}".encode()).hexdigest()[:16],
            "t": time.time(),
            "quand": when,
            "action": action,
            "nom": name,
            "taille": size,
            "vers": dest,
            "detail": detail,
        }
    )
    write_json(DOWNLOADS_SEEN, seen[-300:])


def move_downloads() -> None:
    if not os.path.isdir(DOWNLOADS) or not os.path.isdir(DRIVE):
        return
    kept = load_kept()
    for name in sorted(os.listdir(DOWNLOADS)):
        path = os.path.join(DOWNLOADS, name)
        if name.startswith(".") or name.lower().endswith(PARTIAL_EXT) or not os.path.isfile(path) or sig(path) in kept:
            continue
        st = os.stat(path)
        if time.time() - max(st.st_mtime, st.st_ctime) < MIN_AGE:
            continue
        if not name.lower().endswith(DOCUMENTS):
            save_kept(path)
            log(f"LAISSÉ  {name}  (not a document) left in Downloads")
            note_download(
                "laissé",
                name,
                st.st_size,
                "Téléchargements",
                "pas un document : installeur, archive, vidéo… gardé dans Téléchargements",
            )
            continue
        if st.st_size > MAX_SIZE:
            save_kept(path)
            log(f"TROP GROS {name}  ({st.st_size // 2**20} MB) left in Downloads")
            notify(f"{name} ({st.st_size // 2**20} Mo) trop gros pour le Drive, laissé dans Téléchargements")
            note_download(
                "trop gros",
                name,
                st.st_size,
                "Téléchargements",
                f"{st.st_size // 2**20} Mo, au-delà de {MAX_SIZE // 2**20} Mo : gardé dans Téléchargements",
            )
            continue
        os.makedirs(DRIVE_INBOX, exist_ok=True)
        target = unique(os.path.join(DRIVE_INBOX, name))
        shutil.move(path, target)
        log(f"VERSÉ   {name}  -> Drive/00 À trier")
        note_download(
            "versé",
            name,
            st.st_size,
            where(target),
            "téléchargement du Mac versé dans la boîte du Drive, que le serveur trie",
        )


def apply_plan() -> None:
    """Mac mode: apply plan.json, pour ~/Downloads into Drive 00 À trier, write results.json."""
    lock = open(LOCK, "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return
    try:
        plan = read_json(PLAN, {"actions": []})
        applied = {k: v for k, v in read_json(APPLIED, {}).items() if time.time() - v[1] < 7 * 86400}
        moved: list[str] = []
        kept: list[str] = []
        for action in plan.get("actions", []):
            if action["id"] in applied:
                continue
            try:
                status = apply_action(action, moved, kept)
            except _RUNTIME_ERRORS as exc:
                status = f"erreur : {type(exc).__name__} {exc}"[:200]
                log(f"ERREUR  {action['type']} {action['source']['chemin']} : {status}")
            if status:
                applied[action["id"]] = [status, time.time()]
        move_downloads()
        write_json(APPLIED, applied)
        write_json(
            RESULTS,
            {
                "rendu_le": datetime.now().isoformat(timespec="seconds"),
                "appliques": {k: v[0] for k, v in applied.items()},
                "telechargements": read_json(DOWNLOADS_SEEN, []),
            },
        )
        if moved or kept:
            msg = f"{len(moved)} rangé(s)" + (f", {len(kept)} laissé(s) dans À trier" if kept else "")
            notify(moved[0] if len(moved) == 1 and not kept else msg)
    except _RUNTIME_ERRORS as exc:
        log(f"ERREUR  {exc}")
        notify(f"Erreur du tri : {exc}"[:200])
    finally:
        lock.close()
    audit()


def deposit() -> None:
    """Server mode: add a 'deposer' action to plan.json for the Mac to write."""
    idx = sys.argv.index("--deposit")
    root, rel, source_file = sys.argv[idx + 1 : idx + 4]
    if root not in ("icloud", "drive") or rel.startswith("00 ") or ".." in rel.split("/"):
        sys.exit("destination refused")
    with open(source_file, encoding="utf-8") as handle:
        content = handle.read()
    with open(LOCK, "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        plan = read_json(PLAN, {"actions": [], "faites": {}})
        target = {"racine": root, "chemin": nfc(rel)}
        ident = hashlib.sha1(f"deposer|{root}|{rel}|{content}".encode()).hexdigest()[:16]
        if all(a["id"] != ident for a in plan["actions"]):
            plan["actions"].append(
                {
                    "id": ident,
                    "type": "deposer",
                    "source": target,
                    "cible": target,
                    "contenu": content,
                    "cree_le": time.time(),
                }
            )
            write_json(PLAN, plan)
    log(f"À DÉPOSER {rel} ({len(content)} characters): the Mac will write it on its next pass")


def run_cli() -> None:
    args = sys.argv[1:]
    if "--deposit" in args:
        args = args[: args.index("--deposit") + 1] + args[args.index("--deposit") + 4 :]
    unknown = [a for a in args if a not in ("--dry-run", "--decide", "--apply", "--deposit")]
    if unknown:
        sys.exit(
            f"unknown argument {unknown[0]}: sort.py [--dry-run] | --decide | --apply "
            "| --deposit <icloud|drive> <path> <file>"
        )
    {"decide": decide, "apply": apply_plan, "deposit": deposit}.get(ROLE, main)()
