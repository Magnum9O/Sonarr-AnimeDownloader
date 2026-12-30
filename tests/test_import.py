import itertools
import os
import pathlib
import shutil
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from tests.test_new_parts import Downloader

VIDEO = b"x" * 1000


class FakeSonarr:
	"""Esegue i comandi in due passi, come Sonarr: tra l'invio e la fine possono succedere altre cose."""

	def __init__(self, folder, *, blind_scans=0, rename_status="completed", lost_answers=0):
		self.lost_answers = lost_answers
		self.folder, self.blind_scans, self.rename_status = folder, blind_scans, rename_status
		self.files, self.commands, self.ids = {}, {}, itertools.count(1)
		self.running, self.overlaps, self.renamed, self.sizes = 0, 0, [], []
		self.lock = threading.Lock()

	def response(self, data):
		return Mock(json=Mock(return_value=dict(data)), raise_for_status=Mock())

	def queue(self):
		return self.response({"records": []})

	def start(self, name, action):
		with self.lock:
			if self.running: self.overlaps += 1
			self.running += 1
			command = {"id": next(self.ids), "name": name, "status": "queued"}
			self.commands[command["id"]] = (command, action)
			return self.response(command)

	def command(self, command_id):
		with self.lock:
			command, action = self.commands[command_id]
			if command["status"] == "queued": command["status"] = "started"
			elif command["status"] == "started":
				command["status"] = action()
				self.running -= 1
				if command["name"] == "RenameFiles" and self.lost_answers:
					self.lost_answers -= 1
					raise TimeoutError("risposta persa")
			return self.response(command)

	def commandRescanSeries(self, serie_id):
		def scan():
			if self.blind_scans:
				self.blind_scans -= 1
				return "completed"
			for x in self.folder.glob("Serie - S1E*.mp4"):
				number = int(x.stem.split("E")[-1])
				self.files[number] = {"id": number, "relativePath": x.name}
				self.sizes.append(x.stat().st_size)
			return "completed"
		return self.start("RescanSeries", scan)

	def commandRenameFiles(self, serie_id, files):
		def rename():
			if self.rename_status == "completed":
				for x in files:
					self.folder.joinpath(self.files[x]["relativePath"]).rename(self.folder.joinpath(f"{x}.mp4"))
					self.files[x]["relativePath"] = f"Season 1/{x}.mp4"
					self.renamed.append(x)
			return self.rename_status
		return self.start("RenameFiles", rename)

	def episode(self, episode_id):
		data = {"id": episode_id}
		if episode_id in self.files: data["episodeFile"] = self.files[episode_id]
		return self.response(data)


class FakeEpisode:
	def __init__(self, number): self.number = str(number)

	def download(self, title, folder, hook=None):
		folder.joinpath(f"{title}.mp4").write_bytes(VIDEO)
		return f"{title}.mp4"


class TestImport(unittest.TestCase):
	def setUp(self):
		tmp = tempfile.TemporaryDirectory()
		self.addCleanup(tmp.cleanup)
		# Percorsi relativi: quelli assoluti di Windows vengono convertiti per il container
		self.addCleanup(os.chdir, os.getcwd())
		os.chdir(tmp.name)
		self.downloads = pathlib.Path("downloads")
		self.library = pathlib.Path("library")
		self.downloads.mkdir()
		self.connections = Mock()

		sleep = patch("src.components.backend.core.Downloader.time.sleep")
		sleep.start()
		self.addCleanup(sleep.stop)

	def run_download(self, count=1, rename=True, **kwargs):
		sonarr = FakeSonarr(self.library, **kwargs)
		settings = {"MaxConcurrentDownloads": 5, "MoveEp": True, "RenameEp": rename}
		downloader = Downloader(settings, sonarr, self.connections, self.downloads)
		page = Mock(getEpisodes=lambda: [FakeEpisode(x) for x in range(1, count + 1)])
		with patch("src.components.backend.core.Downloader.aw.Anime", return_value=page):
			downloader.download([{"id": 1, "title": "Serie", "path": str(self.library), "seasons": [{
				"number": 1, "urls": ["/p"],
				"episodes": [{"id": x, "seasonNumber": 1, "episodeNumber": x, "title": ""} for x in range(1, count + 1)]
			}]}])
		return sonarr

	def test_file_is_renamed_after_the_scan(self):
		sonarr = self.run_download()
		self.assertEqual(sonarr.renamed, [1])
		self.assertEqual([x.name for x in self.library.iterdir()], ["1.mp4"])
		self.assertEqual(list(self.downloads.iterdir()), [])

	def test_scan_is_repeated_when_it_misses_the_file(self):
		self.assertEqual(self.run_download(blind_scans=2).renamed, [1])

	def test_lost_answer_after_rename_is_not_an_error(self):
		with self.assertNoLogs("mylogger", "ERROR"):
			self.assertEqual(self.run_download(lost_answers=1).renamed, [1])

	def test_parallel_downloads_never_overlap_commands(self):
		sonarr = self.run_download(count=8)
		self.assertEqual(sorted(sonarr.renamed), list(range(1, 9)))
		self.assertEqual(sonarr.overlaps, 0)

	def test_partial_copy_is_never_visible_to_sonarr(self):
		def slow_move(src, dst):
			# Una scansione a metà copia non deve trovare nessun video
			pathlib.Path(dst).write_bytes(VIDEO[:10])
			self.assertEqual(list(self.library.glob("*.mp4")), [])
			return shutil.copyfile(src, dst) and pathlib.Path(src).unlink()

		with patch("src.components.backend.core.Downloader.shutil.move", slow_move):
			sonarr = self.run_download()
		self.assertEqual((sonarr.renamed, set(sonarr.sizes)), ([1], {len(VIDEO)}))

	def test_failed_copy_keeps_the_download(self):
		def broken_move(src, dst):
			pathlib.Path(dst).write_bytes(VIDEO[:10])
			raise OSError("disco pieno")

		with patch("src.components.backend.core.Downloader.shutil.move", broken_move):
			self.run_download()
		self.assertEqual(list(self.library.iterdir()), [])
		self.assertEqual(len(list(self.downloads.iterdir())), 1)

	def test_failed_rename_still_notifies(self):
		for options in ({"rename_status": "failed"}, {"blind_scans": 99}):
			with self.subTest(options):
				self.connections.reset_mock()
				self.assertEqual(self.run_download(**options).renamed, [])
				self.connections.send.assert_called_once()

	def test_rename_disabled_only_scans(self):
		sonarr = self.run_download(rename=False)
		self.assertEqual([x[0]["name"] for x in sonarr.commands.values()], ["RescanSeries"])


if __name__ == "__main__":
	unittest.main()
