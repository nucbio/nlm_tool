# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

`nlm_tool.py` is a single-file Python CLI that wraps the [`nlm`](https://github.com/jacob-bd/notebooklm-mcp-cli) binary. It runs as a three-stage pipeline — **resolve notebook → sync sources → chat** — against a *project root* (the directory containing `docs/`).

## Running the tool

```bash
cd /path/to/project-root              # must contain docs/
python3 nlm_tool.py                   # full pipeline
python3 nlm_tool.py sync              # sync only
python3 nlm_tool.py chat              # chat only
python3 nlm_tool.py --dry-run         # print sync plan, no uploads
python3 nlm_tool.py --yes             # skip confirmation prompt
python3 nlm_tool.py --create "Title"  # create new notebook
python3 nlm_tool.py --id <nb-id>      # target specific notebook
```

No build step, no dependencies beyond the standard library. `nlm` must be on `$PATH` (`uv tool install notebooklm-mcp-cli`, then `nlm login`).

## Architecture

The script is divided into four sections, each self-contained:

**Shared helpers** — `run_nlm()` shells out to the `nlm` binary; `list_notebooks()` / `list_sources()` parse its `--json` output.

**Notebook resolution** (`resolve_notebook`) — reads/writes `.notebook_id` in CWD. On cache miss, runs an interactive picker or `--create`. Always returns `(notebook_id, notebook_title)`.

**Sync stage** (`run_sync`) — `collect_files()` enumerates `docs/` (skips unsupported extensions and `url_list.txt` itself); `parse_url_list()` reads `docs/url_list.txt` and classifies each URL as `youtube` or `url`. `plan_uploads()` deduplicates against `.synced` (client cache) *and* a live `nlm source list` call. Uploads are sequential, each tracked in `.synced` on success.

**Chat stage** (`run_chat` / `chat_loop`) — creates `chats/nlm_chat_<N+1>.md` with YAML front matter, then loops: reads stdin, calls `nlm notebook query ... --json -c <conversation_id>`, appends `Q#`/`A#` turns with references to the file.

## Key constants

| Constant | Value | Meaning |
|---|---|---|
| `SOURCE_CAP` | 50 | Hard limit; sync aborts if it would exceed this |
| `UPLOAD_TIMEOUT` | 900 s | Per-source upload timeout |
| `QUERY_TIMEOUT` | 180 s | Per-query chat timeout |

## State files (in project root)

- `.notebook_id` — bound notebook id; delete to rebind
- `.synced` — append-only `kind:path-or-url` upload log; used for client-side dedup
- `chats/nlm_chat_N.md` — chat transcripts with YAML front matter

