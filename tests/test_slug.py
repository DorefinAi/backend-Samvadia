

def test_no_visuals_puts_no_type_in_the_slug():  # owner, 26 Dec 2026
    from datetime import datetime, timezone

    from app.services.slug import build_slug
    slug = build_slug(datetime(2026, 12, 26, 6, tzinfo=timezone.utc), "JRL", "BUS HADSA", "NONE", "RAM")
    assert slug == "261226_JRL_BUS_HADSA_RAM"
