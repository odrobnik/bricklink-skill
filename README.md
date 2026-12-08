# bricklink-skill

🧱 BrickLink Store API CLI with OAuth 1.0 request signing: orders, store inventory (read and write), catalog, part-outs, price guide, categories, colors, feedback, push notifications, and printable HTML order and invoice pages. Python 3 standard library only.

An agent skill for [OpenClaw](https://openclaw.ai) (published on ClawHub as `bricklink`), Claude Code, Codex and other agents that read `SKILL.md`.

## Install

Name the folder `bricklink`, the skill's `name`:

```bash
openclaw skills install @odrobnik/bricklink                                    # OpenClaw
git clone https://github.com/odrobnik/bricklink-skill ~/.claude/skills/bricklink  # Claude Code
git clone https://github.com/odrobnik/bricklink-skill ~/.agents/skills/bricklink  # Codex
```

Then add your BrickLink API credentials as described in [SETUP.md](SETUP.md); [.env.example](.env.example) lists the environment variables.

## Quick Start

```bash
# Credentials in ~/.openclaw/bricklink/config.json (or $BRICKLINK_SKILL_CONFIG_DIR), or the BRICKLINK_* env vars
python3 scripts/bricklink.py get-orders --exclude-status purged,completed
python3 scripts/bricklink.py get-order 12345678
python3 scripts/bricklink.py get-item PART 3001
python3 scripts/bricklink.py get-price-guide PART 3001 --color-id 11 --guide-type sold
python3 scripts/bricklink.py order-invoice-html 12345678      # prints the path of the HTML invoice
```

Every command prints BrickLink's JSON on stdout; errors exit 1 with `{"error": {...}}`. See [SKILL.md](SKILL.md) for all commands.

## Tests

```bash
python3 -m unittest discover tests   # offline: BrickLink is faked, no credentials needed
```

## Documentation

- [SKILL.md](SKILL.md) — agent-facing reference (commands, behavior, limitations)
- [SETUP.md](SETUP.md) — prerequisites, BrickLink API credentials, and where they are stored
- [ClawHub](https://clawhub.ai/odrobnik/bricklink) — install via ClawHub registry
