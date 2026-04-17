# nlm_tool

A thin pipeline wrapper around the [NotebookLM CLI (`nlm`)](https://github.com/jacob-bd/notebooklm-mcp-cli)
that turns a working directory of PDFs, articles, and YouTube links into a synced
NotebookLM notebook with a persistent chat log.

The upstream `nlm` CLI handles every notebook / source / query call; `nlm_tool.py`
adds only the project-level glue: resolving the target notebook, diffing local
inputs against what the notebook already holds, uploading the delta, and saving
chat transcripts as Markdown.

## Prerequisites

Install and authenticate `nlm` once (per the [CLI guide](https://github.com/jacob-bd/notebooklm-mcp-cli/blob/main/docs/CLI_GUIDE.md)):

```bash
uv tool install notebooklm-mcp-cli
nlm login
```

`nlm` must be on `$PATH` — `nlm_tool.py` shells out to it.

## Project layout

`nlm_tool.py` is always run from a **project root** — a directory that holds the
inputs and state for one notebook. The expected layout:

```
<project-root>/
├── docs/
│   ├── url_list.txt          # one URL per line (web + YouTube)
│   ├── some-paper.pdf        # uploaded as files
│   ├── notes.md
│   └── ...
├── chats/                    # auto-created; nlm_chat_1.md, nlm_chat_2.md, ...
├── .notebook_id              # cached id of the bound notebook
├── .synced                   # append-only log of successful uploads
└── nlm_tool/
    └── nlm_tool.py       # this tool
```

### `docs/`

Every file in `docs/` is a source candidate. Supported extensions:
`.pdf .txt .md .html .htm .doc .docx`. Dotfiles, subdirectories, and anything
else are skipped with a warning.

### `docs/url_list.txt`

Plain text, one URL per line. Blank lines and `#` comments are ignored. Each
URL is classified automatically:

- YouTube hosts (`youtube.com`, `youtu.be`, `music.youtube.com`, ...) → uploaded via `nlm source add --youtube`
- everything else → `nlm source add --url`

Example:

```
# primary sources
https://en.wikipedia.org/wiki/DNA_replication

# lectures
https://youtu.be/xvWdIi6_fGg
```

### State files

| File            | Purpose |
|-----------------|---------|
| `.notebook_id`  | Notebook id bound to this project. Created on first run (picker or `--create`), reused afterwards. Delete it to rebind. |
| `.synced`       | Append-only `kind:identifier` log (`file:…`, `url:…`, `youtube:…`) of uploads this tool has made. Acts as the client-side dedup cache alongside a live `nlm source list` check. |
| `chats/nlm_chat_N.md` | One Markdown file per chat session, with YAML front matter (`notebook_id`, `conversation_id`, `started_at`) and `Q#` / `A#` turns plus references. |

NotebookLM caps notebooks at **50 sources**; the planner refuses to sync if the
result would exceed that.

## Usage

Run everything from the project root (the directory that contains `docs/`),
not from `scripts/nlm_tool/`:

```bash
cd /path/to/project-root
python3 scripts/nlm_tool/nlm_tool.py            # full pipeline: resolve → sync → chat
python3 scripts/nlm_tool/nlm_tool.py sync       # sync stage only
python3 scripts/nlm_tool/nlm_tool.py chat       # chat stage only
```

### Pipeline / `sync` flags

| Flag                 | Effect |
|----------------------|--------|
| `--id <nb-id>`, `-i` | Use this notebook id, overriding `.notebook_id`. |
| `--create "Title"`   | Create a fresh notebook with that title and bind to it. |
| `--dry-run`          | Print the upload plan and stop. No uploads, no chat. |
| `--yes`, `-y`        | Skip the `Proceed? [y/N]` confirmation. |

On first run with no flags and no `.notebook_id`, an interactive picker lists
existing notebooks and offers a `<create new notebook>` entry.

