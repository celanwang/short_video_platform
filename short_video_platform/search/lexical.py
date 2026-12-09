import re
import unicodedata


# Encode overlapping Han bigrams and alphanumeric words as ASCII tokens.
# Vespa applies BM25 to these same tokens at indexing and query time.
_WORD = re.compile(r"[\u3400-\u9fff]+|[a-z0-9]+")
_ALIASES = (
    ("下雨时", "雨天"), ("下雨", "雨天"), ("雨中", "雨天"),
    ("搭帐篷", "搭帐"), ("撑起外帐", "搭外帐"), ("撑外帐", "搭外帐"),
    ("营钉", "地钉"),
)


def terms(text):
    text = unicodedata.normalize("NFKC", text).casefold()
    for original, normalized in _ALIASES:
        text = text.replace(original, normalized)
    for token in _WORD.findall(text):
        if token.isascii():
            yield "w" + token
        else:
            characters = [token] if len(token) == 1 else [
                token[i:i + 2] for i in range(len(token) - 1)
            ]
            yield from ("h" + word.encode().hex() for word in characters)


def indexed_text(text):
    return " ".join(terms(text))
