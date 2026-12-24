# tmarc_invite.py - settings for the T-MARC corporate launch (28 December 2026).
# Applied to ONE event by the "Set up as T-MARC launch" button on the Edit Event page.
# The card template, card layout, guests and access keys are never touched.

import json

# One wording for both the SMS and the WhatsApp button (no emojis).
# *text* is bold in WhatsApp; the SMS drops the asterisks.
INVITE_TEXT = """Dear {guest_name},

T-MARC Tanzania, in collaboration with the Ministry of Health, cordially invites you to grace its Official Corporate Launch Event, introducing a New Standard of Confidence, Quality & Protection.

*Date: Monday, 28th December 2026*
*Time: 6:00 PM – 11:00 PM*
*Venue: Four Points by Sheraton (Formerly New Africa Hotel)*

*Dress Code: Smart Casual*

Your presence will be a great honour as we celebrate this remarkable milestone.

Confirm attendance and get your invitation card: {rsvp_link}

We look forward to welcoming you.

RSVP: Janeth Beatus – +255 710 021 742

*Guest No.: {card_number}*"""

EVENT_FIELDS = {
    "event_type":      "Corporate",
    "weds_names":      "T-MARC Tanzania Official Corporate Launch Event",
    "event_day":       "Monday",
    "event_date":      "28 December 2026",
    "event_venue":     "Four Points by Sheraton (Formerly New Africa Hotel)",
    "site_event_time": "6:00 PM – 11:00 PM",
    "site_dress_code": "Smart Casual",
    "site_contact":    "Janeth Beatus +255 710 021 742",
    "site_story":      ("T-MARC Tanzania, in collaboration with the Ministry of Health, cordially invites you to grace its "
                        "Official Corporate Launch Event, introducing a New Standard of Confidence, Quality & Protection.\n\n"
                        "Your presence will be a great honour as we celebrate this remarkable milestone."),
    "site_enabled":    True,
    "sms_template":    INVITE_TEXT,
    # WhatsApp template to be approved by Meta; until then only the SMS and the WhatsApp button work
    "wa_template_name":     "tmarc_launch_invitation",
    "wa_template_language": "en",
    "wa_template_config":   json.dumps({"has_image_header": True, "body_vars": ["guest_name", "card_number"],
                                        "has_buttons": False}),
}
SITE_EXTRA = {"rsvp_deadline": "27 December 2026", "wedding_dt": "2026-12-28T18:00"}


# Every T-MARC link (SMS, WhatsApp, scan link) uses this address, whichever address the team is logged in on.
LINK_BASE = "https://tmarclaunch.co.tz"


def link_base(event):
    """T-MARC's own domain for the T-MARC event, '' for every other event."""
    names = f"{getattr(event, 'name', None) or ''} {getattr(event, 'weds_names', None) or ''}".lower()
    corporate = (getattr(event, "event_type", None) or "") == "Corporate"
    return LINK_BASE if corporate and "t-marc" in names else ""


def whatsapp_text(text):
    """The card is attached to the WhatsApp message, so the link is only for the reply."""
    return text.replace("Confirm attendance and get your invitation card:",
                        "Kindly find your personalized invitation card attached.\n\nConfirm attendance:")


def apply_to(event):
    for key, value in EVENT_FIELDS.items():
        setattr(event, key, value)
    try:
        extra = json.loads(event.site_extra or "{}")
    except ValueError:
        extra = {}
    event.site_extra = json.dumps({**(extra if isinstance(extra, dict) else {}), **SITE_EXTRA})
