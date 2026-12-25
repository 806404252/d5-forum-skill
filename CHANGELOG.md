# Changelog

## 1.0.0 — Unreleased

- Install `skills/d5-forum/` instead of the repository root. Existing desktop credential locations are unchanged.
- Added Windows PowerShell and macOS shell launchers that check Python 3.10+, preserve project-relative paths and reuse a dedicated virtual environment.
- Browser authorization can now install missing dependencies with explicit consent and continue without changing the target or permissions. Standalone `setup` is still available.
- Updated Skill metadata, command examples and installation instructions in English and Simplified Chinese.
- Added offline tests and a Windows/macOS GitHub Actions workflow. Live account authorization still requires desktop verification.
