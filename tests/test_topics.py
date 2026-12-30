#!/usr/bin/env python3
"""Offline tests of the topics (topics.json): the filing question and its threshold, the screenshots recognised by
their text, the kept files asked again when the rules change, the small folders dropped into an inbox.
Runs in a sandbox: a copy of the code with the example settings, fake iCloud and Drive folders, no model asked."""

import dataclasses
import json
import os
import shutil
import struct
import sys
import tempfile
import time
import unicodedata
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
_SANDBOX = tempfile.TemporaryDirectory()
BOX = Path(_SANDBOX.name)
CODE, ICLOUD, DRIVE, DATA = (BOX / name for name in ("code", "icloud", "drive", "data"))
shutil.copytree(ROOT / "sorter", CODE / "sorter")
for example, real in (
    ("settings.example.json", "settings.json"),
    ("convention.example.md", "convention.md"),
    ("rules.example.md", "rules.md"),
    ("topics.example.json", "topics.json"),
):
    shutil.copy2(ROOT / example, CODE / real)
INBOX, DRIVE_INBOX = ICLOUD / "00 À trier", DRIVE / "00 À trier"
SCREENS, STAMPS = ICLOUD / "80 Images/Captures d'écran", ICLOUD / "70 Loisirs/Timbres"
for folder in (INBOX, DRIVE_INBOX, SCREENS, STAMPS, ICLOUD / "30 Santé", DRIVE / "00 Pièces jointes", DATA):
    folder.mkdir(parents=True)
os.environ.update(FILE_SORTER_ICLOUD=str(ICLOUD), FILE_SORTER_DRIVE=str(DRIVE), FILE_SORTER_DATA=str(DATA))
os.environ["FILE_SORTER_CLEANUP"] = "off"
sys.path.insert(0, str(CODE))
sys.argv.append("--decide")  # the server's role, read when the modules load

from sorter import activity, config, files, kept, models, moves, runner, screens  # noqa: E402

sys.argv.remove("--decide")
activity.PATH = None
AN_HOUR_AGO = time.time() - 3600
STAMP = "2026-03-01 12.00.00"


def write(path: Path, content: bytes | str = "x") -> Path:
    """A file old enough to be sorted."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content if isinstance(content, bytes) else content.encode())
    os.utime(path, (AN_HOUR_AGO, AN_HOUR_AGO))
    return path


def png(width: int, height: int, mark: str = "") -> bytes:
    return screens.PNG_MARK + b"\0\0\0\rIHDR" + struct.pack(">II", width, height) + mark.encode()


def answer(folder: str, confidence: float, name: str | None = "Nouveau.pdf") -> dict:
    return {"destination": folder, "confiance": confidence, "nouveau_nom": name, "raison": "essai"}


class Sandbox(unittest.TestCase):
    """Empty inboxes, screenshots and state before each test. st_ctime is always now, so MIN_AGE is lifted."""

    def setUp(self) -> None:
        for folder in (INBOX, DRIVE_INBOX, SCREENS, STAMPS, DATA, DRIVE / "00 Pièces jointes"):
            shutil.rmtree(folder)
            folder.mkdir(parents=True)
        for module in (files, config):
            self.patch(module, "MIN_AGE", 0)
        self.patch(runner, "notify", lambda text: None)

    def patch(self, target, name: str, value) -> None:
        patcher = mock.patch.object(target, name, value)
        patcher.start()
        self.addCleanup(patcher.stop)

    def decide(self, answers: dict[str, dict]) -> list[str]:
        """One pass of the server; -> the names of the files the model was asked about."""
        asked: list[str] = []

        def choose(paths):
            asked.extend(os.path.basename(p) for p in paths)
            tree = config.folders()
            known = [p for p in paths if os.path.basename(p) in answers]
            return [models.outcome(p, answers[os.path.basename(p)], tree) + ({},) for p in known], None, 0

        with mock.patch.object(runner, "choose", choose):
            runner.decide()
        return asked

    def plan(self) -> list[dict]:
        return json.loads((DATA / "plan.json").read_text(encoding="utf-8"))["actions"]


class TestFiling(Sandbox):
    def test_the_question_ends_with_the_topics(self) -> None:
        question = models.prompt(["70 Loisirs/Timbres"], [])
        self.assertIn('"70 Loisirs/Timbres" : tout ce qui concerne la collection', question)
        self.assertGreater(question.index("Dossiers par sujet"), question.index("Convention de nommage"))

    def test_a_topic_accepts_a_doubt_that_other_folders_refuse(self) -> None:
        tree, source = config.folders(), str(write(INBOX / "scan.pdf"))
        self.assertEqual(models.outcome(source, answer("70 Loisirs/Timbres", 0.55), tree)[1], "70 Loisirs/Timbres")
        self.assertEqual(models.outcome(source, answer("70 Loisirs/Timbres/A", 0.55), tree)[1], "70 Loisirs/Timbres/A")
        self.assertIsNone(models.outcome(source, answer("70 Loisirs/Timbres", 0.45), tree)[1])
        self.assertIsNone(models.outcome(source, answer("30 Santé", 0.55), tree)[1])

    def test_the_tag_never_stays_in_a_name(self) -> None:
        source = str(write(INBOX / "2026-01-02 [Timbres] Échange - scan.pdf"))
        for name in ("2026-01-02 [Timbres] Échange - scan.pdf", None):
            filed = models.outcome(source, answer("70 Loisirs/Timbres", 0.9, name), config.folders())
            self.assertEqual(filed[2], "2026-01-02 Échange - scan.pdf")


class TestKeptFiles(Sandbox):
    def test_a_kept_file_is_asked_again_once_when_the_rules_change(self) -> None:
        write(INBOX / "doute.pdf")
        doubt = {"doute.pdf": answer("30 Santé", 0.4)}
        self.assertEqual(self.decide(doubt), ["doute.pdf"])
        self.assertEqual(self.decide(doubt), [])
        self.patch(kept, "RULES", "- Une règle de plus.")
        self.assertEqual(self.decide(doubt), ["doute.pdf"])
        self.assertEqual(self.decide(doubt), [])

    def test_new_files_go_first_then_the_latest_kept_ones(self) -> None:
        for i in range(12):
            write(INBOX / f"garde {i:02}.pdf", f"garde {i}")
        names = [f"garde {i:02}.pdf" for i in range(12)]
        (DATA / "kept.json").write_text(json.dumps([files.sig(str(INBOX / name)) for name in names]))
        new = [f"neuf {i:02}.pdf" for i in range(10)]
        for name in new:
            write(INBOX / name, name)
        room = config.MAX_FILES - len(new)
        self.assertEqual(sorted(self.decide({})), names[-room:] + new)
        self.assertEqual(sorted(self.decide({})), names[-2 * room : -room] + new)

    def test_a_failing_model_leaves_the_kept_files_to_ask(self) -> None:
        write(INBOX / "doute.pdf")
        (DATA / "kept.json").write_text(json.dumps([files.sig(str(INBOX / "doute.pdf"))]))
        with (
            mock.patch.object(runner, "choose", lambda paths: ([], RuntimeError("down"), 0)),
            self.assertRaises(RuntimeError),
        ):
            runner.decide()
        self.assertEqual(self.decide({}), ["doute.pdf"])

    def test_a_twin_filed_later_takes_the_kept_file_away(self) -> None:
        source = write(INBOX / "doute.pdf", "le même contenu")
        self.decide({"doute.pdf": answer("30 Santé", 0.4)})
        write(ICLOUD / "30 Santé/2026 Ordonnance.pdf", "le même contenu")
        self.addCleanup((ICLOUD / "30 Santé/2026 Ordonnance.pdf").unlink)
        with mock.patch.object(kept, "DUPLICATES_EVERY", 0):
            self.assertEqual(self.decide({}), [])
        self.assertEqual(
            [(a["type"], a["source"]["chemin"]) for a in self.plan()], [("doublon", f"00 À trier/{source.name}")]
        )


class TestDroppedFolders(Sandbox):
    def test_the_files_of_a_small_folder_of_documents_are_sorted(self) -> None:
        write(INBOX / "transfer-1/a.jpg", "a")
        write(INBOX / "transfer-1/b.jpg", "b")
        write(INBOX / "projet/code.py")
        write(INBOX / "projet/notes.txt")
        write(INBOX / "album/2026/c.jpg")
        for i in range(config.MAX_FOLDER + 1):
            write(INBOX / f"lot/{i}.jpg", str(i))
        self.assertEqual(self.decide({}), ["a.jpg", "b.jpg"])

    def test_the_mac_files_them_and_removes_the_emptied_folder(self) -> None:
        sources = [write(INBOX / f"transfer-1/{name}.jpg", name) for name in "ab"]
        write(INBOX / "transfer-1/.DS_Store")
        self.decide({s.name: answer("70 Loisirs/Timbres", 0.9, f"Timbre {s.name}") for s in sources})
        first, second = self.plan()
        self.assertEqual(runner.apply_action(first, [], []), "ok")
        self.assertTrue((INBOX / "transfer-1").is_dir())
        self.assertEqual(runner.apply_action(second, [], []), "ok")
        self.assertFalse((INBOX / "transfer-1").exists())
        self.assertEqual(sorted(p.name for p in STAMPS.iterdir()), ["Timbre a.jpg", "Timbre b.jpg"])

    def test_the_server_files_those_of_the_drive(self) -> None:
        write(DRIVE_INBOX / "transfer-1/a.docx")
        calls: list[tuple[str, ...]] = []

        def rclone(*args: str) -> str:
            calls.append(args)
            return ""

        self.patch(runner, "DRIVE_RCLONE", "remote:")
        self.patch(runner, "rclone", rclone)
        self.patch(runner, "drive_move", lambda source, folder, name: f"{folder}/{name}")
        self.decide({"a.docx": answer("70 Loisirs/Timbres", 0.9, "Timbre.docx")})
        self.assertEqual(calls, [("rmdir", "remote:00 À trier/transfer-1")])
        self.assertEqual(self.plan(), [])


class TestScreens(Sandbox):
    def look(self, texts: dict[str, str]) -> list[str]:
        """The names recognised, given the text on each screenshot; the others fail to be read."""
        found, seen = screens.look(lambda path: texts[os.path.basename(path)])
        seen.save()
        return [os.path.basename(screen.path) for screen in found]

    def test_a_strong_word_or_two_weak_ones(self) -> None:
        for name in "abc":
            write(SCREENS / f"Capture {STAMP} {name}.png", png(2560, 1440, name))
        names = [f"Capture {STAMP} {name}.png" for name in "abc"]
        texts = dict(zip(names, ("La PHILATÉLIE", "un catalogue de timbres", "catalogue de meubles"), strict=True))
        self.assertEqual(self.look(texts), names[:2])
        self.assertEqual(self.look({}), [])

    def test_a_screenshot_left_aside_says_its_lone_word_and_nothing_private(self) -> None:
        said: list[str] = []
        self.patch(screens, "log", said.append)
        for name in "ab":
            write(SCREENS / f"Capture {STAMP} {name}.png", png(2560, 1440, name))
        self.look({f"Capture {STAMP} a.png": "catalogue secret", f"Capture {STAMP} b.png": "secret"})
        self.assertIn(f"screens: Capture {STAMP} a.png left: catalogue, 2 words read", said)
        self.assertIn(f"screens: Capture {STAMP} b.png left: none of the topic's words, 1 words read", said)
        self.assertNotIn("secret", " ".join(said))

    def test_a_lone_word_is_enough_in_a_series(self) -> None:
        """Whichever came first, at the same pass or at a later one; an hour away, it is another matter."""
        topic = config.TOPICS.topics[0]
        wanted = dataclasses.replace(topic, screens=dataclasses.replace(topic.screens, series_minutes=10))
        self.patch(screens, "TOPICS", dataclasses.replace(config.TOPICS, topics=(wanted,)))
        names = [f"Capture 2026-03-01 {hour}.png" for hour in ("12.00.00", "12.05.00", "12.12.00", "14.00.00")]
        for name in names:
            write(SCREENS / name, png(2560, 1440, name))
        texts = dict.fromkeys(names, "catalogue")
        self.assertEqual(self.look(texts), [])
        late = "Capture 2026-03-01 12.08.00.png"
        write(SCREENS / late, png(2560, 1440))
        self.assertEqual(self.look({late: "philatélie"}), [late, *names[:3]])
        self.assertEqual(self.look({}), [])
        write(STAMPS / "Captures/Capture 2026-03-01 14.05.00.png")
        self.assertEqual(self.look({}), [names[3]])

    def test_only_the_size_and_the_age_the_topic_names(self) -> None:
        recent = time.strftime("%Y-%m-%d %H.%M.%S", time.localtime(time.time() - 3600))
        write(SCREENS / f"Capture {STAMP} (2).png", png(1920, 1080))
        write(SCREENS / f"Capture {recent}.png", png(2560, 1440))
        write(SCREENS / "Capture 2026-03-01 13.00.00.png", png(900, 700))
        write(SCREENS / "Capture 2025-12-31 23.00.00.png", png(2560, 1440))
        self.assertEqual(self.look({}), [])

    def test_a_selection_is_read_and_the_other_screens_of_a_shot_are_not(self) -> None:
        topic = config.TOPICS.topics[0]
        wanted = dataclasses.replace(topic, screens=dataclasses.replace(topic.screens, selections=True))
        self.patch(screens, "TOPICS", dataclasses.replace(config.TOPICS, topics=(wanted,)))
        shot, selection = "Capture 2026-03-01 12.00.00", "Capture 2026-03-01 13.00.00.png"
        for name, size in ((f"{shot}.png", (1512, 982)), (f"{shot} (2).png", (2560, 1440)), (selection, (900, 700))):
            write(SCREENS / name, png(*size))
        texts = {f"{shot} (2).png": "philatélie", selection: "philatélie"}
        self.assertEqual(self.look(texts), [f"{shot} (2).png", selection])

    def test_the_journal_says_once_why_nothing_is_read(self) -> None:
        write(SCREENS / f"Capture {STAMP} (2).png", png(1920, 1080))
        write(SCREENS / "Capture 2025-12-31 23.00.00.png", png(2560, 1440))
        write(SCREENS / f"Capture {time.strftime('%Y-%m-%d %H.%M.%S')}.png", png(2560, 1440))
        write(SCREENS / f"Capture {STAMP}.jpg")
        said: list[str] = []
        self.patch(screens, "log", said.append)
        for _ in range(3):
            self.look({})
        self.assertEqual(said, ["screens: 1 not PNG, 1 of 1920x1080, 1 too old, 1 too recent"])

    def test_the_folder_as_the_mac_spells_it(self) -> None:
        """Decomposed accents and a curly apostrophe: the same folder for a person, another one for Linux."""
        spelled = ICLOUD / unicodedata.normalize("NFD", "80 Images/Captures d\u2019écran")
        SCREENS.rmdir()
        write(spelled / f"Capture {STAMP}.png", png(2560, 1440))
        self.addCleanup(shutil.rmtree, spelled)
        self.addCleanup(SCREENS.mkdir)
        self.assertEqual(self.look({f"Capture {STAMP}.png": "philatélie"}), [f"Capture {STAMP}.png"])

    def test_a_missing_folder_is_said_and_the_sorting_goes_on(self) -> None:
        SCREENS.rmdir()
        self.addCleanup(SCREENS.mkdir)
        said: list[str] = []
        self.patch(runner, "log", said.append)
        self.decide({})
        self.assertTrue(any("no folder « 80 Images/Captures d'écran »" in line for line in said), said)

    def test_one_that_cannot_be_read_does_not_hold_the_others(self) -> None:
        for name in "ab":
            write(SCREENS / f"Capture {STAMP} {name}.png", png(2560, 1440, name))

        def read(path: str) -> str:
            if path.endswith("a.png"):
                raise RuntimeError("tesseract failed")
            return "philatélie"

        found, _ = screens.look(read)
        self.assertEqual([os.path.basename(screen.path) for screen in found], [f"Capture {STAMP} b.png"])

    def test_the_mac_moves_it_under_its_own_name(self) -> None:
        name = f"Capture {STAMP}.png"
        write(SCREENS / name, png(2560, 1440))
        with mock.patch.object(screens.look, "__defaults__", (lambda path: "philatélie",)):
            self.decide({})
            (action,) = self.plan()
            self.decide({})
        self.assertEqual(len(self.plan()), 1)
        self.assertEqual(runner.apply_action(action, [], []), "ok")
        self.assertTrue((STAMPS / "Captures" / name).is_file())

    def test_the_mac_refuses_any_other_source(self) -> None:
        source = write(ICLOUD / "30 Santé/image.png", png(2560, 1440))
        self.addCleanup(source.unlink)
        target = {"racine": "icloud", "chemin": "70 Loisirs/Timbres/Captures/image.png"}
        action = files.make_action("ranger", str(source), cible=target)
        with self.assertRaises(ValueError):
            runner.apply_action(action, [], [])


class TestMoves(Sandbox):
    """moves.json: what the owner corrects by hand."""

    def ask(self, *wanted: tuple[str, str]) -> None:
        path = CODE / "moves.json"
        path.write_text(json.dumps({"moves": [{"from": source, "to": target} for source, target in wanted]}))
        self.addCleanup(path.unlink, missing_ok=True)

    def test_the_mac_renames_once_whatever_the_spelling(self) -> None:
        source = write(STAMPS / unicodedata.normalize("NFD", "L\u2019été.pdf"))
        self.ask(("70 Loisirs/Timbres/L'été.pdf", "30 Santé/Neuf/1900-01-02 Série.pdf"))
        self.decide({})
        self.decide({})
        (action,) = self.plan()
        # Linux compares bytes where the Mac does not: the real spelling stands for what the Mac would open
        source.rename(ICLOUD / action["source"]["chemin"])
        self.addCleanup(shutil.rmtree, ICLOUD / "30 Santé/Neuf")
        self.assertEqual(runner.apply_action(action, [], []), "ok")
        self.assertTrue((ICLOUD / "30 Santé/Neuf/1900-01-02 Série.pdf").is_file())

    def test_never_over_another_file(self) -> None:
        write(STAMPS / "a.pdf", "un")
        write(STAMPS / "b.pdf", "deux")
        self.ask(("70 Loisirs/Timbres/a.pdf", "70 Loisirs/Timbres/b.pdf"))
        self.decide({})
        (action,) = self.plan()
        with self.assertRaises(ValueError):
            runner.apply_action(action, [], [])
        self.assertEqual((STAMPS / "b.pdf").read_text(), "deux")

    def test_only_between_theme_folders(self) -> None:
        write(STAMPS / "a.pdf")
        write(INBOX / "b.pdf")
        inside, inbox = "70 Loisirs/Timbres/a.pdf", "00 À trier/b.pdf"
        self.ask((inside, "00 À trier/a.pdf"), (inbox, "30 Santé/b.pdf"), (inside, "30 Santé/../a.pdf"))
        found, _ = moves.due()
        self.assertEqual(found, [])
        for source, target in ((inside, "00 À trier/a.pdf"), (inbox, "30 Santé/b.pdf")):
            path = str(ICLOUD / source)
            action = files.make_action("deplacer", path, cible={"racine": "icloud", "chemin": target})
            with self.assertRaises(ValueError):
                runner.apply_action(action, [], [])

    def test_a_missing_source_is_said_once(self) -> None:
        self.ask(("70 Loisirs/Timbres/absent.pdf", "30 Santé/absent.pdf"))
        said: list[str] = []
        self.patch(moves, "log", said.append)
        self.decide({})
        self.decide({})
        self.assertEqual(said, ["ERREUR  moves: 70 Loisirs/Timbres/absent.pdf not found"])


if __name__ == "__main__":
    unittest.main()
