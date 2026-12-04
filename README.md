# BULK CERTIFICATE GENERATOR BOT

Generates participation certificates from the **real, editable PPTX template**
(`templates/certificate_template.pptx`) and delivers them through Telegram.
Only the recipient name and the description are replaced; background, logos,
signatures, colours and layout come straight from the template.

* **Individual mode** — `/create_individual` → description + names (each skippable) → one PNG per participant, sent separately.
* **Batch mode** — `/create_zip` wizard → one ZIP of PNGs (`EDS_SBC.zip` containing `EDS_SBC/Name.png`).

Both modes use the same engine: fresh template copy → replace placeholders → PPTX → PDF (LibreOffice) → PNG (pdftoppm).

---

## Architecture
![Architecture](imgs/Architecture.png)


---

## 1. Template analysis (what the bot looks for)

Inspected with `python pptx_processor.py` (prints every text shape, run, font, size, alignment and box size):

| Item | Shape | Details |
|---|---|---|
| Recipient name | `TextBox 13` | one run `Name of Recipient Here`, Calibri (MS) 42 pt, colour `00619C`, centred |
| Description | `TextBox 15` | one run `Description`, Calibri (MS) 23.63 pt, black, centred (box is only ~1.5 in wide) |
| Name underline | `TextBox 17` | decorative; used to centre the name and to size the maximum name width |

Placeholders are configurable (`NAME_PLACEHOLDER`, `DESCRIPTION_PLACEHOLDER` in `.env`).
Matching is done on the joined text of all runs, so placeholders split across runs still work.
If a placeholder is missing (or appears twice) generation stops with an error.

**Fitting rules**

* Name: kept at 42 pt; shrinks in 0.5 pt steps (min 16 pt) only if it would not fit the underline width.
* Description: its box is widened to the slide (side margins), text wraps automatically; font shrinks (min 12 pt)
  only if the text would run into the logos/signatures below. The limit is read from the template geometry.

**Fonts.** The template uses fonts named `Calibri (MS)`, `Unna` and `Montserrat`. The bot writes a *private*
fontconfig file (system config untouched) that maps Calibri → **Carlito** (metric-compatible) and loads the
fonts in `./fonts` (Unna, Montserrat — SIL OFL, from Google Fonts). Without this, LibreOffice substitutes a
wider font and the layout breaks.

---

## 2. Installation (Linux Mint / Ubuntu / Debian VPS)

```bash
# A. system packages
sudo apt update
sudo apt install libreoffice poppler-utils fonts-crosextra-carlito python3-venv python3-pip

# B. virtual environment
cd certificate_bot
python3 -m venv venv
source venv/bin/activate

# C. Python dependencies
pip install -r requirements.txt
```

`fonts-crosextra-carlito` provides Carlito. For Arabic/Devanagari/Kashmiri names also install
`sudo apt install fonts-noto-core`.

### Configure Telegram

1. In Telegram open **@BotFather** → `/newbot` → copy the token.
2. Get your numeric user ID from **@userinfobot**.
3. Configure:
   ```bash
   cp .env.example .env
   nano .env        # set TELEGRAM_BOT_TOKEN and OWNER_USER_ID (your own ID)
   chmod 600 .env
   ```

### Template

Put the master file at `templates/certificate_template.pptx` (already included). Verify:

```bash
python pptx_processor.py        # prints the inspection report and "OK" if both placeholders are found
```

### Run

```bash
python bot.py
```

Keep it running on a VPS with systemd (`/etc/systemd/system/certbot.service`):

```ini
[Unit]
Description=Bulk certificate generator bot
After=network-online.target

[Service]
WorkingDirectory=/opt/certificate_bot
ExecStart=/opt/certificate_bot/venv/bin/python bot.py
Restart=always
User=certbot

[Install]
WantedBy=multi-user.target
```
`sudo systemctl enable --now certbot`

---

## 3. Commands (owner only, private chat only)

This bot is for **one person**: everyone sets up their own bot (own token) and their own `OWNER_USER_ID`. Anyone else who messages it gets "Access denied".

| Command | What it does |
|---|---|
| `/start` | Welcome + command list |
| `/help` | Command documentation |
| `/create_individual` | Guided description + names, each skippable with `/skip` |
| `/skip` | Skip the current step of `/create_individual` |
| `/create_zip` | Wizard: event name → description (reuse/new) → participants → review → **CONFIRM GENERATION** / **CANCEL** |
| `/status` | Saved-description status and current batch progress |
| `/cancel` | Cancel the active wizard (or stop a running generation) |
| template commands | see section 3b |

Examples:
```
/create_individual
  -> description:  For successfully participating in the [EVENT NAME]....
  -> names:        Steve , Mother Teresa , Hawkins , Jensen Huang
```

Notes: names are separated by commas (a name itself cannot contain a comma); line breaks in descriptions become spaces;
duplicate names get `_2`, `_3` suffixes; a batch description typed in the wizard becomes the new saved default **only
after CONFIRM**; cancelling changes nothing.

---

## 3a. `/create_individual` (guided single/multiple certificates)

The single command for individual certificates (it replaces the old `/set_description` and `/set_name`).

1. **Description** - type it, or (if one is saved) tap *Use saved description* / *Enter a new description*, or send **/skip**.
2. **Name(s)** - type one or several names separated by commas, or send **/skip**.
3. The certificates are generated at once and sent as separate PNGs (no ZIP).

`/skip` leaves that part **empty** on the certificate (blank name / blank description; a certificate with no name is saved as
`certificate.png`). A newly typed description becomes the saved default; skipping or cancelling never changes the saved one.
The saved description is kept in SQLite (survives restarts) and offered for reuse next time. `/cancel` stops the wizard at any time. Starting `/create_individual` while a `/create_zip` wizard is open asks whether to
cancel and restart.

## 3b. Custom templates (multi-user)

Your template library; the built-in template (id 0) is the default.

| Command | What it does |
|---|---|
| `/upload_template [name]` | Then send **a .pptx** or **an image (PNG/JPG, as a File for best quality)** |
| `/templates` | List your templates (`>` marks the active one) |
| `/use_template <id>` | Activate a template (`0` = built-in default) |
| `/get_template <id>` | Download the template PPTX to edit it |
| `/delete_template <id>` | Remove one of your templates |
| `/cancel_upload` | Abort a pending upload |

* **PPTX upload:** must contain exactly one text box with the text `Name` and exactly one with `Description`
  (also accepted: `{{Name}}`, `[Name]`, `<Name>`, `{{Description}}`, ...). Position, font, size and colour of those
  two boxes are yours; the bot only swaps the text, fits it to the box and shrinks the font only when needed.
* **Template that already contains a real name/description (overwrite mode):** if no `Name`/`Description`
  placeholders are found, the bot lists the text boxes of your PPTX and you tap which one is the **name** and which is
  the **description**. Whatever text those boxes hold (even several lines) is overwritten for every certificate, using the
  box's existing font, size, colour and alignment. A box that is *named* `Name` / `Description` in PowerPoint's Selection
  Pane is picked up automatically, with no questions. Your original file is never changed.
* **Image upload:** the bot builds a PPTX with your image as the full-slide background (slide shape = image shape) and
  adds `Name` and `Description` boxes at a default position, then sends you that PPTX. Open it in PowerPoint, move/restyle
  the two fields, and upload it again as a PPTX.
* Every upload is checked (valid PPTX, fields present, no macros, no links to external files, size limits) and a
  **preview certificate** is rendered before the template is saved and activated. A template that cannot be rendered is rejected.
* Use fonts that exist on the server (Carlito/Calibri, Liberation, DejaVu, Noto, or add `.ttf` files to `./fonts`);
  otherwise LibreOffice substitutes another font. Image templates use Calibri.

## 4. Testing checklist

```bash
source venv/bin/activate
python -m pytest -q
```
Tests use temporary directories and a fake Telegram layer (no network, no real token). The LibreOffice tests are
skipped automatically if LibreOffice/Poppler are missing. Then try on Telegram:

1. `/status` → "NOT SET"
2. `/create_individual` → type a description, then `A,B,C` → three PNGs + summary · restart the bot · `/status` → still SET
3. `/create_individual` → "Use saved description" → names · try `/skip` on each step
4. `/create_zip` → EDS SBC → reuse/new → names → review → CONFIRM → ZIP + "GENERATION COMPLETED"
5. `/create_zip` twice → asked whether to cancel and restart · `/cancel`
6. Message the bot from a different Telegram account → "Access denied."

## 5. Security

Token and owner ID come only from `.env`; every command *and* callback checks the owner ID; groups are ignored;
callback data carries a random per-session ID (stale/replayed/other-user callbacks are refused, CONFIRM is claimed atomically);
filenames are sanitised (no path traversal, ZIP entries re-checked); each job uses a unique temp directory that is deleted
afterwards; no shell is ever invoked with user text (argument lists only); HTTP logging is reduced so the token is not logged.

## 6. Troubleshooting

| Symptom | Fix |
|---|---|
| `LibreOffice (soffice) not found` | `sudo apt install libreoffice` |
| `pdftoppm not found` | `sudo apt install poppler-utils` |
| Layout/fonts look wrong | check `fc-list \| grep -i carlito`; keep `fonts/` in the project; install `fonts-crosextra-carlito` |
| "placeholder … was not found" | the template text changed; fix `NAME_PLACEHOLDER` / `DESCRIPTION_PLACEHOLDER` in `.env` |
| Conversion times out | raise `CONVERT_TIMEOUT`; first LibreOffice start can be slow on small VPS (≥1 GB RAM advised) |
| Bot silent | check the token, that your ID is in `OWNER_USER_ID`, and that you chat in a *private* chat |
| ZIP too large | ZIPs over ~48 MB are split automatically into `_part1.zip`, `_part2.zip` ... (Telegram bot limit is 50 MB) |
| Upload failed | the ZIP is kept in `output/` on the server; the bot never reports completion when Telegram refused the upload |

## 7. Limitations

* Sessions live in memory: a bot restart discards an unfinished `/create_zip` wizard (the saved description is kept).
* One generation runs at a time (LibreOffice is heavy); other jobs wait their turn.
* Very long names (about 45+ characters) cannot fit the underline and are reported as failed rather than distorted.
* Complex scripts (Arabic, Devanagari, Kashmiri) depend on installed fallback fonts; width fitting is estimated for them.
* Telegram bot uploads are limited to 50 MB per file.
