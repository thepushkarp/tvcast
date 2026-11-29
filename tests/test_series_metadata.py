"""Series metadata tests using synthetic TMDB TV and Jikan (MyAnimeList) replies."""
import io
import json
import os
import tempfile
import unittest
import urllib.error
from types import SimpleNamespace
from unittest import mock

from tvcast.jikan import JikanClient, JikanNotFound, JikanUnavailable
from tvcast.metadata import Metadata, ProviderUnavailable
from tvcast.series_metadata import SeriesMetadata, map_episode_coords
from tvcast.state import State


def make_ep(path, season=1, episode=1, episode_title=None, episode_end=None):
    return SimpleNamespace(
        id="ep_%s_%s" % (season, episode),
        path=path,
        title=os.path.basename(path),
        season=season,
        episode=episode,
        episode_end=episode_end,
        episode_title=episode_title,
        show_hint=None,
    )


class SeriesMetadataTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        self.state = State(os.path.join(self.root, "state.json"))
        self.metadata = Metadata(self.state)
        self.metadata.configure("test-token")
        self.jikan = JikanClient(min_interval=0)
        self.series_meta = SeriesMetadata(self.state, self.metadata, jikan=self.jikan)
        self.series = SimpleNamespace(
            key=os.path.join(self.root, "Example Anime"),
            id="s_000000000001",
            root=self.root,
            collection_path=self.root,
            title="Example Anime",
            year=2024,
            season_hint=None,
            alt_titles=["Romaji Anime"],
            episodes=[
                make_ep(os.path.join(self.root, "Example Anime", "S01E01.mkv"), 1, 1),
                make_ep(os.path.join(self.root, "Example Anime", "S02E01.mkv"), 2, 1),
            ],
        )

    def test_tmdb_tv_match_episodes_stills_imdb_and_optional_mal_info(self):
        tv_details = {
            "id": 500,
            "name": "Example Anime",
            "original_name": "Romaji Anime",
            "first_air_date": "2024-01-04",
            "status": "Returning Series",
            "overview": "An example series synopsis.",
            "poster_path": "/tvposter.jpg",
            "genres": [{"name": "Animation"}, {"name": "Action"}],
            "spoken_languages": [{"iso_639_1": "ja", "english_name": "Japanese"}],
            "content_ratings": {"results": [{"iso_3166_1": "US", "rating": "TV-MA"}]},
            "external_ids": {"imdb_id": "tt7654321", "wikidata_id": "Q999"},
            "created_by": [{"name": "Creator One"}],
            "production_companies": [{"name": "Studio Alpha"}],
            "aggregate_credits": {"cast": [{"name": "Actor One", "roles": [{"character": "Hero"}]}]},
            "seasons": [
                {"season_number": 1, "name": "Season 1", "episode_count": 12},
                {"season_number": 2, "name": "Season 2", "episode_count": 12},
            ],
        }

        def tmdb_request(path, params=None):
            if path == "search/tv":
                return {"results": [{"id": 500, "name": "Example Anime", "original_name": "Romaji Anime",
                                     "first_air_date": "2024-01-04", "overview": ""}], "total_pages": 1}
            if path == "tv/500":
                return tv_details
            if path == "tv/500/season/1":
                return {"episodes": [{"episode_number": 1, "name": "Pilot", "overview": "S1E1 overview",
                                      "air_date": "2024-01-04", "still_path": "/still1.jpg"}]}
            if path == "tv/500/season/2":
                return {"episodes": [{"episode_number": 1, "name": "Return", "overview": "S2E1 overview",
                                      "air_date": "2026-01-08", "still_path": "/still2.jpg"}]}
            if path == "tv/500/season/1/episode/1/external_ids":
                return {"imdb_id": "tt7654322"}
            if path == "tv/500/season/2/episode/1/external_ids":
                return {"imdb_id": None}
            raise AssertionError("Unexpected TMDB request: %s" % path)

        def jikan_search(q, year=None, page=1):
            return {"results": [{"provider": "jikan", "id": 9001, "title": "Example Anime",
                                 "original_title": "Romaji Anime", "synonyms": ["Example Anime", "Romaji Anime"],
                                 "year": 2024, "type": "TV", "episodes": 12, "overview": ""}], "more": False}

        jikan_anime = {
            "provider": "jikan", "mal_id": 9001, "mal_url": "https://myanimelist.net/anime/9001",
            "mal_score": 7.6, "mal_scored_by": 85000, "mal_rank": 1500, "studios": ["Studio MAL"],
            "imdb_id": None, "wikidata_id": None, "wikipedia_url": None, "title": "Example Anime",
            "original_title": "Romaji Anime", "year": 2024, "end_year": None, "status": "Finished Airing",
            "overview": "", "genres": ["Action"], "languages": [{"code": "ja", "name": "Japanese"}],
            "certification": "TV-MA", "directors": ["Studio MAL"], "cast": [], "characters": {},
            "poster_url": None, "sequel_mal_id": None,
        }

        def fake_urlopen(req, timeout=15):
            url = req if isinstance(req, str) else req.full_url
            if url.startswith("https://image.tmdb.org/"):
                return io.BytesIO(b"\xff\xd8\xffjpegdata")
            if url.startswith("https://www.wikidata.org/"):
                return io.BytesIO(json.dumps({"entities": {"Q999": {"sitelinks": {"enwiki": {
                    "url": "https://en.wikipedia.org/wiki/Example_Anime"}}}}}).encode())
            raise AssertionError("Unexpected URL: %s" % url)

        self.metadata.ratings.values["tt7654321"] = [7.4, 5200]
        self.metadata.ratings.values["tt7654322"] = [8.1, 410]
        with mock.patch.object(self.metadata, "request", side_effect=tmdb_request), \
             mock.patch.object(self.jikan, "search", side_effect=jikan_search), \
             mock.patch.object(self.jikan, "fetch_anime", return_value=jikan_anime), \
             mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            self.series_meta.enrich(self.series, {}, False)

        match, data = self.series_meta.info(self.series)
        self.assertEqual((match["provider"], match["provider_id"], match["status"]), ("tmdb_tv", 500, "matched"))
        self.assertEqual((data["score"], data["vote_count"]), (7.4, 5200))
        self.assertEqual((data["mal_id"], data["mal_score"], data["mal_rank"]), (9001, 7.6, 1500))
        self.assertEqual(data["studios"], ["Studio MAL"])
        self.assertEqual(data["certification"], "TV-MA")
        self.assertEqual(data["wikipedia_url"], "https://en.wikipedia.org/wiki/Example_Anime")
        self.assertTrue(os.path.isfile(self.metadata.poster("tv-500")))

        ep1 = self.series_meta.episode_info(self.series, self.series.episodes[0])
        ep2 = self.series_meta.episode_info(self.series, self.series.episodes[1])
        self.assertEqual((ep1["title"], ep1["overview"], ep1["score"]), ("Pilot", "S1E1 overview", 8.1))
        self.assertTrue(os.path.isfile(ep1["still_path"]))
        self.assertEqual((ep2["title"], ep2["score"]), ("Return", None))

        # Offline reload preserves everything without network calls.
        reloaded = SeriesMetadata(State(self.state.path), Metadata(State(self.state.path)), jikan=self.jikan)
        with mock.patch.object(reloaded.metadata, "request", side_effect=AssertionError("offline")), \
             mock.patch.object(reloaded.jikan, "request", side_effect=AssertionError("offline")):
            r_match, r_data = reloaded.info(self.series)
            self.assertEqual(r_match["provider_id"], 500)
            self.assertEqual(r_data["mal_score"], 7.6)
            reloaded.enqueue(self.series)
            self.assertTrue(reloaded.jobs.empty())

    def test_jikan_fallback_when_not_on_tmdb_supports_sequel_seasons_and_keeps_imdb_blank(self):
        def jikan_search(q, year=None, page=1):
            return {"results": [{"provider": "jikan", "id": 100, "title": "Example Anime",
                                 "original_title": "Romaji Anime", "synonyms": ["Example Anime", "Romaji Anime"],
                                 "year": 2024, "type": "TV", "episodes": 12, "overview": ""}], "more": False}

        def jikan_anime(mal_id):
            return {
                "provider": "jikan", "mal_id": mal_id, "mal_url": "https://myanimelist.net/anime/%d" % mal_id,
                "mal_score": 8.2 if mal_id == 100 else 8.4, "mal_scored_by": 50000, "mal_rank": 350,
                "imdb_id": None, "wikidata_id": None, "wikipedia_url": None,
                "title": "Example Anime" if mal_id == 100 else "Example Anime Season 2",
                "original_title": "Romaji Anime", "year": 2024, "end_year": None, "status": "Finished Airing",
                "overview": "MAL synopsis", "genres": ["Action"], "languages": [{"code": "ja", "name": "Japanese"}],
                "certification": "TV-14", "directors": ["Studio Beta"], "studios": ["Studio Beta"],
                "cast": ["Voice One"], "characters": {"Voice One": "Lead"},
                "poster_url": "https://cdn.myanimelist.net/images/anime/100l.jpg",
                "sequel_mal_id": 200 if mal_id == 100 else None,
            }

        def jikan_eps(mal_id, page=1):
            return ([{"episode": 1, "title": "Ep 1 of %d" % mal_id, "air_date": "2024-01-05",
                      "filler": mal_id == 200, "recap": False}], False)

        def jikan_ep_detail(mal_id, ep_num):
            return {"title": "Ep 1 of %d" % mal_id, "overview": "Detailed synopsis for %d" % mal_id,
                    "air_date": "2024-01-05", "filler": mal_id == 200, "recap": False}

        with mock.patch.object(self.metadata, "request", return_value={"results": [], "total_pages": 1}), \
             mock.patch.object(self.jikan, "search", side_effect=jikan_search), \
             mock.patch.object(self.jikan, "fetch_anime", side_effect=jikan_anime), \
             mock.patch.object(self.jikan, "fetch_episodes_page", side_effect=jikan_eps), \
             mock.patch.object(self.jikan, "fetch_episode_detail", side_effect=jikan_ep_detail), \
             mock.patch("urllib.request.urlopen", return_value=io.BytesIO(b"\xff\xd8\xffmalposter")):
            self.series_meta.enrich(self.series, {}, False)

        match, data = self.series_meta.info(self.series)
        self.assertEqual((match["provider"], match["provider_id"]), ("jikan", 100))
        # IMDb score stays blank; MAL score is exposed separately.
        self.assertEqual((data["score"], data["vote_count"]), (None, 0))
        self.assertEqual((data["mal_score"], data["mal_url"]), (8.2, "https://myanimelist.net/anime/100"))
        self.assertTrue(os.path.isfile(self.metadata.poster("jikan-100")))
        ep1 = self.series_meta.episode_info(self.series, self.series.episodes[0])
        ep2 = self.series_meta.episode_info(self.series, self.series.episodes[1])
        self.assertEqual((ep1["title"], ep1["overview"], ep1["filler"]), ("Ep 1 of 100", "Detailed synopsis for 100", False))
        self.assertEqual((ep2["title"], ep2["overview"], ep2["filler"]), ("Ep 1 of 200", "Detailed synopsis for 200", True))

    def test_tmdb_mal_enrichment_falls_back_to_mal_prefix_when_jikan_times_out(self):
        tv_details = {
            "id": 502, "name": "Example Anime", "original_name": "Romaji Anime", "first_air_date": "2024-01-01",
            "genres": [{"name": "Animation"}], "spoken_languages": [{"iso_639_1": "ja", "english_name": "Japanese"}],
            "external_ids": {}, "content_ratings": {"results": []}, "aggregate_credits": {"cast": []}, "seasons": [],
        }
        prefix_payload = {"categories": [{"items": [
            {"id": 55555, "name": "Romaji Anime", "payload": {"media_type": "TV", "start_year": 2024, "score": "7.38", "status": "Finished Airing"}},
        ]}]}
        with mock.patch.object(self.metadata, "request", side_effect=[tv_details, {"episodes": []}, {"episodes": []}]), \
             mock.patch.object(self.jikan, "request", side_effect=JikanUnavailable("timed out")), \
             mock.patch("urllib.request.urlopen", return_value=io.BytesIO(json.dumps(prefix_payload).encode())):
            self.series_meta.fetch_tmdb_tv(502, self.series, refresh=True)
        cached = self.series_meta.cache[("tmdb_tv", 502)]
        self.assertEqual((cached["mal_id"], cached["mal_score"], cached["mal_checked"]), (55555, 7.38, True))
        self.assertEqual(cached["mal_url"], "https://myanimelist.net/anime/55555")
        self.assertIsNone(self.series_meta.status()["jikan_error"])

    def test_tmdb_mal_enrichment_failure_does_not_fail_tmdb_match(self):
        tv_details = {
            "id": 501, "name": "Example Anime", "original_name": "Romaji Anime", "first_air_date": "2024-01-01",
            "genres": [{"name": "Animation"}], "spoken_languages": [{"iso_639_1": "ja", "english_name": "Japanese"}],
            "external_ids": {}, "content_ratings": {"results": []}, "aggregate_credits": {"cast": []}, "seasons": [],
        }
        with mock.patch.object(self.metadata, "request", side_effect=[tv_details, {"episodes": []}, {"episodes": []}]), \
             mock.patch.object(self.jikan, "search", side_effect=JikanUnavailable("Jikan 429")):
            self.series_meta.fetch_tmdb_tv(501, self.series, refresh=True)
        self.assertEqual(self.series_meta.cache[("tmdb_tv", 501)]["title"], "Example Anime")
        self.assertIn("Jikan 429", self.series_meta.status()["jikan_error"])

    def test_absolute_episode_mapping_across_tmdb_seasons(self):
        data = {"provider": "tmdb_tv", "seasons_summary": [
            {"season_number": 0, "episode_count": 3},
            {"season_number": 1, "episode_count": 12},
            {"season_number": 2, "episode_count": 12},
        ]}
        ep = make_ep("/a/ep15.mkv", season=None, episode=15)
        self.assertEqual(map_episode_coords(ep, self.series, data), (2, 3))
        self.assertEqual(map_episode_coords(ep, self.series, data, season_override=3), (3, 15))

    def test_manual_correction_wins_and_leave_unmatched_skips_auto(self):
        def slow_find(series):
            self.series_meta.correct(series, "jikan", 777)
            return "tmdb_tv", 500, None

        with mock.patch.object(self.series_meta, "find_match", side_effect=slow_find), \
             mock.patch.object(self.series_meta, "fetch_tmdb_tv") as fetch_tv:
            self.series_meta.enrich(self.series, {}, False)
            fetch_tv.assert_not_called()
        self.assertEqual(self.series_meta.info(self.series)[0]["provider_id"], 777)
        self.series_meta.correct(self.series, None, None)
        self.series_meta.pending.clear()
        while not self.series_meta.jobs.empty():
            self.series_meta.jobs.get_nowait()
        self.series_meta.enqueue(self.series, refresh=True)
        self.assertTrue(self.series_meta.jobs.empty())

    def test_jikan_rejects_untrusted_poster_hosts_and_429_pauses_only_jikan(self):
        with self.assertRaisesRegex(RuntimeError, "unsupported poster URL"):
            self.jikan.download_poster("https://evil.example/a.jpg", os.path.join(self.root, "out.jpg"))
        err = urllib.error.HTTPError("https://api.jikan.moe/v4/anime", 429, "Too Many Requests", {"Retry-After": "90"}, io.BytesIO())
        with mock.patch("urllib.request.urlopen", side_effect=err):
            with self.assertRaises(JikanUnavailable):
                self.jikan.request("anime")
        err.close()
        self.assertFalse(self.metadata.paused)
        self.assertIsNone(self.metadata.poster("tv-1/../../secret"))
        self.assertIsNone(self.metadata.poster("jikan-0"))


if __name__ == "__main__":
    unittest.main()
