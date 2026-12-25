import re
import unicodedata

CONTACT = re.compile(
    r"(?<!\d)(?:(?:\+?82|0)(?:[\s\-.()/·_~]*\d){7,10}|01[016-9]\D{0,3}\d{3,4}\D{0,3}\d{4}|\d{4}[\s\-.()/·_~]?\d{4})(?!\d)"
    r"|\S@\S|\S\s*@\s*[\w-]+\s*\.\s*[a-zA-Z]")


def has_contact(text: str | None) -> bool:
    visible = "".join(c for c in unicodedata.normalize("NFKC", text or "") if unicodedata.category(c) != "Cf")
    return bool(CONTACT.search(visible))
