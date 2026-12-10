# SystemOne Mailsift

**Email classification tool built on SystemOne AI models.**

SystemOne Mailsift (`s1-mailsift`) reads IMAP mail, classifies each message into a category, and moves
only the categories you explicitly route to a folder. Everything else stays where it is.

```
Scheduler ──> mailsift.py ──IMAP/TLS──> Mail server
                   │
                   └──decision request──> oMLX / OpenRouter
```

| | |
|---|---|
| **Runtime** | Python 3.10+; standard library only |
| **Optional** | Pillow, for image-aware classification |
| **Backends** | oMLX `/v1/systemone` (local) or OpenRouter Decisions (cloud) |
| **Safety** | Dry-run by default; moves only on a matching rule and confidence threshold |
| **Overlap guard** | A lock file prevents concurrent runs |

## Quick start

```bash
git clone https://github.com/Narakuku/s1-mailsift.git
cd s1-mailsift

python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt        # optional; enables image classification

cp .env.example .env
# edit IMAP_HOST, IMAP_USER, IMAP_PASS, MAILBOX, ...

python mailsift.py --list-folders      # exact folder names for MAILBOX
python mailsift.py                     # dry run: prints decisions, moves nothing
```

Set `DRY_RUN=0` in `.env` when the dry-run output looks right.

## How it works

1. Connect to the IMAP server over TLS.
2. Search the configured `MAILBOX` folders, oldest first, optionally filtered by `TARGET_TO`.
3. Ask the model for one category and a probability per category.
4. Move the message only if its winning category has a `RULES` entry and meets its threshold.
5. Leave everything else untouched and unread.

By default, only `advertising` is routed, to the folder `Ad`, and marked as read.

## Backends

### oMLX (default, local)

```dotenv
BACKEND=omlx
# API_URL=http://127.0.0.1:8000/v1/systemone
# MODEL=d3-oQ4e
```

The recommended model is `Jundot/d3-oQ4e`, the 27B decision model quantized with oMLX. It reads text
and images, and needs roughly 20 GB of memory. For smaller machines, use `vllm-sr/d3-flash` (9B).
Any chat/VLM model in oMLX also works; oMLX reads the option probabilities.

Nothing leaves your machine with this backend.

### OpenRouter (cloud)

```dotenv
BACKEND=openrouter
API_KEY=sk-or-...
# MODEL=typesafe/jev-1.14
```

The default is TypeSafe's Jev through OpenRouter's Decisions API. It reads text and images.

- **Privacy:** sender, recipient, subject, up to `BODY_CHARS` of body text, text hints
  (mail headers, link campaign tags and texts, image alt text and file names), and selected images are
  sent to OpenRouter and the model provider. Use oMLX for sensitive mail.
- **Cost:** billed per input token. Text-only email is roughly 300–600 tokens.
- **Errors:** 401/402/403/404/408/429 stop the run; other 4xx responses skip that email.

## Categories and rules

Categories compete in a single question, so keep their descriptions distinct. Only `advertising` and
the catch-all `other` are built in.

```dotenv
CATEGORY_NEWSLETTER="editorial newsletter, blog or news digest"
CATEGORY_ORDER="order confirmation, receipt, shipping update, invoice or booking"

RULES=advertising=Ad,newsletter=Ad,order=Order
MARK_READ=advertising,newsletter
```

| Goal | Configuration |
|---|---|
| Only ads (default) | `RULES=advertising=Ad` |
| Ads and newsletters | `RULES=advertising=Ad,newsletter=Ad` |
| Delete ads instead | `RULES=advertising=Trash` |
| Send spam to the spam folder | `RULES=phishing=Spam` |
| Stricter for one category | `THRESHOLD_NEWSLETTER=0.90` |
| Never move a sender | `ALLOW_FROM=mybank.com,example.org` |
| Classify everything, move nothing | `RULES=` (empty) |

- `RULES` maps `category=Folder`; missing folders are created automatically (Gmail: labels).
- `Trash` and `Spam`/`Junk` resolve to the server's real special folders. Override with
  `TRASH_FOLDER` or `SPAM_FOLDER` if auto-detection fails.
- `CATEGORY_<NAME>` adds a category. `CATEGORY_ADVERTISING` and `CATEGORY_OTHER` reword the built-ins.
- `THRESHOLD_<NAME>` overrides the global threshold for one category.
- Categories whose rules point to the same folder pool their probabilities. With
  `RULES=advertising=Ad,newsletter=Ad`, an email scored advertising 0.46 and newsletter 0.44 counts as
  0.90 for `Ad` and is moved (shown as `advertising+newsletter=0.90`). The pool must reach the highest
  threshold among its categories and beat every category outside it. Categories that go to different
  folders don't pool, because an email can only go to one place.

## What gets scanned

| Goal | `MAILBOX` | `TARGET_TO` |
|---|---|---|
| Everything in one folder | `Shopping` | *(empty)* |
| Only mail sent to an address | `INBOX` | `shopping@example.com` |
| Several folders, filtered by address | `INBOX,Shopping` | `a@example.com,b@example.com` |

Use `--list-folders` to get exact names. `MAILBOX` must not include a folder used as a `RULES` target.

With Gmail, avoid `[Gmail]/All Mail`: moving a message out of it keeps its other labels. Use `INBOX`
or a specific label instead.

## Text first, images second

Classification is a two-pass decision:

1. **Text pass.** Classify from sender, subject, body text and hints. If the answer already reaches
   `THRESHOLD` (or `THRESHOLD_<NAME>`) for its leading category or folder pool, that answer is final:
   the email is moved, or confidently belongs to a category without a rule and stays.
2. **Image pass.** Otherwise, if the email has images and a category with a rule is still plausible
   (`IMAGE_IF_RULE_P`, default `0.25`), classify again with up to `MAX_IMAGES` images.
3. **Move check.** Move only if the final answer reaches the threshold (`THRESHOLD`, default `0.80`).

So `THRESHOLD` decides both whether images are needed and whether the email moves. Embedded images are used first; linked images are
downloaded only during the image pass. Set `REMOTE_IMAGES=0` to disable that.

## Scheduling

Run it regularly after a successful dry run. Overlapping runs are skipped automatically.

**cron**

```cron
*/5 * * * * cd /path/to/s1-mailsift && .venv/bin/python mailsift.py >> logs/mailsift.log 2>&1
```

**systemd**

```ini
[Service]
Type=oneshot
WorkingDirectory=/path/to/s1-mailsift
ExecStart=/path/to/s1-mailsift/.venv/bin/python /path/to/s1-mailsift/mailsift.py
```

Pair it with a timer whose `OnCalendar` matches your preferred interval.

## Configuration

The script reads `.env` from its own directory, or the file named in `ENV_FILE`. OS environment
variables win over `.env`, so temporary overrides work:

```bash
MAX_PER_RUN=30 DRY_RUN=1 python mailsift.py
```

A value can reference another variable: `API_KEY=${OPENROUTER_API_KEY}` or
`IMAP_PASS=${MAIL_APP_PASSWORD}`. `${NAME:-default}` provides a fallback. Single-quoted values are
taken literally, which is useful for passwords containing `$`.

### Core

| Variable | Default | Description |
|---|---|---|
| `IMAP_HOST` / `IMAP_PORT` | – / `993` | IMAP server and TLS port |
| `IMAP_USER` / `IMAP_PASS` | – | IMAP account and app password |
| `MAILBOX` | `INBOX` | Folder(s) to scan, comma-separated |
| `TARGET_TO` | – | Only messages whose `To` header contains one of these addresses |
| `SINCE` | today | `today`, `all`, or a date such as `01-Jan-2024` |
| `MAX_PER_RUN` | `200` | Messages processed per folder per run |
| `DRY_RUN` | `1` | `0` actually moves messages |
| `STATE_DIR` | `.state` | Lock file and optional decision log |

### Classification

| Variable | Default | Description |
|---|---|---|
| `RULES` | `advertising=Ad` | `category=Folder`, comma-separated |
| `CATEGORY_<NAME>` | – | Add or reword a category description |
| `THRESHOLD` | `0.80` | Minimum probability required to move |
| `THRESHOLD_<NAME>` | – | Per-category threshold override |
| `ALLOW_FROM` | – | Sender substrings that are never moved |
| `MARK_READ` | `advertising` | Categories marked read when moved |
| `TRASH_FOLDER` / `SPAM_FOLDER` | auto | Explicit special-folder names |
| `LOG` | `0` | `1` appends decisions to `.state/decisions.jsonl` |

### Model

| Variable | Default | Description |
|---|---|---|
| `BACKEND` | `omlx` | `omlx` or `openrouter` |
| `API_URL` | per backend | oMLX: `http://127.0.0.1:8000/v1/systemone`; OpenRouter: Decisions API |
| `MODEL` | per backend | oMLX: `d3-oQ4e`; OpenRouter: `typesafe/jev-1.14` |
| `API_KEY` | – | Required for OpenRouter; optional for a remote oMLX |
| `API_TIMEOUT` | `300` / `60` | Request timeout in seconds (oMLX / OpenRouter) |
| `BODY_CHARS` | `1500` | Maximum body text sent to the model |

The older `OMLX_URL`, `OMLX_MODEL`, `OMLX_API_KEY` and `OMLX_TIMEOUT` names still work with
`BACKEND=omlx`.

Besides subject and body, each email also carries compact hints as text: bulk-mail headers (`List-Id`, `Precedence`, `Feedback-ID`, one-click unsubscribe), sending platform (Mailchimp, Klaviyo, SendGrid, …), `utm_*` campaign tags, call-to-action link texts ("Shop now", "View in browser"), image count, alt text and file names. About 50–150 extra tokens per email, much cheaper than an image; the model weighs them, they are not rules. Image-only emails that carry such hints get a text pass before any image is sent.

<details>
<summary><strong>Image and two-pass settings</strong></summary>

| Variable | Default | Description |
|---|---|---|
| `MAX_IMAGES` | `3` | Images per email; `0` = text only |
| `IMAGE_PX` | `1024` | Target long edge after resizing |
| `TEXT_MIN_CHARS` | `50` | Below this much visible text and no telling signals, go straight to images |
| `IMAGE_IF_RULE_P` | `0.25` | Minimum rule-category probability before trying images |
| `REMOTE_IMAGES` | `1` | `0` never downloads linked images |
| `IMAGE_MAX_ASPECT` / `IMAGE_MIN_PX` | `20` / `64` | Skip banners, spacers and icons |
| `IMAGE_MIN_SIDE` / `IMAGE_MAX_SIDE` | OpenRouter: `280` / `1568` | Model size limits |
| `IMAGE_MIN_PIXELS` / `IMAGE_MAX_PIXELS` | OpenRouter: `78400` / `2458624` | Model pixel limits |
| `IMAGE_ALIGN` | OpenRouter: `28`; oMLX: `1` | Pad sides to this multiple |
| `IMAGE_QUALITY` | `80` | JPEG quality |

Images are never enlarged. Small images are padded with white to meet the model's minimum. The
OpenRouter defaults match Jev's 28-pixel grid; adjust them for other models.

</details>

## Notes

- Keep `.env` private: `chmod 600 .env`. Prefer an app password over your account password.
- Run a dry run before and after changing categories. Overlapping descriptions split probability
  between categories, which can push both below the threshold.
- `LOG=1` is useful for reviewing results; the decision log is append-only.
- If a run is interrupted, the lock is released when the process exits.
- `--list-folders` connects to IMAP and prints every folder with its flags.

## License

MIT. See [LICENSE](LICENSE).
