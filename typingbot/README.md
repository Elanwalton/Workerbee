# Synthetic typing bot for Visual Studio

An openly automated typist. All output is marked `synthetic: true`. It makes no network calls and only reads your sources.

## Setup
1. Windows 10/11, Python 3.11+, Visual Studio 2022 or 2026.
2. `pip install -r requirements.txt`
3. Edit `config.json` (folders, extensions, rates).
4. Export your VS settings (Tools > Import and Export Settings) or use a separate profile.
5. Start VS **as Administrator** with no solution open. Or set `require_elevation` to false and run both unelevated, which is safer.

## VS settings (Tools > Options > Text Editor)
- General: automatic brace completion off.
- [Language] > Tabs: Indenting None. Tab size, indent size and spaces/tabs match the source.
- [Language] > IntelliSense: auto list members, parameter info and commit characters off; Enter never adds a new line.
- [Language] > Formatting: auto-format on `;`, `}` and paste off.
- IntelliCode and GitHub Copilot: inline and whole-line suggestions off.
- PHP, Java and other extensions may have their own formatter and auto-close settings.

## Usage
    python bot.py C:\path\File.cs
    python bot.py C:\path\project            # checklist and ordering
    python bot.py sample\Sample.cs --dry-run --seed 42
    python bot.py File.cs --seed 42 --lines 1-20
    python bot.py --resume

Ctrl+Alt+Q aborts. Ctrl+Alt+P pauses and resumes. `--all` skips the checklist.

## Data
Each run makes a folder with `events.jsonl`, `pairs.jsonl` and one summary per file. `t_ms` is measured when the key is sent. `col`/`line` are the caret position before the key. Pair snapshots hold the current line only, because errors never cross a line. `log.txt` and `progress.json` are in `log_folder`.

## Test plan
1. Dry run the sample with `--seed 42` twice: the planned counts must match.
2. Live run the sample with both error rates at 0. Expect "Verified". This tests VS settings.
3. Restore the rates (try 0.1 to see many errors) and run again after moving the old output.
4. Click another window mid-run: it must stop. Move the partial file, close its tab without saving, then `--resume`.
5. Check that `.env` is refused.

## Troubleshooting
| Symptom | Cause |
|---|---|
| Extra `}` `)` `"` | Brace/quote completion |
| Extra indentation | Indenting not None, or auto-format |
| Tabs became spaces | Insert spaces / Keep tabs mismatch |
| Trailing spaces gone | Trimming by VS, an extension or `.editorconfig` |
| Words changed | IntelliSense commit, Copilot |
| Open timeout | Solution open, first-run dialog, elevation mismatch |
| Not saved as UTF-8 | Save As > Save with Encoding > UTF-8, or enable Windows UTF-8 for non-ASCII files |
| Dropped characters | Raise `median_ms` and `min_ms` |

## Design decisions
- `ctypes` replaces `pygetwindow`, and `pynput` alone handles keys and hotkeys, so `keyboard` is not needed.
- `devenv /Edit` rather than dialog keystrokes.
- The focus check requires the VS title, the file name and a `devenv` process, so a VS dialog does not receive typing.
- Saving is confirmed by reading the file from disk, since VS does not always show an unsaved marker in the window title.
- Output keeps the source's relative folders, so equal file names do not collide.
- The seed is combined with each relative path, so resume reproduces the same plan. Real timestamps still vary slightly.
- Resume retypes the failed file from its start.
