# AGENTS.md — SpoolVane

Zero-PII, zero-local-disk Antigravity plugin, MCP server, and Cloud Run video relay for streaming Google Photos videos to YouTube Studio as Private drafts.

## Core Engineering & Governance Rules (Mandatory)

- **Zero-PII Hygiene:** Never commit Personal Identifying Information (PII) in source code, comments, docs, test fixtures, screenshots/image metadata, build artifacts, or commit messages. This includes personal legal names, personal emails, street addresses, phone numbers, local OS usernames or home-directory paths, personal analytics/account IDs, or secrets/tokens.
- **Commit Identity:** Use a neutral contributor name and a GitHub `noreply` email (e.g. `Crispvane Labs Contributors <contributors@users.noreply.github.com>`).
- **Minimal Permissions & Dependencies:** Keep runtime dependencies minimal or zero where possible; request only the narrowest permissions required for the single stated purpose.
- **Security & CI Hygiene:** Pin third-party GitHub Actions to full commit SHAs, keep secrets out of version control, and never add telemetry or tracking.
- **Documentation Integrity:** Preserve existing comments, docstrings, and licence headers unrelated to your change.
- **Before Opening a PR:** Run the repository's verification commands below and confirm a clean `git status` with no untracked build/test artifacts.

## Commands

```bash
PYTHONPATH=server/src python3 -m unittest discover -s server/tests  # Runs Python stdlib test suite
```

## Repository-Specific Guidelines

- Keep `server/` zero-dependency Python (`dependencies = []` in `server/pyproject.toml`) and preserve zero-local-disk streaming behavior.
- Never commit OAuth client secrets, tokens, or generated `relay_config.json` files (keep file permissions `0600` for any local config).
- Clean up any temporary test artifacts before committing.
