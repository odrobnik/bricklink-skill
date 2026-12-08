# BrickLink Setup

## Prerequisites

- Python 3.9 or later (standard library only, no pip dependencies)
- A BrickLink account with a store (catalog and price-guide lookups work without one; orders and inventory need it)

## Install

The skill is a single folder. Name it `bricklink`, the skill's `name`, wherever it goes:

| Agent | Where the folder goes |
|---|---|
| OpenClaw | `openclaw skills install @odrobnik/bricklink` (from ClawHub, into `<workspace>/skills/bricklink`) |
| Claude Code | `~/.claude/skills/bricklink/`, or `.claude/skills/` inside a project |
| Codex | `~/.agents/skills/bricklink/`, or `.agents/skills/` inside a repository (OpenClaw reads these folders too) |
| Other agents | their skills folder, under the same name |

From GitHub, for example for Claude Code:

```bash
git clone https://github.com/odrobnik/bricklink-skill ~/.claude/skills/bricklink
```

The commands in SKILL.md start with `{baseDir}/`, meaning this folder; agents put in its full path. The examples below run from inside the folder.

## Get API Credentials

1. Sign in on bricklink.com and open **My BrickLink → Account → API** (<https://www.bricklink.com/v2/api/register_consumer.page>).
2. Register as an API consumer if you haven't, then add an **access token**.
3. Enter the IP address(es) the token may be used from. BrickLink refuses requests from any other address with `TOKEN_IP_MISMATCHED`, so use the public IP of the machine the agent runs on (for a cloud agent, its outbound IP). `0.0.0.0` allows any address; use it only if you accept that risk.
4. Copy the four values: **Consumer Key**, **Consumer Secret**, **Token Value**, **Token Secret**.

## Where Credentials Live

Nothing is stored inside the skill folder. The config folder is:

1. `$BRICKLINK_SKILL_CONFIG_DIR`, if set
2. otherwise `$OPENCLAW_STATE_DIR/bricklink`, if OpenClaw's state folder has been moved. An existing `~/.openclaw/bricklink/` keeps being used until you move its files there.
3. otherwise `~/.openclaw/bricklink/`

The default works with every agent, not only OpenClaw. On OpenClaw, keep it: OpenClaw's backups and its Docker setup preserve `~/.openclaw`.

| What | File in the config folder |
|---|---|
| OAuth credentials | `config.json`, or env vars (env vars win, value by value) |
| Optional invoice styling | `invoice-template.html` (its `<style>` block is used by `order-invoice-html`) |

`config.json`:

```json
{
  "oauth": {
    "consumer_key": "YOUR_CONSUMER_KEY",
    "consumer_secret": "YOUR_CONSUMER_SECRET",
    "token_value": "YOUR_TOKEN_VALUE",
    "token_secret": "YOUR_TOKEN_SECRET"
  }
}
```

The keys may also sit at the top level, without `"oauth"`. Keep the file private to your account:

```bash
mkdir -p ~/.openclaw/bricklink && chmod 700 ~/.openclaw/bricklink
chmod 600 ~/.openclaw/bricklink/config.json
```

The script warns when other users can read it.

### Moving From an Older Version

Before 1.5.0 the files lived in the OpenClaw workspace, in `<workspace>/bricklink/` (for example `~/clawd/bricklink/`). That folder is still read as long as the new config folder has neither file, so nothing breaks. To move:

```bash
mkdir -p ~/.openclaw/bricklink && chmod 700 ~/.openclaw/bricklink
mv ~/clawd/bricklink/config.json ~/clawd/bricklink/invoice-template.html ~/.openclaw/bricklink/
```

### Environment Variables

Env vars override config.json values. [.env.example](.env.example) lists them; the script reads the environment, not that file.

| Variable | Description |
|---|---|
| `BRICKLINK_CONSUMER_KEY` | OAuth consumer key |
| `BRICKLINK_CONSUMER_SECRET` | OAuth consumer secret |
| `BRICKLINK_TOKEN_VALUE` | OAuth token value |
| `BRICKLINK_TOKEN_SECRET` | OAuth token secret |
| `BRICKLINK_SKILL_CONFIG_DIR` | Optional: a different config folder |
| `OPENCLAW_STATE_DIR` | Optional: OpenClaw's state folder, if moved; the default config folder follows it |

### OpenClaw Only

- The env vars are optional, so OpenClaw shows the skill as ready with config.json alone. To pass credentials through OpenClaw instead, set them under `skills.entries.bricklink.env` in `openclaw.json`. If OpenClaw's secret filter holds back the `*_SECRET` values there, keep them in config.json.
- In OpenClaw's Docker sandbox, commands run with `HOME` set to the sandbox workspace and don't receive `skills.entries` keys. Put `config.json` in `.openclaw/bricklink/` inside that workspace, or point `BRICKLINK_SKILL_CONFIG_DIR` somewhere else.

## Check It Works

```bash
python3 scripts/bricklink.py get-color 11          # {"meta": {"code": 200, ...}, "data": {"color_name": "Black", ...}}
python3 scripts/bricklink.py get-orders --exclude-status purged,completed
```

`TOKEN_IP_MISMATCHED` means the request came from an address the token doesn't allow: add it on BrickLink's API page. `SIGNATURE_INVALID` usually means a value was copied incompletely.

## Files Read and Written

- `create-inventory --file` reads a `.json` file only from the current folder or a temp folder.
- `order-detail-html` and `order-invoice-html` write to the temp folder (`/tmp` on macOS and Linux) unless `--out` names a path inside the current folder or a temp folder.

## Tests

```bash
python3 -m unittest discover tests   # offline: BrickLink is faked, no credentials needed
```
