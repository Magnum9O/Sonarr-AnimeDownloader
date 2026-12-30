from ..database import Settings
from ..connection import ConnectionsManager, Sonarr
from .Constant import LOGGER
from ..utility import ColoredString as cs

import httpx, re, pathlib, threading, time
import shutil, tenacity
import animeworld as aw
from copy import deepcopy
from functools import reduce
from typing import Callable, Any, List
from concurrent.futures import ThreadPoolExecutor, as_completed


class Downloader:
	"""Gestisce il corretto download degli episodi."""

	def __init__(self, settings:Settings, sonarr:Sonarr, connections:ConnectionsManager, folder:pathlib.Path, findNewParts:Callable[[dict, dict, List[aw.Anime]], List[aw.Anime]]=lambda *args: []):
		"""
		Args:
		  settings: Impostazioni
		  sonarr: collegamento con Sonarr
		  connections: collegamento con le Connections
		  folder: la cartella di download
		  findNewParts: funzione che cerca le parti di una stagione non ancora presenti in tabella
		"""

		self.settings = settings
		self.sonarr = sonarr
		self.connections = connections
		self.folder = folder
		self.findNewParts = findNewParts
		self.log = LOGGER
		self.hook = lambda x:None
		self.import_lock = threading.Lock()

	def connectHook(self, hook:Callable[[dict[str,Any]], None]):
		"""
		Collega la funzione di hook che verrà richiamata svariate volte durante il download per monitorarne il progresso.
		Un eventuale errore sollevato dall'hook viene loggato ma non interrompe mai il download in corso
		(l'hook viene invocato dalla libreria animeworld nel mezzo della scrittura del file, quindi
		un'eccezione qui impedirebbe alla libreria di completare e restituire correttamente il file scaricato).

		Args:
		  hook: funzione da richiamare durante il download
		"""
		def safe_hook(data:dict[str,Any]) -> None:
			try:
				hook(data)
			except Exception as e:
				self.log.debug(f"Errore nell'hook di download (ignorato): {e}")

		self.hook = safe_hook

	def download(self, series:List[dict]):
		"""
		Scarica gli episodi mancanti di tutte le serie fornite.
		Il numero massimo di download eseguiti in parallelo è definito dall'impostazione 'MaxConcurrentDownloads'.

		Args:
		  series: lista di dizionari con le informazioni delle serie
		"""

		max_workers = max(1, int(self.settings["MaxConcurrentDownloads"]))
		queued_ids = self.__getQueuedEpisodeIds()

		with ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="Downloader") as executor:
			futures = []

			for serie in series:
				for season in serie["seasons"]:
					try:
						self.log.info(f"🔎 Ricerca serie '{serie['title']}' stagione {season['number']}.")

						tmp = [aw.Anime(link=x) for x in season["urls"]]

						episodes_str = ", ".join([str(x["episodeNumber"]) for x in season["episodes"]])
						self.log.info(f"🔎 Ricerca episodio {episodes_str}.")

						episodi:List[aw.Episodio] = reduce(self.flattenEpisodes,[x.getEpisodes() for x in tmp], [])

						# Il numero dell'episodio dipende dal formato della serie (assoluto o normale)
						key = 'absoluteEpisodeNumber' if season["number"] == 'absolute' else 'episodeNumber'

						available = {x.number for x in episodi}
						if any(x["id"] not in queued_ids and str(x[key]) not in available for x in season["episodes"]):
							# Potrebbe essere uscita una nuova parte della stagione
							try:
								for page in self.findNewParts(serie, season, tmp):
									episodi = self.flattenEpisodes(episodi, page.getEpisodes())
							except Exception as e:
								self.log.warning(f"⚠️ Ricerca di nuove parti della stagione non riuscita: {e}")

						for episode in season["episodes"]:
							self.log.info("")
							self.log.info(f"⚙️ Verifica se l'episodio S{episode['seasonNumber']}E{episode['episodeNumber']} di '{serie['title']}' è disponibile.")

							# Controllo se è in download su Sonarr
							if episode['id'] in queued_ids:
								self.log.info("🔒 L'episodio è già in download su Sonarr.")
								continue

							episodio = next((x for x in episodi if x.number == str(episode[key])), None)

							if not episodio:
								self.log.info("✖️ L'episodio NON è ancora disponibile su AnimeWorld.")
								continue

							self.log.info("✔️ L'episodio è disponibile, messo in coda per il download.")

							futures.append(executor.submit(self.__downloadEpisode, serie, episode, episodio))

					except aw.AnimeNotAvailable as e:
						self.log.info(f'⚠️ {e}')
					except (aw.ServerNotSupported, aw.Error404) as e:
						self.log.warning(cs.yellow(f"🆆🅰🆁🅽🅸🅽🅶: {e}"))

			for future in as_completed(futures):
				try:
					future.result()
				except aw.AnimeNotAvailable as e:
					self.log.info(f'⚠️ {e}')
				except (aw.ServerNotSupported, aw.Error404) as e:
					self.log.warning(cs.yellow(f"🆆🅰🆁🅽🅸🅽🅶: {e}"))
				except Exception as e:
					self.log.error(f"✖️ Errore imprevisto durante il download: {e}")

	def __downloadEpisode(self, serie:dict, episode:dict, episodio:'aw.Episodio') -> None:
		"""
		Scarica un singolo episodio e ne gestisce lo spostamento, la rinomina e la notifica.
		Pensato per essere eseguito in un thread del pool di download.

		Args:
		  serie: la serie a cui appartiene l'episodio
		  episode: l'episodio da scaricare
		  episodio: l'oggetto animeworld da cui scaricare l'episodio
		"""

		title = f'{serie["title"]} - S{episode["seasonNumber"]}E{episode["episodeNumber"]}'

		self.log.warning(f"⏳ Download episodio {title}.")
		file = episodio.download(title, self.folder, hook=self.hook)

		if not file:
			self.log.warning(f"⚠️ Errore in fase di download di {title}.")
			return

		# L'evento 'finished' della libreria non include il filename, quindi non basta a
		# far sparire la scheda di progresso corretta nell'interfaccia: ne inviamo uno noi.
		self.hook({"filename": file, "percentage": 1, "status": "finished"})

		file = self.folder.joinpath(file)

		self.log.info(f"✔️ Download completato: {title}.")

		if self.settings["MoveEp"]:
			# Se l'episodio deve essere spostato

			destination = pathlib.Path(serie["path"])
			self.log.warning(f"⏳ Spostamento episodio {title} in {destination}.")
			file = self.__moveFile(file, destination)

			self.log.info(f"✔️ Episodio {title} spostato.")
			# Dopo aver spostato il file faccio scansionare a Sonarr la serie per trovarlo
			self.log.info(f"⏳ Aggiornamento serie '{serie['title']}'.")
			if not self.settings["RenameEp"]:
				self.sonarr.commandRescanSeries(serie['id'])
			else:
				# Se l'episodio deve essere rinominato
				self.log.info(f"⏳ Rinominando l'episodio {title}.")

				try:
					# Un episodio alla volta: una scansione avviata da un altro download
					# durante la rinomina lascerebbe a Sonarr il vecchio nome del file
					with self.import_lock:
						self.__renameFile(episode['id'], serie['id'], file)
					self.log.info(f"✔️ Episodio {title} rinominato.")
				except Exception as e:
					# L'episodio è comunque al suo posto
					self.log.error(f"✖️ Rinomina dell'episodio {title} non riuscita: {e}")

		# Invio una notifica tramite Connections
		self.log.info(f'✉️ Inviando il messaggio tramite Connections per {title}.')
		self.connections.send(f"*Episode Downloaded*\n{serie['title']} - {episode['seasonNumber']}x{episode['episodeNumber']} - {episode['title']}")

	def flattenEpisodes(self, base:list[aw.Episodio], elem:list[aw.Episodio]) -> list[aw.Episodio]:
		"""
		Linearizza la lista di episodi che appartengono a più pagine Animeworld e corregge eventuali problemi.

		Args:
			base: lista contenente il risultato della riduzione
			elem: lista di episodi da aggiungere alla base
		"""

		# numero da aggiungere per rendere consecutivi gli episodi di varie stagioni
		limit = 0 if len(base) == 0 else int(base[-1].number)

		for ep in elem:
			if re.search(r'^\d+$', ep.number) is not None: 
				# Se è un episodio intero
				ep.number = str(int(ep.number) + limit)
				base.append(ep)

			elif re.search(r'^\d+\.\d+$', ep.number) is not None: 
				# Se è un episodio fratto
				# lo salta perchè sicuramente uno speciale
				continue 

			elif re.search(r'^\d+-\d+$', ep.number) is not None:
				# Se è un pisodio doppio
				# Duplica l'episodio
				ep_cpy = deepcopy(ep)   

				ep.number = str(int(ep.number.split('-')[0]) + limit)
				ep_cpy.number = str(int(ep.number.split('-')[1]) + limit)

				base.extend([ep,ep_cpy])

		return base
	
	def __getQueuedEpisodeIds(self) -> set:
		"""
		Ottiene gli id di tutti gli episodi già in download su Sonarr.

		Returns:
		  L'insieme degli id degli episodi in coda su Sonarr.
		"""

		res = self.sonarr.queue()
		res.raise_for_status()
		records = res.json()["records"]

		return {record["episodeId"] for record in records}
	
	def __moveFile(self, src:pathlib.Path, dst:pathlib.Path) -> pathlib.Path:
		"""
		Sposta il file da src a dst.

		Args:
		  src: file da spostare
		  dst: cartella di destinazione
		
		Returns:
		  La path che punta al file spostato.
		"""

		if not src.is_file():
			raise FileNotFoundError(src)

		# Controllo se la cartella di destinazione non sia una cartella windows
		if re.match(r"\w:", str(dst)):
			dst = pathlib.PureWindowsPath(dst).as_posix()
			dst = pathlib.PosixPath(re.sub(r"\w:","",dst))
		
		if not dst.is_dir():
			# Se la cartella non esiste viene creata
			# (exist_ok=True evita errori se un altro download parallelo l'ha già creata)
			dst.mkdir(parents=True, exist_ok=True)
			self.log.warning(f'⚠️ La cartella {dst} è stata creata.')

		dst = dst.joinpath(src.name)

		# Tra dischi diversi il file viene copiato: finchè non è completo gli lascio un'estensione
		# che Sonarr ignora, altrimenti una scansione lo registrerebbe a metà
		tmp = dst.with_name(f"{dst.name}.part")
		try:
			shutil.move(src, tmp)
			tmp.replace(dst)
		except Exception:
			# Se il file originale c'è ancora la copia parziale non serve
			if src.is_file(): tmp.unlink(missing_ok=True)
			raise
		return dst
	
	@tenacity.retry(reraise=True, stop=tenacity.stop_after_attempt(3), wait=tenacity.wait_fixed(2))
	def __renameFile(self, episode_id:int, serie_id:int, file:pathlib.Path) -> None:
		"""
		Fa scansionare la serie a Sonarr e poi rinomina il file seguendo la formattazione definita su Sonarr.

		Args:
		  episode_id: id_episodio su Sonarr
		  serie_id: id della serie su Sonarr
		  file: il file da rinominare
		"""

		self.__waitCommand(self.sonarr.commandRescanSeries(serie_id))

		res = self.sonarr.episode(episode_id)
		res.raise_for_status()
		res = res.json()

		if "episodeFile" not in res: raise Exception("Episodio Non trovato")

		current_name = re.split(r"[\\/]", res["episodeFile"]["relativePath"])[-1]
		if current_name != file.name:
			# Già rinominato da un tentativo precedente di cui si è persa la risposta
			if not file.exists(): return
			# La scansione potrebbe essere iniziata prima dell'arrivo del file
			raise Exception(f"Sonarr associa all'episodio un altro file ({current_name})")

		file_id = res["episodeFile"]["id"]
		self.__waitCommand(self.sonarr.commandRenameFiles(serie_id,[file_id]))

	def __waitCommand(self, res:httpx.Response, timeout:int=300) -> None:
		"""
		Aspetta che Sonarr abbia terminato un comando.

		Args:
		  res: risposta di Sonarr all'invio del comando
		  timeout: tempo massimo di attesa in secondi
		"""

		res.raise_for_status()
		command = res.json()
		limit = time.monotonic() + timeout

		while command["status"] in ("queued", "started"):
			if time.monotonic() > limit: raise TimeoutError(f"Sonarr non ha terminato il comando {command['name']}")
			time.sleep(1)
			res = self.sonarr.command(command["id"])
			res.raise_for_status()
			command = res.json()

		if command["status"] != "completed": raise Exception(f"Comando {command['name']} di Sonarr non riuscito ({command['status']})")

