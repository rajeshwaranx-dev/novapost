"""
parser.py — Log message parsing and filestore button extraction.
"""
import re

from config import QUALITY_RE, SOURCE_RE, EP_RE, LANG_MAP

ASK_TAG_RE   = re.compile(r"^(\s*\[[A-Z|\s]{1,10}\]\s*)+", re.IGNORECASE)
AT_PREFIX_RE = re.compile(r"^@\S+\s*[-_]?\s*", re.IGNORECASE)
YEAR_RE      = re.compile(r"\((\d{4})\)|\b(20\d{2})\b")
SPLIT_PAT    = re.compile(
    r"\b(WEB-DL|HDRip|BluRay|WEBRip|HDCAM|480p|720p|1080p|4K|HQ|CAMRip|TRUE)\b",
    re.IGNORECASE,
)
GENERIC_RE = re.compile(
    r"^[\W\s]*(get\s+shar|download|click\s+here|open|get\s+file|watch|stream)\b",
    re.IGNORECASE,
)


def clean_line(raw: str) -> str:
    raw = ASK_TAG_RE.sub("", raw)
    raw = AT_PREFIX_RE.sub("", raw)
    raw = re.sub(r"[^\x00-\u024F\s()\[\]\-_+.]+", "", raw)
    return raw.strip()


def extract_title_year(text: str) -> tuple[str, int | None]:
    year: int | None = None
    m = YEAR_RE.search(text)
    if m:
        year      = int(m.group(1) or m.group(2))
        title_raw = text[:m.start()]
    else:
        title_raw = SPLIT_PAT.split(text)[0]

    title = re.sub(r"[_\-.]+", " ", title_raw)
    title = re.sub(r"\.(mkv|mp4|avi)$", "", title, flags=re.IGNORECASE)
    title = re.sub(r"\s*S\d{1,2}E?\d*.*$", "", title, flags=re.IGNORECASE)
    title = re.sub(r"\s*EP?\s*\d+.*$", "", title, flags=re.IGNORECASE)
    title = re.sub(r"\s+", " ", title).strip()
    return title, year


def quality_from_text(text: str) -> str:
    m = QUALITY_RE.search(text)
    return m.group(1) if m else ""


def parse_log_message(text: str) -> dict | None:
    if not text or not text.strip():
        return None

    lines      = text.strip().splitlines()
    first_line = clean_line(lines[0])
    title, year = extract_title_year(first_line)

    if not title or len(title) < 2:
        return None

    m             = SOURCE_RE.search(first_line)
    quality_label = m.group(1).upper() if m else "WEB-DL"

    quality = ""
    for line in lines:
        qm = re.search(r"Quality\s*:\s*#?(\S+)", line, re.IGNORECASE)
        if qm:
            quality = qm.group(1).lstrip("#")
            break
    if not quality:
        quality = quality_from_text(first_line)

    # ── Language abbreviation → full name ─────────────────────
    ABBR_MAP = {
        "tam": "Tamil",     "tamil": "Tamil",
        "tel": "Telugu",    "telu": "Telugu",    "telugu": "Telugu",
        "hin": "Hindi",     "hindi": "Hindi",
        "eng": "English",   "english": "English",
        "mal": "Malayalam", "malay": "Malayalam", "malayalam": "Malayalam",
        "kan": "Kannada",   "kanna": "Kannada",   "kannada": "Kannada",
        "mar": "Marathi",   "marathi": "Marathi",
        "ben": "Bengali",   "beng": "Bengali",    "bengali": "Bengali",
    }

    def _normalize_lang(raw: str) -> str:
        return ABBR_MAP.get(raw.strip().lower(), raw.strip().title())

    languages: list[str] = []
    for line in lines:
        if re.search(r"\blang", line, re.IGNORECASE):
            lang_part = re.sub(r"[Ll]ang[a-z]*\s*:\s*", "", line).strip()
            raw_langs = [lx.strip().lstrip("#") for lx in re.split(r"[,+&/\[\]]", lang_part) if lx.strip()]
            languages = [_normalize_lang(l) for l in raw_langs if l]
            break

    if not languages:
        fn_lower  = first_line.lower()
        languages = [name for abbr, name in LANG_MAP.items() if abbr in fn_lower]

    is_series = bool(
        re.search(r"\bS\d{1,2}\s*E?P?\d+\b", first_line, re.IGNORECASE) or
        re.search(r"\bEP?\s*\(?\d", first_line, re.IGNORECASE)
    )

    return {
        "title":         title,
        "year":          year,
        "filename":      first_line,
        "quality":       quality,
        "quality_label": quality_label,
        "languages":     languages,
        "is_series":     is_series,
    }


def file_id_from_url(url: str) -> str:
    m = re.search(r"[?&]start=([^&\s]+)", url)
    return m.group(1) if m else url


# A filestore deep link written in the message: https://t.me/SomeBot?start=fs_xxx  (or worker/?start=…)
START_LINK_RE = re.compile(r"https?://[^\s<>\"']+[?&]start=[^\s<>\"']+", re.IGNORECASE)


def _entry_from_url(url: str, label: str, meta: dict) -> dict:
    """Build a file entry from a link. label = button text ("" when the link is in the text)."""
    label_ascii = "".join(c for c in label if ord(c) < 128).strip()
    if not label or GENERIC_RE.match(label_ascii):
        display = meta.get("filename") or label
    else:
        display = label

    resolution = (quality_from_text(display)
                  or quality_from_text(meta.get("filename", ""))
                  or meta.get("quality", ""))
    source = meta.get("quality_label", "")

    if resolution:
        quality = resolution
    elif source:
        quality = source
    else:
        quality = "HD"

    entry = {
        "display_name": display,
        "quality":      quality,
        "link":         url,
        "file_id":      file_id_from_url(url),
    }
    ep_m = EP_RE.search(display)
    entry["ep"] = int(ep_m.group(1) or ep_m.group(2)) if ep_m else None
    return entry


entry_from_url = _entry_from_url


def extract_button_entry(text: str, reply_markup, meta: dict) -> dict | None:
    """File link from an inline URL button (the "Get File" button)."""
    if reply_markup and hasattr(reply_markup, "inline_keyboard"):
        for row in reply_markup.inline_keyboard:
            for btn in row:
                url      = getattr(btn, "url", None)
                btn_text = (btn.text or "").strip()
                if url and url.startswith("http") and btn_text:
                    return _entry_from_url(url, btn_text, meta)
    return None


def extract_text_link_entry(text: str, entities, meta: dict) -> dict | None:
    """
    File link written in the message itself (no button):
      • a hyperlink  <a href="https://t.me/Bot?start=fs_x">Get File</a>
      • or a plain URL  https://t.me/Bot?start=fs_x
    Only links containing ?start= count, so channel links like t.me/Channel are ignored.
    """
    for e in entities or ():
        url = getattr(e, "url", None)
        if url and START_LINK_RE.fullmatch(url):
            return _entry_from_url(url, "", meta)
    m = START_LINK_RE.search(text or "")
    if m:
        return _entry_from_url(m.group(0).rstrip(").,;"), "", meta)
    return None


def extract_file_entry(text: str, reply_markup, entities, meta: dict) -> dict | None:
    """The file link from a button OR from the text/caption — whichever the filestore bot uses."""
    return (extract_button_entry(text, reply_markup, meta)
            or extract_text_link_entry(text, entities, meta))


def already_stored(files: list, file_id: str, ep, quality: str, display_name: str = "") -> bool:
    for f in files:
        if f.get("file_id") == file_id:
            return True
        if ep is not None and f.get("ep") == ep and f.get("quality") == quality:
            return True
        if ep is None and display_name and f.get("display_name") == display_name and f.get("quality") == quality:
            return True
    return False


def norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (text or "").lower())


def post_key(channel: str, title: str, year, lang: str = "") -> str:
    """lang="" -> no-language/series post, "multi" -> multi-audio post, else per-language post."""
    return f"{norm(channel)}_{norm(title)}_{year or ''}_{norm(lang)}"
    
