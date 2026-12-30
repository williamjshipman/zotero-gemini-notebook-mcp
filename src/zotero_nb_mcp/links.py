"""Find the web pages that a note points to, such as a paper's project page or code."""

from __future__ import annotations

import re

from pydantic import AnyHttpUrl, TypeAdapter
from pydantic import ValidationError as PydanticValidationError

# Authors often leave out "https://" for these hosts. Accepting every "word.com" would also
# match email addresses and company names.
_URL_RE = re.compile(
    r"(?:https?://|www\.|(?<![\w.@/-])(?:github\.com|sites\.google\.com|[\w-]+\.github\.io)/)"
    r"[^\s<>{}\"“”]+",
    re.IGNORECASE,
)
_MARKDOWN_LINK_RE = re.compile(r"\[([^\]]*)\]\((https?://[^)\s]+)\)")
_IMPORT_PREFIX_RE = re.compile(r"Comment: |#+ \w+\n")
# "Project page: ", "Code for our experiments is available at ", also before LaTeX's \url{
_LABEL_RE = re.compile(
    r"\b(?:(?:home|web)?pages?|(?:web)?sites?|codes?|codebase|repo(?:sitory)?|videos?|demos?|blog)\b"
    r"[^.!?;:…\n]{0,60}:?\s*(?:\\(?:url|href)\{)?$",
    re.IGNORECASE,
)
_MOSTLY_URL = 0.5
_MAX_URL_LENGTH = 300  # leaves room for the rest of a source's display name
_PAPER_HOSTS = {"doi.org", "dx.doi.org", "arxiv.org"}
_URL_ADAPTER = TypeAdapter(AnyHttpUrl)


def _clean(url: str) -> str:
    url = url.rstrip(".,;:!?'\"]*`\\")
    while url.endswith(")") and url.count("(") < url.count(")"):
        url = url[:-1].rstrip(".,;")
    return url


def _is_public_page(url: str) -> bool:
    if len(url) > _MAX_URL_LENGTH:
        return False
    try:
        parsed = _URL_ADAPTER.validate_python(url)
    except PydanticValidationError:
        return False
    host = (parsed.host or "").removeprefix("www.")
    return "." in host and host not in _PAPER_HOSTS and not parsed.username and not parsed.password


def page_key(text: str) -> str:
    """Return a page's address without the parts that vary, from a URL or a source's name."""
    address = text.split(maxsplit=1)[0] if text.strip() else ""
    address = re.sub(r"^(?:https?://)?(?:www\.)?", "", address, flags=re.IGNORECASE)
    host, slash, rest = address.partition("/")
    return (host.lower() + slash + rest).rstrip("/")


def find_page_links(note: str) -> list[str]:
    """Return the links of a Markdown note that is mostly links, or that labels them as pages."""
    text = _IMPORT_PREFIX_RE.sub("", _MARKDOWN_LINK_RE.sub(r"\1 \2", note), count=1)
    matches = [(match.start(), _clean(match[0])) for match in _URL_RE.finditer(text)]
    length = len(re.sub(r"\s", "", text))
    mostly_url = sum(len(url) for _, url in matches) >= _MOSTLY_URL * length
    links: dict[str, str] = {}
    for start, address in matches:
        if not mostly_url and not _LABEL_RE.search(text[:start]):
            continue
        has_scheme = address.lower().startswith(("http://", "https://"))
        url = address if has_scheme else f"https://{address}"
        if _is_public_page(url):
            links.setdefault(page_key(url), url)
    return list(links.values())
