"""body_text: the new part of an email, quoted history cut (app/services/quoting.py)."""
import pytest

from app.services.quoting import strip_quoted


@pytest.mark.parametrize("text, expected", [
    # Gmail, English, one line
    ("Feed sent, please check.\n\nOn Mon, 24 Nov 2026 at 10:15, Desk <desk@example.com> wrote:\n> old text\n> more",
     "Feed sent, please check."),
    # Gmail wraps a long header over two lines
    ("New visuals attached.\n\nOn Mon, 24 Nov 2026 at 10:15, Ram Kumar Sharma\n<ram.kumar.sharma@example.com> wrote:\n"
     "> earlier", "New visuals attached."),
    # Outlook
    ("Updated script below.\n\n-----Original Message-----\nFrom: Desk\nSent: Monday\nold", "Updated script below."),
    ("Updated script below.\n\n________________________________\nFrom: Desk <desk@example.com>\n"
     "Sent: Monday, November 24, 2026 10:15 AM\nTo: Ram\nSubject: RE: story\n\nold text", "Updated script below."),
    ("Bold headers too.\n\n*From:* Desk <desk@example.com>\n*Date:* Mon, 24 Nov 2026\n\nold", "Bold headers too."),
    # Outlook in Hindi
    ("नया वीडियो भेजा है।\n\nप्रेषक: डेस्क <desk@example.com>\nभेजा गया: सोमवार\nविषय: खबर\n\nपुराना", "नया वीडियो भेजा है।"),
    # Gmail in Hindi, one line and wrapped
    ("फीड भेज दी है।\n\nसोम, 24 नव॰ 2026 को 10:15 am बजे Desk <desk@example.com> ने लिखा:\n> पुराना पाठ",
     "फीड भेज दी है।"),
    ("फीड भेज दी है।\n\nसोम, 24 नव॰ 2026 को 10:15 am बजे राम कुमार\n<ram@example.com> ने लिखा:\n> पुराना",
     "फीड भेज दी है।"),
    # A trailing ">" block with no header above it
    ("Thanks, sending now.\n\n> can you send the bytes?\n> by 5 pm", "Thanks, sending now."),
    # Forwarded banner
    ("FYI\n\n---------- Forwarded message ---------\nFrom: x\nDate: y\n\nbody", "FYI"),
])
def test_quoted_history_is_cut(text, expected):
    assert strip_quoted(text) == expected


@pytest.mark.parametrize("text", [
    "Plain message, nothing quoted.\nSecond line.",
    # A script line that looks like the Hindi header but has no address: kept
    "विधायक ने कलेक्टर को पत्र में लिखा:\nसड़क की मरम्मत हो",
    # "From:" in the text without a Sent/Date line after it: not a header
    "From: the district hospital, a report on beds.\nMore text.",
    # Inline ">" lines in the middle are the sender's own reply style: kept
    "> your question\nmy answer\nthanks",
    # A press note's own From:/Date: lines (no address, no Sent:/To:): kept
    "Press note attached.\n\nFrom: District Collector Office, Indore\nDate: 24 Nov 2026\nThe collector said roads...",
    # A story line ending in "wrote:" with no address: kept
    "Story text.\nOn Monday the minister wrote:\n\"We will build the road.\"",
    "",
])
def test_own_text_is_kept(text):
    assert strip_quoted(text) == text


def test_body_line_before_wrapped_header_is_kept():
    text = "On Monday we filmed the rally\nOn Mon, 24 Nov 2026, Desk <d@example.com> wrote:\n> old"
    assert strip_quoted(text) == "On Monday we filmed the rally"


def test_bare_forward_falls_back_to_full_text():
    text = "On Mon, 24 Nov 2026, Desk <d@example.com> wrote:\n> the whole script"
    assert strip_quoted(text) == text


def test_none_and_crlf():
    assert strip_quoted(None) == ""
    assert strip_quoted("new\r\n\r\n-----Original Message-----\r\nold") == "new"
