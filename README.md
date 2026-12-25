# D5 Forum

[简体中文](README.zh-CN.md) · [Changelog](CHANGELOG.md)

An Agent Skill for searching D5 Render forums, reading replies and private messages, and drafting or posting feedback. Public browsing can run anonymously. Account actions use browser authorization, not a key pasted into chat.

- **Global Forum**: `https://forum.d5render.com` (`global`)
- **China Forum**: `https://forum.d5render.cn` (`cn`)

---

## 1. Installation

Use Windows with PowerShell or macOS with a desktop agent that can run local scripts. Install Python 3.10+ first. Public browsing requires internet access but no third-party Python packages. Browser authorization also requires `venv`, `pip`, `cryptography>=42`, and local port `127.0.0.1:17890`.

Copy **only [skills/d5-forum](skills/d5-forum)**, including `scripts` and `agents`, into one location below. Keep the folder name `d5-forum`. Do not nest a second copy inside it.

- Cursor: `~/.cursor/skills/d5-forum/SKILL.md`
- Claude Code: `~/.claude/skills/d5-forum/SKILL.md`
- Codex: `~/.agents/skills/d5-forum/SKILL.md`

`~` means your home directory (`%USERPROFILE%` on Windows). If upgrading, replace the old skill folder instead of leaving two versions installed. Start a new agent session and ask: **“Use d5-forum to show five latest public topics on D5 Global Forum without signing in.”**

Alternatively, with Node.js and the Skills CLI, run this from the extracted repository root:

```sh
npx skills add . --skill d5-forum -g
```

For a published GitHub copy, replace `OWNER/REPO` with the actual repository:

```sh
npx skills add OWNER/REPO --skill d5-forum -g
```

### Check the launcher locally

Run from the repository root. `--help` requires no account or network. For an installed copy, substitute the full path to the launcher. A draft or screenshot path is always relative to your working directory.

Windows PowerShell:

```powershell
& ".\skills\d5-forum\scripts\run.ps1" --help
```

macOS Terminal:

```sh
/bin/sh "./skills/d5-forum/scripts/run.sh" --help
```

If PowerShell blocks the script, follow your organization's policy. With an approved Python 3.10+ interpreter, the equivalent direct check is `py -3 -B ".\skills\d5-forum\scripts\d5_forum_tool.py" --help`.

---

## 2. First-time authorization

Skip this for anonymous browsing. If browser authorization needs `cryptography`, the agent asks permission to download it. After approval the script installs it into `%LOCALAPPDATA%\D5ForumCLI\venv` on Windows or `~/Library/Application Support/D5ForumCLI/venv` on macOS and continues the same authorization. It does not install into system Python.

If WorkBuddy only reports `missing_dependency`, you can explicitly ask it to repeat the same `connect` command with `--install-deps`, keeping the site and permissions unchanged. Do not start a second connection. If `dependency_setup_failed` appears, check the reported step before retrying.

In an interactive terminal, foreground `connect` asks `[y/N]` when needed. Detached and non-interactive commands never wait for keyboard input. To install dependencies without connecting, replace `--help` above with `setup`.

1. Tell your AI: **"Connect my D5 Global Forum account"** (or **"Connect my D5 China Forum account"**).
   - Default permission is **`read,write`** so you can both read and post feedback without re-authorizing later. Ask for **read-only** if you only want to browse.
2. Your default browser opens the official D5 Forum authorization page automatically.
3. Sign in with your own D5 Forum account, review the permissions, and click **Authorize**.
4. Close the confirmation tab and tell your AI **"Done"** — your Agent verifies the account and is ready to use.

Global and China credentials are stored separately using Windows DPAPI or macOS Keychain. Other applications running as the same OS user with appropriate access may reuse the connection. Never share callback URLs, keys or private messages. If port 17890 is busy, finish the first authorization before starting another.

---

## 3. Everyday Examples

- **Browse & Search**
  - *"Show me the 10 newest topics on D5 Global Forum."*
  - *"Search D5 Forum for VRAM crash workarounds and summarize the top solutions."*
  - *"Read topic 12345 on forum.d5render.com and summarize the replies."*
- **Check Replies & Private Messages**
  - *"Check if anyone replied to my posts or mentioned me on D5 Global Forum."*
  - *"Check my unread private messages on D5 Forum and summarize them."*
- **Submit Feedback & Screenshots**
  - *"Post this bug report to Get Help on D5 Global Forum with `error.png` from my Desktop — show me a preview first."*
- **Reply, Edit & Delete**
  - *"Reply to post #3 in topic 12345 with my GPU driver version."*
  - *"Delete the reply I just posted."*

**Before publishing**:
- Posts, replies, uploads, edits and deletions default to preview. The agent must show the target forum and exact changes, then obtain your confirmation. The CLI flag `--confirm` submits immediately; it does not prompt again.
- Deletions automatically fetch and display the target post's title, author, and excerpt for double-checking.
- If a post enters the forum moderation queue, the tool reports `pending_review` instead of falsely claiming it is published.

---

## 4. Disconnecting & Revoking Access

1. Tell your AI: **"Disconnect D5 Global Forum"** (or **"Disconnect D5 China Forum"**) to remove the local encrypted credential.
2. Also revoke the authorized application in your forum account security settings:
   - Global: `https://forum.d5render.com/my/preferences/security`
   - China: `https://forum.d5render.cn/my/preferences/security`

## 5. Testing and distribution

In a development virtual environment, install `PyYAML` and run `python -B -m unittest discover -s tests -v` from the repository root. Tests use temporary folders, a package-free setup fixture and mocked forum writes. They do not test real browser login or Keychain prompts.

Before release, verify authorization on each target desktop with a test account: connect read-only, restart the agent, check status, disconnect and revoke access on the forum.
