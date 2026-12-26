# app.py — Render + Supabase deployment version

import os
import io
import logging
import qrcode
import csv
import zipfile
import textwrap
import tempfile
from io import BytesIO, StringIO
from datetime import datetime, timezone, timedelta

# East Africa Time (UTC+3) — used everywhere instead of now_eat()
EAT = timezone(timedelta(hours=3))
def now_eat() -> datetime:
    """Return current datetime in East Africa Time (UTC+3)."""
    return datetime.now(tz=EAT)

def fmt_eat(dt, fmt='%H:%M') -> str:
    """Format a datetime in EAT (UTC+3), converting from UTC if needed."""
    if not dt:
        return '—'
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(EAT).strftime(fmt)

import secrets
from functools import wraps
from flask import g as flask_g
from urllib.parse import quote as url_encode
from whatsapp import send_guest_card
import tmarc_invite
from tmarc_invite import link_base
from extras import _wdt, _wextra, _EAT, register_extras, render_invite_text, event_site_url, event_site_path, card_cleared, card_status, sms_allowed, recently_sent
from sms_africastalking import send_sms as at_send_sms, is_configured as at_configured
import time

from flask import (
    Flask, render_template, request, redirect, url_for, flash,
    session, jsonify, send_file, make_response, current_app
)

from werkzeug.utils import secure_filename
from dotenv import dotenv_values, load_dotenv
from PIL import Image, ImageDraw, ImageFont
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill
from openpyxl.formatting.rule import CellIsRule
from sqlalchemy.sql import func
from sqlalchemy.exc import IntegrityError

from supabase import create_client, Client
from models import Guest, Event, init_db, get_db_session
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import mm
from reportlab.lib import colors
from reportlab.platypus import (
        SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle,
        HRFlowable, KeepTogether
    )
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.enums import TA_CENTER, TA_LEFT, TA_RIGHT

# ---------------------------------------------------------------------------
# Environment Loading
# ---------------------------------------------------------------------------

flask_env = os.getenv('FLASK_ENV', 'production')

WHATSAPP_PHONE_NUMBER_ID = os.getenv("WHATSAPP_PHONE_NUMBER_ID")
WHATSAPP_ACCESS_TOKEN    = os.getenv("WHATSAPP_ACCESS_TOKEN")
WHATSAPP_VERIFY_TOKEN    = os.getenv("WHATSAPP_VERIFY_TOKEN", "wedding_webhook_secret")

if flask_env == 'development':
    current_env_file = '.env.development'
else:
    current_env_file = '.env'

if os.path.exists(current_env_file):
    config = dotenv_values(current_env_file)
    for key, value in config.items():
        if value is not None:
            os.environ[key] = value
else:
    logging.warning(f"Env file {current_env_file} not found; using existing env vars.")

# ---------------------------------------------------------------------------
# Database Configuration
# ---------------------------------------------------------------------------

DATABASE_URL = os.getenv("DATABASE_URL")
if not DATABASE_URL:
    DB_FILE      = os.getenv("DB_FILE", "guests.db")
    DATABASE_URL = f"sqlite:///./{DB_FILE}"

if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql://", 1)

# ---------------------------------------------------------------------------
# Supabase Storage Configuration
# ---------------------------------------------------------------------------

SUPABASE_URL     = os.getenv("SUPABASE_URL")
SUPABASE_KEY     = os.getenv("SUPABASE_SERVICE_KEY")
QR_BUCKET        = os.getenv("SUPABASE_QR_BUCKET",       "qr-codes")
CARDS_BUCKET     = os.getenv("SUPABASE_CARDS_BUCKET",    "guest-cards")
TEMPLATES_BUCKET = os.getenv("SUPABASE_TEMPLATES_BUCKET","card-templates")

# ---------------------------------------------------------------------------
# Default Event seed (used only when first event is auto-created from .env)
# ---------------------------------------------------------------------------
DEFAULT_WEDS_NAMES = os.getenv("EVENT_WEDS_NAMES", "the Bride & Groom")
DEFAULT_EVENT_DAY  = os.getenv("EVENT_DAY",        "Jumamosi")
DEFAULT_EVENT_DATE = os.getenv("EVENT_DATE",       "TBD")
DEFAULT_EVENT_VENUE= os.getenv("EVENT_VENUE",      "TBD")

supabase: Client = None
if SUPABASE_URL and SUPABASE_KEY:
    supabase = create_client(SUPABASE_URL, SUPABASE_KEY)
    logging.info("Supabase client initialized.")
else:
    logging.warning("SUPABASE_URL or SUPABASE_SERVICE_KEY not set — storage features disabled.")

# ---------------------------------------------------------------------------
# Flask App
# ---------------------------------------------------------------------------

app = Flask(__name__)
app.config['SECRET_KEY'] = os.getenv('SECRET_KEY')
if not app.config['SECRET_KEY']:
    raise ValueError("SECRET_KEY environment variable is not set.")

app.config['SQLALCHEMY_DATABASE_URI'] = DATABASE_URL

UPLOAD_FOLDER = "uploads"
app.config['UPLOAD_FOLDER'] = UPLOAD_FOLDER
os.makedirs(UPLOAD_FOLDER, exist_ok=True)

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logging.info(f"Using database: {DATABASE_URL}")

ADMIN_USERNAME  = os.environ.get("ADMIN_USERNAME")
ADMIN_PASSWORD  = os.environ.get("ADMIN_PASSWORD")
WORKER_USERNAME = os.environ.get("WORKER_USERNAME")
WORKER_PASSWORD = os.environ.get("WORKER_PASSWORD")

if not ADMIN_USERNAME or not ADMIN_PASSWORD:
    logging.warning("ADMIN_USERNAME or ADMIN_PASSWORD not set in environment variables!")

with app.app_context():
    init_db(app)


@app.context_processor
def inject_events():
    if not session.get('logged_in'):
        return {}
    try:
        with get_db_session() as db:
            ev  = get_active_event(db)
            evs = db.query(Event).filter_by(is_active=True).order_by(Event.id).all()
            all_evs = [{'id': e.id, 'name': e.name} for e in evs]
            return {
                'active_event_name': ev.name if ev else 'No Event',
                'all_events':        all_evs,
                'corporate':         bool(ev and ev.event_type == 'Corporate'),
            }
    except Exception:
        return {}

# ---------------------------------------------------------------------------
# Card rendering constants  (1240 × 1748 px template)
# ---------------------------------------------------------------------------

_CRIMSON_PRO_PATH = os.path.join("static","fonts","CrimsonPro-SemiBold.ttf")
_MONTSERRAT_PATH = os.path.join("static", "fonts", "Montserrat-Bold.ttf")
_POPPINS_PATH    = "/usr/share/fonts/truetype/google-fonts/Poppins-Bold.ttf"
_ROBOTO_PATH     = os.path.join("static", "fonts", "Roboto-Bold.ttf")


def _bold_font_path() -> str:
    for p in (_CRIMSON_PRO_PATH,_MONTSERRAT_PATH, _ROBOTO_PATH, _POPPINS_PATH):
        if os.path.exists(p):
            return p
    raise FileNotFoundError("No bold font found. Place Montserrat-Bold.ttf in static/fonts/.")

NAME_CENTER_X  = 303
NAME_DOTTED_Y  = 550
NAME_MAX_WIDTH = 358
NAME_SIDE_MARGIN = 30   # px kept free at the card edge

QR_SIZE   = 200
QR_MARGIN = 45
QR_X      = QR_MARGIN
QR_Y      = 1748 - QR_SIZE - QR_MARGIN

CARD_NUM_COLOR = "#185a3f"
CARD_NUM_SIZE  = 38
CARD_NUM_TOP_X = 45
CARD_NUM_TOP_Y = 50

CARD_TYPE_COLOR = "#185a3f"
CARD_TYPE_SIZE  = 36
CARD_TYPE_GAP   = 20

# ---------------------------------------------------------------------------
# Supabase helpers
# ---------------------------------------------------------------------------

def upload_to_supabase(bucket: str, filename: str, data: bytes,
                       content_type: str = "image/jpeg") -> str:
    if not supabase:
        raise RuntimeError("Supabase client not initialized.")
    supabase.storage.from_(bucket).upload(
        path=filename,
        file=data,
        file_options={"content-type": content_type, "upsert": "true"},
    )
    return supabase.storage.from_(bucket).get_public_url(filename)

def delete_from_supabase(bucket: str, filename: str):
    if not supabase:
        return
    try:
        supabase.storage.from_(bucket).remove([filename])
    except Exception as e:
        logging.warning(f"Could not delete {filename} from {bucket}: {e}")

def download_from_supabase(bucket: str, filename: str) -> bytes:
    if not supabase:
        raise RuntimeError("Supabase client not initialized.")
    return supabase.storage.from_(bucket).download(filename)

def qr_filename_from_guest(guest) -> str:
    sanitized = get_safe_filename_name_part(guest.name or "GUEST")
    return f"{guest.qr_code_id}-{sanitized}.png"

def card_filename_from_guest(guest) -> str:
    sanitized = get_safe_filename_name_part(guest.name or "GUEST")
    vid = str(guest.visual_id or 0).zfill(4)
    return f"GUEST-{vid}-{sanitized}.jpg"

# ---------------------------------------------------------------------------
# QR Code Generation
# ---------------------------------------------------------------------------

def generate_qr_bytes(data: str) -> bytes:
    qr = qrcode.QRCode(
        version=1,
        error_correction=qrcode.constants.ERROR_CORRECT_H,
        box_size=10,
        border=4,
    )
    qr.add_data(data)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    buf = BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    return buf.getvalue()

# ---------------------------------------------------------------------------
# Card Rendering
# ---------------------------------------------------------------------------

def _fit_name_font(draw, name: str, max_width: int):
    """ONE line only. Biggest font (44 down to 16) whose text fits max_width.
    Returns (font, [name]) so existing callers keep working."""
    font_path = _bold_font_path()
    for size in range(44, 15, -2):
        font = ImageFont.truetype(font_path, size)
        bbox = font.getbbox(name)
        if bbox[2] - bbox[0] <= max_width:
            return font, [name]
    return ImageFont.truetype(font_path, 16), [name]


DEFAULT_CARD_LAYOUT = {
    "card_num": {"x": 45,  "y": 50,   "size": 38, "color": "#185a3f"},
    "name":     {"cx": 303,"y": 550,  "max_width": 358, "color": "#000000"},
    "qr":       {"x": 45,  "y": 1503, "size": 200},
    "card_type":{"gap": 20, "size": 36, "color": "#185a3f"},
    "show_card_num":  True,
    "show_name":      True,
    "show_qr":        True,
    "show_card_type": True,
}

def _parse_layout(event=None) -> dict:
    import json
    base = dict(DEFAULT_CARD_LAYOUT)
    if event and getattr(event, 'card_layout_config', None):
        try:
            overrides = json.loads(event.card_layout_config)
            for k, v in overrides.items():
                if isinstance(v, dict) and isinstance(base.get(k), dict):
                    base[k] = {**base[k], **v}
                else:
                    base[k] = v
        except Exception:
            pass
    return base


def _draw_card(guest, qr_img: Image.Image, template_bytes=None, event=None) -> Image.Image:
    if template_bytes:
        img = Image.open(BytesIO(template_bytes)).convert("RGB")
    else:
        template_path = os.path.join("static", "Card Template.jpg")
        if not os.path.exists(template_path):
            raise FileNotFoundError(f"Card template not found: {template_path}")
        img = Image.open(template_path).convert("RGB")

    L    = _parse_layout(event)
    draw = ImageDraw.Draw(img)
    fp   = _bold_font_path()

    if L.get("show_card_num", True):
        cn    = L["card_num"]
        nfont = ImageFont.truetype(fp, cn.get("size", CARD_NUM_SIZE))
        draw.text((cn.get("x", CARD_NUM_TOP_X), cn.get("y", CARD_NUM_TOP_Y)),
                  f"NO. {str(guest.visual_id or 0).zfill(4)}",
                  font=nfont, fill=cn.get("color", CARD_NUM_COLOR))

    if L.get("show_name", True):
        nm       = L["name"]
        raw_name = " ".join((guest.name or "GUEST").upper().split())   # single line, tidy spaces
        cx       = nm.get("cx", NAME_CENTER_X)
        side     = nm.get("side_margin", NAME_SIDE_MARGIN)
        room     = min(2 * (cx - side), 2 * (img.width - cx - side))   # widest centred line
        limit    = max(nm.get("max_width", NAME_MAX_WIDTH), room)
        name_font, lines = _fit_name_font(draw, raw_name, limit)
        sample_bbox = name_font.getbbox("Ag")
        font_h      = sample_bbox[3] - sample_bbox[1]
        line_h      = font_h + 6
        total_h     = line_h * len(lines) - 6
        name_y      = nm.get("y", NAME_DOTTED_Y)
        block_top_y = name_y - total_h // 2
        for i, line in enumerate(lines):
            bbox   = draw.textbbox((0, 0), line, font=name_font)
            text_w = bbox[2] - bbox[0]
            draw.text((cx - text_w // 2, block_top_y + i * line_h),
                      line, font=name_font, fill=nm.get("color", "#000000"))

    if L.get("show_qr", True):
        qr      = L["qr"]
        qr_size = qr.get("size", QR_SIZE)
        img.paste(qr_img.resize((qr_size, qr_size), Image.LANCZOS),
                  (qr.get("x", QR_X), qr.get("y", QR_Y)))

        if L.get("show_card_type", True):
            ct       = L["card_type"]
            tfont    = ImageFont.truetype(fp, ct.get("size", CARD_TYPE_SIZE))
            type_lbl = "GROUP" if (guest.card_type or "").lower() == "family" \
                       else (guest.card_type or "SINGLE").upper()
            tbbox    = draw.textbbox((0, 0), type_lbl, font=tfont)
            qr_y     = qr.get("y", QR_Y)
            draw.text((qr.get("x", QR_X),
                       qr_y - (tbbox[3] - tbbox[1]) - ct.get("gap", CARD_TYPE_GAP)),
                      type_lbl, font=tfont,
                      fill=ct.get("color", CARD_TYPE_COLOR))

    return img


def _render_and_upload_card(guest, event=None) -> bool:
    """Render JPEG card for one guest and upload to Supabase. Returns True on success."""
    try:
        # Generate QR locally — no Supabase download needed
        qr_data        = generate_qr_bytes(guest.qr_code_id)
        template_bytes = _get_event_template_bytes(event)
        qr_img         = Image.open(BytesIO(qr_data))
        img            = _draw_card(guest, qr_img, template_bytes=template_bytes, event=event)
        buf            = BytesIO()
        img.save(buf, format="JPEG", quality=92)
        buf.seek(0)
        upload_to_supabase(CARDS_BUCKET, card_filename_from_guest(guest),
                           buf.getvalue(), content_type="image/jpeg")
        return True
    except Exception as e:
        logging.error(f"_render_and_upload_card failed for {guest.name}: {e}")
        return False


def _get_event_template_bytes(event) -> bytes | None:
    if not event or not event.card_template_url:
        return None
    try:
        fname = f"template_{event.slug}.jpg"
        return download_from_supabase(TEMPLATES_BUCKET, fname)
    except Exception:
        return None


def _generate_card_bytes(guest, event=None) -> bytes | None:
    """Return raw JPEG card bytes (used as fallback in send engine)."""
    try:
        # Generate QR locally — no Supabase download needed
        qr_data        = generate_qr_bytes(guest.qr_code_id)
        template_bytes = _get_event_template_bytes(event)
        qr_img         = Image.open(BytesIO(qr_data))
        img            = _draw_card(guest, qr_img, template_bytes=template_bytes, event=event)
        buf            = BytesIO()
        img.save(buf, format="JPEG", quality=92)
        buf.seek(0)
        return buf.getvalue()
    except Exception as e:
        logging.error(f"_generate_card_bytes failed for {guest.name}: {e}")
        return None


def get_guest_card_bytes(guest, event=None) -> bytes | None:
    """The stored card, or a freshly drawn one. Never falls back to the default wedding design when the
    event has its own template."""
    try:
        return download_from_supabase(CARDS_BUCKET, card_filename_from_guest(guest))
    except Exception:
        if event and event.card_template_url and not _get_event_template_bytes(event):
            return None
        return _generate_card_bytes(guest, event=event)

# ---------------------------------------------------------------------------
# Utility helpers
# ---------------------------------------------------------------------------

def to_whatsapp_number(phone):
    phone = str(phone).strip()
    if phone.startswith('+'): phone = phone[1:]
    if phone.startswith('255') and len(phone) == 12: return phone
    if phone.startswith('0'): phone = phone[1:]
    if len(phone) == 9 and phone[0] in ('7', '6'): return f"255{phone}"
    if phone.startswith('255'): return phone
    return phone

app.jinja_env.globals.update(to_whatsapp_number=to_whatsapp_number, url_encode=url_encode)

def _jinja_fmt_eat(dt, fmt='%H:%M'):
    return fmt_eat(dt, fmt) if dt else '—'
app.jinja_env.filters['fmt_eat'] = _jinja_fmt_eat
app.jinja_env.filters['zfill']   = lambda v, w: str(v).zfill(w)

def get_safe_filename_name_part(name):
    return "".join(c if c.isalnum() else '_' for c in (name or "").upper())

def normalize_card_type(card_type_input, allowed_input=None):
    card_type = (card_type_input or "").strip().lower()
    if card_type in ("s", "single"):        return "single", 1
    if card_type in ("d", "double"):        return "double", 2
    if card_type in ("f", "family", "group"):
        if allowed_input:
            try:
                a = int(allowed_input)
                if a >= 3: return "family", a
                if a == 2: return "double", 2
            except ValueError: pass
        return "family", 5
    if allowed_input:
        try:
            a = int(allowed_input)
            if a <= 1: return "single", 1
            if a == 2: return "double", 2
            return "family", a
        except ValueError: pass
    return "single", 1

def get_next_visual_id(db_session, event_id=None):
    if event_id is None:
        max_id = db_session.query(func.max(Guest.visual_id)).scalar()
        return 1 if max_id is None else int(max_id) + 1
    if event_id == 1:
        q = db_session.query(func.max(Guest.visual_id)).filter(
            Guest.event_id == event_id)
        max_id = q.scalar()
        return 1 if max_id is None else int(max_id) + 1
    base   = event_id * 10000
    q      = db_session.query(func.max(Guest.visual_id)).filter(
        Guest.visual_id >= base,
        Guest.visual_id <  base + 10000,
    )
    max_id = q.scalar()
    return base + 1 if max_id is None else int(max_id) + 1

EVENT_TYPE_LABELS = {
    "Wedding":      "HARUSI",
    "Send-Off":     "SEND-OFF",
    "Birthday":     "SIKUKUU YA KUZALIWA",
    "Conference":   "MKUTANO",
    "Confirmation": "IBADA YA KIPAIMARA",
    "Corporate":    "TUKIO LA KAMPUNI",
    "Other":        "SHEREHE",
}

def build_sms_message(guest, event=None) -> str:
    template = (getattr(event, "sms_template", None) or "").strip()
    if template:
        link = event_site_url(event, guest)
        if "{rsvp_link}" in template and not link:
            raise ValueError("The event website is OFF, so the RSVP link would not work. Turn it on in Event Website, then send again.")
        # Emojis are dropped: a single one makes every SMS part 67 characters instead of 153
        text = _sms_ascii(render_invite_text(template, guest, link))
        text = _re.sub(r"\*([^*\n]+)\*", r"\1", text)      # WhatsApp *bold* marks mean nothing in an SMS
        return "\n".join(line.strip() for line in text.split("\n"))
    weds       = (event.weds_names  if event and event.weds_names  else DEFAULT_WEDS_NAMES) or ""
    day        = (event.event_day   if event and event.event_day   else DEFAULT_EVENT_DAY)  or ""
    date       = (event.event_date  if event and event.event_date  else DEFAULT_EVENT_DATE) or ""
    venue      = (event.event_venue if event and event.event_venue else DEFAULT_EVENT_VENUE)or ""
    ev_type    = (event.event_type  if event and event.event_type  else "Wedding")
    type_label = EVENT_TYPE_LABELS.get(ev_type, ev_type.upper())
    ev_time    = (getattr(event, 'site_event_time', None) or "12:00 Jioni") if event else "12:00 Jioni"
    return (
        f"MWALIKO\n"
        f"Habari {guest.name},\n"
        f"Tafadhali pokea mwaliko wa {type_label} ya:\n"
        f"{weds.upper()}\n"
        f"Itakayofanyika {day.upper()}, {date.upper()}\n"
        f"Saa {ev_time}\n"
        f"UKUMBI: {venue.upper()}\n"
        f"\n"
        f"Namba ya Kadi: {str(guest.visual_id or 0).zfill(4)} - {(guest.card_type or 'Single').title()}\n"
        f"\n"
        f"Tafadhali Fika na kadi hii ukumbini.\n"
        f"Karibu sana!"
    )


def _sms_ascii(text: str) -> str:
    """Keep the SMS in the plain GSM alphabet (curly quotes / accents would make it bill as 70 chars per part)."""
    import unicodedata
    t = (text or "").replace("\u2019", "'").replace("\u2018", "'").replace("\u201c", '"').replace("\u201d", '"')
    t = t.replace("\u2013", "-").replace("\u2014", "-")
    return unicodedata.normalize("NFKD", t).encode("ascii", "ignore").decode("ascii")


def build_thank_you_sms(guest, event=None) -> str:
    weds = _sms_ascii((event.weds_names if event and event.weds_names else DEFAULT_WEDS_NAMES) or "")
    day  = _sms_ascii((event.event_day  if event and event.event_day  else DEFAULT_EVENT_DAY)  or "")
    date = _sms_ascii((event.event_date if event and event.event_date else DEFAULT_EVENT_DATE) or "")
    when = " ".join(p for p in (day.upper(), date.upper()) if p)
    name = _sms_ascii(guest.name or "").strip()
    first = name.split()[0] if name else ""
    siku = f" siku ya {when}" if when else ""
    contact = "Kwa huduma zetu za kadi za kidigitali, WASILIANA NASI: +255674114407"
    options = [
        f"Habari {name},\nFamilia ya {weds} inakushukuru kwa dhati kwa kuwa nasi{siku}. "
        f"Shughuli ilipendeza kwa ushirikiano wako. Mungu akubariki!\n\n{contact}",
        f"Habari {name},\nAsante kwa kuwa nasi kwenye {weds}{siku}. Mungu akubariki!\n\n{contact}",
        f"Habari {first},\nAsante kwa kuwa nasi kwenye {weds}. Mungu akubariki!\n\n{contact}",
        f"Asante sana {first}, Mungu akubariki!\n\n{contact}",
    ]
    for msg in options:            # first version that fits in 2 SMS parts (300 characters)
        if len(msg) <= 300:
            return msg
    return options[-1]
# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------

def login_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if not session.get('logged_in'):
            flash('Please log in first.', 'warning')
            return redirect(url_for('login'))
        return f(*args, **kwargs)
    return decorated_function


def _scan_link_event_id(token):
    """Event id for a working client scan link, or None (unknown, expired or turned off)."""
    if not token:
        return None
    with get_db_session() as db:
        ev = db.query(Event).filter_by(scan_token=token).first()
        return ev.id if ev and ev.is_active and int(ev.scan_until or 0) > time.time() else None


def scan_access(f):
    """Logged-in staff, or a client scan link (X-Scan-Token header) limited to its own event."""
    @wraps(f)
    def decorated_function(*args, **kwargs):
        token = request.headers.get('X-Scan-Token')
        if not token:
            return login_required(f)(*args, **kwargs)
        flask_g.scan_event_id = _scan_link_event_id(token)
        if not flask_g.scan_event_id:
            return jsonify(success=False, found=False,
                           message="This scan link has expired or was turned off."), 403
        return f(*args, **kwargs)
    return decorated_function


def admin_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if not session.get('logged_in'):
            flash('Please log in first.', 'warning')
            return redirect(url_for('login'))
        if session.get('role') != 'admin':
            flash('Admin access required.', 'danger')
            return redirect(url_for('view_all'))
        return f(*args, **kwargs)
    return decorated_function

# ---------------------------------------------------------------------------
# Event helpers
# ---------------------------------------------------------------------------

def _seed_default_event(db):
    import re
    if db.query(Event).count() == 0:
        slug = re.sub(r'[^a-z0-9]+', '-',
                      DEFAULT_WEDS_NAMES.lower()).strip('-') or 'event-1'
        ev = Event(
            name          = DEFAULT_WEDS_NAMES,
            slug          = slug,
            weds_names    = DEFAULT_WEDS_NAMES,
            event_day     = DEFAULT_EVENT_DAY,
            event_date    = DEFAULT_EVENT_DATE,
            event_venue   = DEFAULT_EVENT_VENUE,
            storage_prefix= slug,
            is_active     = True,
            created_at    = now_eat(),
        )
        db.add(ev)
        db.flush()
        db.query(Guest).filter(Guest.event_id.is_(None)).update(
            {'event_id': ev.id}, synchronize_session=False
        )
        db.commit()
        return ev
    return None


def get_active_event(db):
    if flask_g.get('scan_event_id'):              # client scan link: always its own event
        return db.get(Event, flask_g.scan_event_id)
    _seed_default_event(db)
    eid = session.get('active_event_id')
    ev  = None
    if eid:
        ev = db.get(Event, eid)
        # If the session points to an archived event, clear it
        if ev and not ev.is_active:
            ev = None
            session.pop('active_event_id', None)
    if not ev:
        # Pick the newest active event (highest ID)
        ev = db.query(Event).filter_by(is_active=True).order_by(Event.id.desc()).first()
        if ev:
            session['active_event_id'] = ev.id
    return ev


import re as _re

_QR_ID_RE = _re.compile(r"^(EV\d+-GUEST-\d+)(?:-R(\d+))?$")


def _next_qr_id(qr_id: str) -> str:
    """EV1-GUEST-0007 -> EV1-GUEST-0007-R1 -> EV1-GUEST-0007-R2 ..."""
    m = _QR_ID_RE.match(qr_id or "")
    if not m:
        return f"{qr_id or 'CARD'}-R1"
    return f"{m.group(1)}-R{int(m.group(2) or 0) + 1}"


def replace_card(guest):
    """The card TYPE changed, so the old card (printed or already sent) must stop working:
    1) the guest gets a NEW QR code id; the old QR no longer matches anyone (the scanner says 'old card'),
    2) the old QR image and the old card image are deleted and the new QR image is stored,
    3) if a card had already been sent, the guest becomes 'pending' again so 'Send pending cards' sends the new one.
    The caller commits."""
    old_qr_file = qr_filename_from_guest(guest)
    guest.qr_code_id = _next_qr_id(guest.qr_code_id)
    try:
        guest.qr_code_url = upload_to_supabase(QR_BUCKET, qr_filename_from_guest(guest),
                                               generate_qr_bytes(guest.qr_code_id), content_type="image/png")
    except Exception as e:
        logging.warning(f"New QR upload failed for {guest.name}: {e}")
    delete_from_supabase(QR_BUCKET, old_qr_file)
    delete_from_supabase(CARDS_BUCKET, card_filename_from_guest(guest))
    if guest.whatsapp_sent or guest.at_sms_sent:
        guest.whatsapp_sent  = False
        guest.whatsapp_error = None
        guest.at_sms_sent    = False
        guest.at_sms_sent_at = None      # so the duplicate guard does not block sending the new card


def card_type_for(guest, event):
    """-> 'double' when a SINGLE card has reached the Double minimum (PAID amount, contribution rule ON), else None."""
    if not event or not getattr(event, "contrib_gate", False):
        return None
    mn = int(getattr(event, "min_double", 0) or 0)
    if mn <= 0 or (guest.card_type or "single").lower() != "single":
        return None
    return "double" if int(guest.paid_amount or 0) >= mn else None


def apply_card_rules(db, event, guests=None):
    """Upgrade Single -> Double for every guest (or just the given ones) whose PAID amount reached the Double
    minimum. The old card is replaced (new QR, old one stops working). Never downgrades.
    Returns how many cards were upgraded."""
    if not event:
        return 0
    if guests is None:
        guests = db.query(Guest).filter_by(event_id=event.id).all()
    done = 0
    for g in guests:
        if card_type_for(g, event):
            g.card_type  = "double"
            g.group_size = max(2, int(g.group_size or 1))
            replace_card(g)
            done += 1
    if done:
        db.commit()
    return done


def require_event(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if not session.get('logged_in'):
            return redirect(url_for('login'))
        with get_db_session() as db:
            ev = get_active_event(db)
            if not ev:
                flash('Please create an event first.', 'warning')
                return redirect(url_for('events_list'))
        return f(*args, **kwargs)
    return decorated


# ---------------------------------------------------------------------------
# Event management routes
# ---------------------------------------------------------------------------

def _apply_template_upload(ev, file):
    """Convert an uploaded JPG/PNG to JPEG, store it in Supabase and set ev.card_template_url.
    Returns (status, message): status is None (no file chosen), True (ok) or False (failed)."""
    if not file or not file.filename:
        return None, ""
    if not file.filename.lower().endswith(('.jpg', '.jpeg', '.png')):
        return False, "Card template must be a JPG or PNG file."
    try:
        img = Image.open(BytesIO(file.read())).convert('RGB')
        buf = BytesIO()
        img.save(buf, format='JPEG', quality=95)
        url = upload_to_supabase(TEMPLATES_BUCKET, f"template_{ev.slug}.jpg",
                                 buf.getvalue(), content_type='image/jpeg')
        ev.card_template_url = url
        return True, "Card template uploaded."
    except Exception as e:
        msg = str(e)
        if 'Bucket not found' in msg or '404' in msg:
            return False, (f'Storage bucket "{TEMPLATES_BUCKET}" not found. Create it in '
                           f'Supabase (Storage -> New bucket, Public).')
        current_app.logger.error(f"Template upload error: {e}", exc_info=True)
        return False, f"Template upload failed: {msg}"

@app.route('/events')
@login_required
def events_list():
    with get_db_session() as db:
        _seed_default_event(db)
        events = db.query(Event).order_by(Event.id.desc()).all()
        active = get_active_event(db)
        evs = [{
            'id':           e.id,
            'name':         e.name,
            'slug':         e.slug,
            'event_type':   e.event_type or 'Wedding',
            'weds_names':   e.weds_names,
            'event_day':    e.event_day,
            'event_date':   e.event_date,
            'event_venue':  e.event_venue,
            'is_active':    e.is_active,
            'card_template_url': e.card_template_url or '',
            'guest_count':  db.query(Guest).filter_by(event_id=e.id).count(),
        } for e in events]
        active_id = active.id if active else None
    return render_template('events.html', events=evs, active_id=active_id)


@app.route('/events/new', methods=['GET', 'POST'])
@admin_required
def event_new():
    if request.method == 'POST':
        import re
        name = request.form.get('name', '').strip()
        if not name:
            flash('Event name is required.', 'danger')
            return redirect(url_for('event_new'))
        slug_base = re.sub(r'[^a-z0-9]+', '-', name.lower()).strip('-')
        template_ok = None
        with get_db_session() as db:
            slug = slug_base
            counter = 1
            while db.query(Event).filter_by(slug=slug).first():
                slug = f"{slug_base}-{counter}"
                counter += 1
            ev = Event(
                name                 = name,
                slug                 = slug,
                event_type           = request.form.get('event_type', 'Wedding').strip(),
                weds_names           = request.form.get('weds_names', '').strip(),
                event_day            = request.form.get('event_day',  '').strip(),
                event_date           = request.form.get('event_date', '').strip(),
                event_venue          = request.form.get('event_venue','').strip(),
                wa_phone_number_id   = request.form.get('wa_phone_number_id','').strip() or None,
                wa_access_token      = request.form.get('wa_access_token','').strip() or None,
                wa_template_name     = request.form.get('wa_template_name','event_invitation').strip() or 'event_invitation',
                wa_template_language = request.form.get('wa_template_language','sw').strip() or 'sw',
                wa_template_config   = request.form.get('wa_template_config','').strip() or None,
                card_layout_config   = request.form.get('card_layout_config','').strip() or None,
                at_username          = request.form.get('at_username','').strip() or None,
                at_api_key           = request.form.get('at_api_key','').strip() or None,
                at_sender_id         = request.form.get('at_sender_id','').strip() or None,
                sms_template         = request.form.get('sms_template','').strip() or None,
                storage_prefix       = slug,
                is_active            = True,
                created_at           = now_eat(),
            )
            template_ok, template_msg = _apply_template_upload(ev, request.files.get('template_file'))
            db.add(ev)
            db.commit()
            db.refresh(ev)
            session['active_event_id'] = ev.id
            new_id = ev.id
            flash(f'Event "{name}" created and set as active.', 'success')
            if template_ok is True:
                flash(template_msg + " Now position the name, number and QR on the card.", 'success')
            elif template_ok is False:
                flash(template_msg + " The event was saved; upload the template from Edit Event.", 'warning')
        if template_ok is True:
            return redirect(url_for('event_layout_editor', event_id=new_id))
        if template_ok is False:
            return redirect(url_for('event_edit', event_id=new_id))
        return redirect(url_for('events_list'))
    return render_template('event_form.html', event=None, title='New Event')


@app.route('/events/<int:event_id>/edit', methods=['GET', 'POST'])
@admin_required
def event_edit(event_id):
    with get_db_session() as db:
        ev = db.get(Event, event_id)
        if not ev:
            flash('Event not found.', 'danger')
            return redirect(url_for('events_list'))
        if request.method == 'POST':
            # The "Save Layout JSON" form posts only the layout: do not blank every other setting
            if 'name' not in request.form:
                ev.card_layout_config = request.form.get('card_layout_config', '').strip() or ev.card_layout_config
                db.commit()
                flash(f'Card layout for "{ev.name}" saved.', 'success')
                return redirect(url_for('event_edit', event_id=event_id))
            ev.name                 = request.form.get('name', ev.name).strip()
            ev.event_type           = request.form.get('event_type', ev.event_type or 'Wedding').strip()
            ev.weds_names           = request.form.get('weds_names', '').strip()
            ev.event_day            = request.form.get('event_day',  '').strip()
            ev.event_date           = request.form.get('event_date', '').strip()
            ev.event_venue          = request.form.get('event_venue','').strip()
            ev.wa_phone_number_id   = request.form.get('wa_phone_number_id','').strip() or None
            ev.wa_access_token      = request.form.get('wa_access_token','').strip() or None
            ev.wa_template_name     = request.form.get('wa_template_name','event_invitation').strip() or 'event_invitation'
            ev.wa_template_language = request.form.get('wa_template_language','sw').strip() or 'sw'
            ev.wa_template_config   = request.form.get('wa_template_config','').strip() or None
            ev.at_username          = request.form.get('at_username','').strip() or None
            ev.at_api_key           = request.form.get('at_api_key','').strip() or None
            ev.at_sender_id         = request.form.get('at_sender_id','').strip() or None
            ev.sms_template         = request.form.get('sms_template','').strip() or None
            # Only update layout if the form actually submitted one — never blank it out
            submitted_layout = request.form.get('card_layout_config', '').strip()
            ev.card_layout_config = submitted_layout if submitted_layout else ev.card_layout_config

            t_ok, t_msg = _apply_template_upload(ev, request.files.get('template_file'))
            if t_ok is True:
                flash(t_msg, 'success')
            elif t_ok is False:
                flash(t_msg, 'warning')

            db.commit()
            flash(f'Event "{ev.name}" updated.', 'success')
            return redirect(url_for('events_list'))
        ev_data = {
            'id': ev.id, 'name': ev.name, 'slug': ev.slug,
            'event_type': ev.event_type or 'Wedding',
            'card_template_url': ev.card_template_url or '',
            'weds_names': ev.weds_names, 'event_day': ev.event_day,
            'event_date': ev.event_date, 'event_venue': ev.event_venue,
            'wa_phone_number_id': ev.wa_phone_number_id or '',
            'wa_access_token': ev.wa_access_token or '',
            'wa_template_name': ev.wa_template_name or 'event_invitation',
            'wa_template_language': ev.wa_template_language or 'sw',
            'wa_template_config': ev.wa_template_config or '',
            'card_layout_config': ev.card_layout_config or '',
            'at_username': ev.at_username or '',
            'at_api_key': ev.at_api_key or '',
            'at_sender_id': ev.at_sender_id or '',
            'sms_template': ev.sms_template or '',
        }
    return render_template('event_form.html', event=ev_data, title='Edit Event')


@app.route('/events/<int:event_id>/setup_tmarc', methods=['POST'])
@admin_required
def event_setup_tmarc(event_id):
    with get_db_session() as db:
        ev = db.get(Event, event_id)
        if not ev:
            flash('Event not found.', 'danger')
            return redirect(url_for('events_list'))
        tmarc_invite.apply_to(ev)
        db.commit()
        session['active_event_id'] = ev.id
        flash(f'"{ev.name}" is set up as the T-MARC launch and its guest page is on.', 'success')
    return redirect(url_for('event_edit', event_id=event_id))


@app.route('/events/<int:event_id>/switch')
@login_required
def event_switch(event_id):
    with get_db_session() as db:
        ev = db.get(Event, event_id)
        if not ev:
            flash('Event not found.', 'danger')
        else:
            session['active_event_id'] = ev.id
            flash(f'Switched to: {ev.name}', 'success')
    return redirect(request.referrer or url_for('view_all'))


@app.route('/events/<int:event_id>/archive', methods=['POST'])
@admin_required
def event_archive(event_id):
    with get_db_session() as db:
        ev = db.get(Event, event_id)
        if ev:
            ev.is_active = not ev.is_active
            db.commit()
            state = 'reactivated' if ev.is_active else 'archived'
            flash(f'Event "{ev.name}" {state}.', 'success')
    return redirect(url_for('events_list'))


@app.route('/events/<int:event_id>/layout_editor')
@admin_required
def event_layout_editor(event_id):
    with get_db_session() as db:
        ev = db.get(Event, event_id)
        if not ev:
            flash('Event not found.', 'danger')
            return redirect(url_for('events_list'))
        ev_data = {
            'id':                ev.id,
            'name':              ev.name,
            'card_template_url': ev.card_template_url or '',
            'card_layout_config':ev.card_layout_config or '',
        }
    return render_template('layout_editor.html', event=ev_data)


@app.route('/events/<int:event_id>/save_layout', methods=['POST'])
@admin_required
def event_save_layout(event_id):
    import json
    data = request.get_json() or {}
    layout_json = data.get('layout_config', '')
    try:
        json.loads(layout_json)
    except Exception as e:
        return jsonify(success=False, error=f'Invalid JSON: {e}')
    with get_db_session() as db:
        ev = db.get(Event, event_id)
        if not ev:
            return jsonify(success=False, error='Event not found')
        ev.card_layout_config = layout_json
        db.commit()
    return jsonify(success=True)


@app.route('/events/<int:event_id>/preview_card')
@admin_required
def event_preview_card(event_id):
    with get_db_session() as db:
        ev = db.get(Event, event_id)
        if not ev:
            return "Event not found", 404
        template_bytes = _get_event_template_bytes(ev)

    class _DummyGuest:
        visual_id = 1
        name      = "SAMPLE GUEST"
        card_type = "single"
        group_size= 1
    try:
        _bold_font_path()
        qr_data = generate_qr_bytes("PREVIEW-QR")
        qr_img  = Image.open(BytesIO(qr_data))
        img     = _draw_card(_DummyGuest(), qr_img,
                             template_bytes=template_bytes, event=ev)
        w, h = img.size
        scale = 400 / w
        img = img.resize((400, int(h * scale)), Image.LANCZOS)
        buf = BytesIO()
        img.save(buf, format="JPEG", quality=85)
        buf.seek(0)
        from flask import Response
        return Response(buf.read(), mimetype='image/jpeg')
    except Exception as e:
        return f"Preview failed: {e}", 500


@app.route('/events/<int:event_id>/upload_template', methods=['POST'])
@admin_required
def event_upload_template(event_id):
    file = request.files.get('template_file')
    if not file or not file.filename:
        flash('No file selected.', 'danger')
        return redirect(url_for('event_edit', event_id=event_id))
    if not file.filename.lower().endswith(('.jpg', '.jpeg', '.png')):
        flash('Only JPG/PNG files are supported.', 'danger')
        return redirect(url_for('event_edit', event_id=event_id))
    with get_db_session() as db:
        ev = db.get(Event, event_id)
        if not ev:
            flash('Event not found.', 'danger')
            return redirect(url_for('events_list'))
        fname     = f"template_{ev.slug}.jpg"
        img_bytes = file.read()
        if file.filename.lower().endswith('.png'):
            from PIL import Image as PilImage
            img_obj = PilImage.open(BytesIO(img_bytes)).convert('RGB')
            buf = BytesIO()
            img_obj.save(buf, format='JPEG', quality=95)
            img_bytes = buf.getvalue()
        try:
            url = upload_to_supabase(TEMPLATES_BUCKET, fname, img_bytes,
                                     content_type='image/jpeg')
            ev.card_template_url = url
            db.commit()
            flash(f'Card template uploaded for "{ev.name}".', 'success')
        except Exception as upload_err:
            err_msg = str(upload_err)
            if 'Bucket not found' in err_msg or '404' in err_msg:
                flash(
                    f'Storage bucket "{TEMPLATES_BUCKET}" not found. '
                    f'Please create it in your Supabase dashboard under Storage → New Bucket.',
                    'danger'
                )
            else:
                flash(f'Upload failed: {err_msg}', 'danger')
            current_app.logger.error(f'Template upload error: {upload_err}')
    return redirect(url_for('event_edit', event_id=event_id))


# ---------------------------------------------------------------------------
# Routes — core
# ---------------------------------------------------------------------------

@app.route('/')
@login_required
def view_all():
    with get_db_session() as db:
        ev      = get_active_event(db)
        eid     = ev.id if ev else None
        guests  = db.query(Guest).filter_by(event_id=eid).order_by(Guest.visual_id).all()
        missing = [g for g in guests if g.visual_id is None]
        for g in missing:
            g.visual_id = get_next_visual_id(db)
            db.add(g)
        if missing:
            db.commit()
        ev_name = ev.name if ev else "No Event"
    return render_template('guests.html', guests=guests,
                           current_environment=flask_env, active_event_name=ev_name)


@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        username = request.form.get('username', '').strip()
        password = request.form.get('password', '')
        _admin_u = os.environ.get("ADMIN_USERNAME")
        _admin_p = os.environ.get("ADMIN_PASSWORD")
        _worker_u= os.environ.get("WORKER_USERNAME")
        _worker_p= os.environ.get("WORKER_PASSWORD")
        if _admin_u and _admin_p and username == _admin_u and password == _admin_p:
            session['logged_in'] = True
            session['role']      = 'admin'
            flash('Login successful.', 'success')
            return redirect(url_for('view_all'))
        elif (_worker_u and _worker_p
              and username == _worker_u
              and password == _worker_p):
            session['logged_in'] = True
            session['role']      = 'worker'
            flash('Logged in as worker.', 'success')
            return redirect(url_for('view_all'))
        flash('Invalid credentials.', 'danger')
    return render_template('login.html')


@app.route('/logout')
@login_required
def logout():
    session.pop('logged_in', None)
    session.pop('role', None)
    flash('Logged out.', 'info')
    return redirect(url_for('login'))


# -------------------- add_guest --------------------

@app.route('/add_guest', methods=['GET', 'POST'])
@admin_required
def add_guest():
    if request.method == 'POST':
        import re as _re
        name             = (request.form.get('name') or '').strip()
        phone            = to_whatsapp_number((request.form.get('phone') or '').strip())
        card_type_input  = request.form.get('card_type', 'single')
        group_size_input = request.form.get('group_size', '').strip()
        card_type, default_size = normalize_card_type(card_type_input, group_size_input)
        group_size = (int(group_size_input)
                      if card_type == 'family' and group_size_input.isdigit()
                      else default_size)

        def money(v):        # "100,000", "100000/=", "" -> int or 0
            d = _re.sub(r'[^0-9]', '', (v or '').split('.')[0])
            return int(d) if d else 0
        pledge_raw = request.form.get('pledge', '')
        paid_raw   = request.form.get('paid', '')
        pledge, paid = money(pledge_raw), money(paid_raw)

        with get_db_session() as db:
            ev  = get_active_event(db)
            eid = ev.id if ev else None
            dup = db.query(Guest).filter_by(phone=phone, event_id=eid).first()
            if dup:   # do not add; show who already has this number
                dup_info = {"id": dup.id, "name": dup.name, "phone": dup.phone,
                            "card": str(dup.visual_id or 0).zfill(4),
                            "card_type": (dup.card_type or "single").title()}
                return render_template('add_guest.html', dup=dup_info,
                                       form={"name": name, "phone": request.form.get('phone', ''),
                                             "card_type": card_type_input, "group_size": group_size_input,
                                             "pledge": pledge_raw, "paid": paid_raw})
            visual_id = get_next_visual_id(db, eid)
            qr_id     = f"EV{eid or 0}-GUEST-{visual_id:04d}"
            try:
                qr_bytes = generate_qr_bytes(qr_id)
                qr_fname = f"{qr_id}-{get_safe_filename_name_part(name or 'GUEST')}.png"
                qr_url   = upload_to_supabase(QR_BUCKET, qr_fname, qr_bytes, content_type="image/png")
            except Exception as e:
                current_app.logger.warning(f"QR upload failed: {e}")
                qr_url = ""

            db.add(Guest(name=name, phone=phone, qr_code_id=qr_id,
                         qr_code_url=qr_url, visual_id=visual_id,
                         card_type=card_type, group_size=group_size,
                         checked_in_count=0, event_id=eid,
                         pledge_amount=pledge, paid_amount=paid))
            db.commit()

            _g = db.query(Guest).filter_by(qr_code_id=qr_id).first()
            if _g and apply_card_rules(db, ev, [_g]):
                card_type, group_size = "double", _g.group_size

            money_txt = f" Pledge TSh {pledge:,}, paid TSh {paid:,}." if (pledge or paid) else ""
            flash(f"Guest '{name or phone}' added. Card: {card_type.title()}, entries: {group_size}.{money_txt}", "success")
            return redirect(url_for('view_all'))

    return render_template('add_guest.html')


# -------------------- upload_csv --------------------

@app.route('/upload_csv', methods=['GET', 'POST'])
@admin_required
def upload_csv():
    if request.method == 'POST':
        file = request.files.get('file')
        if not file or file.filename == '':
            flash("No file selected.", "danger")
            return redirect(request.url)

        import re as _re
        reader = csv.DictReader(StringIO(file.stream.read().decode("utf-8-sig")))
        added, updated, skipped = [], [], []      # lists of dicts: shown on the result page
        upgraded = 0

        def norm_row(row):   # headers like "Amount Paid" / "amount_paid" / "Card Type" all work
            return {_re.sub(r'[^a-z]', '', (k or '').lower()): (v or '').strip() for k, v in row.items()}

        def pick(r, *names):
            for n in names:
                if r.get(n):
                    return r[n]
            return ""

        def money(v):        # "100,000/=" -> 100000, "" -> None
            d = _re.sub(r'[^0-9]', '', (v or '').split('.')[0])
            return int(d) if d else None

        def normalize(raw):
            raw = (raw or "").strip().lower()
            if raw in ["s", "single"]:          return "single"
            if raw in ["d", "double"]:          return "double"
            if raw in ["f", "family", "group"]: return "family"
            return "single"

        with get_db_session() as db:
            ev  = get_active_event(db)
            eid = ev.id if ev else None
            for line_no, row in enumerate(reader, start=2):      # line 1 of the file is the header
                r         = norm_row(row)
                name      = pick(r, "name", "jina")
                raw_phone = pick(r, "phone", "phonenumber", "simu")
                if not raw_phone:
                    skipped.append(dict(line=line_no, name=name, phone="",
                                        reason="No phone number in this row"))
                    continue
                phone     = to_whatsapp_number(raw_phone)
                card_type = normalize(pick(r, "cardtype", "type"))
                if card_type == "single":   group_size = 1
                elif card_type == "double": group_size = 2
                else:
                    try:
                        group_size = max(1, int(pick(r, "allowed", "size", "groupsize")))
                    except Exception:
                        group_size = 1

                pledge  = money(pick(r, "pledge", "ahadi"))
                paid    = money(pick(r, "amountpaid", "paid", "amelipa"))
                balance = money(pick(r, "balance", "salio"))
                if pledge is None and balance is not None and paid is not None:
                    pledge = paid + balance          # file gives paid + balance only

                existing = db.query(Guest).filter_by(phone=phone, event_id=eid).first()
                if existing:                         # same phone again: update the money, keep the card
                    if pledge is None and paid is None:
                        skipped.append(dict(line=line_no, name=name, phone=phone,
                                            reason=f"Phone already registered to {existing.name or 'a guest'} "
                                                   f"(card {str(existing.visual_id or 0).zfill(4)}) and this row has no pledge/paid amounts to update"))
                        continue
                    changes = []
                    if pledge is not None:
                        if (existing.pledge_amount or 0) != pledge:
                            changes.append(f"Pledge {(existing.pledge_amount or 0):,} → {pledge:,}")
                        existing.pledge_amount = pledge
                    if paid is not None:
                        if (existing.paid_amount or 0) != paid:
                            changes.append(f"Paid {(existing.paid_amount or 0):,} → {paid:,}")
                        existing.paid_amount = paid
                    updated.append(dict(line=line_no, name=existing.name or name, phone=phone,
                                        card=str(existing.visual_id or 0).zfill(4),
                                        changes="; ".join(changes) or "No change (same amounts)"))
                    continue

                visual_id = get_next_visual_id(db, eid)
                qr_id     = f"EV{eid or 0}-GUEST-{visual_id:04d}"
                qr_fname  = f"{qr_id}-{get_safe_filename_name_part(name or 'GUEST')}.png"
                try:
                    qr_url = upload_to_supabase(QR_BUCKET, qr_fname, generate_qr_bytes(qr_id),
                                                content_type="image/png")
                except Exception as e:
                    current_app.logger.warning(f"QR upload failed for {name}: {e}")
                    qr_url = ""

                db.add(Guest(name=name, phone=phone, qr_code_id=qr_id, qr_code_url=qr_url,
                             visual_id=visual_id, card_type=card_type, group_size=group_size,
                             checked_in_count=0, event_id=eid,
                             pledge_amount=pledge or 0, paid_amount=paid or 0))
                db.flush()
                added.append(dict(line=line_no, name=name, phone=phone, card=str(visual_id).zfill(4),
                                  card_type=card_type.title(), pledge=pledge or 0, paid=paid or 0))
            db.commit()
            upgraded = apply_card_rules(db, ev)

        return render_template('csv_result.html', added=added, updated=updated, skipped=skipped, upgraded=upgraded)

    return render_template('upload_csv.html')


# -------------------- update_status --------------------

@app.route('/update_status', methods=['POST'])
@scan_access
def update_status():
    data       = request.get_json() or {}
    qr_code_id = data.get("qr_code_id")
    visual_id  = data.get("visual_id")
    if not qr_code_id and not visual_id:
        return jsonify(success=False, message="Missing qr_code_id or visual_id.")

    with get_db_session() as db:
        try:
            ev    = get_active_event(db)
            eid   = ev.id if ev else None
            guest = None
            if qr_code_id:
                guest = db.query(Guest).filter_by(qr_code_id=qr_code_id).first()
                if flask_g.get('scan_event_id') and (guest.event_id != eid if guest
                                               else not str(qr_code_id).startswith(f"EV{eid}-GUEST-")):
                    return jsonify(success=False, message="This card is not for this event.")
                if not guest:    # an OLD card whose QR was replaced when the card type changed?
                    m   = _re.match(r"^EV(\d+)-GUEST-(\d+)", str(qr_code_id))
                    cur = (db.query(Guest).filter_by(event_id=int(m.group(1)), visual_id=int(m.group(2))).first()
                           if m else None)
                    if cur and cur.qr_code_id != qr_code_id:
                        return jsonify(
                            success=False, replaced=True,
                            message=(f"OLD CARD - it was replaced by a new {(cur.card_type or '').title()} card. "
                                     f"Ask {cur.name} for the NEW card."),
                            guest={"visual_id": cur.visual_id, "name": cur.name,
                                   "card_type": (cur.card_type or "").title(),
                                   "remaining_entries": (cur.group_size or 1) - (cur.checked_in_count or 0)})
            if not guest and visual_id:
                guest = db.query(Guest).filter_by(
                    visual_id=int(visual_id), event_id=eid).first()
            if not guest:
                return jsonify(success=False, message="Guest not found.")
            if getattr(ev, "gate_scan", False) and not card_cleared(guest, ev):
                return jsonify(success=False,
                    message="Contribution incomplete — please see the organiser.",
                    guest={"visual_id": guest.visual_id, "name": guest.name,"card_type": (guest.card_type or "").title(),"remaining_entries": (guest.group_size or 1) - (guest.checked_in_count or 0)})

            remaining = guest.group_size - guest.checked_in_count
            if remaining <= 0:
                return jsonify(
                    success=False, already_entered=True,
                    message="All allowed entries have already checked in.",
                    guest={"visual_id": guest.visual_id, "name": guest.name,
                           "card_type": (guest.card_type or "").title(),
                           "rep_name": guest.rep_name or "", "rep_phone": guest.rep_phone or "", "remaining_entries": 0})
            guest.checked_in_count = (guest.checked_in_count or 0) + 1
            if guest.checked_in_count >= guest.group_size:
                guest.has_entered = True
                guest.entry_time  = now_eat()
            db.commit()
            return jsonify(
                success=True, message="Check-in successful.",
                guest={"visual_id": guest.visual_id, "name": guest.name,
                       "card_type": (guest.card_type or "").title(),
                       "rep_name": guest.rep_name or "", "rep_phone": guest.rep_phone or "", "remaining_entries": guest.group_size - guest.checked_in_count})
        except Exception as e:
            db.rollback()
            current_app.logger.exception(f"Error updating status for {qr_code_id}: {e}")
            return jsonify(success=False, message=f"An error occurred: {e}")


# -------------------- search_guests --------------------

@app.route('/search_guests')
@login_required
def search_guests():
    query = request.args.get('q', '').strip()
    with get_db_session() as db:
        ev  = get_active_event(db)
        eid = ev.id if ev else None
        if query:
            guests = db.query(Guest).filter(Guest.event_id == eid).filter(
                (Guest.name.ilike(f'%{query}%')) | (Guest.phone.ilike(f'%{query}%'))
            ).order_by(Guest.visual_id).all()
        else:
            guests = db.query(Guest).filter_by(event_id=eid).order_by(Guest.visual_id).all()

        return jsonify([{
            "id":               g.id,
            "visual_id":        g.visual_id,
            "name":             g.name,
            "phone":            g.phone,
            "qr_code_url":      g.qr_code_url,
            "has_entered":      g.has_entered,
            "checked_in_count": g.checked_in_count,
            "group_size":       g.group_size,
            "entry_time":       fmt_eat(g.entry_time, '%Y-%m-%d %H:%M:%S') if g.entry_time else 'N/A',
            "card_type":        g.card_type
        } for g in guests])


# -------------------- download_excel --------------------

@app.route('/download_excel')
@admin_required
def download_excel():
    with get_db_session() as db:
        ev     = get_active_event(db)
        eid    = ev.id if ev else None
        guests = db.query(Guest).filter_by(event_id=eid).all()

    def ct(g): return (g.card_type or "").strip().lower()
    def pledge_done(g):
        pl = int(g.pledge_amount or 0)
        return pl > 0 and int(g.paid_amount or 0) >= pl
    total_cards          = len(guests)
    single_cards         = sum(1 for g in guests if ct(g) == "single")
    double_cards         = sum(1 for g in guests if ct(g) == "double")
    family_cards         = sum(1 for g in guests if ct(g) == "family")
    total_people         = sum(g.group_size or 1 for g in guests)
    people_in            = sum(g.checked_in_count or 0 for g in guests)
    people_not_in        = total_people - people_in
    cards_with_any_entry = sum(1 for g in guests if (g.checked_in_count or 0) >= 1)
    has_pledges          = any(int(g.pledge_amount or 0) > 0 for g in guests)
    done_count           = sum(1 for g in guests if pledge_done(g))
    done_sent            = sum(1 for g in guests if pledge_done(g) and (g.whatsapp_sent or g.at_sms_sent))

    wb = Workbook()
    ws = wb.active
    ws.title      = "Guest Report"
    ws["A1"]      = "Guest Summary Report"
    ws["A1"].font = Font(size=14, bold=True)

    summary = [
        ("Total Cards (Invitations)",  total_cards),
        ("Total People (Capacity)",    total_people),
        ("─── Card Breakdown ───",     ""),
        ("Single Cards",               single_cards),
        ("Double Cards",               double_cards),
        ("Family / Group Cards",       family_cards),
        ("─── Attendance ───",         ""),
        ("People Checked In",          people_in),
        ("People Not Yet In",          people_not_in),
        ("Cards With Any Entry",       cards_with_any_entry),
        ("Cards Not Yet Scanned",      total_cards - cards_with_any_entry),
    ]
    if has_pledges:
        summary += [
            ("─── Pledges ───",           ""),
            ("Pledges Fully Paid",        done_count),
            ("Fully Paid - Card Sent",    done_sent),
            ("Fully Paid - Card Not Sent", done_count - done_sent),
        ]
    for row_num, (label, value) in enumerate(summary, start=3):
        ws[f"A{row_num}"] = label; ws[f"B{row_num}"] = value
        ws[f"A{row_num}"].font = Font(bold=True if "───" not in label else False)

    table_start = 3 + len(summary) + 1          # table starts below the summary (it used to overlap it)
    headers = ["ID", "Name", "Phone", "QR Code ID", "Check-ins", "Entry Time",
               "Visual ID", "Card Type", "Group Size", "WhatsApp", "RSVP", "AT SMS Sent", "Pledge Completed"]
    for col, h in enumerate(headers, 1):
        ws.cell(row=table_start, column=col, value=h).font = Font(bold=True)

    for i, g in enumerate(guests, start=table_start + 1):
        ws.cell(i,1,g.id);       ws.cell(i,2,g.name);      ws.cell(i,3,g.phone)
        ws.cell(i,4,g.qr_code_id)
        ws.cell(i,5,f"{g.checked_in_count or 0}/{g.group_size or 1} people")
        ws.cell(i,6,fmt_eat(g.entry_time, '%Y-%m-%d %H:%M:%S') if g.entry_time else "")
        ws.cell(i,7,g.visual_id); ws.cell(i,8,g.card_type); ws.cell(i,9,g.group_size)
        ws.cell(i,10,"Yes" if g.has_whatsapp else ("No" if g.has_whatsapp is False else "Unknown"))
        ws.cell(i,11,g.rsvp_status or "—")
        ws.cell(i,12,"Yes" if g.at_sms_sent else "No")
        ws.cell(i,13,"Yes" if pledge_done(g) else ("No" if int(g.pledge_amount or 0) > 0 else "—"))

    fdr = table_start + 1; ldr = table_start + len(guests)
    if ldr >= fdr:
        rng = f"E{fdr}:E{ldr}"
        ws.conditional_formatting.add(rng, CellIsRule(
            operator="beginsWith", formula=['"0/"'],
            fill=PatternFill(start_color="FFC7CE", end_color="FFC7CE", fill_type="solid")))

    for column in ws.columns:
        ws.column_dimensions[column[0].column_letter].width = (
            max((len(str(c.value)) for c in column if c.value), default=0) + 2)

    output = BytesIO(); wb.save(output); output.seek(0)
    return send_file(output, as_attachment=True, download_name="guest_report.xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


# -------------------- export_guests_simple --------------------

@app.route('/export_guests_simple')
@login_required
def export_guests_simple():
    fmt = request.args.get('format', 'pdf').lower()
    with get_db_session() as db:
        ev     = get_active_event(db)
        eid    = ev.id if ev else None
        guests = db.query(Guest).filter_by(event_id=eid).order_by(Guest.visual_id).all()
        rows = [
            (str(g.visual_id or 0).zfill(4), g.name or '', g.phone or '', (g.card_type or '').title())
            for g in guests
        ]

        corp = bool(ev and ev.event_type == 'Corporate')

    headers = ['Card Number', 'Name', 'Phone Number', 'Card Type']
    if corp:                                  # no single/double for corporate events
        headers, rows = headers[:3], [r[:3] for r in rows]

    if fmt == 'csv':
        si = StringIO()
        writer = csv.writer(si)
        writer.writerow(headers)
        writer.writerows(rows)
        output = make_response(si.getvalue())
        output.headers['Content-Disposition'] = 'attachment; filename=guests_list.csv'
        output.headers['Content-Type'] = 'text/csv'
        return output

    buf = BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4,
                            leftMargin=15*mm, rightMargin=15*mm,
                            topMargin=20*mm, bottomMargin=20*mm)

    C_GREEN = colors.HexColor("#185a3f")
    C_GOLD  = colors.HexColor("#c9a84c")
    C_LIGHT = colors.HexColor("#f0f7f4")

    S_TITLE = ParagraphStyle('title', fontSize=16, textColor=C_GREEN,
                              alignment=TA_CENTER, spaceAfter=4)
    S_SUB   = ParagraphStyle('sub',   fontSize=9,  textColor=colors.grey,
                              alignment=TA_CENTER, spaceAfter=12)

    col_widths = [30*mm, 70*mm, 45*mm, 30*mm][:len(headers)]
    table_data = [headers] + list(rows)

    t = Table(table_data, colWidths=col_widths, repeatRows=1)
    t.setStyle(TableStyle([
        ('BACKGROUND',  (0,0), (-1,0),  C_GREEN),
        ('TEXTCOLOR',   (0,0), (-1,0),  colors.white),
        ('FONTNAME',    (0,0), (-1,0),  'Helvetica-Bold'),
        ('FONTSIZE',    (0,0), (-1,0),  10),
        ('ALIGN',       (0,0), (-1,-1), 'CENTER'),
        ('VALIGN',      (0,0), (-1,-1), 'MIDDLE'),
        ('ROWBACKGROUNDS', (0,1), (-1,-1), [colors.white, C_LIGHT]),
        ('FONTSIZE',    (0,1), (-1,-1), 9),
        ('GRID',        (0,0), (-1,-1), 0.5, C_GOLD),
        ('ROWHEIGHT',   (0,0), (-1,-1), 7*mm),
    ]))

    story = [
        Paragraph('Guest List', S_TITLE),
        Paragraph(f'Generated {now_eat().strftime("%d %B %Y, %H:%M")} · {len(rows)} guests', S_SUB),
        t,
    ]
    doc.build(story)
    buf.seek(0)
    return send_file(buf, as_attachment=True, download_name='guests_list.pdf',
                     mimetype='application/pdf')


# -------------------- zip_qr_codes_web --------------------

@app.route('/zip_qr_codes_web')
@login_required
def zip_qr_codes_web():
    with get_db_session() as db:
        ev     = get_active_event(db)
        eid    = ev.id if ev else None
        guests = db.query(Guest).filter_by(event_id=eid).all()
    buf = BytesIO()
    with zipfile.ZipFile(buf, 'w') as zf:
        for guest in guests:
            if not guest.qr_code_url: continue
            try:
                zf.writestr(qr_filename_from_guest(guest),
                            download_from_supabase(QR_BUCKET, qr_filename_from_guest(guest)))
            except Exception as e:
                current_app.logger.warning(f"Could not fetch QR for {guest.name}: {e}")
    buf.seek(0)
    return send_file(buf, download_name='qr_codes.zip', as_attachment=True,
                     mimetype='application/zip')


# -------------------- edit_guest --------------------

@app.route('/edit_guest/<int:guest_id>', methods=['GET', 'POST'])
@admin_required
def edit_guest(guest_id):
    with get_db_session() as db:
        try:
            guest = db.query(Guest).filter(Guest.id == guest_id).first()
            if not guest:
                flash("Guest not found.", "danger")
                return redirect(url_for('view_all'))

            if request.method == 'POST':
                guest.name        = request.form.get('name', guest.name).strip()
                guest.phone       = to_whatsapp_number(request.form.get('phone', guest.phone))
                guest.has_entered = 'has_entered' in request.form
                new_card_type_raw = request.form.get('card_type', guest.card_type)
                group_size_raw    = request.form.get('group_size', '').strip()
                new_card_type, _  = normalize_card_type(new_card_type_raw, group_size_raw or None)

                if new_card_type == "family":
                    try:
                        new_group_size = max(1, int(request.form.get('group_size', '').strip()))
                    except:
                        flash("Invalid group size for family card.", "danger")
                        return redirect(request.url)
                    if new_group_size < guest.checked_in_count:
                        flash(f"Group size cannot be less than checked-in count ({guest.checked_in_count}).", "danger")
                        return redirect(request.url)
                elif new_card_type == "single":
                    new_group_size = 1
                    if guest.checked_in_count > 1:
                        flash("Guest already used more scans than a single card allows.", "danger")
                        return redirect(request.url)
                elif new_card_type == "double":
                    new_group_size = 2
                    if guest.checked_in_count > 2:
                        flash("Guest already used more scans than a double card allows.", "danger")
                        return redirect(request.url)
                else:
                    flash("Unknown card type.", "danger")
                    return redirect(request.url)

                type_changed     = (guest.card_type or "").lower() != new_card_type
                guest.card_type  = new_card_type
                guest.group_size = new_group_size
                if type_changed:
                    replace_card(guest)          # new QR: the old card stops working
                db.commit()
                if type_changed:
                    flash('Card type changed. A NEW QR code was created and the old card no longer works. '
                          'Send the new card to this guest.', 'warning')
                else:
                    flash('Guest updated successfully.', 'success')
                return redirect(url_for('view_all'))

            return render_template('edit_guest.html', guest=guest)

        except Exception as e:
            db.rollback()
            flash(f'Error updating guest: {e}', 'danger')
            current_app.logger.error(f"Error updating guest {guest_id}: {e}", exc_info=True)
            return redirect(url_for('view_all'))


# -------------------- regenerate_qr_codes --------------------
@app.route('/regenerate_qr_codes')
@admin_required
def regenerate_qr_codes():
    with get_db_session() as db:
        try:
            ev     = get_active_event(db)
            eid    = ev.id if ev else None
            guests = db.query(Guest).filter_by(event_id=eid).all()
            for guest in guests:
                if guest.visual_id is None:
                    guest.visual_id = get_next_visual_id(db)
                vid      = str(guest.visual_id).zfill(4)
                _m       = _QR_ID_RE.match(guest.qr_code_id or "")
                rev      = int(_m.group(2)) if (_m and _m.group(2)) else 0     # keep the revision: replaced cards stay replaced
                qr_id    = f"EV{eid or 0}-GUEST-{vid}" + (f"-R{rev}" if rev else "")
                qr_bytes = generate_qr_bytes(qr_id)
                qr_url   = upload_to_supabase(QR_BUCKET, qr_filename_from_guest(guest),
                                              qr_bytes, content_type="image/png")
                guest.qr_code_id  = qr_id
                guest.qr_code_url = qr_url
            db.commit()
            flash("QR codes regenerated.", "success")
        except Exception as e:
            db.rollback()
            flash(f"Error regenerating QR codes: {e}", "danger")
            current_app.logger.error(f"Error regenerating QR codes: {e}", exc_info=True)
    return redirect(url_for('view_all'))


@app.route('/scan_qr')
@login_required
def scan_qr():
    link = None
    with get_db_session() as db:
        ev   = get_active_event(db)
        reps = bool(ev and ev.event_type == 'Corporate')
    if session.get('role') == 'admin':
        with get_db_session() as db:
            ev = get_active_event(db)
            if ev:
                on    = bool(ev.scan_token and int(ev.scan_until or 0) > time.time())
                start = _wdt(_wextra(ev).get('wedding_dt')) or now_eat()
                link  = dict(event=ev.name, base=link_base(ev),
                             path=url_for('client_scan', token=ev.scan_token) if on else '',
                             until=datetime.fromtimestamp(ev.scan_until, _EAT).strftime('%d %b %Y %H:%M') if on else '',
                             default=(max(start, now_eat()) + timedelta(days=1)).strftime('%Y-%m-%dT06:00'))
    return render_template('scan_qr.html', link=link, reps=reps)


@app.route('/scan_link', methods=['POST'])
@admin_required
def scan_link_save():
    with get_db_session() as db:
        ev = get_active_event(db)
        if not ev:
            flash('Please create an event first.', 'warning')
            return redirect(url_for('events_list'))
        if request.form.get('action') == 'off':
            ev.scan_token, ev.scan_until = None, 0
            flash('The client scan link is turned off.', 'success')
        else:
            until = _wdt(request.form.get('until'))
            if not until or until.timestamp() <= time.time():
                flash('Choose a future date and time for the scan link to stop working.', 'danger')
                return redirect(url_for('scan_qr'))
            ev.scan_token, ev.scan_until = secrets.token_urlsafe(18), int(until.timestamp())
            flash('Client scan link created.', 'success')
        db.commit()
    return redirect(url_for('scan_qr'))


@app.route('/scan/<token>')
def client_scan(token):
    """Check-in screen for the client: no login, one event, expires."""
    eid = _scan_link_event_id(token)
    if not eid:
        return ("<h2 style='font-family:sans-serif;text-align:center;margin:20vh 1rem'>"
                "This scan link has expired or was turned off.</h2>"), 404
    with get_db_session() as db:
        ev   = db.get(Event, eid)
        name, reps = ev.name, ev.event_type == 'Corporate'
    resp = current_app.make_response(render_template('scan_qr.html', scan_token=token, scan_event=name, reps=reps))
    resp.headers['Referrer-Policy'] = 'no-referrer'
    resp.headers['Cache-Control']   = 'private, no-store'
    return resp


# -------------------- delete_guest --------------------

@app.route('/delete_guest/<int:guest_id>', methods=['GET'])
@admin_required
def delete_guest(guest_id):
    with get_db_session() as db:
        try:
            guest = db.get(Guest, guest_id)
            if not guest:
                flash("Guest not found.", "danger")
                return redirect(url_for('view_all'))
            delete_from_supabase(QR_BUCKET,    qr_filename_from_guest(guest))
            delete_from_supabase(CARDS_BUCKET, card_filename_from_guest(guest))
            db.delete(guest)
            db.commit()
            flash('Guest and associated files deleted.', 'success')
        except Exception as e:
            db.rollback()
            flash(f'Error deleting guest: {e}', 'danger')
            current_app.logger.error(f"Error deleting guest {guest_id}: {e}", exc_info=True)
    return redirect(url_for('view_all'))



# ===========================================================================
# CARD GENERATION
# ===========================================================================

@app.route('/generate_guest_cards')
@admin_required
def generate_guest_cards():
    with get_db_session() as db:
        ev  = get_active_event(db)
        eid = ev.id if ev else None
        has_event_template  = bool(ev and ev.card_template_url)
        has_global_template = os.path.exists(os.path.join("static", "Card Template.jpg"))
        if not has_event_template and not has_global_template:
            return jsonify(success=False,
                           error="No card template found. Upload one in Event Settings or add the global Card Template.jpg."), 500
        try:
            _bold_font_path()
        except FileNotFoundError as e:
            return jsonify(success=False, error=str(e)), 500
        apply_card_rules(db, ev)        
        guests = db.query(Guest).filter_by(event_id=eid).order_by(Guest.visual_id).all()
        ids    = [g.visual_id for g in guests if g.qr_code_url]
    return jsonify(success=True, visual_ids=ids, total=len(ids),
                   using_event_template=has_event_template)


@app.route('/generate_card/<int:visual_id>', methods=['POST'])
@login_required
def generate_card(visual_id):
    with get_db_session() as db:
        guest = db.query(Guest).filter_by(visual_id=visual_id).first()
        if not guest:
            return jsonify(success=False, visual_id=visual_id,
                           error="Guest not found"), 404
        if not guest.qr_code_url:
            return jsonify(success=False, visual_id=visual_id,
                           error="No QR code — regenerate QR codes first"), 400
        ev = get_active_event(db)
        ok = _render_and_upload_card(guest, event=ev)
    if ok:
        return jsonify(success=True, visual_id=visual_id, name=guest.name)
    return jsonify(success=False, visual_id=visual_id,
                   error="Card rendering failed — check server logs"), 500


@app.route('/generate_cards_page')
@admin_required
def generate_cards_page():
    return render_template('generate_cards.html')


# -------------------- download_card_by_id --------------------

@app.route('/download_card_by_id/<int:visual_id>')
@login_required
def download_card_by_id(visual_id):
    with get_db_session() as db:
        try:
            guest = db.query(Guest).filter_by(visual_id=visual_id).first()
            if not guest:
                flash("Guest not found.", "danger")
                return redirect(url_for('view_all'))

            ev             = get_active_event(db)
            apply_card_rules(db, ev, [guest])
            template_bytes = _get_event_template_bytes(ev)
            qr_data        = generate_qr_bytes(guest.qr_code_id)
            qr_img         = Image.open(BytesIO(qr_data))
            img            = _draw_card(guest, qr_img, template_bytes=template_bytes, event=ev)
            buf            = BytesIO()
            img.save(buf, format="JPEG", quality=92)
            buf.seek(0)
            vid = str(guest.visual_id or 0).zfill(4)
            return send_file(buf, as_attachment=True,
                             download_name=f"Guest-{vid}.jpg",
                             mimetype="image/jpeg")
        except Exception as e:
            flash(f"Error generating card: {e}", "danger")
            current_app.logger.error(f"Error downloading card: {e}", exc_info=True)
            return redirect(url_for('view_all'))


# -------------------- download_all_cards --------------------

@app.route('/download_all_cards')
@login_required
def download_all_cards():
    try:
        with get_db_session() as db:
            ev     = get_active_event(db)
            eid    = ev.id if ev else None
            apply_card_rules(db, ev)
            guests = db.query(Guest).filter_by(event_id=eid).order_by(Guest.visual_id).all()
            guest_snapshots = [
                {
                    "visual_id":  g.visual_id,
                    "name":       g.name,
                    "phone":      g.phone,
                    "card_type":  g.card_type,
                    "group_size": g.group_size,
                    "qr_code_id": g.qr_code_id,
                    "card_fname": card_filename_from_guest(g),
                }
                for g in guests
            ]

        if not guest_snapshots:
            flash("No guests found.", "warning")
            return redirect(url_for('view_all'))

        with get_db_session() as db2:
            active_ev = get_active_event(db2)
        active_tmpl_bytes = _get_event_template_bytes(active_ev) if active_ev else None

        zip_buffer = BytesIO()
        count  = 0
        errors = []

        with zipfile.ZipFile(zip_buffer, 'w', zipfile.ZIP_DEFLATED) as zf:
            for snap in guest_snapshots:
                try:
                    qr_data = generate_qr_bytes(snap["qr_code_id"])

                    class _G:
                        pass
                    g            = _G()
                    g.visual_id  = snap["visual_id"]
                    g.name       = snap["name"]
                    g.phone      = snap["phone"]
                    g.card_type  = snap["card_type"]
                    g.group_size = snap["group_size"]

                    qr_img = Image.open(BytesIO(qr_data))
                    card   = _draw_card(g, qr_img, template_bytes=active_tmpl_bytes, event=active_ev)
                    buf    = BytesIO()
                    card.save(buf, format="JPEG", quality=92)
                    zf.writestr(snap["card_fname"], buf.getvalue())
                    count += 1

                except Exception as e:
                    current_app.logger.warning(
                        f"Skipped card for guest {snap['visual_id']} ({snap['name']}): {e}"
                    )
                    errors.append(snap["name"])

        if count == 0:
            flash("Could not generate any cards. Check the card template and logs.", "danger")
            return redirect(url_for('view_all'))

        if errors:
            flash(f"Downloaded {count} cards. Skipped {len(errors)}: {', '.join(errors)}", "warning")

        zip_buffer.seek(0)
        response = make_response(zip_buffer.read())
        response.headers['Content-Type'] = 'application/zip'
        response.headers['Content-Disposition'] = 'attachment; filename="invitation_cards.zip"'
        return response

    except Exception as e:
        current_app.logger.exception(f"download_all_cards failed: {e}")
        flash(f"Error: {e}", "danger")
        return redirect(url_for('view_all'))


# -------------------- guest_report --------------------

@app.route('/guest_report_data')
@login_required
def guest_report_data():
    with get_db_session() as db:
        ev     = get_active_event(db)
        eid    = ev.id if ev else None
        guests = db.query(Guest).filter_by(event_id=eid).order_by(Guest.visual_id).all()

    def g_dict(g):
        return {
            "name":             g.name,
            "visual_id":        g.visual_id,
            "card_type":        g.card_type,
            "group_size":       g.group_size,
            "checked_in_count": g.checked_in_count,
            "rsvp_status":      g.rsvp_status,
            "entry_time":       fmt_eat(g.entry_time, '%H:%M') if g.entry_time else None,
        }

    total_cards   = len(guests)
    single_cards  = sum(1 for g in guests if (g.card_type or '') == 'single')
    double_cards  = sum(1 for g in guests if (g.card_type or '') == 'double')
    family_cards  = sum(1 for g in guests if (g.card_type or '') == 'family')
    total_people  = sum(g.group_size or 1 for g in guests)
    people_in     = sum(g.checked_in_count or 0 for g in guests)
    people_not_in = total_people - people_in
    entered     = [g for g in guests if (g.checked_in_count or 0) >= 1]
    not_entered = [g for g in guests if (g.checked_in_count or 0) == 0]
    attending   = [g for g in guests if g.rsvp_status == 'attending']
    declined    = [g for g in guests if g.rsvp_status == 'not_attending']
    no_rsvp     = [g for g in guests if not g.rsvp_status]
    wa_sent     = [g for g in guests if g.whatsapp_sent]
    wa_pending  = [g for g in guests if not g.whatsapp_sent]
    sms_sent    = [g for g in guests if g.at_sms_sent]

    return jsonify({
        "total_guests":       total_cards,
        "total_cards":        total_cards,
        "single_cards":       single_cards,
        "double_cards":       double_cards,
        "family_cards":       family_cards,
        "entered_guests":     len(entered),
        "not_entered_guests": len(not_entered),
        "total_people":       total_people,
        "people_in":          people_in,
        "people_not_in":      people_not_in,
        "attending":          len(attending),
        "not_attending":      len(declined),
        "no_rsvp":            len(no_rsvp),
        "wa_sent":            len(wa_sent),
        "wa_pending":         len(wa_pending),
        "sms_sent":           len(sms_sent),
        "entered_list":       [g_dict(g) for g in entered],
        "not_entered_list":   [g_dict(g) for g in not_entered],
        "attending_list":     [g_dict(g) for g in attending],
        "declined_list":      [g_dict(g) for g in declined],
        "no_rsvp_list":       [g_dict(g) for g in no_rsvp],
        "wa_sent_list":       [g_dict(g) for g in wa_sent],
        "wa_pending_list":    [g_dict(g) for g in wa_pending],
    })


@app.route('/lookup_guest')
@scan_access
def lookup_guest():
    """Look up a guest by visual_id without checking them in."""
    visual_id = request.args.get('visual_id', '').strip()
    if not visual_id:
        return jsonify(found=False)
    with get_db_session() as db:
        ev  = get_active_event(db)
        eid = ev.id if ev else None
        vid = int(visual_id)
        # Try exact match first
        guest = db.query(Guest).filter_by(visual_id=vid, event_id=eid).first()
        # If not found and short number, try with event offset
        if not guest and ev and vid <= 9999:
            offset_vid = ev.id * 10000 + vid
            guest = db.query(Guest).filter_by(visual_id=offset_vid, event_id=eid).first()
        if not guest:
            return jsonify(found=False)
        return jsonify(
            found=True,
            visual_id=guest.visual_id,
            name=guest.name,
            card_type=guest.card_type or 'single',
            group_size=guest.group_size or 1,
            checked_in_count=guest.checked_in_count or 0,
            remaining=(guest.group_size or 1) - (guest.checked_in_count or 0),
            rep_name=guest.rep_name or '', rep_phone=guest.rep_phone or '',
        )


# -------------------- representatives and attendee list --------------------

@app.route('/representative', methods=['POST'])
@scan_access
def save_representative():
    """Record who came in a guest's place. An empty name removes the representative."""
    data  = request.get_json(silent=True) or {}
    name  = " ".join(str(data.get('name') or '').split())[:120]
    phone = " ".join(str(data.get('phone') or '').split())[:30]
    try:
        vid = int(data.get('visual_id'))
    except (TypeError, ValueError):
        return jsonify(success=False, message="Missing card number."), 400
    if phone and not name:
        return jsonify(success=False, message="Enter the representative's name."), 400
    with get_db_session() as db:
        ev    = get_active_event(db)
        guest = db.query(Guest).filter_by(visual_id=vid, event_id=ev.id).first() if ev else None
        if not guest:
            return jsonify(success=False, message="Guest not found."), 404
        guest.rep_name, guest.rep_phone = name or None, phone or None
        db.commit()
    return jsonify(success=True, name=name, phone=phone)


def _is_tester(guest) -> bool:
    """The team's own test guest (named TESTER) is left out of corporate reports."""
    return (guest.name or '').strip().lower().split(' ')[0] == 'tester'


def _corporate_tracking(db):
    """(event, tiles, rows) for the active corporate event, or (event, None, None) for any other event."""
    ev = get_active_event(db)
    if not ev or ev.event_type != 'Corporate':
        return ev, None, None
    rows = []
    for g in db.query(Guest).filter_by(event_id=ev.id).order_by(Guest.visual_id).all():
        if _is_tester(g):
            continue
        sent    = bool(g.at_sms_sent or g.whatsapp_sent)
        failed  = not sent and bool(g.at_sms_error or g.whatsapp_error)
        sent_at = (g.at_sms_sent_at if g.at_sms_sent else g.whatsapp_sent_at) if sent else None
        reply   = {'attending': 'Confirmed', 'not_attending': 'Declined'}.get(g.rsvp_status, 'No reply')
        came    = (g.checked_in_count or 0) >= 1
        rows.append(dict(
            card=str(g.visual_id or 0).zfill(4), name=g.name or '', phone=g.phone or '',
            sent='Sent' if sent else ('Failed' if failed else 'Not sent'),
            sent_at=fmt_eat(sent_at, '%d %b %H:%M') if sent_at else '',
            reply=reply, reply_at=fmt_eat(g.rsvp_at, '%d %b %H:%M') if g.rsvp_at and g.rsvp_status else '',
            rep=', '.join(x for x in (g.rep_name, g.rep_phone) if x),
            arrived=(fmt_eat(g.entry_time, '%d %b %H:%M') if g.entry_time else 'Yes') if came else '',
            tags=' '.join(['all', 'sent' if sent else 'unsent',
                           {'Confirmed': 'yes', 'Declined': 'no'}.get(reply, 'none')] + (['in'] if came else []))))
    tiles = [(k, label, sum(1 for r in rows if k in r['tags'].split())) for k, label in (
        ('all', 'Invited guests'), ('sent', 'Invitations sent'), ('unsent', 'Not sent yet'),
        ('yes', 'Confirmed'), ('no', 'Declined'), ('none', 'No reply yet'), ('in', 'Arrived'))]
    return ev, tiles, rows


@app.route('/corporate_report')
@login_required
def corporate_report():
    with get_db_session() as db:
        ev, tiles, rows = _corporate_tracking(db)
        if rows is None:
            return redirect(url_for('guest_report'))
        name = ev.weds_names or ev.name
    return render_template('corporate_report.html', event_name=name, tiles=tiles, rows=rows,
                           now=now_eat().strftime('%d %b %Y, %H:%M'))


# The table on the tracking page: (heading, row key, Excel width, PDF width in mm)
_TRACKING_COLS = (("No.", None, 6, 10), ("Card no.", 'card', 11, 17), ("Name", 'name', 34, 56), ("Phone", 'phone', 17, 29),
                  ("Invitation", 'sent', 12, 19), ("Sent on", 'sent_at', 15, 24), ("Reply", 'reply', 13, 21),
                  ("Replied on", 'reply_at', 15, 24), ("Representative", 'rep', 34, 47), ("Arrived", 'arrived', 15, 24))


@app.route('/corporate_report.<fmt>')
@login_required
def corporate_report_file(fmt):
    """The full tracking table, with the totals above it, as Excel or PDF."""
    if fmt not in ('xlsx', 'pdf'):
        return "Not found", 404
    with get_db_session() as db:
        ev, tiles, rows = _corporate_tracking(db)
        if rows is None:
            return redirect(url_for('guest_report'))
        title, slug = ev.weds_names or ev.name, ev.slug
    heads = [c[0] for c in _TRACKING_COLS]
    table = [[i] + [r[c[1]] or ('No' if c[1] == 'arrived' else '') for c in _TRACKING_COLS[1:]] for i, r in enumerate(rows, 1)]
    stamp = f"Generated {now_eat().strftime('%d %b %Y, %H:%M')}"
    fname = f"Invitation_tracking_{slug}.{fmt}"

    if fmt == 'xlsx':
        wb = Workbook(); ws = wb.active; ws.title = "Invitation tracking"
        ws['A1'] = f"Invitation tracking - {title}"; ws['A1'].font = Font(size=14, bold=True)
        ws['A2'] = stamp
        ws['A3'] = "   |   ".join(f"{label}: {n}" for _k, label, n in tiles); ws['A3'].font = Font(bold=True)
        for c, (h, _key, w, _mm) in enumerate(_TRACKING_COLS, 1):
            cell = ws.cell(row=5, column=c, value=h)
            cell.font, cell.fill = Font(bold=True, color="FFFFFF"), PatternFill("solid", start_color="185A3F")
            ws.column_dimensions[chr(64 + c)].width = w
        for y, line in enumerate(table, 6):
            for c, v in enumerate(line, 1):
                cell = ws.cell(row=y, column=c, value=v)
                if c > 1:
                    cell.data_type, cell.number_format = 's', '@'     # text: keeps digits, never runs as a formula
        ws.freeze_panes = "A6"; ws.auto_filter.ref = f"A5:J{len(table) + 5}"
        ws.page_setup.orientation = 'landscape'; ws.page_setup.fitToWidth = 1; ws.page_setup.fitToHeight = 0
        ws.sheet_properties.pageSetUpPr.fitToPage = True; ws.print_title_rows = '5:5'
        out = BytesIO(); wb.save(out); out.seek(0)
        return send_file(out, as_attachment=True, download_name=fname,
                         mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")

    from xml.sax.saxutils import escape
    from reportlab.lib.pagesizes import landscape
    green = colors.HexColor("#185a3f")
    s_t   = ParagraphStyle('t', fontName='Helvetica-Bold', fontSize=14, leading=18, textColor=green)
    s_s   = ParagraphStyle('s', fontName='Helvetica', fontSize=9, leading=13, textColor=colors.HexColor("#4b5563"))
    s_c   = ParagraphStyle('c', fontName='Helvetica', fontSize=8.5, leading=10.5)
    s_n   = ParagraphStyle('n', parent=s_c, fontName='Helvetica-Bold')
    s_h   = ParagraphStyle('h', parent=s_n, textColor=colors.white)
    s_r   = {'Confirmed': ParagraphStyle('y', parent=s_n, textColor=colors.HexColor("#15803d")),
             'Declined':  ParagraphStyle('d', parent=s_n, textColor=colors.HexColor("#b91c1c"))}
    s_b   = ParagraphStyle('b', fontName='Helvetica-Bold', fontSize=15, leading=18, alignment=TA_CENTER, textColor=green)
    s_l   = ParagraphStyle('l', fontName='Helvetica', fontSize=8, leading=10, alignment=TA_CENTER)
    data  = [[Paragraph(h, s_h) for h in heads]]
    for line in table:
        data.append([Paragraph(escape(str(v)), s_n if c == 2 else s_r.get(v, s_c) if c == 6 else s_c)
                     for c, v in enumerate(line)])
    grid = Table(data, colWidths=[c[3] * mm for c in _TRACKING_COLS], repeatRows=1)
    grid.setStyle(TableStyle([('BACKGROUND', (0, 0), (-1, 0), green), ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
                              ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.HexColor("#f0f7f4")]),
                              ('LINEBELOW', (0, 0), (-1, -1), 0.4, colors.HexColor("#d1d5db")),
                              ('LEFTPADDING', (0, 0), (-1, -1), 4), ('RIGHTPADDING', (0, 0), (-1, -1), 3)]))
    totals = Table([[Paragraph(str(n), s_b) for _k, _l, n in tiles], [Paragraph(l, s_l) for _k, l, _n in tiles]],
                   colWidths=[271 / len(tiles) * mm] * len(tiles))
    totals.setStyle(TableStyle([('BOX', (0, 0), (-1, -1), 0.5, colors.HexColor("#d1d5db")),
                                ('LINEAFTER', (0, 0), (-2, -1), 0.5, colors.HexColor("#d1d5db"))]))

    def footer(canvas, doc):
        canvas.setFont('Helvetica', 8); canvas.setFillColor(colors.grey)
        canvas.drawRightString(landscape(A4)[0] - 13*mm, 8*mm, f"Page {doc.page}")
    out = BytesIO()
    SimpleDocTemplate(out, pagesize=landscape(A4), leftMargin=13*mm, rightMargin=13*mm, topMargin=13*mm, bottomMargin=15*mm,
                      title=f"Invitation tracking - {title}").build(
        [Paragraph(escape(f"Invitation tracking - {title}"), s_t), Paragraph(stamp, s_s), Spacer(1, 3*mm), totals,
         Spacer(1, 5*mm), grid], onFirstPage=footer, onLaterPages=footer)
    out.seek(0)
    return send_file(out, as_attachment=True, download_name=fname, mimetype='application/pdf')


@app.route('/attendees.xlsx')
@admin_required
def attendees_xlsx():
    """Everyone who checked in, with the representative's details where one came instead."""
    with get_db_session() as db:
        ev     = get_active_event(db)
        title  = (ev.weds_names or ev.name) if ev else "Event"
        slug   = ev.slug if ev else "event"
        guests = db.query(Guest).filter_by(event_id=ev.id if ev else None).order_by(Guest.visual_id).all()
        rows   = [(str(g.visual_id or 0).zfill(4), g.name or '', g.phone or '',
                   'Representative' if g.rep_name else 'Guest',
                   g.rep_name or g.name or '', (g.rep_phone or '') if g.rep_name else (g.phone or ''),
                   fmt_eat(g.entry_time, '%d %b %Y %H:%M') if g.entry_time else '')
                  for g in guests if (g.checked_in_count or 0) >= 1 and not _is_tester(g)]
    wb = Workbook(); ws = wb.active; ws.title = "Attendees"
    ws['A1'] = f"Attendees - {title}"; ws['A1'].font = Font(size=14, bold=True)
    ws['A2'] = f"{len(rows)} cards checked in - generated {fmt_eat(now_eat(), '%d %b %Y %H:%M')}"
    heads = ["No.", "Card no.", "Invited guest", "Guest phone", "Who came", "Attendee name", "Attendee phone", "Entry time"]
    for c, h in enumerate(heads, 1):
        cell = ws.cell(row=4, column=c, value=h)
        cell.font, cell.fill = Font(bold=True, color="FFFFFF"), PatternFill("solid", start_color="185A3F")
    for i, r in enumerate(rows, 1):
        ws.cell(row=i + 4, column=1, value=i)
        for c, v in enumerate(r, 2):
            cell = ws.cell(row=i + 4, column=c, value=v)
            cell.data_type, cell.number_format = 's', '@'     # text: keeps phone digits, never runs as a formula
    for col, w in zip("ABCDEFGH", (6, 11, 34, 17, 16, 34, 17, 20)):
        ws.column_dimensions[col].width = w
    ws.freeze_panes = "A5"
    out = BytesIO(); wb.save(out); out.seek(0)
    return send_file(out, as_attachment=True, download_name=f"Attendees_{slug}.xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")

@app.route('/guest_report')
@login_required
def guest_report():
    return render_template('guest_report.html')


# -------------------- clear_all_data --------------------

@app.route('/clear_all_data', methods=['GET'])
@admin_required
def clear_all_data():
    with get_db_session() as db:
        try:
            ev  = get_active_event(db)
            eid = ev.id if ev else None
            guests = db.query(Guest).filter_by(event_id=eid).all()
            for guest in guests:
                delete_from_supabase(QR_BUCKET,    qr_filename_from_guest(guest))
                delete_from_supabase(CARDS_BUCKET, card_filename_from_guest(guest))
            num_deleted = db.query(Guest).filter_by(event_id=eid).delete()
            db.commit()
            flash(f"Successfully deleted {num_deleted} guests from this event.", "success")
        except Exception as e:
            db.rollback()
            flash(f"An error occurred while clearing data: {e}", "danger")
            current_app.logger.error(f"Error clearing all data: {e}", exc_info=True)
    return redirect(url_for('view_all'))


# ===========================================================================
# WEBHOOK  (RSVP receiver)
# ===========================================================================

@app.route('/webhook/whatsapp', methods=['GET', 'POST'])
def whatsapp_webhook():
    if request.method == 'GET':
        mode      = request.args.get('hub.mode')
        token     = request.args.get('hub.verify_token')
        challenge = request.args.get('hub.challenge')
        if mode == 'subscribe' and token == WHATSAPP_VERIFY_TOKEN:
            current_app.logger.info("Webhook verified by Meta.")
            return challenge, 200
        return "Forbidden", 403

    try:
        data = request.get_json()
        current_app.logger.info(f"Webhook payload: {data}")
        for entry in data.get('entry', []):
            for change in entry.get('changes', []):
                for msg in change.get('value', {}).get('messages', []):
                    from_number = msg.get('from')
                    if msg.get('type') == 'button':
                        _handle_rsvp(from_number,
                                    msg.get('button', {}).get('text', '').strip())
                    elif msg.get('type') == 'interactive':
                        inter = msg.get('interactive', {})
                        if inter.get('type') == 'button_reply':
                            _handle_rsvp(from_number,
                                        inter.get('button_reply', {}).get('title', '').strip())
    except Exception as e:
        current_app.logger.error(f"Webhook error: {e}", exc_info=True)
    return "OK", 200


def _handle_rsvp(from_number: str, button_text: str):
    text = button_text.lower()
    if any(x in text for x in ['nitakuwepo', "i'll be there", 'attending']):
        rsvp_status = 'attending'
    elif any(x in text for x in ['sitakuwepo', "can't make it", 'not attending']):
        rsvp_status = 'not_attending'
    else:
        current_app.logger.warning(f"Unknown button text from {from_number}: {button_text}")
        return

    raw = str(from_number).strip().lstrip('+')
    variants = {raw, f"+{raw}"}
    if raw.startswith("255") and len(raw) >= 11:
        local9 = raw[3:]
        variants.update({local9, f"0{local9}", f"+255{local9}"})
    if raw.startswith("0") and len(raw) == 10:
        local9 = raw[1:]
        variants.update({f"255{local9}", f"+255{local9}", local9})

    with get_db_session() as db:
        guest = db.query(Guest).filter(Guest.phone.in_(variants)).first()
        if not guest:
            current_app.logger.warning(
                f"No guest found for: {from_number} (tried: {variants})")
            return
        guest.rsvp_status = rsvp_status
        guest.rsvp_at     = now_eat()
        db.commit()
        current_app.logger.info(f"RSVP saved: {guest.name} → {rsvp_status}")


# ===========================================================================
# UNIFIED SEND ENGINE
# ===========================================================================


def _send_to_guest(guest, db, send_wa=True, send_sms=True, event=None):
    now = now_eat()
    wa_status = "skipped"
    sms_status = "skipped"
    messages = []
    
    apply_card_rules(db, event, [guest])

        # ── Check whether the invitation card is released ───────────────
    _ok, _why, _base = card_status(guest, event)

    if not _ok:
        if _why == "pledge not completed":
            _msg = "Card not released: the pledge is not fully paid yet."
        else:
            _msg = (f"Card not released: pledge not completed and "
                    f"the minimum of TSh {_base:,} is not reached yet.")
        return {
            "wa": "skipped",
            "sms": "skipped",
            "overall": "failed",
            "message": _msg
        }

    phone = to_whatsapp_number(guest.phone)

    if not phone:
        return {
            "wa": "failed" if send_wa else "skipped",
            "sms": "failed" if send_sms else "skipped",
            "overall": "failed",
            "message": "No valid phone number."
        }

    # ── WhatsApp ────────────────────────────────────────────────────
    if send_wa:
        logging.info(
            f"[WA] Starting WA send for guest: {guest.name} | phone: {phone}"
        )

        try:
            card_fname = card_filename_from_guest(guest)

            # Try fetching pre-generated card from Supabase first.
            # Fall back to generating locally if unavailable.
            card_bytes = None

            try:
                card_bytes = download_from_supabase(
                    CARDS_BUCKET, card_fname
                )

                logging.info(
                    f"[WA] Card fetched from Supabase: {len(card_bytes)} bytes"
                )

            except Exception as supa_err:
                logging.info(
                    f"[WA] Supabase fetch failed ({supa_err}), "
                    "regenerating card..."
                )

                card_bytes = _generate_card_bytes(guest, event=event)

                if card_bytes:
                    logging.info(
                        f"[WA] Card regenerated: {len(card_bytes)} bytes"
                    )

                    try:
                        upload_to_supabase(
                            CARDS_BUCKET,
                            card_fname,
                            card_bytes,
                            content_type="image/jpeg"
                        )

                    except Exception as up_err:
                        logging.info(
                            f"[WA] Re-upload to Supabase failed "
                            f"(non-fatal): {up_err}"
                        )

                else:
                    logging.info(
                        "[WA] Card regeneration also failed!"
                    )

            if not card_bytes:
                raise ValueError(
                    "Could not retrieve or generate card image."
                )

            # Send the invitation through WhatsApp.
            wa_result = send_guest_card(
                to=phone,
                guest_name=guest.name or "Guest",
                visual_id=guest.visual_id,
                card_type=guest.card_type,
                image_bytes=card_bytes,
                filename=card_fname,
                event=event,
                site_url=event_site_url(event, guest),
                site_slug=event_site_path(event, guest),
            )

            # Validate the response before updating guest status.
            if not isinstance(wa_result, dict):
                raise ValueError(
                    f"Unexpected WhatsApp response: {wa_result!r}"
                )

            wa_response_status = wa_result.get("status")

            if wa_response_status == "invalid_number":
                guest.has_whatsapp = False
                guest.whatsapp_checked_at = now
                guest.whatsapp_sent = False
                guest.whatsapp_error = "Not on WhatsApp"

                wa_status = "invalid"
                messages.append("WhatsApp: not on platform.")

            elif wa_response_status in ("sent", "success", "accepted"):
                guest.whatsapp_sent = True
                guest.whatsapp_sent_at = now
                guest.whatsapp_error = None

                wa_status = "sent"
                messages.append("WhatsApp: sent.")

            else:
                err_str = str(
                    wa_result.get(
                        "error",
                        f"WhatsApp returned unexpected status: "
                        f"{wa_response_status!r}"
                    )
                )[:500]

                guest.whatsapp_sent = False
                guest.whatsapp_error = err_str

                wa_status = "failed"
                messages.append(f"WhatsApp failed: {err_str}")

                logging.error(
                    f"[WA] Send unsuccessful for {guest.name}: {err_str}"
                )

        except Exception as e:
            import traceback

            err_str = str(e)[:500]

            logging.error(
                f"[WA] WA send failed for {guest.name}: {err_str}"
            )
            logging.error(
                f"[WA] Traceback:\n{traceback.format_exc()}"
            )

            guest.whatsapp_sent = False
            guest.whatsapp_error = err_str

            wa_status = "failed"
            messages.append(f"WhatsApp failed: {err_str}")

    # ── Africa's Talking SMS ────────────────────────────────────────
    if send_sms:

        if not at_configured():
            sms_status = "not_configured"
            messages.append(
                "SMS: Africa's Talking not configured."
            )

        elif not sms_allowed(phone):
            # International / malformed number: never sent or charged.
            sms_status = "invalid"

            guest.at_sms_error = (
                "Not a Tanzanian mobile number - "
                "SMS not sent (not charged)."
            )

            messages.append(
                "SMS skipped: not a Tanzanian mobile number (not charged)."
            )

        elif recently_sent(guest.at_sms_sent_at, 10):
            # Duplicate guard: same guest, last 10 minutes.
            sms_status = "skipped"

            messages.append(
                "SMS skipped: already sent in the last 10 minutes "
                "(duplicate blocked)."
            )

        else:
            try:
                # Claim first so a second request cannot send again.
                guest.at_sms_sent_at = now
                db.commit()

                sms_result = at_send_sms(
                    phone,
                    build_sms_message(guest, event=event)
                )

                if sms_result and sms_result.get("success"):
                    guest.at_sms_sent = True
                    guest.at_sms_error = None
                    guest.at_sms_sent_at = now

                    sms_status = "sent"
                    messages.append("SMS: sent.")

                elif sms_result and sms_result.get("unconfirmed"):
                    # Probably delivered: count it as sent so "SMS pending" does not text the guest twice
                    guest.at_sms_sent = True
                    guest.at_sms_error = sms_result["error"]
                    guest.at_sms_sent_at = now

                    sms_status = "unconfirmed"
                    messages.append(f"SMS: {sms_result['error']}")

                else:
                    err_str = str(
                        (sms_result or {}).get(
                            "error", "Unknown SMS error"
                        )
                    )[:500]

                    guest.at_sms_sent = False
                    guest.at_sms_error = err_str
                    guest.at_sms_sent_at = None

                    sms_status = "failed"
                    messages.append(f"SMS failed: {err_str}")

            except Exception as e:
                err_str = str(e)[:500]

                guest.at_sms_sent = False
                guest.at_sms_error = err_str
                guest.at_sms_sent_at = None

                sms_status = "failed"
                messages.append(f"SMS error: {err_str}")

                logging.error(
                    f"SMS send failed for {guest.name}: {e}",
                    exc_info=True
                )

    # ── Save final updates ──────────────────────────────────────────
    db.commit()

    # ── Determine overall result ────────────────────────────────────
    statuses = [wa_status, sms_status]

    sent_count = statuses.count("sent") + statuses.count("unconfirmed")
    failed_count = statuses.count("failed") + statuses.count("invalid")

    if sent_count and failed_count:
        overall = "partial"
    elif sent_count:
        overall = "sent"
    elif failed_count:
        overall = "failed"
    else:
        overall = "skipped"

    return {
        "wa": wa_status,
        "sms": sms_status,
        "overall": overall,
        "message": " ".join(messages) if messages else "No messages sent."
    }



# ── Per-guest ID list endpoint (used by frontend loop) ───────────────────────

@app.route('/pending_guest_ids', methods=['GET'])
@login_required
def pending_guest_ids():
    resend    = request.args.get('resend', 'false').lower() == 'true'
    channel   = request.args.get('channel', 'both')  # 'wa', 'sms', or 'both'
    completed = request.args.get('completed', 'false').lower() == 'true'   # only fully paid pledges
    with get_db_session() as db:
        ev  = get_active_event(db)
        eid = ev.id if ev else None
        q = db.query(Guest).filter(Guest.event_id == eid)
        if not resend:
            if channel == 'wa':
                q = q.filter((Guest.whatsapp_sent == False) | (Guest.whatsapp_sent == None))
            elif channel == 'sms':
                q = q.filter((Guest.at_sms_sent == False) | (Guest.at_sms_sent == None))
            else:
                q = q.filter(
                    ((Guest.whatsapp_sent == False) | (Guest.whatsapp_sent == None)),
                    ((Guest.at_sms_sent   == False) | (Guest.at_sms_sent   == None))
                )

        def _pledge_done(g):
            pl = int(g.pledge_amount or 0)
            return pl > 0 and int(g.paid_amount or 0) >= pl

        ids = [g.id for g in q.order_by(Guest.visual_id).all()
               if card_cleared(g, ev)
               and (not completed or _pledge_done(g))
               and (channel != 'sms' or sms_allowed(to_whatsapp_number(g.phone)))]
    return jsonify(guest_ids=ids, total=len(ids))


# ── Per-guest send endpoint (used by frontend loop) ──────────────────────────

@app.route('/send_unified_one/<int:guest_id>', methods=['POST'])
@login_required
def send_unified_one(guest_id):
    try:
        with get_db_session() as db:
            guest = db.get(Guest, guest_id)
            if not guest:
                return jsonify(success=False, guest_id=guest_id, error="Guest not found")
            ev     = get_active_event(db)
            result = _send_to_guest(guest, db, send_wa=True, send_sms=True, event=ev)
        return jsonify(
            success=(result["overall"] != "failed"),
            guest_id=guest_id,
            wa=result["wa"],
            sms=result["sms"],
            message=result["message"]
        )
    except Exception as e:
        current_app.logger.exception(f"send_unified_one failed for guest {guest_id}: {e}")
        return jsonify(success=False, guest_id=guest_id, error=str(e)), 500


# ── Unified single — WA + SMS ─────────────────────────────────────────────────

@app.route('/send_unified_single/<int:guest_id>', methods=['POST'])
@login_required
def send_unified_single(guest_id):
    with get_db_session() as db:
        guest = db.get(Guest, guest_id)
        if not guest:
            return jsonify(success=False, message="Guest not found.")
        ev     = get_active_event(db)
        result = _send_to_guest(guest, db, send_wa=True, send_sms=True, event=ev)
        return jsonify(success=(result["overall"] != "failed"),
                       overall=result["overall"], wa=result["wa"],
                       sms=result["sms"], message=result["message"],
                       guest_id=guest_id)


# ── Unified bulk — kept for backwards compat but frontend no longer calls it ──

@app.route('/send_unified_bulk', methods=['POST'])
@login_required
def send_unified_bulk():
    """Legacy endpoint — frontend now uses /pending_guest_ids + /send_unified_one."""
    return jsonify(total=0, wa_sent=0, wa_failed=0, sms_sent=0, sms_failed=0,
                   errors=[{"name": "Info", "error": "Please use the per-guest send flow."}])


# ── WhatsApp only — single ────────────────────────────────────────────────────

@app.route('/send_card_single/<int:guest_id>', methods=['POST'])
@login_required
def send_card_single(guest_id):
    with get_db_session() as db:
        guest = db.get(Guest, guest_id)
        if not guest:
            return jsonify(success=False, message="Guest not found.")
        ev     = get_active_event(db)
        result = _send_to_guest(guest, db, send_wa=True, send_sms=False, event=ev)
        return jsonify(success=(result["wa"] == "sent"),
                       message=result["message"], guest_id=guest_id)


# ── WhatsApp only — bulk (legacy, kept for compat) ────────────────────────────

@app.route('/send_cards_bulk', methods=['POST'])
@login_required
def send_cards_bulk():
    """Legacy endpoint — frontend now uses per-guest loop."""
    return jsonify(total=0, sent=0, failed=0, errors=[])


# ── SMS only — single ─────────────────────────────────────────────────────────

@app.route('/send_at_sms_single/<int:guest_id>', methods=['POST'])
@login_required
def send_at_sms_single(guest_id):
    with get_db_session() as db:
        guest = db.get(Guest, guest_id)
        if not guest:
            return jsonify(success=False, message="Guest not found."), 404
        ev     = get_active_event(db)
        result = _send_to_guest(guest, db, send_wa=False, send_sms=True, event=ev)
        return jsonify(success=(result["sms"] == "sent"), sms=result["sms"],
                       message=result["message"])


# ── SMS only — bulk (legacy, kept for compat) ─────────────────────────────────

@app.route('/send_at_sms_bulk', methods=['POST'])
@login_required
def send_at_sms_bulk():
    """Legacy endpoint — frontend now uses per-guest loop."""
    return jsonify(total=0, sent=0, failed=0, errors=[])


# -------------------- send_cards page --------------------

@app.route('/send_cards', methods=['GET'])
@login_required
def send_cards():
    with get_db_session() as db:
        ev     = get_active_event(db)
        eid    = ev.id if ev else None
        guests = db.query(Guest).filter_by(event_id=eid).order_by(Guest.visual_id).all()
        total         = len(guests)
        sent          = sum(1 for g in guests if g.whatsapp_sent)
        failed        = sum(1 for g in guests if g.whatsapp_error and not g.whatsapp_sent)
        pending       = total - sent
        attending     = sum(1 for g in guests if g.rsvp_status == 'attending')
        not_attending = sum(1 for g in guests if g.rsvp_status == 'not_attending')
        no_rsvp       = total - attending - not_attending
        at_sms_sent_count   = sum(1 for g in guests if g.at_sms_sent)
        at_sms_failed_count = sum(1 for g in guests if g.at_sms_error and not g.at_sms_sent)
        wa_checked          = sum(1 for g in guests if g.has_whatsapp is not None)
        no_whatsapp_count   = sum(1 for g in guests if g.has_whatsapp is False)

        return render_template(
            'send_cards.html',
            guests=guests,
            total=total, sent=sent, failed=failed, pending=pending,
            attending=attending, not_attending=not_attending, no_rsvp=no_rsvp,
            wa_checked=wa_checked, no_whatsapp_count=no_whatsapp_count,
            at_configured=at_configured(),
            at_sms_sent_count=at_sms_sent_count,
            at_sms_failed_count=at_sms_failed_count,
            sms_enabled=at_configured(),
            sms_sent_count=at_sms_sent_count,
        )

@app.route('/send_thankyou_sms_bulk', methods=['POST'])
@login_required
def send_thankyou_sms_bulk():
    if not at_configured():
        return jsonify(success=False, error="Africa's Talking not configured."), 400
    resend = (request.get_json() or {}).get('resend', False)
    with get_db_session() as db:
        ev  = get_active_event(db)
        eid = ev.id if ev else None
        q   = db.query(Guest).filter_by(event_id=eid)
        if not resend:
            q = q.filter(
                (Guest.thankyou_sms_sent == False) | (Guest.thankyou_sms_sent == None)
            )
        ids   = [g.id for g in q.order_by(Guest.visual_id).all()]
        ev_id = ev.id if ev else None
    return jsonify(guest_ids=ids, total=len(ids), ev_id=ev_id)


@app.route('/send_thankyou_sms_one/<int:guest_id>', methods=['POST'])
@login_required
def send_thankyou_sms_one(guest_id):
    try:
        with get_db_session() as db:
            guest = db.get(Guest, guest_id)
            if not guest:
                return jsonify(success=False, error="Guest not found"), 404
            ev      = get_active_event(db)
            phone   = to_whatsapp_number(guest.phone)

            if not sms_allowed(phone):
                return jsonify(success=False, guest_id=guest_id, name=guest.name,
                               error="Not a Tanzanian mobile number - SMS not sent (not charged).")
            if recently_sent(guest.thankyou_sms_sent_at, 10):
                return jsonify(success=False, guest_id=guest_id, name=guest.name,
                               error="Thank-you SMS already sent in the last 10 minutes (duplicate blocked).")

            message = build_thank_you_sms(guest, event=ev)
            result  = at_send_sms(phone, message)
            if result.get("success"):
                guest.thankyou_sms_sent    = True
                guest.thankyou_sms_error   = None
                guest.thankyou_sms_sent_at = now_eat()
                db.commit()
                return jsonify(success=True, guest_id=guest_id, name=guest.name)
            else:
                err = result.get("error", "SMS failed")[:500]
                guest.thankyou_sms_sent  = False
                guest.thankyou_sms_error = err
                db.commit()
                return jsonify(success=False, guest_id=guest_id,
                               name=guest.name, error=err)
    except Exception as e:
        current_app.logger.exception(f"send_thankyou_sms_one failed for {guest_id}: {e}")
        return jsonify(success=False, guest_id=guest_id, error=str(e)), 500

# ===========================================================================
# Misc / public routes
# ===========================================================================

@app.route("/privacy")
def privacy():
    return render_template("privacy.html")


@app.route("/data-deletion")
def data_deletion():
    return """
    <html>
    <head><title>Data Deletion - SwiftInvite</title></head>
    <body style="font-family: Arial; margin: 40px;">
    <h1>User Data Deletion</h1>
    <p>If you would like to delete your data from SwiftInvite,
       please follow the instructions below:</p>
    <ol>
        <li>Send an email to: <strong>swiftinvite25@gmail.com</strong></li>
        <li>Include your phone number or identifier used in the app</li>
        <li>We will process your request within 7 days</li>
    </ol>
    <p>Alternatively, you may contact us directly for assistance.</p>
    </body>
    </html>
    """


@app.route('/download_client_report')
@login_required
def download_client_report():
    with get_db_session() as db:
        ev     = get_active_event(db)
        eid    = ev.id if ev else None
        guests = db.query(Guest).filter_by(event_id=eid).order_by(Guest.visual_id).all()

    total_cards   = len(guests)
    single_count  = sum(1 for g in guests if (g.card_type or '') == 'single')
    double_count  = sum(1 for g in guests if (g.card_type or '') == 'double')
    family_count  = sum(1 for g in guests if (g.card_type or '') == 'family')
    total_people  = sum(g.group_size or 1 for g in guests)
    people_in     = sum(g.checked_in_count or 0 for g in guests)
    people_not_in = total_people - people_in
    entered       = [g for g in guests if (g.checked_in_count or 0) >= 1]
    not_entered   = [g for g in guests if (g.checked_in_count or 0) == 0]
    generated_at  = now_eat().strftime("%d %B %Y, %H:%M")

    C_GREEN  = colors.HexColor("#185a3f")
    C_GOLD   = colors.HexColor("#c9a84c")
    C_RED    = colors.HexColor("#dc2626")
    C_LIGHT  = colors.HexColor("#f0f7f4")
    C_BORDER = colors.HexColor("#d1d5db")
    C_GREY   = colors.HexColor("#6b7280")
    C_INK    = colors.HexColor("#1f2937")
    C_WHITE  = colors.white
    C_ROW2   = colors.HexColor("#fafafa")

    W = A4[0] - 40 * mm

    def ps(name, **kw):
        return ParagraphStyle(name, **kw)

    S_TITLE  = ps('tt', fontName='Helvetica-Bold', fontSize=22, textColor=C_GREEN,  alignment=TA_CENTER, spaceAfter=3)
    S_META   = ps('me', fontName='Helvetica',      fontSize=8,  textColor=C_GREY,   alignment=TA_CENTER, spaceAfter=12)
    S_SEC    = ps('se', fontName='Helvetica-Bold', fontSize=12, textColor=C_GREEN,  spaceBefore=14, spaceAfter=5)
    S_CELL   = ps('ce', fontName='Helvetica',      fontSize=8.5, textColor=C_INK,   leading=12)
    S_CELL_B = ps('cb', fontName='Helvetica-Bold', fontSize=8.5, textColor=C_INK,   leading=12)
    S_HEAD   = ps('hd', fontName='Helvetica-Bold', fontSize=8,  textColor=C_WHITE,  alignment=TA_CENTER)

    def stat_table(items):
        cw = W / len(items)
        data = [[
            Paragraph(
                f"<font size='20' color='{c.hexval()}'><b>{v}</b></font><br/>"
                f"<font size='7' color='#6b7280'>{lbl}</font>",
                ps(f'sr{i}', fontName='Helvetica-Bold', fontSize=20,
                   textColor=c, alignment=TA_CENTER, leading=24))
            for i, (lbl, v, c) in enumerate(items)
        ]]
        tbl = Table(data, colWidths=[cw] * len(items))
        tbl.setStyle(TableStyle([
            ('BACKGROUND',    (0,0), (-1,-1), C_LIGHT),
            ('BOX',           (0,0), (-1,-1), 0.5, C_BORDER),
            ('INNERGRID',     (0,0), (-1,-1), 0.3, C_BORDER),
            ('TOPPADDING',    (0,0), (-1,-1), 10),
            ('BOTTOMPADDING', (0,0), (-1,-1), 10),
            ('ALIGN',         (0,0), (-1,-1), 'CENTER'),
        ]))
        return tbl

    def guest_table(guest_list, cols, col_widths, row_fn, empty_msg="None"):
        header = [Paragraph(c, S_HEAD) for c in cols]
        rows   = [header]
        if guest_list:
            for i, g in enumerate(guest_list):
                rows.append(row_fn(g, i))
        else:
            rows.append([Paragraph(f"<i>{empty_msg}</i>", S_CELL)]
                        + [Paragraph('', S_CELL)] * (len(cols) - 1))
        tbl = Table(rows, colWidths=col_widths, repeatRows=1)
        tbl.setStyle(TableStyle([
            ('BACKGROUND',    (0,0),  (-1,0),  C_GREEN),
            ('ROWBACKGROUNDS',(0,1),  (-1,-1), [C_WHITE, C_ROW2]),
            ('GRID',          (0,0),  (-1,-1), 0.3, C_BORDER),
            ('LEFTPADDING',   (0,0),  (-1,-1), 6),
            ('RIGHTPADDING',  (0,0),  (-1,-1), 6),
            ('TOPPADDING',    (0,0),  (-1,-1), 5),
            ('BOTTOMPADDING', (0,0),  (-1,-1), 5),
            ('VALIGN',        (0,0),  (-1,-1), 'MIDDLE'),
            ('FONTNAME',      (0,1),  (-1,-1), 'Helvetica'),
            ('FONTSIZE',      (0,1),  (-1,-1), 8.5),
        ]))
        return tbl

    def in_row(g, i):
        et = fmt_eat(g.entry_time)
        return [
            Paragraph(f"{g.visual_id:04d}", S_CELL_B),
            Paragraph(f"<b>{g.name or '—'}</b>", S_CELL),
            Paragraph((g.card_type or 'single').title(), S_CELL),
            Paragraph(f"{g.checked_in_count or 0}/{g.group_size or 1}", S_CELL),
            Paragraph(et, S_CELL),
        ]

    def nin_row(g, i):
        return [
            Paragraph(f"{g.visual_id:04d}", S_CELL_B),
            Paragraph(f"<b>{g.name or '—'}</b>", S_CELL),
            Paragraph((g.card_type or 'single').title(), S_CELL),
            Paragraph(str(g.group_size or 1), S_CELL),
        ]

    buf = BytesIO()
    doc = SimpleDocTemplate(
        buf, pagesize=A4,
        leftMargin=20*mm, rightMargin=20*mm,
        topMargin=20*mm, bottomMargin=16*mm,
        title="Guest Report", author="SwiftInvite",
    )

    def on_page(canvas, doc):
        canvas.saveState()
        w, h = A4
        canvas.setFillColor(C_GREEN)
        canvas.rect(0, h - 11*mm, w, 11*mm, fill=1, stroke=0)
        canvas.setFillColor(C_WHITE)
        canvas.setFont("Helvetica-Bold", 8.5)
        canvas.drawCentredString(w/2, h - 7.5*mm, "GUEST REPORT — CONFIDENTIAL")
        canvas.setFillColor(colors.HexColor("#f3f4f6"))
        canvas.rect(0, 0, w, 8*mm, fill=1, stroke=0)
        canvas.setFillColor(C_GREY)
        canvas.setFont("Helvetica", 7)
        canvas.drawString(20*mm, 3*mm, f"Generated by SwiftInvite · {generated_at}")
        canvas.drawRightString(w - 20*mm, 3*mm, f"Page {doc.page}")
        canvas.restoreState()

    story = []
    story.append(Spacer(1, 6*mm))
    story.append(Paragraph("Guest Report", S_TITLE))
    story.append(Paragraph(f"Prepared on {generated_at}", S_META))
    story.append(HRFlowable(width="100%", thickness=1.5, color=C_GOLD, spaceAfter=10))

    story.append(Paragraph("Summary", S_SEC))
    story.append(stat_table([
        ("Total Cards",    total_cards,   C_GREEN),
        ("Total People",   total_people,  C_GREEN),
        ("People In",      people_in,     C_GREEN),
        ("People Not In",  people_not_in, C_RED),
    ]))
    story.append(Spacer(1, 5))
    story.append(stat_table([
        ("Single Cards", single_count, C_GOLD),
        ("Double Cards", double_count, C_GOLD),
        ("Family Cards", family_count, C_GOLD),
    ]))

    story.append(Paragraph(
        f"Checked In — {len(entered)} card(s) · {people_in} of {total_people} people", S_SEC))
    story.append(HRFlowable(width="100%", thickness=0.4, color=C_BORDER, spaceAfter=5))
    story.append(guest_table(
        entered,
        ["#", "Guest Name", "Card Type", "Entries", "Time In"],
        [14*mm, W - 14*mm - 22*mm - 18*mm - 22*mm, 22*mm, 18*mm, 22*mm],
        in_row,
        "No guests have checked in yet.",
    ))

    story.append(Paragraph(
        f"Not Yet Checked In — {len(not_entered)} card(s) · {people_not_in} people remaining", S_SEC))
    story.append(HRFlowable(width="100%", thickness=0.4, color=C_BORDER, spaceAfter=5))
    story.append(guest_table(
        not_entered,
        ["#", "Guest Name", "Card Type", "Allowed"],
        [14*mm, W - 14*mm - 22*mm - 18*mm, 22*mm, 18*mm],
        nin_row,
        "All guests have checked in!",
    ))

    story.append(Spacer(1, 10))
    story.append(HRFlowable(width="100%", thickness=0.4, color=C_BORDER))
    story.append(Spacer(1, 4))
    story.append(Paragraph(
        "This report was generated automatically by SwiftInvite. "
        "All guest data is confidential.",
        ps('ft', fontName='Helvetica', fontSize=7.5,
           textColor=C_GREY, alignment=TA_CENTER)))

    doc.build(story, onFirstPage=on_page, onLaterPages=on_page)
    buf.seek(0)

    filename = f"Guest_Report_{now_eat().strftime('%Y%m%d_%H%M')}.pdf"
    return send_file(buf, as_attachment=True,
                     download_name=filename,
                     mimetype='application/pdf')

def _stored_card_matches_type(cached_bytes, guest, event, template_bytes):
    """-> ('ok' | 'outdated' | 'unknown', type shown on the stored card image).
    Draws the card with the CURRENT type and with the OTHER type; the card-type label is the only difference between
    the two drawings, so the stored image is compared inside that small area only."""
    from PIL import ImageChops, ImageStat
    cur = (guest.card_type or "single").lower()
    opp = "double" if cur == "single" else "single"

    class _G:
        pass

    def draw(t):
        g = _G()
        g.visual_id, g.name, g.card_type, g.group_size = guest.visual_id, guest.name, t, guest.group_size
        qr = Image.open(BytesIO(generate_qr_bytes(guest.qr_code_id)))
        return _draw_card(g, qr, template_bytes=template_bytes, event=event).convert("L")

    a, b = draw(cur), draw(opp)
    box = ImageChops.difference(a, b).getbbox()
    if not box:
        return "unknown", cur
    stored = Image.open(BytesIO(cached_bytes)).convert("L")
    if stored.size != a.size:
        stored = stored.resize(a.size)
    dist = lambda ref: ImageStat.Stat(ImageChops.difference(stored.crop(box), ref.crop(box))).mean[0]
    return ("ok", cur) if dist(a) <= dist(b) else ("outdated", opp)


@app.route('/outdated_cards')
@admin_required
def outdated_cards():
    with get_db_session() as db:
        ev   = get_active_event(db)
        gs   = db.query(Guest).filter_by(event_id=ev.id if ev else None).order_by(Guest.visual_id).all()
        rows = [dict(id=g.id, vid=str(g.visual_id or 0).zfill(4), name=g.name or "",
                     ctype=(g.card_type or "single").title(), replaced=("-R" in (g.qr_code_id or "")))
                for g in gs if g.whatsapp_sent or g.at_sms_sent]
        name = ev.name if ev else "No Event"
    return render_template('outdated_cards.html', rows=rows, event_name=name)


@app.route('/outdated_cards/check/<int:guest_id>', methods=['POST'])
@admin_required
def outdated_card_check(guest_id):
    try:
        with get_db_session() as db:
            guest = db.get(Guest, guest_id)
            if not guest:
                return jsonify(success=False, error="Guest not found"), 404
            ev = db.get(Event, guest.event_id) if guest.event_id else get_active_event(db)
            try:
                cached = download_from_supabase(CARDS_BUCKET, card_filename_from_guest(guest))
            except Exception:
                return jsonify(success=True, state="nostored")      # no stored image: cannot tell what the guest received
            state, shown = _stored_card_matches_type(cached, guest, ev, _get_event_template_bytes(ev))
            return jsonify(success=True, state=state, shown=shown.title(), now=(guest.card_type or "single").title())
    except Exception as e:
        current_app.logger.exception(f"outdated_card_check failed for {guest_id}: {e}")
        return jsonify(success=False, error=str(e)), 500


@app.route('/outdated_cards/fix/<int:guest_id>', methods=['POST'])
@admin_required
def outdated_card_fix(guest_id):
    with get_db_session() as db:
        guest = db.get(Guest, guest_id)
        if not guest:
            return jsonify(success=False, error="Guest not found"), 404
        replace_card(guest)
        db.commit()
        return jsonify(success=True)

register_extras(
    app,
    get_active_event=get_active_event,
    now_eat=now_eat,
    to_whatsapp_number=to_whatsapp_number,
    upload_to_supabase=upload_to_supabase,
    delete_from_supabase=delete_from_supabase,
    login_required=login_required,
    admin_required=admin_required,
    at_send_sms=at_send_sms,
    at_configured=at_configured,
    apply_card_rules=apply_card_rules,
    get_guest_card_bytes=get_guest_card_bytes,
    scan_access=scan_access,
)

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=True)