"""5 Dec 2026: an unknown sender's WhatsApp profile name (emoji) went into the feed's reporter line and Octopus showed
the story empty. Only a reporter from the list is named; anyone else is अज्ञात."""
from datetime import datetime, timezone


def test_an_unknown_sender_is_never_named_in_the_feed():
    from app.config import get_settings
    from app.db import session_scope
    from app.models import Item
    from app.stories import UNKNOWN_REPORTER, story_text
    now = datetime.now(timezone.utc)
    with session_scope() as db:
        item = Item(org_id=get_settings().org_id, source="whatsapp", headline="h", body="खबर का पाठ", kind="story",
                    slug="051226_JPR_TEST_AV_X", sender_name="\U0001F643\U0001F643", sender_contact="919000000000",
                    intake_state="ready", review_state="pending", conversation_key="c-x", received_at=now,
                    last_message_at=now, city_code="JPR")
        db.add(item)
        db.flush()
        text = story_text(db, item, "original", None)
    assert f"संवाददाता: {UNKNOWN_REPORTER}" in text and "\U0001F643" not in text
