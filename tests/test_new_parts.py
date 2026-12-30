import json
import pathlib
import sys
import tempfile
import types
import unittest
from unittest.mock import Mock

ROOT = pathlib.Path(__file__).resolve().parents[1]


class AnimeNotAvailable(Exception): pass
class Error404(Exception): pass
class ServerNotSupported(Exception): pass


class FakeAnime:
	"""Pagina di AnimeWorld: SITE associa ad ogni url (ID MyAnimeList, numeri degli episodi, stato)."""
	SITE = {}

	def __init__(self, link):
		self.link = link
		self.mal_id, self.numbers, self.state = self.SITE[link]
		self.html = f'<a id="mal-button" href="https://myanimelist.net/anime/{self.mal_id}" target="_blank">'.encode()

	def getEpisodes(self):
		if not self.numbers: raise AnimeNotAvailable(self.link)
		return [FakeEpisode(self.link, x) for x in self.numbers]

	def getInfo(self):
		return {"Stato": self.state}


class FakeEpisode:
	downloaded = []

	def __init__(self, link, number):
		self.link, self.original, self.number = link, str(number), str(number)

	def download(self, title, folder, hook=None):
		self.downloaded.append((title, self.link, self.original))
		return None


def retry(function):
	"""Come nel Downloader: tre tentativi, ma senza attese."""
	def wrapper(*args):
		for attempt in range(3):
			try: return function(*args)
			except Exception:
				if attempt == 2: raise
	return wrapper


def load():
	"""Importa i moduli del backend senza le librerie esterne, che non servono a questi test."""
	aw = types.ModuleType("animeworld")
	aw.Anime, aw.Episodio = FakeAnime, FakeEpisode
	aw.AnimeNotAvailable, aw.Error404, aw.ServerNotSupported = AnimeNotAvailable, Error404, ServerNotSupported
	aw.find = Mock()
	tenacity = Mock()
	tenacity.retry = lambda **kw: retry
	sys.modules.update({"animeworld": aw, "httpx": Mock(), "tenacity": tenacity})

	for name in ["src", "src.components", "src.components.backend", "src.components.backend.core"]:
		module = types.ModuleType(name)
		module.__path__ = [str(ROOT.joinpath(*name.split(".")))]
		sys.modules[name] = module

	from src.components.backend.core.Downloader import Downloader
	from src.components.backend.core.Processor import Processor
	from src.components.backend.connection import ExternalDB
	from src.components.backend.database import Table
	return aw, Downloader, Processor, ExternalDB, Table


aw, Downloader, Processor, ExternalDB, Table = load()

P1, P1_ITA, P2, P3 = "/p1", "/p1-ita", "/p2", "/p3"


class TestNewParts(unittest.TestCase):
	def setUp(self):
		FakeEpisode.downloaded = []
		FakeAnime.SITE = {
			P1: (10, range(1, 13), "Finito"),
			P1_ITA: (10, range(1, 13), "Finito"),
			P2: (20, range(1, 13), "Finito"),
			P3: (30, range(1, 14), "Finito"),
		}
		# Risultati della ricerca su AnimeWorld
		self.found = {P1: 2024, P2: 2025, P3: 2026}
		self.expected = [30, 10, 20]
		aw.find = Mock(side_effect=lambda title: [
			{"name": f"Serie {url}", "link": url, "malId": FakeAnime.SITE[url][0], "language": "jp", "year": str(year), "season": "winter"}
			for url, year in reversed(self.found.items())
		])

	def run_download(self, urls, episodes, *, autobind=True, queued=(), number=1, absolute=False):
		tmp = tempfile.TemporaryDirectory()
		self.addCleanup(tmp.cleanup)
		db = pathlib.Path(tmp.name).joinpath("table.json")
		db.write_text(json.dumps([{"title": "Serie", "absolute": absolute, "seasons": {str(number): urls}}]))

		settings = {"AutoBind": autobind, "MaxConcurrentDownloads": 1, "MoveEp": False, "RenameEp": False}
		external = ExternalDB()
		external._data = [{"tvdb_id": 1, "mal_id": x, "type": "TV", "season": {"tvdb": 1}} for x in self.expected]
		sonarr = Mock()
		sonarr.queue.return_value.json.return_value = {"records": [{"episodeId": x} for x in queued]}
		sonarr.serie.return_value.json.return_value = {"alternateTitles": None}

		processor = Processor(sonarr, settings=settings, tags=Mock(), table=Table(db), external=external)
		downloader = Downloader(settings, sonarr, Mock(), pathlib.Path(tmp.name), findNewParts=processor.findNewParts)
		downloader.download([{"id": 1, "title": "Serie", "tvdbId": 1, "path": "", "seasons": [{
			"number": number, "urls": list(urls),
			"episodes": [{"id": x, "seasonNumber": 1, "episodeNumber": x, "absoluteEpisodeNumber": x, "title": ""} for x in episodes]
		}]}])
		return json.loads(db.read_text())[0]["seasons"][str(number)], [(x[1], x[2]) for x in FakeEpisode.downloaded]

	def test_new_part_is_added_and_downloaded(self):
		urls, episodes = self.run_download([P1, P2], [31, 37])
		self.assertEqual(urls, [P1, P2, P3])
		self.assertEqual(episodes, [(P3, "7"), (P3, "13")])

	def test_more_parts_are_added_in_order(self):
		urls, episodes = self.run_download([P1], [13, 25])
		self.assertEqual(urls, [P1, P2, P3])
		self.assertEqual(episodes, [(P2, "1"), (P3, "1")])

	def test_same_part_in_another_language_is_not_duplicated(self):
		urls, episodes = self.run_download([P1_ITA, P2], [25])
		self.assertEqual(urls, [P1_ITA, P2, P3])
		self.assertEqual(episodes, [(P3, "1")])

	def test_no_search_when_episodes_are_available(self):
		urls, episodes = self.run_download([P1], [12])
		self.assertEqual((urls, episodes), ([P1], [(P1, "12")]))
		aw.find.assert_not_called()

	def test_no_search_when_missing_episode_is_queued(self):
		self.run_download([P1], [13], queued=[13])
		aw.find.assert_not_called()

	def test_no_search_when_table_is_complete(self):
		urls, _ = self.run_download([P1, P2, P3], [40])
		self.assertEqual(urls, [P1, P2, P3])
		aw.find.assert_not_called()

	def test_autobind_off(self):
		urls, _ = self.run_download([P1], [13], autobind=False)
		self.assertEqual(urls, [P1])

	def test_absolute_series_is_untouched(self):
		urls, _ = self.run_download([P1], [13], number="absolute", absolute=True)
		self.assertEqual(urls, [P1])

	def test_page_of_another_season_is_untouched(self):
		self.expected = [20, 30]
		urls, _ = self.run_download([P1], [13])
		self.assertEqual(urls, [P1])

	def test_ongoing_part_blocks_the_next_one(self):
		FakeAnime.SITE[P1] = (10, range(1, 8), "In corso")
		urls, _ = self.run_download([P1], [8])
		self.assertEqual(urls, [P1])
		aw.find.assert_not_called()

	def test_part_without_episodes_is_not_added(self):
		FakeAnime.SITE[P2] = (20, [], "Non rilasciato")
		urls, episodes = self.run_download([P1], [12, 13])
		self.assertEqual((urls, episodes), ([P1], [(P1, "12")]))

	def test_gap_between_parts_is_not_filled(self):
		del self.found[P2]
		urls, _ = self.run_download([P1], [13])
		self.assertEqual(urls, [P1])

	def test_missing_first_part_is_untouched(self):
		urls, _ = self.run_download([P2], [13])
		self.assertEqual(urls, [P2])

	def test_part_with_continued_numbering_is_not_added(self):
		FakeAnime.SITE[P2] = (20, range(13, 25), "Finito")
		urls, _ = self.run_download([P1], [13])
		self.assertEqual(urls, [P1])

	def test_search_failure_does_not_stop_downloads(self):
		aw.find.side_effect = RuntimeError("sito non raggiungibile")
		urls, episodes = self.run_download([P1], [12, 13])
		self.assertEqual((urls, episodes), ([P1], [(P1, "12")]))


if __name__ == "__main__":
	unittest.main()
