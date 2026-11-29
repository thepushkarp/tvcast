"""Bounded background TV & anime series enrichment (TMDB TV + keyless Jikan/MAL)."""
import os
import queue
import re
import threading
import time
import urllib.request

from .jikan import JikanClient, JikanNotFound, JikanUnavailable
from .metadata import (
    ERROR_RETRY_SECONDS,
    MATCH_RETRY_SECONDS,
    MAX_SEARCH_PAGES,
    ProviderUnavailable,
    atomic_json,
    normalized,
    read_json,
)

SERIES_MATCH_VERSION = 1
TV_CERTIFICATIONS = ("TV-Y", "TV-Y7", "TV-G", "TV-PG", "TV-14", "TV-MA")
SERIES_CACHE_FIELDS = {"provider", "title", "genres", "languages", "certification", "cast", "episodes"}
PREFERRED_ANIME_TYPES = {"TV", "ONA", "OVA"}
EXCLUDED_ANIME_TYPES = {"Music", "CM", "PV"}


def _year_of(date_str):
    value = str(date_str or "")[:4]
    return int(value) if value.isdigit() else None


def _ordinal(n):
    if 10 <= n % 100 <= 20:
        return "%dth" % n
    return "%d%s" % (n, {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th"))


def _is_anime(data):
    genres = data.get("genres") or []
    langs = [lang.get("code") for lang in (data.get("languages") or []) if isinstance(lang, dict)]
    return "Animation" in genres and "ja" in langs


def map_episode_coords(ep, series, data=None, season_override=None):
    """Resolve effective (season, episode) for an episode file, supporting single-season overrides
    and absolute-to-TMDB-season mapping."""
    ep_num = ep.episode
    season = season_override if season_override is not None else ep.season
    if season is None:
        season = series.season_hint
    if season is None and ep_num is not None and data and data.get("provider") == "tmdb_tv":
        seasons = [
            s for s in (data.get("seasons_summary") or [])
            if isinstance(s, dict) and type(s.get("season_number")) is int and s["season_number"] >= 1
            and type(s.get("episode_count")) is int and s["episode_count"] > 0
        ]
        seasons.sort(key=lambda s: s["season_number"])
        if seasons and ep_num > seasons[0]["episode_count"]:
            remaining = ep_num
            for s in seasons:
                if remaining <= s["episode_count"]:
                    return s["season_number"], remaining
                remaining -= s["episode_count"]
    return (season if season is not None else 1), ep_num


class SeriesMetadata:
    def __init__(self, state, metadata, jikan=None):
        self.state = state
        self.metadata = metadata
        self.directory = metadata.directory
        self.jikan = jikan or JikanClient()
        self.lock = threading.RLock()
        self.jobs = queue.Queue()
        self.pending = set()
        self.cache = {}  # (provider, provider_id) -> dict
        self.fetch_locks = {}
        self.error = None
        self.jikan_error = None
        self.jikan_paused = False
        self.jikan_pause_until = 0.0
        if os.path.isdir(self.directory):
            for name in os.listdir(self.directory):
                m = re.fullmatch(r"(tv|jikan)-([1-9]\d*)\.json", name)
                if m:
                    provider = "tmdb_tv" if m[1] == "tv" else "jikan"
                    pid = int(m[2])
                    try:
                        data = read_json(os.path.join(self.directory, name), {})
                        if not isinstance(data, dict):
                            raise RuntimeError("Invalid series cache format")
                        self.cache[(provider, pid)] = data
                    except RuntimeError:
                        self.error = "Cannot read cached series %s; use Refresh metadata in the Library" % name[:-5]

    def status(self):
        with self.lock:
            return {
                "pending": len(self.pending),
                "error": self.error,
                "jikan_error": self.jikan_error,
            }

    def _cache_path(self, provider, provider_id):
        prefix = "tv" if provider == "tmdb_tv" else "jikan"
        return os.path.join(self.directory, "%s-%d.json" % (prefix, provider_id))

    def poster_key(self, provider, provider_id):
        if provider == "tmdb_tv" and type(provider_id) is int and provider_id > 0:
            return "tv-%d" % provider_id
        if provider == "jikan" and type(provider_id) is int and provider_id > 0:
            return "jikan-%d" % provider_id
        return None

    def still_key(self, provider, provider_id, season, episode):
        if provider == "tmdb_tv" and type(provider_id) is int and provider_id > 0 \
                and type(season) is int and season >= 0 and type(episode) is int and episode >= 0:
            return "tv-%d-s%d-e%d" % (provider_id, season, episode)
        return None

    def info(self, series):
        with self.lock:
            match = self.state.series(series.key).get("match", {})
            provider, pid = match.get("provider"), match.get("provider_id")
            data = dict(self.cache.get((provider, pid), {})) if provider and pid else {}
            if data:
                # IMDb is the sole rating metric; blank when unavailable.
                data["score"], data["vote_count"] = self.metadata.ratings.get(data.get("imdb_id"))
            return match, data

    def episode_info(self, series, ep):
        match, data = self.info(series)
        season_override = match.get("season_override")
        season, ep_num = map_episode_coords(ep, series, data, season_override=season_override)
        ep_data = {}
        if data and ep_num is not None:
            episodes = data.get("episodes") or {}
            ep_data = dict(episodes.get("%d:%d" % (season, ep_num), {}))
            if not ep_data and ep.season is not None and ep.season != season:
                ep_data = dict(episodes.get("%d:%d" % (ep.season, ep_num), {}))
        score, vote_count = self.metadata.ratings.get(ep_data.get("imdb_id"))
        still_key = self.still_key(match.get("provider"), match.get("provider_id"), season, ep_num)
        still_path = self.metadata.poster(still_key) if still_key else None
        return {
            "season": season,
            "episode": ep_num,
            "title": ep_data.get("title") or ep.episode_title or "",
            "overview": ep_data.get("overview") or "",
            "air_date": ep_data.get("air_date"),
            "imdb_id": ep_data.get("imdb_id"),
            "score": score,
            "vote_count": vote_count,
            "filler": bool(ep_data.get("filler")),
            "recap": bool(ep_data.get("recap")),
            "still_key": still_key if still_path else None,
            "still_path": still_path,
        }

    def _needs_fetch(self, series, match, data):
        provider, pid = match.get("provider"), match.get("provider_id")
        if not provider or not pid:
            return False
        if not data or not SERIES_CACHE_FIELDS.issubset(data):
            return True
        if provider == "tmdb_tv":
            if "wikipedia_url" not in data:
                return True
            if _is_anime(data) and not data.get("mal_checked"):
                return True
            season_override = match.get("season_override")
            cached_seasons = set(data.get("fetched_seasons") or [])
            for ep in series.episodes:
                season, ep_num = map_episode_coords(ep, series, data, season_override=season_override)
                if season not in cached_seasons:
                    return True
                if ep_num is not None:
                    ep_entry = (data.get("episodes") or {}).get("%d:%d" % (season, ep_num))
                    if ep_entry is not None and "imdb_id" not in ep_entry:
                        return True
        elif provider == "jikan":
            season_override = match.get("season_override")
            episodes = data.get("episodes") or {}
            for ep in series.episodes:
                season, ep_num = map_episode_coords(ep, series, data, season_override=season_override)
                if ep_num is None:
                    continue
                ep_entry = episodes.get("%d:%d" % (season, ep_num))
                if not ep_entry or not ep_entry.get("synopsis_fetched"):
                    return True
        return False

    def enqueue(self, series, refresh=False):
        with self.lock:
            match, data = self.info(series)
            if data.get("imdb_id"):
                self.metadata.ratings.enqueue(data["imdb_id"])
            for ep_entry in (data.get("episodes") or {}).values():
                if isinstance(ep_entry, dict) and ep_entry.get("imdb_id"):
                    self.metadata.ratings.enqueue(ep_entry["imdb_id"])
            if series.key in self.pending or match.get("source") == "none":
                return
            now = time.time()
            provider = match.get("provider")
            if provider == "tmdb_tv":
                with self.metadata.lock:
                    if not self.metadata.token or self.metadata.auth_failed:
                        return
                    if self.metadata.paused and now < self.metadata.pause_until:
                        return
            elif provider == "jikan":
                if self.jikan_paused and now < self.jikan_pause_until:
                    return
                self.jikan_paused = False
            else:
                # Unmatched: needs either TMDB or Jikan available.
                with self.metadata.lock:
                    tmdb_ready = bool(self.metadata.token) and not self.metadata.auth_failed \
                        and not (self.metadata.paused and now < self.metadata.pause_until)
                jikan_ready = not (self.jikan_paused and now < self.jikan_pause_until)
                if not tmdb_ready and not jikan_ready:
                    return
            needs_fetch = self._needs_fetch(series, match, data)
            if not refresh:
                status = match.get("status")
                if data and status != "error" and not needs_fetch:
                    return
                retry_after = ERROR_RETRY_SECONDS if status == "error" else MATCH_RETRY_SECONDS
                retry_at = match.get("retry_at", match.get("checked_at", 0) + retry_after)
                if status in ("unmatched", "error") and match.get("matcher_version") == SERIES_MATCH_VERSION \
                        and now < retry_at:
                    return
                refresh = status == "error"
            self.pending.add(series.key)
            self.jobs.put((series, dict(match), refresh))

    def correct(self, series, provider, provider_id, season_override=None):
        if provider is None:
            provider_id = None
        else:
            if provider not in ("tmdb_tv", "jikan"):
                raise ValueError("Provider must be TMDB TV or MyAnimeList (Jikan)")
            if type(provider_id) is not int or provider_id <= 0:
                raise ValueError("Choose a valid series or Leave unmatched")
        if season_override is not None:
            if type(season_override) is not int or not 0 <= season_override <= 50:
                raise ValueError("Season override must be between 0 and 50")
        with self.lock:
            self.jikan_paused = False
            with self.metadata.lock:
                self.metadata.paused = False
            cached = (provider, provider_id) in self.cache if provider else False
            match = {
                "provider": provider,
                "provider_id": provider_id,
                "source": "manual" if provider else "none",
                "status": "matched" if cached else "pending" if provider else "unmatched",
            }
            if season_override is not None:
                match["season_override"] = season_override
            self.state.update_series(series.key, match=match)
        self.enqueue(series, refresh=bool(provider))

    def search_tmdb_tv(self, title, year=None, page=1):
        if not isinstance(title, str) or not title.strip() or len(title) > 300:
            raise ValueError("Enter a series title (up to 300 characters)")
        params = {"query": title.strip(), "language": "en-US"}
        if page > 1:
            params["page"] = page
        if year not in (None, ""):
            if not str(year).isdigit() or not 1800 <= int(year) <= 2200:
                raise ValueError("Year must be between 1800 and 2200")
            params["first_air_date_year"] = int(year)
        data = self.metadata.request("search/tv", params)
        results = [
            {
                "provider": "tmdb_tv",
                "id": item["id"],
                "title": item.get("name") or "",
                "original_title": item.get("original_name") or "",
                "year": _year_of(item.get("first_air_date")),
                "type": "TV",
                "episodes": None,
                "overview": item.get("overview") or "",
            }
            for item in (data.get("results") or [])
            if isinstance(item, dict) and type(item.get("id")) is int and item["id"] > 0
            and isinstance(item.get("name"), str)
            and isinstance(item.get("original_name") or "", str)
            and isinstance(item.get("overview") or "", str)
        ]
        return {"results": results, "more": data.get("total_pages", 1) > page}

    def search(self, provider, title, year=None, page=1):
        if provider == "tmdb_tv":
            return self.search_tmdb_tv(title, year, page)
        if provider == "jikan":
            return self.jikan.search(title, year, page)
        raise ValueError("Unknown series provider %r" % provider)

    def _search_all_tmdb_tv(self, title, year):
        results = {}
        for page in range(1, min(MAX_SEARCH_PAGES, 5) + 1):
            data = self.search_tmdb_tv(title, year, page)
            results.update((item["id"], item) for item in data["results"])
            if not data["more"]:
                return list(results.values()), True
        return list(results.values()), False

    def _find_tmdb_tv_match(self, series):
        queries = [series.title] + list(getattr(series, "alt_titles", []))
        for query in queries:
            candidates, complete = self._search_all_tmdb_tv(query, series.year)
            if not complete and not candidates:
                continue
            target = normalized(query)
            exact = [c for c in candidates if target in (normalized(c["title"]), normalized(c["original_title"]))]
            if series.year:
                same_year = [c for c in exact if c["year"] == series.year]
                if len(same_year) == 1:
                    return same_year[0]["id"]
                adj = [c for c in exact if c["year"] and abs(c["year"] - series.year) <= 1]
                if len(adj) == 1:
                    return adj[0]["id"]
            elif len(exact) == 1:
                return exact[0]["id"]
            # Check alternative titles for up to 5 candidates when no direct title matched.
            if not exact and len(candidates) <= 5:
                alias_matches = []
                for cand in candidates:
                    if series.year and cand["year"] and abs(cand["year"] - series.year) > 1:
                        continue
                    aliases = self.metadata.request("tv/%d/alternative_titles" % cand["id"])
                    if any(isinstance(a, dict) and isinstance(a.get("title"), str)
                           and normalized(a["title"]) == target for a in (aliases.get("results") or [])):
                        alias_matches.append(cand)
                if len(alias_matches) == 1:
                    return alias_matches[0]["id"]
        return None

    def _find_jikan_match(self, series):
        base_queries = [series.title] + list(getattr(series, "alt_titles", []))
        queries = []
        hint = getattr(series, "season_hint", None)
        if hint and hint >= 2:
            for q in base_queries:
                queries.append("%s Season %d" % (q, hint))
                queries.append("%s %s Season" % (q, _ordinal(hint)))
        queries.extend(base_queries)
        seen_q = set()
        for query in queries:
            nq = normalized(query)
            if not nq or nq in seen_q:
                continue
            seen_q.add(nq)
            results = self.jikan.search(query, series.year)["results"]
            candidates = [r for r in results if r.get("type") not in EXCLUDED_ANIME_TYPES]
            exact = [
                r for r in candidates
                if any(normalized(name) == nq for name in r.get("synonyms") or [r["title"], r["original_title"]])
            ]
            if series.year:
                year_exact = [r for r in exact if r["year"] == series.year]
                if len(year_exact) == 1:
                    return year_exact[0]["id"]
                if year_exact:
                    exact = year_exact
            preferred = [r for r in exact if r.get("type") in PREFERRED_ANIME_TYPES]
            if len(preferred) == 1:
                return preferred[0]["id"]
            if len(exact) == 1:
                return exact[0]["id"]
        return None

    def find_match(self, series):
        with self.metadata.lock:
            tmdb_configured = bool(self.metadata.token) and not self.metadata.auth_failed
        if tmdb_configured:
            tmdb_id = self._find_tmdb_tv_match(series)
            if tmdb_id:
                return "tmdb_tv", tmdb_id, None
        # Automatic keyless Jikan (MyAnimeList) fallback for anime not on TMDB (or without a TMDB token).
        try:
            mal_id = self._find_jikan_match(series)
            if mal_id:
                return "jikan", mal_id, None
        except JikanUnavailable:
            if not tmdb_configured:
                raise
        return None, None, "No unique TV or anime match was found. Use Correct match."

    @staticmethod
    def tv_certification(content_ratings):
        """US TV parental rating from TMDB content_ratings, or None."""
        for entry in (content_ratings.get("results") or []):
            if isinstance(entry, dict) and entry.get("iso_3166_1") == "US":
                rating = str(entry.get("rating") or "").strip().upper()
                if rating in TV_CERTIFICATIONS:
                    return rating
        return None

    def _download_tmdb_image(self, image_path, dest_key):
        if not re.fullmatch(r"/[A-Za-z0-9_-]+\.jpg", image_path):
            raise RuntimeError("TMDB returned an unsupported artwork path")
        try:
            with urllib.request.urlopen("https://image.tmdb.org/t/p/w500" + image_path, timeout=15) as response:
                image = response.read(8 * 1024 * 1024 + 1)
            if len(image) > 8 * 1024 * 1024 or not image.startswith(b"\xff\xd8\xff"):
                raise RuntimeError("TMDB returned an invalid artwork image")
            dest = os.path.join(self.directory, dest_key + ".jpg")
            os.makedirs(self.directory, exist_ok=True)
            with open(dest + ".tmp", "wb") as f:
                f.write(image)
            os.replace(dest + ".tmp", dest)
        except OSError as e:
            raise RuntimeError("Cannot download artwork; try Refresh metadata when online") from e

    def _save_cache(self, provider, provider_id, result):
        with self.lock:
            atomic_json(self._cache_path(provider, provider_id), result)
            self.cache[(provider, provider_id)] = result

    def _enrich_tmdb_anime_with_mal(self, result, series=None):
        """Best-effort keyless Jikan/MAL lookup to attach MAL score, link, studios & rank to a TMDB anime."""
        queries = []
        extra_titles = list(getattr(series, "alt_titles", [])) if series else []
        for q in [result.get("title"), result.get("original_title")] + extra_titles:
            if isinstance(q, str) and q.strip() and q.strip() not in queries:
                queries.append(q.strip())
        year = result.get("year")
        matched = None
        for q in queries:
            target = normalized(q)
            candidates = [r for r in self.jikan.search(q, year)["results"] if r.get("type") not in EXCLUDED_ANIME_TYPES]
            exact = [
                r for r in candidates
                if any(normalized(name) == target for name in r.get("synonyms") or [r["title"], r["original_title"]])
            ]
            preferred = [r for r in exact if r.get("type") in PREFERRED_ANIME_TYPES]
            pool = preferred or exact
            if year:
                by_year = [r for r in pool if r["year"] == year]
                if len(by_year) == 1:
                    matched = by_year[0]
                    break
            if len(pool) == 1:
                matched = pool[0]
                break
            # MyAnimeList prefix search matches English queries server-side while returning Romaji names.
            if not pool and candidates and all(r.get("from_prefix") for r in candidates) and year:
                prefix_tv = [r for r in candidates if r.get("type") in PREFERRED_ANIME_TYPES and r.get("year") == year]
                if len(prefix_tv) == 1:
                    matched = prefix_tv[0]
                    break
        if not matched:
            return dict(result, mal_checked=True)
        mal_id = matched["id"]
        try:
            mal_data = self.jikan.fetch_anime(mal_id)
            updated = dict(
                result,
                mal_id=mal_data["mal_id"],
                mal_url=mal_data["mal_url"],
                mal_score=mal_data["mal_score"],
                mal_scored_by=mal_data["mal_scored_by"],
                mal_rank=mal_data["mal_rank"],
                mal_checked=True,
            )
            if mal_data.get("studios"):
                updated["studios"] = mal_data["studios"]
            return updated
        except (JikanUnavailable, JikanNotFound, RuntimeError):
            # When api.jikan.moe is unreachable, still keep the live MAL ID, URL and score from prefix search.
            return dict(
                result,
                mal_id=mal_id,
                mal_url=matched.get("mal_url") or ("https://myanimelist.net/anime/%d" % mal_id),
                mal_score=matched.get("mal_score"),
                mal_checked=True,
            )

    def fetch_tmdb_tv(self, tmdb_id, series, refresh=True, season_override=None):
        with self.lock:
            lock = self.fetch_locks.setdefault(("tmdb_tv", tmdb_id), threading.Lock())
        with lock:
            data = self.metadata.request(
                "tv/%d" % tmdb_id,
                {"append_to_response": "aggregate_credits,external_ids,content_ratings", "language": "en-US"},
            )
            if data.get("id") != tmdb_id or not isinstance(data.get("name"), str):
                raise RuntimeError("TMDB returned invalid series details; try Refresh metadata")
            external_ids = data.get("external_ids") or {}
            if not isinstance(external_ids, dict):
                raise RuntimeError("TMDB returned invalid external IDs; try Refresh metadata")
            imdb_id = external_ids.get("imdb_id")
            if not isinstance(imdb_id, str) or not re.fullmatch(r"tt\d+", imdb_id):
                imdb_id = None
            wikidata_id = external_ids.get("wikidata_id")
            if not isinstance(wikidata_id, str) or not re.fullmatch(r"Q[1-9]\d*", wikidata_id):
                wikidata_id = None
            languages = {}
            for lang in data.get("spoken_languages") or []:
                if isinstance(lang, dict) and isinstance(lang.get("iso_639_1"), str) \
                        and re.fullmatch(r"[a-z]{2}", lang["iso_639_1"]):
                    code = lang["iso_639_1"]
                    name = lang.get("english_name") or lang.get("name")
                    languages[code] = {"code": code, "name": name if isinstance(name, str) and name else code.upper()}
            orig_lang = data.get("original_language")
            if not languages and isinstance(orig_lang, str) and re.fullmatch(r"[a-z]{2}", orig_lang):
                languages[orig_lang] = {"code": orig_lang, "name": orig_lang.upper()}
            credits = data.get("aggregate_credits") or {}
            cast_raw = [p for p in (credits.get("cast") or [])[:8] if isinstance(p, dict) and isinstance(p.get("name"), str)]
            characters = {}
            for p in cast_raw:
                roles = p.get("roles") or []
                role = roles[0].get("character") if roles and isinstance(roles[0], dict) else p.get("character")
                if isinstance(role, str) and role.strip():
                    characters[p["name"]] = role.strip()
            creators = [p["name"] for p in (data.get("created_by") or []) if isinstance(p, dict) and isinstance(p.get("name"), str)]
            studios = [
                c["name"] for c in (data.get("production_companies") or data.get("networks") or [])
                if isinstance(c, dict) and isinstance(c.get("name"), str) and c["name"].strip()
            ][:4]
            seasons_summary = [
                {
                    "season_number": s["season_number"],
                    "name": s.get("name") or ("Specials" if s["season_number"] == 0 else "Season %d" % s["season_number"]),
                    "episode_count": s.get("episode_count") if type(s.get("episode_count")) is int else 0,
                    "air_date": s.get("air_date"),
                }
                for s in (data.get("seasons") or [])
                if isinstance(s, dict) and type(s.get("season_number")) is int and s["season_number"] >= 0
            ]
            status_text = data.get("status") or ""
            year = _year_of(data.get("first_air_date"))
            end_year = _year_of(data.get("last_air_date")) if status_text in ("Ended", "Canceled") else None
            with self.lock:
                previous = dict(self.cache.get(("tmdb_tv", tmdb_id), {}))
            result = {
                "provider": "tmdb_tv",
                "tmdb_id": tmdb_id,
                "imdb_id": imdb_id,
                "wikidata_id": wikidata_id,
                "title": data["name"],
                "original_title": data.get("original_name") or "",
                "year": year,
                "end_year": end_year if end_year and end_year != year else None,
                "status": status_text,
                "overview": data.get("overview") or "",
                "languages": list(languages.values()),
                "certification": self.tv_certification(data.get("content_ratings") or {}),
                "genres": [g["name"] for g in (data.get("genres") or []) if isinstance(g, dict) and isinstance(g.get("name"), str)],
                "directors": creators,
                "studios": studios,
                "cast": [p["name"] for p in cast_raw],
                "characters": characters,
                "seasons_summary": seasons_summary,
                "episodes": dict(previous.get("episodes") or {}),
                "fetched_seasons": list(previous.get("fetched_seasons") or []),
            }
            for mal_field in ("mal_id", "mal_url", "mal_score", "mal_scored_by", "mal_rank", "mal_checked"):
                if mal_field in previous:
                    result[mal_field] = previous[mal_field]
            if not wikidata_id:
                result["wikipedia_url"] = None
            elif previous.get("wikidata_id") == wikidata_id and "wikipedia_url" in previous:
                result["wikipedia_url"] = previous["wikipedia_url"]
            self._save_cache("tmdb_tv", tmdb_id, result)
            self.metadata.ratings.enqueue(imdb_id)

            # Series poster.
            poster = data.get("poster_path")
            if poster:
                self._download_tmdb_image(poster, "tv-%d" % tmdb_id)
            else:
                old_poster = self.metadata.poster("tv-%d" % tmdb_id)
                if old_poster:
                    os.unlink(old_poster)

            # Wikipedia link.
            if wikidata_id and (refresh or "wikipedia_url" not in result):
                result = dict(result, wikipedia_url=self.metadata.wikipedia(wikidata_id))
                self._save_cache("tmdb_tv", tmdb_id, result)

            # Season + episode-by-episode metadata.
            local_coords = []
            needed_seasons = set()
            for ep in series.episodes:
                s_num, e_num = map_episode_coords(ep, series, result, season_override=season_override)
                needed_seasons.add(s_num)
                if e_num is not None:
                    local_coords.append((s_num, e_num))
            fetched_seasons = set(result.get("fetched_seasons") or [])
            episodes = dict(result.get("episodes") or {})
            for s_num in sorted(needed_seasons):
                if not refresh and s_num in fetched_seasons:
                    continue
                try:
                    season_data = self.metadata.request("tv/%d/season/%d" % (tmdb_id, s_num), {"language": "en-US"})
                except RuntimeError:
                    continue
                for ep_item in season_data.get("episodes") or []:
                    if not isinstance(ep_item, dict) or type(ep_item.get("episode_number")) is not int:
                        continue
                    e_num = ep_item["episode_number"]
                    key = "%d:%d" % (s_num, e_num)
                    prev_ep = episodes.get(key) if isinstance(episodes.get(key), dict) else {}
                    ep_record = {
                        "season": s_num,
                        "episode": e_num,
                        "title": ep_item.get("name") or "",
                        "overview": ep_item.get("overview") or "",
                        "air_date": ep_item.get("air_date") or None,
                        "still_path": ep_item.get("still_path") or None,
                    }
                    if "imdb_id" in prev_ep:
                        ep_record["imdb_id"] = prev_ep["imdb_id"]
                    if "filler" in prev_ep:
                        ep_record["filler"] = prev_ep["filler"]
                    if "recap" in prev_ep:
                        ep_record["recap"] = prev_ep["recap"]
                    episodes[key] = ep_record
                fetched_seasons.add(s_num)
                result = dict(result, episodes=episodes, fetched_seasons=sorted(fetched_seasons))
                self._save_cache("tmdb_tv", tmdb_id, result)

            # Episode stills and per-episode IMDb IDs for local episodes.
            changed = False
            for s_num, e_num in local_coords:
                key = "%d:%d" % (s_num, e_num)
                ep_record = episodes.get(key)
                if not isinstance(ep_record, dict):
                    continue
                still = ep_record.get("still_path")
                still_key = self.still_key("tmdb_tv", tmdb_id, s_num, e_num)
                if still and still_key and (refresh or not self.metadata.poster(still_key)):
                    try:
                        self._download_tmdb_image(still, still_key)
                    except RuntimeError:
                        pass  # keep episode text when an individual still fails
                if refresh or "imdb_id" not in ep_record:
                    try:
                        ep_ext = self.metadata.request("tv/%d/season/%d/episode/%d/external_ids" % (tmdb_id, s_num, e_num))
                        ep_imdb = ep_ext.get("imdb_id")
                        if not isinstance(ep_imdb, str) or not re.fullmatch(r"tt\d+", ep_imdb):
                            ep_imdb = None
                        episodes[key] = dict(ep_record, imdb_id=ep_imdb)
                        self.metadata.ratings.enqueue(ep_imdb)
                        changed = True
                    except ProviderUnavailable:
                        raise
                    except RuntimeError:
                        episodes[key] = dict(ep_record, imdb_id=None)
                        changed = True
            if changed:
                result = dict(result, episodes=episodes)
                self._save_cache("tmdb_tv", tmdb_id, result)

            # Optional best-effort keyless MAL enrichment for anime matched via TMDB TV.
            if _is_anime(result) and (refresh or not result.get("mal_checked")):
                try:
                    result = self._enrich_tmdb_anime_with_mal(result, series=series)
                    self._save_cache("tmdb_tv", tmdb_id, result)
                    with self.lock:
                        self.jikan_error = None
                except (JikanUnavailable, JikanNotFound, RuntimeError) as e:
                    with self.lock:
                        self.jikan_error = str(e)
            return result

    def fetch_jikan(self, mal_id, series, refresh=True, season_override=None):
        with self.lock:
            lock = self.fetch_locks.setdefault(("jikan", mal_id), threading.Lock())
        with lock:
            base = self.jikan.fetch_anime(mal_id)
            with self.lock:
                previous = dict(self.cache.get(("jikan", mal_id), {}))
            episodes = dict(previous.get("episodes") or {})
            season_mal_map = dict(previous.get("season_mal_map") or {})
            result = dict(base, episodes=episodes, season_mal_map=season_mal_map)
            poster_url = result.pop("poster_url", None)
            self._save_cache("jikan", mal_id, result)

            if poster_url and (refresh or not self.metadata.poster("jikan-%d" % mal_id)):
                self.jikan.download_poster(poster_url, os.path.join(self.directory, "jikan-%d.jpg" % mal_id))

            # Map local seasons to MAL IDs (Season 1/base -> mal_id; Season 2+ -> Sequel relation chain).
            local_by_season = {}
            for ep in series.episodes:
                s_num, e_num = map_episode_coords(ep, series, result, season_override=season_override)
                if e_num is not None:
                    local_by_season.setdefault(s_num, []).append(e_num)
            regular_seasons = sorted(s for s in local_by_season if s >= 1)
            base_season = regular_seasons[0] if regular_seasons else 1
            season_mal_map[str(base_season)] = mal_id
            next_mal = base.get("sequel_mal_id")
            for s_num in regular_seasons[1:]:
                if str(s_num) in season_mal_map and not refresh:
                    continue
                if not next_mal:
                    break
                season_mal_map[str(s_num)] = next_mal
                try:
                    seq_info = self.jikan.fetch_anime(next_mal)
                    next_mal = seq_info.get("sequel_mal_id")
                except (JikanUnavailable, JikanNotFound, RuntimeError):
                    next_mal = None

            # Fetch paginated episode lists for each mapped season.
            for s_num, ep_nums in sorted(local_by_season.items()):
                s_mal = season_mal_map.get(str(s_num))
                if not s_mal:
                    continue
                max_ep = max(ep_nums)
                max_pages = max(1, (max_ep + 99) // 100)
                for page in range(1, max_pages + 1):
                    try:
                        ep_list, has_next = self.jikan.fetch_episodes_page(s_mal, page)
                    except JikanNotFound:
                        break
                    for item in ep_list:
                        key = "%d:%d" % (s_num, item["episode"])
                        prev_ep = episodes.get(key) if isinstance(episodes.get(key), dict) else {}
                        episodes[key] = {
                            "season": s_num,
                            "episode": item["episode"],
                            "title": item["title"],
                            "overview": prev_ep.get("overview") or "",
                            "air_date": item["air_date"],
                            "filler": item["filler"],
                            "recap": item["recap"],
                            "synopsis_fetched": bool(prev_ep.get("synopsis_fetched")) and not refresh,
                        }
                    if not has_next:
                        break
                result = dict(result, episodes=episodes, season_mal_map=season_mal_map)
                self._save_cache("jikan", mal_id, result)

            # Progressively fetch episode-by-episode synopses for local episodes.
            for s_num, ep_nums in sorted(local_by_season.items()):
                s_mal = season_mal_map.get(str(s_num))
                if not s_mal:
                    continue
                for e_num in sorted(set(ep_nums)):
                    key = "%d:%d" % (s_num, e_num)
                    prev_ep = episodes.get(key) if isinstance(episodes.get(key), dict) else {}
                    if not refresh and prev_ep.get("synopsis_fetched"):
                        continue
                    try:
                        detail = self.jikan.fetch_episode_detail(s_mal, e_num)
                        episodes[key] = {
                            "season": s_num,
                            "episode": e_num,
                            "title": detail.get("title") or prev_ep.get("title") or "",
                            "overview": detail.get("overview") or prev_ep.get("overview") or "",
                            "air_date": detail.get("air_date") or prev_ep.get("air_date"),
                            "filler": bool(detail.get("filler") or prev_ep.get("filler")),
                            "recap": bool(detail.get("recap") or prev_ep.get("recap")),
                            "synopsis_fetched": True,
                        }
                    except JikanNotFound:
                        episodes[key] = dict(prev_ep, season=s_num, episode=e_num, synopsis_fetched=True)
                    result = dict(result, episodes=episodes, season_mal_map=season_mal_map)
                    self._save_cache("jikan", mal_id, result)
            return result

    def enrich(self, series, expected, refresh):
        try:
            provider = expected.get("provider")
            provider_id = expected.get("provider_id")
            season_override = expected.get("season_override")
            reason = None
            if not provider or not provider_id:
                provider, provider_id, reason = self.find_match(series)
            match = dict(
                expected,
                provider=provider,
                provider_id=provider_id,
                source=expected.get("source", "auto"),
                status="matched" if (provider and provider_id) else "unmatched",
                matcher_version=SERIES_MATCH_VERSION,
                checked_at=time.time(),
            )
            match.pop("error", None)
            match.pop("reason", None)
            match.pop("retry_at", None)
            if reason:
                match["reason"] = reason
            with self.lock:
                if self.state.series(series.key).get("match", {}) != expected:
                    return
                self.state.update_series(series.key, match=match)
                expected = match
            if provider == "tmdb_tv" and provider_id:
                if refresh or self._needs_fetch(series, match, self.cache.get((provider, provider_id), {})):
                    self.fetch_tmdb_tv(provider_id, series, refresh=refresh, season_override=season_override)
            elif provider == "jikan" and provider_id:
                if refresh or self._needs_fetch(series, match, self.cache.get((provider, provider_id), {})):
                    self.fetch_jikan(provider_id, series, refresh=refresh, season_override=season_override)
        except ProviderUnavailable as e:
            self._record_failure(series, expected, str(e), max(self.metadata.retry_at, time.time() + 60))
            raise
        except JikanUnavailable as e:
            self._record_failure(series, expected, str(e), max(self.jikan.retry_at, time.time() + 60))
            raise
        except (RuntimeError, OSError, ValueError, KeyError, TypeError) as e:
            message = str(e) if isinstance(e, RuntimeError) else "Cannot update series metadata; check the cache and try Refresh metadata"
            self._record_failure(series, expected, message, time.time() + ERROR_RETRY_SECONDS)
            raise RuntimeError(message) from e

    def _record_failure(self, series, expected, message, retry_at):
        with self.lock:
            if self.state.series(series.key).get("match", {}) == expected:
                self.state.update_series(
                    series.key,
                    match=dict(
                        expected,
                        status="error",
                        error=message,
                        matcher_version=SERIES_MATCH_VERSION,
                        checked_at=time.time(),
                        retry_at=retry_at,
                    ),
                )

    def run(self):
        while True:
            series, expected, refresh = self.jobs.get()
            try:
                provider = expected.get("provider")
                now = time.time()
                if provider == "tmdb_tv":
                    with self.metadata.lock:
                        if self.metadata.paused and now < self.metadata.pause_until:
                            if refresh:
                                self._record_failure(
                                    series, expected,
                                    self.metadata.error or "Series information is paused and will retry automatically",
                                    max(self.metadata.pause_until, self.metadata.retry_at, now + 60),
                                )
                            continue
                elif provider == "jikan":
                    with self.lock:
                        if self.jikan_paused and now < self.jikan_pause_until:
                            if refresh:
                                self._record_failure(
                                    series, expected,
                                    self.jikan_error or "MyAnimeList (Jikan) is paused and will retry automatically",
                                    max(self.jikan_pause_until, self.jikan.retry_at, now + 60),
                                )
                            continue
                self.enrich(series, expected, refresh)
                with self.lock:
                    self.error = None
                    if provider == "jikan":
                        self.jikan_error = None
            except JikanUnavailable as e:
                with self.lock:
                    self.jikan_error = str(e)
                    self.jikan_paused = True
                    self.jikan_pause_until = max(self.jikan.retry_at, time.time() + 60)
            except ProviderUnavailable as e:
                with self.metadata.lock:
                    self.metadata.error = str(e)
                    self.metadata.paused = True
                    self.metadata.pause_until = max(self.metadata.retry_at, time.time() + 60)
            except Exception as e:
                message = str(e) if isinstance(e, RuntimeError) else "Cannot update series metadata; check the cache and try Refresh metadata"
                with self.lock:
                    self.error = message
            finally:
                with self.lock:
                    self.pending.discard(series.key)
                    current = self.state.series(series.key).get("match", {})
                    if current != expected and current.get("status") == "pending":
                        self.enqueue(series, refresh=True)
                self.jobs.task_done()
