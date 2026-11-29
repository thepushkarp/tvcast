"""Keyless Jikan v4 (MyAnimeList) client with polite pacing and defensive validation."""
import collections
import json
import math
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

JIKAN_BASE = "https://api.jikan.moe/v4/"
MAL_PREFIX_URL = "https://myanimelist.net/search/prefix.json"
USER_AGENT = "TV-Cast (https://github.com/thepushkarp/tvcast)"
REQUEST_TIMEOUT = 6
MIN_INTERVAL = 0.45
WINDOW_SECONDS = 60.0
MAX_PER_WINDOW = 50
ALLOWED_IMAGE_HOSTS = ("cdn.myanimelist.net", "myanimelist.cdn-dena.com")
MAL_CERTIFICATIONS = {
    "G - All Ages": "TV-G",
    "PG - Children": "TV-PG",
    "PG-13 - Teens 13 or older": "TV-14",
    "R - 17+ (violence & profanity)": "TV-MA",
    "R+ - Mild Nudity": "TV-MA",
    "Rx - Hentai": "TV-MA",
}


class JikanUnavailable(RuntimeError):
    """Temporary Jikan outage or rate limit; pause Jikan jobs without pausing TMDB."""


class JikanNotFound(RuntimeError):
    """Requested anime or episode does not exist on MyAnimeList."""


def _valid_score(value):
    return type(value) in (int, float) and math.isfinite(value) and 1 <= value <= 10


def _valid_url(url, hosts):
    if not isinstance(url, str):
        return False
    parts = urllib.parse.urlsplit(url)
    return (
        parts.scheme == "https"
        and parts.hostname in hosts
        and not parts.username
        and not parts.password
        and bool(parts.path)
        and not any(c.isspace() for c in url)
    )


def _extract_year(item):
    year = item.get("year")
    if type(year) is int and 1800 <= year <= 2200:
        return year
    aired = item.get("aired")
    if isinstance(aired, dict):
        prop = aired.get("prop")
        if isinstance(prop, dict):
            start = prop.get("from")
            if isinstance(start, dict) and type(start.get("year")) is int:
                return start["year"]
        raw = str(aired.get("from") or "")[:4]
        if raw.isdigit():
            return int(raw)
    return None


def _extract_end_year(item):
    aired = item.get("aired")
    if isinstance(aired, dict):
        prop = aired.get("prop")
        if isinstance(prop, dict):
            end = prop.get("to")
            if isinstance(end, dict) and type(end.get("year")) is int:
                return end["year"]
        raw = str(aired.get("to") or "")[:4]
        if raw.isdigit():
            return int(raw)
    return None


def _collect_synonyms(item):
    seen, out = set(), []
    candidates = [item.get("title"), item.get("title_english"), item.get("title_japanese")]
    for entry in item.get("titles") or []:
        if isinstance(entry, dict):
            candidates.append(entry.get("title"))
    for syn in item.get("title_synonyms") or []:
        candidates.append(syn)
    for value in candidates:
        if isinstance(value, str) and value.strip() and value.strip() not in seen:
            seen.add(value.strip())
            out.append(value.strip())
    return out


class JikanClient:
    def __init__(self, min_interval=MIN_INTERVAL):
        self.min_interval = min_interval
        self.lock = threading.Lock()
        self.last_request = 0.0
        self.window = collections.deque()
        self.retry_at = 0.0

    def _pace(self):
        while True:
            with self.lock:
                now = time.monotonic()
                while self.window and now - self.window[0] >= WINDOW_SECONDS:
                    self.window.popleft()
                wait = max(0.0, self.min_interval - (now - self.last_request))
                if len(self.window) >= MAX_PER_WINDOW:
                    wait = max(wait, WINDOW_SECONDS - (now - self.window[0]) + 0.05)
                if wait <= 0:
                    self.last_request = now
                    self.window.append(now)
                    return
            time.sleep(wait)

    def request(self, path, params=None):
        with self.lock:
            retry_at = self.retry_at
        if time.time() < retry_at:
            raise JikanUnavailable("MyAnimeList (Jikan) is rate limiting requests; anime information will retry automatically")
        self._pace()
        url = JIKAN_BASE + path.lstrip("/")
        if params:
            url += "?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as response:
                raw = response.read(4 * 1024 * 1024 + 1)
            if len(raw) > 4 * 1024 * 1024:
                raise RuntimeError("Jikan returned an oversized response")
            result = json.loads(raw)
            if not isinstance(result, dict):
                raise RuntimeError("Jikan returned invalid anime information; try Refresh metadata")
            return result
        except urllib.error.HTTPError as e:
            if e.code == 404:
                raise JikanNotFound("Anime entry not found on MyAnimeList") from e
            if e.code == 429:
                delay = e.headers.get("Retry-After", "60") if e.headers else "60"
                seconds = max(30, min(int(delay), 3600)) if str(delay).isdigit() else 60
                with self.lock:
                    self.retry_at = time.time() + seconds
                raise JikanUnavailable("MyAnimeList (Jikan) is rate limiting requests; anime information will retry automatically") from e
            if e.code >= 500:
                raise JikanUnavailable("MyAnimeList (Jikan) is temporarily unavailable; anime information will retry automatically") from e
            raise RuntimeError("MyAnimeList (Jikan) request failed (HTTP %d); try Refresh metadata" % e.code) from e
        except (OSError, ValueError) as e:
            raise JikanUnavailable("Cannot reach MyAnimeList (Jikan); check your connection. Retrying automatically") from e

    def search_mal_prefix(self, title, year=None):
        """Fallback keyless search via MyAnimeList's public prefix JSON when api.jikan.moe is unreachable."""
        if not isinstance(title, str) or not title.strip() or len(title) > 300:
            raise ValueError("Enter a series title (up to 300 characters)")
        url = MAL_PREFIX_URL + "?" + urllib.parse.urlencode({"type": "anime", "keyword": title.strip()})
        req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=10) as response:
                raw = response.read(1024 * 1024 + 1)
            if len(raw) > 1024 * 1024:
                raise RuntimeError("MyAnimeList returned an oversized response")
            data = json.loads(raw)
        except (OSError, ValueError) as e:
            raise JikanUnavailable("Cannot reach MyAnimeList; check your connection. Retrying automatically") from e
        results = []
        for cat in (data.get("categories") or []) if isinstance(data, dict) else []:
            if not isinstance(cat, dict):
                continue
            for item in cat.get("items") or []:
                if not isinstance(item, dict) or type(item.get("id")) is not int or item["id"] <= 0:
                    continue
                name = item.get("name") or ""
                if not isinstance(name, str) or not name:
                    continue
                payload = item.get("payload") if isinstance(item.get("payload"), dict) else {}
                item_year = payload.get("start_year") if type(payload.get("start_year")) is int else None
                if year not in (None, "") and item_year is not None and abs(item_year - int(year)) > 1:
                    continue
                raw_score = payload.get("score")
                mal_score = None
                try:
                    parsed_score = float(raw_score)
                    if _valid_score(parsed_score):
                        mal_score = round(parsed_score, 2)
                except (TypeError, ValueError):
                    pass
                results.append({
                    "provider": "jikan",
                    "id": item["id"],
                    "title": name,
                    "original_title": name,
                    "romaji_title": name,
                    "synonyms": [name],
                    "year": item_year,
                    "type": payload.get("media_type") or "",
                    "episodes": None,
                    "overview": "",
                    "mal_score": mal_score,
                    "mal_url": "https://myanimelist.net/anime/%d" % item["id"],
                    "status": payload.get("status") or "",
                    "from_prefix": True,
                })
        return {"results": results, "more": False}

    def search(self, title, year=None, page=1):
        if not isinstance(title, str) or not title.strip() or len(title) > 300:
            raise ValueError("Enter a series title (up to 300 characters)")
        params = {"q": title.strip(), "limit": 10}
        if page > 1:
            params["page"] = page
        try:
            data = self.request("anime", params)
        except JikanUnavailable:
            if page == 1:
                return self.search_mal_prefix(title, year)
            raise
        results = []
        for item in data.get("data") or []:
            if not isinstance(item, dict) or type(item.get("mal_id")) is not int or item["mal_id"] <= 0:
                continue
            name = item.get("title_english") or item.get("title") or ""
            if not isinstance(name, str) or not name:
                continue
            item_year = _extract_year(item)
            if year not in (None, "") and item_year is not None:
                if abs(item_year - int(year)) > 1:
                    continue
            results.append({
                "provider": "jikan",
                "id": item["mal_id"],
                "title": name,
                "original_title": item.get("title_japanese") or item.get("title") or "",
                "romaji_title": item.get("title") or "",
                "synonyms": _collect_synonyms(item),
                "year": item_year,
                "type": item.get("type") or "",
                "episodes": item.get("episodes") if type(item.get("episodes")) is int else None,
                "overview": item.get("synopsis") or "",
                "mal_score": round(float(item["score"]), 2) if _valid_score(item.get("score")) else None,
            })
        pagination = data.get("pagination") or {}
        return {"results": results, "more": bool(pagination.get("has_next_page"))}

    def fetch_anime(self, mal_id):
        payload = self.request("anime/%d/full" % mal_id)
        item = payload.get("data")
        if not isinstance(item, dict) or item.get("mal_id") != mal_id:
            raise RuntimeError("Jikan returned invalid anime details; try Refresh metadata")
        title = item.get("title_english") or item.get("title")
        if not isinstance(title, str) or not title:
            raise RuntimeError("Jikan returned an anime without a title")
        genres = []
        for group in (item.get("genres"), item.get("themes")):
            for g in group or []:
                if isinstance(g, dict) and isinstance(g.get("name"), str) and g["name"] not in genres:
                    genres.append(g["name"])
        studios = [
            s["name"] for s in (item.get("studios") or [])
            if isinstance(s, dict) and isinstance(s.get("name"), str) and s["name"].strip()
        ]
        images = item.get("images") or {}
        jpg = images.get("jpg") if isinstance(images, dict) else None
        poster_url = None
        if isinstance(jpg, dict):
            candidate = jpg.get("large_image_url") or jpg.get("image_url")
            if _valid_url(candidate, ALLOWED_IMAGE_HOSTS):
                poster_url = candidate
        wikipedia_url = None
        for ext in item.get("external") or []:
            if isinstance(ext, dict) and isinstance(ext.get("url"), str):
                url = ext["url"].strip()
                if re.fullmatch(r"https://en\.wikipedia\.org/wiki/[^\s?#]+", url):
                    wikipedia_url = url
                    break
        sequel_mal_id = None
        for rel in item.get("relations") or []:
            if isinstance(rel, dict) and rel.get("relation") == "Sequel":
                for entry in rel.get("entry") or []:
                    if isinstance(entry, dict) and entry.get("type") == "anime" \
                            and type(entry.get("mal_id")) is int and entry["mal_id"] > 0:
                        sequel_mal_id = entry["mal_id"]
                        break
            if sequel_mal_id:
                break
        cast, characters = self._fetch_characters(mal_id)
        mal_score = round(float(item["score"]), 2) if _valid_score(item.get("score")) else None
        mal_scored_by = item["scored_by"] if type(item.get("scored_by")) is int and item["scored_by"] > 0 else 0
        mal_rank = item["rank"] if type(item.get("rank")) is int and item["rank"] > 0 else None
        certification = MAL_CERTIFICATIONS.get(item.get("rating") or "")
        return {
            "provider": "jikan",
            "mal_id": mal_id,
            "mal_url": "https://myanimelist.net/anime/%d" % mal_id,
            "mal_score": mal_score,
            "mal_scored_by": mal_scored_by,
            "mal_rank": mal_rank,
            "imdb_id": None,
            "wikidata_id": None,
            "wikipedia_url": wikipedia_url,
            "title": title,
            "original_title": item.get("title_japanese") or item.get("title") or "",
            "romaji_title": item.get("title") or "",
            "year": _extract_year(item),
            "end_year": _extract_end_year(item),
            "status": item.get("status") or "",
            "overview": item.get("synopsis") or "",
            "genres": genres,
            "languages": [{"code": "ja", "name": "Japanese"}],
            "certification": certification,
            "directors": studios,
            "studios": studios,
            "cast": cast,
            "characters": characters,
            "poster_url": poster_url,
            "sequel_mal_id": sequel_mal_id,
        }

    def _fetch_characters(self, mal_id):
        try:
            payload = self.request("anime/%d/characters" % mal_id)
        except (JikanUnavailable, JikanNotFound, RuntimeError):
            return [], {}
        entries = [e for e in (payload.get("data") or []) if isinstance(e, dict)]
        entries.sort(key=lambda e: 0 if e.get("role") == "Main" else 1)
        cast, characters = [], {}
        for entry in entries:
            if len(cast) >= 8:
                break
            char_name = (entry.get("character") or {}).get("name")
            if not isinstance(char_name, str) or not char_name.strip():
                continue
            actors = [a for a in (entry.get("voice_actors") or []) if isinstance(a, dict)]
            actor = next((a for a in actors if a.get("language") == "Japanese"), None) or (actors[0] if actors else None)
            actor_name = (actor.get("person") or {}).get("name") if actor else None
            if isinstance(actor_name, str) and actor_name.strip() and actor_name.strip() not in characters:
                clean_actor = actor_name.strip()
                cast.append(clean_actor)
                characters[clean_actor] = char_name.strip()
        return cast, characters

    def fetch_episodes_page(self, mal_id, page=1):
        payload = self.request("anime/%d/episodes" % mal_id, {"page": page})
        out = []
        for ep in payload.get("data") or []:
            if not isinstance(ep, dict) or type(ep.get("mal_id")) is not int or ep["mal_id"] <= 0:
                continue
            air_raw = str(ep.get("aired") or "")
            out.append({
                "episode": ep["mal_id"],
                "title": ep.get("title") or ep.get("title_romanji") or "",
                "title_japanese": ep.get("title_japanese") or "",
                "title_romanji": ep.get("title_romanji") or "",
                "air_date": air_raw[:10] if len(air_raw) >= 10 else None,
                "filler": bool(ep.get("filler")),
                "recap": bool(ep.get("recap")),
            })
        pagination = payload.get("pagination") or {}
        return out, bool(pagination.get("has_next_page"))

    def fetch_episode_detail(self, mal_id, episode_num):
        payload = self.request("anime/%d/episodes/%d" % (mal_id, episode_num))
        ep = payload.get("data")
        if not isinstance(ep, dict):
            return {}
        air_raw = str(ep.get("aired") or "")
        return {
            "title": ep.get("title") or ep.get("title_romanji") or "",
            "overview": ep.get("synopsis") or "",
            "air_date": air_raw[:10] if len(air_raw) >= 10 else None,
            "filler": bool(ep.get("filler")),
            "recap": bool(ep.get("recap")),
        }

    def download_poster(self, url, dest_path):
        if not _valid_url(url, ALLOWED_IMAGE_HOSTS):
            raise RuntimeError("Jikan returned an unsupported poster URL")
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=15) as response:
                image = response.read(8 * 1024 * 1024 + 1)
            if len(image) > 8 * 1024 * 1024 or not image.startswith(b"\xff\xd8\xff"):
                raise RuntimeError("Jikan returned an invalid poster image")
            os.makedirs(os.path.dirname(dest_path), exist_ok=True)
            with open(dest_path + ".tmp", "wb") as f:
                f.write(image)
            os.replace(dest_path + ".tmp", dest_path)
        except OSError as e:
            raise RuntimeError("Cannot download anime poster; try Refresh metadata when online") from e
