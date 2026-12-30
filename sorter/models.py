"""LLM prompts, strict JSON schemas, local/Claude routing, shadow comparison, and validation."""

import hashlib
import http.client
import json
import os
import re
import shutil
import subprocess
import tempfile
import unicodedata
import urllib.error
import urllib.request
from collections.abc import Callable, Sequence
from typing import Any

from sorter import activity
from sorter.config import (
    AGY,
    AGY_AI,
    AGY_MODEL,
    ATTACH_INBOX,
    CAPTURES,
    CHROME_INBOXES,
    CLAUDE,
    CLAUDE_AI,
    CLOUD_AI,
    CODEX_AI,
    CONVENTION,
    DOWNLOADS,
    DRIVE_INBOX,
    ENGINE,
    GMAIL_INBOX,
    INBOX,
    LOCAL_AI,
    LOCAL_ANSWER,
    LOCAL_CONTEXT,
    LOCAL_FILES,
    LOCAL_MARGIN,
    LOCAL_MODEL,
    LOCAL_TIMEOUT,
    LOCAL_URL,
    MODEL,
    PREVIEWS,
    RULES,
    SETTINGS,
    SHADOW,
    THRESHOLD,
    TOPICS,
    folders,
    log,
    nfc,
)
from sorter.files import clean_name, extract, jpeg_preview, safe_dest, where

# JSON schema for Claude's filing answers (French keys are part of the prompt contract).
SCHEMA = {
    "type": "object",
    "properties": {
        "fichiers": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "fichier": {"type": "string"},
                    "destination": {"type": "string"},
                    "nouveau_nom": {"type": ["string", "null"]},
                    "confiance": {"type": "number"},
                    "raison": {"type": "string"},
                },
                "required": ["fichier", "destination", "nouveau_nom", "confiance", "raison"],
            },
        }
    },
    "required": ["fichiers"],
}

FILING_ITEM = {
    "destination": {"type": "string", "maxLength": 200},
    "nouveau_nom": {"type": ["string", "null"], "maxLength": 150},
    "confiance": {"type": "number"},
    "raison": {"type": "string", "maxLength": 300},
}


class Question:
    """Batch question definition shared between Claude and the local OpenAI-compatible model."""

    def __init__(
        self,
        prompt_fn: Callable[..., str],
        schema: dict[str, Any],
        item: dict[str, Any],
        dirs: Sequence[str],
        read_hint: str = "",
    ) -> None:
        self.prompt = prompt_fn
        self.schema = schema
        self.item = item
        self.dirs = dirs
        self.read_hint = read_hint


class Unread(str):
    """Sentinel text passed to the local model when a document's format cannot be read directly."""


def unread(path: str) -> Unread:
    ext = os.path.splitext(path)[1].lower() or "sans extension"
    return Unread(
        f"Contenu illisible (format {ext}) : décide d'après le nom du fichier, "
        "sa date et les autres fichiers du dossier."
    )


def text_block(path: str, txt: str) -> str:
    if isinstance(txt, Unread):
        return f"### {os.path.basename(path)}\n{txt}"
    return f"### {os.path.basename(path)}\nExtrait du texte :\n{txt}"


def prompt(tree: Sequence[str], blocks: Sequence[str], local: bool = False) -> str:
    confidence = (
        '- "confiance" : ta certitude sur la destination et le nom que tu proposes, de 0 (au hasard) à 1 (certain). '
        'Si tu n\'es pas sûr, mets moins de 0.7 : le fichier restera dans "00 À trier".'
        if local
        else (
            '- "confiance" entre 0 et 1. Si tu n\'es pas sûr, mets moins de 0.7 : le fichier restera dans "00 À trier".'
        )
    )
    return f"""Tu ranges les documents personnels de {SETTINGS["proprietaire"]} dans son iCloud Drive.

Dossiers existants (chemins relatifs, à réutiliser tels quels) :
{chr(10).join("- " + f for f in tree)}

Règles :
- "destination" = un dossier de la liste ci-dessus. Tu peux ajouter UN niveau de sous-dossier sous un dossier existant \
si c'est clairement utile (ex. "50 Travail/Auto-entrepreneur/Factures 2026/T4" pour une facture d'octobre 2026 ; \
trimestres T1=jan-mars, T2=avr-juin, T3=juil-sept, T4=oct-déc).
{RULES}
- "nouveau_nom" : TOUJOURS fourni, conforme à la convention ci-dessous \
(null uniquement si le nom actuel la respecte déjà exactement).

{CONVENTION}
{TOPICS.prompt()}{confidence}
- "raison" : une phrase courte.
- Le champ "fichier" doit reprendre EXACTEMENT le nom donné après "###". Réponds pour CHAQUE fichier.

Fichiers à classer :

{chr(10).join(blocks)}
"""


def filing(tree: Sequence[str]) -> Question:
    """Build the inbox filing Question."""
    return Question(
        lambda blocks, local=False: prompt(tree, blocks, local),
        SCHEMA,
        FILING_ITEM,
        (INBOX, DRIVE_INBOX, DOWNLOADS, GMAIL_INBOX, ATTACH_INBOX, PREVIEWS) + CHROME_INBOXES,
    )


def claude_error(res: subprocess.CompletedProcess[str]) -> str:
    """Extract a readable error summary from a failed `claude -p` invocation."""
    try:
        data = json.loads(res.stdout)
        text = " : ".join(str(data[k]) for k in ("api_error", "result") if data.get(k))
        if text:
            return text
    except ValueError, TypeError, AttributeError:
        pass
    return (res.stderr[-500:] or res.stdout[-500:]).strip()


def usage_limit(text: str) -> str | None:
    """Format Claude or Antigravity usage-limit errors into a short French status message."""
    if re.search(r"resource_exhausted|quota exceeded|rate limit", text, re.I) and "antigravity" in text.lower():
        return "limite d'usage d'Antigravity atteinte"
    if "usage_limit_reached" not in text:
        return None
    found = re.search(r"resets (\d{1,2})(?::(\d\d))?\s*([ap]m)", text)
    hour = found and int(found.group(1)) % 12 + (12 if found.group(3) == "pm" else 0)
    suffix = f", reprise vers {hour:02d}:{found.group(2) or '00'}" if found else ""
    return "limite d'usage de Claude atteinte" + suffix


def _build_cloud_blocks(items: Sequence[tuple[str, str | None]], question: Question) -> list[str]:
    """Prepare text/image prompt blocks and readable staging paths for a cloud CLI."""
    blocks = []
    for path, txt in items:
        name = os.path.basename(path)
        if txt:
            blocks.append(text_block(path, txt))
        elif os.path.splitext(path)[1].lower() in (".heic", ".heif", ".tiff"):
            jpg = os.path.join(
                PREVIEWS, hashlib.sha1(path.encode()).hexdigest()[:8] + "-" + re.sub(r"\W", "_", name) + ".jpg"
            )
            jpeg_preview(path, jpg)
            blocks.append(f"### {name}\nImage : lis l'aperçu JPEG avec l'outil Read à ce chemin exact : {jpg}")
        else:
            readable = (
                path
                if os.path.dirname(path) in question.dirs
                else os.path.join(PREVIEWS, hashlib.sha1(path.encode()).hexdigest()[:8] + "-" + name)
            )
            if readable != path:
                shutil.copy(path, readable)
            blocks.append(
                f"### {name}\nPas de texte extractible : lis-le avec l'outil Read à ce chemin exact : "
                f"{readable}{question.read_hint}"
            )
    return blocks


def ask_antigravity(items: Sequence[tuple[str, str | None]], question: Question) -> list[dict[str, Any]]:
    """Ask Antigravity CLI (`agy -p`, plan/read-only mode) to classify or review a batch of files."""
    blocks = _build_cloud_blocks(items, question)
    dirs = [arg for d in question.dirs if os.path.isdir(d) for arg in ("--add-dir", d)]
    cmd = [
        AGY,
        "-p",
        question.prompt(blocks),
        "--model",
        AGY_MODEL,
        "--mode",
        "plan",
        "--output-format",
        "json",
        "--json-schema",
        json.dumps(question.schema),
        "--disable-slash-commands",
        "--dangerously-skip-permissions",
        *dirs,
    ]
    env = dict(os.environ, PATH=f"{os.path.dirname(AGY)}:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin")
    res = subprocess.run(
        cmd, capture_output=True, text=True, timeout=900, cwd=tempfile.gettempdir(), env=env, stdin=subprocess.DEVNULL
    )
    if res.returncode != 0:
        raise RuntimeError(f"antigravity failed ({res.returncode}): {claude_error(res)}")
    data = json.loads(res.stdout)
    parsed = data.get("structured_output") or data.get("response") or data.get("result")
    if isinstance(parsed, str):
        found = re.search(r"\{.*\}", parsed, re.S)
        if not found:
            raise ValueError("no JSON object in antigravity response")
        parsed = json.loads(found.group(0))
    return [
        {key: value for key, value in item.items() if key != "_fallback_engine"}
        for item in parsed["fichiers"]
        if isinstance(item, dict)
    ]


def ask_claude(items: Sequence[tuple[str, str | None]], question: Question) -> list[dict[str, Any]]:
    """Ask Claude CLI (Read tool only) to classify or review a batch of files."""
    blocks = _build_cloud_blocks(items, question)
    dirs = [arg for d in question.dirs if os.path.isdir(d) for arg in ("--add-dir", d)]
    cmd = [
        CLAUDE,
        "-p",
        question.prompt(blocks),
        "--model",
        MODEL,
        "--output-format",
        "json",
        "--json-schema",
        json.dumps(question.schema),
        "--tools",
        "Read",
        "--allowedTools",
        "Read",
        *dirs,
        "--strict-mcp-config",
        "--setting-sources",
        "project",
        "--no-session-persistence",
    ]
    env = dict(os.environ, PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin")
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=900, cwd=tempfile.gettempdir(), env=env)
    if res.returncode != 0:
        raise RuntimeError(f"claude failed ({res.returncode}): {claude_error(res)}")
    data = json.loads(res.stdout)
    parsed = data.get("structured_output") or data.get("result")
    if isinstance(parsed, str):
        found = re.search(r"\{.*\}", parsed, re.S)
        if not found:
            raise ValueError("no JSON object in claude response")
        parsed = json.loads(found.group(0))
    return [
        {key: value for key, value in item.items() if key != "_fallback_engine"}
        for item in parsed["fichiers"]
        if isinstance(item, dict)
    ]


def _strict_schema(schema: Any) -> Any:
    """Copy a JSON schema and require closed object properties for structured output."""
    if isinstance(schema, list):
        return [_strict_schema(item) for item in schema]
    if not isinstance(schema, dict):
        return schema
    result = {key: _strict_schema(value) for key, value in schema.items()}
    if result.get("type") == "object":
        result["additionalProperties"] = False
    return result


def ask_codex(items: Sequence[tuple[str, str | None]], question: Question) -> list[dict[str, Any]]:
    """Classify files with Codex read-only (selected, or standing in for an agent that cannot work)."""
    blocks = _build_cloud_blocks(items, question)
    codex = os.environ.get("FILE_SORTER_CODEX") or os.path.expanduser("~/.local/bin/codex")
    with tempfile.TemporaryDirectory(prefix="file-sorter-codex-") as folder:
        schema_path = os.path.join(folder, "schema.json")
        answer_path = os.path.join(folder, "answer.json")
        with open(schema_path, "w", encoding="utf-8") as handle:
            json.dump(_strict_schema(question.schema), handle)
        command = [
            codex,
            "exec",
            "--sandbox",
            "read-only",
            "--skip-git-repo-check",
            "--output-schema",
            schema_path,
            "--output-last-message",
            answer_path,
        ]
        for directory in question.dirs:
            if os.path.isdir(directory):
                command.extend(["--add-dir", directory])
        command.append(question.prompt(blocks))
        result = subprocess.run(
            command, capture_output=True, text=True, timeout=900, cwd=folder, stdin=subprocess.DEVNULL
        )
        if result.returncode:
            error = result.stderr[-1600:]
            if re.search(r"quota (?:exceeded|reached)|usage[ _]limit|hit your .*limit|rate limit", error, re.I):
                raise RuntimeError("codex: usage limit reached")
            raise RuntimeError(f"codex failed ({result.returncode})")
        with open(answer_path, encoding="utf-8") as handle:
            decisions: list[dict[str, Any]] = json.load(handle)["fichiers"]
            return decisions


CLOUD_AGENTS = ("claude", "antigravity", "codex")
# What says an agent cannot work for now (and another one might): usage limit, or a sign-in to redo.
_AGENT_UNABLE_RE = re.compile(
    r"quota exceeded|quota reached|usage.limit|limit reached|resource_exhausted|rate limit|"
    r"failed to authenticate|not logged in|please run /login|login required|sign in again|"
    r"authentication.(?:error|failed)|401 unauthorized|token (?:has )?expired|session expired",
    re.I,
)
STAND_IN_ERRORS = (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError)


def agent_unable(error: BaseException) -> bool:
    """True when the agent's failure says it cannot work for now: usage limit, signed out, not installed."""
    return isinstance(error, FileNotFoundError) or bool(_AGENT_UNABLE_RE.search(str(error)))


def stand_ins(engine: str) -> tuple[str, ...]:
    """The agents that stand in for `engine`, in order: Codex first; for Codex, the routines' agent (AI_PROVIDER)."""
    compatible = "claude" if os.environ.get("AI_PROVIDER") == "claude" else "antigravity"
    first = compatible if engine == "codex" else "codex"
    return (first, *(agent for agent in CLOUD_AGENTS if agent not in (engine, first)))


def ask_cloud(items: Sequence[tuple[str, str | None]], question: Question) -> list[dict[str, Any]]:
    """Classify with the configured agent; when it cannot work, the stand-ins take the same batch over.

    From 02/12/2026 Claude's expired sign-in failed every pass for eleven days while the others were signed in: a
    signed-out or missing agent hands over like one at its usage limit. Any other failure of the configured agent is
    raised (another agent would hide it); a stand-in hands over on any failure, the configured agent's error is raised
    when none answers.
    """
    providers = {"antigravity": ask_antigravity, "claude": ask_claude, "codex": ask_codex}
    try:
        return providers[ENGINE](items, question)
    except (OSError, RuntimeError) as error:
        if not agent_unable(error):
            raise
        log(f"{ENGINE} cannot work ({str(error)[:150]}): its stand-ins take the batch over")
        primary = error
    for fallback in stand_ins(ENGINE):
        try:
            return [{**decision, "_fallback_engine": fallback} for decision in providers[fallback](items, question)]
        except STAND_IN_ERRORS as fallback_error:
            log(f"stand-in {fallback} failed too: {str(fallback_error)[:200]}")
            last = fallback_error
    raise primary from last


def cloud_attribution(decision: dict[str, Any]) -> dict[str, str]:
    """Record the provider that returned this decision."""
    providers = {"antigravity": AGY_AI, "claude": CLAUDE_AI, "codex": CODEX_AI}
    return providers.get(str(decision.get("_fallback_engine") or ""), CLOUD_AI)


def local_call(path: str, body: dict[str, Any], timeout: float = LOCAL_TIMEOUT) -> Any:
    req = urllib.request.Request(
        LOCAL_URL.rstrip("/") + path,
        json.dumps(body).encode(),
        {"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.load(resp)


def local_schema(names: list[str], item: dict[str, Any] = FILING_ITEM) -> dict[str, Any]:
    """Strict JSON schema for the local model: exact item count and filename enum."""
    item_props = {"fichier": {"type": "string", "enum": names}, **item}
    return {
        "type": "object",
        "properties": {
            "fichiers": {
                "type": "array",
                "minItems": len(names),
                "maxItems": len(names),
                "items": {
                    "type": "object",
                    "properties": item_props,
                    "required": list(item_props),
                },
            }
        },
        "required": ["fichiers"],
    }


def simple(name: Any) -> str:
    """Loose filename normalization for matching model outputs (case, accents, punctuation)."""
    return re.sub(r"[^0-9a-z]", "", unicodedata.normalize("NFKD", str(name)).lower())


def named(name: Any, files: Sequence[str]) -> str | None:
    """Resolve a filename returned by a model back to its source path, or None if ambiguous."""
    exact = [p for p in files if nfc(os.path.basename(p)) == nfc(str(name))]
    loose = [p for p in files if simple(os.path.basename(p)) == simple(name)]
    return exact[0] if exact else loose[0] if len(loose) == 1 else None


def match(decisions: Any, files: Sequence[str]) -> dict[str, dict[str, Any]]:
    """Map model decision dicts to existing source paths."""
    found = {}
    for item in decisions if isinstance(decisions, list) else []:
        src = named(item.get("fichier", ""), files) if isinstance(item, dict) else None
        if src and src not in found and os.path.exists(src):
            found[src] = item
    return found


def _tokenize_local_items(
    items: list[tuple[str, str]],
    question: Question,
    tag: str,
) -> tuple[int, dict[str, int], None] | tuple[None, None, str]:
    """Measure fixed prompt tokens and per-item token counts via the local /tokenize endpoint."""
    try:
        fixed = len(local_call("/tokenize", {"content": question.prompt([], True)}, 60)["tokens"])
        sizes = {p: len(local_call("/tokenize", {"content": text_block(p, t) + "\n"}, 60)["tokens"]) for p, t in items}
    except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError, KeyError, TypeError) as exc:
        log(f"{tag}local model unreachable: {type(exc).__name__} {str(exc)[:150]}")
        return None, None, type(exc).__name__
    return fixed, sizes, None


def _batch_local_items(
    items: list[tuple[str, str]],
    fixed: int,
    sizes: dict[str, int],
) -> tuple[list[list[str]], dict[str, str]]:
    """Pack items into token-budgeted batches, returning (queue, oversized_missing)."""

    def room(count: int) -> int:
        return LOCAL_CONTEXT - LOCAL_MARGIN - LOCAL_ANSWER * count - 100

    queue: list[list[str]] = []
    missing: dict[str, str] = {}
    current: list[str] = []
    for path, _ in items:
        if fixed + sizes[path] > room(1):
            missing[path] = f"trop long pour un créneau, {fixed + sizes[path]} tokens"
            continue
        next_tokens = fixed + sum(sizes[x] for x in current) + sizes[path]
        if current and (len(current) == LOCAL_FILES or next_tokens > room(len(current) + 1)):
            queue.append(current)
            current = []
        current.append(path)
    if current:
        queue.append(current)
    return queue, missing


def _query_local_batch(
    current: list[str],
    texts: dict[str, str],
    question: Question,
) -> tuple[dict[str, dict[str, Any]], int | None]:
    """Send one batch to /v1/chat/completions and parse its structured JSON response."""
    names = [os.path.basename(p) for p in current]
    body = {
        "model": "local",
        "temperature": 0,
        "max_tokens": LOCAL_ANSWER * len(current) + 100,
        "chat_template_kwargs": {"enable_thinking": False},
        "messages": [{"role": "user", "content": question.prompt([text_block(p, texts[p]) for p in current], True)}],
        "response_format": {
            "type": "json_schema",
            "json_schema": {"name": "fichiers", "schema": local_schema(names, question.item), "strict": True},
        },
    }
    resp = local_call("/v1/chat/completions", body)
    choice = resp["choices"][0]
    if choice.get("finish_reason") == "length":
        raise ValueError("answer cut at max_tokens")
    found = match(json.loads(choice["message"]["content"])["fichiers"], current)
    prompt_tokens = (resp.get("usage") or {}).get("prompt_tokens")
    return found, prompt_tokens


def ask_local(
    items: list[tuple[str, str]], question: Question, tag: str | None = None
) -> tuple[dict[str, dict[str, Any]], dict[str, str], list[list[str]]]:
    """Query the local LLM in token-budgeted batches, returning (answers, missing, groups)."""
    if LOCAL_URL in ("", "off"):
        return {}, {p: "FILE_SORTER_LOCAL_URL=off" for p, _ in items}, []
    tag = ("shadow: " if SHADOW else "") if tag is None else tag
    fixed, sizes, err_name = _tokenize_local_items(items, question, tag)
    if err_name is not None or fixed is None or sizes is None:
        return {}, {p: f"injoignable, {err_name}" for p, _ in items}, []
    texts, answers, groups = dict(items), {}, []
    queue, missing = _batch_local_items(items, fixed, sizes)

    while queue:
        current = queue.pop(0)
        try:
            found, prompt_tokens = _query_local_batch(current, texts, question)
        except urllib.error.HTTPError as exc:
            if exc.code == 400 and len(current) > 1:
                queue[:0] = [current[: len(current) // 2], current[len(current) // 2 :]]
                continue
            if exc.code == 400:
                missing.update({p: "refusé par le modèle local, sans doute trop long" for p in current})
                continue
            remaining = current + [x for grp in queue for x in grp]
            missing.update({p: f"injoignable, HTTP {exc.code}" for p in remaining})
            log(f"{tag}local model unavailable: HTTP {exc.code}, {len(remaining)} file(s) without its answer")
            break
        except (OSError, http.client.HTTPException) as exc:
            remaining = current + [x for grp in queue for x in grp]
            missing.update({p: f"injoignable, {type(exc).__name__}" for p in remaining})
            log(
                f"{tag}local model unavailable: {type(exc).__name__} {str(exc)[:150]}, "
                f"{len(remaining)} file(s) without its answer"
            )
            break
        except (ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
            missing.update({p: f"réponse illisible, {type(exc).__name__}" for p in current})
            log(
                f"{tag}local model's answer unreadable for {len(current)} file(s): "
                f"{type(exc).__name__} {str(exc)[:150]}"
            )
            continue
        answers.update(found)
        groups.append(current)
        missing.update({p: "absent de sa réponse" for p in current if p not in found})
        log(
            f"{tag}local model {LOCAL_MODEL}: {len(found)} of {len(current)} file(s) answered, "
            f"{prompt_tokens} prompt tokens"
        )
    return answers, missing, groups


def outcome(
    src: str, answer: dict[str, Any], tree: Sequence[str]
) -> tuple[str, str | None, str, float, dict[str, Any]]:
    """Validate a model filing answer: (src, dest_or_None, new_name, confidence, answer)."""
    name = os.path.basename(src)
    dest = safe_dest(str(answer.get("destination") or ""), tree)
    raw_conf = answer.get("confiance")
    conf = (
        float(raw_conf)
        if isinstance(raw_conf, (int, float)) and not isinstance(raw_conf, bool) and 0 <= raw_conf <= 1
        else 0.0
    )
    if not dest or conf < TOPICS.threshold(dest, THRESHOLD):
        return src, None, name, conf, answer
    new = name
    keeps_name = dest.startswith("80 Images/Photos") or dest.startswith(CAPTURES)
    if answer.get("nouveau_nom") and not keeps_name:
        new = clean_name(str(answer["nouveau_nom"]), name)
    if new == name and not keeps_name and os.path.dirname(src) == ATTACH_INBOX:
        return src, None, name, conf, {**answer, "_copy": True}
    return src, dest, TOPICS.untagged(new), conf, answer


def described(res: tuple[str, str | None, str, float, dict[str, Any]]) -> str:
    _, dest, new, conf, answer = res
    return f"{dest}/{new} ({conf:.2f})" if dest else f"stays ({conf:.2f}, proposed « {answer.get('destination')} »)"


def compare(
    texts: Sequence[tuple[str, str]],
    claude: dict[str, dict[str, Any]],
    local: dict[str, dict[str, Any]],
    missing: dict[str, str],
    tree: Sequence[str],
) -> None:
    """Log shadow-mode disagreements between Claude and the local model."""
    same = differ = none = 0
    for path, _ in texts:
        if path not in claude:
            continue
        name, ref = os.path.basename(path), outcome(path, claude[path], tree)
        if path not in local:
            none += 1
            log(f"shadow: {name}  {MODEL}={described(ref)}  local=no answer ({missing.get(path, '?')})")
            continue
        loc = outcome(path, local[path], tree)
        if (ref[1], nfc(ref[2])) == (loc[1], nfc(loc[2])):
            same += 1
        else:
            differ += 1
            log(f"shadow: {name}  {MODEL}={described(ref)}  local={described(loc)}")
    if same + differ + none:
        log(
            f"shadow: {same + differ + none} file(s) with text compared: "
            f"{same} the same, {differ} different, {none} without a local answer"
        )


def ask(
    items: Sequence[tuple[str, str | None]],
    question: Question,
    shadow: bool,
    tag: str | None = None,
) -> tuple[
    list[tuple[str, str]],
    list[tuple[str, str | None]],
    dict[str, dict[str, Any]],
    dict[str, str],
    dict[str, dict[str, Any]],
    Exception | None,
    list[list[str]],
]:
    """Route text items to the local model and visual items (or all in shadow mode) to the cloud engine."""
    texts = [(p, t) for p, t in items if t]
    to_claude: list[tuple[str, str | None]] = list(items) if shadow else [(p, t) for p, t in items if not t]
    local, missing, groups = ask_local(texts, question, tag) if texts else ({}, {}, [])
    claude: dict[str, dict[str, Any]] = {}
    failure: Exception | None = None
    if to_claude:
        try:
            claude = match(ask_cloud(to_claude, question), [p for p, _ in to_claude])
            groups.append([p for p, _ in to_claude])
        except (
            OSError,
            subprocess.SubprocessError,
            RuntimeError,
            ValueError,
            KeyError,
            TypeError,
            AttributeError,
        ) as exc:
            failure = exc
    return texts, to_claude, local, missing, claude, failure, groups


def choose(files: Sequence[str]) -> tuple[list[tuple[Any, ...]], Exception | None, int]:
    """Classify inbox files and validate decisions, logging any unanswered files."""
    tree = folders()
    texts, to_claude, local, missing, claude, failure, _ = ask([(p, extract(p)) for p in files], filing(tree), SHADOW)
    unanswered: dict[str, tuple[dict[str, str], str | None]] = {}
    if SHADOW:
        if not failure:
            compare(texts, claude, local, missing, tree)
        decided = {p: (d, cloud_attribution(d)) for p, d in claude.items()}
    else:
        decided = {
            **{p: (d, LOCAL_AI) for p, d in local.items()},
            **{p: (d, cloud_attribution(d)) for p, d in claude.items()},
        }
        unanswered = {p: (LOCAL_AI, why) for p, why in missing.items()}
    if not failure:
        unanswered.update({p: (CLOUD_AI, None) for p, _ in to_claude if p not in claude})
    for path, (ai, why) in unanswered.items():
        log(
            f"SANS RÉPONSE {os.path.basename(path)}  ({f'local model: {why}; ' if why else ''}retried on the next pass)"
        )
        activity.log(
            "sans réponse",
            os.path.basename(path),
            src=where(os.path.dirname(path)),
            **ai,
            detail=(f"pas de réponse du modèle local ({why})" if why else "le modèle n'a rien répondu pour ce fichier")
            + " : nouvel essai au prochain passage",
        )
    choices = [outcome(p, decided[p][0], tree) + (decided[p][1],) for p in files if p in decided]
    return choices, failure, sum(ai is LOCAL_AI for ai, _ in unanswered.values())
