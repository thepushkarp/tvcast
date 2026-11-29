import json
import os
import subprocess
import tempfile
import unittest
from unittest import mock

from tvcast import library
from tvcast.library import Movie, group_series, parse_episode, parse_season_folder, probe, scan_library
from tvcast.subtitles import find_subtitles


def touch(*parts):
    path = os.path.join(*parts)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    open(path, "w").close()
    return path


class LibraryTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name


class MovieTest(LibraryTest):
    def movie(self, *parts, alone=True):
        return Movie(self.root, touch(self.root, *parts), [], alone)

    def test_dotted_release_name(self):
        m = self.movie("Some.Movie.2001.1080p.BluRay.x264.mkv")
        self.assertEqual((m.title, m.year, m.group), ("Some Movie", 2001, self.root))

    def test_release_folder_names_a_lone_video(self):
        m = self.movie("Another Film (1999) [1080p]", "another.film.1999.mp4")
        self.assertEqual((m.title, m.year), ("Another Film", 1999))

    def test_folder_with_several_videos_uses_file_names(self):
        m = self.movie("Show Season 1", "Show Episode 2.mp4", alone=False)
        self.assertEqual((m.title, m.year), ("Show Episode 2", None))

    def test_year_title_keeps_its_title(self):
        m = self.movie("1917 (2019).mp4")
        self.assertEqual((m.title, m.year), ("1917", 2019))

    def test_parenthesized_year_beats_bare_year(self):
        m = self.movie("Film 2049 Edition (2017).mp4")
        self.assertEqual((m.title, m.year), ("Film 2049 Edition", 2017))

    def test_collection_groups_release_folders(self):
        m = self.movie("Some Saga", "Part One (2001)", "part.one.mp4")
        self.assertEqual((m.title, m.group), ("Part One", os.path.join(self.root, "Some Saga")))


class FindSubtitlesTest(LibraryTest):
    def find(self, video_stem, siblings=()):
        names = os.listdir(self.root)
        files = [n for n in names if os.path.isfile(os.path.join(self.root, n))]
        dirs = [n for n in names if os.path.isdir(os.path.join(self.root, n))]
        tracks = find_subtitles(self.root, files, dirs, video_stem, siblings)
        return [(os.path.relpath(t["path"], self.root), t["label"]) for t in tracks]

    def test_files_named_like_the_video_in_every_language_and_format(self):
        for name in ("Film.srt", "Film.en.forced.srt", "Film.en.hi.SRT", "Film.fr.ass", "Film_hi.vtt", "Other.srt"):
            touch(self.root, name)
        self.assertEqual(self.find("Film", siblings=["Other"]), [
            ("Film.en.forced.srt", "English Forced"), ("Film.en.hi.SRT", "English SDH"),
            ("Film.srt", "Film.srt"), ("Film.fr.ass", "French"), ("Film_hi.vtt", "Hindi"),
        ])

    def test_a_longer_video_name_owns_its_files(self):
        touch(self.root, "Film.en.srt")
        touch(self.root, "Film.2.en.srt")
        touch(self.root, "Film 3.srt")
        self.assertEqual(self.find("Film", siblings=["Film.2", "Film 3"]), [("Film.en.srt", "English")])
        self.assertEqual(self.find("Film.2", siblings=["Film", "Film 3"]), [("Film.2.en.srt", "English")])

    def test_unmatched_files_only_for_a_video_alone(self):
        touch(self.root, "subtitles.en.srt")
        self.assertEqual(self.find("Film"), [("subtitles.en.srt", "English")])
        self.assertEqual(self.find("Film", siblings=["Other"]), [])

    def test_subs_folder_lists_every_language(self):
        touch(self.root, "Subs", "2_English_SDH.srt")
        touch(self.root, "Subs", "3_English.srt")
        touch(self.root, "Subs", "4_French.srt")
        touch(self.root, "Subs", "5_English_Commentary.srt")
        touch(self.root, "Subs", ".hidden.srt")
        self.assertEqual([label for _, label in self.find("Film")],
                         ["English", "English SDH", "French", "English Commentary"])

    def test_episode_files_and_folders_in_subs_belong_to_their_episode(self):
        touch(self.root, "Subs", "Show.S01E01", "2_English.srt")
        touch(self.root, "Subs", "Show.S01E02", "2_English.srt")
        touch(self.root, "Subs", "Show.S01E01.fr.srt")
        touch(self.root, "Subs", "Show.S01E02.fr.srt")
        touch(self.root, "Subs", "unrelated.srt")
        self.assertEqual(self.find("Show.S01E01", siblings=["Show.S01E02"]), [
            (os.path.join("Subs", "Show.S01E01", "2_English.srt"), "English"),
            (os.path.join("Subs", "Show.S01E01.fr.srt"), "French"),
        ])

    def test_shared_labels_name_their_files(self):
        touch(self.root, "Film.pt.srt")
        touch(self.root, "Film.pt-BR.srt")
        self.assertEqual([label for _, label in self.find("Film")],
                         ["Portuguese (Film.pt-BR.srt)", "Portuguese (Film.pt.srt)"])


class ScanLibraryTest(LibraryTest):
    def test_skips_samples_and_extras(self):
        release = os.path.join(self.root, "Some Film (2005)")
        main = touch(release, "some.film.2005.mkv")
        touch(release, "some.film.2005-sample.mkv")
        touch(release, "Sample", "clip.mkv")
        touch(release, "Featurettes", "Making Of.mkv")
        touch(release, "notes.txt")
        movies, problems, private = scan_library([self.root])
        self.assertEqual([m.path for m in movies], [main])
        # The skipped sample doesn't count, so the release folder still names the video.
        self.assertEqual((movies[0].title, movies[0].year), ("Some Film", 2005))
        self.assertEqual((problems, private), ({self.root: []}, {self.root: []}))

    def test_collections_come_first_in_release_order(self):
        touch(self.root, "Loose Film (1990).mp4")
        touch(self.root, "Saga", "Second (2003)", "second.mp4")
        touch(self.root, "Saga", "First (2001)", "first.mp4")
        movies, _, _ = scan_library([self.root])
        self.assertEqual([m.title for m in movies], ["First", "Second", "Loose Film"])

    def test_logical_collections_collapse_releases_and_preserve_nested_groups(self):
        loose = touch(self.root, "Loose Film (1990).mp4")
        release = touch(self.root, "Single Film (2000)", "film.mp4")
        touch(self.root, "Single Film (2000)", "Featurettes", "making-of.mkv")
        touch(self.root, "Single Film (2000)", "Artwork", "poster.jpg")
        nested = touch(self.root, "Saga", "Trilogy", "Part One (2001)", "part-one.mp4")
        another = touch(self.root, "Saga", "Trilogy", "Part Two (2002)", "part-two.mp4")
        movies, _, _ = scan_library([self.root])
        by_path = {m.path: m for m in movies}
        self.assertEqual(set(by_path), {loose, release, nested, another})
        self.assertEqual(by_path[loose].collection_path, self.root)
        self.assertEqual(by_path[release].collection_path, self.root)
        self.assertEqual(by_path[nested].collection_path, os.path.join(self.root, "Saga", "Trilogy"))
        self.assertEqual(by_path[nested].group, os.path.join(self.root, "Saga"))

    def test_group_with_one_loose_movie_and_nested_releases_is_not_collapsed(self):
        loose = touch(self.root, "Saga", "Standalone Film (2000).mp4")
        child = touch(self.root, "Saga", "Part One (2001)", "part-one.mp4")
        movies, _, _ = scan_library([self.root])
        by_path = {m.path: m for m in movies}
        self.assertEqual((by_path[loose].title, by_path[loose].year), ("Standalone Film", 2000))
        self.assertEqual(by_path[loose].collection_path, os.path.join(self.root, "Saga"))
        self.assertEqual(by_path[child].collection_path, os.path.join(self.root, "Saga"))

    def test_folder_of_multiple_loose_movies_remains_a_collection(self):
        touch(self.root, "Collection", "One (2000).mp4")
        touch(self.root, "Collection", "Two (2001).mp4")
        movies, _, _ = scan_library([self.root])
        self.assertEqual([m.title for m in movies], ["One", "Two"])
        self.assertEqual({m.collection_path for m in movies}, {os.path.join(self.root, "Collection")})

    def test_missing_folder_is_a_problem(self):
        missing = os.path.join(self.root, "unplugged drive")
        movies, problems, _ = scan_library([missing])
        self.assertEqual(movies, [])
        self.assertEqual(problems, {missing: ["folder not found (unmounted drive?)"]})


class SeriesScanTest(LibraryTest):
    def test_multi_season_wrapper_with_release_season_subfolders_unifies_into_one_series(self):
        touch(self.root, "Example Show", "Example Show S01 1080p Dual Audio BDRip 10 bits DD+ x265-GROUP",
              "S01E01-First Episode Title [A3B7C38F].mkv")
        touch(self.root, "Example Show", "Example Show S01 1080p Dual Audio BDRip 10 bits DD+ x265-GROUP",
              "S01E02-Second Episode [31356291].mkv")
        touch(self.root, "Example Show", "Example Show S02 1080p WEBRip AAC x265-GROUP",
              "[GROUP] Romaji Show S2 - 01.mkv")
        touch(self.root, "Example Show", "Example Show S02 1080p WEBRip AAC x265-GROUP",
              "[GROUP] Romaji Show S2 - 02.mkv")
        movies, _, _ = scan_library([self.root])
        series = group_series(movies)
        self.assertEqual(len(series), 1)
        s = series[0]
        self.assertEqual((s.title, s.collection_path), ("Example Show", self.root))
        self.assertEqual([(ep.season, ep.episode, ep.episode_title) for ep in s.episodes], [
            (1, 1, "First Episode Title"),
            (1, 2, "Second Episode"),
            (2, 1, None),
            (2, 2, None),
        ])
        self.assertEqual(s.alt_titles, ["Romaji Show"])

    def test_standalone_single_season_release_folder_at_root_and_under_category(self):
        touch(self.root, "Solo Show S01 1080p Dual Audio BDRip x265-GROUP", "S01E01-Awakening [1234ABCD].mkv")
        touch(self.root, "Solo Show S01 1080p Dual Audio BDRip x265-GROUP", "S01E02-Journey [5678EF01].mkv")
        touch(self.root, "Anime", "Another Anime S02 1080p WEBRip AAC x265-GROUP", "[GROUP] Another Romaji S2 - 01.mkv")
        touch(self.root, "Anime", "Standalone Film (2020).mkv")
        movies, _, _ = scan_library([self.root])
        standalone = [m for m in movies if m.media_type == "movie"]
        self.assertEqual([m.title for m in standalone], ["Standalone Film"])
        series = {s.title: s for s in group_series(movies)}
        self.assertEqual(set(series), {"Solo Show", "Another Anime"})
        self.assertEqual((series["Solo Show"].collection_path, series["Solo Show"].season_hint), (self.root, 1))
        self.assertEqual((series["Another Anime"].collection_path, series["Another Anime"].season_hint),
                         (os.path.join(self.root, "Anime"), 2))
        self.assertEqual(series["Another Anime"].alt_titles, ["Another Romaji"])

    def test_sibling_season_release_folders_in_same_parent_merge(self):
        touch(self.root, "Example Show S01 1080p BDRip", "S01E01.mkv")
        touch(self.root, "Example Show S02 1080p WEBRip", "[GROUP] Example Show S2 - 01.mkv")
        movies, _, _ = scan_library([self.root])
        series = group_series(movies)
        self.assertEqual(len(series), 1)
        self.assertEqual([(ep.season, ep.episode) for ep in series[0].episodes], [(1, 1), (2, 1)])

    def test_standard_tv_fansub_absolute_and_specials_parsing(self):
        touch(self.root, "Classic Anime", "Season 01", "01 - Pilot.mkv")
        touch(self.root, "Classic Anime", "Specials", "OVA 01.mkv")
        touch(self.root, "Long Anime", "[SubsGroup] Long Anime - 105 (1080p) [DEADBEEF].mkv")
        touch(self.root, "Long Anime", "[SubsGroup] Long Anime - 106v2 (1080p) [CAFEBABE].mkv")
        touch(self.root, "TV.Drama.S01E01-E02.1080p.mkv")
        movies, _, _ = scan_library([self.root])
        series = {s.title: s for s in group_series(movies)}
        self.assertEqual([(ep.season, ep.episode, ep.episode_title) for ep in series["Classic Anime"].episodes],
                         [(1, 1, "Pilot"), (0, 1, None)])
        self.assertEqual([(ep.season, ep.episode) for ep in series["Long Anime"].episodes],
                         [(None, 105), (None, 106)])
        self.assertEqual((series["TV Drama"].episodes[0].season, series["TV Drama"].episodes[0].episode,
                          series["TV Drama"].episodes[0].episode_end), (1, 1, 2))

    def test_episode_and_season_parsers_ignore_years_and_resolutions(self):
        self.assertIsNone(parse_episode("1917 (2019)"))
        self.assertIsNone(parse_episode("Film 2049 Edition (2017)"))
        self.assertIsNone(parse_episode("Some Movie - 1080p"))
        self.assertIsNone(parse_episode("Some Movie - 2 (2001)"))
        self.assertEqual(parse_episode("Show.1x04.Title.720p")["episode"], 4)
        self.assertEqual(parse_season_folder("Season 02"), {"show_title": None, "year": None, "season": 2, "bare": True})
        self.assertEqual(parse_season_folder("Specials")["season"], 0)
        self.assertEqual(parse_season_folder("Example Show S01 1080p BDRip")["show_title"], "Example Show")

    def test_lone_movie_with_episode_in_title_inside_year_folder_stays_movie(self):
        touch(self.root, "Space Saga", "Space Saga Episode 1 (1999)", "Space Saga Episode 1.mkv")
        touch(self.root, "Space Saga", "Space Saga Episode 2 (2002)", "Space Saga Episode 2.mkv")
        movies, _, _ = scan_library([self.root])
        self.assertEqual(group_series(movies), [])
        self.assertEqual([m.media_type for m in movies], ["movie", "movie"])


class ProbeTest(unittest.TestCase):
    def test_subtitle_streams_are_listed_with_language_and_flags(self):
        out = json.dumps({"streams": [
            {"codec_type": "video", "codec_name": "h264"},
            {"codec_type": "subtitle", "codec_name": "subrip", "tags": {"language": "eng"},
             "disposition": {"forced": 0, "hearing_impaired": 1}},
            {"codec_type": "subtitle", "codec_name": "hdmv_pgs_subtitle"},
        ], "format": {"duration": "60.0"}})
        with mock.patch.object(library.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, out, "")):
            info = probe("/videos/film.mkv")
        self.assertEqual(info["subtitles"], [
            {"codec": "subrip", "lang": "eng", "title": None, "forced": False, "sdh": True},
            {"codec": "hdmv_pgs_subtitle", "lang": None, "title": None, "forced": False, "sdh": False},
        ])


if __name__ == "__main__":
    unittest.main()
