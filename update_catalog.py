#!/usr/bin/env python3
"""Build data/catalog.json for Series Explorer from the source site's public
WordPress REST API.

Design rules:
  * Only facts that exist in the source are written. No invented years,
    genres, ratings or plots.
  * Every series lands in exactly one primary genre, chosen by an explicit
    keyword vocabulary that the source itself uses in its episode text.
  * The output is stable: if nothing changed, the catalog file is not touched.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

try:
    import requests
except ImportError:  # pragma: no cover
    sys.exit("requests is required: pip install requests")

OUTPUT_FILE = "data/catalog.json"
STATUS_FILE = "data/status.json"

# The source moved hosts before (x -> y). Try the known hosts in order and
# follow redirects; the API answers on whichever one is current.
HOSTS = ["https://y.cima4p.com", "https://x.cima4p.com"]
API_PATH = "/wp-json/wp/v2"

BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "ar,en-US;q=0.9,en;q=0.8",
    "Referer": "https://y.cima4p.com/",
}

PER_PAGE = 100
WORKERS = 8
RETRIES = 4

# --------------------------------------------------------------------------
# HTTP layer
# --------------------------------------------------------------------------


class ApiError(RuntimeError):
    pass


def _new_session():
    session = requests.Session()
    session.headers.update(BROWSER_HEADERS)
    return session


SESSION = _new_session()
_IMPERSONATE = None  # curl_cffi session, created only if the plain one is blocked


def _impersonating_session():
    """Cloudflare rejects plain python TLS fingerprints from datacenter IPs.
    curl_cffi reproduces a real Chrome handshake, which usually gets through."""
    global _IMPERSONATE
    if _IMPERSONATE is not None:
        return _IMPERSONATE
    try:
        from curl_cffi import requests as curl_requests
    except ImportError:
        return None
    _IMPERSONATE = curl_requests.Session(impersonate="chrome")
    return _IMPERSONATE


def _get_json(session, url, params):
    response = session.get(url, params=params, timeout=60)
    if response.status_code == 400:
        return None, 400, {}
    response.raise_for_status()
    return response.json(), 200, dict(response.headers)


def api_get(path, params):
    """GET an API path, walking host and transport fallbacks.

    Returns (payload, headers) or (None, 400) when the page number is past the
    end (the API's normal way of saying "no more pages").
    """
    last_error = None
    for host in HOSTS:
        url = f"{host}{API_PATH}/{path}"
        try:
            payload, status, headers = _get_json(SESSION, url, params)
            if status == 400:
                return None, {}
            return payload, headers
        except requests.HTTPError as exc:
            status = exc.response.status_code if exc.response is not None else None
            last_error = exc
            if status not in (403, 429, 503, 520, 521, 522):
                raise ApiError(f"{url} -> {exc}") from exc
        except requests.RequestException as exc:
            last_error = exc

    # Blocked or unreachable: retry through a Chrome TLS fingerprint.
    alt = _impersonating_session()
    if alt is not None:
        for host in HOSTS:
            url = f"{host}{API_PATH}/{path}"
            try:
                response = alt.get(url, params=params, timeout=60)
                if response.status_code == 400:
                    return None, {}
                if response.status_code < 400:
                    return response.json(), dict(response.headers)
                last_error = ApiError(f"{url} -> HTTP {response.status_code}")
            except Exception as exc:  # noqa: BLE001 - reported below
                last_error = exc
    raise ApiError(f"source API unreachable: {last_error}")


def fetch_paginated(path, fields, label):
    """Fetch every page of a collection concurrently."""
    first, headers = api_get(path, {"per_page": PER_PAGE, "page": 1, "_fields": fields})
    if not first:
        raise ApiError(f"{label}: first page returned nothing")

    total_pages = 1
    for header in ("X-WP-TotalPages", "x-wp-totalpages"):
        if header in headers and str(headers[header]).isdigit():
            total_pages = max(1, int(headers[header]))
            break

    def page(number):
        payload, _ = api_get(path, {"per_page": PER_PAGE, "page": number, "_fields": fields})
        return payload or []

    pages = {1: first}
    if total_pages > 1:
        with ThreadPoolExecutor(max_workers=WORKERS) as pool:
            for number, payload in zip(
                range(2, total_pages + 1),
                pool.map(page, range(2, total_pages + 1)),
            ):
                pages[number] = payload

    items = []
    for number in range(1, total_pages + 1):
        items.extend(pages.get(number, []))
    print(f"{label}: {len(items)} items over {total_pages} pages", flush=True)
    return items


# --------------------------------------------------------------------------
# Arabic text handling
# --------------------------------------------------------------------------

TASHKEEL = re.compile(r"[\u0617-\u061A\u064B-\u0652\u0670\u0640]")
NON_ARABIC_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")


def normalize(value: str) -> str:
    """Fold Arabic orthography so spelling variants compare equal."""
    value = (value or "").translate(NON_ARABIC_DIGITS)
    value = TASHKEEL.sub("", value)
    value = re.sub(r"[أإآٱ]", "ا", value)
    value = value.replace("ى", "ي").replace("ة", "ه").replace("ؤ", "و").replace("ئ", "ي")
    value = re.sub(r"[^\w\u0600-\u06FF]+", " ", value)
    return re.sub(r"\s+", " ", value).strip().casefold()


def strip_html(value: str) -> str:
    value = re.sub(r"<[^>]+>", " ", value or "")
    value = re.sub(r"&nbsp;?", " ", value)
    value = re.sub(r"&[a-zA-Z]+;", " ", value)
    return re.sub(r"\s+", " ", value).strip()


# --------------------------------------------------------------------------
# Vocabulary: what the source itself says about each series
# --------------------------------------------------------------------------

# Ordered: the first match wins the single primary genre. Order encodes
# specificity (a "رعب" tag beats a generic "دراما" mention).
GENRE_RULES = [
    ("أنمي وكرتون", [r"\bانمي\b", r"\bأنمي\b", r"كرتون", r"رسوم متحركه", r"رسوم متحركة"]),
    ("رعب", [r"\bرعب\b", r"مرعب"]),
    ("خيال علمي", [r"خيال علمي", r"فانتازيا", r"fantasy", r" sci-fi"]),
    ("أكشن", [r"\bاكشن\b", r"\bأكشن\b", r"حركه واثاره", r"حركة وإثارة"]),
    ("غموض وجريمة", [r"بوليسي", r"\bجريمه\b", r"\bجريمة\b", r"غموض", r"محقق", r"تحقيق جنائي"]),
    ("تشويق وإثارة", [r"تشويق", r"اثاره", r"إثارة", r"اثارة", r"تشويقي"]),
    ("كوميدي", [r"كوميدي", r"كوميديا", r"\bساخر", r"كوميدى"]),
    ("رومانسي", [r"رومانسي", r"رومانسيه", r"رومانسية", r"عاطفي"]),
    ("تاريخي", [r"تاريخي", r"تاريخيه", r"تاريخية", r"حربي", r"حربيه", r"حربية"]),
    ("عائلي", [r"عائلي", r"عائليه", r"عائلية", r"دراما اسريه", r"دراما أسرية"]),
    ("طبي", [r"طبي\b", r"طبية", r"مستشفى", r"اطباء", r"أطباء"]),
    ("اجتماعي", [r"اجتماعي", r"اجتماعيه", r"اجتماعية", r"دراما اجتماعية"]),
    ("رياضي", [r"رياضي", r"رياضيه", r"رياضية", r"كره القدم", r"كرة القدم"]),
    ("وثائقي", [r"وثائقي", r"وثائقية"]),
    ("دراما", [r"دراما", r"درامي", r"دراميه", r"درامية"]),
]
GENRE_RULES = [(name, [re.compile(p, re.IGNORECASE) for p in patterns]) for name, patterns in GENRE_RULES]

ARABIC_COUNTRIES = {"مصري", "سعودي", "كويتي", "لبناني", "سوري", "خليجي", "مغاربي"}

COUNTRY_RULES = [
    ("هندي", [r"هندي", r"هنديه", r"هندية"]),
    ("تركي", [r"تركي", r"تركيه", r"تركية"]),
    ("مصري", [r"مصري", r"مصريه", r"مصرية"]),
    ("سعودي", [r"سعودي", r"سعوديه", r"سعودية"]),
    ("كويتي", [r"كويتي", r"كويتيه", r"كويتية"]),
    ("لبناني", [r"لبناني", r"لبنانيه", r"لبنانية"]),
    ("سوري", [r"سوري", r"سوريه", r"سورية"]),
    ("خليجي", [r"خليجي", r"خليجيه", r"خليجية", r"اماراتي", r"إماراتي", r"قطري", r"بحريني", r"عماني"]),
    ("مغاربي", [r"مغربي", r"مغربيه", r"مغربية", r"جزائري", r"تونسي", r"تونسيه"]),
    ("مكسيكي", [r"مكسيكي", r"مكسيكيه", r"مكسيكية"]),
    ("كوري", [r"كوري", r"كوريه", r"كورية"]),
    ("أمريكي", [r"امريكي", r"أمريكي", r"امريكيه", r"أمريكية"]),
    ("لاتيني", [r"لاتيني", r"لاتينيه", r"لاتينية", r"برازيلي", r"كولومبي", r"ارجنتيني", r"أرجنتيني", r"تشيلي", r"بيروفي"]),
    ("فلبيني", [r"فلبيني", r"فلبينيه", r"فلبينية"]),
    ("هندي", [r"باكستاني", r"باكستانية"]),
    ("صيني", [r"صيني", r"صينيه", r"صينية"]),
    ("ياباني", [r"ياباني", r"يابانيه", r"يابانية"]),
    ("تايلاندي", [r"تايلاندي", r"تايلندي", r"تايلاندية"]),
    ("إيراني", [r"ايراني", r"إيراني", r"ايرانية"]),
    ("أوروبي", [r"اسباني", r"إسباني", r"ايطالي", r"إيطالي", r"فرنسي", r"الماني", r"ألماني", r"روسي", r"بوسني", r"يوناني"]),
]
ARABIC_COUNTRIES = {"مصري", "سعودي", "كويتي", "لبناني", "سوري", "خليجي", "مغاربي"}

COUNTRY_RULES = [(name, [re.compile(p) for p in patterns]) for name, patterns in COUNTRY_RULES]

AUDIO_RULES = [
    ("مدبلج", [re.compile(p) for p in [r"مدبلج", r"مدبلجه", r"مدبلجة", r"دبلجه", r"دبلجة"]]),
    ("مترجم", [re.compile(p) for p in [r"مترجم", r"مترجمه", r"مترجمة"]]),
]

# Words that describe the release, not the series.
NOISE_WORDS = [
    "مسلسل", "مسلسله", "مسلسلة", "برنامج", "جميع", "حلقات", "حلقه", "حلقة",
    "كاملة", "كامل", "اون", "لاين", "اونلاين", "بجودة", "عالية", "عاليه",
    "حصريا", "حصري", "مترجم", "مترجمة", "مترجمه", "مدبلج", "مدبلجة", "مدبلجه",
    "دبلجة", "دبلجه", "للعربية", "تحميل", "مشاهدة", "جديد", "الاخيرة", "الأخيرة",
    "والاخيرة", "والأخيرة", "hd", "web", "dl", "فيلم",
]
NOISE_PATTERNS = [
    re.compile(p)
    for p in [
        r"الحلقة\s*\d+.*$",
        r"الحلقه\s*\d+.*$",
        r"حلقة\s*\d+.*$",
        r"episode[\s._-]*\d+.*$",
        r"\bep[\s._-]*\d+.*$",
        r"\bالحلقة\b.*$",
        r"\s+بجودة.*$",
        r"\s+كاملة.*$",
        r"\s+اون لاين.*$",
        r"\s+حصريا.*$",
    ]
]

ORDINALS = {
    "الاول": 1, "الأول": 1, "الاولي": 1, "الأولى": 1,
    "الثاني": 2, "الثانية": 2, "الثانيه": 2,
    "الثالث": 3, "الثالثة": 3, "الثالثه": 3,
    "الرابع": 4, "الرابعة": 4, "الرابعه": 4,
    "الخامس": 5, "الخامسة": 5, "الخامسه": 5,
    "السادس": 6, "السادسة": 6, "السادسه": 6,
    "السابع": 7, "السابعة": 7, "السابعه": 7,
    "الثامن": 8, "الثامنة": 8, "الثامنه": 8,
    "التاسع": 9, "التاسعة": 9, "التاسعه": 9,
    "العاشر": 10, "العاشرة": 10,
}

SEASON_PATTERNS = [
    re.compile(r"(?:الموسم|موسم)\s+(الاول|الأول|الاولي|الأولى|الثاني|الثانية|الثانيه|الثالث|الثالثة|الثالثه|الرابع|الرابعة|الرابعه|الخامس|الخامسة|الخامسه|السادس|السادسة|السادسه|السابع|السابعة|السابعه|الثامن|الثامنة|الثامنه|التاسع|التاسعة|التاسعه|العاشر|العاشرة)\b"),
    re.compile(r"(?:الموسم|موسم)\s+(\d+)"),
    re.compile(r"(?:الجزء|جزء)\s+(الاول|الأول|الاولي|الأولى|الثاني|الثانية|الثانيه|الثالث|الثالثة|الثالثه|الرابع|الرابعة|الرابعه|الخامس|الخامسة|الخامسه|السادس|السادسة|السادسه|السابع|السابعة|السابعه|الثامن|الثامنة|الثامنه|التاسع|التاسعة|التاسعه|العاشر|العاشرة)\b"),
    re.compile(r"(?:الجزء|جزء)\s+(\d+)"),
]


def detect_season(text: str) -> int | None:
    for pattern in SEASON_PATTERNS:
        match = pattern.search(text or "")
        if not match:
            continue
        raw = match.group(1)
        if raw.isdigit():
            return int(raw)
        return ORDINALS.get(raw)
    return None


def episode_number(title: str) -> int | None:
    patterns = [
        r"الحلقة\s*(\d+)",
        r"الحلقه\s*(\d+)",
        r"حلقة\s*(\d+)",
        r"episode[\s._-]*(\d+)",
        r"\bep[\s._-]*(\d+)",
    ]
    for pattern in patterns:
        match = re.search(pattern, title or "", re.IGNORECASE)
        if match:
            return int(match.group(1))
    return None


def detect_audio(*texts) -> str:
    for audio, patterns in AUDIO_RULES:
        for pattern in patterns:
            for text in texts:
                if text and pattern.search(text):
                    return audio
    return "عربي"


def detect_country(text: str) -> str:
    for name, patterns in COUNTRY_RULES:
        for pattern in patterns:
            if pattern.search(text):
                return name
    return ""


def detect_genres(text: str) -> list[str]:
    found = []
    for name, patterns in GENRE_RULES:
        for pattern in patterns:
            if pattern.search(text):
                found.append(name)
                break
    return found


def _drop_noise_words(title: str) -> str:
    noise = {normalize(w) for w in NOISE_WORDS}
    noise_bare = {w[2:] if w.startswith("ال") else w for w in noise}
    kept = []
    for word in title.split():
        key = normalize(word)
        if key in noise or (key.startswith("ال") and key[2:] in noise_bare):
            continue
        kept.append(word)
    return " ".join(kept)


TRAILING_NUMBER = re.compile(r"(?:^|\s)(\d{1,2})\s*$")
TRAILING_ORDINAL = re.compile(
    r"(?:^|\s)(الاول|الأول|الثاني|الثالث|الرابع|الخامس|السادس|السابع|الثامن|التاسع|العاشر)\s*$"
)


def split_title(raw: str) -> tuple[str, int | None]:
    """Split a source name into a clean series name and its part/season."""
    original = strip_html(raw)
    season = detect_season(original)

    title = original.translate(NON_ARABIC_DIGITS)
    for pattern in NOISE_PATTERNS:
        title = pattern.sub(" ", title)
    title = re.sub(r"[«»\"'()\[\]]", " ", title)
    title = re.sub(r"\s+", " ", title).strip(" -–—|:،,.")

    # "الموسم الثاني" / "الجزء 3" are facets, not part of the name.
    title = re.sub(
        r"\b(?:الموسم|موسم|الجزء|جزء)\s+(?:\d+|الاول|الأول|الاولي|الأولى|الثاني|الثانية|الثانيه|الثالث|الثالثة|الثالثه|الرابع|الرابعة|الرابعه|الخامس|الخامسة|الخامسه|السادس|السادسة|السادسه|السابع|السابعة|السابعه|الثامن|الثامنة|الثامنه|التاسع|التاسعة|التاسعه|العاشر|العاشرة)\b",
        " ",
        title,
    )
    title = _drop_noise_words(title)
    title = re.sub(r"\s+", " ", title).strip(" -–—|:،,.")

    # A bare trailing number or ordinal on a series name is its part number
    # ("حبيبتي من تكون 2", "من النظرة الثانية الرابع").
    if season is None:
        match = TRAILING_NUMBER.search(title)
        if match and len(title.split()) > 1:
            season = int(match.group(1))
            title = title[: match.start()].strip()
        else:
            match = TRAILING_ORDINAL.search(title)
            if match and len(title.split()) > 1:
                season = ORDINALS.get(match.group(1))
                title = title[: match.start()].strip()

    title = re.sub(r"\b(?:الموسم|موسم|الجزء|جزء)\b", " ", title)
    title = re.sub(r"\s+", " ", title).strip(" -–—|:،,.")

    # "على مر الزمان 1 الموسم الأول": the season was stated, so the stray
    # number left behind is the same marker, not part of the name.
    if season is not None:
        title = re.sub(r"(?:^|\s)\d{1,2}\s*$", "", title).strip(" -–—|:،,.")
    return title, season


def clean_title(raw: str) -> str:
    return split_title(raw)[0]


# --------------------------------------------------------------------------
# Building the catalog
# --------------------------------------------------------------------------


def similarity(a: str, b: str) -> float:
    left, right = set(normalize(a).split()), set(normalize(b).split())
    if not left or not right:
        return 0.0
    return len(left & right) / len(left | right)


def build(categories, posts):
    cat_by_id = {c["id"]: c for c in categories}
    uncategorized = {c["id"] for c in categories if normalize(c["name"]) in {"غير مصنف", "غير مصنفه", "uncategorized"}}
    uncategorized.add(1)

    usable = {}
    for category in categories:
        if category["id"] in uncategorized or category.get("count", 0) <= 0:
            continue
        title, season = split_title(category["name"])
        if not title:
            continue
        usable[category["id"]] = {
            "title": title,
            "audio": detect_audio(category["name"]),
            "season": season or 1,
            "url": category.get("link", ""),
        }

    print(f"usable categories: {len(usable)}", flush=True)

    # Assign every post to the best-matching usable category, not just the
    # first one the API happens to list.
    groups = defaultdict(lambda: {"posts": [], "excerpts": [], "titles": []})
    orphan = defaultdict(lambda: {"posts": [], "excerpts": [], "titles": []})
    assigned = 0

    for post in posts:
        title = strip_html(post.get("title", {}).get("rendered", ""))
        if not title:
            continue
        candidates = [cid for cid in post.get("categories", []) if cid in usable]
        if candidates:
            best = max(
                candidates,
                key=lambda cid: (
                    round(similarity(title, usable[cid]["title"]), 2),
                    cat_by_id[cid].get("count", 0),
                ),
            )
            key = ("cat", best)
            bucket = groups[key]
            bucket["category_name"] = cat_by_id[best]["name"]
            assigned += 1
        else:
            base = clean_title(title)
            if not base:
                continue
            key = ("title", normalize(base))
            bucket = orphan[key]
            bucket.setdefault("title", base)
        bucket["posts"].append(post)
        excerpt = strip_html(post.get("excerpt", {}).get("rendered", ""))
        if excerpt:
            bucket["excerpts"].append(excerpt)
        bucket["titles"].append(title)

    print(f"posts assigned to a category: {assigned}, grouped by title: {len(posts) - assigned}", flush=True)

    # Fold title-only groups into a category group with the same name.
    by_title = {}
    for (kind, key), bucket in groups.items():
        if kind == "cat":
            by_title.setdefault(normalize(usable[key]["title"]), []).append(bucket)
    for (kind, key), bucket in list(orphan.items()):
        if kind != "title":
            continue
        matches = by_title.get(key)
        if matches:
            target = matches[0]
            target["posts"].extend(bucket["posts"])
            target["excerpts"].extend(bucket["excerpts"])
            target["titles"].extend(bucket["titles"])
            del orphan[(kind, key)]

    series = []
    for (kind, key), bucket in groups.items():
        meta = usable[key]
        series.append(make_series(bucket, meta["title"], meta["audio"], meta["season"], meta["url"], f"cat-{key}"))
    for (kind, key), bucket in orphan.items():
        title = bucket.get("title") or key
        audio = detect_audio(*(bucket["titles"][:5] + bucket["excerpts"][:3]))
        season = split_title(title)[1] or 1
        url = bucket["posts"][0].get("link", "") if bucket["posts"] else ""
        series.append(make_series(bucket, title, audio, season, url, f"title-{key}"))

    # Merge audio versions of the same show into one entry.
    merged = {}
    for item in series:
        group_key = (normalize(item["title"]), item["season"])
        existing = merged.get(group_key)
        if not existing:
            merged[group_key] = item
            continue
        existing["versions"].extend(item["versions"])
        existing["episodeCount"] = max(v["episodeCount"] for v in existing["versions"])
        existing["firstEpisode"] = min(filter(None, [existing["firstEpisode"], item["firstEpisode"]]), default="")
        existing["lastEpisode"] = max(existing["lastEpisode"], item["lastEpisode"])
        if not existing["image"] and item["image"]:
            existing["image"] = item["image"]
        for alias in item["aliases"]:
            if alias not in existing["aliases"]:
                existing["aliases"].append(alias)
        existing["genres"] = list(dict.fromkeys(existing["genres"] + item["genres"]))
        if not existing["country"] and item["country"]:
            existing["country"] = item["country"]

    final = []
    for item in merged.values():
        item["versions"].sort(key=lambda v: -v["episodeCount"])
        item["audio"] = sorted({v["audio"] for v in item["versions"] if v["audio"]})
        item["url"] = item["versions"][0]["url"]
        item["genre"] = item["genres"][0] if item["genres"] else "غير محدد"
        item.pop("_excerpt", None)
        final.append(item)

    final.sort(key=lambda item: (item["lastEpisode"] or "", item["episodeCount"]), reverse=True)
    return final


def vote_audio(category_name, titles, excerpts):
    """The audio track the source itself repeats across this series' episodes."""
    votes = Counter()
    for text in list(titles[:40]) + list(excerpts[:10]) + [category_name]:
        audio = detect_audio(text)
        if audio in ("مدبلج", "مترجم"):
            votes[audio] += 1
    if votes:
        return votes.most_common(1)[0][0]
    return ""


def make_series(bucket, title, audio, season, url, identifier):
    numbers = set()
    first_date = ""
    last_date = ""
    latest_title = ""
    latest_media = 0
    for post in bucket["posts"]:
        date = post.get("date", "")
        if date and (not first_date or date < first_date):
            first_date = date
        if date and date >= last_date:
            last_date = date
            latest_title = strip_html(post.get("title", {}).get("rendered", ""))
            latest_media = post.get("featured_media", 0) or latest_media
        number = episode_number(post.get("title", {}).get("rendered", ""))
        if number is not None:
            numbers.add(number)

    excerpt_blob = " ".join(bucket["excerpts"])
    genres = detect_genres(excerpt_blob) or detect_genres(title) or []
    country = detect_country(excerpt_blob) or detect_country(title)

    # Only claim a language track the source actually states. An unmarked
    # Arabic show is Arabic; an unmarked Turkish one is unknown, not "عربي".
    audio = vote_audio(bucket.get("category_name", ""), bucket["titles"], bucket["excerpts"])
    if not audio:
        audio = "عربي" if country in ARABIC_COUNTRIES else ""

    count = len(numbers) if numbers else len(bucket["posts"])

    return {
        "id": identifier,
        "title": title,
        "aliases": bucket["titles"][:4],
        "season": season,
        "genres": genres,
        "country": country,
        "episodeCount": count,
        "firstEpisode": first_date[:10],
        "lastEpisode": last_date[:10],
        "latestEpisode": latest_title,
        "image": "",
        "url": url,
        "versions": [{"audio": audio, "url": url, "episodeCount": count}],
        "_media": latest_media,
    }


def attach_images(series):
    ids = sorted({item["_media"] for item in series if item.get("_media")})
    if not ids:
        return
    print(f"fetching {len(ids)} posters", flush=True)
    sizes = {}

    def chunk(start):
        batch = ids[start:start + 100]
        payload, _ = api_get(
            "media",
            {
                "include": ",".join(str(i) for i in batch),
                "per_page": 100,
                "_fields": "id,source_url,media_details",
            },
        )
        return payload or []

    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        for payload in pool.map(chunk, range(0, len(ids), 100)):
            for media in payload:
                details = media.get("media_details", {}) or {}
                available = details.get("sizes", {}) or {}
                url = ""
                for name in ("mwp-medium", "medium_large", "large", "mwp-single", "full"):
                    if name in available and available[name].get("source_url"):
                        url = available[name]["source_url"]
                        break
                sizes[media["id"]] = url or media.get("source_url", "")

    for item in series:
        item["image"] = sizes.get(item.pop("_media", 0), "")
    for item in series:
        item.pop("_media", None)


def main():
    started = time.time()
    categories = fetch_paginated("categories", "id,name,slug,count,parent,link", "categories")
    posts = fetch_paginated(
        "posts",
        "id,date,link,title,categories,featured_media,excerpt",
        "posts",
    )
    if not posts:
        raise SystemExit("No posts returned; leaving the existing catalog untouched.")

    series = build(categories, posts)
    if len(series) < 100:
        raise SystemExit(f"Only {len(series)} series built; refusing to overwrite the catalog.")
    attach_images(series)

    total_episodes = sum(item["episodeCount"] for item in series)
    payload = {
        "updatedAt": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "source": {
            "name": "cima4p",
            "baseUrl": HOSTS[0],
            "api": f"{HOSTS[0]}{API_PATH}",
            "postsScanned": len(posts),
            "categories": len(categories),
        },
        "stats": {
            "series": len(series),
            "episodes": total_episodes,
            "withGenre": sum(1 for s in series if s["genre"] != "غير محدد"),
            "withCountry": sum(1 for s in series if s["country"]),
            "withPoster": sum(1 for s in series if s["image"]),
        },
        "series": series,
    }

    fingerprint = hashlib.sha256(
        json.dumps(payload["series"], ensure_ascii=False, sort_keys=True).encode()
    ).hexdigest()

    previous = None
    if os.path.exists(OUTPUT_FILE):
        try:
            with open(OUTPUT_FILE, encoding="utf-8") as handle:
                previous = json.load(handle)
        except (ValueError, OSError):
            previous = None

    os.makedirs("data", exist_ok=True)
    status = {
        "lastRun": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "durationSeconds": round(time.time() - started),
        "postsScanned": len(posts),
        "series": len(series),
        "episodes": total_episodes,
        "changed": True,
    }

    if previous and previous.get("fingerprint") == fingerprint:
        status["changed"] = False
        status["updatedAt"] = previous.get("updatedAt")
        with open(STATUS_FILE, "w", encoding="utf-8") as handle:
            json.dump(status, handle, ensure_ascii=False, indent=2)
        print(f"No data change ({len(series)} series). Catalog left as is.")
        return

    payload["fingerprint"] = fingerprint
    status["updatedAt"] = payload["updatedAt"]
    temporary = OUTPUT_FILE + ".tmp"
    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, separators=(",", ":"))
    os.replace(temporary, OUTPUT_FILE)
    with open(STATUS_FILE, "w", encoding="utf-8") as handle:
        json.dump(status, handle, ensure_ascii=False, indent=2)

    print(
        f"Catalog saved: {len(series)} series, {total_episodes} episodes, "
        f"{payload['stats']['withGenre']} with a genre, "
        f"{payload['stats']['withPoster']} with a poster, "
        f"{round(time.time() - started)}s"
    )


if __name__ == "__main__":
    try:
        main()
    except ApiError as exc:
        sys.exit(f"ERROR: {exc}")
