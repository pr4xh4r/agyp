<div align="center">

<img src="assets/logo.svg" width="170" alt="Antigravity Logo" />

# `agyp` — Antigravity Profiles Manager

**Never let a rate limit interrupt your flow.**  
Manage multiple Google Antigravity (`agy`) accounts seamlessly from a single lightweight terminal menu — on **Windows, Linux, and macOS**.

[![Version](https://img.shields.io/badge/version-2.0.0-orange?style=flat-square)](https://github.com/pr4xh4r/agyp)
[![Python](https://img.shields.io/badge/python-3.8+-blue?style=flat-square&logo=python&logoColor=white)](https://www.python.org/)
[![Windows](https://img.shields.io/badge/Windows-10%20%2F%2011-0EA5E9?style=flat-square&logo=windows&logoColor=white)](https://github.com/pr4xh4r/agyp)
[![Linux](https://img.shields.io/badge/linux-supported-green?style=flat-square&logo=linux&logoColor=white)](https://github.com/pr4xh4r/agyp)
[![macOS](https://img.shields.io/badge/macOS-supported-green?style=flat-square&logo=apple&logoColor=white)](https://github.com/pr4xh4r/agyp)
[![License](https://img.shields.io/badge/license-MIT-purple?style=flat-square)](LICENSE)

</div>

---

### The Problem
If you use Google Antigravity (`agy`) for daily coding, you've definitely run into this: you're right in the middle of building a feature, debugging a tricky bug, or iterating on a complex prompt, and suddenly — **you hit your 5-hour rolling limit or weekly quota.**

Normally, switching accounts is a headache:
1. You have to log out of `agy`.
2. Re-authenticate in your browser with a secondary Google account.
3. Deal with token conflicts and lost terminal state.
4. Repeat the whole dance again once the backup account runs low.

### The Solution: `agyp`
`agyp` lets you register as many backup Google accounts as you want. Each account lives in its own isolated profile with OS-encrypted credentials. When one profile runs low on quota, pop open `agyp` (or run `agyp p2`), switch accounts safely in one command, and keep coding without losing your flow.

---

## 🖥️ What It Looks Like

```text
       ▄▀▀▄       
      ▀▀▀▀▀▀      
     ▀▀▀▀▀▀▀▀     Antigravity Profiles  v2.0.0
    ▄▀▀    ▀▀▄         (CROSS-PLATFORM)
   ▄▀▀      ▀▀▄   

─────────────────────────────────────────────────────

 Select a profile to launch:  mode: Isolated (Incognito)

   p1   [work.lead@company.com]        G·5h: 100%   G·Wk: 100%   C·5h: 100%   C·Wk: 100%
   p2   [secondary.dev@gmail.com]      G·5h: 100%   G·Wk: 100%   C·5h: 100%   C·Wk:  50%
 ❯ p3   [personal.account@gmail.com]   G·5h: 100%   G·Wk: 100%   C·5h:  39%   C·Wk:  19%
   p4   [backup.testing@gmail.com]     G·5h:  97%   G·Wk: 100%   C·5h:   0%   C·Wk:   0%
   p5   [old.session@gmail.com]        [session expired — login on launch]
   + Add Profile
   ~ Rename Profile
   - Delete Profile
   ◆ Community
   ← Back
   ✕ Quit

 ↑/↓ or scroll to move · Enter or click to select
 ↻ p3 quota refreshes: C·5h in 3h 52m · C·Wk in 4d 11h
```

---

## ✨ Features

- **Cross-Platform (Windows 10/11, Linux & macOS)**: Native Windows support (`USERPROFILE`/`APPDATA`/`LOCALAPPDATA` isolation, `advapi32.dll` UTF-8 Credential Manager bridge for `go-keyring`, `msvcrt.locking`, Win32 Job Objects, and Windows Terminal / PowerShell / CMD Virtual Terminal TUI) alongside Linux and macOS.
- **Zero Dependencies**: 100% Python 3.8+ standard library. No `pip install` bloat required.
- **Live 4-Column Quota Tracking**: Shows **Gemini** (`G·5h` & `G·Wk`) and **Claude** (`C·5h` & `C·Wk`) side-by-side in the interactive TUI, `agyp list`, `agyp quota`, and `agyp info` — plus `--models` per-model breakdown and `--json` output.
- **Dynamic Refresh Timers**: Active countdown timers (`↻ p3 quota refreshes: C·5h in 3h 52m · C·Wk in 4d 11h`) update live in the TUI footer.
- **True Multi-Terminal & Multi-Account Concurrency**: Run any combination of accounts (`p1`, `p4`, `p5`) concurrently across separate terminals in **Isolated** mode (per-profile `AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1` file tokens, zero global keyring conflicts), or open the **same** profile across multiple terminals in **Unified** mode with clean reference-counted keyring handoff & crash recovery.
- **OS Keyring Storage + Headless Fallback**: Stores profile tokens in Windows Credential Manager, macOS Keychain, or Linux Secret Service (with `0600` restricted-file fallback on headless Linux), automatically migrating legacy `keyring_token.json` files.
- **Private / Incognito OAuth Launch**: Automatically opens Edge/Chrome/Brave/Firefox in private/incognito mode on Windows, macOS, and Linux for fresh profile sign-ins.
- **Two Launch Modes**:
  - **Isolated (Incognito)**: Separate home, file-isolated OAuth tokens, chat history, and cache per profile — runs multiple accounts concurrently while preserving your terminal `cwd`.
  - **Unified Mode**: Share conversation history in `~/.gemini` across terminals for the same active profile while swapping authentication tokens transactionally.
- **Backup, Diagnostics & Safe Execution**: Includes `agyp doctor`, non-secret `agyp backup` / `agyp restore`, secret-redacted `agyp logs`, and direct `shell=False` process spawning.

---

## ⚡ Quick Installation

### Windows 10 / 11 (PowerShell or CMD — no WSL or Admin required)
```powershell
git clone https://github.com/pr4xh4r/agyp
cd agyp
powershell -ExecutionPolicy Bypass -File install.ps1
```
*(Or run `install.bat` from Command Prompt, or `pipx install .` / `pip install .`)*

### Linux
```bash
git clone https://github.com/pr4xh4r/agyp
cd agyp
bash install.sh
```

### macOS
```bash
git clone https://github.com/pr4xh4r/agyp
cd agyp
bash install_mac.sh
```

> **Note:** If `agyp` is not recognized after install on Linux/macOS, ensure `~/.local/bin` is in your `PATH`:
> ```bash
> export PATH="$HOME/.local/bin:$PATH"
> ```

---

## 🚀 How to Use

### 1. Interactive TUI (1-Step Launch)
```bash
agyp
```
Opens straight into your profile list with live 4-column quotas and reset countdowns (remembering your last launch mode). Press **Tab** to toggle **Isolated** ↔ **Unified** inline, **Ctrl+R** / **F5** to refresh live quotas, **↑**/**↓** (with viewport scrolling on short terminals) to browse, and **Enter** (or click) to launch Antigravity.

### 2. Direct & Auto-Quota Launch from Terminal
```bash
# Auto-pick the authenticated profile with the highest remaining quota
agyp next

# Pick the best profile for Claude or Gemini specifically (with dry-run preview)
agyp next --claude
agyp next --gemini --dry-run

# Launch a specific profile directly (preserves your current working directory)
agyp p2

# Launch with extra flags passed safely to agy
agyp p2 --model gemini-3.8-flash-high

# Launch with an explicit prompt (quotes & special characters preserved)
agyp p3 -p "Explain how asyncio tasks work in Python"

# Launch in unified mode
agyp switch p2 --mode unified -- --model gemini-3.8-flash-high
```

---

## 📖 Command Reference

Global flags (before or after subcommands): `--plain`, `--no-color`, `--json`.

| Command | What it does |
| :--- | :--- |
| `agyp` | Opens the 1-step interactive visual manager (`Tab` toggles mode, `Ctrl+R`/`F5` refreshes quotas) |
| `agyp next [--claude\|--gemini] [--dry-run]` | Auto-picks & launches the highest-quota authenticated profile (`auto` alias) |
| `agyp <profile> [args...]` | Launches a profile directly in isolated mode (`cwd` preserved) |
| `agyp switch <profile> [--mode m]` | Switch profile with explicit mode (`--` forwards extra `agy` flags) |
| `agyp list [--refresh] [--cached]` | Displays all profiles with 4-column quotas and duplicate alerts |
| `agyp quota [--models] [--refresh]` | 4-column quota table & reset countdowns (`limits`, `usage` aliases) |
| `agyp info <profile> [--models]` | Detailed profile metadata, quotas, API diagnostics, and disk usage |
| `agyp add <profile>` | Creates a new isolated profile |
| `agyp login <profile> [--email e] [--force]` | Isolated OAuth sign-in with email verification |
| `agyp rename <old> <new>` | Renames a profile and migrates its credentials |
| `agyp duplicate <src> <dst>` | Clones profile config/workspace (auth tokens stripped cleanly) |
| `agyp delete <profile> [--yes]` | Deletes profile directory and saved credentials |
| `agyp reset-auth <profile>` | Wipes saved tokens for a fresh Google sign-in (`logout` alias) |
| `agyp use <profile>` | Marks active profile without launching `agy` |
| `agyp status` | Shows selected profile, active lock/session, and keyring backend |
| `agyp doctor` | Checks OS, Python, `agy` binary, keyring, permissions, and locks |
| `agyp backup <profile>` | Creates a non-secret zip backup under `~/agyp-profiles/.backups/` |
| `agyp restore <profile> [--archive p]` | Restores profile state from a backup archive |
| `agyp config [show\|get\|set]` | View or update `agy_path`, `default_mode`, `quota_cache_ttl`, `auto_sync_interval` |
| `agyp where` / `agyp logs` | Prints resolved paths or secret-redacted `agyp.log` entries |
| `agyp --version` / `agyp --help` | Shows version or command reference |

---

## 🔒 Isolated vs. Unified Mode

### 1. Isolated Mode (Incognito) — Recommended
Each profile gets its own home directory under `~/agyp-profiles/<name>/` (`%USERPROFILE%\agyp-profiles\<name>\` on Windows):
- Isolates `HOME` and `XDG_*` on Linux/macOS, and `USERPROFILE`, `HOME`, `APPDATA`, and `LOCALAPPDATA` on Windows.
- Keeps your terminal's working directory (`cwd`) unchanged so `agy` runs right in your project folder.
- Zero chance of chats or tokens leaking between work, personal, and client accounts.

### 2. Unified Mode
Shares your global Antigravity workspace history while swapping authentication tokens transactionally.

---

## 🛠️ Frequently Asked Questions

<details>
<summary><b>Does agyp store my passwords?</b></summary>
No. <code>agyp</code> never sees your Google password. It manages OAuth2 tokens stored in your OS Credential Manager / Keychain / Secret Service (falling back to <code>0600</code> restricted files on headless Linux without a keyring daemon).
</details>

<details>
<summary><b>Where are my profiles saved?</b></summary>
Profile directories and metadata are kept locally under <code>~/agyp-profiles/</code> on Linux/macOS and <code>%USERPROFILE%\agyp-profiles\</code> on Windows (override with <code>AGYP_PROFILES_DIR</code>).
</details>

<details>
<summary><b>How does quota fetching work?</b></summary>
<code>agyp</code> queries Google's Cloud Code endpoints (<code>fetchAvailableModels</code> and <code>retrieveUserQuotaSummary</code>) using your profile's OAuth tokens, auto-refreshing expired access tokens across all OAuth client pairs found in <code>agy</code>. Requests are cached in memory and metadata so navigation stays instant.
</details>

<details>
<summary><b>What does "[session expired — login on launch]" mean?</b></summary>
Google OAuth refresh tokens occasionally expire or get revoked. <code>agyp</code> flags this immediately instead of showing stale numbers as live. Launch the profile (or run <code>agyp login &lt;name&gt;</code>) to re-authenticate cleanly.
</details>

---

## 👥 Community & Support

`agyp` is built by **[pr4xh4r](https://github.com/pr4xh4r)** and supported by the **[Build x](https://x.com/buildx_main)** developer community.

- **X (Twitter)**: [@buildx_main](https://x.com/buildx_main)
- **Discord**: [Join our Discord](https://discord.gg/ShZRBUZ7AX)
- **Telegram**: [t.me/buildx_main](https://t.me/buildx_main)
- **Reddit**: [r/buildx_main](https://reddit.com/r/buildx_main)

---

## 📄 License

Distributed under the **MIT License**. See [LICENSE](LICENSE) for details.
