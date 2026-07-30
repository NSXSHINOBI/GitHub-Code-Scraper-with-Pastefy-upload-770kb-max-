# GitHub Code Scraper

A standalone Python (`.pyw`) desktop application with a modern GUI that scrapes
GitHub code-search results, downloads **every** matching file, and saves them
locally with SHA-256-based names.

---

## ⚠️ Important: GitHub code search requires login

GitHub **code search** (`?type=code`) only returns results to **authenticated**
users. Anonymous visitors see zero results. You **must** provide your GitHub
cookies in the GUI (see [How to get cookies](#how-to-get-github-cookies)).

---

## Features

- **Modern dark-themed GUI** built with `customtkinter`.
- Searches `https://github.com/search?q=<query>&type=code` (the `=code` is
  always appended).
- **Cookie-based authentication** — paste your `github.com` cookie string and
  the scraper injects it into both browser engines (undetected_chromedriver &
  playwright) and into the raw-download HTTP client.
- **Remembers cookies between launches** — an optional "Remember cookies on
  this computer" switch saves the cookie string to `github_cookies.txt` next
  to the script (mode `0600` on Unix) and auto-loads it on the next run.
- Reads the total result count from the page and scrolls through the
  **virtualised** result list to collect **all** files.
- Keeps only the **file** link (the `blob` URL) — the repository link on the
  left of the `·` separator is discarded.
- **Skips forks** — when the same file path appears in several repos, only the
  first (original) occurrence is kept.
- Resolves each file to its **raw** URL (equivalent to pressing the *Raw*
  button). Falls back to actually loading the file page and reading the Raw
  button `href` if the constructed URL fails.
- Saves every file as **`.lua`** regardless of the original extension.
- Names each file with the **first 16 characters** of its SHA-256 hash.
- After all downloads, **deduplicates** by name — only the **largest** copy
  survives.
- Creates an output folder **named after the search query** inside the chosen
  base directory.
- **Auto-detects your Chrome version** and pins `version_main` for
  `undetected_chromedriver` so you never hit the "ChromeDriver only supports
  Chrome version X" mismatch.
- **Re-hash Folder** — pick any folder of existing SHA-256-named files and
  recompute every file's hash, renaming each to match its **current** content.
  Processes **all files regardless of extension** (`.lua`, `.txt`, `.luac`,
  extensionless, etc.) and renames each to `<sha256[:16]>.lua` — the original
  extension is **always discarded and replaced with `.lua`**. Use this after
  you manually edit / replace / update / add files so the filename always
  reflects the content (and every file ends up `.lua`). Handles name-swaps
  safely via a two-phase temp-file rename, and deduplicates any files that
  became identical — even across different original extensions (keeps the
  largest).
- **Remove Spaces** — pick a folder and remove **every space character**
  (`' '`, ASCII 0x20) from the *content* of every file inside it. Filenames
  are left untouched; only the bytes inside each file change. Tabs, newlines
  and all other whitespace are preserved — only the space character is
  stripped. Useful for deobfuscation cleanup where random spaces get injected
  into code.
- **Upload to Pastefy** — upload individual files or an entire folder to
  [pastefy.app](https://pastefy.app) via its API (`POST /api/v2/paste`).
  Supports **public / unlisted / private** visibility, **encryption**, and an
  **AI** flag. The file's content-type is auto-detected from its extension
  (`.lua` → `lua`, `.py` → `python`, etc.). Every paste URL is saved to
  `pastefy_urls.txt` next to the uploaded files. The API key can be
  remembered between launches (saved to `pastefy_apikey.txt`, mode `0600`).

## Libraries used

| Library | Purpose |
|---|---|
| `cloudscraper` | Cloudflare-bypassing HTTP client for raw file downloads |
| `playwright` + `playwright_stealth` | Browser-automation fallback engine |
| `fake_useragent` | Rotating User-Agent strings |
| `backoff` | Exponential-backoff retry decorators |
| `undetected_chromedriver` | Anti-detection Chrome driver (primary engine) |
| `customtkinter` | Modern dark-themed GUI |

---

## Setup

### 1. Install Python

Python **3.10+** is required (uses `str | None` union syntax).

### 2. Install dependencies

```bash
pip install -r requirements.txt
```

### 3. Install the Playwright browser binary

```bash
playwright install chromium
```

> `undetected_chromedriver` uses your system Chrome, so make sure Google Chrome
> is installed. If it is not (or the version mismatches), the app automatically
> falls back to Playwright.

---

## Running

**Windows** (no console window):

```
pythonw github_scraper.pyw
```

**Linux / macOS**:

```
python github_scraper.pyw
```

---

## How to use

1. Type a search query into the **Search Query** field, e.g.
   `Luraph Obfuscator v13.4.5`.
2. Paste your GitHub cookies into the **GitHub Cookies** box (see below). This
   is **required** — without it you will get 0 results.
3. Choose the **Output Folder** (defaults to the current directory).
4. Toggle **Headless browser** off if you want to watch Chrome work (useful for
   debugging).
5. Click **Start Scraping**.
6. Watch the log for live progress. Click **Stop** to cancel at any time.

When finished, a new folder named after your query (e.g.
`Luraph Obfuscator v13.4.5/`) will contain all the downloaded `.lua` files,
each named `<sha256[:16]>.lua`.

---

## Re-hashing an existing folder

If you **edit, replace, or update** any of the downloaded files after the
initial scrape — or **add new files with different extensions** (`.txt`,
`.luac`, extensionless, etc.) — their filenames will no longer match their
content hash. Click **Re-hash Folder** to fix this:

1. Click the **Re-hash Folder** button.
2. Pick the folder containing your files (e.g.
   `Luraph Obfuscator v13.4.5/`).
3. The app recomputes the SHA-256 of **every file** in the folder (any
   extension) and renames each to `<sha256[:16]>.lua`. **The original
   extension is always discarded and replaced with `.lua`** — regardless of
   what it was before:
   - `a.lua` → `<hash>.lua`
   - `b.txt` → `<hash>.lua` (extension changed to `.lua`)
   - `c.luac` → `<hash>.lua` (extension changed to `.lua`)
   - `noext` → `<hash>.lua` (extension added)
   - `d.LUA` → `<hash>.lua` (already `.lua`, just lowercased)
4. If two or more files now have **identical** content (same hash — even
   across different original extensions, e.g. a `.lua` and a `.txt` with the
   same bytes), only the **largest** copy is kept and the rest are deleted
   (same rule as the scraper's own dedup pass).
5. The stat labels switch to **Scanned / Renamed / Removed** during the
   operation and revert to **Found / Downloaded / Errors** when you start a
   new scrape.

The rename uses a two-phase temp-file commit so that "swapped" names (file A's
new content hashes to B's old name and vice-versa) never clobber each other.
If you stop mid-run, any in-flight files are left as hidden temp files
(`.__rehash_tmp_*`, extensionless) so you can recover them manually.

---

## Removing spaces from file contents

Some obfuscators inject random space characters into the code. Click
**Remove Spaces** to strip every space from the *content* of every file in a
folder:

1. Click the **Remove Spaces** button.
2. Pick the folder containing your files.
3. The app reads each file, removes **every** space character (`' '`, ASCII
   0x20) from its content, and writes it back atomically (via a temp file +
   `replace`, so an interruption can't corrupt a file).
4. **Filenames are never changed** — a file called `my file name.lua` keeps
   that exact name; only the spaces *inside* the file are removed.
5. **Tabs, newlines, and all other whitespace are preserved** — only the
   space character is stripped. The operation is binary-safe (works on
   non-UTF-8 bytes too).
6. The stat labels switch to **Scanned / Modified / Spaces** during the
   operation (showing the running total of spaces removed) and revert to
   **Found / Downloaded / Errors** when you start a new scrape.

The log shows per-file detail: `a.lua – removed 4 space(s) (27 -> 23 bytes)`.

---

## Uploading files to Pastefy

You can upload individual files or an entire folder to
[pastefy.app](https://pastefy.app) via its API. This is handy for sharing
scraped / deobfuscated code snippets.

### Getting an API key

1. Go to <https://pastefy.app/apikeys> (sign in if needed).
2. Create a new API key.
3. Copy the token and paste it into the **Pastefy API Key** box in the app.

### Uploading

1. Paste your Pastefy API token into the **Pastefy API Key** box.
2. (Optional) Set the **Upload visibility** (`public`, `unlisted`, or
   `private`), and toggle **Encrypted** / **AI** as needed.
3. Click **Upload Files** (pick individual files) or **Upload Folder** (pick a
   folder — all files inside are uploaded recursively).
4. The log shows live progress:
   ```
   [pastefy] 1/3  a.lua  (23 bytes)
     [ok] https://pastefy.app/abc123/raw
   [pastefy] 2/3  b.txt  (18 bytes)
     [ok] https://pastefy.app/def456/raw
   ```
   Uploads are **paced at 1 file per 2 seconds** by default to avoid
   Cloudflare rate-limiting (HTTP 429).  If a 429 still occurs, the uploader
   waits 10 seconds and retries automatically.
5. Every paste URL is saved to `pastefy_urls.txt` next to the uploaded files
   (one line per paste: `<filename>\t<url>`). All URLs use the **raw** form
   `https://pastefy.app/<id>/raw`.
6. After all uploads finish, the log prints **all URLs as a single
   comma-separated list** (in `/raw` form) so you can copy-paste the whole
   lot at once:
   ```
   [pastefy] ALL URLS (comma-separated, /raw form):
   https://pastefy.app/abc123/raw, https://pastefy.app/def456/raw, https://pastefy.app/ghi789/raw, ...
   ```
   The comma-separated list is also saved to `pastefy_urls_commas.txt` next to
   the uploaded files.

### Auto-detecting content type

The uploader maps common file extensions to Pastefy's `type` field so your
pastes get syntax highlighting:

| Extension | Pastefy type |
|---|---|
| `.lua` `.luac` | `lua` |
| `.py` `.pyw` | `python` |
| `.js` `.mjs` `.jsx` | `javascript` |
| `.ts` `.tsx` | `typescript` |
| `.json` `.xml` `.yaml` `.yml` | `json` / `xml` / `yaml` |
| `.html` `.css` `.scss` | `html` / `css` / `scss` |
| `.md` | `markdown` |
| `.c` `.cpp` `.cs` `.java` `.go` `.rs` `.rb` `.php` | corresponding language |
| `.sh` `.bash` `.zsh` | `bash` |
| `.txt` `.log` | `text` |
| …and more | |

Files with an unknown extension are uploaded without an explicit type.

### Remembering the API key

Tick **"Remember API key on this computer"** and the token is saved to
`pastefy_apikey.txt` next to the script (mode `0600` on Unix), auto-loading on
the next launch. Untick to delete the file immediately.

> ⚠️ **`pastefy_apikey.txt` is a credential.** Treat it like a password —
> don't commit it to version control or share it.

---

## How to get GitHub cookies

GitHub code search hides results from anonymous users, so you must give the
scraper an authenticated session. Get your cookie string like this:

1. Open <https://github.com> in your browser and **sign in**.
2. Press **F12** to open DevTools, go to the **Network** tab.
3. Visit <https://github.com/search?q=test&type=code>.
4. In the Network list, click any request to `github.com`.
5. Under **Headers → Request Headers**, find the `cookie:` line.
6. Copy the **entire** value — a long `name=value; name=value; ...` string.
7. Paste it into the **GitHub Cookies** box in the app.

**Alternative:** use a "Cookie-Editor" browser extension on `github.com` and
export as a header string, or save it to a `.txt` file and paste the **file
path** into the box.

The most important cookies are: `user_session`,
`__Host-user_session_same_site`, `logged_in`, `dotcom_user`.

> Your cookies stay on your machine — they are only sent to `github.com`.

### Remembering cookies between launches

Tick the **"Remember cookies on this computer"** switch (just under the
cookies box) and the cookie string is saved to a file named
`github_cookies.txt` next to the script. Next time you launch the app, the
cookies are auto-loaded into the box and the switch is pre-ticked — no
re-pasting needed.

- **Toggle ON** → the current cookie string is written to
  `github_cookies.txt` (and re-saved every time you start a scrape, so edits
  are captured).
- **Toggle OFF** → the file is deleted immediately.
- On Linux/macOS the file is created with mode `0600` (owner read/write only).
  On Windows the file inherits the folder's ACL — store the script in a
  user-private folder for best protection.
- The cookie string is also flushed to disk when you close the app window
  (if the switch is on).

> ⚠️ **`github_cookies.txt` contains your live GitHub session — treat it like
> a password.** Anyone with that file can act as you on github.com. Don't
> commit it to version control, don't share it, and delete it (untick the
> switch) when you no longer need it. If you ever log out of GitHub in your
> browser, the saved session becomes invalid — just re-grab a fresh cookie
> string and the app will overwrite the file.

---

## How it works (step by step)

1. The query is URL-encoded and appended to
   `https://github.com/search?q=…&type=code`.
2. A headless browser (`undetected_chromedriver`, or `playwright` + stealth as
   fallback) loads the search page **with your cookies injected**.
3. The app verifies it is authenticated (checks for the `user-login` meta tag)
   and reads the total result count from the `resolved-count-label`.
4. **Page-by-page navigation** (the core loop):
   a. It waits for the results list (or the pagination nav) to render on the
      current page.
   b. It scrolls one viewport at a time through the **virtualised** result
      list, accumulating every `a[data-testid="link-to-search-result"]` href.
      Only visible rows live in the DOM, so scrolling is required to bring
      them all in.
   c. When scrolling yields no new results for several consecutive rounds,
      the current page is considered **exhausted**.
   d. The app then reads the GitHub **"Next"** pagination link
      (`a[data-component="Pagination.NextPage"]`). If it exists and is not
      `aria-disabled`, the browser navigates to it and the loop repeats from
      (a). If there is no Next link (last page), the collection stops.
   This guarantees the scraper only moves to the next page **after** it has
   finished collecting every file on the current one.
5. Only GitHub **blob** URLs (`/user/repo/blob/<ref>/<path>`) are kept.
6. **Fork filtering**: results are grouped by file path; only the first repo
   seen for each path is kept.
7. Each blob URL is converted to a raw URL
   (`raw.githubusercontent.com/user/repo/<ref>/<path>`).
8. Raw content is downloaded via `cloudscraper` with `backoff` retries and a
   random `fake_useragent` User-Agent.
9. If the constructed raw URL fails, the app loads the file page and reads the
   *Raw* button (`a[data-testid="raw-button"]`) `href` directly.
10. The content is saved as `<sha256[:16]>.lua` inside the query-named folder.
11. After every file is processed, duplicates sharing the same base hash are
    removed — only the **largest** copy is kept.

---

## Notes & limitations

- GitHub caps code-search results (roughly the first 1 000). The scraper
  collects as many as GitHub will serve.
- **Without cookies you will get 0 results** — this is GitHub's policy, not a
  bug. Code search is authenticated-only.
- Cookies can expire. If you suddenly get 0 results again, re-grab your cookie
  string from your browser.
- Be respectful — the app includes deliberate delays between requests.
- The `.pyw` extension runs without a console window on Windows
  (`pythonw.exe`). On Linux/macOS it behaves like a normal `.py` script.

---

## Troubleshooting

| Problem | Fix |
|---|---|
| `customtkinter` not found | `pip install customtkinter` |
| ChromeDriver version mismatch (e.g. "supports Chrome 151, current is 150") | The app now auto-detects your Chrome version and pins `version_main`. If it still fails, it falls back to Playwright automatically. |
| Chrome not detected | Install Google Chrome, or rely on the Playwright fallback (`playwright install chromium`) |
| `fake_useragent` errors | The app falls back to a fixed User-Agent automatically |
| **0 results / "NOT LOGGED IN"** | You did not provide valid cookies. Click **"How to get cookies?"** in the app and paste a fresh cookie string. |
| Cookies worked before but now 0 results | Your session expired — re-grab the cookie string from your browser. |
| Empty folder | Double-check the query spelling; toggle headless off to watch the browser. |
