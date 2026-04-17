#!/usr/bin/env python3
"""Unified NotebookLM pipeline: resolve/create notebook -> sync sources -> chat.

Run from the project root:

    python3 nlm_tool.py                    # pipeline (resolve -> sync -> chat)
    python3 nlm_tool.py --id <nb-id>       # pipeline against a specific notebook
    python3 nlm_tool.py --create "Title"   # pipeline, creating a fresh notebook
    python3 nlm_tool.py --yes              # pipeline, skip sync confirmation
    python3 nlm_tool.py --dry-run          # pipeline stops after printing sync plan

    python3 nlm_tool.py sync [flags]       # sync stage only (same flags as pipeline)
    python3 nlm_tool.py chat [--id <id>]   # chat stage only

Inputs (relative to CWD):
    docs/*.pdf|.txt|.md|.html|.htm|.doc|.docx   uploaded as files
    docs/url_list.txt                           one URL per line (# and blanks ignored)

State files (CWD):
    .notebook_id       cached notebook id
    .synced            one "kind:identifier" line per successful upload
    chats/nlm_chat_N.md  chat history per session
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse


NLM = "nlm"
ALLOWED_EXT = {".pdf", ".txt", ".md", ".html", ".htm", ".doc", ".docx"}
YOUTUBE_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be", "music.youtube.com"}
URL_LIST_NAME = "url_list.txt"
SOURCE_CAP = 50
LIST_TIMEOUT = 30
CREATE_TIMEOUT = 30
UPLOAD_TIMEOUT = 900
QUERY_TIMEOUT = 180


# ---------- shared helpers ----------

def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def run_nlm(args: list[str], *, timeout: int) -> subprocess.CompletedProcess:
    return subprocess.run([NLM, *args], capture_output=True, text=True, timeout=timeout)


def die(msg: str, code: int = 1) -> None:
    print(f"[nlm_tool] error: {msg}", file=sys.stderr)
    sys.exit(code)


def list_notebooks() -> list[dict]:
    r = run_nlm(["notebook", "list", "--json"], timeout=LIST_TIMEOUT)
    if r.returncode != 0:
        die(f"`nlm notebook list` failed: {r.stderr.strip()}")
    try:
        return json.loads(r.stdout)
    except json.JSONDecodeError as e:
        die(f"could not parse notebook list JSON: {e}")
    return []


def list_sources(notebook_id: str) -> list[dict]:
    r = run_nlm(["source", "list", notebook_id, "--json"], timeout=LIST_TIMEOUT)
    if r.returncode != 0:
        die(f"`nlm source list {notebook_id}` failed: {r.stderr.strip()}")
    try:
        data = json.loads(r.stdout) if r.stdout.strip() else []
    except json.JSONDecodeError as e:
        die(f"could not parse source list JSON: {e}")
        data = []
    return data if isinstance(data, list) else []


# ---------- notebook resolution ----------

def create_notebook(title: str) -> str:
    r = run_nlm(["notebook", "create", title], timeout=CREATE_TIMEOUT)
    if r.returncode != 0:
        die(f"`nlm notebook create` failed: {r.stderr.strip()}")
    for nb in list_notebooks():
        if nb.get("title") == title:
            return nb["id"]
    die(f"created notebook '{title}' but could not resolve its id in the list")
    return ""


def interactive_pick_or_create() -> str:
    notebooks = list_notebooks()
    print("Available notebooks:\n")
    for i, nb in enumerate(notebooks, 1):
        title = nb.get("title", "<untitled>")
        count = nb.get("source_count", "?")
        updated = (nb.get("updated_at") or "")[:10]
        print(f"  [{i}] {title}  ({count} sources, updated {updated})")
    create_idx = len(notebooks) + 1
    print(f"  [{create_idx}] <create new notebook>\n")
    while True:
        try:
            raw = input(f"Pick [1-{create_idx}] (or Ctrl-D to quit): ").strip()
        except EOFError:
            print()
            sys.exit(0)
        if not raw:
            continue
        try:
            idx = int(raw)
        except ValueError:
            print(f"  please enter a number between 1 and {create_idx}")
            continue
        if 1 <= idx <= len(notebooks):
            return notebooks[idx - 1]["id"]
        if idx == create_idx:
            default = f"nlmpipe {now_iso()}"
            try:
                title = input(f"  title [{default}]: ").strip() or default
            except EOFError:
                print()
                sys.exit(0)
            return create_notebook(title)
        print(f"  out of range; pick 1-{create_idx}")


def resolve_notebook(cwd: Path, id_flag: str | None, create_title: str | None) -> tuple[str, str]:
    """Return (notebook_id, notebook_title). Caches id in .notebook_id."""
    cache = cwd / ".notebook_id"
    if create_title:
        nb_id = create_notebook(create_title)
    elif id_flag:
        nb_id = id_flag
    elif cache.exists() and cache.read_text().strip():
        nb_id = cache.read_text().strip()
        print(f"[nlm_tool] reusing cached notebook id {nb_id}")
    else:
        nb_id = interactive_pick_or_create()
    cache.write_text(nb_id + "\n")

    nb_title = next(
        (nb.get("title", "<untitled>") for nb in list_notebooks() if nb.get("id") == nb_id),
        "<unknown>",
    )
    return nb_id, nb_title


# ---------- sync stage ----------

def collect_files(docs_dir: Path) -> tuple[list[Path], list[Path]]:
    if not docs_dir.exists():
        return [], []
    uploadable: list[Path] = []
    skipped: list[Path] = []
    for entry in sorted(docs_dir.iterdir(), key=lambda p: p.name.lower()):
        if entry.name.startswith("."):
            continue
        if entry.name == URL_LIST_NAME:
            continue
        if entry.is_dir():
            skipped.append(entry)
            continue
        if not entry.is_file():
            skipped.append(entry)
            continue
        if entry.suffix.lower() in ALLOWED_EXT:
            uploadable.append(entry)
        else:
            skipped.append(entry)
    return uploadable, skipped


def parse_url_list(docs_dir: Path) -> list[tuple[str, str]]:
    path = docs_dir / URL_LIST_NAME
    if not path.exists():
        return []
    result: list[tuple[str, str]] = []
    errors: list[str] = []
    for lineno, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parsed = urlparse(line)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            errors.append(f"  line {lineno}: {line!r}")
            continue
        host = parsed.netloc.lower()
        kind = "youtube" if host in YOUTUBE_HOSTS else "url"
        result.append((kind, line))
    if errors:
        print(f"[nlm_tool] invalid URLs in {path}:", file=sys.stderr)
        for e in errors:
            print(e, file=sys.stderr)
        die("fix url_list.txt and re-run", code=2)
    return result


def load_tracker(path: Path) -> set[str]:
    if not path.exists():
        return set()
    return {
        line.strip()
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    }


def append_tracker(path: Path, entry: str) -> None:
    with path.open("a", encoding="utf-8") as f:
        f.write(entry + "\n")


def server_has_file(sources: list[dict], filename: str) -> bool:
    for s in sources:
        if s.get("type") == "youtube":
            continue
        if s.get("title") == filename:
            return True
    return False


def server_has_url(sources: list[dict], url: str) -> bool:
    for s in sources:
        if s.get("url") == url:
            return True
    return False


def plan_uploads(
    files: list[Path],
    urls: list[tuple[str, str]],
    tracker: set[str],
    sources: list[dict],
) -> tuple[list[Path], list[tuple[str, str]], int]:
    new_files: list[Path] = []
    new_urls: list[tuple[str, str]] = []
    already = 0

    for f in files:
        key = f"file:{f.as_posix()}"
        if key in tracker or server_has_file(sources, f.name):
            already += 1
            continue
        new_files.append(f)

    for kind, url in urls:
        key = f"{kind}:{url}"
        in_tracker = key in tracker
        in_server = False if kind == "youtube" else server_has_url(sources, url)
        if in_tracker or in_server:
            already += 1
            continue
        new_urls.append((kind, url))

    return new_files, new_urls, already


def confirm(prompt: str) -> bool:
    try:
        return input(prompt).strip().lower() in {"y", "yes"}
    except EOFError:
        print()
        return False


def upload_file(notebook_id: str, file_path: Path) -> tuple[bool, str]:
    r = run_nlm(
        ["source", "add", notebook_id, "--file", str(file_path), "--wait"],
        timeout=UPLOAD_TIMEOUT,
    )
    return r.returncode == 0, r.stderr.strip() or r.stdout.strip()


def upload_url(notebook_id: str, kind: str, url: str) -> tuple[bool, str]:
    flag = "--youtube" if kind == "youtube" else "--url"
    r = run_nlm(
        ["source", "add", notebook_id, flag, url, "--wait"],
        timeout=UPLOAD_TIMEOUT,
    )
    return r.returncode == 0, r.stderr.strip() or r.stdout.strip()


def run_sync(
    cwd: Path,
    notebook_id: str,
    nb_title: str,
    *,
    dry_run: bool,
    assume_yes: bool,
) -> tuple[int, int]:
    """Return (added, failed). Does not sys.exit on upload failures."""
    docs_dir = cwd / "docs"
    tracker_path = cwd / ".synced"

    if not docs_dir.exists():
        die(f"no docs/ directory in {cwd}; run from the project root")

    files, skipped = collect_files(docs_dir)
    urls = parse_url_list(docs_dir)

    for s in skipped:
        print(f"[nlm_tool] skipping unsupported entry: {s.relative_to(cwd)}", file=sys.stderr)

    tracker = load_tracker(tracker_path)
    sources = list_sources(notebook_id)

    new_files, new_urls, already = plan_uploads(files, urls, tracker, sources)
    youtube_count = sum(1 for kind, _ in new_urls if kind == "youtube")
    total_after = len(sources) + len(new_files) + len(new_urls)

    print(f"\n[nlm_tool] notebook:         {nb_title}  ({notebook_id})")
    print(f"[nlm_tool] existing sources: {len(sources)}")
    print(f"[nlm_tool] candidate files:  {len(files)}  (new: {len(new_files)})")
    print(f"[nlm_tool] candidate urls:   {len(urls)}   (new: {len(new_urls)}, youtube: {youtube_count})")
    print(f"[nlm_tool] already present:  {already}")
    print(f"[nlm_tool] total after sync: {total_after} / {SOURCE_CAP}")

    if not new_files and not new_urls:
        print("\n[nlm_tool] nothing to sync.")
        return 0, 0

    if total_after > SOURCE_CAP:
        over = total_after - SOURCE_CAP
        die(
            f"would exceed {SOURCE_CAP}-source cap by {over}. "
            "Remove items from docs/ / url_list.txt, or delete sources on the notebook, and retry.",
            code=2,
        )

    print("\nPlan:")
    for f in new_files:
        print(f"  + file     {f.relative_to(cwd)}")
    for kind, url in new_urls:
        print(f"  + {kind:<8} {url}")

    if dry_run:
        print("\n[nlm_tool] --dry-run: no uploads performed.")
        return 0, 0

    if not assume_yes and not confirm("\nProceed? [y/N] "):
        print("[nlm_tool] aborted by user.")
        return 0, 0

    print()
    added = 0
    failed = 0
    for f in new_files:
        print(f"[nlm_tool] uploading {f.name} ... ", end="", flush=True)
        ok, msg = upload_file(notebook_id, f)
        if ok:
            print("ok")
            append_tracker(tracker_path, f"file:{f.as_posix()}")
            added += 1
        else:
            print("FAILED")
            if msg:
                print(f"        {msg}", file=sys.stderr)
            failed += 1

    for kind, url in new_urls:
        print(f"[nlm_tool] uploading {kind} {url} ... ", end="", flush=True)
        ok, msg = upload_url(notebook_id, kind, url)
        if ok:
            print("ok")
            append_tracker(tracker_path, f"{kind}:{url}")
            added += 1
        else:
            print("FAILED")
            if msg:
                print(f"        {msg}", file=sys.stderr)
            failed += 1

    print(f"\n[nlm_tool] sync done. {added} added, {failed} failed, {already} already present.")
    return added, failed


# ---------- chat stage ----------

def next_chat_path(chats_dir: Path) -> Path:
    chats_dir.mkdir(exist_ok=True)
    pattern = re.compile(r"^nlm_chat_(\d+)\.md$")
    max_n = 0
    for p in chats_dir.glob("nlm_chat_*.md"):
        m = pattern.match(p.name)
        if m:
            max_n = max(max_n, int(m.group(1)))
    return chats_dir / f"nlm_chat_{max_n + 1}.md"


def init_chat_file(path: Path, notebook_id: str, notebook_title: str) -> None:
    header = (
        "---\n"
        f"notebook_id: {notebook_id}\n"
        f"notebook_title: {notebook_title}\n"
        f"started_at: {now_iso()}\n"
        "conversation_id:\n"
        "---\n\n"
        f"# NotebookLM chat — {notebook_title}\n\n"
    )
    path.write_text(header, encoding="utf-8")


def set_conversation_id(path: Path, conversation_id: str) -> None:
    text = path.read_text(encoding="utf-8")
    new_text, n = re.subn(
        r"^conversation_id:.*$",
        f"conversation_id: {conversation_id}",
        text,
        count=1,
        flags=re.MULTILINE,
    )
    if n:
        path.write_text(new_text, encoding="utf-8")


def append_turn(
    path: Path,
    turn: int,
    q_ts: str,
    question: str,
    a_ts: str,
    answer: str,
    references: list[dict] | None,
) -> None:
    parts = [
        f"## Q{turn} · {q_ts}\n\n{question}\n\n",
        f"## A{turn} · {a_ts}\n\n{answer}\n\n",
    ]
    if references:
        parts.append("### References\n\n")
        for ref in references:
            num = ref.get("citation_number", "?")
            src = ref.get("source_id", "")
            cited = (ref.get("cited_text") or "").strip().replace("\n", " ")
            if len(cited) > 280:
                cited = cited[:277] + "..."
            parts.append(f"- [{num}] `{src}` — {cited}\n")
        parts.append("\n")
    with path.open("a", encoding="utf-8") as f:
        f.write("".join(parts))


def run_query(notebook_id: str, question: str, conversation_id: str | None) -> tuple[int, str, str]:
    cmd = [NLM, "notebook", "query", notebook_id, question, "--json"]
    if conversation_id:
        cmd += ["-c", conversation_id]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=QUERY_TIMEOUT)
    except subprocess.TimeoutExpired:
        return 124, "", f"query timed out after {QUERY_TIMEOUT}s"
    return result.returncode, result.stdout, result.stderr


def parse_answer(stdout: str) -> tuple[str | None, str | None, list[dict] | None]:
    try:
        data = json.loads(stdout)
    except json.JSONDecodeError:
        return None, None, None
    payload = data.get("value", data) if isinstance(data, dict) else {}
    if not isinstance(payload, dict):
        return None, None, None
    answer = payload.get("answer") or payload.get("response") or payload.get("text")
    cid = payload.get("conversation_id") or payload.get("conversationId")
    refs = payload.get("references")
    if not isinstance(refs, list):
        refs = None
    return answer, cid, refs


def chat_loop(notebook_id: str, notebook_title: str, chat_path: Path) -> None:
    conversation_id: str | None = None
    turn = 0
    print(f"\nChat with: {notebook_title}  ({notebook_id})")
    print(f"Saving to: {chat_path.relative_to(Path.cwd())}")
    print("Type your question. Commands: /exit or Ctrl-D to quit.\n")

    while True:
        try:
            question = input("You> ").strip()
        except EOFError:
            print()
            break
        except KeyboardInterrupt:
            print("\n(Ctrl-C) type /exit or Ctrl-D to quit")
            continue
        if not question:
            continue
        if question in {"/exit", "/quit"}:
            break

        q_ts = now_iso()
        try:
            rc, stdout, stderr = run_query(notebook_id, question, conversation_id)
        except KeyboardInterrupt:
            print("\n(cancelled — question not saved)")
            continue

        if rc != 0:
            print(f"\n[error] nlm returned {rc}:\n{stderr.strip()}\n")
            continue

        answer, new_cid, refs = parse_answer(stdout)
        a_ts = now_iso()

        if answer is None:
            print("\n[warn] could not parse JSON response; raw output saved to file.\n")
            answer = stdout.strip()

        if new_cid and not conversation_id:
            conversation_id = new_cid
            set_conversation_id(chat_path, conversation_id)

        turn += 1
        print(f"\nAssistant>\n{answer}\n")
        append_turn(chat_path, turn, q_ts, question, a_ts, answer, refs)

    print(f"\nSaved chat to: {chat_path.relative_to(Path.cwd())}")


def run_chat(cwd: Path, notebook_id: str, nb_title: str) -> None:
    chat_path = next_chat_path(cwd / "chats")
    init_chat_file(chat_path, notebook_id, nb_title)
    chat_loop(notebook_id, nb_title, chat_path)


# ---------- CLI ----------

def build_parser() -> argparse.ArgumentParser:
    id_opt = argparse.ArgumentParser(add_help=False)
    id_opt.add_argument("--id", "-i", dest="id_flag", help="Target notebook id (overrides .notebook_id)")

    sync_opts = argparse.ArgumentParser(add_help=False)
    sync_opts.add_argument("--create", metavar="TITLE", help="Create a new notebook with this title")
    sync_opts.add_argument("--dry-run", action="store_true", help="Print the sync plan, do not upload")
    sync_opts.add_argument("--yes", "-y", action="store_true", help="Skip sync confirmation prompt")

    parser = argparse.ArgumentParser(
        description="Unified NotebookLM pipeline: resolve notebook, sync sources, chat.",
        parents=[id_opt, sync_opts],
    )
    subparsers = parser.add_subparsers(dest="command")
    subparsers.add_parser(
        "sync",
        parents=[id_opt, sync_opts],
        help="Sync docs/ into the notebook (no chat).",
    )
    subparsers.add_parser(
        "chat",
        parents=[id_opt],
        help="Open an interactive chat against the notebook (no sync).",
    )
    return parser


def main() -> None:
    args = build_parser().parse_args()
    cwd = Path.cwd()

    command = args.command
    id_flag = args.id_flag
    create_title = getattr(args, "create", None)
    dry_run = getattr(args, "dry_run", False)
    assume_yes = getattr(args, "yes", False)

    if command == "chat":
        nb_id, nb_title = resolve_notebook(cwd, id_flag, None)
        run_chat(cwd, nb_id, nb_title)
        return

    if command == "sync":
        nb_id, nb_title = resolve_notebook(cwd, id_flag, create_title)
        _, failed = run_sync(cwd, nb_id, nb_title, dry_run=dry_run, assume_yes=assume_yes)
        if failed:
            sys.exit(1)
        return

    # default: full pipeline
    nb_id, nb_title = resolve_notebook(cwd, id_flag, create_title)
    _, failed = run_sync(cwd, nb_id, nb_title, dry_run=dry_run, assume_yes=assume_yes)
    if dry_run:
        return
    run_chat(cwd, nb_id, nb_title)
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n[nlm_tool] interrupted.", file=sys.stderr)
        sys.exit(130)
