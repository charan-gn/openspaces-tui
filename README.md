# openspaces-tui

A terminal UI for creating, connecting to, managing, stopping, and replacing GitHub Codespaces with OpenCode.

## Features

- **Create and connect**: pick a repository, region, machine size, and optional display name. The TUI creates the Codespace, installs OpenCode over SSH, refreshes `PATH`, sets the default model to `opencode/deepseek-v4.1-flash-free`, and opens an interactive shell.
- **Replace a Codespace** (`Delete` screen → `Replace selected`):
  1. Starts the old Codespace if needed.
  2. Commits all changes, merges the current branch into `main`, and pushes `origin main`.
  3. Exports OpenCode chat history as text and OpenCode sessions as portable JSON backups.
  4. Deletes the old Codespace and recreates one with the same repository, region, machine, and display name.
  5. Installs OpenCode, imports the exported sessions into the new Codespace, uploads the chat history text, and opens OpenCode with the history pre-filled as the draft prompt.
  - Replacement aborts before deletion if commit, push, or export fails.
  - Local backups are saved under `$XDG_STATE_HOME/openspaces-tui/exports/` or `~/.local/state/openspaces-tui/exports/`.
  - Imported session JSON is sanitized to drop transient provider/quota failure state, so an old free-usage-limit error does not show up in the new Codespace. Provider-side quotas are tied to the account/server and are not reset by replacing a Codespace.
  - The history is inserted into the prompt with bracketed paste, not auto-submitted, so opening the new Codespace does not immediately trigger a model request.
  - Drafts over 100 KB are not passed on the command line; OpenCode receives a pointer to `~/opencode-chat-history.txt` instead.
- **Stop running**: select one or more running Codespaces and stop them without deleting their data.
- **Delete**: select one or more Codespaces and delete them after confirmation.

## Requirements

- Python 3.10+
- [Textual](https://textual.textualize.io/) (`pip install textual`)
- [`gh`](https://cli.github.com/) authenticated with `repo` and `codespace` scopes
- `git`, `bash`, and `python3` available in the Codespace (OpenCode is installed by the setup flow)

Ensure the GitHub token has the Codespaces scope:

```bash
gh auth refresh -h github.com -s codespace
```

## Usage

```bash
./openspaces-tui
./openspaces-tui --menu   # open the New codespace picker directly
```

On the Delete screen, select exactly one Codespace to enable `Replace selected`. Replacement and stop operations ask for confirmation first.

## Tests

The test suite is hermetic: it uses fake `gh`/`opencode` commands and Git fixtures, and never creates, starts, stops, or deletes real Codespaces.

```bash
python3 -m pytest tests/test_openspaces_tui.py -q
```
