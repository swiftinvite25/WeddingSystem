from sqlalchemy import create_engine, Column, Integer, String, Boolean, DateTime, ForeignKey, Text
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import sessionmaker, relationship
from contextlib import contextmanager

Base = declarative_base()

_engine       = None
_SessionLocal = None


def init_db(app_or_db_uri):
    global _engine, _SessionLocal

    uri = (app_or_db_uri if isinstance(app_or_db_uri, str)
           else app_or_db_uri.config.get('SQLALCHEMY_DATABASE_URI', 'sqlite:///site.db'))

    connect_args = {"check_same_thread": False} if uri.startswith("sqlite") else {}

    _engine = create_engine(uri, connect_args=connect_args,
                             pool_pre_ping=True, pool_recycle=300)
    _SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=_engine)
    Base.metadata.create_all(_engine)

    # ── safe migration: add new columns if they don't exist yet ──────────
    _run_migrations(_engine)


def _run_migrations(engine):
    """Idempotent column additions so existing DBs are upgraded safely."""
    from sqlalchemy import inspect, text
    inspector = inspect(engine)
    with engine.connect() as conn:

        # ── guests table: add event_id if missing ─────────────────────────
        guest_cols = {c['name'] for c in inspector.get_columns('guests')}
        if 'event_id' not in guest_cols:
            try:
                conn.execute(text(
                    "ALTER TABLE guests ADD COLUMN event_id INTEGER REFERENCES events(id)"
                ))
                conn.commit()
            except Exception:
                conn.rollback()

        # ── events table: add new columns if missing ─────────────────────
        ev_cols = {c['name'] for c in inspector.get_columns('events')}
        for col_def in [
            ("event_type",        "VARCHAR DEFAULT 'Wedding'"),
            ("card_template_url", "VARCHAR"),
            ("wa_template_config","TEXT"),
            ("card_layout_config","TEXT"),
            # ── event mini-site (public invitation page) ──
            ("site_enabled",      "BOOLEAN DEFAULT FALSE"),
            ("site_event_time",   "VARCHAR"),
            ("site_story",        "TEXT"),
            ("site_hero_url",     "VARCHAR"),
            ("site_gallery",      "TEXT"),
            ("site_map_url",      "VARCHAR"),
            ("site_contact",      "TEXT"),
            ("site_dress_code",   "VARCHAR"),
            ("contribution_info", "TEXT"),
            ("site_theme",        "VARCHAR"),
            ("site_extra",        "TEXT"),
            # ── contribution gate (cards released only after minimum / full pledge) ──
            ("min_single",        "INTEGER DEFAULT 0"),
            ("min_double",        "INTEGER DEFAULT 0"),
            ("min_group",         "INTEGER DEFAULT 0"),
            ("contrib_gate",      "BOOLEAN DEFAULT FALSE"),
            ("gate_scan",         "BOOLEAN DEFAULT FALSE"),
            ("gate_completed_only", "BOOLEAN DEFAULT FALSE"),
            ("price_single",      "INTEGER DEFAULT 0"),
            ("price_double",      "INTEGER DEFAULT 0"),
            ("price_pledge",     "INTEGER DEFAULT 0"),
            ("price_sms",        "INTEGER DEFAULT 0"),
            
            ("statement_note",    "TEXT"),
            ("sms_template",      "TEXT"),
            ("scan_token",        "VARCHAR"),
            ("scan_until",        "INTEGER DEFAULT 0"),
        ]:
            if col_def[0] not in ev_cols:
                try:
                    conn.execute(text(
                        f"ALTER TABLE events ADD COLUMN {col_def[0]} {col_def[1]}"
                    ))
                    conn.commit()
                except Exception:
                    conn.rollback()

        # ── guests table: add SMS tracking columns ────────────────────────
        guest_cols = {c['name'] for c in inspector.get_columns('guests')}
        for col_def in [
            ("thankyou_sms_sent",    "BOOLEAN DEFAULT FALSE"),
            ("thankyou_sms_sent_at", "TIMESTAMP"),
            ("thankyou_sms_error",   "VARCHAR"),
            # ── reminder SMS tracking ──
            ("reminder_sms_sent_at", "TIMESTAMP"),
            ("reminder_sms_count",   "INTEGER DEFAULT 0"),
            ("reminder_sms_error",   "VARCHAR"),
            # ── contributions (michango / ahadi) ──
            ("pledge_amount",        "INTEGER DEFAULT 0"),
            ("paid_amount",          "INTEGER DEFAULT 0"),
            ("card_override",        "BOOLEAN DEFAULT FALSE"),
            ("rep_name",             "VARCHAR"),
            ("rep_phone",            "VARCHAR"),
            ("statement_hidden",     "BOOLEAN DEFAULT FALSE"),
        ]:
            if col_def[0] not in guest_cols:
                try:
                    conn.execute(text(
                        f"ALTER TABLE guests ADD COLUMN {col_def[0]} {col_def[1]}"
                    ))
                    conn.commit()
                except Exception:
                    conn.rollback()



@contextmanager
def get_db_session():
    if _SessionLocal is None:
        raise Exception("Database not initialized. Call init_db(app) first.")
    session = _SessionLocal()
    try:
        yield session
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


# ──────────────────────────────────────────────────────────────────────────────
# Event model
# ──────────────────────────────────────────────────────────────────────────────

class Event(Base):
    __tablename__ = 'events'

    id         = Column(Integer, primary_key=True)
    name       = Column(String, nullable=False)          # e.g. "Paul & Grace Wedding"
    slug       = Column(String, unique=True, nullable=False)  # e.g. "paul-grace-2026"

    # Couple / event details (mirrors old .env vars — now per-event)
    weds_names = Column(String, nullable=True)
    event_day  = Column(String, nullable=True)           # e.g. "Jumamosi"
    event_date = Column(String, nullable=True)           # e.g. "25 Aprili 2026"
    event_venue= Column(String, nullable=True)

    # Per-event WhatsApp config (optional overrides; falls back to global env)
    wa_phone_number_id   = Column(String, nullable=True)
    wa_access_token      = Column(String, nullable=True)
    wa_template_name     = Column(String, nullable=True, default="event_invitation")
    wa_template_language = Column(String, nullable=True, default="sw")

    # Per-event Africa's Talking config (optional overrides)
    at_username  = Column(String, nullable=True)
    at_api_key   = Column(String, nullable=True)
    at_sender_id = Column(String, nullable=True)

    # Per-event invitation SMS wording; empty = the default Swahili invitation
    sms_template = Column(Text, nullable=True)

    # Temporary check-in link for the client (no login): random token + expiry (unix seconds)
    scan_token = Column(String, nullable=True)
    scan_until = Column(Integer, default=0)

    # Per-event Supabase storage prefix (keeps files separate per event)
    storage_prefix     = Column(String, nullable=True)  # e.g. "paul-grace-2026"
    event_type         = Column(String, nullable=True, default="Wedding")  # Wedding, Send-Off, etc.
    card_template_url  = Column(String, nullable=True)  # Supabase URL to per-event card template
    wa_template_config = Column(Text,   nullable=True)  # JSON: template component structure
    card_layout_config = Column(Text,   nullable=True)  # JSON: card element positions

    # Event mini-site (public page linked from invitations / reminders)
    site_enabled      = Column(Boolean, default=False)
    site_event_time   = Column(String, nullable=True)   # e.g. "12:00 Jioni"
    site_story        = Column(Text,   nullable=True)
    site_hero_url     = Column(String, nullable=True)
    site_gallery      = Column(Text,   nullable=True)   # JSON list of image URLs
    site_map_url      = Column(String, nullable=True)
    site_contact      = Column(Text,   nullable=True)
    site_dress_code   = Column(String, nullable=True)
    contribution_info = Column(Text,   nullable=True)   # michango / how to contribute
    site_theme        = Column(String, nullable=True)   # emerald | burgundy | navy | rose | bwg
    site_extra        = Column(Text,   nullable=True)   # JSON: Black-White-Gold website settings

    # Contribution gate: minimum paid (TSh) per card type before a card is released
    min_single   = Column(Integer, default=0)
    min_double   = Column(Integer, default=0)
    min_group    = Column(Integer, default=0)
    contrib_gate = Column(Boolean, default=False)   # only send cards to guests who qualify
    gate_scan    = Column(Boolean, default=False)   # also refuse check-in for guests who do not qualify
    gate_completed_only = Column(Boolean, default=False)  # release cards ONLY when the pledge is fully paid (ignore minimums)

    # Billing rates (TSh per card) used by the client report
    price_single = Column(Integer, default=0)
    price_double = Column(Integer, default=0)

    price_pledge = Column(Integer, default=0)   # TSh per guest with a pledge
    price_sms    = Column(Integer, default=0)   # TSh per reminder SMS sent

    statement_note = Column(Text, nullable=True)     # footer of the contributions statement (deadline, payment details)

    # Status
    is_active   = Column(Boolean, default=True)
    created_at  = Column(DateTime, nullable=True)

    # Relationship
    guests = relationship("Guest", back_populates="event",
                          cascade="all, delete-orphan")

    def __repr__(self):
        return f"<Event(id={self.id}, name='{self.name}', slug='{self.slug}')>"


# ──────────────────────────────────────────────────────────────────────────────
# Guest model  (unchanged columns + new event_id FK)
# ──────────────────────────────────────────────────────────────────────────────

class Guest(Base):
    __tablename__ = 'guests'

    id         = Column(Integer, primary_key=True)
    event_id   = Column(Integer, ForeignKey('events.id'), nullable=True, index=True)

    name       = Column(String, nullable=False, default="")
    phone      = Column(String, nullable=False, default="")
    qr_code_id = Column(String, unique=True, nullable=False)
    qr_code_url= Column(String, nullable=True)
    has_entered= Column(Boolean, default=False)
    entry_time = Column(DateTime, nullable=True)
    visual_id  = Column(Integer, nullable=True)
    card_type  = Column(String, default='single', nullable=False)
    group_size = Column(Integer, default=1)
    checked_in_count = Column(Integer, default=0)

    # WhatsApp delivery tracking
    whatsapp_sent      = Column(Boolean, default=False)
    whatsapp_sent_at   = Column(DateTime, nullable=True)
    whatsapp_error     = Column(String, nullable=True)
    has_whatsapp       = Column(Boolean, nullable=True)
    whatsapp_checked_at= Column(DateTime, nullable=True)

    # RSVP
    rsvp_status = Column(String, nullable=True)
    rsvp_at     = Column(DateTime, nullable=True)

    # SMS (legacy)
    sms_sent    = Column(Boolean, default=False)
    sms_sent_at = Column(DateTime, nullable=True)
    sms_error   = Column(String, nullable=True)

    # Africa's Talking SMS
    at_sms_sent    = Column(Boolean, default=False)
    at_sms_error   = Column(String, nullable=True)
    at_sms_sent_at = Column(DateTime, nullable=True)

    # Thank-you SMS tracking
    thankyou_sms_sent    = Column(Boolean, default=False)
    thankyou_sms_sent_at = Column(DateTime, nullable=True)
    thankyou_sms_error   = Column(String, nullable=True)

    # Reminder SMS tracking
    reminder_sms_sent_at = Column(DateTime, nullable=True)
    reminder_sms_count   = Column(Integer, default=0)
    reminder_sms_error   = Column(String, nullable=True)

    # Contributions (TSh)
    pledge_amount = Column(Integer, default=0)
    paid_amount   = Column(Integer, default=0)
    card_override = Column(Boolean, default=False)  # organiser released the card manually
    statement_hidden = Column(Boolean, default=False)  # left out of the contributions statement PDF

    # Someone who came in the guest's place
    rep_name  = Column(String, nullable=True)
    rep_phone = Column(String, nullable=True)

    # Relationship
    event = relationship("Event", back_populates="guests")

    def __repr__(self):
        return (f"<Guest(id={self.id}, visual_id={self.visual_id}, "
                f"name='{self.name}', event_id={self.event_id})>")

    def save(self, session):
        session.add(self)
        session.commit()
        session.refresh(self)

    def delete(self, session):
        session.delete(self)
        session.commit()


def create_guest(session, **kwargs):
    guest = Guest(**kwargs)
    session.add(guest)
    session.commit()
    session.refresh(guest)
    return guest


class PendingPledge(Base):
    """A pledge from someone who has no card / phone number yet (shown only in the contributions statement)."""
    __tablename__ = 'pending_pledges'

    id         = Column(Integer, primary_key=True)
    event_id   = Column(Integer, ForeignKey('events.id'), nullable=True, index=True)
    name       = Column(String, nullable=False, default="")
    pledge     = Column(Integer, default=0)
    paid       = Column(Integer, default=0)
    created_at = Column(DateTime, nullable=True)