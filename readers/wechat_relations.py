"""What a WeChat message quotes and whom it mentions, parsed from its stored XML (#68)."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from dataclasses import dataclass

from wechat_cli.core.messages import (
    _XML_UNSAFE_RE,
    _format_app_message_text,
    _parse_int,
    decompress_content,
    format_msg_type,
)

_APP_BASE_TYPE = 49
_QUOTE_SUBTYPE = 57
QUOTE_LOCAL_TYPE = (_QUOTE_SUBTYPE << 32) | _APP_BASE_TYPE

# "Everyone", as an ordinary mention and as a group announcement
_EVERYONE_IDS = frozenset({"notify@all", "announcement@all"})


@dataclass(frozen=True)
class QuoteData:
    """The quote data stored inside the quoting message. `author_id` can be trusted in groups only, and is empty when absent."""

    server_id: int | None  # None: the original cannot be looked up
    author_id: str
    timestamp: int | None
    text: str
    problems: tuple[str, ...]  # what is present but could not be read; the other fields hold what was


def _parse_xml(content: str) -> ET.Element:
    """Parse without the upstream's length limit, which real quotes exceed; its refusal of DTDs and entities is kept."""
    if _XML_UNSAFE_RE.search(content):
        raise ValueError("XML with a DTD or entity declaration is not parsed")
    return ET.fromstring(content)


def _strip_sender_prefix(content: str) -> str:
    """Drop the "<id>:<newline>" before an XML document; some have none, and a colon and line break inside them is content."""
    if content.lstrip().startswith("<"):
        return content
    _, separator, rest = content.partition(":\n")
    return rest if separator else content


def parse_mentions(source, source_ct, self_id: str) -> tuple[bool | None, bool]:
    """Return (mentions_me, mentions_all). Raises when the source metadata cannot be decoded."""
    if source is None:
        return False, False
    decoded = decompress_content(source, source_ct)
    if decoded is None:
        raise ValueError("decompression failed")
    # Some messages carry another document or plain text here; those mention nobody
    if "<atuserlist" not in decoded:
        return False, False
    ids = {entry.strip() for entry in (_parse_xml(decoded).findtext("atuserlist") or "").split(",")} - {""}
    people = ids - _EVERYONE_IDS
    mentions_me = self_id in people if self_id or not people else None
    return mentions_me, bool(ids & _EVERYONE_IDS)


def _quoted_text(ref_type: int | None, content: str, problems: list[str]) -> str:
    """The quoted words in full, or the placeholder an ordinary message of that type shows; never raw XML.

    A placeholder that stands for a link or file whose document could not be read is added to `problems`.
    """
    if ref_type == 1:
        return content
    if ref_type == _APP_BASE_TYPE:
        document = _strip_sender_prefix(content)
        if document.strip() and not document.lstrip().startswith("<"):
            return content  # a few hold the words themselves
        appmsg = None
        if document.strip():
            try:
                appmsg = _parse_xml(document).find(".//appmsg")
                if appmsg is None:
                    problems.append("quoted content could not be read: no appmsg element")
            except (ET.ParseError, ValueError) as e:
                problems.append(f"quoted content could not be read: {e}")
        title = app_type = ""
        if appmsg is not None:
            title, app_type = appmsg.findtext("title") or "", appmsg.findtext("type") or ""
        if _parse_int(app_type.strip()) == _QUOTE_SUBTYPE and title.strip():
            return title  # the quoted message is itself a reply: its title is what its author wrote
        # Only the title and type decide the placeholder, and a document of just those stays within the upstream's length limit
        root = ET.Element("msg")
        reduced = ET.SubElement(root, "appmsg")
        ET.SubElement(reduced, "title").text = title
        ET.SubElement(reduced, "type").text = app_type
        return _format_app_message_text(ET.tostring(root, encoding="unicode"), ref_type, False, "", "", {}, None)
    if not ref_type:
        return content if content.strip() and not _strip_sender_prefix(content).lstrip().startswith("<") else "[引用消息]"
    return f"[{format_msg_type(ref_type)}]"


def parse_quote(content, content_ct, conversation_id: str) -> QuoteData:
    """Parse the quote data of a message whose local_type is QUOTE_LOCAL_TYPE.

    Raises when there is none to read; a single unreadable field is unknown and listed in `problems`.
    """
    decoded = decompress_content(content, content_ct)
    if decoded is None:
        raise ValueError("decompression failed")
    ref = _parse_xml(_strip_sender_prefix(decoded)).find(".//appmsg/refermsg")
    if ref is None:
        raise ValueError("no refermsg element")

    def field(name):
        return (ref.findtext(name) or "").strip()

    problems: list[str] = []

    def number(name):
        """The number in a field; None when it is 0, absent or unreadable."""
        try:
            return int(field(name) or 0) or None
        except ValueError:
            problems.append(f"quoted {name} is not a number")
            return None

    author_id = field("chatusr") or field("fromusr")
    return QuoteData(
        server_id=number("svrid"),
        # In a group, fromusr is normally the group itself, which is nobody's author id
        author_id="" if author_id == conversation_id else author_id,
        timestamp=number("createtime"),
        text=_quoted_text(number("type"), ref.findtext("content") or "", problems),
        problems=tuple(problems),
    )
