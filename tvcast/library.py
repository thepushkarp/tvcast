"""The video library: finding videos in folders, and checking their codecs and subtitle tracks."""
import errno
import hashlib
import json
import os
import re
import shutil
import subprocess
import unicodedata

from .subtitles import find_subtitles

# Video files the library picks up, with the MIME type announced to the TV. MP4 and Matroska
# (HEVC video, AAC audio) are verified on a 2021 Samsung Tizen TV, where Matroska goes out as
# video/x-mkv instead (see video_type in app.py), the type minidlna uses for Samsung TVs.
VIDEO_TYPES = {
    ".mp4": "video/mp4", ".m4v": "video/mp4", ".mov": "video/quicktime", ".mkv": "video/x-matroska",
    ".avi": "video/x-msvideo", ".webm": "video/webm", ".ts": "video/mp2t", ".m2ts": "video/mp2t",
    ".mpg": "video/mpeg", ".mpeg": "video/mpeg", ".wmv": "video/x-ms-wmv",
}
# Codecs a typical Samsung Tizen TV from 2018 on decodes, per Samsung's spec sheets. Samsung
# dropped DTS and TrueHD audio from its TVs in 2018, so files with those as the main track would
# play silent. Other TVs differ; the panel flags videos outside this table but offers "Try anyway".
TV_VIDEO_CODECS = {"h264", "hevc", "mpeg4", "mpeg2video", "vp8", "vp9", "vc1", "wmv3"}
TV_AUDIO_CODECS = {"aac", "ac3", "eac3", "mp3", "mp2", "flac", "opus", "vorbis", "wmav2", "pcm_s16le", "pcm_s24le"}
COVER_ART_CODECS = {"mjpeg", "png"}  # attached pictures that ffprobe lists as video streams
# Copies of videos with subtitles burned in (burn.py). They are about as big as their source, so
# they live with the user's movies rather than in a cache macOS may purge; the library scan skips
# the folder, since the default library root ~/Movies contains it.
BURNED_DIR = os.path.expanduser("~/Movies/TV Cast subtitles")
SKIP_DIR_SUFFIXES = (".app", ".bundle", ".fcpbundle", ".photoslibrary", ".imovielibrary", ".tvlibrary", ".musiclibrary")
# Release subfolders that hold bonus material, tracker notes or subtitles rather than the movie.
EXTRAS_DIRS = {
    "featurettes", "extras", "bonus", "bonus features", "special features", "behind the scenes",
    "deleted scenes", "trailers", "interviews", "other", "subs", "subtitles",
}
SAMPLE = re.compile(r"(^|[\W_])samples?([\W_]|$)", re.I)  # release "sample" clips and folders
FFPROBE = shutil.which("ffprobe", path=os.environ.get("PATH", "") + ":/opt/homebrew/bin:/usr/local/bin")
TRASH = "/usr/bin/trash" if os.path.isfile("/usr/bin/trash") else None
OSASCRIPT = "/usr/bin/osascript" if os.path.isfile("/usr/bin/osascript") else None
JXA_TRASH = (
    'ObjC.import("Foundation");'
    'function run(argv){'
    'var fm=$.NSFileManager.defaultManager;'
    'for(var i=0;i<argv.length;i++){'
    'var err=Ref();'
    'if(!fm.trashItemAtURLResultingItemURLError($.NSURL.fileURLWithPath(argv[i]),null,err)){'
    'throw new Error(ObjC.unwrap(err[0].localizedDescription));'
    '}}}'
)
BARE_SEASON_DIR = re.compile(r"^(?:(?:season|s)[\s._-]*0*(\d{1,2})|(specials?|ovas?))$", re.I)
TITLED_SEASON_DIR = re.compile(
    r"^(?P<title>.+?)[\s\-_:]+(?:season[\s._-]*|s)(?P<season>\d{1,2})(?=$|[\s(\[.\-_])", re.I
)
EP_SXXEXX = re.compile(
    r"(?:^|[\s._\-\[\(])S(?P<season>\d{1,2})[\s._-]*E(?P<ep>\d{1,4})"
    r"(?:(?:[\s._-]*E|[\s._-]*-)(?P<ep_end>\d{1,4}))?(?=$|[\s._\-\[\(v])",
    re.I,
)
EP_NXNN = re.compile(
    r"(?:^|[\s._\-])(?P<season>\d{1,2})x(?P<ep>\d{2,3})(?:-(?P<ep_end>\d{2,3}))?(?=$|[\s._\-\[\(])",
    re.I,
)
EP_SEASON_DASH = re.compile(
    r"(?:^|[\s._\-])(?:season[\s._-]*|s)(?P<season>\d{1,2})[\s._]*[-–—][\s._]*(?P<ep>\d{1,4})(?:v\d+)?(?=$|[\s._\-\[\(])",
    re.I,
)
EP_WORD = re.compile(
    r"(?:^|[\s._\-])(?:episode|ep\.?)[\s._-]*(?P<ep>\d{1,4})(?:v\d+)?(?=$|[\s._\-\[\(])",
    re.I,
)
EP_SPECIAL = re.compile(
    r"(?:^|[\s._\-])(?:ova|oad|special|sp)[\s._-]*(?P<ep>\d{1,3})(?:v\d+)?(?=$|[\s._\-\[\(])",
    re.I,
)
EP_DASH = re.compile(
    r"^(?P<show>.+?)\s+[-–—]\s+(?P<ep>\d{1,4})(?:v\d+)?(?P<rest>(?:$|\s+[-–—]\s+.+|\s*[\(\[].*|\s+(?:480|720|1080|2160)[pi]\b.*))",
    re.I,
)
EP_BARE = re.compile(r"^(?P<ep>\d{1,4})(?:v\d+)?(?:[\s._]*[-–—.][\s._]*(?P<title>.+))?$")
RELEASE_TAIL = re.compile(
    r"(?:^|[\s._\-\(\[])(?:(?:480|576|720|1080|2160)[pi]|4k|uhd|web[\s._-]?dl|webrip|bdrip|bluray|blu[\s._-]?ray|"
    r"brrip|hdtv|dvdrip|remux|x264|x265|h\.?264|h\.?265|hevc|av1|10[\s._-]?bits?|8[\s._-]?bits?|dual[\s._-]?audio|"
    r"multi|aac|ac3|eac3|ddp?|dd\+|flac|opus|dts|truehd)\b.*$",
    re.I,
)
LEADING_TAG = re.compile(r"^(?:\[[^\]]*\]\s*)+")
YEAR_PAREN = re.compile(r"\(((?:19|20)\d\d)\)")
YEAR_BARE = re.compile(r"(?<=\s)((?:19|20)\d\d)\b")
RESOLUTIONS = {480, 576, 720, 1080, 2160}


def _norm_key(value):
    return "".join(c for c in unicodedata.normalize("NFKD", value).casefold() if c.isalnum())


def _undot(name):
    if name.count(".") + name.count("_") > name.count(" "):
        return re.sub(r"[._]", " ", name)
    return name


def _clean_title(text):
    text = _undot(text)
    year = YEAR_PAREN.search(text) or YEAR_BARE.search(text)
    year_val = int(year[1]) if year else None
    if year:
        text = text[:year.start()]
    text = re.sub(r"\[[^\]]*\]", "", text)
    text = RELEASE_TAIL.sub("", text)
    text = re.sub(r"\s+", " ", text).strip(" -–—:([")
    return text, year_val


def _clean_ep_title(text):
    if not text:
        return None
    text = re.sub(r"\[[^\]]*\]", "", text)
    text = _undot(text)
    text = RELEASE_TAIL.sub("", text)
    text = re.sub(r"\((?:480|576|720|1080|2160)[pi][^)]*\)", "", text, flags=re.I)
    text = re.sub(r"\s+", " ", text).strip(" -–—:([")
    return text or None


def _valid_dash_ep(num, raw):
    if num <= 0 or num in RESOLUTIONS:
        return False
    if len(raw) == 4 and 1900 <= num <= 2099:
        return False
    return True


def parse_season_folder(dirname):
    """Parse a bare season folder ('Season 01', 'Specials') or a titled season-release folder
    ('Example Show S01 1080p ...'). Returns None when dirname has no season marker."""
    cleaned = _undot(re.sub(r"\[[^\]]*\]", "", dirname)).strip()
    m = BARE_SEASON_DIR.fullmatch(cleaned)
    if m:
        season = 0 if m[2] else int(m[1])
        if season <= 50:
            return {"show_title": None, "year": None, "season": season, "bare": True}
    m = TITLED_SEASON_DIR.match(cleaned)
    if m:
        season = int(m.group("season"))
        if season <= 50:
            title, year = _clean_title(m.group("title"))
            if title:
                return {"show_title": title, "year": year, "season": season, "bare": False}
    return None


def parse_episode(stem, folder_season=None, allow_bare=False):
    """Extract episode coordinates from a video filename stem, or None if it does not look like
    an episode. Returns dict with season, episode, episode_end, show_hint, episode_title, explicit."""
    has_group_tag = bool(LEADING_TAG.match(stem))
    work = _undot(LEADING_TAG.sub("", stem))

    m = EP_SXXEXX.search(work)
    if m and int(m.group("season")) <= 50:
        season = int(m.group("season"))
        ep = int(m.group("ep"))
        ep_end = int(m.group("ep_end")) if m.group("ep_end") else None
        if ep_end is not None and ep_end < ep:
            ep_end = None
        show_hint, _ = _clean_title(work[:m.start()])
        return {
            "season": season, "episode": ep, "episode_end": ep_end,
            "show_hint": show_hint or None,
            "episode_title": _clean_ep_title(work[m.end():]),
            "explicit": True,
        }

    m = EP_NXNN.search(work)
    if m and int(m.group("season")) <= 50 and int(m.group("ep")) <= 500:
        season = int(m.group("season"))
        ep = int(m.group("ep"))
        ep_end = int(m.group("ep_end")) if m.group("ep_end") else None
        if ep_end is not None and ep_end < ep:
            ep_end = None
        show_hint, _ = _clean_title(work[:m.start()])
        return {
            "season": season, "episode": ep, "episode_end": ep_end,
            "show_hint": show_hint or None,
            "episode_title": _clean_ep_title(work[m.end():]),
            "explicit": True,
        }

    m = EP_SEASON_DASH.search(work)
    if m and int(m.group("season")) <= 50 and _valid_dash_ep(int(m.group("ep")), m.group("ep")):
        show_hint, _ = _clean_title(work[:m.start()])
        return {
            "season": int(m.group("season")), "episode": int(m.group("ep")), "episode_end": None,
            "show_hint": show_hint or None,
            "episode_title": _clean_ep_title(work[m.end():]),
            "explicit": True,
        }

    m = EP_WORD.search(work)
    if m and _valid_dash_ep(int(m.group("ep")), m.group("ep")):
        show_hint, _ = _clean_title(work[:m.start()])
        return {
            "season": folder_season, "episode": int(m.group("ep")), "episode_end": None,
            "show_hint": show_hint or None,
            "episode_title": _clean_ep_title(work[m.end():]),
            "explicit": True,
        }

    m = EP_SPECIAL.search(work)
    if m:
        show_hint, _ = _clean_title(work[:m.start()])
        return {
            "season": 0, "episode": int(m.group("ep")), "episode_end": None,
            "show_hint": show_hint or None,
            "episode_title": _clean_ep_title(work[m.end():]),
            "explicit": True,
        }

    # Anime fansub / dash-separated numbering: "[GROUP] Example Show - 01 (1080p) [CRC]".
    no_brackets = re.sub(r"\[[^\]]*\]", "", work).strip()
    m = EP_DASH.match(no_brackets)
    if m and _valid_dash_ep(int(m.group("ep")), m.group("ep")):
        rest = m.group("rest") or ""
        # Avoid treating "Movie - 2 (2001)" as an episode unless a group tag or season folder says so.
        if not (YEAR_PAREN.search(rest) and not has_group_tag and folder_season is None):
            show_hint, _ = _clean_title(m.group("show"))
            ep_title = None
            title_match = re.match(r"^\s+[-–—]\s+(.+)$", rest)
            if title_match:
                ep_title = _clean_ep_title(title_match.group(1))
            return {
                "season": folder_season, "episode": int(m.group("ep")), "episode_end": None,
                "show_hint": show_hint or None,
                "episode_title": ep_title,
                "explicit": has_group_tag or folder_season is not None,
            }

    if allow_bare:
        m = EP_BARE.fullmatch(no_brackets)
        if m and _valid_dash_ep(int(m.group("ep")), m.group("ep")):
            return {
                "season": folder_season, "episode": int(m.group("ep")), "episode_end": None,
                "show_hint": None,
                "episode_title": _clean_ep_title(m.group("title")),
                "explicit": folder_season is not None,
            }

    return None


class Movie:
    def __init__(self, root, path, subs, alone_in_folder, episode_meta=None):
        st = os.stat(path)
        self.root = root
        self.path = path
        self.subs = subs
        self.size = st.st_size
        self.mtime = int(st.st_mtime)
        self.ext = os.path.splitext(path)[1].lower()
        self.id = hashlib.sha1(path.encode()).hexdigest()[:12]
        folder = os.path.dirname(path)
        rel = os.path.relpath(folder, root)
        parts = [] if rel == "." else rel.split(os.sep)
        # A collection is a root subfolder of release folders (root/Star Wars/A New Hope (1977)/…);
        # videos in the root or in a root-level release folder belong to the root itself.
        self.group = os.path.join(root, parts[0]) if len(parts) >= 2 else root
        # Single-film release folders are presentation details, not navigable collections.
        # The scanner only marks a video alone when no other main video lives below it.
        self.collection_path = os.path.dirname(folder) if folder != root and alone_in_folder else folder
        # A release folder holding one video carries the clean name; otherwise (loose files,
        # season folders) only the file name tells videos apart.
        if folder != root and alone_in_folder:
            name = os.path.basename(folder)
        else:
            name = os.path.splitext(os.path.basename(path))[0]
        if name.count(".") + name.count("_") > name.count(" "):  # Dotted.Release.Name.2001.1080p
            name = re.sub(r"[._]", " ", name)
        # Prefer "(2001)"; a bare year counts only after the start, so "1917 (2019)" keeps its title.
        year = re.search(r"\(((?:19|20)\d\d)\)", name) or re.search(r"(?<=\s)((?:19|20)\d\d)\b", name)
        self.year = int(year[1]) if year else None
        if year:
            name = name[:year.start()]
        self.title = re.sub(r"\s+", " ", re.sub(r"\[[^\]]*\]", "", name)).strip(" -([") or os.path.basename(path)
        meta = episode_meta or {}
        self.media_type = "episode" if meta else "movie"
        self.series_key = meta.get("series_key")
        self.series_id = "s_" + hashlib.sha1(self.series_key.encode()).hexdigest()[:12] if self.series_key else None
        self.series_title = meta.get("series_title")
        self.series_year = meta.get("series_year")
        self.series_collection_path = meta.get("series_collection_path")
        self.season_hint = meta.get("season_hint")
        self.season = meta.get("season")
        self.episode = meta.get("episode")
        self.episode_end = meta.get("episode_end")
        self.episode_title = meta.get("episode_title")
        self.show_hint = meta.get("show_hint")


class Series:
    def __init__(self, key, root, collection_path, title, year, season_hint, episodes):
        self.key = key
        self.id = "s_" + hashlib.sha1(key.encode()).hexdigest()[:12]
        self.root = root
        self.collection_path = collection_path
        self.title = title
        self.year = year
        self.season_hint = season_hint
        self.episodes = sorted(
            episodes,
            key=lambda ep: (
                1 if ep.season == 0 else 0,
                ep.season if ep.season is not None else (season_hint or 1),
                ep.episode if ep.episode is not None else 999999,
                ep.path,
            ),
        )
        seen = {_norm_key(title)}
        self.alt_titles = []
        for ep in self.episodes:
            if ep.show_hint:
                norm = _norm_key(ep.show_hint)
                if norm and norm not in seen:
                    seen.add(norm)
                    self.alt_titles.append(ep.show_hint)


def group_series(movies):
    """Group episode Movie objects into Series records, sorted alphabetically by title."""
    buckets = {}
    for movie in movies:
        if movie.media_type != "episode" or not movie.series_key:
            continue
        buckets.setdefault(movie.series_key, []).append(movie)
    result = []
    for key, eps in buckets.items():
        first = eps[0]
        year = next((ep.series_year for ep in eps if ep.series_year), None)
        seasons = {ep.season for ep in eps if ep.season is not None}
        season_hint = first.season_hint if len(seasons) <= 1 else None
        result.append(Series(
            key=key,
            root=first.root,
            collection_path=first.series_collection_path or first.root,
            title=first.series_title or first.title,
            year=year,
            season_hint=season_hint,
            episodes=eps,
        ))
    result.sort(key=lambda s: (s.title.casefold(), s.key))
    return result


def _series_context(root, dirpath, folder_season_info, parsed):
    """Resolve (series_key, series_title, series_year, collection_path, season_hint) for a series folder."""
    parent = os.path.dirname(dirpath)
    if folder_season_info:
        if folder_season_info["bare"]:
            if parent != root:
                title, year = _clean_title(os.path.basename(parent))
                return parent, title or os.path.basename(parent), year, os.path.dirname(parent), None
            hint = next((p["show_hint"] for p in parsed.values() if p and p.get("show_hint")), None)
            return dirpath, hint or os.path.basename(dirpath), None, root, folder_season_info["season"]
        show_title = folder_season_info["show_title"]
        show_year = folder_season_info["year"]
        if parent != root:
            parent_title, parent_year = _clean_title(os.path.basename(parent))
            if parent_title and _norm_key(parent_title) == _norm_key(show_title):
                return parent, parent_title, parent_year or show_year, os.path.dirname(parent), None
        key = parent + "\0" + _norm_key(show_title)
        return key, show_title, show_year, parent, folder_season_info["season"]
    title, year = _clean_title(os.path.basename(dirpath))
    return dirpath, title or os.path.basename(dirpath), year, parent, None


def scan_library(roots):
    """Videos under roots (collections first, each in release order), readable problems per
    root, and per root the subfolders skipped because macOS keeps them private."""
    movies, problems, private = [], {}, {}
    for root in roots:
        issues = problems.setdefault(root, [])
        skipped = private.setdefault(root, [])
        if not os.path.isdir(root):
            issues.append("folder not found (unmounted drive?)")
            continue

        def onerror(e, root=root, issues=issues, skipped=skipped):
            # os.walk skips unreadable folders silently unless told. macOS privacy protection
            # (Desktop, Documents, Downloads, external drives, app libraries such as ~/Movies/TV)
            # surfaces here as EPERM: an error for the root, a note for a subfolder.
            if e.errno == errno.EPERM and e.filename != root:
                skipped.append(os.path.relpath(e.filename, root))
            elif e.errno == errno.EPERM:
                issues.append("macOS blocks this service from reading it; move the videos elsewhere"
                              " or give Python Full Disk Access")
            else:
                issues.append(str(e))

        directories = []
        parents_with_movies = set()
        for dirpath, dirnames, filenames in os.walk(root, onerror=onerror):
            subdirs = list(dirnames)
            dirnames[:] = sorted(
                d for d in dirnames
                if not d.startswith(".") and not SAMPLE.search(d) and d.lower() not in EXTRAS_DIRS
                and not d.lower().endswith(SKIP_DIR_SUFFIXES)
                and os.path.join(dirpath, d) != BURNED_DIR
            )
            videos = [
                f for f in filenames
                if not f.startswith(".") and os.path.splitext(f)[1].lower() in VIDEO_TYPES
                and not SAMPLE.search(os.path.splitext(f)[0])
            ]
            directories.append((dirpath, filenames, subdirs, videos))
            if videos:
                parent = os.path.dirname(os.path.abspath(dirpath))
                while parent not in parents_with_movies:
                    parents_with_movies.add(parent)
                    next_parent = os.path.dirname(parent)
                    if next_parent == parent:
                        break
                    parent = next_parent
        found = []
        for dirpath, filenames, subdirs, videos in directories:
            # A grouping folder can contain one loose film alongside child release folders.
            # It must retain its identity, and its loose film must keep its filename title.
            alone = len(videos) == 1 and os.path.abspath(dirpath) not in parents_with_movies
            folder_season_info = parse_season_folder(os.path.basename(dirpath)) if dirpath != root else None
            folder_season = folder_season_info["season"] if folder_season_info else None
            allow_bare = bool(folder_season_info) or (dirpath != root and len(videos) >= 2)
            parsed = {
                name: parse_episode(os.path.splitext(name)[0], folder_season=folder_season, allow_bare=allow_bare)
                for name in videos
            }
            explicit_count = sum(1 for p in parsed.values() if p and p["explicit"])
            ep_count = sum(1 for p in parsed.values() if p)
            folder_name = os.path.basename(dirpath)
            lone_year_movie_folder = (
                alone
                and dirpath != root
                and folder_season_info is None
                and bool(YEAR_PAREN.search(folder_name) or YEAR_BARE.search(folder_name))
                and not any(
                    p and ((p["season"] is not None and p["season"] > 0) or LEADING_TAG.match(v))
                    for v, p in parsed.items()
                )
            )
            is_series_dir = (
                dirpath != root
                and bool(videos)
                and not lone_year_movie_folder
                and (explicit_count >= 1 or ep_count >= 2)
            )
            series_ctx = _series_context(root, dirpath, folder_season_info, parsed) if is_series_dir else None
            for name in videos:
                try:
                    siblings = [os.path.splitext(v)[0] for v in videos if v != name]
                    subs = find_subtitles(dirpath, filenames, subdirs, os.path.splitext(name)[0], siblings)
                    ep = parsed[name]
                    episode_meta = None
                    if is_series_dir and (ep is not None or folder_season_info is not None):
                        s_key, s_title, s_year, s_col, s_hint = series_ctx
                        ep_season = ep["season"] if ep and ep["season"] is not None else folder_season
                        episode_meta = {
                            "series_key": s_key,
                            "series_title": s_title,
                            "series_year": s_year,
                            "series_collection_path": s_col,
                            "season_hint": s_hint,
                            "season": ep_season,
                            "episode": ep["episode"] if ep else None,
                            "episode_end": ep["episode_end"] if ep else None,
                            "episode_title": ep["episode_title"] if ep else None,
                            "show_hint": ep["show_hint"] if ep else None,
                        }
                    elif dirpath == root and ep and ep["explicit"] and ep.get("show_hint"):
                        show_title = ep["show_hint"]
                        episode_meta = {
                            "series_key": root + "\0" + _norm_key(show_title),
                            "series_title": show_title,
                            "series_year": None,
                            "series_collection_path": root,
                            "season_hint": None,
                            "season": ep["season"],
                            "episode": ep["episode"],
                            "episode_end": ep["episode_end"],
                            "episode_title": ep["episode_title"],
                            "show_hint": show_title,
                        }
                    found.append(Movie(root, os.path.join(dirpath, name), subs, alone, episode_meta=episode_meta))
                except OSError as e:
                    issues.append(str(e))
        # Collections first (alphabetically), then loose videos; each in release order.
        found.sort(key=lambda m: (m.group == root, m.group.lower(), m.year or 9999, m.title.lower(), m.path))
        movies.extend(found)
    return movies, problems, private


def probe(path):
    """Codec summary of a video from ffprobe; {"error": ...} when it can't be read."""
    try:
        r = subprocess.run(
            [FFPROBE, "-v", "error", "-show_entries",
             "stream=codec_type,codec_name:stream_tags=language,title:stream_disposition=forced,hearing_impaired"
             ":format=duration", "-of", "json", path],
            capture_output=True, text=True, timeout=120,
        )
    except subprocess.TimeoutExpired:
        return {"error": "ffprobe timed out"}
    if r.returncode != 0:
        return {"error": r.stderr.strip()[:300] or "ffprobe exited with %d" % r.returncode}
    data = json.loads(r.stdout)
    streams = data.get("streams", [])
    duration = (data.get("format") or {}).get("duration")
    return {
        "video": [s["codec_name"] for s in streams if s.get("codec_type") == "video" and s.get("codec_name")],
        "audio": [s["codec_name"] for s in streams if s.get("codec_type") == "audio" and s.get("codec_name")],
        "subtitles": [
            {
                "codec": s.get("codec_name"),
                "lang": (s.get("tags") or {}).get("language"),
                "title": (s.get("tags") or {}).get("title"),
                "forced": bool((s.get("disposition") or {}).get("forced")),
                "sdh": bool((s.get("disposition") or {}).get("hearing_impaired")),
            }
            for s in streams if s.get("codec_type") == "subtitle"
        ],
        "duration": float(duration) if duration else None,
    }


def playability(info):
    """Why the TV can't play a probed video, or None when it should (or nothing is known)."""
    if info is None:
        return None
    if "error" in info:
        return "can't read the file: %s" % info["error"]
    video = [c for c in info["video"] if c not in COVER_ART_CODECS]
    if not video:
        return "no video track"
    if video[0] not in TV_VIDEO_CODECS:
        return "the TV can't decode %s video" % video[0]
    if info["audio"] and info["audio"][0] not in TV_AUDIO_CODECS:
        return "the TV can't decode %s audio (it would play silent)" % info["audio"][0]
    return None


def choose(what, dialog):
    """Run an AppleScript "choose …" dialog on this Mac and return the chosen POSIX path; None
    when the user cancels. what names the picker in errors."""
    r = subprocess.run(
        # Without activate the dialog can open behind the browser.
        ["/usr/bin/osascript", "-e", "activate", "-e", "POSIX path of (%s)" % dialog],
        capture_output=True, text=True,
    )
    if r.returncode != 0:
        if "(-128)" in r.stderr:  # AppleScript's "User canceled."
            return None
        raise RuntimeError("%s picker failed: %s" % (what, r.stderr.strip()))
    return r.stdout.strip()


def choose_folder():
    """Show the native folder picker on this Mac; None when the user cancels."""
    path = choose("folder", 'choose folder with prompt "Choose a folder with videos for TV Cast"'
                            " default location (path to movies folder)")
    return None if path is None else path.rstrip("/") or "/"


def choose_subtitle_file(folder):
    """Show the native file picker for a subtitle file, opening in folder; None when the user cancels."""
    # In an AppleScript string literal only backslash and double quote need escaping.
    start = folder.replace("\\", "\\\\").replace('"', '\\"')
    return choose("subtitle file", 'choose file with prompt "Choose a subtitle file (.srt, .ass, .ssa or .vtt)"'
                                   ' default location (POSIX file "%s")' % start)


def _is_strictly_inside(path, root):
    real_root = os.path.realpath(root)
    real_path = os.path.realpath(path)
    return real_path != real_root and real_path.startswith(real_root.rstrip(os.sep) + os.sep)


def trash_paths(paths, root):
    """Move files/folders strictly inside root to the macOS Trash (using Apple's built-in
    /usr/bin/trash on macOS 14+ or NSFileManager via /usr/bin/osascript on older macOS; falling
    back to unlink/rmtree only when neither is available)."""
    targets = []
    for p in paths:
        if not os.path.lexists(p):
            continue
        if not _is_strictly_inside(p, root):
            raise ValueError("Refusing to delete %s outside its library folder" % p)
        targets.append(os.path.abspath(p))
    if not targets:
        raise ValueError("Files are already missing on disk")
    if TRASH:
        result = subprocess.run([TRASH, "--stopOnError"] + targets, capture_output=True, text=True, timeout=60)
        if result.returncode != 0:
            raise RuntimeError("Cannot move files to Trash: %s" % (result.stderr.strip() or "exit %d" % result.returncode))
        return True
    if OSASCRIPT:
        result = subprocess.run([OSASCRIPT, "-l", "JavaScript", "-e", JXA_TRASH, "--"] + targets,
                                capture_output=True, text=True, timeout=60)
        if result.returncode != 0:
            raise RuntimeError("Cannot move files to Trash: %s" % (result.stderr.strip() or "exit %d" % result.returncode))
        return True
    for p in targets:
        if os.path.isdir(p) and not os.path.islink(p):
            shutil.rmtree(p)
        else:
            os.unlink(p)
    return False
