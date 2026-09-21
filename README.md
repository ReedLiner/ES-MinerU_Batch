[English](README.md) | [简体中文](README.zh-CN.md)

# ES MinerU Batch

Drag & drop PDF / Word / PPT / Excel / images / HTML into the window and get Markdown automatically — powered by the MinerU parsing API.

**Download:** get the Windows `.exe` from [Releases](https://github.com/ReedLiner/ES-MinerU_Batch/releases/latest) — it is the `ES.MinerU.Batch-1.3.1.exe` file under **Assets** at the bottom of the page. Nothing to install.

> First run: because the exe is not code-signed, Windows may show a blue "Windows protected your PC" screen. Click **More info → Run anyway**.

## For Users (the `.exe`)

1. Double-click `ES MinerU Batch.exe` — nothing to install. The window edges can be dragged to resize; launching a second instance shows an "already running" notice.
2. On first launch you'll be asked for an API Key: sign in at https://mineru.net/apiManage, generate a key, paste it in and save.
3. Drag in files or folders:
   - Single file → a same-named `.md` is generated next to it.
   - Folder → a sibling folder named `FolderName（MinerU）` is created automatically (e.g. `Downloads\香港法律` → `Downloads\香港法律（MinerU）`), containing the `.md` for the whole batch (subfolder structure preserved; unsupported files are skipped automatically).
4. PDFs over 200 pages are converted in segments automatically and merged into a single `.md`; retries resume from where they left off.
5. Tasks that are **Queued** can be cancelled (not yet submitted to MinerU, no quota used); tasks **Converting** can be abandoned — note: parts already submitted may still finish on MinerU's servers and consume quota. Completed segments are kept and retries will resume.
   - To stop everything at once, click **Stop All** at the bottom right: the current conversion is interrupted and no queued tasks will be submitted anymore.
   - Overly long filenames are rejected by MinerU (128-character limit); the program then automatically switches to one-by-one conversion so only that file fails, with a "please shorten the filename" hint.
   - While converting, each task shows MinerU's real progress (e.g. `Parsed 40/120 pages`, or `1/3 files done` for a batch), so long documents don't look frozen.
6. Results are always within reach: the "Open" button on each task row, double-click a task row to open its output folder; a system notification pops up when everything finishes, and the output folder can be opened automatically per settings.
7. Besides drag & drop, you can use the "Select Files… / Select Folder…" buttons; command line is also supported: `ES MinerU Batch.exe a.pdf D:\资料`.
8. In "⚙ Settings" you can adjust:
   - **Enable OCR**: required for scanned PDFs / images with text (off by default).
   - **Document language**: Chinese & English (default) / Chinese server variant (Traditional & handwriting) / English / Traditional Chinese / Japanese / Korean / Latin / Cyrillic / East Slavic / Arabic / Greek / Thai.
   - **Output directory**: leave empty to output next to the source (folders → a sibling `FolderName（MinerU）` directory), or set a unified output directory.
   - **Auto-number duplicate outputs**: when enabled, generates `a.md`, `a(1).md` instead of overwriting.
   - **Extra output formats**: also produce Word (`.docx`), web (`.html`) and LaTeX (`.tex`) next to each `.md`. Off by default — MinerU does not document whether these consume additional quota. PDFs split into segments stay Markdown-only, since per-segment Word files could never be merged back. **If a file already exists at that name (quite possibly your own), it is never overwritten — the task row just says so.**
   - **Batch acceleration**: up to 50 files submitted together (on by default) for faster throughput; PDFs over 200 pages and HTML files are still converted one by one. The app keeps itself under MinerU's "50 links per minute" limit and shows `MinerU 限流保护…` when it has to wait.
   - **Auto-open output folder when everything finishes**.
   - **Open log**: logs live at `%LOCALAPPDATA%\ES MinerU Batch\app.log`, recording only task and error summaries; the API Key is never logged, and signature parameters in result links are sanitized before being written.
   - Configuration is stored at `%APPDATA%\MinerUBatch\config.json` (the Key is encrypted with Windows DPAPI, decryptable only by the current user on this machine).

Note: everyone needs their own Key; daily usage quotas apply; a single file must not exceed 200 MB.

## For Developers

```bash
python -m venv .venv
source .venv/Scripts/activate   # Windows Git Bash
pip install -r requirements-dev.txt
python -m pytest tests/         # run tests
python -m app.main              # launch the app
```

Packaging: run `packaging\build.bat` (or the pyinstaller commands inside it); the artifact lands at `dist\ES MinerU Batch.exe`.

## Design Document

See `docs/superpowers/specs/2026-09-08-mineru-batch-design.md`.
