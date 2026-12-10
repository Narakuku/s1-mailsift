#!/usr/bin/env python3
"""SystemOne Mailsift (s1-mailsift): classify IMAP email with a decision model and move chosen
categories to folders.

Backends (typed decisions with a probability per option):
  omlx        local oMLX, POST /v1/systemone: decision models (e.g. d3) or normal chat/VLM models
  openrouter  OpenRouter Decisions API, POST /api/alpha/decisions: Jev (typesafe/jev-1.14) and others
By default only advertising is moved (to Ad); categories without a rule are left untouched.

Runs anywhere with Python 3.10+. Standard library only; Pillow (pip install Pillow) is optional and
enables sending images to the model. Settings come from OS environment variables and/or a .env file
next to this script (OS environment wins), see README.md.
"""
from __future__ import annotations

import base64
import email
import email.header
import email.policy
import email.utils
import html
import imaplib
import io
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

try:
    from PIL import Image, ImageOps
except ImportError:  # optional: without Pillow, emails are classified from text only
    Image = None


def expand(value: str) -> str:
    """Replace ${NAME} / ${NAME:-default} with environment variables (OS env and earlier .env lines).
    Plain text substitution only; nothing is executed."""
    def sub(m: re.Match) -> str:
        return os.environ.get(m.group(1)) or (m.group(2) or "")
    return re.sub(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}", sub, value)


def load_dotenv(path: Path) -> None:
    """Minimal .env reader: KEY=VALUE lines, # comments, optional quotes. Real env vars win.
    ${NAME} in unquoted or double-quoted values refers to another variable; single quotes keep the
    value literal (e.g. a password containing $)."""
    if not path.is_file():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.removeprefix("export ").split("=", 1)
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            quote, value = value[0], value[1:-1]
        else:
            quote, value = "", value.split(" #", 1)[0].strip()
        if quote != "'":
            value = expand(value)
        os.environ.setdefault(key, value)


load_dotenv(Path(os.environ.get("ENV_FILE", Path(__file__).resolve().with_name(".env"))))

E = os.environ.get
IMAP_HOST = E("IMAP_HOST", "imap.example.com")
IMAP_PORT = int(E("IMAP_PORT", "993"))
# S1_MAILSIFT_* are the current names; MAILSIFT_* are kept as fallbacks for existing add-on setups.
IMAP_USER = E("IMAP_USER") or E("S1_MAILSIFT_USER") or E("MAILSIFT_USER") or "me@example.com"
IMAP_PASS = E("IMAP_PASS") or E("S1_MAILSIFT_PASS") or E("MAILSIFT_PASS")
# Folder(s) to scan, comma-separated, exactly as shown by `mailsift.py --list-folders`.
MAILBOXES = [m.strip() for m in E("MAILBOX", "INBOX").split(",") if m.strip()]
# Optional: only messages whose To header contains one of these. Empty = every message in the folder(s).
TARGET_TO = [a.strip() for a in E("TARGET_TO", "").split(",") if a.strip()]

# Only two built-ins, so they don't compete with your own categories: advertising, and "other" as the
# catch-all (always last). Add or reword categories with CATEGORY_<NAME>="description".
CATEGORIES = {
    "advertising": "marketing or promotional email: sales, discounts, offers, coupons, product promotions, "
                   "'deals for you', loyalty/re-engagement campaigns, image-only promotional banners",
}
for _k, _v in sorted(os.environ.items()):
    if _k.startswith("CATEGORY_") and _v.strip():
        CATEGORIES[_k[len("CATEGORY_"):].lower()] = _v.strip()
CATEGORIES["other"] = CATEGORIES.pop("other", "anything else")


def parse_rules(spec: str) -> dict[str, str]:
    """RULES="advertising=Ad,travel=Travel" -> {category: folder}."""
    rules = {}
    for item in filter(None, (i.strip() for i in spec.split(","))):
        cat, sep, folder = item.partition("=")
        cat, folder = cat.strip().lower(), folder.strip()
        if not sep or not folder:
            raise SystemExit(f"bad RULES entry {item!r}, expected category=Folder")
        if cat not in CATEGORIES:
            raise SystemExit(f"RULES: unknown category {cat!r}; known: {', '.join(CATEGORIES)} "
                             f"(add one with CATEGORY_{cat.upper()}=\"description\")")
        rules[cat] = folder
    return rules


# Which categories to move, and where. Categories without a rule are only logged.
# Special folder names (any case) map to the server's real folder: "Trash" (delete) and "Spam"/"Junk".
RULES = parse_rules(E("RULES", "advertising=Ad"))
# alias -> (special-use flag, common folder names, override from env)
SPECIAL = {
    "trash": ("\\trash", ("trash", "[gmail]/trash", "deleted items", "deleted messages", "inbox.trash",
                          "papperskorgen"), E("TRASH_FOLDER", "")),
    "spam": ("\\junk", ("spam", "junk", "[gmail]/spam", "junk e-mail", "junk email", "junk mail",
                        "bulk mail", "inbox.spam", "inbox.junk", "skräppost"), E("SPAM_FOLDER", "")),
}
SPECIAL["junk"] = SPECIAL["spam"]
special_folders: dict[str, str] = {}  # alias -> real folder, resolved at run time
# Which mail to process: empty/"today" = received today, "all" = everything in the folder(s),
# or an IMAP date such as 01-Jan-2024 = received on or after that date.
SINCE = E("SINCE", "").strip()
if SINCE.lower() not in ("", "today", "all") and not re.fullmatch(r"\d{1,2}-[A-Za-z]{3}-\d{4}", SINCE):
    raise SystemExit(f"SINCE={SINCE!r}: use today, all, or a date like 01-Jan-2024")
ALLOW_FROM = [s.strip().lower() for s in E("ALLOW_FROM", "").split(",") if s.strip()]
THRESHOLD = float(E("THRESHOLD", "0.80"))  # per category: THRESHOLD_<NAME>=0.9
DRY_RUN = E("DRY_RUN", "1") == "1"
# Categories marked as read when moved (comma-separated; empty = none).
MARK_READ = {c.strip().lower() for c in E("MARK_READ", "advertising").split(",") if c.strip()}
MAX_PER_RUN = int(E("MAX_PER_RUN", "200"))
BODY_CHARS = int(E("BODY_CHARS", "1500"))

BACKEND = E("BACKEND", "omlx").strip().lower()
if BACKEND not in ("omlx", "openrouter"):
    raise SystemExit(f"BACKEND={BACKEND!r}: use omlx or openrouter")
_DEFAULTS = {
    "omlx": ("http://127.0.0.1:8000/v1/systemone", "d3-oQ4e", 300),  # first call may include model load
    "openrouter": ("https://openrouter.ai/api/alpha/decisions", "typesafe/jev-1.14", 60),
}[BACKEND]


def _setting(name: str, default: str = "") -> str:
    """API_URL etc.; with BACKEND=omlx the older OMLX_* names are read too."""
    old = {"API_URL": "OMLX_URL", "MODEL": "OMLX_MODEL", "API_KEY": "OMLX_API_KEY", "API_TIMEOUT": "OMLX_TIMEOUT"}
    legacy = E(old[name]) if BACKEND == "omlx" else None
    return E(name) or legacy or default


API_URL = _setting("API_URL", _DEFAULTS[0])
MODEL = _setting("MODEL", _DEFAULTS[1])
API_KEY = _setting("API_KEY", E("OPENROUTER_API_KEY", "") if BACKEND == "openrouter" else "")
API_TIMEOUT = int(_setting("API_TIMEOUT", str(_DEFAULTS[2])))
if BACKEND == "openrouter" and not API_KEY:
    raise SystemExit("BACKEND=openrouter needs API_KEY (or OPENROUTER_API_KEY)")

MAX_IMAGES = int(E("MAX_IMAGES", "3"))  # 0 = text only
IMAGE_PX = int(E("IMAGE_PX", "1024"))
# Skip dividers, spacers and icons: the vision model rejects aspect ratios over 200, and such images
# carry no content anyway.
IMAGE_MAX_ASPECT = float(E("IMAGE_MAX_ASPECT", "20"))
IMAGE_MIN_PX = int(E("IMAGE_MIN_PX", "64"))
# Size the model accepts. Jev on OpenRouter: every side 256-1568 px and 78,400-2,458,624 px in total.
# Images are never enlarged (that adds pixels/tokens but no detail): small ones are padded with white
# up to the minimum instead. 0 = no limit (oMLX).
# Jev's documented minimum is 256 px, but it reads images on a 28 px patch grid (78,400 = 280x280,
# 1568 = 56x28): sides that aren't multiples of 28 get rounded down and fail. So pad both sides to
# multiples of IMAGE_ALIGN, at least 280.
_IMG_LIMITS = (280, 1568, 78_400, 28) if BACKEND == "openrouter" else (0, 0, 0, 1)
IMAGE_MIN_SIDE = int(E("IMAGE_MIN_SIDE", _IMG_LIMITS[0]))
IMAGE_MAX_SIDE = int(E("IMAGE_MAX_SIDE", _IMG_LIMITS[1]))
IMAGE_MIN_PIXELS = int(E("IMAGE_MIN_PIXELS", _IMG_LIMITS[2]))
IMAGE_ALIGN = max(1, int(E("IMAGE_ALIGN", _IMG_LIMITS[3])))
IMAGE_MAX_PIXELS = int(E("IMAGE_MAX_PIXELS", "2458624" if BACKEND == "openrouter" else "0"))
IMAGE_QUALITY = int(E("IMAGE_QUALITY", "80"))  # JPEG quality: smaller upload, same pixel count
# Two-pass check: classify from text first; the text answer is final when it already reaches the
# THRESHOLD of its leading category (or folder pool). Otherwise images are added. Emails with less
# than TEXT_MIN_CHARS of visible text (URLs not counted) and no telling signals go straight to images.
TEXT_MIN_CHARS = int(E("TEXT_MIN_CHARS", "50"))
# ...and only if the images could change what happens: some category with a RULE (one that would be
# moved) must have at least this probability from the text. E.g. "order 0.49, advertising 0.05"
# with only advertising=Ad is left alone whatever the images show, so no image pass.
IMAGE_IF_RULE_P = float(E("IMAGE_IF_RULE_P", "0.25"))
STATS = {"image_passes": 0, "image_changed": 0}
REMOTE_IMAGES = E("REMOTE_IMAGES", "1") == "1"  # linked images: downloading them tells the sender
REMOTE_MAX_BYTES = 5_000_000

# Progress, lock and decision log live next to the script (gitignored), never under ~/.
STATE_DIR = Path(E("STATE_DIR", str(Path(__file__).resolve().with_name(".state"))))
# Output always goes to the terminal (stdout; errors to stderr).
# LOG=1 additionally appends every decision to .state/decisions.jsonl; LOG=0 (default) writes no log file.
LOG = E("LOG", "0") == "1"
DECISIONS_FILE = STATE_DIR / "decisions.jsonl"

QUESTION = {
    "type": "choice",
    "instructions": "What kind of email is this? Judge from the sender, subject, text and images.",
    "criteria": CATEGORIES,
}


def threshold(category: str) -> float:
    return float(E(f"THRESHOLD_{category.upper()}", THRESHOLD))


def log(*a):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), *a, flush=True)


def error(*a):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), "ERROR", *a, file=sys.stderr, flush=True)


def password() -> str:
    if not IMAP_PASS:
        raise SystemExit("IMAP_PASS is not set (environment variable or .env)")
    return IMAP_PASS


def dh(value) -> str:
    if not value:
        return ""
    try:
        return str(email.header.make_header(email.header.decode_header(str(value))))
    except Exception:  # noqa: BLE001 - badly encoded header
        return str(value)


def part_text(part) -> str:
    try:
        return part.get_content()
    except Exception:  # noqa: BLE001 - unknown charset etc.
        return (part.get_payload(decode=True) or b"").decode("utf-8", "replace")


def html_to_text(s: str, with_alts: bool = True) -> str:
    s = re.sub(r"(?is)<(script|style|head).*?</\1>", " ", s)
    alts = " ".join(re.findall(r'(?is)<img[^>]*\balt\s*=\s*"([^"]+)"', s)) if with_alts else ""
    s = html.unescape(re.sub(r"<[^>]+>", " ", s))
    return re.sub(r"\s+", " ", f"{s} {alts}").strip()


def visible_chars(plain: str, html_src: str) -> int:
    """Length of the text a reader actually sees (HTML if present), without URLs and image alt text."""
    text = html_to_text(html_src, with_alts=False) if html_src else plain
    text = re.sub(r"https?://\S+", " ", text)
    return len(re.sub(r"\s+", " ", text).strip())


def fit(w: int, h: int) -> tuple[int, int, int, int]:
    """(resize_w, resize_h, canvas_w, canvas_h). Only ever shrinks (to IMAGE_PX / IMAGE_MAX_SIDE),
    then pads with white to the model's minimum, so no pixels are added beyond what's required."""
    cap = min(c for c in (IMAGE_PX, IMAGE_MAX_SIDE or IMAGE_PX) if c)
    scale = min(1.0, cap / max(w, h))
    a = IMAGE_ALIGN
    rw, rh = max(1, math.floor(w * scale)), max(1, math.floor(h * scale))
    if IMAGE_MAX_SIDE:  # leave room to pad up to the next multiple of IMAGE_ALIGN
        top = IMAGE_MAX_SIDE // a * a
        rw, rh = min(rw, top), min(rh, top)
    cw, ch = max(rw, IMAGE_MIN_SIDE), max(rh, IMAGE_MIN_SIDE)
    if cw * ch < IMAGE_MIN_PIXELS:
        if cw <= ch:
            cw = math.ceil(IMAGE_MIN_PIXELS / ch)
        else:
            ch = math.ceil(IMAGE_MIN_PIXELS / cw)
    cw, ch = math.ceil(cw / a) * a, math.ceil(ch / a) * a
    return rw, rh, cw, ch


def size_ok(w: int, h: int) -> bool:
    return (w % IMAGE_ALIGN == 0 and h % IMAGE_ALIGN == 0
            and (not IMAGE_MIN_SIDE or min(w, h) >= IMAGE_MIN_SIDE)
            and (not IMAGE_MAX_SIDE or max(w, h) <= IMAGE_MAX_SIDE)
            and (not IMAGE_MIN_PIXELS or w * h >= IMAGE_MIN_PIXELS)
            and (not IMAGE_MAX_PIXELS or w * h <= IMAGE_MAX_PIXELS))


def to_jpeg_data_url(data: bytes) -> str | None:
    """Convert an image to JPEG with Pillow, sized for the model (see fit()).
    None if Pillow is missing, it isn't an image, it's a divider/spacer/icon, or it doesn't end up
    within the model's limits."""
    if Image is None:
        return None
    try:
        with Image.open(io.BytesIO(data)) as src:
            src.seek(0)  # first frame of animated images
            im = ImageOps.exif_transpose(src)  # the model doesn't apply EXIF rotation
            size = im.size
            if min(size) < IMAGE_MIN_PX or max(size) / min(size) > IMAGE_MAX_ASPECT:
                return None
            if im.mode in ("RGBA", "LA", "PA") or (im.mode == "P" and "transparency" in im.info):
                rgba = im.convert("RGBA")
                im = Image.new("RGB", rgba.size, "white")
                im.paste(rgba, mask=rgba.getchannel("A"))
            else:
                im = im.convert("RGB")
            rw, rh, cw, ch = fit(*size)
            if (rw, rh) != size:
                im = im.resize((rw, rh), Image.Resampling.LANCZOS)
            if (cw, ch) != (rw, rh):
                canvas = Image.new("RGB", (cw, ch), "white")
                canvas.paste(im, ((cw - rw) // 2, (ch - rh) // 2))
                im = canvas
            if not size_ok(*im.size):
                error(f"image skipped: {size[0]}x{size[1]} became {im.width}x{im.height}, "
                      "outside the model's size limits")
                return None
            buf = io.BytesIO()
            im.save(buf, "JPEG", quality=IMAGE_QUALITY, optimize=True)
    except Exception:  # noqa: BLE001 - not an image, or one Pillow can't read
        return None
    return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()


def data_url_sizes(urls: list[str]) -> str:
    """'768x256, 600x400' for error messages."""
    out = []
    for u in urls:
        try:
            with Image.open(io.BytesIO(base64.b64decode(u.split(",", 1)[1]))) as im:
                out.append(f"{im.width}x{im.height}")
        except Exception:  # noqa: BLE001
            out.append("?")
    return ", ".join(out)


def fetch_remote(url: str) -> bytes | None:
    if not url.lower().startswith(("http://", "https://")):
        return None
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=10) as r:
            if not r.headers.get_content_type().startswith("image/"):
                return None
            data = r.read(REMOTE_MAX_BYTES + 1)
            return data if len(data) <= REMOTE_MAX_BYTES else None
    except Exception:  # noqa: BLE001 - broken/blocked image links are common
        return None


def remote_img_urls(html_src: str) -> list[str]:
    urls = []
    for tag in re.findall(r"(?is)<img\b[^>]*>", html_src):
        m = re.search(r'(?is)\bsrc\s*=\s*["\']([^"\']+)["\']', tag)
        if not m:
            continue
        dims = [int(v) for v in re.findall(r'(?is)\b(?:width|height)\s*=\s*["\']?(\d+)', tag)]
        if dims and min(dims) <= 2:  # tracking pixel
            continue
        urls.append(html.unescape(m.group(1)))
    return urls


# Email/marketing platforms, matched against X-Mailer, Return-Path, DKIM and Received headers and
# vendor-specific header names. Their presence suggests bulk mail, not proof of advertising.
ESP = {
    "Mailchimp": ("mailchimp", "mcsv.net", "mcdlv.net", "mandrillapp", "x-mc-user"),
    "Klaviyo": ("klaviyo", "klaviyomail"),
    "SendGrid": ("sendgrid", "x-sg-eid"),
    "Braze": ("braze", "appboy"),
    "Salesforce Marketing Cloud": ("exacttarget", "salesforce", "x-sfmc"),
    "Mailgun": ("mailgun", "x-mailgun"),
    "Amazon SES": ("amazonses",),
    "HubSpot": ("hubspot", "hs-domain"),
    "Iterable": ("iterable",),
    "Customer.io": ("customer.io", "customeriomail"),
    "Brevo": ("sendinblue", "brevo"),
    "Rule": ("rule.io", "rulemailer"),
    "Apsis": ("apsis", "anpdm"),
    "Selligent": ("selligent", "emsecure"),
    "Emarsys": ("emarsys",),
    "Campaign Monitor": ("createsend", "cmail"),
    "Postmark": ("postmark", "pm-bounces"),
    "SparkPost": ("sparkpost",),
    "Acoustic": ("silverpop", "acoustic"),
    "Oracle Responsys": ("responsys", "rsys"),
}
CTA = re.compile(r"(?i)\b(shop|buy|order now|deal|sale|offer|discount|% ?off|coupon|save|explore|discover|"
                 r"view in browser|view online|webversion|unsubscribe|avregistrera|handla|köp|erbjudande|rea)\b")


def _domain(addr: str) -> str:
    m = re.search(r"@([\w.-]+)", addr or "")
    return m.group(1).lower() if m else ""


def signals(msg, html_src: str, plain: str, inline_count: int) -> dict:
    """Compact hints from headers, links and images. The model weighs them; they are not rules."""
    out: dict = {}
    bulk = []
    if msg["List-Id"]:
        bulk.append("List-Id")
    if msg["List-Unsubscribe"]:
        bulk.append("List-Unsubscribe" + ("+one-click" if msg["List-Unsubscribe-Post"] else ""))
    if prec := str(msg["Precedence"] or "").strip().lower():
        bulk.append(f"Precedence:{prec}")
    for h in ("Feedback-ID", "X-Campaign", "X-CampaignID", "X-Campaign-Id", "X-Mailing-Id"):
        if msg[h]:
            bulk.append(h)
    if bulk:
        out["bulk_mail_headers"] = bulk

    raw = " ".join(f"{k}: {v}" for k, v in msg.items()
                   if k.lower() in ("x-mailer", "return-path", "dkim-signature", "received", "message-id")
                   or k.lower().startswith(("x-mc-", "x-sg-", "x-mailgun", "x-sfmc", "x-ses", "x-hs-"))).lower()
    names = " ".join(k.lower() for k in msg.keys())
    platforms = [n for n, keys in ESP.items() if any(k in raw or k in names for k in keys)]
    if platforms:
        out["sending_platform"] = platforms[:3]
    if mailer := dh(msg["X-Mailer"]):
        out["x_mailer"] = mailer[:60]
    from_dom, rp_dom = _domain(dh(msg["From"])), _domain(str(msg["Return-Path"] or ""))
    if rp_dom and from_dom and not (rp_dom.endswith(from_dom) or from_dom.endswith(rp_dom)):
        out["return_path_domain"] = rp_dom

    if html_src:
        anchors = re.findall(r"(?is)<a\b[^>]*\bhref\s*=\s*[\"']([^\"']+)[\"'][^>]*>(.*?)</a>", html_src)
        hrefs = [html.unescape(h) for h, _ in anchors]
    else:
        anchors, hrefs = [], re.findall(r"https?://\S+", plain)
    if hrefs:
        out["link_count"] = len(hrefs)
        utm = {}
        for h in hrefs:
            for k, v in re.findall(r"[?&](utm_(?:medium|campaign|source))=([^&#\s]+)", h, re.I):
                utm.setdefault(k.lower(), set()).add(urllib.parse.unquote_plus(v)[:40])
        if utm:
            out["utm"] = {k: sorted(v)[:4] for k, v in sorted(utm.items())}
        texts = []
        for _, inner in anchors:
            t = html.unescape(re.sub(r"<[^>]+>", " ", inner))
            t = re.sub(r"\s+", " ", t).strip()
            if t and len(t) <= 40 and CTA.search(t) and t not in texts:
                texts.append(t)
        if texts:
            out["action_links"] = texts[:8]

    if html_src:
        tags = [t for t in re.findall(r"(?is)<img\b[^>]*>", html_src)
                if not any(int(v) <= 2 for v in re.findall(r'(?is)\b(?:width|height)\s*=\s*["\']?(\d+)', t))]
        alts, files = [], []
        for t in tags:
            if (m := re.search(r'(?is)\balt\s*=\s*["\']([^"\']*)["\']', t)) and (a := html.unescape(m.group(1)).strip()):
                if a not in alts:
                    alts.append(a[:60])
            if m := re.search(r'(?is)\bsrc\s*=\s*["\']([^"\']+)["\']', t):
                name = urllib.parse.unquote(m.group(1).split("?")[0].rstrip("/").rsplit("/", 1)[-1])[:50]
                if name and not name.startswith("cid:") and re.search(r"[a-z]{3}", name.rsplit(".", 1)[0], re.I) and name not in files:
                    files.append(name)
        n_img = len(tags) + inline_count
        if n_img:
            out["image_count"] = n_img
            vis = visible_chars(plain, html_src)
            out["visible_text_chars"] = vis
        if alts:
            out["image_alt_text"] = alts[:8]
        if files:
            out["image_file_names"] = files[:6]
    return out


class Mail:
    """Parsed email: text state for the model, plus images that are only loaded when needed."""

    def __init__(self, msg):
        plain, html_src, inline = "", "", []
        for part in msg.walk():
            ctype = part.get_content_type()
            if ctype.startswith("image/"):
                data = part.get_payload(decode=True) or b""
                if len(data) > 2048:  # skip spacers
                    inline.append(data)
            elif ctype == "text/plain" and not plain and part.get_content_disposition() != "attachment":
                plain = part_text(part)
            elif ctype == "text/html" and not html_src and part.get_content_disposition() != "attachment":
                html_src = part_text(part)
        text = re.sub(r"\s+", " ", plain).strip() if plain.strip() else html_to_text(html_src)
        self.visible = visible_chars(plain, html_src)
        self.inline = sorted(inline, key=len, reverse=True)
        self.remote = remote_img_urls(html_src) if REMOTE_IMAGES and html_src else []
        self.state = {
            "from": dh(msg["From"]),
            "to": dh(msg["To"]),
            "subject": dh(msg["Subject"]),
            "has_list_unsubscribe_header": bool(msg["List-Unsubscribe"]),
            "body_text": text[:BODY_CHARS] or "(no text, content is in the images)",
        }
        if sig := signals(msg, html_src, plain, len(inline)):
            self.state["signals"] = sig

    @property
    def has_images(self) -> bool:
        return bool(Image is not None and MAX_IMAGES and (self.inline or self.remote))

    def images(self) -> list[str]:
        """Embedded images first (largest first), then linked ones; converted to JPEG data URLs."""
        out: list[str] = []
        for data in self.inline:
            if len(out) >= MAX_IMAGES:
                return out
            if url := to_jpeg_data_url(data):
                out.append(url)
        for src in self.remote:
            if len(out) >= MAX_IMAGES:
                break
            if (data := fetch_remote(src)) and (url := to_jpeg_data_url(data)):
                out.append(url)
        return out


def best(probs: dict[str, float]) -> tuple[str, float, str | None]:
    """(label, probability, rule folder or None). Categories whose rules point to the same folder pool
    their probabilities, so an email that is half advertising, half newsletter with both -> Ad still
    moves. The pool must reach the strictest threshold of its categories and beat every category
    outside it."""
    groups: dict[str, list[str]] = {}
    for cat, folder in RULES.items():
        if cat in probs:
            groups.setdefault(folder.lower(), []).append(cat)
    top_cat = max(probs, key=probs.get)
    label, p, rule = top_cat, probs[top_cat], None
    best_sum = -1.0
    for cats in groups.values():
        total = sum(probs[c] for c in cats)
        others = max((v for c, v in probs.items() if c not in cats), default=0.0)
        if total > best_sum and total > others and total >= max(threshold(c) for c in cats):
            best_sum = total
            cats = sorted(cats, key=probs.get, reverse=True)
            label, p, rule = "+".join(c for c in cats if probs[c] >= 0.05) or cats[0], total, RULES[cats[0]]
    return label, p, rule


def outcome(probs: dict[str, float]) -> str | None:
    """Folder the email would go to (before ALLOW_FROM), or None."""
    return best(probs)[2]


def pooled_top(probs: dict[str, float]) -> float:
    """Highest probability of a single category or of a folder's pooled categories."""
    pools = {}
    for cat, folder in RULES.items():
        pools[folder.lower()] = pools.get(folder.lower(), 0.0) + probs.get(cat, 0.0)
    return max([*probs.values(), *pools.values()])


def conclusive(probs: dict[str, float]) -> bool:
    """The answer already passes THRESHOLD: it would move the email, or it is confidently a category
    without a rule (which stays)."""
    if best(probs)[2]:
        return True
    top = max(probs, key=probs.get)
    return top not in RULES and probs[top] >= threshold(top)


def decide(mail: Mail) -> tuple[dict[str, float], str, int]:
    """Text pass, then an image pass only if the text isn't conclusive and the images could lead to a
    move. Returns probs, route, #images."""
    text_probs = None
    # Image-only emails still get a text pass first when their signals say something (campaign tags,
    # alt text, bulk headers...): that often decides them without sending any image.
    sig = mail.state.get("signals", {})
    telling = any(k in sig for k in ("bulk_mail_headers", "sending_platform", "utm", "action_links",
                                      "image_alt_text", "image_file_names"))
    if mail.visible >= TEXT_MIN_CHARS or not mail.has_images or telling:
        text_probs = classify(mail.state, [])
        rule_p = max((sum(text_probs.get(c, 0.0) for c, f in RULES.items() if f.lower() == folder.lower())
                      for folder in RULES.values()), default=0.0)
        if conclusive(text_probs) or not mail.has_images or rule_p < IMAGE_IF_RULE_P:
            return text_probs, "text", 0
    images = mail.images()
    if not images:  # all images broken/unreachable
        return text_probs or classify(mail.state, []), "text", 0
    try:
        probs = classify(mail.state, images)
    except BadEmail as e:  # an image the model can't read: fall back to the text answer
        error(f"image pass rejected ({e}; images {data_url_sizes(images)}), using text only")
        return text_probs or classify(mail.state, []), "text", 0
    if text_probs:
        STATS["image_passes"] += 1
        STATS["image_changed"] += outcome(probs) != outcome(text_probs)
    route = f"text({pooled_top(text_probs):.2f})+img" if text_probs else "img"
    return probs, route, len(images)


def mail_date(msg, fetch_header: bytes) -> str:
    """The email's own date in local time: Date header, else the server's INTERNALDATE."""
    try:
        dt = email.utils.parsedate_to_datetime(str(msg["Date"]))
        if dt.tzinfo is not None:
            dt = dt.astimezone()
        return dt.strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError, IndexError):
        pass
    t = imaplib.Internaldate2tuple(fetch_header)
    return time.strftime("%Y-%m-%d %H:%M:%S", t) if t else "????-??-?? ??:??:??"


class BadEmail(Exception):
    """The model server rejected this email's content (HTTP 4xx); skip it rather than stop the run."""


def clean(value):
    """Make strings safe for the model: badly encoded bytes become lone surrogates in Python
    (oMLX rejects those with 400), and literal special tokens such as <|image_pad|> are refused too."""
    if isinstance(value, str):
        value = re.sub(r"[\ud800-\udfff]", "\ufffd", value)
        value = re.sub(r"<\|[^|<>]{1,40}\|>", " ", value)
        return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", " ", value)
    if isinstance(value, dict):
        return {k: clean(v) for k, v in value.items()}
    if isinstance(value, list):
        return [clean(v) for v in value]
    return value


def classify(state: dict, images: list[str]) -> dict[str, float]:
    state = clean(state)
    payload = {"model": MODEL, "state": state, "questions": {"kind": QUESTION}}
    if images and BACKEND == "openrouter":
        # Decisions API: images are image_url parts in a state array, next to the text.
        payload["state"] = [json.dumps(state, ensure_ascii=False),
                            *({"type": "image_url", "image_url": {"url": u}} for u in images)]
    elif images:
        payload["images"] = images  # oMLX extension to System One
    headers = {"Content-Type": "application/json"}
    if API_KEY:
        headers["Authorization"] = f"Bearer {API_KEY}"
    req = urllib.request.Request(API_URL, data=json.dumps(payload).encode(), headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=API_TIMEOUT) as r:
            out = json.loads(r.read())
    except urllib.error.HTTPError as e:
        try:
            detail = json.loads(e.read()).get("error", {})
            detail = detail.get("message", detail) if isinstance(detail, dict) else detail
        except Exception:  # noqa: BLE001
            detail = ""
        detail = re.sub(r"^HTTP \d+:\s*", "", str(detail))  # some providers repeat the status
        msg = f"HTTP {e.code}: {detail[:300] or e.reason}"
        # 401/403 auth, 402 out of credits, 404 wrong URL/model, 408/429 busy: stop the run, not this email.
        if 400 <= e.code < 500 and e.code not in (401, 402, 403, 404, 408, 429):
            raise BadEmail(msg) from e
        raise RuntimeError(msg) from e
    answers = out["answers"]
    ans = answers["kind"] if isinstance(answers, dict) else next(a for a in answers if a.get("name") == "kind")
    probs = ans["probabilities"]
    # Decision models return {option: p}, chat models [{"value": option, "probability": p}].
    if isinstance(probs, list):
        probs = {p["value"]: p["probability"] for p in probs}
    return {k: float(v) for k, v in probs.items()}


def record(entry: dict) -> None:
    if not LOG:
        return
    with open(DECISIONS_FILE, "a") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def move(imap: imaplib.IMAP4_SSL, uid: bytes, folder: str, mark_read: bool) -> None:
    if mark_read:
        # Set before moving: the \Seen flag travels with the message.
        imap.uid("STORE", uid, "+FLAGS.SILENT", r"(\Seen)")
    if "MOVE" in imap.capabilities:
        typ, _ = imap.uid("MOVE", uid, quote(folder))
    else:
        typ, _ = imap.uid("COPY", uid, quote(folder))
        if typ == "OK":
            imap.uid("STORE", uid, "+FLAGS.SILENT", r"(\Deleted)")
            if "UIDPLUS" in imap.capabilities:
                imap.uid("EXPUNGE", uid)
            else:
                imap.expunge()
    if typ != "OK":
        raise RuntimeError(f"move failed for UID {uid.decode()}")


def quote(name: str) -> str:
    return '"' + name.replace("\\", "\\\\").replace('"', '\\"') + '"'


MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def since_date() -> str | None:
    if SINCE.lower() == "all":
        return None
    if SINCE and SINCE.lower() != "today":
        return SINCE
    t = time.localtime()
    return f"{t.tm_mday:02d}-{MONTHS[t.tm_mon - 1]}-{t.tm_year}"  # locale-independent IMAP date


def build_search() -> list[str]:
    since = since_date()
    crit = ["SINCE", since] if since else []
    if TARGET_TO:
        to = ["TO", quote(TARGET_TO[0])]
        for addr in TARGET_TO[1:]:
            to = ["OR", *to, "TO", quote(addr)]
        crit += to
    return crit or ["ALL"]


def resolve(folder: str) -> str:
    return special_folders.get(folder.lower(), folder)


def process_mailbox(imap: imaplib.IMAP4_SSL, mailbox: str) -> bool:
    """Classify matching messages in one folder, oldest first. Returns False if the run should stop."""
    STATS.update(image_passes=0, image_changed=0)
    typ, data = imap.select(quote(mailbox))
    if typ != "OK":
        error(f"[{mailbox}] cannot open folder ({data}); check the name with --list-folders")
        return True

    typ, data = imap.uid("SEARCH", *build_search())
    if typ != "OK":
        raise RuntimeError(f"search failed in {mailbox}: {data}")
    pending = sorted(data[0].split(), key=int)
    uids = pending[:MAX_PER_RUN]
    log(f"[{mailbox}] {len(pending)} message(s) since {since_date() or 'the beginning'}, doing {len(uids)} now, "
        f"oldest first (to={','.join(TARGET_TO) or 'any'}, rules={RULES}, model={BACKEND}:{MODEL}, dry_run={DRY_RUN})")

    moved, ok = 0, True
    for uid in uids:
        typ, msg_data = imap.uid("FETCH", uid, "(INTERNALDATE BODY.PEEK[])")  # PEEK keeps it unread
        part = next((p for p in msg_data if isinstance(p, tuple)), None)
        raw = part[1] if part else None
        if typ != "OK" or raw is None:
            error(f"[{mailbox}] UID {uid.decode()}: fetch failed, skipped")
            continue
        msg = email.message_from_bytes(raw, policy=email.policy.default)
        mail = Mail(msg)
        s = mail.state
        sent = mail_date(msg, part[0])
        try:
            probs, route, n_img = decide(mail)
        except BadEmail as e:  # this email can't be classified: leave it in place
            error(f"[{mailbox}] UID {uid.decode()} skipped, model server rejected it ({e}) | "
                  f"{s['from'][:40]} | {s['subject'][:70]}")
            continue
        except Exception as e:  # noqa: BLE001 - model server down/busy: stop the run
            error(f"classifier error, stopping: {e}")
            ok = False
            break
        category, p, rule = best(probs)
        allowed = any(a in s["from"].lower() for a in ALLOW_FROM)
        if allowed:
            rule = None
        target = resolve(rule) if rule else None
        action = (rule.lower() if rule.lower() in SPECIAL else f"-> {target}") if target else "keep"
        print(f"{sent} [{mailbox}] UID {uid.decode()} {category}={p:.2f} via={route} img={n_img} {action} | "
              f"{s['from'][:40]} | {s['subject'][:70]}", flush=True)
        if target and not DRY_RUN:
            move(imap, uid, target, bool(set(category.split("+")) & MARK_READ))
            moved += 1
        record({"date": sent, "mailbox": mailbox, "uid": int(uid), "from": s["from"], "subject": s["subject"],
                "category": category, "p": round(p, 4), "via": route, "images": n_img,
                "action": action, "moved_to": target if not DRY_RUN else None, "would_move_to": target,
                "dry_run": DRY_RUN, "probs": probs})

    log(f"[{mailbox}] done: moved {moved}; image passes after text: {STATS['image_passes']}, "
        f"changed the outcome: {STATS['image_changed']}")
    return ok


def connect() -> imaplib.IMAP4_SSL:
    imap = imaplib.IMAP4_SSL(IMAP_HOST, IMAP_PORT, timeout=60)
    imap.login(IMAP_USER, password())
    return imap


def folders(imap: imaplib.IMAP4_SSL) -> list[tuple[str, str]]:
    """[(name, flags)] for every folder on the server."""
    out = []
    _, data = imap.list()
    for line in data:
        m = re.match(rb'\((?P<flags>[^)]*)\) (?:"[^"]*"|NIL) (?P<name>.+)$', line or b"")
        if m:
            out.append((m.group("name").decode(errors="replace").strip('"'), m.group("flags").decode()))
    return out


def find_special(imap: imaplib.IMAP4_SSL, alias: str) -> str:
    flag, guesses, override = SPECIAL[alias]
    if override:
        return override
    found = folders(imap)
    for name, flags in found:
        if flag in flags.lower():
            return name
    names = {n.lower(): n for n, _ in found}
    for guess in guesses:
        if guess in names:
            return names[guess]
    var = "TRASH_FOLDER" if alias == "trash" else "SPAM_FOLDER"
    raise SystemExit(f"RULES uses {alias.title()} but no such folder was found; set {var} (see --list-folders)")


def list_folders() -> int:
    imap = connect()
    try:
        for name, flags in folders(imap):
            print(f"{name}    {flags}")
    finally:
        imap.logout()
    return 0


def run() -> int:
    imap = connect()
    try:
        for alias in sorted({f.lower() for f in RULES.values()} & set(SPECIAL)):
            special_folders[alias] = find_special(imap, alias)
            cats = sorted(c for c, f in RULES.items() if f.lower() == alias)
            log(f"{alias}: {', '.join(cats)} -> {special_folders[alias]}")
        move_to = {f for f in RULES.values() if f.lower() not in SPECIAL}
        targets = move_to | set(special_folders.values())
        if overlap := targets & set(MAILBOXES):
            raise SystemExit(f"MAILBOX must not include a target folder: {', '.join(sorted(overlap))}")
        if not DRY_RUN:
            for folder in move_to:
                imap.create(quote(folder))  # NO if it already exists; harmless
        for mailbox in MAILBOXES:
            if not process_mailbox(imap, mailbox):
                break
    finally:
        try:
            imap.logout()
        except Exception:  # noqa: BLE001
            pass
    return 0


def try_lock(f) -> bool:
    """Non-blocking exclusive lock, released when the file is closed or the process exits."""
    try:
        import fcntl
    except ImportError:  # Windows
        import msvcrt
        try:
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def main() -> int:
    if "--list-folders" in sys.argv[1:]:
        return list_folders()
    if Image is None and MAX_IMAGES:
        log("Pillow not installed: classifying from text only (pip install Pillow to use images)")
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with open(STATE_DIR / "lock", "a+") as lock:
        if not try_lock(lock):
            log("previous run still active, skipping")
            return 0
        return run()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\ninterrupted", file=sys.stderr)
        sys.exit(130)
