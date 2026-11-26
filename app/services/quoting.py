"""The new part of an email, for the desk's chat view (message_out body_text).

mail.clean_body already trims most quoted history at intake, but it deliberately keeps a quoted script when the new
part has none (so the desk never loses a script), and older rows predate it. In a chat each bubble should show only
what that email added; the full text stays in messages.text and message_out text.

Cut at the first of:
    On <date>, <name> <address> wrote:           (Gmail/Apple; may wrap over up to three lines)
    <दिन, तारीख> को <समय> <नाम> <पता> ने लिखा:     (Gmail in Hindi; may wrap the same way)
    -----Original Message----- / ---------- Forwarded message ----------
    From: ...  followed by Sent:/Date: within four lines   (Outlook; also प्रेषक: / भेजा गया:)
then drop a trailing block of ">"-quoted lines and any separator lines left above the cut. When nothing of the
sender's own would remain (a bare forward), the full text is returned instead of an empty bubble.
"""
import re

# The address is required, as in the Hindi header: "On Monday the minister wrote:" is story text
_WROTE_EN = re.compile(r"^On\s.+@.+\swrote:\s*$", re.I)
# Gmail always puts the address in the Hindi header; requiring it keeps a script line such as
# "विधायक ने कलेक्टर को पत्र में लिखा:" from being taken for one.
_WROTE_HI = re.compile(r"^\S.*\sको\s.*@.*\sने\s*लिखा\s*:?\s*$")
_BANNER = re.compile(r"^-{2,}\s*(?:Original Message|Forwarded message)\s*-{2,}\s*$", re.I)
_FROM = re.compile(r"^\**\s*(?:From|प्रेषक)\s*:\**\s*\S", re.I)
_SENT = re.compile(r"^\**\s*(?:Sent|Date|भेजा गया|दिनांक)\s*:", re.I)
_TO_SUBJECT = re.compile(r"^\**\s*(?:To|Subject|प्रति|विषय)\s*:", re.I)
_SENT_ONLY = re.compile(r"^\**\s*(?:Sent|भेजा गया)\s*:", re.I)
_SEPARATOR = re.compile(r"^\s*(?:_{3,}|-{2,})?\s*$")
_MAX_WRAP = 3  # a wrapped "wrote:" header spans at most this many lines
_HEADER_LOOKAHEAD = 4


def _wrote_at(lines: list[str], i: int) -> bool:
    """Line i starts an "On ... wrote:" / "को ... ने लिखा:" header, on one line or wrapped over the next two."""
    for span in range(1, _MAX_WRAP + 1):
        if i + span > len(lines):
            break
        if span > 1 and _is_wrote(lines[i + span - 1].strip()):
            return False  # the header starts on that later line, not here (line i is the sender's own text)
        if _is_wrote(" ".join(l.strip() for l in lines[i:i + span])):
            return True
    return False


def _is_wrote(text: str) -> bool:
    return bool(_WROTE_EN.match(text) or _WROTE_HI.match(text))


def _header_at(lines: list[str], i: int) -> bool:
    """A mail header block, not a press note's own "From: Collector office / Date: 24 Nov" lines: it starts after a
    blank or separator line, and has an address, or Outlook's Sent: with To:/Subject:."""
    if not _FROM.match(lines[i].strip()) or (i and not _SEPARATOR.match(lines[i - 1])):
        return False
    block = [n.strip() for n in lines[i + 1:i + 1 + _HEADER_LOOKAHEAD]]
    if not any(_SENT.match(n) for n in block):
        return False
    if any("@" in n for n in [lines[i], *block]):
        return True
    return any(_SENT_ONLY.match(n) for n in block) and any(_TO_SUBJECT.match(n) for n in block)


def _cut_index(lines: list[str]) -> int | None:
    for i, line in enumerate(lines):
        if _BANNER.match(line.strip()) or _header_at(lines, i) or _wrote_at(lines, i):
            return i
    return None


def _drop_trailing(lines: list[str]) -> list[str]:
    """Trailing blank/separator lines, then a trailing ">"-quoted block, then the separators above it."""
    end = len(lines)
    while end and _SEPARATOR.match(lines[end - 1]):
        end -= 1
    while end and lines[end - 1].lstrip().startswith(">"):
        end -= 1
    while end and _SEPARATOR.match(lines[end - 1]):
        end -= 1
    return lines[:end]


def strip_quoted(text: str | None) -> str:
    if not text:
        return text or ""
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    cut = _cut_index(lines)
    kept = _drop_trailing(lines[:cut] if cut is not None else lines)
    new = "\n".join(kept).strip()
    return new or text
