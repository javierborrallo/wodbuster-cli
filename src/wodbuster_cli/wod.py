"""Extract clean text, image URLs and link URLs from WodBuster WOD HTML."""

from html.parser import HTMLParser
from urllib.parse import urlsplit

SKIP_TAGS = frozenset({"script", "style", "template"})
VOID_BREAK_TAGS = frozenset({"br", "hr"})
CELL_TAGS = frozenset({"td", "th"})
BLOCK_TAGS = frozenset({
    "p", "div", "h1", "h2", "h3", "h4", "h5", "h6", "li", "tr",
    "section", "article", "blockquote", "pre", "ul", "ol", "table",
    "dl", "dt", "dd", "header", "footer", "figure", "figcaption", "iframe",
})


def _valid_url(raw: str) -> str | None:
    """Return an absolute http(s) URL (normalising // to https://), or None."""
    text = raw.strip()
    if not text:
        return None
    if any(ord(c) <= 0x20 or ord(c) == 0x7F for c in text):
        return None
    if text.startswith("//"):
        text = f"https:{text}"
    try:
        parsed = urlsplit(text)
    except ValueError:
        return None
    if parsed.scheme not in ("http", "https"):
        return None
    if not parsed.hostname or parsed.username is not None or parsed.password is not None:
        return None
    return text


def _strip_controls(text: str) -> str:
    """Remove C0 control characters and DEL except newline and tab."""
    normalised = text.replace("\r\n", "\n").replace("\r", "\n")
    return "".join(c for c in normalised if (ord(c) >= 0x20 and ord(c) != 0x7F) or c in ("\n", "\t"))


class _WodHtmlParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._chunks: list[str] = []
        self._images: list[str] = []
        self._seen_images: set[str] = set()
        self._links: list[str] = []
        self._seen_links: set[str] = set()

    def _ensure_newline(self) -> None:
        if self._chunks and not self._chunks[-1].endswith("\n"):
            self._chunks.append("\n")

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        name = tag.lower()
        if name in SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return
        if name in VOID_BREAK_TAGS:
            self._chunks.append("\n")
        elif name in BLOCK_TAGS:
            self._ensure_newline()
        elif name in CELL_TAGS:
            self._chunks.append(" ")
        attr_map = {k.lower(): ("" if v is None else v) for k, v in attrs}
        if name == "img":
            url = _valid_url(attr_map.get("src", ""))
            if url is not None and url not in self._seen_images:
                self._seen_images.add(url)
                self._images.append(url)
        elif name == "a":
            url = _valid_url(attr_map.get("href", ""))
            if url is not None and url not in self._seen_links:
                self._seen_links.add(url)
                self._links.append(url)

    def handle_endtag(self, tag: str) -> None:
        name = tag.lower()
        if name in SKIP_TAGS:
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if self._skip_depth > 0:
            return
        if name in BLOCK_TAGS:
            self._ensure_newline()
        elif name in CELL_TAGS:
            self._chunks.append(" ")

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            cleaned = _strip_controls(data)
            if cleaned:
                self._chunks.append(cleaned)

    def result(self) -> tuple[str, tuple[str, ...], tuple[str, ...]]:
        lines = [" ".join(line.split()) for line in "".join(self._chunks).split("\n")]
        start = 0
        while start < len(lines) and lines[start] == "":
            start += 1
        end = len(lines)
        while end > start and lines[end - 1] == "":
            end -= 1
        collapsed: list[str] = []
        for line in lines[start:end]:
            if line == "" and collapsed and collapsed[-1] == "":
                continue
            collapsed.append(line)
        return "\n".join(collapsed), tuple(self._images), tuple(self._links)


def extract_wod_content(html: str) -> tuple[str, tuple[str, ...], tuple[str, ...]]:
    """Extract (text, images, links) from a WodBuster ClasesDesc HTML string."""
    parser = _WodHtmlParser()
    parser.feed(html)
    parser.close()
    return parser.result()
