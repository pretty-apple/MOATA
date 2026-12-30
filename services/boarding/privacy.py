import re
import unicodedata

CONTACT = re.compile(
    r"(?<!\d)(?:(?:\+?82|0)(?:[\s\-.()/·_~]*\d){7,10}|01[016-9]\D{0,3}\d{3,4}\D{0,3}\d{4}|\d{4}[\s\-.()/·_~]?\d{4})(?!\d)"
    r"|\S@\S|\S\s*@\s*[\w-]+\s*\.\s*[a-zA-Z]")
SPOKEN_WORDS = {"하나": "1", "다섯": "5", "여섯": "6", "일곱": "7", "여덟": "8", "아홉": "9", "둘": "2", "셋": "3", "넷": "4"}
SPOKEN_DIGITS = str.maketrans("공영일이삼사오육칠팔구", "00123456789")
GAP = r"[\s\-.,]*"
SPOKEN_PHONE = re.compile(
    rf"(?<!\d)(?:0(?:{GAP}\d){{8}}"
    rf"|0{GAP}(?:2|1{GAP}[016-9]|[3-7](?:{GAP}\d){{1,2}})[^013-9]{{0,9}}\d(?:{GAP}\d){{2,3}}[^013-9]{{0,9}}\d(?:{GAP}\d){{3}}"
    r"|\d{4}[\s\-]*\d{4}(?!에|요))"
)
ONE_DIGIT = rf"(?:{'|'.join(SPOKEN_WORDS)}|[공영일이삼사오육칠팔구])"
EIGHT_DIGITS = re.compile(rf"{ONE_DIGIT}(?:[\s\-]*{ONE_DIGIT}){{7}}")


def has_contact(text: str | None) -> bool:
    visible = "".join(c for c in unicodedata.normalize("NFKC", text or "") if unicodedata.category(c) != "Cf")
    spoken = re.sub("|".join(SPOKEN_WORDS), lambda found: SPOKEN_WORDS[found[0]], visible).translate(SPOKEN_DIGITS)
    return bool(CONTACT.search(visible) or EIGHT_DIGITS.search(visible) or SPOKEN_PHONE.search(spoken))
