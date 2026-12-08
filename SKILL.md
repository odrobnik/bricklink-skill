---
name: bricklink
description: "BrickLink Store API CLI with OAuth 1.0 request signing: orders you sold or bought (details, items, messages, feedback), store inventory (list, create, update, delete lots), catalog items, part-outs, price guides, categories, colors, feedback and push notifications, plus printable HTML order and invoice pages. Every command prints BrickLink's JSON. Credentials (four OAuth values from BrickLink's API consumer page) are read from config.json in ~/.openclaw/bricklink/ or from env vars. Use when the user asks about their BrickLink store or orders, wants to look up a LEGO part, set or minifig in the BrickLink catalog or its prices, or wants to change store inventory or order status."
summary: "BrickLink Store API CLI: orders, inventory, catalog, price guide, feedback, invoices."
version: 1.5.0
homepage: https://github.com/odrobnik/bricklink-skill
compatibility: "Python 3.9+ (standard library only) and network access to api.bricklink.com. Works in OpenClaw, Claude Code, Codex and other agents that read SKILL.md."
permissions:
  - "network: api.bricklink.com (Store API v1); img.bricklink.com only for order-detail-html --inline-images"
  - "file_read: config.json and invoice-template.html in the config folder (~/.openclaw/bricklink/ by default, or BRICKLINK_SKILL_CONFIG_DIR, or ${OPENCLAW_STATE_DIR}/bricklink); a batch .json passed to create-inventory --file, inside the current folder or a temp folder"
  - "file_write: the HTML file written by order-detail-html and order-invoice-html (temp folder by default; --out must be inside the current folder or a temp folder)"
  - "env: BRICKLINK_CONSUMER_KEY, BRICKLINK_CONSUMER_SECRET, BRICKLINK_TOKEN_VALUE, BRICKLINK_TOKEN_SECRET, BRICKLINK_SKILL_CONFIG_DIR, OPENCLAW_STATE_DIR"
metadata:
  openclaw:
    emoji: "🧱"
    homepage: https://github.com/odrobnik/bricklink-skill
    requires:
      bins: ["python3"]
    primaryEnv: BRICKLINK_TOKEN_VALUE
    envVars:
      - name: BRICKLINK_CONSUMER_KEY
        required: false
        description: "OAuth consumer key (or consumer_key in config.json)."
      - name: BRICKLINK_CONSUMER_SECRET
        required: false
        description: "OAuth consumer secret (or consumer_secret in config.json)."
      - name: BRICKLINK_TOKEN_VALUE
        required: false
        description: "OAuth token value (or token_value in config.json)."
      - name: BRICKLINK_TOKEN_SECRET
        required: false
        description: "OAuth token secret (or token_secret in config.json)."
      - name: BRICKLINK_SKILL_CONFIG_DIR
        required: false
        description: "Folder for config.json and invoice-template.html (default ~/.openclaw/bricklink/)."
      - name: OPENCLAW_STATE_DIR
        required: false
        description: "OpenClaw's state folder; when set, the default config folder is ${OPENCLAW_STATE_DIR}/bricklink."
---

# BrickLink

Read and manage a BrickLink store through the BrickLink Store API v1: orders, inventory, catalog, price guide and feedback.

**Entry point:** `{baseDir}/scripts/bricklink.py` (Python 3 standard library only)

`{baseDir}` stands for this skill's folder, the one that contains this SKILL.md. Replace it with that folder's full path in every command, because commands run in the agent's workspace. In Claude Code the folder is `${CLAUDE_SKILL_DIR}`, which Claude Code fills in here; OpenClaw's agent resolves `{baseDir}` itself; other agents use the folder where they found this file.

## When to use

- The user asks about their BrickLink store or orders (sold or bought), wants to look up a LEGO part, set or minifig in the BrickLink catalog, its colors, part-out or price guide, or wants to add, change or remove store inventory.
- Not for buying on BrickLink (the API has no cart or checkout), and not for other marketplaces such as BrickOwl or Rebrickable.
- `get-*` commands only read. Every other command except the two HTML renderers changes the user's store; see "How to use it".

## Setup

See [SETUP.md](SETUP.md). The skill needs four OAuth values from BrickLink's API consumer page, read from `config.json` in the config folder (`~/.openclaw/bricklink/` by default, `${OPENCLAW_STATE_DIR}/bricklink` when OpenClaw's state folder is moved, or any folder named by `BRICKLINK_SKILL_CONFIG_DIR`). The `BRICKLINK_*` env vars override it. BrickLink binds each token to the IP addresses chosen when it was created, so a token works only from those addresses. Never print or share config.json.

## Commands

```bash
# Orders
python3 {baseDir}/scripts/bricklink.py get-orders [--direction in|out] [--status ...] [--include-status ...] [--exclude-status ...] [--filed true|false]
python3 {baseDir}/scripts/bricklink.py get-order <order_id>
python3 {baseDir}/scripts/bricklink.py get-order-items <order_id>
python3 {baseDir}/scripts/bricklink.py get-order-messages <order_id>
python3 {baseDir}/scripts/bricklink.py get-order-feedback <order_id>

# Feedback and notifications
python3 {baseDir}/scripts/bricklink.py get-feedback [--direction in|out]
python3 {baseDir}/scripts/bricklink.py get-feedback-item <feedback_id>
python3 {baseDir}/scripts/bricklink.py get-notifications

# Catalog
python3 {baseDir}/scripts/bricklink.py get-item <type> <no>
python3 {baseDir}/scripts/bricklink.py get-supersets <type> <no> [--color-id N]
python3 {baseDir}/scripts/bricklink.py get-subsets <type> <no> [--color-id N] [--box true|false] [--instruction true|false] [--break-minifigs true|false] [--break-subsets true|false]
python3 {baseDir}/scripts/bricklink.py get-price-guide <type> <no> [--color-id N] [--guide-type stock|sold] [--new-or-used N|U] [--country-code XX] [--region ...] [--currency-code XXX] [--vat N|Y|O]
python3 {baseDir}/scripts/bricklink.py get-known-colors <type> <no>
python3 {baseDir}/scripts/bricklink.py get-categories
python3 {baseDir}/scripts/bricklink.py get-category <category_id>
python3 {baseDir}/scripts/bricklink.py get-colors
python3 {baseDir}/scripts/bricklink.py get-color <color_id>

# Store inventory
python3 {baseDir}/scripts/bricklink.py get-inventories [--item-type ...] [--status ...] [--category-id ...] [--color-id ...] [--include-*/--exclude-* ...]
python3 {baseDir}/scripts/bricklink.py get-inventory <inventory_id>
python3 {baseDir}/scripts/bricklink.py create-inventory --item-type PART --item-no 3001 --color-id 11 --quantity 10 --unit-price 0.12 --new-or-used N [--description ... --remarks ... --is-stock-room true ...]
python3 {baseDir}/scripts/bricklink.py create-inventory --file lots.json
python3 {baseDir}/scripts/bricklink.py update-inventory <inventory_id> [--quantity N --unit-price ... --new-or-used N|U --remarks ...]
python3 {baseDir}/scripts/bricklink.py delete-inventory <inventory_id>

# Order changes (store orders only, see below)
python3 {baseDir}/scripts/bricklink.py update-order <order_id> [--remarks ...] [--is-filed true|false] [--shipping-date-shipped ISO] [--shipping-tracking-no ...] [--shipping-tracking-link ...] [--shipping-method-id N] [--cost-shipping ...] [--cost-insurance ...] [--cost-credit ...] [--cost-etc1 ...] [--cost-etc2 ...]
python3 {baseDir}/scripts/bricklink.py update-order-status <order_id> <status>
python3 {baseDir}/scripts/bricklink.py update-payment-status <order_id> <payment_status>
python3 {baseDir}/scripts/bricklink.py send-drive-thru <order_id> [--mail-me]
python3 {baseDir}/scripts/bricklink.py post-feedback --order-id N --rating 0|1|2 [--comment ...]
python3 {baseDir}/scripts/bricklink.py reply-feedback <feedback_id> --reply "..."

# HTML pages (print the path of the file written)
python3 {baseDir}/scripts/bricklink.py order-detail-html <order_id> [--out path.html] [--inline-images]
python3 {baseDir}/scripts/bricklink.py order-invoice-html <order_id> [--out path.html]
```

- `<type>` is `PART`, `SET`, `MINIFIG`, `BOOK`, `GEAR`, `CATALOG`, `INSTRUCTION`, `UNSORTED_LOT` or `ORIGINAL_BOX`. Sets carry their variant suffix: `75192-1`, not `75192`.
- `--direction`: for orders `in` (default) are orders the store **received** (you are the seller) and `out` are orders the user **placed** as a buyer. For feedback, `in` is feedback received and `out` feedback posted.
- Filters take comma-separated values and repeat: `--exclude-status purged,completed`, `--include-item-type part --include-item-type minifig`. The raw form (`--status`, `--item-type`, ...) is passed to BrickLink unchanged; a leading `-` excludes (`--status=-purged`).
- Order statuses: `PENDING`, `UPDATED`, `PROCESSING`, `READY`, `PAID`, `PACKED`, `SHIPPED`, `RECEIVED`, `COMPLETED`, `OCR`, `NPB`, `NPX`, `NRS`, `NSS`, `CANCELLED`, `PURGED`. Payment statuses: `None`, `Sent`, `Received`, `Clearing`, `Returned`, `Bounced`, `Completed`. Inventory statuses: `Y` available, `S`/`B`/`C` stockroom A/B/C, `N` unavailable, `R` reserved.
- `create-inventory --file` takes a JSON array of inventory objects (keys as in BrickLink's inventory resource: `item {type, no}`, `color_id`, `quantity`, `unit_price`, `new_or_used`, and optionally `completeness`, `description`, `remarks`, `bulk`, `is_retain`, `is_stock_room`, `stock_room_id`, `my_cost`, `sale_rate`, `tier_quantity1-3`, `tier_price1-3`). Unknown keys are refused. The file must be inside the current folder or a temp folder.

## Output

- **stdout carries one JSON document**: BrickLink's response, usually `{"meta": {...}, "data": ...}`. Pretty-printed, UTF-8. The HTML commands print only the path of the file they wrote.
- **Errors:** exit 1 and `{"error": {"code", "message", "description"}}` on stdout, plus a one-line message on stderr. For API errors `code` is BrickLink's status (e.g. `401`, `404`) and `message` its reason (e.g. `TOKEN_IP_MISMATCHED`, `RESOURCE_NOT_FOUND`), with BrickLink's full answer under `response`. Local errors use `missing_credentials`, `invalid_config`, `invalid_input`, `network_error`, `path_not_allowed`, `filesystem_error`. Usage errors exit 2.
- BrickLink often reports errors with HTTP 200; the script checks `meta.code`, so a zero exit means BrickLink accepted the request.

## How to use it

- **Only change the store when the user asked for that change.** Before `delete-inventory`, `update-order-status`, `update-payment-status`, `send-drive-thru` (emails the buyer), `post-feedback` (public, and the API cannot change or withdraw it) or a large `create-inventory --file`, show exactly what will happen and wait for a clear yes. There is no dry run and no undo: deleting a lot loses its price, remarks and stockroom settings.
- **Order changes work only on store orders** (`direction=in`, where the user is the seller). For purchases BrickLink answers 404; filing, archiving or changing a purchase has to be done on the BrickLink website.
- Look up before writing: `get-inventories` to find an `inventory_id`, `get-known-colors` for valid colors of a part, `get-colors` for color ids (`11` is Black, `5` Red, `1` White).
- Prices are strings in the store's currency (`"0.1200"`); the price guide answers in the currency asked for with `--currency-code`, else the user's.
- `get-orders` lists everything unless filtered; for current work use `--exclude-status purged,completed`, or `--filed false`.
- Feedback ratings: `0` praise, `1` neutral, `2` complaint.
- `get-subsets` parts out an item; `get-supersets` lists the sets that contain it.
- `order-detail-html` and `order-invoice-html` write to the temp folder unless `--out` is given; `order-invoice-html` takes its CSS from `invoice-template.html` in the config folder when there is one. The pages contain the buyer's name, address, email and phone: don't share them beyond what the user asked for.
- The API allows 5,000 requests a day per store. Avoid looping `get-*` over many items when one list call answers the question.

## Security and permissions

- **Network:** only `https://api.bricklink.com` (Store API v1), plus `https://img.bricklink.com` when `order-detail-html --inline-images` embeds item pictures.
- **Files:** reads `config.json` and `invoice-template.html` from the config folder and warns if config.json is readable by other users. Reads a batch `.json` and writes HTML only inside the current folder or a temp folder. Nothing else on disk.
- **Processes:** none. The script starts no other programs and downloads no code.
- **Declared scope:** the `permissions` list in the frontmatter states this same scope for reviewers and scanners. Hosts don't enforce it; it describes what the script does.

## References

- [references/orders-api.md](references/orders-api.md), [references/inventory-api.md](references/inventory-api.md), [references/catalog-api.md](references/catalog-api.md): the API endpoints and parameters used here.
