# Postfach Downloader

A Windows-friendly Python tool for downloading documents from configured online
mailboxes. It opens a visible Playwright browser so you can sign in yourself,
including MFA, and then downloads documents from the current list.

## Features

- Supports ordinary download links and JavaScript-driven download buttons.
- Supports mailbox-specific navigation steps and selectors.
- Uses a persistent browser profile for each mailbox.
- Tracks downloaded sources and SHA-256 hashes to skip known documents and
  avoid saving duplicate file contents.
- Supports bulk actions that trigger multiple individual file downloads.

## Requirements

- Python 3.12 is the tested version.
- The packages listed in `requirements.txt`.
- Playwright's Chromium browser.

## Run from source

Open PowerShell in this directory:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m playwright install chromium
```

List configured mailboxes:

```powershell
.\.venv\Scripts\python.exe .\postfach_download.py --list
```

Preview a mailbox without downloading:

```powershell
.\.venv\Scripts\python.exe .\postfach_download.py nuernberger --dry-run
```

Download from a mailbox:

```powershell
.\.venv\Scripts\python.exe .\postfach_download.py nuernberger
```

The browser opens visibly. Sign in manually and complete MFA; the script does
not ask for or store your password. Follow the prompts in the console. For
standard mailboxes, the script processes the visible list and lets you open
another page or view before continuing.

## Command-line options

```text
postfach_download.py [mailbox] [options]
```

| Option | Description |
| --- | --- |
| `--list` | List configured mailboxes. |
| `--dry-run` | Preview candidates without downloading files. |
| `--record [name]` | Open the mailbox setup wizard and add a mailbox to the config. |
| `--inspect` | Show selector suggestions for the current page. |
| `--pause` | Open the Playwright Inspector after login. |
| `--config PATH` | Use a different YAML configuration file. |

The default configuration file is `config.yaml` next to the script or
executable.

## Configuration

Mailboxes are defined in `config.yaml`. A minimal example:

```yaml
state_dir: ~/.postfach-downloader

mailboxes:
  example:
    url: https://portal.example.com/postbox
    target: 'C:\Documents\Contracts\Example'
    link_selector: a.document-download
    row_selector: tr.document-row
```

Common mailbox settings:

| Setting | Purpose |
| --- | --- |
| `url` | Login page or mailbox page to open. |
| `target` | Folder where downloaded files are saved. |
| `steps` | Optional actions to reach the document list after login. Supported actions include `click`, `goto`, `wait_for`, and `wait`. |
| `link_selector` | Selector for a document's download link, button, or icon. |
| `row_selector` | Optional enclosing row/card selector, used to identify items when there is no usable link URL. |
| `click_timeout` | Timeout in seconds for an individual click-driven download; defaults to 10. |
| `channel` | Optional browser channel, for example `chrome`. |

Selectors can be CSS selectors or Playwright selectors such as
`role=link[name='Documents']`. Use `--inspect` or `--pause` to help identify
selectors when a portal changes.

### Bulk downloads

For portals where one button triggers several individual downloads, configure:

```yaml
mailboxes:
  example:
    url: https://portal.example.com/documents
    target: 'C:\Documents\Contracts\Example'
    link_selector: span.document-icon
    select_all_selector: '#select-all-checkbox'
    bulk_download_selector: 'button[title="Download"]'
    bulk_download_timeout: 180
    bulk_download_idle_timeout: 10
```

`select_all_selector` must identify exactly one checkbox. The bulk download
button must identify exactly one enabled button. `bulk_download_timeout` is the
maximum time to wait for download events. If fewer files arrive than the number
of visible documents, `bulk_download_idle_timeout` controls how long the script
waits after the last event before reporting the batch as incomplete.

For Barmenia, manually click **Weitere Anzeigen** in the browser until all
documents you want are visible, then press Enter in the console. The script
selects the loaded documents, clicks **Download**, and saves each received PDF
separately; the portal does not return a ZIP archive.

## Windows executable

A PyInstaller onedir build is available under:

```text
release\PostfachDownloader\
```

Run it from PowerShell or Command Prompt:

```powershell
.\release\PostfachDownloader\PostfachDownloader.exe --list
.\release\PostfachDownloader\PostfachDownloader.exe nuernberger --dry-run
```

Keep the whole `PostfachDownloader` folder together. It contains the executable,
the `_internal` runtime files, and an editable `config.yaml`. The executable
uses the `config.yaml` beside it by default.

The executable bundles Python and the application dependencies, but not the
Chromium browser. This build uses the browser cache at
`%LOCALAPPDATA%\ms-playwright`; the matching browser must be installed on any
machine where the executable is run. For this build, the Playwright package
version is 1.65.3. On a machine with Python, install the matching package and
browser with:

```powershell
python -m pip install playwright==1.65.3
python -m playwright install chromium
```

### Build the executable

From this directory, install PyInstaller and build the onedir package:

```powershell
.\.venv\Scripts\python.exe -m pip install pyinstaller
.\.venv\Scripts\python.exe -m PyInstaller `
  --noconfirm --onedir --console `
  --name PostfachDownloader `
  --collect-all playwright --collect-all yaml `
  --distpath .\release --workpath .\build\pyinstaller `
  --specpath .\build .\postfach_download.py
Copy-Item .\config.yaml .\release\PostfachDownloader\config.yaml -Force
```

## Local data

- Browser profiles and session cookies are stored under `state_dir`, by
  default in `~/.postfach-downloader`.
- A `.postfach-manifest.json` file is stored in each mailbox's target folder to
  track sources and file hashes.
- Keep the browser profile and manifest private; they can reveal account
  activity or document history.
