import re
import unicodedata

CONTACT = re.compile(
    r"(?<!\d)(?:(?:\+?82|0)(?:[\s\-.()/·_~]*\d){7,10}|01[016-9]\D{0,3}\d{3,4}\D{0,3}\d{4}|\d{4}[\s\-.()/·_~]?\d{4})(?!\d)"
    r"|\S@\S|\S\s*@\s*[\w-]+\s*\.\s*[a-zA-Z]")
SPOKEN_DIGITS = str.maketrans("공영일이삼사오육칠팔구", "00123456789")
GAP = r"[\s\-.,]*"
SPOKEN_PHONE = re.compile(
    rf"(?<!\d)(?:0(?:{GAP}\d){{8}}"
    rf"|0{GAP}(?:2|1{GAP}[016-9]|[3-7](?:{GAP}\d){{1,2}})[^013-9]{{0,9}}\d(?:{GAP}\d){{2,3}}[^013-9]{{0,9}}\d(?:{GAP}\d){{3}})"
)


def has_contact(text: str | None) -> bool:
    visible = "".join(c for c in unicodedata.normalize("NFKC", text or "") if unicodedata.category(c) != "Cf")
    return bool(CONTACT.search(visible) or SPOKEN_PHONE.search(visible.translate(SPOKEN_DIGITS)))
