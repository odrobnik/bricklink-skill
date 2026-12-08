#!/usr/bin/env python3
"""BrickLink Store API CLI with OAuth 1.0 request signing.

Prints BrickLink's JSON response on stdout. On failure it prints one JSON document
{"error": {"code", "message", "description"}} on stdout, a short message on stderr,
and exits 1 (2 for usage errors).

Credentials come from config.json in the config folder ($BRICKLINK_SKILL_CONFIG_DIR,
else $OPENCLAW_STATE_DIR/bricklink, else ~/.openclaw/bricklink); the BRICKLINK_* env
vars override it. Python 3.9+ standard library only.
"""
from __future__ import annotations

import argparse
import base64
import datetime as _dt
import hashlib
import hmac
import json
import os
import secrets
import signal
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional
import html as _html


VERSION = "1.5.0"
API_BASE_DEFAULT = "https://api.bricklink.com/api/store/v1"
USER_AGENT = f"bricklink-skill/{VERSION}"

# Files the skill keeps in its config folder.
CONFIG_FILE_NAME = "config.json"
INVOICE_TEMPLATE_NAME = "invoice-template.html"


class CliError(Exception):
    """A failure reported as {"error": {...}} on stdout and exit status 1."""

    def __init__(self, message: str, code: Any = "error", description: str = "", response: Any = None):
        super().__init__(message)
        self.message = message
        self.code = code
        self.description = description
        self.response = response

    def to_json(self) -> dict:
        err: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.description:
            err["description"] = self.description
        out: dict[str, Any] = {"error": err}
        if self.response is not None:
            out["response"] = self.response
        return out


# ------------------------- folders -------------------------

def _env(name: str) -> Optional[str]:
    v = os.environ.get(name)
    if v is None:
        return None
    v = v.strip()
    return v or None


def _has_skill_files(folder: Path) -> bool:
    return (folder / CONFIG_FILE_NAME).is_file() or (folder / INVOICE_TEMPLATE_NAME).is_file()


def _legacy_dirs() -> list[Path]:
    """Folders used before 1.5.0, when config lived in the OpenClaw workspace (<workspace>/bricklink)."""
    roots: list[Path] = []
    for name in ("BRICKLINK_WORKSPACE", "OPENCLAW_WORKSPACE"):
        v = _env(name)
        if v:
            roots.append(Path(v).expanduser())
    # The workspace holds a skills/ folder: OpenClaw runs commands inside it, and the
    # skill itself is usually installed in <workspace>/skills/bricklink.
    pwd = _env("PWD")
    script = Path(__file__).absolute().parent
    for start in (Path(pwd) if pwd else Path.cwd(), script, script.resolve()):
        d = start
        for _ in range(6):
            if (d / "skills").is_dir() and (d / "bricklink").is_dir():
                roots.append(d)
                break
            if d.parent == d:
                break
            d = d.parent
    home = Path.home()
    roots += [home / "clawd", home / ".openclaw" / "workspace"]
    return [r / "bricklink" for r in roots]


def _config_dir() -> Path:
    """Where config.json and invoice-template.html live.

    1. $BRICKLINK_SKILL_CONFIG_DIR, if set
    2. $OPENCLAW_STATE_DIR/bricklink, if set and it holds the files
    3. ~/.openclaw/bricklink, if it holds the files
    4. the pre-1.5.0 workspace folder (<workspace>/bricklink), until its files move
    5. otherwise $OPENCLAW_STATE_DIR/bricklink if set, else ~/.openclaw/bricklink
    """
    custom = _env("BRICKLINK_SKILL_CONFIG_DIR")
    if custom:
        return Path(custom).expanduser()
    default = Path.home() / ".openclaw" / "bricklink"
    state = _env("OPENCLAW_STATE_DIR")
    moved = Path(state).expanduser() / "bricklink" if state else None
    if moved is not None and _has_skill_files(moved):
        return moved
    if _has_skill_files(default):
        return default
    for legacy in _legacy_dirs():
        if _has_skill_files(legacy):
            return legacy
    return moved if moved is not None else default


def _temp_dir() -> Path:
    return Path("/tmp") if os.name == "posix" and Path("/tmp").is_dir() else Path(tempfile.gettempdir())


def _allowed_file_roots() -> list[Path]:
    """Files may be read (--file) and written (--out) only under these folders."""
    roots: list[Path] = []
    pwd = _env("PWD")
    roots.append(Path(pwd) if pwd else Path.cwd())
    roots.append(Path.cwd())
    ws = _env("OPENCLAW_WORKSPACE")
    if ws:
        roots.append(Path(ws).expanduser())
    roots.append(_temp_dir())
    roots.append(Path(tempfile.gettempdir()))
    seen: list[Path] = []
    for r in roots:
        rr = r.resolve()
        if rr not in seen and rr != Path(rr.anchor):  # never allow the whole disk
            seen.append(rr)
    return seen


def _inside(p: Path, root: Path) -> bool:
    return p == root or root in p.parents


def _safe_path(raw: str, purpose: str) -> Path:
    p = Path(raw).expanduser().resolve()
    roots = _allowed_file_roots()
    if any(_inside(p, r) for r in roots):
        return p
    raise CliError(
        f"Refusing to {purpose} '{raw}': it must be inside the current folder or a temp folder",
        "path_not_allowed",
        "Allowed: " + ", ".join(str(r) for r in roots),
    )

# Quiet broken pipe behavior when piping to `head` etc.
try:
    signal.signal(signal.SIGPIPE, signal.SIG_DFL)
except Exception:
    pass


# ------------------------- oauth helpers -------------------------

def _pct(s: Any) -> str:
    """RFC3986 percent-encode (OAuth 1.0)."""
    return urllib.parse.quote(str(s), safe="~-._")


def _nonce(n: int = 16) -> str:
    alphabet = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
    return "".join(secrets.choice(alphabet) for _ in range(n))


def _normalize_base_url(url: str) -> str:
    """OAuth base string URI (scheme://host[:port]/path) without query/fragment."""
    u = urllib.parse.urlsplit(url)
    scheme = u.scheme.lower()
    host = (u.hostname or "").lower()
    port = u.port

    # Only include port if non-default
    include_port = port and not ((scheme == "http" and port == 80) or (scheme == "https" and port == 443))
    netloc = host
    if include_port:
        netloc = f"{host}:{port}"

    path = u.path or "/"
    return f"{scheme}://{netloc}{path}"


def _parse_query_params(url: str) -> list[tuple[str, str]]:
    u = urllib.parse.urlsplit(url)
    pairs = urllib.parse.parse_qsl(u.query, keep_blank_values=True)
    return [(str(k), str(v)) for k, v in pairs]


def _oauth_signature(
    method: str,
    url: str,
    query_params: list[tuple[str, str]],
    oauth_params: dict[str, str],
    consumer_secret: str,
    token_secret: str,
) -> str:
    # OAuth parameter normalization includes BOTH query params and oauth params
    all_params: list[tuple[str, str]] = []
    all_params.extend(query_params)
    all_params.extend([(k, v) for k, v in oauth_params.items() if k != "oauth_signature"])

    # Percent-encode keys/values, sort
    enc = [(_pct(k), _pct(v)) for k, v in all_params]
    enc.sort(key=lambda kv: (kv[0], kv[1]))

    param_str = "&".join([f"{k}={v}" for k, v in enc])
    base_elems = [
        method.upper(),
        _pct(_normalize_base_url(url)),
        _pct(param_str),
    ]
    base_string = "&".join(base_elems)

    key = f"{_pct(consumer_secret)}&{_pct(token_secret)}"
    digest = hmac.new(key.encode("utf-8"), base_string.encode("utf-8"), hashlib.sha1).digest()
    return base64.b64encode(digest).decode("ascii")


def _auth_header(oauth_params: dict[str, str]) -> str:
    # Authorization: OAuth key="value", ... (values are percent-encoded)
    items = []
    for k in sorted(oauth_params.keys()):
        if not k.startswith("oauth_"):
            continue
        items.append(f'{_pct(k)}="{_pct(oauth_params[k])}"')
    return "OAuth " + ", ".join(items)


# ------------------------- config -------------------------

@dataclass
class Creds:
    consumer_key: str
    consumer_secret: str
    token_value: str
    token_secret: str


_CRED_FIELDS = (
    # (field, env var, accepted config.json keys)
    ("consumer_key", "BRICKLINK_CONSUMER_KEY", ("consumer_key", "consumerKey")),
    ("consumer_secret", "BRICKLINK_CONSUMER_SECRET", ("consumer_secret", "consumerSecret")),
    ("token_value", "BRICKLINK_TOKEN_VALUE", ("token_value", "tokenValue")),
    ("token_secret", "BRICKLINK_TOKEN_SECRET", ("token_secret", "tokenSecret")),
)


def _read_config(path: Path) -> dict[str, str]:
    """The credentials found in config.json (flat or nested under "oauth"); {} if there is none."""
    if not path.is_file():
        return {}
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as e:
        raise CliError(f"Cannot read {path}: {e}", "invalid_config")
    if not isinstance(obj, dict):
        raise CliError(f"{path} must contain a JSON object", "invalid_config")
    if os.name == "posix":
        try:
            if path.stat().st_mode & 0o077:
                print(f"Warning: {path} can be read by other users; run: chmod 600 '{path}'", file=sys.stderr)
        except OSError:
            pass
    src = obj.get("oauth") if isinstance(obj.get("oauth"), dict) else obj
    found: dict[str, str] = {}
    for field, _env_name, keys in _CRED_FIELDS:
        for k in keys:
            v = src.get(k)
            if isinstance(v, str) and v.strip():
                found[field] = v.strip()
                break
    return found


def load_creds(args=None) -> Creds:
    """Env vars win over config.json, field by field."""
    config_file = _config_dir() / CONFIG_FILE_NAME
    values = _read_config(config_file)
    for field, env_name, _keys in _CRED_FIELDS:
        v = _env(env_name)
        if v:
            values[field] = v
    missing = [env_name for field, env_name, _keys in _CRED_FIELDS if not values.get(field)]
    if missing:
        raise CliError(
            "Missing BrickLink credentials: " + ", ".join(missing),
            "missing_credentials",
            f"Put them in {config_file} or set the env vars (see SETUP.md).",
        )
    return Creds(**values)


# ------------------------- http -------------------------

def api_call(
    creds: Creds,
    method: str,
    url: str,
    *,
    body_json: Any | None = None,
    extra_headers: dict[str, str] | None = None,
    timeout: int = 30,
) -> Any:
    method_u = method.upper()

    query_params = _parse_query_params(url)

    oauth_params: dict[str, str] = {
        "oauth_consumer_key": creds.consumer_key,
        "oauth_token": creds.token_value,
        "oauth_nonce": _nonce(),
        "oauth_timestamp": str(int(time.time())),
        "oauth_signature_method": "HMAC-SHA1",
        "oauth_version": "1.0",
    }

    sig = _oauth_signature(method_u, url, query_params, oauth_params, creds.consumer_secret, creds.token_secret)
    oauth_params["oauth_signature"] = sig

    headers = {
        "Accept": "application/json",
        "Authorization": _auth_header(oauth_params),
        "User-Agent": USER_AGENT,
    }
    if extra_headers:
        headers.update(extra_headers)

    data = None
    if body_json is not None:
        data = json.dumps(body_json).encode("utf-8")
        headers["Content-Type"] = "application/json"

    req = urllib.request.Request(url, data=data, headers=headers, method=method_u)

    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            ct = resp.headers.get("Content-Type", "")
    except urllib.error.HTTPError as e:
        raw = e.read() if hasattr(e, "read") else b""
        try:
            payload = json.loads(raw.decode("utf-8", errors="ignore")) if raw else None
        except ValueError:
            payload = {"raw": raw.decode("utf-8", errors="ignore")}
        _raise_for_meta(payload, http_status=e.code, reason=str(e.reason))
        raise CliError(f"HTTP {e.code}: {e.reason}", e.code, response=payload)
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        reason = getattr(e, "reason", e)
        raise CliError(f"Cannot reach BrickLink: {reason}", "network_error")

    if b"" == raw:
        return None

    # BrickLink returns JSON
    try:
        payload = json.loads(raw.decode("utf-8"))
    except ValueError:
        return {"contentType": ct, "raw": raw.decode("utf-8", errors="ignore")}

    # BrickLink often answers errors with HTTP 200 and the real status in meta.code.
    _raise_for_meta(payload)
    return payload


def _raise_for_meta(payload: Any, http_status: Optional[int] = None, reason: str = "") -> None:
    """Raise CliError when BrickLink's meta.code (or the HTTP status) is not 2xx."""
    meta = payload.get("meta") if isinstance(payload, dict) else None
    code: Any = None
    if isinstance(meta, dict):
        code = meta.get("code")
    if code is None:
        code = http_status
    try:
        ok = code is None or 200 <= int(code) < 300
    except (TypeError, ValueError):
        ok = False
    if ok:
        return
    message = str((meta or {}).get("message") or reason or "BrickLink API error")
    description = str((meta or {}).get("description") or "")
    raise CliError(message, code, description, response=payload)


# ------------------------- rendering -------------------------

def _money(amount: Any, currency: str | None) -> str:
    if amount is None:
        return ""
    s = str(amount)
    cur = (currency or "").strip()
    if cur:
        return f"{cur} {s}"
    return s


def _unescape_entities(s: Any) -> str:
    # BrickLink sometimes returns HTML entities inside fields (e.g. "&#40;" for "(")
    return _html.unescape("" if s is None else str(s))


def _html_escape(s: Any) -> str:
    # Always unescape first, then escape for HTML output
    s2 = _unescape_entities(s)
    return (
        s2
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _item_image_url(item_type: str, item_no: str, color_id: int | None) -> str | None:
    t = (item_type or "").upper()
    no = (item_no or "").strip()
    if not no:
        return None
    # This matches the classic BrickLink image pattern used by orderDetail.asp
    if t == "PART" and color_id:
        return f"https://img.bricklink.com/P/{int(color_id)}/{urllib.parse.quote(no)}.jpg"
    if t == "PART":
        return f"https://img.bricklink.com/P/0/{urllib.parse.quote(no)}.jpg"
    if t == "MINIFIG":
        return f"https://img.bricklink.com/M/{urllib.parse.quote(no)}.jpg"
    if t == "SET":
        return f"https://img.bricklink.com/S/{urllib.parse.quote(no)}.jpg"
    # Fallback
    return None


def _fetch_data_uri(url: str) -> str | None:
    try:
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=20) as r:
            data = r.read()
            ct = r.headers.get("Content-Type", "image/jpeg").split(";")[0].strip() or "image/jpeg"
        b64 = base64.b64encode(data).decode("ascii")
        return f"data:{ct};base64,{b64}"
    except Exception:
        return None


def _invoice_template_css() -> str:
    """Extract CSS from invoice-template.html in the config folder, falling back to built-in styles."""
    template_path = _config_dir() / INVOICE_TEMPLATE_NAME
    fallback = """
        body { font-family: -apple-system, BlinkMacSystemFont, \"Segoe UI\", Roboto, \"Helvetica Neue\", Arial, sans-serif; line-height: 1.4; color: #333; background: #f5f5f5; padding: 20px; }
        .invoice { max-width: 800px; margin: 0 auto; background: white; padding: 40px; box-shadow: 0 2px 10px rgba(0,0,0,0.1); border-radius: 8px; }
        .header { display: flex; justify-content: space-between; align-items: start; margin-bottom: 30px; padding-bottom: 20px; border-bottom: 3px solid #2563eb; }
        .store-info h1 { font-size: 26px; color: #2563eb; margin-bottom: 4px; }
        .store-info p, .invoice-info p, .footer, .part-number, .thank-you p, .address-block p { color: #666; }
        .invoice-info { text-align: right; }
        .order-number { font-weight: 600; color: #2563eb; }
        .addresses { display: grid; grid-template-columns: 1fr 1fr; gap: 30px; margin-bottom: 30px; }
        .address-block h3, .items-table th { font-size: 11px; text-transform: uppercase; letter-spacing: 0.4px; color: #999; }
        .items-table { width: 100%; margin-bottom: 25px; border-collapse: collapse; }
        .items-table th, .items-table td { padding: 8px; border-bottom: 1px solid #e5e7eb; }
        .items-table th.right, .items-table td.right, .totals td:last-child { text-align: right; }
        .condition { display: inline-block; padding: 2px 8px; background: #dbeafe; color: #1e40af; border-radius: 4px; font-size: 11px; font-weight: 600; }
        .totals { margin-left: auto; width: 300px; }
        .totals table { width: 100%; border-collapse: collapse; }
        .totals td { padding: 8px 0; border-bottom: 1px solid #e5e7eb; }
        .totals .total-row { font-size: 18px; color: #2563eb; border-top: 2px solid #2563eb; border-bottom: 2px solid #2563eb; }
        .totals .total-row td { padding: 12px 0; }
        .thank-you { margin-top: 30px; padding: 20px; background: #f0f9ff; border-left: 4px solid #2563eb; border-radius: 4px; }
        .footer { margin-top: 25px; padding-top: 20px; border-top: 1px solid #e5e7eb; text-align: center; font-size: 11px; }
        @page { size: A4; margin: 15mm; }
    """

    try:
        raw = template_path.read_text(encoding="utf-8")
        start = raw.index("<style>") + len("<style>")
        end = raw.index("</style>", start)
        css = raw[start:end].strip()
        return css or fallback
    except Exception:
        return fallback



def render_order_detail_html(order: dict, batches: list[list[dict]], inline_images: bool = False) -> str:
    """Render a compact HTML view similar to orderDetail.asp.html.

    Includes:
    - Purchaser name/address/email/phone
    - Items table: Qty, Picture, Part #, Part Name, Comment

    If inline_images=True, images are embedded as data: URIs (works in sandboxed HTML viewers).
    """
    oid = order.get("order_id")
    status = order.get("status")
    buyer_username = order.get("buyer_name")
    buyer_email = order.get("buyer_email")
    seller = order.get("seller_name")
    store = order.get("store_name")
    date_ordered = order.get("date_ordered")

    payment = order.get("payment") if isinstance(order.get("payment"), dict) else {}
    cost = order.get("disp_cost") if isinstance(order.get("disp_cost"), dict) else (order.get("cost") if isinstance(order.get("cost"), dict) else {})

    shipping = order.get("shipping") if isinstance(order.get("shipping"), dict) else {}
    ship_addr = shipping.get("address") if isinstance(shipping.get("address"), dict) else {}
    ship_name = ship_addr.get("name") if isinstance(ship_addr.get("name"), dict) else {}

    buyer_full_name = ship_name.get("full") or buyer_username
    buyer_phone = ship_addr.get("phone_number")

    addr_lines = []
    for k in ("address1", "address2"):
        v = ship_addr.get(k)
        if isinstance(v, str) and v.strip():
            addr_lines.append(v.strip())
    city = ship_addr.get("city")
    postal = ship_addr.get("postal_code")
    state = ship_addr.get("state")
    country = ship_addr.get("country_code")

    city_line_parts = []
    if postal: city_line_parts.append(str(postal))
    if city: city_line_parts.append(str(city))
    if state: city_line_parts.append(str(state))
    if country: city_line_parts.append(str(country))
    if city_line_parts:
        addr_lines.append(" ".join(city_line_parts))

    cur = cost.get("currency_code") or payment.get("currency_code")

    # Flatten items
    flat_items: list[dict] = []
    for b in batches:
        for it in b:
            if isinstance(it, dict):
                flat_items.append(it)

    # Totals
    total_qty = 0
    for it in flat_items:
        try:
            total_qty += int(it.get("quantity") or 0)
        except Exception:
            pass

    rows = []
    for it in flat_items:
        item = it.get("item") if isinstance(it.get("item"), dict) else {}
        item_no = str(item.get("no") or "")
        item_name = str(item.get("name") or "")
        item_type = str(item.get("type") or "")
        color_id = it.get("color_id")
        color_name = it.get("color_name")

        q = it.get("quantity")
        comment = it.get("remarks") or it.get("description") or ""

        img = _item_image_url(item_type, item_no, int(color_id) if color_id is not None else None)
        img_html = ""
        if img:
            src = img
            if inline_images:
                data_uri = _fetch_data_uri(img)
                if data_uri:
                    src = data_uri
            img_html = f"<img src='{_html_escape(src)}' style='width:80px;height:60px;object-fit:contain'/>"

        # Part # column: show number, with color name under it
        part_cell = _html_escape(item_no)
        if color_name:
            part_cell += f"<br><span class='muted'>{_html_escape(color_name)}</span>"

        rows.append(
            "<tr>"
            f"<td class='right qty'>{_html_escape(q)}</td>"
            f"<td class='img'>{img_html}</td>"
            f"<td class='wrap'>{part_cell}</td>"
            f"<td class='wrap'>{_html_escape(item_name)}</td>"
            f"<td class='wrap muted'>{_html_escape(comment)}</td>"
            "</tr>"
        )

    return f"""<!doctype html>
<html><head><meta charset='utf-8'>
<title>Order {oid}</title>
<style>
body {{ font-family: -apple-system, BlinkMacSystemFont, Segoe UI, Roboto, Helvetica, Arial, sans-serif; margin: 20px; }}
h1 {{ margin: 0 0 8px 0; }}
h2 {{ margin: 16px 0 8px 0; }}
.muted {{ color: #666; font-size: 12px; }}
.box {{ border: 1px solid #ddd; border-radius: 8px; padding: 12px; margin: 12px 0; }}
.grid {{ display: grid; grid-template-columns: 160px 1fr; gap: 4px 12px; }}
label {{ color: #666; font-size: 12px; }}
table {{ width: 100%; border-collapse: collapse; }}
th, td {{ border-bottom: 1px solid #eee; padding: 8px; vertical-align: top; }}
th {{ text-align: left; background: #f7f7f7; }}
.right {{ text-align: right; }}
.wrap {{ word-break: break-word; }}
td.img {{ width: 90px; }}
td.qty {{ width: 60px; }}
</style>
</head>
<body>
  <h1>Order #{_html_escape(oid)}</h1>
  <div class='muted'>Status: <strong>{_html_escape(status)}</strong> · Ordered: {_html_escape(date_ordered)}</div>

  <div class='box'>
    <div class='grid'>
      <label>Seller</label><div>{_html_escape(seller)} ({_html_escape(store)})</div>
      <label>Buyer (username)</label><div>{_html_escape(buyer_username)}</div>
      <label>Name</label><div>{_html_escape(buyer_full_name)}</div>
      <label>Address</label><div>{'<br>'.join([_html_escape(x) for x in addr_lines])}</div>
      <label>Email</label><div>{_html_escape(buyer_email)}</div>
      <label>Phone</label><div>{_html_escape(buyer_phone)}</div>
    </div>
  </div>

  <div class='box'>
    <div class='grid'>
      <label>Payment</label><div>{_html_escape(payment.get('method'))} · {_html_escape(payment.get('status'))}</div>
      <label>Totals</label><div>items {_html_escape(order.get('total_count'))} · lots {_html_escape(order.get('unique_count'))} · grand total {_html_escape(cost.get('grand_total') or cost.get('grandtotal'))} {_html_escape(cur)}</div>
    </div>
  </div>

  <h2>Items</h2>
  <table>
    <thead>
      <tr><th class='right'>Qty</th><th>Picture</th><th>Part #</th><th>Part name</th><th>Comment</th></tr>
    </thead>
    <tbody>
      {''.join(rows) if rows else '<tr><td colspan=5 class="muted">(no items)</td></tr>'}
    </tbody>
  </table>
</body></html>"""



def render_order_invoice_html(order: dict, batches: list[list[dict]]) -> str:
    """Render a printable invoice using the workspace template's CSS style."""
    oid = order.get("order_id")
    status = order.get("status")
    seller = order.get("seller_name")
    store = order.get("store_name")
    buyer_email = order.get("buyer_email")
    date_ordered = order.get("date_ordered")
    payment = order.get("payment") if isinstance(order.get("payment"), dict) else {}
    cost = order.get("disp_cost") if isinstance(order.get("disp_cost"), dict) else (order.get("cost") if isinstance(order.get("cost"), dict) else {})
    shipping = order.get("shipping") if isinstance(order.get("shipping"), dict) else {}
    ship_addr = shipping.get("address") if isinstance(shipping.get("address"), dict) else {}
    ship_name = ship_addr.get("name") if isinstance(ship_addr.get("name"), dict) else {}

    buyer_full_name = ship_name.get("full") or order.get("buyer_name") or ""
    buyer_first_name = ship_name.get("first") or buyer_full_name
    buyer_phone = ship_addr.get("phone_number")
    shipping_method = shipping.get("method") or ""
    currency = cost.get("currency_code") or payment.get("currency_code") or ""
    payment_status = payment.get("status") or ""
    payment_method = payment.get("method") or ""
    total_weight = order.get("total_weight")

    def _fmt_date(s: Any) -> str:
        if not s:
            return ""
        try:
            dt = _dt.datetime.fromisoformat(str(s).replace("Z", "+00:00"))
            return f"{dt:%B} {dt.day}, {dt.year}"
        except ValueError:
            return str(s)

    def _fmt_money(v: Any) -> str:
        try:
            n = float(v)
            symbol = "€" if str(currency).upper() == "EUR" else (str(currency) + " ")
            return f"{symbol}{n:.2f}"
        except Exception:
            return _html_escape(v)

    flat_items: list[dict] = []
    for b in batches:
        if isinstance(b, list):
            flat_items.extend([it for it in b if isinstance(it, dict)])

    rows = []
    for it in flat_items:
        item = it.get("item") if isinstance(it.get("item"), dict) else {}
        item_name = item.get("name") or ""
        item_no = item.get("no") or ""
        item_type = item.get("type") or ""
        color_name = it.get("color_name") or ""
        condition = "NEW" if str(it.get("new_or_used") or "").upper() == "N" else "USED"
        desc = it.get("description") or it.get("remarks") or ""
        qty = it.get("quantity") or 0
        unit_price = it.get("disp_unit_price_final") or it.get("disp_unit_price") or it.get("unit_price_final") or it.get("unit_price") or 0
        try:
            line_total = float(qty) * float(unit_price)
        except Exception:
            line_total = unit_price

        desc_html = (
            "<div style='margin-top:4px;color:#666;font-size:12px;'>" + _html_escape(desc) + "</div>"
            if desc else ""
        )
        rows.append(
            "<tr>"
            "<td>"
            f"<strong>{_html_escape(item_name)}</strong>"
            f"<span class='part-number'>{_html_escape(item_type)} #{_html_escape(item_no)} · {_html_escape(color_name)}</span>"
            f"{desc_html}"
            "</td>"
            f"<td><span class='condition'>{condition}</span></td>"
            f"<td class='right'>{_html_escape(qty)}</td>"
            f"<td class='right'>{_fmt_money(unit_price)}</td>"
            f"<td class='right'>{_fmt_money(line_total)}</td>"
            "</tr>"
        )

    city_parts = [ship_addr.get("postal_code"), ship_addr.get("city")]
    state = ship_addr.get("state")
    country = ship_addr.get("country_code")
    status_color = "#16a34a" if str(payment_status).lower() == "received" else "#d97706"
    css = _invoice_template_css()

    return f"""<!doctype html>
<html><head><meta charset='utf-8'>
<title>Invoice #{_html_escape(oid)} - {_html_escape(store)}</title>
<style>
{css}
</style>
</head>
<body>
  <div class='invoice'>
    <div class='header'>
      <div class='store-info'>
        <h1>{_html_escape(store)}</h1>
        <p>BrickLink Store by {_html_escape(seller)}</p>
      </div>
      <div class='invoice-info'>
        <h2>INVOICE</h2>
        <p>Order: <span class='order-number'>#{_html_escape(oid)}</span></p>
        <p>Date: {_html_escape(_fmt_date(date_ordered))}</p>
        <p>Status: <strong style='color: {status_color};'>{_html_escape(status)}</strong></p>
      </div>
    </div>

    <div class='addresses'>
      <div class='address-block'>
        <h3>Bill To</h3>
        <p><strong>{_html_escape(buyer_full_name)}</strong></p>
        <p>{_html_escape(ship_addr.get('address1'))}</p>
        {f"<p>{_html_escape(ship_addr.get('address2'))}</p>" if ship_addr.get('address2') else ''}
        <p>{_html_escape(' '.join([str(x) for x in city_parts if x]))}{', ' + _html_escape(state) if state else ''}</p>
        <p>{_html_escape(country)}</p>
        <p style='margin-top: 8px;'>📧 {_html_escape(buyer_email)}</p>
        <p>📞 {_html_escape(buyer_phone)}</p>
      </div>

      <div class='address-block'>
        <h3>Shipping Method</h3>
        <p><strong>{_html_escape(shipping_method)}</strong></p>
        <p style='margin-top: 16px;'>Package Weight: {_html_escape(total_weight)} g</p>
        <p style='margin-top: 16px; color: #16a34a;'><strong>✓ Payment {_html_escape(payment_status)}</strong></p>
        <p style='color: #666;'>{_html_escape(payment_method)}</p>
      </div>
    </div>

    <table class='items-table'>
      <thead>
        <tr><th>Item</th><th>Condition</th><th class='right'>Qty</th><th class='right'>Unit Price</th><th class='right'>Total</th></tr>
      </thead>
      <tbody>
        {''.join(rows) if rows else '<tr><td colspan="5">(no items)</td></tr>'}
      </tbody>
    </table>

    <div class='totals'>
      <table>
        <tr><td>Subtotal</td><td>{_fmt_money(cost.get('subtotal'))}</td></tr>
        <tr><td>Shipping</td><td>{_fmt_money(cost.get('shipping'))}</td></tr>
        <tr><td>Handling Fee</td><td>{_fmt_money(cost.get('etc1'))}</td></tr>
        <tr class='total-row'><td>TOTAL</td><td>{_fmt_money(cost.get('final_total'))}</td></tr>
      </table>
    </div>

    <div class='thank-you'>
      <h3>Thank You for Your Order!</h3>
      <p>Dear {_html_escape(buyer_first_name)}, thank you for your purchase from {_html_escape(store)}! Your order has been carefully prepared and is ready to ship. If you have any questions, please feel free to reach out. Happy building! 🧱</p>
    </div>

    <div class='footer'>
      <p>{_html_escape(store)} · BrickLink Store by {_html_escape(seller)}</p>
      <p style='margin-top: 4px;'>Invoice generated on {_html_escape(_fmt_date(order.get('date_status_changed') or date_ordered))}</p>
    </div>
  </div>
</body></html>"""


_INVENTORY_KEYS = {
    "item", "color_id", "color_name", "quantity", "new_or_used",
    "completeness", "unit_price", "bind_id", "description", "remarks",
    "bulk", "is_retain", "is_stock_room", "stock_room_id",
    "my_cost", "sale_rate", "tier_quantity1", "tier_quantity2", "tier_quantity3",
    "tier_price1", "tier_price2", "tier_price3",
}


def _load_batch_file(path_str: str) -> list[dict[str, Any]]:
    """Load and validate a JSON batch file for inventory operations."""
    p = _safe_path(path_str, "read")

    # Must be a .json file
    if p.suffix.lower() != ".json":
        raise CliError(f"Batch file must be a .json file, got: {p.name}", "invalid_input")

    if not p.is_file():
        raise CliError(f"Batch file not found: {path_str}", "invalid_input")

    try:
        with open(p, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        raise CliError(f"Invalid JSON in batch file: {e}", "invalid_input")

    if not isinstance(data, list):
        raise CliError("Batch file must contain a JSON array of inventory objects", "invalid_input")
    if not data:
        raise CliError("Batch file contains an empty array", "invalid_input")

    for idx, entry in enumerate(data):
        if not isinstance(entry, dict):
            raise CliError(f"Batch item [{idx}] is not a JSON object", "invalid_input")
        unknown = set(entry.keys()) - _INVENTORY_KEYS
        if unknown:
            raise CliError(f"Batch item [{idx}] has unknown keys: {', '.join(sorted(unknown))}", "invalid_input")

    return data


def _apply_inventory_flags(body: dict[str, Any], args, *, include_item: bool = True) -> dict[str, Any]:
    if include_item:
        item: dict[str, Any] = body.get("item") if isinstance(body.get("item"), dict) else {}
        if args.item_type is not None:
            item["type"] = str(args.item_type)
        if args.item_no is not None:
            item["no"] = str(args.item_no)
        if item:
            body["item"] = item

    if args.color_id is not None:
        body["color_id"] = int(args.color_id)
    if args.quantity is not None:
        body["quantity"] = int(args.quantity)
    if args.unit_price is not None:
        body["unit_price"] = str(args.unit_price)
    if args.new_or_used is not None:
        body["new_or_used"] = str(args.new_or_used)
    if args.completeness is not None:
        body["completeness"] = str(args.completeness)
    if args.description is not None:
        body["description"] = str(args.description)
    if args.remarks is not None:
        body["remarks"] = str(args.remarks)
    if args.bulk is not None:
        body["bulk"] = bool(args.bulk)
    if args.is_retain is not None:
        body["is_retain"] = bool(args.is_retain)
    if args.is_stock_room is not None:
        body["is_stock_room"] = bool(args.is_stock_room)
    if args.stock_room_id is not None:
        body["stock_room_id"] = int(args.stock_room_id)
    if args.my_cost is not None:
        body["my_cost"] = str(args.my_cost)
    if args.sale_rate is not None:
        body["sale_rate"] = str(args.sale_rate)

    return body


def _validate_inventory_required(body: dict[str, Any], *, index: int | None = None) -> None:
    missing: list[str] = []
    item = body.get("item")
    if not isinstance(item, dict):
        missing.append("item")
        item = {}
    if "type" not in item:
        missing.append("item.type")
    if "no" not in item:
        missing.append("item.no")
    if "color_id" not in body:
        missing.append("color_id")
    if "quantity" not in body:
        missing.append("quantity")
    if "unit_price" not in body:
        missing.append("unit_price")
    if "new_or_used" not in body:
        missing.append("new_or_used")

    if missing:
        prefix = f"Inventory[{index}] missing required fields: " if index is not None else "Inventory missing required fields: "
        raise CliError(prefix + ", ".join(missing), "invalid_input")


def _add_inventory_common_args(parser: argparse.ArgumentParser, *, include_item: bool) -> None:
    if include_item:
        parser.add_argument("--item-type", default=None, help="Item type (PART, SET, MINIFIG, ...)")
        parser.add_argument("--item-no", default=None, help="Item number (e.g. 3001, 7644-1)")
    parser.add_argument("--color-id", type=int, default=None)
    parser.add_argument("--quantity", type=int, default=None)
    parser.add_argument("--unit-price", default=None)
    parser.add_argument("--new-or-used", choices=["N", "U"], default=None)
    parser.add_argument("--completeness", default=None, help="C, B, S, or M (for sets/minifigs)")
    parser.add_argument("--description", default=None)
    parser.add_argument("--remarks", default=None)
    parser.add_argument("--bulk", default=None, choices=["true", "false"])
    parser.add_argument("--is-retain", default=None, choices=["true", "false"])
    parser.add_argument("--is-stock-room", default=None, choices=["true", "false"])
    parser.add_argument("--stock-room-id", type=int, default=None)
    parser.add_argument("--my-cost", default=None)
    parser.add_argument("--sale-rate", default=None)

# ------------------------- commands -------------------------

def _compose_include_exclude(raw: str | None, include: list[str] | None, exclude: list[str] | None) -> str | None:
    if raw and str(raw).strip():
        return str(raw).strip()
    def _split(values: list[str] | None) -> list[str]:
        # Each flag may carry a comma-separated list (e.g. --exclude-status purged,completed)
        return [v.strip() for s in (values or []) for v in str(s).split(",") if v.strip()]

    parts: list[str] = []
    parts.extend(_split(include))
    parts.extend([f"-{s.lstrip('-')}" for s in _split(exclude)])
    if parts:
        return ",".join(parts)
    return None


def cmd_get_orders(args) -> int:
    creds = load_creds(args)
    base = API_BASE_DEFAULT

    params: dict[str, str] = {}
    if args.direction:
        params["direction"] = args.direction

    status = _compose_include_exclude(getattr(args, "status", None), getattr(args, "include_status", None), getattr(args, "exclude_status", None))
    if status:
        params["status"] = status

    if args.filed is not None:
        params["filed"] = "true" if args.filed else "false"

    qs = urllib.parse.urlencode(params) if params else ""
    url = f"{base}/orders" + (f"?{qs}" if qs else "")

    data = api_call(creds, "GET", url)
    print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0


def cmd_get_order(args) -> int:
    creds = load_creds(args)
    base = API_BASE_DEFAULT
    url = f"{base}/orders/{int(args.order_id)}"
    data = api_call(creds, "GET", url)
    print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0


def cmd_get_inventories(args) -> int:
    """GET /inventories with optional filters."""
    creds = load_creds(args)
    base = API_BASE_DEFAULT

    params: dict[str, str] = {}

    item_type = _compose_include_exclude(getattr(args, "item_type", None), getattr(args, "include_item_type", None), getattr(args, "exclude_item_type", None))
    if item_type:
        params["item_type"] = item_type

    status = _compose_include_exclude(getattr(args, "status", None), getattr(args, "include_status", None), getattr(args, "exclude_status", None))
    if status:
        params["status"] = status

    category_id = _compose_include_exclude(getattr(args, "category_id", None), getattr(args, "include_category_id", None), getattr(args, "exclude_category_id", None))
    if category_id:
        params["category_id"] = category_id

    color_id = _compose_include_exclude(getattr(args, "color_id", None), getattr(args, "include_color_id", None), getattr(args, "exclude_color_id", None))
    if color_id:
        params["color_id"] = color_id

    qs = urllib.parse.urlencode(params) if params else ""
    url = f"{base}/inventories" + (f"?{qs}" if qs else "")

    data = api_call(creds, "GET", url)
    print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0


def cmd_get_inventory(args) -> int:
    """GET /inventories/{inventory_id}"""
    creds = load_creds(args)
    base = API_BASE_DEFAULT
    url = f"{base}/inventories/{int(args.inventory_id)}"
    data = api_call(creds, "GET", url)
    print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0


def _item_type_path(t: str) -> str:
    # API examples use lowercase in the path
    return (t or "").strip().lower()


def cmd_get_item(args) -> int:
    """GET /items/{type}/{no}"""
    creds = load_creds(args)
    base = API_BASE_DEFAULT
    url = f"{base}/items/{_item_type_path(args.type)}/{urllib.parse.quote(str(args.no))}"
    data = api_call(creds, "GET", url)
    print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0


def cmd_get_supersets(args) -> int:
    """GET /items/{type}/{no}/supersets"""
    creds = load_creds(args)
    base = API_BASE_DEFAULT

    params: dict[str, str] = {}
    if args.color_id is not None:
        params["color_id"] = str(int(args.color_id))

    qs = urllib.parse.urlencode(params) if params else ""
    url = f"{base}/items/{_item_type_path(args.type)}/{urllib.parse.quote(str(args.no))}/supersets" + (f"?{qs}" if qs else "")

    data = api_call(creds, "GET", url)
    print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0


def cmd_get_subsets(args) -> int:
    """GET /items/{type}/{no}/subsets"""
    creds = load_creds(args)
    base = API_BASE_DEFAULT

    params: dict[str, str] = {}
    if args.color_id is not None:
        params["color_id"] = str(int(args.color_id))
    if args.box is not None:
        params["box"] = "true" if args.box else "false"
    if args.instruction is not None:
        params["instruction"] = "true" if args.instruction else "false"
    if args.break_minifigs is not None:
        params["break_minifigs"] = "true" if args.break_minifigs else "false"
    if args.break_subsets is not None:
        params["break_subsets"] = "true" if args.break_subsets else "false"

    qs = urllib.parse.urlencode(params) if params else ""
    url = f"{base}/items/{_item_type_path(args.type)}/{urllib.parse.quote(str(args.no))}/subsets" + (f"?{qs}" if qs else "")

    data = api_call(creds, "GET", url)
    print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0


def cmd_get_price_guide(args) -> int:
    """GET /items/{type}/{no}/price"""
    creds = load_creds(args)
    base = API_BASE_DEFAULT

    params: dict[str, str] = {}
    if args.color_id is not None:
        params["color_id"] = str(int(args.color_id))
    if args.guide_type:
        params["guide_type"] = str(args.guide_type)
    if args.new_or_used:
        params["new_or_used"] = str(args.new_or_used)
    if args.country_code:
        params["country_code"] = str(args.country_code)
    if args.region:
        params["region"] = str(args.region)
    if args.currency_code:
        params["currency_code"] = str(args.currency_code)
    if args.vat:
        params["vat"] = str(args.vat)

    qs = urllib.parse.urlencode(params) if params else ""
    url = f"{base}/items/{_item_type_path(args.type)}/{urllib.parse.quote(str(args.no))}/price" + (f"?{qs}" if qs else "")

    data = api_call(creds, "GET", url)
    print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0


def cmd_get_known_colors(args) -> int:
    """GET /items/{type}/{no}/colors"""
    creds = load_creds(args)
    base = API_BASE_DEFAULT
    url = f"{base}/items/{_item_type_path(args.type)}/{urllib.parse.quote(str(args.no))}/colors"
    data = api_call(creds, "GET", url)
    print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0


def cmd_get_order_items(args) -> int:
    creds = load_creds(args)
    base = API_BASE_DEFAULT
    url = f"{base}/orders/{int(args.order_id)}/items"
    data = api_call(creds, "GET", url)
    print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0


def cmd_get_order_messages(args) -> int:
    creds = load_creds(args)
    base = API_BASE_DEFAULT
    url = f"{base}/orders/{int(args.order_id)}/messages"
    data = api_call(creds, "GET", url)
    print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0


def cmd_get_order_feedback(args) -> int:
    creds = load_creds(args)
    base = API_BASE_DEFAULT
    url = f"{base}/orders/{int(args.order_id)}/feedback"
    data = api_call(creds, "GET", url)
    print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0


def cmd_get_feedback(args) -> int:
    """GET /feedback"""
    creds = load_creds(args)
    base = API_BASE_DEFAULT

    params: dict[str, str] = {}
    if args.direction:
        params["direction"] = args.direction

    qs = urllib.parse.urlencode(params) if params else ""
    url = f"{base}/feedback" + (f"?{qs}" if qs else "")
    data = api_call(creds, "GET", url)
    print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0


def cmd_get_feedback_item(args) -> int:
    """GET /feedback/{feedback_id}"""
    creds = load_creds(args)
    base = API_BASE_DEFAULT
    url = f"{base}/feedback/{int(args.feedback_id)}"
    data = api_call(creds, "GET", url)
    print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0


def cmd_post_feedback(args) -> int:

    creds = load_creds(args)
    base = API_BASE_DEFAULT

    body: dict[str, Any] = {}
    if args.order_id is not None:
        body["order_id"] = int(args.order_id)
    if args.rating is not None:
        body["rating"] = int(args.rating)
    if args.comment is not None:
        body["comment"] = str(args.comment)

    if not body:
        raise CliError("Feedback body is empty. Provide --order-id/--rating/--comment.", "invalid_input")
    if "order_id" not in body or "rating" not in body:
        raise CliError("Feedback requires order_id and rating (use --order-id and --rating).", "invalid_input")

    url = f"{base}/feedback"
    data = api_call(creds, "POST", url, body_json=body)
    print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0


def cmd_reply_feedback(args) -> int:

    creds = load_creds(args)
    base = API_BASE_DEFAULT

    body: dict[str, Any] = {}
    if args.reply is not None:
        body["reply"] = str(args.reply)

    if not body:
        raise CliError("Reply body is empty. Provide --reply.", "invalid_input")
    if "reply" not in body:
        raise CliError("Reply requires reply text (use --reply).", "invalid_input")

    fid = int(args.feedback_id)
    url = f"{base}/feedback/{fid}/reply"
    data = api_call(creds, "POST", url, body_json=body)
    print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0


def cmd_get_notifications(args) -> int:
    """GET /notifications"""
    creds = load_creds(args)
    base = API_BASE_DEFAULT
    url = f"{base}/notifications"
    data = api_call(creds, "GET", url)
    print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0


def cmd_get_categories(args) -> int:
    """GET /categories"""
    creds = load_creds(args)
    base = API_BASE_DEFAULT
    url = f"{base}/categories"
    data = api_call(creds, "GET", url)
    print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0


def cmd_get_colors(args) -> int:
    """GET /colors"""
    creds = load_creds(args)
    base = API_BASE_DEFAULT
    url = f"{base}/colors"
    data = api_call(creds, "GET", url)
    print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0


def cmd_get_color(args) -> int:
    """GET /colors/{color_id}"""
    creds = load_creds(args)
    base = API_BASE_DEFAULT
    url = f"{base}/colors/{int(args.color_id)}"
    data = api_call(creds, "GET", url)
    print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0


def cmd_get_category(args) -> int:
    """GET /categories/{category_id}"""
    creds = load_creds(args)
    base = API_BASE_DEFAULT
    url = f"{base}/categories/{int(args.category_id)}"
    data = api_call(creds, "GET", url)
    print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0


def cmd_create_inventory(args) -> int:

    creds = load_creds(args)
    base = API_BASE_DEFAULT
    url = f"{base}/inventories"

    if args.file:
        # Batch mode: post array from JSON file
        items = _load_batch_file(args.file)
        for idx, entry in enumerate(items):
            _validate_inventory_required(entry, index=idx)
        print(f"Creating {len(items)} inventory item(s)…", file=sys.stderr)
        data = api_call(creds, "POST", url, body_json=items)
    else:
        # Single mode: build from flags
        body: dict[str, Any] = {}
        body = _apply_inventory_flags(body, args, include_item=True)
        if not body:
            raise CliError("Provide item flags (--item-type, --item-no, etc.) or --file for batch.", "invalid_input")
        _validate_inventory_required(body)
        data = api_call(creds, "POST", url, body_json=body)

    print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0


def cmd_update_inventory(args) -> int:

    creds = load_creds(args)
    base = API_BASE_DEFAULT

    body: dict[str, Any] = {}
    body = _apply_inventory_flags(body, args, include_item=False)

    if not body:
        raise CliError("Inventory update body is empty. Provide flags (--quantity, --unit-price, etc.).", "invalid_input")

    inv_id = int(args.inventory_id)
    url = f"{base}/inventories/{inv_id}"
    data = api_call(creds, "PUT", url, body_json=body)
    print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0


def cmd_delete_inventory(args) -> int:

    creds = load_creds(args)
    base = API_BASE_DEFAULT
    inv_id = int(args.inventory_id)
    url = f"{base}/inventories/{inv_id}"
    data = api_call(creds, "DELETE", url)
    print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0


def cmd_update_order(args) -> int:

    creds = load_creds(args)
    base = API_BASE_DEFAULT

    body: dict[str, Any] = {}

    # Apply flags
    if args.remarks is not None:
        body["remarks"] = args.remarks

    if args.is_filed is not None:
        body["is_filed"] = bool(args.is_filed)

    shipping: dict[str, Any] = body.get("shipping") if isinstance(body.get("shipping"), dict) else {}
    if args.shipping_date_shipped is not None:
        shipping["date_shipped"] = args.shipping_date_shipped
    if args.shipping_tracking_no is not None:
        shipping["tracking_no"] = args.shipping_tracking_no
    if args.shipping_tracking_link is not None:
        shipping["tracking_link"] = args.shipping_tracking_link
    if args.shipping_method_id is not None:
        shipping["method_id"] = int(args.shipping_method_id)
    if shipping:
        body["shipping"] = shipping

    cost: dict[str, Any] = body.get("cost") if isinstance(body.get("cost"), dict) else {}
    for key, val in (
        ("shipping", args.cost_shipping),
        ("insurance", args.cost_insurance),
        ("credit", args.cost_credit),
        ("etc1", args.cost_etc1),
        ("etc2", args.cost_etc2),
    ):
        if val is not None:
            cost[key] = val
    if cost:
        body["cost"] = cost

    if not body:
        raise CliError("Nothing to update. Provide at least one flag (--remarks, --is-filed, --shipping-..., --cost-...).", "invalid_input")

    oid = int(args.order_id)
    url = f"{base}/orders/{oid}"
    data = api_call(creds, "PUT", url, body_json=body)
    print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0


def cmd_update_order_status(args) -> int:

    creds = load_creds(args)
    base = API_BASE_DEFAULT
    oid = int(args.order_id)
    url = f"{base}/orders/{oid}/status"
    body = {"field": "status", "value": args.status}
    data = api_call(creds, "PUT", url, body_json=body)
    print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0


def cmd_update_payment_status(args) -> int:

    creds = load_creds(args)
    base = API_BASE_DEFAULT
    oid = int(args.order_id)
    url = f"{base}/orders/{oid}/payment_status"
    body = {"field": "payment_status", "value": args.payment_status}
    data = api_call(creds, "PUT", url, body_json=body)
    print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0


def cmd_send_drive_thru(args) -> int:

    creds = load_creds(args)
    base = API_BASE_DEFAULT
    oid = int(args.order_id)

    params = {}
    if args.mail_me:
        params["mail_me"] = "true"

    qs = urllib.parse.urlencode(params) if params else ""
    url = f"{base}/orders/{oid}/drive_thru" + (f"?{qs}" if qs else "")

    data = api_call(creds, "POST", url)
    print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0


def _fetch_order_and_batches(args) -> tuple[dict, list[list[dict]]]:
    creds = load_creds(args)
    base = API_BASE_DEFAULT

    oid = int(args.order_id)
    order = api_call(creds, "GET", f"{base}/orders/{oid}")
    items = api_call(creds, "GET", f"{base}/orders/{oid}/items")

    order_data = order.get("data") if isinstance(order, dict) else None
    batches = items.get("data") if isinstance(items, dict) else None
    if not isinstance(order_data, dict) or not isinstance(batches, list):
        raise CliError("Unexpected API response shape", "unexpected_response")

    norm_batches: list[list[dict]] = []
    for b in batches:
        if isinstance(b, list):
            norm_batches.append([it for it in b if isinstance(it, dict)])
    return order_data, norm_batches



def _write_text(path: str, text: str) -> None:
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
    except OSError as e:
        raise CliError(f"Cannot write {path}: {e.strerror or e}", "filesystem_error")


def cmd_order_detail_html(args) -> int:
    oid = int(args.order_id)
    raw_out = args.out or str(_temp_dir() / f"bricklink_order_{oid}_detail.html")
    out_path = str(_safe_path(raw_out, "write"))  # before any request

    order_data, norm_batches = _fetch_order_and_batches(args)
    html = render_order_detail_html(order_data, norm_batches, inline_images=bool(getattr(args, "inline_images", False)))

    _write_text(out_path, html)

    print(out_path)
    return 0



def cmd_order_invoice_html(args) -> int:
    oid = int(args.order_id)
    raw_out = args.out or str(_temp_dir() / f"bricklink_order_{oid}_invoice.html")
    out_path = str(_safe_path(raw_out, "write"))  # before any request

    order_data, norm_batches = _fetch_order_and_batches(args)
    html = render_order_invoice_html(order_data, norm_batches)

    _write_text(out_path, html)

    print(out_path)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="BrickLink Store API CLI (OAuth 1.0)")
    ap.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")

    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("get-orders", help="GET /orders")
    p.add_argument("--direction", choices=["in", "out"], default=None)

    # Two ways to specify status filters:
    # 1) Raw passthrough: --status "pending,completed" or "-purged"
    # 2) Structured: --include-status pending --include-status completed --exclude-status purged
    p.add_argument("--status", default=None, help="Raw BrickLink status filter string (e.g. pending,completed or -purged)")
    p.add_argument("--include-status", action="append", default=None, help="Include status (repeatable and/or comma-separated)")
    p.add_argument("--exclude-status", action="append", default=None, help="Exclude status (repeatable and/or comma-separated)")

    p.add_argument("--filed", default=None, choices=["true", "false"], help="Filter filed/unfiled")
    p.set_defaults(func=cmd_get_orders)

    p = sub.add_parser("get-order", help="GET /orders/{order_id}")
    p.add_argument("order_id", type=int)
    p.set_defaults(func=cmd_get_order)

    p = sub.add_parser("get-order-items", help="GET /orders/{order_id}/items")
    p.add_argument("order_id", type=int)
    p.set_defaults(func=cmd_get_order_items)

    p = sub.add_parser("get-inventories", help="GET /inventories")
    # raw passthrough filters
    p.add_argument("--item-type", dest="item_type", default=None, help="Raw item_type filter (comma-separated, -exclude)")
    p.add_argument("--status", default=None, help="Raw status filter (comma-separated, -exclude)")
    p.add_argument("--category-id", dest="category_id", default=None, help="Raw category_id filter (comma-separated, -exclude)")
    p.add_argument("--color-id", dest="color_id", default=None, help="Raw color_id filter (comma-separated, -exclude)")
    # structured filters
    p.add_argument("--include-item-type", action="append", default=None)
    p.add_argument("--exclude-item-type", action="append", default=None)
    p.add_argument("--include-status", action="append", default=None)
    p.add_argument("--exclude-status", action="append", default=None)
    p.add_argument("--include-category-id", action="append", default=None)
    p.add_argument("--exclude-category-id", action="append", default=None)
    p.add_argument("--include-color-id", action="append", default=None)
    p.add_argument("--exclude-color-id", action="append", default=None)
    p.set_defaults(func=cmd_get_inventories)

    p = sub.add_parser("get-inventory", help="GET /inventories/{inventory_id}")
    p.add_argument("inventory_id", type=int)
    p.set_defaults(func=cmd_get_inventory)

    # Catalog items
    p = sub.add_parser("get-item", help="GET /items/{type}/{no}")
    p.add_argument("type", help="Item type (PART, SET, MINIFIG, ...) ")
    p.add_argument("no", help="Item number (e.g. 3001old, 7644-1)")
    p.set_defaults(func=cmd_get_item)

    p = sub.add_parser("get-supersets", help="GET /items/{type}/{no}/supersets")
    p.add_argument("type")
    p.add_argument("no")
    p.add_argument("--color-id", type=int, default=None)
    p.set_defaults(func=cmd_get_supersets)

    p = sub.add_parser("get-subsets", help="GET /items/{type}/{no}/subsets")
    p.add_argument("type")
    p.add_argument("no")
    p.add_argument("--color-id", type=int, default=None)
    p.add_argument("--box", default=None, choices=["true", "false"], help="Include original box (for sets)")
    p.add_argument("--instruction", default=None, choices=["true", "false"], help="Include instruction (for sets)")
    p.add_argument("--break-minifigs", default=None, choices=["true", "false"], help="Break down minifigs into parts")
    p.add_argument("--break-subsets", default=None, choices=["true", "false"], help="Break down sets-in-set")
    p.set_defaults(func=cmd_get_subsets)

    p = sub.add_parser("get-price-guide", help="GET /items/{type}/{no}/price")
    p.add_argument("type")
    p.add_argument("no")
    p.add_argument("--color-id", type=int, default=None)
    p.add_argument("--guide-type", choices=["stock", "sold"], default=None)
    p.add_argument("--new-or-used", choices=["N", "U"], default=None)
    p.add_argument("--country-code", default=None)
    p.add_argument("--region", default=None, help="asia, africa, north_america, south_america, middle_east, europe, eu, oceania")
    p.add_argument("--currency-code", default=None)
    p.add_argument("--vat", choices=["N", "Y", "O"], default=None)
    p.set_defaults(func=cmd_get_price_guide)

    p = sub.add_parser("get-known-colors", help="GET /items/{type}/{no}/colors")
    p.add_argument("type")
    p.add_argument("no")
    p.set_defaults(func=cmd_get_known_colors)

    p = sub.add_parser("get-order-messages", help="GET /orders/{order_id}/messages")
    p.add_argument("order_id", type=int)
    p.set_defaults(func=cmd_get_order_messages)

    p = sub.add_parser("get-order-feedback", help="GET /orders/{order_id}/feedback")
    p.add_argument("order_id", type=int)
    p.set_defaults(func=cmd_get_order_feedback)

    p = sub.add_parser("get-feedback", help="GET /feedback")
    p.add_argument("--direction", choices=["in", "out"], default=None)
    p.set_defaults(func=cmd_get_feedback)

    p = sub.add_parser("get-feedback-item", help="GET /feedback/{feedback_id}")
    p.add_argument("feedback_id", type=int)
    p.set_defaults(func=cmd_get_feedback_item)

    p = sub.add_parser("get-notifications", help="GET /notifications")
    p.set_defaults(func=cmd_get_notifications)

    p = sub.add_parser("get-categories", help="GET /categories")
    p.set_defaults(func=cmd_get_categories)

    p = sub.add_parser("get-colors", help="GET /colors")
    p.set_defaults(func=cmd_get_colors)

    p = sub.add_parser("get-color", help="GET /colors/{color_id}")
    p.add_argument("color_id", type=int)
    p.set_defaults(func=cmd_get_color)

    p = sub.add_parser("get-category", help="GET /categories/{category_id}")
    p.add_argument("category_id", type=int)
    p.set_defaults(func=cmd_get_category)

    p = sub.add_parser("create-inventory", help="POST /inventories (single via flags, or batch via --file)")
    p.add_argument("--file", default=None, help="Batch mode: .json file with array of inventory objects (workspace or /tmp only)")
    _add_inventory_common_args(p, include_item=True)
    p.set_defaults(func=cmd_create_inventory)

    p = sub.add_parser("update-inventory", help="PUT /inventories/{inventory_id}")
    p.add_argument("inventory_id", type=int)
    _add_inventory_common_args(p, include_item=False)
    p.set_defaults(func=cmd_update_inventory)

    p = sub.add_parser("delete-inventory", help="DELETE /inventories/{inventory_id}")
    p.add_argument("inventory_id", type=int)
    p.set_defaults(func=cmd_delete_inventory)

    p = sub.add_parser("update-order", help="PUT /orders/{order_id} (update tracking, remarks, costs, filed)")
    p.add_argument("order_id", type=int)
    p.add_argument("--remarks", default=None)
    p.add_argument("--is-filed", default=None, choices=["true", "false"], help="Set is_filed")
    p.add_argument("--shipping-date-shipped", default=None, help="Timestamp (ISO) for shipping.date_shipped")
    p.add_argument("--shipping-tracking-no", default=None)
    p.add_argument("--shipping-tracking-link", default=None)
    p.add_argument("--shipping-method-id", type=int, default=None)
    p.add_argument("--cost-shipping", default=None)
    p.add_argument("--cost-insurance", default=None)
    p.add_argument("--cost-credit", default=None)
    p.add_argument("--cost-etc1", default=None)
    p.add_argument("--cost-etc2", default=None)
    p.set_defaults(func=cmd_update_order)

    p = sub.add_parser("update-order-status", help="PUT /orders/{order_id}/status")
    p.add_argument("order_id", type=int)
    p.add_argument("status", help="New status value (see BrickLink available status list)")
    p.set_defaults(func=cmd_update_order_status)

    p = sub.add_parser("update-payment-status", help="PUT /orders/{order_id}/payment_status")
    p.add_argument("order_id", type=int)
    p.add_argument("payment_status", help="New payment status value (see BrickLink available status list)")
    p.set_defaults(func=cmd_update_payment_status)

    p = sub.add_parser("send-drive-thru", help="POST /orders/{order_id}/drive_thru")
    p.add_argument("order_id", type=int)
    p.add_argument("--mail-me", action="store_true", help="CC yourself")
    p.set_defaults(func=cmd_send_drive_thru)

    p = sub.add_parser("post-feedback", help="POST /feedback")
    p.add_argument("--order-id", type=int, default=None)
    p.add_argument("--rating", type=int, choices=[0, 1, 2], default=None)
    p.add_argument("--comment", default=None)
    p.set_defaults(func=cmd_post_feedback)

    p = sub.add_parser("reply-feedback", help="POST /feedback/{feedback_id}/reply")
    p.add_argument("feedback_id", type=int)
    p.add_argument("--reply", default=None)
    p.set_defaults(func=cmd_reply_feedback)

    p = sub.add_parser("order-detail-html", help="Fetch order + items and render an HTML list similar to orderDetail.asp")
    p.add_argument("order_id", type=int)
    p.add_argument("--out", default=None, help="Output HTML path (default: /tmp/bricklink_order_<id>_detail.html)")
    p.add_argument("--inline-images", action="store_true", help="Embed images as data: URIs (for sandboxed viewers)")
    p.set_defaults(func=cmd_order_detail_html)

    p = sub.add_parser("order-invoice-html", help="Fetch order + items and render a printable invoice HTML using workspace invoice styling")
    p.add_argument("order_id", type=int)
    p.add_argument("--out", default=None, help="Output HTML path (default: /tmp/bricklink_order_<id>_invoice.html)")
    p.set_defaults(func=cmd_order_invoice_html)

    args = ap.parse_args()

    # normalize boolean arguments
    if hasattr(args, "filed") and isinstance(args.filed, str):
        args.filed = True if args.filed.lower() == "true" else False
    if hasattr(args, "is_filed") and isinstance(args.is_filed, str):
        args.is_filed = True if args.is_filed.lower() == "true" else False
    for k in ("box", "instruction", "break_minifigs", "break_subsets"):
        if hasattr(args, k) and isinstance(getattr(args, k), str):
            setattr(args, k, True if getattr(args, k).lower() == "true" else False)
    for k in ("bulk", "is_retain", "is_stock_room"):
        if hasattr(args, k) and isinstance(getattr(args, k), str):
            setattr(args, k, True if getattr(args, k).lower() == "true" else False)

    try:
        return int(args.func(args) or 0)
    except CliError as e:
        print(f"Error: {e.message}" + (f" ({e.description})" if e.description else ""), file=sys.stderr)
        print(json.dumps(e.to_json(), ensure_ascii=False, indent=2))
        return 1
    except BrokenPipeError:
        # Allow piping to head/grep without stack traces (also silence Python's final stdout flush)
        try:
            sys.stdout = open(os.devnull, "w")
        except Exception:
            pass
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
