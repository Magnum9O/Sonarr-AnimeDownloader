from .Constant import LOGGER
from ..connection import Sonarr, ExternalDB
from ..database import *

import re
import animeworld as aw
from typing import Iterable, List, Optional
from functools import reduce
from itertools import count

class Processor:
	"""Processa i dati che provengono da Sonarr"""

	def __init__(self, sonarr:Sonarr, *, settings:Settings, tags:Tags, table:Table, external:ExternalDB):
		self.sonarr = sonarr
		self.settings = settings
		self.tags = tags
		self.table = table
		self.external = external
		self.log = LOGGER
	
	def getData(self) -> list:
		"""Restituisce i dati elaborati."""

		# Raccolgo tutti gli episodi
		missing:Iterable = self.getAllMissing()

		# Rimuovo le serie, stagioni non validi
		missing = filter(self.__filter, missing)

		# Aggiorno il database esterno
		self.external.sync()

		# Collego gli url per il download e rimuovo le stagioni che non fanno match
		missing = filter(self.__bindUrl, missing)
		
		# Riodino le stagioni e gli episodi di ciascuna serie
		missing = list(map(self.__sortSerie, missing))

		return missing

	def getAllMissing(self) -> list:
		"""
		Ottiene tutta la lista di episodi formattati.
		
		Returns:
		  La lista di episodi mancanti.
		"""

		missing = []

		for page in count(1):
			res = self.sonarr.wantedMissing(page=page)
			res.raise_for_status()
			data = res.json()

			if len(data["records"]) == 0: break

			missing.extend(data['records'])

		# Riduco le informazioni a solo quelle indispensabili
		missing = reduce(self.__reduce, missing, [])

		return missing

	### FUNCTIONS ###

	def __sortSerie(self, elem:dict) -> dict:
		"""
		Riordina le stagione e gli episodi di una serie.

		Args:
		  elem: serie da ordinare.
		
		Returns:
		  La serie ordinata
		"""

		# Ordino le stagioni
		elem["seasons"].sort(key=lambda x: x["number"])

		for season in elem["seasons"]:
			# ordino gli episodi
			season["episodes"].sort(key=lambda x: (x['seasonNumber'], x['episodeNumber']))

		return elem


	def __filter(self, elem:dict) -> bool:
		"""
		Filtra le serie e stagioni non valide.

		Args:
		  elem: serie da filtrare.
		
		Returns:
		  True da prendere / False da scartare
		"""

		# Controllo che sia effettivamente un anime
		if elem["type"] != 'anime': 
			self.log.debug(f"❌ Serie '{elem['title']}' scartata perchè non è di tipo anime.")
			return False

		# Controllo i tag
		active_tags:List[int] = [x['id'] for x in self.tags if self.tags.isActive(x['id'])]
		serie_tags:List[int] = [x for x in elem["tags"] if x in active_tags]
		if any(serie_tags) and self.settings["TagsMode"] == "BLACKLIST":
			self.log.debug(f"❌ Serie '{elem['title']}' scartata perchè ha uno dei tag [{', '.join([self.tags[x]['name'] for x in serie_tags])}].")
			return False
		if not any(serie_tags) and self.settings["TagsMode"] == "WHITELIST":
			self.log.debug(f"❌ Serie '{elem['title']}' scartata perchè non ha nessuno dei tag [{', '.join([self.tags[x]['name'] for x in active_tags])}].")
			return False

		def filterSeason(season:dict) -> bool:
			"""Filtra le stagioni."""
			# Controllo che non siano episodi speciali
			if season["number"] == 0:
				self.log.debug(f"❌ Stagione {season['number']} della serie '{elem['title']}' scartata perchè contiene episodi speciali.")
				return False

			return True

		# Filtro le stagioni non valide
		elem["seasons"] = list(filter(filterSeason,elem["seasons"]))

		# Controllo che la serie contenga delle stagioni
		if len(elem["seasons"]) == 0: return False

		return True

	def __reduce(self, base:list, elem:dict):
		"""
		Riduce le informazioni della lista di episodi in informazioni essenziali.

		Args:
		  base: lista contenente il risultato della riduzione
		  elem: elemento da aggiungere alla base
		"""
		
		# Controllo se è presentè già la serie
		serie = self.__extractSerie(elem)
		for s in base:
			if s["id"] == serie["id"]:
				# Se esiste la salvo
				serie = s
				break
		else:
			# altrimenti l'aggiungo
			base.append(serie)
			serie["seasons"] = []
		
		# Controllo se è già presente la stagione
		season = self.__extractSeason(elem)
		for s in serie["seasons"]:
			if s["number"] == season["number"]:
				# Se esiste la salvo
				season = s
				break
		else:
			# altrimenti l'aggiungo
			serie["seasons"].append(season)
			season["urls"] = []
			season["episodes"] = []

		# Aggiungo l'episodio
		episode = self.__extractEpisode(elem)
		season["episodes"].append(episode)

		return base
	
	def __bindUrl(self, elem:dict) -> bool:
		"""
		Collega l'url di download a tutte le stagioni contenute nella serie in elem, se non trova nulla rimuove la stagione.

		Args:
		  elem: serie che contiene le stagioni a cui verranno aggiunti gli url di download

		Returns:
		  True da prendere / False da scartare
		"""

		table_entry = None
		title = elem["title"]
		if title not in self.table: 
			if not self.settings["AutoBind"]:
				# Se non è attiva la ricerca automatica provo a trovare dei url
				self.log.debug(f"❌ Serie '{title}' scartata perchè non è presente nella TABELLA DI CONVERSIONE.")
				return False
		else:
			table_entry = self.table[title]

			if table_entry["absolute"]:
				# Se la serie è in formato 'absolute'
				elem = self.__convertToAbsolute(elem)

		def filterSeason(season:dict) -> bool:
			"""Filtra le stagioni."""
			season_number = str(season["number"])
			if table_entry and season_number in table_entry["seasons"]:
				# Se la stagione è presente nella tabella
				if len(table_entry["seasons"][season_number]) == 0:
					# Se non sono presenti dei url
					self.log.debug(f"❌ Stagione {season['number']} della serie '{title}' scartata per mancanza di url.")
					return False
				else:
					season["urls"].extend(list(table_entry["seasons"][season_number]))
					return True
			else:
				# Se la stagione NON è presente in tabella
				self.log.debug(f"❌ Stagione {season['number']} della serie '{title}' non è presente nella TABELLA DI CONVERSIONE.")
				if not self.settings["AutoBind"]:
					return False
				else:
					# Se è attiva la ricerca automatica provo a trovare dei url
					if season['number'] == 'absolute':
						# Se la stagione è di tipo absolute
						self.log.debug(f"⛔ La ricerca automatica degli url di download è incompatibile con le serie ad ordinamento assoluto.")
						return False
					else:
						if not elem["tvdbId"]:
							# Se l'id non esiste tra le informazioni in mio possesso
							self.log.debug(f'⛔ Non è possibile avviare la ricerca automatica perchè la serie \'{title}\' non ha l\'ID di TVDB.')
							return False
						else:
							res = self.__searchParts(elem, season["number"])
							if res is None:
								# non ho trovato nulla
								self.log.debug(f"🔴 Ricerca automatica url per la stagione {season['number']} della serie '{elem['title']}': nessun risultato trovato.")
								return False

							# res è una lista di dizionari con 'name' e 'url'
							urls = [r["url"] for r in res]
							names = [r["name"] for r in res]
							
							if len(urls) == 1:
								self.log.warning(f"🟢 Ricerca automatica url per la stagione {season['number']} della serie '{elem['title']}': {urls[0]}")
							else:
								self.log.warning(f"🟢 Ricerca automatica url per la stagione {season['number']} della serie '{elem['title']}': trovati {len(urls)} url (split cour)")
								for name, url in zip(names, urls):
									self.log.warning(f"   - {name}: {url}")
							
							# aggiungo tutti gli url trovati
							season["urls"].extend(urls)

							# Adesso devo aggiornare la tabella, aggiungendo gli url
							self.table.appendUrls(title, season['number'], urls)
							return True

		# Aggiungo gli url alle stagioni
		elem["seasons"] = list(filter(filterSeason, elem["seasons"]))

		# Se ha almeno una stagione la prendo altrimenti la lascio
		return len(elem["seasons"]) > 0
	
	def __getAlternativeTitles(self, seriesId:int, season_number:int) -> List[str]:
		"""Ottiene i titoli alternativi di una serie Sonarr"""
		# avrò bisogno di effettuare chiamata alla specifica serie Sonarr
		res = self.sonarr.serie(seriesId)
		res.raise_for_status()
		data = res.json()

		return [
			x['title']
			for x in data["alternateTitles"] or []
			if x.get('title') and (
				x.get("sceneSeasonNumber") in (-1, season_number)
				or x.get("seasonNumber") in (-1, season_number)
			)
		]

	def __searchParts(self, elem:dict, season_number:int) -> Optional[List[dict]]:
		"""
		Cerca su AnimeWorld tutte le parti di una stagione, provando anche i titoli alternativi.

		Args:
		  elem: serie a cui appartiene la stagione
		  season_number: numero della stagione

		Returns:
		  Le parti trovate in ordine cronologico, None se non trova nulla
		"""
		res = self.external.find(elem["title"], season_number, elem["tvdbId"])
		if res is not None: return res

		# Se non ho trovato nulla provo con i titoli alternativi
		for alt_title in self.__getAlternativeTitles(elem['id'], season_number):
			res = self.external.find(alt_title, season_number, elem["tvdbId"])
			if res is not None: return res

		return None

	def findNewParts(self, serie:dict, season:dict, pages:List[aw.Anime]) -> List[aw.Anime]:
		"""
		Cerca le parti di una stagione uscite dopo che questa è stata inserita nella TABELLA DI CONVERSIONE
		(split cour) e le aggiunge in coda agli url già presenti, che non vengono mai modificati.

		Gli episodi di più pagine vengono numerati di seguito, quindi una parte viene aggiunta solo se
		è certo che sia successiva a quelle già presenti: in caso di dubbio la tabella resta com'è.

		Args:
		  serie: la serie a cui appartiene la stagione
		  season: la stagione da completare
		  pages: le pagine di AnimeWorld già presenti in tabella, in ordine

		Returns:
		  Le pagine aggiunte, in ordine
		"""

		number = season["number"]
		if not self.settings["AutoBind"] or number == 'absolute' or not serie["tvdbId"]: return []

		# Riconosco le parti già presenti, in qualsiasi lingua siano, dal loro ID di MyAnimeList
		known = set()
		for page in pages:
			match = re.search(rb'id="mal-button"[^>]*myanimelist\.net/anime/(\d+)', page.html)
			if match is None: return []
			known.add(int(match.group(1)))

		expected = set(self.external.getMalIds(number, serie["tvdbId"]))
		if not known < expected: return []

		# Finchè l'ultima parte è in corso non può esserci la successiva
		if pages[-1].getInfo().get("Stato") == "In corso": return []

		parts = {}
		for part in self.__searchParts(serie, number) or []:
			parts.setdefault(part["malId"], part)

		# Le parti già presenti devono essere le prime in ordine cronologico
		ids = list(parts)
		if set(ids[:len(known)]) != known: return []

		added = []
		for mal_id in ids[len(known):]:
			# Se manca una parte precedente la numerazione sarebbe sbagliata
			if any(x < mal_id for x in expected - parts.keys()): break

			try:
				page = aw.Anime(link=parts[mal_id]["url"])
				episodes = page.getEpisodes()
			except (aw.AnimeNotAvailable, aw.Error404):
				# La pagina esiste già ma gli episodi non sono ancora usciti
				break

			# Se la numerazione non riparte da capo non può essere messa di seguito
			if len(episodes) == 0 or not re.match(r'[01](\D|$)', episodes[0].number): break

			self.table.appendUrls(serie["title"], number, [parts[mal_id]["url"]])
			self.log.warning(f"🟢 Trovata una nuova parte per la stagione {number} della serie '{serie['title']}': {parts[mal_id]['url']}")
			added.append(page)

			if page.getInfo().get("Stato") == "In corso": break

		return added

	def __convertToAbsolute(self, elem:dict) -> dict:
		"""
		Converte una serie normale in una con formato 'absolute', cioè con una sola stagione di nome absolute.
		Se ci sono degli episodi che non hanno la numerazione assoluta li scarta.

		Args:
		  elem: la serie da convertire.
		
		Returns:
		  La serie converita.
		"""
		absolute_season = elem["seasons"][0]
		absolute_season["number"] = 'absolute'

		def checkEpisode(episode:dict) -> bool:
			"""Controlla se un episodio ha la numerazione assoluta."""
			if not episode["absoluteEpisodeNumber"]:
				self.log.debug(f"❌ Episodio E{episode['episodeNumber']}S{episode['seasonNumber']} della serie '{elem['title']}' scartato per mancanza di numerazione assoluta.")
				return False
			return True

		for season in elem["seasons"][1:]:
			absolute_season["episodes"].extend(filter(checkEpisode, season["episodes"]))
		
		del elem["seasons"][1:]

		return elem

	### EXTRACTOR ###

	def __extractSerie(self, elem:dict) -> dict:
		"""
		Estrare da elem solo le informazioni importanti che riguardano la serie.

		Args:
		  elem: elemento da cui estrarre le informazioni.

		Returns:
		  Le informazioni estratte.
		"""

		return {
			"title": elem["series"]["title"],
			"path": elem["series"]["path"],
			"tvdbId": elem["series"]["tvdbId"] if "tvdbId" in elem["series"] else None,
			"tvRageId": elem["series"]["tvRageId"] if "tvRageId" in elem["series"] else None,
			"tvMazeId": elem["series"]["tvMazeId"] if "tvMazeId" in elem["series"] else None,
			"imdbId": elem["series"]["imdbId"] if "imdbId" in elem["series"] else None,
			"id": elem["series"]["id"],
			"type": elem["series"]["seriesType"],
			"tags": elem["series"]["tags"]
		}

	def __extractSeason(self, elem:dict) -> dict:
		"""
		Estrare da elem solo le informazioni importanti che riguardano la stagione.

		Args:
		  elem: elemento da cui estrarre le informazioni.

		Returns:
		  Le informazioni estratte.
		"""

		return {
			"number": elem["seasonNumber"]
		}
	
	def __extractEpisode(self, elem:dict) -> dict:
		"""
		Estrare da elem solo le informazioni importanti che riguardano l'episodio.

		Args:
		  elem: elemento da cui estrarre le informazioni.

		Returns:
		  Le informazioni estratte.
		"""

		return {
			"episodeNumber": elem["episodeNumber"],
			"seasonNumber": elem["seasonNumber"],
			"absoluteEpisodeNumber": elem["absoluteEpisodeNumber"] if "absoluteEpisodeNumber" in elem else None,
			"title": elem["title"],
			"id": elem["id"]
		}