"""Find exact Trakt entries and cache title previews for the local web app."""

from functools import lru_cache
import re
from unicodedata import normalize
from urllib.parse import urlsplit

import requests

import next_watch as engine


KINDS = ("movie", "show")
POSTER_LIMIT = 1024 * 1024


def reference(kind, identifier, slug=None):
    if kind not in KINDS or type(identifier) is not int or identifier < 1:
        return None
    path = slug if isinstance(slug, str) and re.fullmatch(r"[a-z0-9-]+", slug) else identifier
    return {"kind": kind, "id": identifier, "url": f"https://trakt.tv/{kind}s/{path}"}


def release_reference(row):
    return reference(row.get("kind") or "movie", row.get("trakt_id"), row.get("trakt_slug"))


def normalized_title(title):
    return " ".join(normalize("NFKC", str(title or "")).casefold().split())


def title_year(year):
    match = re.match(r"^\s*(\d{4})(?!\d)", str(year or ""))
    return match[1] if match else ""


def matching_reference(rows, title, year, kinds):
    matches = {}
    for row in rows:
        if (row.get("kind") not in kinds or normalized_title(row.get("title")) != title
                or (year and title_year(row.get("year")) != year)):
            continue
        ref = release_reference(row)
        if ref:
            matches[(ref["kind"], ref["id"])] = ref
    return next(iter(matches.values())) if len(matches) == 1 else None


@lru_cache(maxsize=192)
def search_reference(client_id, title, year, kinds):
    cfg = {"trakt_client_id": client_id}
    for suffix in ("/exact", ""):
        rows = []
        for kind in kinds:
            payload = engine.trakt_get(
                cfg, None, f"/search/{kind}{suffix}", {"query": title, "limit": 20},
                optional=True, timeout=7,
            )
            for entry in payload or []:
                media = entry.get(kind) if isinstance(entry, dict) else None
                if isinstance(media, dict):
                    ids = media.get("ids") or {}
                    rows.append({**media, "kind": kind, "trakt_id": ids.get("trakt"), "trakt_slug": ids.get("slug")})
        match = matching_reference(rows, normalized_title(title), year, kinds)
        if match:
            return match
    return None


def recommendation_reference(client_id, pick, releases):
    title = pick["title"]
    year = title_year(pick["year"])
    kind = pick["kind"].lower().strip()
    if kind in ("movie", "movies", "film", "feature film"):
        kinds = ("movie",)
    elif kind in ("show", "shows", "tv", "series", "tv show", "tv series", "miniseries", "mini-series"):
        kinds = ("show",)
    else:
        kinds = KINDS
    if year:
        known = matching_reference(releases, normalized_title(title), year, kinds)
        if known:
            return known
    try:
        return search_reference(client_id, title, year, kinds)
    except (requests.RequestException, RuntimeError, ValueError):
        return None


def poster_source(images):
    if not isinstance(images, dict):
        return None
    for source in images.get("poster") or []:
        if not isinstance(source, str):
            continue
        url = source if "://" in source else "https://" + source
        try:
            parts = urlsplit(url)
            host = parts.hostname or ""
            cdn = host == "media.trakt.tv" or re.fullmatch(r"walter(?:-[a-z0-9]+)?\.trakt\.tv", host)
            if (parts.scheme == "https" and cdn and parts.path and
                    not (parts.username or parts.password or parts.port not in (None, 443))):
                return url
        except ValueError:
            continue
    return None


@lru_cache(maxsize=192)
def preview(client_id, kind, identifier):
    data = engine.trakt_get(
        {"trakt_client_id": client_id}, None, f"/{kind}s/{identifier}",
        {"extended": "full"}, optional=True, timeout=8,
    )
    if not isinstance(data, dict) or not data.get("title"):
        return None
    return {
        "title": str(data["title"]), "year": data.get("year"), "kind": kind,
        "overview": str(data.get("overview") or ""),
        "poster_source": poster_source(data.get("images")),
    }


@lru_cache(maxsize=96)
def cached_poster(url):
    with requests.get(url, timeout=(4, 8), stream=True, allow_redirects=False) as response:
        response.raise_for_status()
        mime = response.headers.get("Content-Type", "").split(";", 1)[0].lower()
        if mime not in ("image/webp", "image/jpeg", "image/png"):
            return None
        buffer = bytearray()
        for chunk in response.iter_content(chunk_size=32768):
            if len(buffer) + len(chunk) > POSTER_LIMIT:
                return None
            buffer.extend(chunk)
        return (bytes(buffer), mime) if buffer else None

