"""Sync orchestration and list processing helpers."""

import difflib
import os
import re
import select
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple, Union
from urllib.parse import parse_qs, urlparse

import requests
from plexapi.server import PlexServer

from .clients import (
    CacheManager,
    PlexClient,
    TraktAuth,
    TraktClient,
    plex_account_fingerprint,
    read_first_episode,
)
from .config import get_plex_credentials, load_config
from .conflict_resolver import ConflictResolver
from .history_manager import WatchHistoryManager
from .interactive import (
    is_interactive,
    preview_changes,
    save_undo_snapshot,
)
from .log import logger
from .official_lists import OfficialListsService
from .performance import performance_monitor
from .resilience import SyncProgress, backup_manager, integrity_checker
from .run_status import record_run_failed, record_run_started, record_run_succeeded
from .settings import (
    LOG_FILE,
    SYNC_PROGRESS_FILE,
    TRAKT_CLIENT_ID,
    TRAKT_CLIENT_SECRET,
    TRAKTOR_LIST_SOURCE,
    TRAKTOR_MAX_MEMORY_MB,
    TRAKTOR_OFFICIAL_ENDPOINTS,
    TRAKTOR_OFFICIAL_LISTS_ENABLED,
    TRAKTOR_OFFICIAL_PERIOD,
    TRAKTOR_OFFICIAL_PERIODS,
    WATCH_SYNC_CONFLICT_RESOLUTION,
    WATCH_SYNC_DIRECTION,
)
from .utils import sanitize_terminal_text, write_text_atomic
from .watch_sync import WatchSyncEngine

# Personal list sources: what TRAKTOR_LIST_SOURCE picks besides the official lists.
# "liked" lists are other people's lists you liked; "own" lists are the ones your
# account created, which need OAuth just like liked lists (#26).
LIKED_LIST_SOURCES = ("liked", "both", "all")
OWN_LIST_SOURCES = ("own", "all")
PERSONAL_LIST_SOURCES = ("liked", "both", "own", "all")

# Constants for batch processing
DEFAULT_CHUNK_SIZE = 500  # Number of items to process per chunk for memory efficiency

# Constants for the missing-item suggestion engine
FUZZY_MATCH_THRESHOLD = 0.6  # Minimum similarity ratio for title matching
MAX_SUGGESTIONS = 3  # Maximum suggestions per missing item
YEAR_TOLERANCE = 1  # Year difference tolerance for matching
MAX_CANDIDATE_TITLES = 200  # Titles compared per missing item (issue #53)
TITLE_TRIGRAM_PAD = "$"  # Marks the start and end of a title for trigram indexing


def _title_trigrams(text: str) -> Set[str]:
    """Return the character trigrams of a title, padded so short titles work.

    Trigram overlap is the cheap prefilter that decides which library titles a
    missing item is compared against (issue #53).

    Args:
        text: Title to index or to look up

    Returns:
        Set of three-character slices of the padded, lowercased title
    """
    normalized = f"{TITLE_TRIGRAM_PAD}{text.strip().lower()}{TITLE_TRIGRAM_PAD}"
    if len(normalized) < 3:
        return {normalized}
    return {normalized[index : index + 3] for index in range(len(normalized) - 2)}


def _resolve_first_episode(plex: Any, show_item: Any) -> Tuple[Optional[Any], str]:
    """Resolve a show to its first episode, once per run when the client can.

    :class:`PlexClient` memoizes the answer per show, so a show that appears in
    five playlists costs one lookup instead of five (issue #54). A stand-in
    client without the memo still works, it just pays for every entry.

    Args:
        plex: Plex client, real or stand-in
        show_item: Plex show object

    Returns:
        ``(episode, label)`` on success or ``(None, reason)`` on failure
    """
    resolver = getattr(plex, "resolve_first_episode", None)
    if resolver is not None:
        return resolver(show_item)
    return read_first_episode(show_item)


def process_item_parallel(idx: int, item: Dict[str, Any], plex: Any) -> Dict[str, Any]:
    """Process a single item in parallel."""

    def build_result(
        success,
        title,
        year="",
        media_type="Unknown",
        imdb_id=None,
        tmdb_id=None,
        plex_item=None,
        reason="",
    ):
        result = {"success": success, "title": title, "year": year, "idx": idx}
        if success:
            result["item"] = plex_item
        else:
            result["type"] = media_type
            result["imdb_id"] = imdb_id
            result["tmdb_id"] = tmdb_id
            result["reason"] = reason
        return result

    def find_media_item(media, media_type):
        # Get original imdb_id and tmdb_id from media dict for preservation in results
        original_imdb_id = media.get("ids", {}).get("imdb", None)
        original_tmdb_id = media.get("ids", {}).get("tmdb", None)

        if original_imdb_id:
            plex_item = plex.find_item_by_cache(imdb_id=original_imdb_id, media_type=media_type)
            if plex_item:
                return plex_item, original_imdb_id, original_tmdb_id

        if original_tmdb_id:
            plex_item = plex.find_item_by_cache(tmdb_id=original_tmdb_id, media_type=media_type)
            if plex_item:
                return plex_item, original_imdb_id, original_tmdb_id

        return None, original_imdb_id, original_tmdb_id

    try:
        media_type = item.get("type", None)

        if media_type == "movie":
            movie = item.get("movie", {})
            title = movie.get("title", "Unknown")
            year = movie.get("year", "")
            plex_item, imdb_id, tmdb_id = find_media_item(movie, "movie")

            if plex_item:
                return build_result(True, title, year, plex_item=plex_item)

            return build_result(
                False,
                title,
                year,
                media_type="Movie",
                imdb_id=imdb_id,
                tmdb_id=tmdb_id,
                reason="Movie not found in Plex library",
            )

        if media_type == "show":
            show = item.get("show", {})
            title = show.get("title", "Unknown")
            year = show.get("year", "")
            show_item, imdb_id, tmdb_id = find_media_item(show, "show")

            if show_item:
                episode, label = _resolve_first_episode(plex, show_item)
                if episode is not None:
                    return build_result(True, f"{title} - {label}", year, plex_item=episode)
                return build_result(
                    False,
                    title,
                    year,
                    media_type="Show",
                    imdb_id=imdb_id,
                    tmdb_id=tmdb_id,
                    reason=label,
                )

            return build_result(
                False,
                title,
                year,
                media_type="Show",
                imdb_id=imdb_id,
                tmdb_id=tmdb_id,
                reason="Show not found in Plex library",
            )

        return build_result(False, "Unknown", reason="Unknown media type")
    except (AttributeError, IndexError, KeyError, TypeError) as e:
        logger.error(f"Data error processing item {idx}: {e}")
        result = build_result(False, "Error", reason=f"Data error: {e}")
        result["error"] = str(e)
        return result
    except Exception as e:
        logger.error(f"Error processing item {idx}: {e}")
        result = build_result(False, "Error", reason=f"Processing error: {e}")
        result["error"] = str(e)
        return result


def filter_description(description: Optional[str]) -> Optional[str]:
    """Filter description to keep only useful text."""
    if not description:
        return description

    advertisement_keywords = [
        "powered by",
        "created by",
        "source:",
        "trakt.tv",
        "generated by",
        "maintained by",
        "create your own",
        "http://",
        "https://",
    ]
    result: List[str] = []

    for line in description.split("\n"):
        if line.strip() == "":
            if result and result[-1].strip() != "":
                result.append(line)
            continue

        # Filter out traktor update timestamps and old "Updated at" timestamps
        if line.strip().startswith(("Updated by Traktor at", "Updated at")):
            continue

        if any(keyword in line.lower() for keyword in advertisement_keywords):
            continue

        result.append(line)

    return "\n".join(result)


class MissingItemSuggester:
    """Suggests potential Plex matches for missing items using fuzzy matching and ID analysis."""

    def __init__(self, cache_manager):
        self.cache = cache_manager
        # One title index per media type, built on first use. The report used to
        # scan the whole library with difflib once per missing item - three
        # times over - so its cost grew with library size times missing items
        # (issue #53).
        self._title_indexes: Dict[
            str, Tuple[List[Tuple[str, Dict[str, Any]]], Dict[str, List[int]]]
        ] = {}

    def _title_index(
        self, media_type: str
    ) -> Tuple[List[Tuple[str, Dict[str, Any]]], Dict[str, List[int]]]:
        """Return the library titles for a media type and their trigram index.

        Returns:
            ``(entries, trigrams)`` where ``entries`` is a list of
            ``(lowercased title, cached item)`` and ``trigrams`` maps a
            character trigram to the positions of the titles holding it
        """
        index_key = media_type.lower()
        cached = self._title_indexes.get(index_key)
        if cached is not None:
            return cached

        entries: List[Tuple[str, Dict[str, Any]]] = []
        trigrams: Dict[str, List[int]] = {}
        memory_cache = getattr(self.cache, "memory_cache", None) or {}
        for item in memory_cache.get(f"{index_key}s_list") or []:
            if not isinstance(item, dict):
                continue
            cache_title = item.get("title")
            if not cache_title:
                continue
            position = len(entries)
            entries.append((cache_title.lower(), item))
            for trigram in _title_trigrams(cache_title):
                trigrams.setdefault(trigram, []).append(position)

        index = (entries, trigrams)
        self._title_indexes[index_key] = index
        return index

    def _candidate_titles(self, media_type: str, title: str) -> List[Tuple[str, Dict[str, Any]]]:
        """Return the library titles worth comparing against ``title``.

        Character trigrams keep a near match in the candidate set ("The
        Offcie" shares ``off`` with "The Office"), while the comparison stays
        bounded per missing item instead of covering the whole library.
        """
        entries, trigrams = self._title_index(media_type)
        if not entries:
            return []

        scores: Counter = Counter()
        for trigram in _title_trigrams(title):
            for position in trigrams.get(trigram, ()):
                scores[position] += 1

        chosen = [position for position, _ in scores.most_common(MAX_CANDIDATE_TITLES)]
        if not chosen:
            chosen = list(range(min(len(entries), MAX_CANDIDATE_TITLES)))
        return [entries[position] for position in chosen]

    def get_suggestions(
        self,
        title: str,
        year: Union[str, int],
        imdb_id: str,
        tmdb_id: Union[str, int, None],
        media_type: str,
    ) -> List[Dict[str, Any]]:
        """Return list of suggestion dicts for a missing item."""
        suggestions = []
        suggestions.extend(self._fuzzy_match_title(title, year, media_type))
        suggestions.extend(self._check_id_mismatch(imdb_id, tmdb_id, media_type))
        suggestions.extend(self._detect_naming_mismatch(title, year, media_type))
        suggestions.sort(key=lambda x: x.get("confidence", 0), reverse=True)
        return suggestions[:MAX_SUGGESTIONS]

    def _fuzzy_match_title(
        self, title: str, year: Union[str, int], media_type: str
    ) -> List[Dict[str, Any]]:
        """Find items with similar titles in cache."""
        results = []
        search_title = title.lower()
        for cache_title_lower, item in self._candidate_titles(media_type, title):
            cache_title = item.get("title", "")
            ratio = difflib.SequenceMatcher(None, search_title, cache_title_lower).ratio()
            if ratio >= FUZZY_MATCH_THRESHOLD:
                cache_year = item.get("year", "")
                year_match = False
                if year and cache_year:
                    try:
                        year_match = abs(int(year) - int(cache_year)) <= YEAR_TOLERANCE
                    except (ValueError, TypeError):
                        pass
                else:
                    year_match = True

                confidence = ratio
                if year_match:
                    confidence += 0.1
                confidence = min(confidence, 1.0)

                results.append(
                    {
                        "type": "fuzzy_title",
                        "message": (
                            f"Found similar title: '{cache_title}' ({cache_year}) - "
                            "check if this is a naming mismatch"
                        ),
                        "confidence": confidence,
                        "matched_title": cache_title,
                        "matched_year": cache_year,
                    }
                )
        return results

    def _check_id_mismatch(
        self, imdb_id: str, tmdb_id: Union[str, int, None], media_type: str
    ) -> List[Dict[str, Any]]:
        """Check if item exists under different ID format."""
        if not self.cache or not self.cache.memory_cache:
            return []

        cache_type = media_type.lower()
        results = []

        # Check if IMDb ID exists as a TMDb ID
        if imdb_id:
            tmdb_cache = self.cache.memory_cache.get(f"{cache_type}s_by_tmdb", {})
            if imdb_id in tmdb_cache:
                item = tmdb_cache[imdb_id]
                results.append(
                    {
                        "type": "id_mismatch",
                        "message": (
                            f"IMDb ID found as TMDb ID: '{item.get('title')}' ({item.get('year')}) - "
                            "ID format mismatch"
                        ),
                        "confidence": 0.95,
                        "matched_title": item.get("title"),
                        "matched_year": item.get("year"),
                    }
                )

        # Check if TMDb ID exists as an IMDb ID
        if tmdb_id:
            imdb_cache = self.cache.memory_cache.get(f"{cache_type}s_by_imdb", {})
            tmdb_str = str(tmdb_id)
            if tmdb_str in imdb_cache:
                item = imdb_cache[tmdb_str]
                results.append(
                    {
                        "type": "id_mismatch",
                        "message": (
                            f"TMDb ID found as IMDb ID: '{item.get('title')}' ({item.get('year')}) - "
                            "ID format mismatch"
                        ),
                        "confidence": 0.95,
                        "matched_title": item.get("title"),
                        "matched_year": item.get("year"),
                    }
                )
        return results

    def _detect_naming_mismatch(
        self, title: str, year: Union[str, int], media_type: str
    ) -> List[Dict[str, Any]]:
        """Detect common naming patterns like region suffixes, 'The' prefix, year in title."""
        if not self.cache or not self.cache.memory_cache:
            return []

        results = []
        variations = []

        # Check for region suffix like (US), (UK)
        region_pattern = r"\s*\([A-Z]{2}\)$"
        if re.search(region_pattern, title):
            base_title = re.sub(region_pattern, "", title).strip()
            variations.append((base_title, "region_suffix"))

        # Check for "The " prefix variations
        if title.lower().startswith("the "):
            variations.append((title[4:], "the_prefix"))
        else:
            variations.append((f"The {title}", "the_prefix"))

        # Check for year in title
        year_pattern = r"\s*\(\d{4}\)$"
        if re.search(year_pattern, title):
            base_title = re.sub(year_pattern, "", title).strip()
            variations.append((base_title, "year_in_title"))

        for variant_title, pattern_type in variations:
            for cache_title_lower, item in self._candidate_titles(media_type, variant_title):
                cache_title = item.get("title", "")
                ratio = difflib.SequenceMatcher(
                    None, variant_title.lower(), cache_title_lower
                ).ratio()
                if ratio >= FUZZY_MATCH_THRESHOLD:
                    pattern_desc = {
                        "region_suffix": "region suffix",
                        "the_prefix": '"The" prefix',
                        "year_in_title": "year in title",
                    }.get(pattern_type, "naming variation")
                    results.append(
                        {
                            "type": "naming_mismatch",
                            "message": (
                                f"Detected {pattern_desc} mismatch: '{cache_title}' "
                                f"({item.get('year')}) - check if this matches"
                            ),
                            "confidence": ratio,
                            "matched_title": cache_title,
                            "matched_year": item.get("year"),
                        }
                    )
        return results


def write_missing_report(
    missing_items: List[Dict[str, Any]],
    file_path: Optional[Union[str, Path]] = None,
    cache_manager: Optional[Any] = None,
) -> None:
    """Write missing items for the current run to disk."""
    if file_path is None:
        file_path = LOG_FILE.parent / "missing.txt"
    path = Path(file_path)

    if not missing_items:
        if path.exists():
            path.unlink()
        logger.info("No missing items found for this run")
        return

    suggester = MissingItemSuggester(cache_manager) if cache_manager else None

    report: List[str] = [
        "List | Type | Title | Year | IMDb ID | Reason | Suggestions\n",
        "-" * 150 + "\n",
    ]
    for item in missing_items:
        reason = item.get("reason", "Not found in Plex library")
        suggestions_str = ""
        if suggester:
            suggestions = suggester.get_suggestions(
                title=item.get("title", ""),
                year=item.get("year", ""),
                imdb_id=item.get("imdb_id", ""),
                tmdb_id=item.get("tmdb_id", None),
                media_type=item.get("type", ""),
            )
            if suggestions:
                suggestions_str = "; ".join(s["message"] for s in suggestions[:MAX_SUGGESTIONS])
        report.append(
            f"{item['list_name']} | {item['type']} | {item['title']} | {item['year']} | "
            f"{item['imdb_id']} | {reason} | {suggestions_str}\n"
        )

    # One write at the end, through a temporary file: the report is rebuilt on
    # every run, so a failed write must not leave a half-written one (issue #23).
    if not write_text_atomic(path, "".join(report)):
        logger.error(f"Failed to write missing items to {file_path}")
        return

    logger.info(f"Wrote {len(missing_items)} missing items to {file_path}")


class MissingItemTracker:
    """Tracks missing items during sync operations for reporting."""

    def __init__(self):
        self.missing_items = []
        self.not_found = []

    def build_item(self, list_name, media_type, title, year="", imdb_id="", tmdb_id="", reason=""):
        """Build a missing item dictionary."""
        return {
            "list_name": list_name,
            "type": media_type,
            "title": title,
            "year": year,
            "imdb_id": imdb_id,
            "tmdb_id": tmdb_id,
            "reason": reason,
        }

    def extract_details(self, item):
        """Extract missing item details from a Trakt list item."""
        media_type = item.get("type", None)
        media = item.get("movie", {}) if media_type == "movie" else item.get("show", {})
        label = "Movie" if media_type == "movie" else "Show" if media_type == "show" else "Unknown"
        return self.build_item(
            list_name="",
            media_type=label,
            title=media.get("title", "Unknown"),
            year=media.get("year", ""),
            imdb_id=media.get("ids", {}).get("imdb", ""),
            tmdb_id=media.get("ids", {}).get("tmdb", ""),
        )

    def record_result(self, list_name, result, stats):
        """Record a missing item from a processing result."""
        self.not_found.append(f"{result['title']} ({result['year']})")
        stats["items_not_found"] += 1
        self.missing_items.append(
            self.build_item(
                list_name,
                result.get("type", "Unknown"),
                result.get("title", "Unknown"),
                result.get("year", ""),
                result.get("imdb_id", ""),
                result.get("tmdb_id", ""),
                result.get("reason", "Not found in Plex library"),
            )
        )

    def record_exception(self, list_name, item, error, stats):
        """Record a missing item from a worker thread exception."""
        logger.error(f"Worker thread exception: {error}")
        details = self.extract_details(item)
        details["list_name"] = list_name
        details["reason"] = f"Processing error: {error}"
        self.not_found.append(f"{details['title']} (error)")
        stats["items_not_found"] += 1
        self.missing_items.append(details)

    def get_items(self):
        """Return all tracked missing items."""
        return self.missing_items

    def get_not_found_list(self):
        """Return the not found summary list."""
        return self.not_found


# Module-level tracker instance for backward-compatible wrapper functions
_default_tracker = MissingItemTracker()


def _record_missing_result(list_name, result, not_found, stats, missing_items):
    """Backward-compatible wrapper - record missing result with external lists."""
    _default_tracker.not_found = not_found
    _default_tracker.missing_items = missing_items
    _default_tracker.record_result(list_name, result, stats)


def _record_worker_exception(list_name, item, error, not_found, stats, missing_items):
    """Backward-compatible wrapper - record exception with external lists."""
    _default_tracker.not_found = not_found
    _default_tracker.missing_items = missing_items
    _default_tracker.record_exception(list_name, item, error, stats)


def _build_playlist_description(description):
    filtered_description = filter_description(description)
    sync_timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    if filtered_description:
        return f"{filtered_description}\n\nUpdated by Traktor at {sync_timestamp}"
    return f"Updated by Traktor at {sync_timestamp}"


def _collect_plex_items(
    items, plex, workers, list_name, stats, missing_items, chunk_size=DEFAULT_CHUNK_SIZE
):
    """Collect Plex items from Trakt items using parallel processing with chunked execution.

    Processes items in chunks to limit memory usage for very large lists.
    """
    plex_items = []
    not_found = []

    # Process in chunks to limit memory usage for very large lists
    total_items = len(items)
    for chunk_start in range(0, total_items, chunk_size):
        chunk_end = min(chunk_start + chunk_size, total_items)
        chunk = items[chunk_start:chunk_end]
        chunk_offset = chunk_start

        logger.debug(
            f"Processing chunk {chunk_start // chunk_size + 1}/{(total_items - 1) // chunk_size + 1} "
            f"({len(chunk)} items, offset {chunk_start})"
        )

        chunk_plex_items = []
        with ThreadPoolExecutor(max_workers=workers) as executor:
            future_to_item = {
                executor.submit(process_item_parallel, chunk_offset + idx, item, plex): item
                for idx, item in enumerate(chunk)
            }

            for future in as_completed(future_to_item):
                try:
                    result = future.result()
                    if result["success"]:
                        chunk_plex_items.append((result["idx"], result["item"]))
                        stats["items_matched"] += 1
                    else:
                        _record_missing_result(list_name, result, not_found, stats, missing_items)
                except Exception as e:
                    _record_worker_exception(
                        list_name, future_to_item[future], e, not_found, stats, missing_items
                    )

        plex_items.extend(chunk_plex_items)

    plex_items.sort(key=lambda entry: entry[0])
    result_list = [item for _, item in plex_items]
    return result_list


def process_list_parallel(
    list_data: Dict[str, Any],
    plex: Any,
    trakt: Any,
    workers: int,
    stats: Dict[str, Any],
    updated_playlists: set,
    missing_items: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """Process a single list in parallel."""
    list_info = list_data.get("list", {})
    list_name = list_info.get("name", "Unnamed List")
    username = list_info.get("user", {}).get("username", "")
    list_id = list_info.get("ids", {}).get("trakt", "")
    description = list_info.get("description", "")

    if not username or not list_id:
        logger.warning(f"Skipping list '{list_name}' - missing username or list_id")
        return {"list_name": list_name, "success": False, "error": "missing_info"}

    list_start_time = time.time()
    # Active before the fetch: a list whose item read fails is still a list that
    # exists on Trakt, and orphan cleanup deletes every managed playlist that is
    # not active. Marking it after the fetch made one 5xx delete the user's
    # playlist (issue #105).
    updated_playlists.add(list_name)
    try:
        items = trakt.get_list_items(username, list_id)
        stats["items_total"] += len(items)

        # Build description early - needed for both empty and non-empty lists
        filtered_description = _build_playlist_description(description)

        if not items:
            # List is empty - clear the playlist to remove old items
            updated_playlists.add(list_name)
            plex.create_or_update_playlist(list_name, [], description=filtered_description)
            return {"list_name": list_name, "success": True, "matched": 0, "not_found": 0}

        items_not_found_before = stats.get("items_not_found", 0)
        plex_items = _collect_plex_items(items, plex, workers, list_name, stats, missing_items)

        # Always update the playlist, even if empty, to remove old items
        updated_playlists.add(list_name)
        plex.create_or_update_playlist(list_name, plex_items, description=filtered_description)

        # Calculate items not found for this list
        items_not_found = stats.get("items_not_found", 0) - items_not_found_before

        if plex_items:
            stats["playlists_updated"] += 1
            return {
                "list_name": list_name,
                "success": True,
                "matched": len(plex_items),
                "not_found": items_not_found,
            }

        return {
            "list_name": list_name,
            "success": True,
            "matched": 0,
            "not_found": items_not_found,
            "warning": "no_matches",
        }

    except requests.exceptions.RequestException as e:
        logger.error(f"API request failed for list '{list_name}': {e}")
        stats["lists_failed"] += 1
        return {"list_name": list_name, "success": False, "error": f"API error: {e}"}
    except (ValueError, KeyError, TypeError) as e:
        logger.error(f"Data processing failed for list '{list_name}': {e}")
        stats["lists_failed"] += 1
        return {"list_name": list_name, "success": False, "error": f"Data error: {e}"}
    except Exception as e:
        # One list going wrong must not abort the run: a Plex refusal or an
        # unexpected response should cost this list only (#26).
        logger.error(f"Unexpected failure for list '{list_name}': {e}", exc_info=True)
        stats["lists_failed"] += 1
        return {"list_name": list_name, "success": False, "error": str(e)}
    finally:
        list_elapsed = time.time() - list_start_time
        performance_monitor.record_api_call(f"list:{list_name}", list_elapsed)
        logger.debug(f"List '{list_name}' processed in {list_elapsed:.3f}s")


def process_official_list_parallel(
    playlist_data: Dict[str, Any],
    plex: Any,
    workers: int,
    stats: Dict[str, Any],
    updated_playlists: set,
    missing_items: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """Process an official list playlist in parallel."""
    list_name = playlist_data.get("name", "Unnamed Official List")
    items = playlist_data.get("items", [])
    description = playlist_data.get("description", "")

    logger.info(f"Processing official list: '{list_name}' ({len(items)} items)")

    # The title is active from the start, like the personal-list path: a
    # failure while collecting items must not make the existing playlist look
    # orphaned, because cleanup would delete it (issue #105).
    updated_playlists.add(list_name)

    # Build description with "Updated at" timestamp like liked lists
    filtered_description = _build_playlist_description(description)

    list_start_time = time.time()
    try:
        if not items:
            plex.create_or_update_playlist(list_name, [], description=filtered_description)
            return {"list_name": list_name, "success": True, "matched": 0, "not_found": 0}

        stats["items_total"] += len(items)

        items_not_found_before = stats.get("items_not_found", 0)
        plex_items = _collect_plex_items(items, plex, workers, list_name, stats, missing_items)

        plex.create_or_update_playlist(list_name, plex_items, description=filtered_description)

        # Calculate items not found for this list
        items_not_found = stats.get("items_not_found", 0) - items_not_found_before

        if plex_items:
            stats["playlists_updated"] += 1
            return {
                "list_name": list_name,
                "success": True,
                "matched": len(plex_items),
                "not_found": items_not_found,
            }

        return {
            "list_name": list_name,
            "success": True,
            "matched": 0,
            "not_found": items_not_found,
            "warning": "no_matches",
        }
    except requests.exceptions.RequestException as e:
        # One refused playlist must not abandon the rest, and it must reach the
        # exit code: the outer handler used to log and carry on, so the run
        # reported success while the remaining playlists were never touched
        # (issue #108).
        logger.error(f"API request failed for official list '{list_name}': {e}")
        stats["lists_failed"] += 1
        return {"list_name": list_name, "success": False, "error": f"API error: {e}"}
    except (ValueError, KeyError, TypeError) as e:
        logger.error(f"Data processing failed for official list '{list_name}': {e}")
        stats["lists_failed"] += 1
        return {"list_name": list_name, "success": False, "error": f"Data error: {e}"}
    except Exception as e:
        logger.error(f"Unexpected failure for official list '{list_name}': {e}", exc_info=True)
        stats["lists_failed"] += 1
        return {"list_name": list_name, "success": False, "error": str(e)}
    finally:
        list_elapsed = time.time() - list_start_time
        performance_monitor.record_api_call(f"official_list:{list_name}", list_elapsed)
        logger.debug(f"Official list '{list_name}' processed in {list_elapsed:.3f}s")


def process_collection_sync(
    plex: Any,
    trakt: Any,
    workers: int,
    stats: Dict[str, Any],
    updated_playlists: set,
    missing_items: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Sync Trakt collection to Plex playlists (separate for movies and shows)."""
    results = []

    # Sync movie collection
    try:
        logger.info("Fetching movie collection from Trakt...")
        print("\nProcessing Trakt Movie Collection...")
        movie_items = trakt.get_collection("movies")

        if movie_items:
            list_name = "Trakt Collection - Movies"
            timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            description = (
                f"Movies collected in your Trakt library\n\nUpdated by Traktor at {timestamp}"
            )

            items_not_found_before = stats.get("items_not_found", 0)
            plex_items = _collect_plex_items(
                movie_items, plex, workers, list_name, stats, missing_items
            )
            items_not_found = stats.get("items_not_found", 0) - items_not_found_before

            updated_playlists.add(list_name)
            plex.create_or_update_playlist(list_name, plex_items, description=description)

            if plex_items:
                stats["playlists_updated"] += 1
                print(f"   Playlist updated with {len(plex_items)} movie(s)")
            else:
                print("   No matching movies found in Plex")

            if items_not_found > 0:
                print(f"   {items_not_found} item(s) not found")

            results.append(
                {
                    "list_name": list_name,
                    "success": True,
                    "matched": len(plex_items),
                    "not_found": items_not_found,
                }
            )
        else:
            print("   No movies in collection")
            results.append(
                {"list_name": "Trakt Collection - Movies", "success": True, "matched": 0}
            )

    except requests.exceptions.RequestException as e:
        logger.error(f"Failed to sync movie collection: {e}")
        print(f"   Failed: {e}")
        results.append(
            {"list_name": "Trakt Collection - Movies", "success": False, "error": str(e)}
        )
    except (ValueError, KeyError, TypeError) as e:
        logger.error(f"Data error in movie collection sync: {e}")
        print(f"   Failed: {e}")
        results.append(
            {
                "list_name": "Trakt Collection - Movies",
                "success": False,
                "error": f"Data error: {e}",
            }
        )

    # Sync show collection
    try:
        logger.info("Fetching show collection from Trakt...")
        print("\nProcessing Trakt Show Collection...")
        show_items = trakt.get_collection("shows")

        if show_items:
            list_name = "Trakt Collection - Shows"
            timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            description = (
                f"TV shows collected in your Trakt library\n\nUpdated by Traktor at {timestamp}"
            )

            stats["items_total"] += len(show_items)
            items_not_found_before = stats.get("items_not_found", 0)
            plex_items = _collect_plex_items(
                show_items, plex, workers, list_name, stats, missing_items
            )
            items_not_found = stats.get("items_not_found", 0) - items_not_found_before

            updated_playlists.add(list_name)
            plex.create_or_update_playlist(list_name, plex_items, description=description)

            if plex_items:
                stats["playlists_updated"] += 1
                print(f"   Playlist updated with {len(plex_items)} show(s)")
            else:
                print("   No matching shows found in Plex")

            if items_not_found > 0:
                print(f"   {items_not_found} item(s) not found")

            results.append(
                {
                    "list_name": list_name,
                    "success": True,
                    "matched": len(plex_items),
                    "not_found": items_not_found,
                }
            )
        else:
            print("   No shows in collection")
            results.append({"list_name": "Trakt Collection - Shows", "success": True, "matched": 0})

    except requests.exceptions.RequestException as e:
        logger.error(f"Failed to sync show collection: {e}")
        print(f"   Failed: {e}")
        results.append({"list_name": "Trakt Collection - Shows", "success": False, "error": str(e)})
    except (ValueError, KeyError, TypeError) as e:
        logger.error(f"Data error in show collection sync: {e}")
        print(f"   Failed: {e}")
        results.append(
            {"list_name": "Trakt Collection - Shows", "success": False, "error": f"Data error: {e}"}
        )

    return results


def process_watchlist_sync(
    plex: Any,
    trakt: Any,
    workers: int,
    stats: Dict[str, Any],
    updated_playlists: set,
    missing_items: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Sync Trakt watchlist to a single Plex playlist (movies + shows combined)."""
    results = []

    try:
        logger.info("Fetching watchlist from Trakt...")
        print("\nProcessing Trakt Watchlist...")
        watchlist_items = trakt.get_watchlist()

        if watchlist_items:
            list_name = "Trakt Watchlist"
            timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            description = f"Items in your Trakt watchlist - movies and shows you want to watch\n\nUpdated by Traktor at {timestamp}"

            stats["items_total"] += len(watchlist_items)
            items_not_found_before = stats.get("items_not_found", 0)
            plex_items = _collect_plex_items(
                watchlist_items, plex, workers, list_name, stats, missing_items
            )
            items_not_found = stats.get("items_not_found", 0) - items_not_found_before

            updated_playlists.add(list_name)
            plex.create_or_update_playlist(list_name, plex_items, description=description)

            if plex_items:
                stats["playlists_updated"] += 1
                print(f"   Playlist updated with {len(plex_items)} item(s)")
            else:
                print("   No matching items found in Plex")

            if items_not_found > 0:
                print(f"   {items_not_found} item(s) not found")

            results.append(
                {
                    "list_name": list_name,
                    "success": True,
                    "matched": len(plex_items),
                    "not_found": items_not_found,
                }
            )
        else:
            print("   No items in watchlist")
            results.append({"list_name": "Trakt Watchlist", "success": True, "matched": 0})

    except requests.exceptions.RequestException as e:
        logger.error(f"Failed to sync watchlist: {e}")
        print(f"   Failed: {e}")
        results.append({"list_name": "Trakt Watchlist", "success": False, "error": str(e)})
    except (ValueError, KeyError, TypeError) as e:
        logger.error(f"Data error in watchlist sync: {e}")
        print(f"   Failed: {e}")
        results.append(
            {"list_name": "Trakt Watchlist", "success": False, "error": f"Data error: {e}"}
        )

    return results


def _extract_auth_code(value: str) -> Optional[str]:
    """Extract a Trakt authorization code from pasted input.

    Accepts either the bare code ("abc123") or a full callback URL / query
    string ("http://127.0.0.1:7001/callback?code=abc123", "code=abc123").

    Args:
        value: Raw pasted text

    Returns:
        Authorization code string, or None if it cannot be extracted
    """
    v = value.strip()
    if not v:
        return None
    if "code=" in v:
        query = v.split("?", 1)[1] if "?" in v else v
        codes = parse_qs(query).get("code")
        if codes:
            return codes[0]
        return None
    if "://" in v or "?" in v or "=" in v:
        # Looks like a URL/query but contains no code parameter - not a code
        return None
    return v


def _extract_auth_state(value: str) -> Optional[str]:
    """Extract the OAuth ``state`` value from pasted input, if present.

    Args:
        value: Raw pasted text

    Returns:
        The state string, an empty string when the parameter is there but blank,
        or None when the input carries no state parameter at all. The blank case
        is reported rather than dropped, because ``parse_qs`` discarding it made
        a callback with ``state=`` look like a bare authorization code (#10).
    """
    v = value.strip()
    if "state=" not in v:
        return None
    query = v.split("?", 1)[1] if "?" in v else v
    states = parse_qs(query, keep_blank_values=True).get("state")
    if states:
        return states[0]
    return None


def _pasted_input_is_acceptable(value: str, expected_state: Optional[str]) -> bool:
    """Return True when a pasted line may be exchanged for tokens (issue #10).

    Pasting a bare authorization code is the documented path for a headless box,
    where the browser shows only the code. A pasted callback URL must carry the
    state this login issued: a URL with someone else's state, with the state
    blanked, or with the parameter removed is refused instead of being treated
    as "no state" and exchanged.

    Args:
        value: Raw pasted text
        expected_state: The state this login issued, or None when none was issued

    Returns:
        True when the input may be used
    """
    if expected_state is None:
        return True
    if "code=" not in value:
        return True
    return _extract_auth_state(value) == expected_state


def _collect_auth_code(auth_url: str, expected_state: Optional[str]) -> Optional[str]:
    """Collect the Trakt authorization code from a local callback or stdin.

    Two input paths run concurrently so either one works:

    1. **Local callback listener**: if the configured redirect URI is a
       localhost URL, briefly listen on that port and capture the code when the
       browser redirects (works when the browser is on the same machine).
    2. **Pasted stdin**: the user can paste the code (or the full callback URL)
       into the terminal at any time and press Enter. This is the reliable path
       on remote/headless boxes, where the browser redirect lands on the user's
       own machine, not on the server.

    Args:
        auth_url: The full authorization URL that was printed for the user
        expected_state: The state value this login issued (issue #10). A
            callback whose state is missing or different is refused instead of
            being exchanged for tokens. None disables the check and is only for
            callers that never issued a state.

    Returns:
        Authorization code string, or None on error/timeout
    """
    # Parse the redirect URI out of the authorization URL
    parsed = urlparse(auth_url)
    redirect_uri = parse_qs(parsed.query).get("redirect_uri", [None])[0]
    cb = urlparse(redirect_uri) if redirect_uri else None

    server = None
    thread = None
    captured: Dict[str, Optional[str]] = {"code": None, "error": None, "state_error": None}

    if cb and cb.hostname in ("127.0.0.1", "localhost", "::1"):
        port = cb.port or 80

        class CallbackHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                query = parse_qs(urlparse(self.path).query)
                received_state = query.get("state", [None])[0]
                if expected_state is not None and received_state != expected_state:
                    # A code that does not belong to this login (issue #10).
                    # Refuse it and keep waiting rather than exchanging it for
                    # tokens bound to somebody else's Trakt account.
                    captured["state_error"] = received_state
                    logger.error(
                        "Refused OAuth redirect: state is missing or does not match this login"
                    )
                    self.send_response(400)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(
                        b"<html><body><h1>Authentication refused</h1>"
                        b"<p>This redirect does not belong to the login you started. "
                        b"Close this window and paste the code from Trakt instead.</p>"
                        b"</body></html>"
                    )
                    return
                captured["code"] = query.get("code", [None])[0]
                if "error" in query:
                    captured["error"] = query.get("error", [None])[0]
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                if captured["error"]:
                    self.wfile.write(
                        b"<html><body><h1>Authentication failed</h1>"
                        b"<p>Please close this window.</p></body></html>"
                    )
                else:
                    self.wfile.write(
                        b"<html><body><h1>Success!</h1>"
                        b"<p>You can close this window and return to traktor.</p></body></html>"
                    )

            def log_message(self, format, *args):  # noqa: A002 - match stdlib signature
                # The request line carries ?code=...&state=..., i.e. a live
                # authorization code, so the query string never reaches the log
                # (issue #45). The pasted-code path already logs only a length.
                message = re.sub(r"\?[^\s\"]*", "?<redacted>", format % args)
                logger.debug(f"Auth callback server: {message}")

        try:
            server = ThreadingHTTPServer((cb.hostname, port), CallbackHandler)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            print(f"   Listening for the browser redirect to {redirect_uri} ...")
        except OSError as e:
            logger.warning(f"Could not start local auth callback server on port {port}: {e}")
            server = None
    else:
        print("   (redirect URI is not local - paste the authorization code below)")

    print("   You can either:")
    print("   - wait for the automatic redirect capture, or")
    print("   - paste the code (or the full callback URL) here and press Enter")
    print()

    code: Optional[str] = None
    deadline = time.time() + 300  # 5 minutes
    while time.time() < deadline:
        if captured["code"]:
            code = captured["code"]
            break
        if captured["error"]:
            logger.error(f"Trakt OAuth returned an error: {captured['error']}")
            break

        # Concurrently check for pasted input (works immediately on paste)
        try:
            ready, _, _ = select.select([sys.stdin], [], [], 0.2)
        except (ValueError, OSError):
            ready = []
        if ready:
            line = sys.stdin.readline()
            if line:
                if not _pasted_input_is_acceptable(line, expected_state):
                    logger.error("Refused pasted callback: state does not match this login")
                    print(
                        "   That callback does not belong to this login "
                        "(state mismatch) - keep waiting or paste again."
                    )
                    continue
                code = _extract_auth_code(line)
                if code:
                    break
                print(
                    "   That didn't look like an authorization code - keep waiting or paste again."
                )

    if code is None and not captured["error"]:
        print("   Timed out waiting for the authorization code.")

    if server is not None:
        server.shutdown()
        if thread:
            thread.join(timeout=2)
        server.server_close()

    return code


def authenticate_trakt(auth, force=False):
    """Guide user through Trakt authentication."""
    logger.info("Checking Trakt authentication...")

    if auth.has_valid_tokens() and not force:
        logger.info("Trakt authentication found and valid")
        return True

    if force:
        logger.info("Forcing re-authentication as requested")
    else:
        logger.info("No valid Trakt authentication found")

    # Check if running in non-interactive mode (e.g., cron)
    if not sys.stdin.isatty():
        logger.error("Cannot authenticate in non-interactive mode")
        print("\nError: Trakt authentication required but running in non-interactive mode.")
        print("Please run interactively first to authenticate:")
        print("  uv run traktor")
        return False

    auth_url = auth.get_auth_url()
    print("\nTrakt Authentication")
    print("===================")
    print("1. Visit this URL in your browser:")
    print(f"   {auth_url}")
    print("\n2. Log in to Trakt and authorize the application")
    print("3. After authorizing, either paste the code (or the full callback URL)")
    print("   below and press Enter, or just wait a moment - if the redirect can")
    print("   reach this machine it is captured automatically.")
    print()

    auth_code = _collect_auth_code(auth_url, auth.oauth_state)

    if auth_code is None:
        print("Authentication cancelled or timed out.")
        return False
    logger.debug(f"Received auth code (length: {len(auth_code)})")

    try:
        if not auth.authenticate(auth_code):
            # The exchange worked but the tokens were not written, so the
            # next run has to authenticate again (issue #120).
            logger.error("Trakt authentication succeeded but the tokens were not saved")
            print("Authenticated with Trakt, but the tokens could not be saved.")
            print("Set TRAKT_ACCESS_TOKEN and TRAKT_REFRESH_TOKEN in .env and retry.")
            return False
        logger.info("Trakt authentication successful")
        print("Successfully authenticated with Trakt!")
        return True
    except requests.exceptions.RequestException as e:
        logger.error(f"Trakt authentication API request failed: {e}", exc_info=True)
        print(f"Authentication failed: Network or API error - {e}")
        return False
    except (KeyError, ValueError) as e:
        logger.error(f"Trakt authentication response error: {e}", exc_info=True)
        print(f"Authentication failed: Invalid response from Trakt - {e}")
        return False
    except EOFError:
        logger.error("Trakt authentication failed: EOF when reading input")
        print("Authentication failed: Input was interrupted. Please run interactively.")
        return False


def _save_playlist_snapshot(plex, config):
    """Save current state of all managed playlists for undo.

    Args:
        plex: PlexClient instance.
        config: Loaded config dict.

    Returns:
        Dict with playlist snapshot data.
    """
    managed_playlists = config.get("managed_playlists", [])
    playlists = {}

    for name in managed_playlists:
        try:
            playlist = plex.server.playlist(name)
            items = playlist.items()
            playlists[name] = {
                "items": [
                    getattr(item, "ratingKey", None)
                    for item in items
                    if getattr(item, "ratingKey", None) is not None
                ],
                "description": getattr(playlist, "summary", "") or "",
            }
        except Exception as e:
            # Snapshot is best-effort; a failure here must not abort the sync
            logger.debug(f"Could not snapshot playlist {name}: {e}")

    return playlists


def _confirm_continue(prompt: str) -> bool:
    """Ask the user whether to continue; fail closed when non-interactive.

    In cron/Docker contexts (no TTY) prompting is impossible, so this returns
    False instead of raising EOFError from input() - callers abort cleanly
    with a logged reason (issue #3).
    """
    if not sys.stdin.isatty():
        logger.error("Cannot prompt for confirmation in non-interactive mode; aborting")
        return False
    response = input(prompt)
    return response.lower() == "y"


def _abort_without_confirmation(what: str) -> None:
    """Abort when a confirmation was required but no terminal can give one.

    The interactive flag promises a prompt before a destructive change. With
    no terminal the shared helpers refuse to confirm (issue #14), so the run
    stops with a clear reason instead of applying the change unasked.

    Args:
        what: The change that needed confirmation
    """
    logger.error(f"Confirmation required for {what} but no terminal is available; aborting")
    print(f"Error: --interactive needs a terminal to confirm {what}. Aborting.")
    sys.exit(1)


def sync_lists(args: Optional[Any] = None, resource_manager: Optional[Any] = None) -> int:
    """Run a sync and record its outcome for the status endpoint (issue #13).

    Every exit path leaves a record behind. A run that raises, that is
    interrupted, or that calls ``sys.exit()`` when a credential is missing or
    Trakt refuses the login is recorded as failed instead of looking like a run
    that is still going, which is how a twenty-day outage stayed invisible.
    """
    run_id = record_run_started(SYNC_PROGRESS_FILE)
    # Why the run failed, so /status names the operation and the item
    # instead of only the number the process exits with (issue #124).
    failures: List[str] = []
    try:
        exit_code = _sync_lists(args, resource_manager=resource_manager, failures=failures)
    except SystemExit as exc:
        record_run_failed(SYNC_PROGRESS_FILE, f"run exited with code {exc.code}", run_id=run_id)
        raise
    except KeyboardInterrupt:
        record_run_failed(SYNC_PROGRESS_FILE, "run was interrupted", run_id=run_id)
        raise
    except Exception as exc:
        record_run_failed(
            SYNC_PROGRESS_FILE, f"run stopped with {type(exc).__name__}", run_id=run_id
        )
        raise
    if exit_code == 0:
        record_run_succeeded(SYNC_PROGRESS_FILE, run_id=run_id)
    else:
        reason = "; ".join(failures) or f"sync finished with exit code {exit_code}"
        record_run_failed(SYNC_PROGRESS_FILE, reason, run_id=run_id)
    return exit_code


def _sync_lists(
    args: Optional[Any] = None,
    resource_manager: Optional[Any] = None,
    failures: Optional[List[str]] = None,
) -> int:
    """Main sync function with parallel processing.
    Args:
        args: Parsed command line arguments
        resource_manager: Optional ResourceManager for memory checks
        failures: Optional list that receives one line per failed section,
            so the caller can record why the run failed (issue #124)
    """
    # Initialize resource manager if not provided but memory limits are configured
    if resource_manager is None and TRAKTOR_MAX_MEMORY_MB > 0:
        from .resource_manager import ResourceManager

        resource_manager = ResourceManager(max_memory_mb=TRAKTOR_MAX_MEMORY_MB)
        resource_manager.set_memory_threshold(TRAKTOR_MAX_MEMORY_MB)

    if not TRAKT_CLIENT_ID or not TRAKT_CLIENT_SECRET:
        logger.error("TRAKT_CLIENT_ID and TRAKT_CLIENT_SECRET must be set in environment/.env file")
        print("Error: Trakt API credentials not configured.")
        print("Please set TRAKT_CLIENT_ID and TRAKT_CLIENT_SECRET in your .env file.")
        sys.exit(1)

    # Mission-critical: Run integrity checks before sync
    logger.info("Running pre-sync integrity checks...")
    integrity_results = integrity_checker.run_all_checks()
    if not integrity_results["overall_healthy"]:
        logger.error("Pre-sync integrity check failed!")
        print("⚠️  Integrity check failed. Data may be corrupted.")
        print("Run 'traktor --integrity-check' for details.")
        print("Consider restoring from backup before proceeding.")
        if not _confirm_continue("Continue anyway? (y/N): "):
            logger.info("Sync aborted due to integrity check failure (non-interactive or declined)")
            sys.exit(1)
        logger.warning("User chose to continue despite integrity check failure")

    # Mission-critical: Create pre-sync backup if enabled
    backup_before_sync = os.getenv("TRAKTOR_BACKUP_BEFORE_SYNC", "false").lower() == "true"
    if backup_before_sync:
        try:
            logger.info("Creating pre-sync backup...")
            backup_path = backup_manager.create_backup(reason="pre_sync")
            if backup_path is None:
                # An unusable snapshot is a failed backup, not a created one
                # (issue #126).
                raise RuntimeError("the snapshot could not be completed")
            logger.info(f"Pre-sync backup created: {backup_path}")
        except Exception as e:
            logger.error(f"Pre-sync backup failed: {e}")
            print("⚠️  Pre-sync backup failed!")
            if not _confirm_continue("Continue without backup? (y/N): "):
                logger.info("Sync aborted due to backup failure (non-interactive or declined)")
                sys.exit(1)
            logger.warning("User chose to continue without backup")

    logger.info("=" * 80)
    logger.info("Starting Traktor sync")
    logger.info("=" * 80)

    # Track overall sync timing
    sync_start_time = time.time()

    # Initialize sync progress tracker for resume capability
    sync_progress = SyncProgress(SYNC_PROGRESS_FILE)
    # Reset progress at start of new sync
    sync_progress.reset()

    stats = {
        "lists_found": 0,
        "lists_processed": 0,
        "lists_failed": 0,
        "official_playlists_found": 0,
        "official_playlists_processed": 0,
        "items_total": 0,
        "items_matched": 0,
        "items_not_found": 0,
        "playlists_updated": 0,
        "playlists_deleted": 0,
    }
    updated_playlists: Set[str] = set()
    missing_items: List[Dict[str, Any]] = []
    config = load_config()

    missing_path = LOG_FILE.parent / "missing.txt"
    if missing_path.exists():
        missing_path.unlink()
        logger.info("Deleted existing missing.txt at start of sync")

    # Determine if OAuth authentication is required
    # Use CLI arg if provided, otherwise fall back to env var, then default to "official"
    if args and hasattr(args, "list_source") and args.list_source:
        list_source = args.list_source
    else:
        list_source = TRAKTOR_LIST_SOURCE
    needs_auth = _needs_oauth_auth(args, list_source)

    logger.debug("Initializing TraktAuth...")
    auth = TraktAuth()

    if args and args.force_auth:
        logger.info("Force auth flag detected - requiring authentication")
        needs_auth = True

    # Authenticate only if needed
    if needs_auth:
        logger.info("Authentication required for liked lists/watch sync features")
        if not authenticate_trakt(auth, force=args.force_auth if args else False):
            if not _can_sync_without_oauth(args):
                logger.error("Trakt authentication failed and nothing is left to sync without it")
                print("Failed to authenticate with Trakt. Exiting.")
                sys.exit(1)
            # Official lists need only the client ID, so an unusable token costs
            # the OAuth-backed features and not the whole run (#25).
            logger.error("Trakt authentication failed - continuing with official lists only")
            print("Failed to authenticate with Trakt. Continuing with official lists only...")
            needs_auth = False
        else:
            logger.info("Trakt authentication successful")
    else:
        logger.info("No authentication required - syncing official lists only (no OAuth needed)")

    logger.info("Getting Plex credentials...")
    try:
        plex_url, plex_token = get_plex_credentials(args)
    except ValueError as e:
        logger.error(f"Plex credentials error: {e}")
        print(f"Error: {e}")
        sys.exit(1)

    # Initialize Trakt client only if authenticated
    trakt = None
    if needs_auth:
        logger.info("Initializing Trakt client...")
        trakt = TraktClient(auth)

    logger.info("Initializing Plex client...")
    try:
        plex_server = PlexServer(plex_url, plex_token)
        logger.info("Connected to Plex server")

        cache_manager = CacheManager(
            plex_server, account_fingerprint=plex_account_fingerprint(plex_url, plex_token)
        )
        cache_manager.load_cache(force_refresh=args.refresh_cache if args else False)

        plex = PlexClient(plex_server, cache_manager)
        logger.info("Plex client initialized successfully")
    except Exception as e:
        logger.error(f"Failed to connect to Plex: {e}", exc_info=True)
        print(f"Failed to connect to Plex: {e}")
        sys.exit(1)

    # Fetch the personal list sources this run asks for (liked lists, own lists)
    personal_list_sets: List[Tuple[str, List[Dict[str, Any]]]] = []
    if needs_auth and trakt and not (args and args.sync_watched_only):
        if list_source in LIKED_LIST_SOURCES:
            personal_list_sets.append(("liked", _fetch_personal_lists(trakt, "liked")))
        if list_source in OWN_LIST_SOURCES:
            personal_list_sets.append(("own", _fetch_personal_lists(trakt, "own")))
    stats["lists_found"] = sum(len(lists) for _, lists in personal_list_sets)

    if personal_list_sets and not any(lists for _, lists in personal_list_sets):
        logger.warning("No personal lists found on Trakt")
        print("No personal lists found on Trakt.")

        # Only exit early if we're not syncing official lists
        sync_official = (
            _should_sync_official_lists(args) if args else TRAKTOR_OFFICIAL_LISTS_ENABLED
        )
        if not sync_official:
            return 0

    # Process the personal lists (only if authenticated and a source permits)
    if trakt and personal_list_sets:
        # Skip liked/own lists when in watch-only mode
        if args and args.sync_watched_only:
            logger.info("Skipping personal lists (--sync-watched-only mode)")
        else:
            personal_list_sets = _filter_blacklisted_lists(personal_list_sets, config)
            stats["lists_found"] = sum(len(lists) for _, lists in personal_list_sets)

            for source_label, source_lists in personal_list_sets:
                for liked in source_lists:
                    list_info = liked.get("list", {})
                    list_name = list_info.get("name", "Unnamed List")
                    username = list_info.get("user", {}).get("username", "")
                    list_id = list_info.get("ids", {}).get("trakt", "")

                    logger.info(
                        f"Processing list: '{sanitize_terminal_text(list_name)}' "
                        f"(ID: {list_id}, user: {sanitize_terminal_text(username)})"
                    )
                    print(f"\nProcessing list: {sanitize_terminal_text(list_name)}")
                    print(f"   From user: {sanitize_terminal_text(username)}")

                    result = process_list_parallel(
                        liked,
                        plex,
                        trakt,
                        args.workers if args else 8,
                        stats,
                        updated_playlists,
                        missing_items,
                    )
                    stats["lists_processed"] += 1
                    sync_progress.mark_completed(f"{source_label}:{list_name}")

                    if result.get("success", False):
                        if result.get("warning", "") == "no_matches":
                            print("   No matching items found in Plex library")
                        else:
                            print(f"   Playlist updated with {result.get('matched', 0)} item(s)")
                        if result.get("not_found", 0) > 0:
                            print(f"   {result.get('not_found', 0)} item(s) not found")
                    else:
                        print(f"   Failed to process list: {result.get('error', 'Unknown error')}")

        _check_memory(resource_manager)

    # Official lists sync (always enabled by default - no auth required)
    official_service: Optional[Any] = None
    # A failed official fetch is not an empty official list: the endpoint's
    # playlist still exists, so nothing may be pruned on this run, and the run
    # is a failure (issues #105, #108).
    official_fetch_failed = False
    if args and _should_sync_official_lists(args):
        print("\n" + "=" * 60)
        print("Official Lists Sync")
        print("=" * 60)

        try:
            official_service = OfficialListsService()

            # Determine which endpoints to fetch
            endpoints = _get_official_endpoints(args)
            periods = _get_official_periods(args)
            separate_playlists = args.official_playlist_mode == "separate"

            logger.info(f"Fetching official lists: {endpoints} (periods={periods})")
            print(f"Fetching {len(endpoints)} official endpoint(s) for {len(periods)} period(s)...")

            all_official_playlists = []

            if separate_playlists:
                # One playlist set per period, each titled with its period.
                for period in periods:
                    all_official_playlists.extend(
                        official_service.get_playlists_from_endpoints(
                            endpoints, period=period, separate_playlists=True
                        )
                    )
            else:
                # Merged mode: every period goes into one call, so the periods
                # are aggregated into the same two playlists instead of each
                # period's playlist replacing the previous period's (issue #82).
                all_official_playlists = official_service.get_playlists_from_endpoints(
                    endpoints,
                    period=periods[0] if periods else "weekly",
                    separate_playlists=False,
                    periods=periods,
                )

            if all_official_playlists:
                stats["official_playlists_found"] = len(all_official_playlists)

            # Check the fetch before writing anything: in merged mode the
            # aggregation still produced playlists from the endpoints that
            # answered, and updating them would drop the failed endpoint's
            # items from the real playlist (issue #105).
            failed = sorted(official_service.failed_endpoints)
            if failed:
                official_fetch_failed = True
                stats["lists_failed"] += len(failed)
                logger.error(
                    "Official list fetch failed for %s; keeping the existing playlists "
                    "and recording this run as failed",
                    ", ".join(failed),
                )
                print(
                    f"\nOfficial list fetch failed for: {', '.join(failed)}. "
                    "Keeping the existing playlists."
                )
            elif all_official_playlists:
                print(f"\nProcessing {len(all_official_playlists)} official playlist(s)...")
                for playlist in all_official_playlists:
                    playlist_name = playlist.get("name", "Unknown")
                    result = process_official_list_parallel(
                        playlist,
                        plex,
                        args.workers if args else 8,
                        stats,
                        updated_playlists,
                        missing_items,
                    )
                    stats["official_playlists_processed"] += 1
                    sync_progress.mark_completed(f"official:{playlist_name}")

                    if result.get("success", False):
                        if result.get("warning", "") == "no_matches":
                            print(f"   {result['list_name']}: No matching items")
                        else:
                            print(f"   {result['list_name']}: {result.get('matched', 0)} items")
                    else:
                        print(
                            f"   {result['list_name']}: Failed - {result.get('error', 'Unknown')}"
                        )
            else:
                print("   No official playlists to process")

        except Exception as e:
            # A failure in this section means the official playlists were not
            # updated, so the run failed even though it carries on to the rest
            # of the sync (issue #108). It also means this run cannot tell which
            # official playlists are live, so cleanup must not prune any (#105).
            official_fetch_failed = True
            logger.error(f"Official lists sync failed: {e}", exc_info=True)
            print(f"\nOfficial lists sync failed: {e}")
            stats["lists_failed"] += 1

        _check_memory(resource_manager)

    # Save undo snapshot before any destructive operations
    if args and (args.interactive or args.undo):
        playlist_snapshot = _save_playlist_snapshot(plex, config)
        if playlist_snapshot:
            save_undo_snapshot("playlist_sync", {"playlists": playlist_snapshot})
            logger.info("Saved pre-sync playlist snapshot for undo")

    # Skip orphaned playlist cleanup when in watch-only mode (no playlists created)
    if args and args.sync_watched_only:
        logger.info("Skipping orphaned playlist cleanup (--sync-watched-only mode)")
    elif official_fetch_failed:
        logger.warning(
            "Skipping orphaned playlist cleanup: an official list fetch failed, so this "
            "run does not know the full set of live playlists"
        )
        print("   Skipped orphaned playlist cleanup (an official list fetch failed)")
    else:
        print("\nChecking for orphaned playlists...")

        # In interactive mode, preview first then confirm before deleting
        if args and args.interactive:
            orphaned_preview = plex.cleanup_orphaned_playlists(
                list(updated_playlists), config, dry_run=True
            )
            if orphaned_preview:
                confirmed = preview_changes(
                    {"playlists": orphaned_preview},
                    change_type="playlist_cleanup",
                )
                if confirmed:
                    orphaned = plex.cleanup_orphaned_playlists(
                        list(updated_playlists), config, dry_run=False
                    )
                    stats["playlists_deleted"] = len(orphaned)
                    print(f"   Deleted {len(orphaned)} orphaned playlist(s)")
                else:
                    if not is_interactive():
                        _abort_without_confirmation("orphaned playlist cleanup")
                    print("Orphaned playlist cleanup cancelled by user.")
                    logger.info("Orphaned playlist cleanup cancelled by user")
                    stats["playlists_deleted"] = 0
            else:
                print("   No orphaned playlists found")
        else:
            orphaned = plex.cleanup_orphaned_playlists(list(updated_playlists), config)
            stats["playlists_deleted"] = len(orphaned)
            if orphaned:
                print(f"   Deleted {len(orphaned)} orphaned playlist(s)")
            else:
                print("   No orphaned playlists found")

    # Watch sync (if enabled and authenticated, or in watch-only mode)
    # A watch sync that fails must not leave the run looking successful (#22):
    # _sync_lists() returns 1, which makes sync_lists() record the run failed.
    watch_sync_error: Optional[str] = None
    # Per-item errors the sections reported themselves. They used to be printed and
    # then dropped, so a run that failed changes inside the watch or progress engine
    # still exited 0 and recorded success (issue #145).
    section_failures: List[str] = []

    if args and (args.sync_watched or args.sync_watched_only):
        if trakt is None:
            print("\n⚠️  Watch sync skipped: Trakt authentication required")
            logger.warning("Watch sync requested but not authenticated")
        else:
            print("\n" + "=" * 60)
            print("Watch Status Sync")
            print("=" * 60)

            try:
                # Initialize watch sync components
                plex_server_id = getattr(plex_server, "machineIdentifier", None)
                history_manager = WatchHistoryManager(plex_server_id)

                # Map strategy from CLI or env setting to conflict resolver format
                strategy_map = {
                    "newest": "newest_wins",
                    "newest_wins": "newest_wins",
                    "plex": "plex_wins",
                    "plex_wins": "plex_wins",
                    "trakt": "trakt_wins",
                    "trakt_wins": "trakt_wins",
                }
                # Use CLI arg if provided, otherwise fall back to env setting
                conflict_strategy = strategy_map.get(
                    args.watch_conflict, WATCH_SYNC_CONFLICT_RESOLUTION
                )
                conflict_resolver = ConflictResolver(strategy=conflict_strategy)

                # Create sync engine
                sync_engine = WatchSyncEngine(plex, trakt, history_manager, conflict_resolver)

                # Determine direction: CLI arg takes precedence, then env setting, then default
                direction = args.watch_direction
                if direction == "both" and WATCH_SYNC_DIRECTION != "both":
                    direction = WATCH_SYNC_DIRECTION

                # Interactive mode: preview first, then confirm, then apply
                if args and args.interactive and not args.dry_run:
                    print("\n[Interactive mode] Running dry-run preview first...")
                    preview_stats = sync_engine.sync_watched_status(
                        direction=direction,
                        dry_run=True,
                        movies_only=args.sync_movies_only,
                        shows_only=args.sync_shows_only,
                        backfill_history=args.backfill_history,
                    )

                    changes = preview_stats.get("changes")
                    if changes:
                        confirmed = preview_changes(
                            changes,
                            change_type="watch_sync",
                        )
                    else:
                        confirmed = True

                    if not confirmed:
                        if not is_interactive():
                            _abort_without_confirmation("the watch sync changes")
                        print("Watch sync cancelled by user.")
                        logger.info("Watch sync cancelled by user")
                    else:
                        print("\nApplying watch sync changes...")
                        # Save undo snapshot before applying watch sync changes
                        if args and (args.interactive or args.undo):
                            changes = preview_stats.get("changes")
                            if changes:
                                save_undo_snapshot("watch_sync", {"changes": changes})
                                logger.info("Saved pre-sync watch sync snapshot for undo")
                        watch_stats = sync_engine.sync_watched_status(
                            direction=direction,
                            dry_run=False,
                            movies_only=args.sync_movies_only,
                            shows_only=args.sync_shows_only,
                            backfill_history=args.backfill_history,
                        )

                        print("\nWatch sync complete!")
                        print(
                            f"  Plex: {watch_stats['plex_watched']} marked watched, "
                            f"{watch_stats['plex_unwatched']} marked unwatched"
                        )
                        print(
                            f"  Trakt: {watch_stats['trakt_watched']} marked watched, "
                            f"{watch_stats['trakt_unwatched']} marked unwatched"
                        )
                        if watch_stats["errors"] > 0:
                            print(f"  Errors: {watch_stats['errors']}")
                            section_failures.append(
                                f"watch sync reported {watch_stats['errors']} error(s)"
                            )
                else:
                    # Run sync normally (non-interactive or dry-run)
                    watch_stats = sync_engine.sync_watched_status(
                        direction=direction,
                        dry_run=args.dry_run,
                        movies_only=args.sync_movies_only,
                        shows_only=args.sync_shows_only,
                        backfill_history=args.backfill_history,
                    )
                    # NOTE (issue #4): no snapshot is saved after apply - a
                    # post-change snapshot cannot serve as undo state, and
                    # nothing restores snapshots anyway (--undo is inspection-only).

                    if args.dry_run:
                        print("\n[DRY RUN] Changes that would be made:")
                    else:
                        print("\nWatch sync complete!")

                    print(
                        f"  Plex: {watch_stats['plex_watched']} marked watched, "
                        f"{watch_stats['plex_unwatched']} marked unwatched"
                    )
                    print(
                        f"  Trakt: {watch_stats['trakt_watched']} marked watched, "
                        f"{watch_stats['trakt_unwatched']} marked unwatched"
                    )

                    if watch_stats["errors"] > 0:
                        print(f"  Errors: {watch_stats['errors']}")
                        section_failures.append(
                            f"watch sync reported {watch_stats['errors']} error(s)"
                        )

            except Exception as e:
                watch_sync_error = str(e)
                logger.error(f"Watch sync failed: {e}", exc_info=True)
                print(f"\nWatch sync failed: {e}")

        _check_memory(resource_manager)

    # Progress sync (if enabled and authenticated)
    if args and args.sync_progress:
        if trakt is None:
            print("\n⚠️  Progress sync skipped: Trakt authentication required")
            logger.warning("Progress sync requested but not authenticated")
        else:
            print("\n" + "=" * 60)
            print("Playback Progress Sync")
            print("=" * 60)

            try:
                # Reuse the sync engine if it was created for watch sync
                # Otherwise create a new one
                if not (args and args.sync_watched):
                    plex_server_id = getattr(plex_server, "machineIdentifier", None)
                    history_manager = WatchHistoryManager(plex_server_id)
                    conflict_resolver = ConflictResolver(strategy="newest_wins")
                    sync_engine = WatchSyncEngine(plex, trakt, history_manager, conflict_resolver)

                # Run progress sync (Trakt -> Plex only)
                progress_stats = sync_engine.sync_playback_progress(
                    dry_run=args.dry_run,
                    movies_only=args.sync_movies_only,
                    shows_only=args.sync_shows_only,
                )

                if args.dry_run:
                    print("\n[DRY RUN] Progress changes that would be made:")
                else:
                    print("\nPlayback progress sync complete!")

                print(f"  Plex progress updated: {progress_stats['plex_progress_updated']}")
                print(f"  Skipped (no progress): {progress_stats['skipped_no_progress']}")
                print(f"  Skipped (already in sync): {progress_stats['skipped_already_in_sync']}")

                if progress_stats["errors"] > 0:
                    print(f"  Errors: {progress_stats['errors']}")
                    section_failures.append(
                        f"progress sync reported {progress_stats['errors']} error(s)"
                    )

            except Exception as e:
                logger.error(f"Progress sync failed: {e}", exc_info=True)
                print(f"\nProgress sync failed: {e}")
                section_failures.append(f"progress sync failed: {sanitize_terminal_text(str(e))}")

    # Collection sync (if enabled and authenticated, and not in watch-only mode)
    if args and args.sync_collection and not args.sync_watched_only:
        if trakt is None:
            print("\n⚠️  Collection sync skipped: Trakt authentication required")
            logger.warning("Collection sync requested but not authenticated")
        else:
            print("\n" + "=" * 60)
            print("Trakt Collection Sync")
            print("=" * 60)

            collection_results = process_collection_sync(
                plex,
                trakt,
                args.workers if args else 8,
                stats,
                updated_playlists,
                missing_items,
            )
            sync_progress.mark_completed("collection:movies")
            sync_progress.mark_completed("collection:shows")

            for result in collection_results:
                if not result.get("success", False):
                    stats["lists_failed"] += 1

        _check_memory(resource_manager)

    # Watchlist sync (if enabled and authenticated, and not in watch-only mode)
    if args and args.sync_watchlist and not args.sync_watched_only:
        if trakt is None:
            print("\n⚠️  Watchlist sync skipped: Trakt authentication required")
            logger.warning("Watchlist sync requested but not authenticated")
        else:
            print("\n" + "=" * 60)
            print("Trakt Watchlist Sync")
            print("=" * 60)

            watchlist_results = process_watchlist_sync(
                plex,
                trakt,
                args.workers if args else 8,
                stats,
                updated_playlists,
                missing_items,
            )
            sync_progress.mark_completed("watchlist:movies")
            sync_progress.mark_completed("watchlist:shows")

            for result in watchlist_results:
                if not result.get("success", False):
                    stats["lists_failed"] += 1

        _check_memory(resource_manager)

    # The report is written here, after every section that can add a missing
    # item. It used to be written before the collection and watchlist syncs, so
    # their misses never appeared and a run whose only misses came from them
    # deleted the report (issue #110).
    write_missing_report(missing_items, cache_manager=cache_manager)

    if watch_sync_error:
        logger.error(f"Watch sync did not complete, so this run is a failure: {watch_sync_error}")
        print(f"Watch sync did not complete: {watch_sync_error}")
        if failures is not None:
            failures.append(f"watch sync failed: {sanitize_terminal_text(str(watch_sync_error))}")

    for section_failure in section_failures:
        logger.error(f"A sync section reported errors, so this run is a failure: {section_failure}")
        print(f"Sync section failed: {section_failure}")
        if failures is not None:
            failures.append(sanitize_terminal_text(section_failure))

    # Calculate total elapsed time for the sync operation
    elapsed = time.time() - sync_start_time

    # Record final memory sample and performance summary
    performance_monitor.record_memory_usage()
    _print_summary(
        stats,
        elapsed,
        show_performance=args.performance_report if args else False,
    )

    if stats["lists_failed"] > 0 and failures is not None:
        failures.append(f"{stats['lists_failed']} list(s) failed")

    return 1 if (stats["lists_failed"] > 0 or watch_sync_error or section_failures) else 0


def _check_memory(resource_manager):
    """Check memory usage if resource manager is configured."""
    if resource_manager:
        resource_manager.check_memory_usage()


def _should_sync_official_lists(args):
    """Check if official lists should be synced based on args and settings."""
    # If watch-only mode, always skip lists
    if args and args.sync_watched_only:
        return False

    # If args is None, rely on environment variable setting only
    if args is None:
        return TRAKTOR_OFFICIAL_LISTS_ENABLED

    # If --no-official-lists is set, always skip
    if args.no_official_lists:
        return False

    # If --official-lists is set, always sync
    if args.official_lists:
        return True

    # If --list-source is anything but 'liked', sync: official lists stay on
    # unless the user turned them off or picked the liked-only source.
    if args.list_source in ("official", "both", "own", "all"):
        return True

    # Check environment variable
    return TRAKTOR_OFFICIAL_LISTS_ENABLED


def _fetch_personal_lists(trakt: Any, source: str) -> List[Dict[str, Any]]:
    """Fetch one personal list source, reporting a failure without aborting the run.

    A failed fetch costs that source alone: the official lists need no login, so
    the sync carries on with them (#25). The returned entries keep the
    ``{"list": {...}}`` shape both Trakt endpoints are normalised to, so the
    processing path is shared.

    Args:
        trakt: Authenticated Trakt client
        source: ``"liked"`` or ``"own"``

    Returns:
        The lists, or an empty list when the fetch failed
    """
    logger.info(f"Fetching {source} lists from Trakt...")
    try:
        lists = trakt.get_liked_lists() if source == "liked" else trakt.get_own_lists()
    except Exception as e:
        # Traceback already logged by the Trakt client layer; avoid triple-logging.
        logger.error(f"Failed to fetch {source} lists: {e}")
        print(f"Failed to fetch {source} lists: {e}")
        print("Continuing with the other list sources...")
        return []

    logger.info(f"Found {len(lists)} {source} list(s)")
    print(f"Found {len(lists)} {source} list(s)")
    return lists


def _filter_blacklisted_lists(
    personal_list_sets: List[Tuple[str, List[Dict[str, Any]]]], config: Dict[str, Any]
) -> List[Tuple[str, List[Dict[str, Any]]]]:
    """Drop blacklisted list names from every source, logging each skip once."""
    blacklisted = config.get("blacklisted_lists", [])
    if not blacklisted:
        return personal_list_sets

    logger.info(f"Filtering out {len(blacklisted)} blacklisted list(s)")
    filtered_sets: List[Tuple[str, List[Dict[str, Any]]]] = []
    for source_label, source_lists in personal_list_sets:
        kept = []
        for entry in source_lists:
            list_name = entry.get("list", {}).get("name", "")
            if list_name in blacklisted:
                logger.info(f"Skipping blacklisted list: '{list_name}'")
                print(f"   Skipping blacklisted list: {list_name}")
                continue
            kept.append(entry)
        filtered_sets.append((source_label, kept))

    remaining = sum(len(lists) for _, lists in filtered_sets)
    logger.info(f"After filtering: {remaining} list(s) to process")
    return filtered_sets


def _can_sync_without_oauth(args: Any) -> bool:
    """Check whether the run still has work it can do without a Trakt login.

    Official lists only need the client ID, so an unusable token should cost the
    OAuth-backed features and not the whole run (#25). A watch-only run, or one
    that asked for nothing but OAuth-backed features, has nothing left to do.

    Args:
        args: Parsed CLI arguments

    Returns:
        True when at least the official lists can still be synced
    """
    if args is None:
        return False

    oauth_only = (
        args.sync_watched
        or args.sync_watched_only
        or args.sync_progress
        or args.sync_collection
        or args.sync_watchlist
    )
    if oauth_only:
        return False

    return _should_sync_official_lists(args)


def _needs_oauth_auth(args, list_source):
    """Determine if OAuth authentication is required.

    OAuth is only needed for features that require user-specific Trakt data:
    - Personal lists: liked lists ('liked', 'both', 'all') and the lists your own
      account created ('own', 'all')
    - Collection sync (--sync-collection)
    - Watchlist sync (--sync-watchlist)
    - Watch status sync (--sync-watched, --sync-watched-only)
    - Progress sync (--sync-progress)

    Official lists (trending, popular, etc.) do NOT require OAuth - only Client ID.

    Args:
        args: Parsed CLI arguments (may be None)
        list_source: The list source setting ('liked', 'own', 'official', 'both' or 'all')

    Returns:
        True if OAuth authentication is required, False otherwise
    """
    if args is None:
        # Default args case - check if liked or own lists would be synced
        return list_source in PERSONAL_LIST_SOURCES

    # Check watch-only mode first (takes precedence)
    if args.sync_watched_only:
        return True

    # Check list source (use resolved list_source, not raw CLI arg)
    if list_source in PERSONAL_LIST_SOURCES:
        return True

    # Check watch-related features
    if args.sync_watched:
        return True
    if args.sync_progress:
        return True

    # Check collection/watchlist features
    if args.sync_collection:
        return True
    if args.sync_watchlist:
        return True

    return False


def _get_official_endpoints(args):
    """Get the list of official endpoints to sync."""
    # CLI argument takes precedence
    if args.official_endpoints:
        from .official_lists import OfficialListsService

        return OfficialListsService.parse_endpoint_list(args.official_endpoints)

    # Check environment variable
    if TRAKTOR_OFFICIAL_ENDPOINTS:
        from .official_lists import OfficialListsService

        return OfficialListsService.parse_endpoint_list(TRAKTOR_OFFICIAL_ENDPOINTS)

    # Use defaults
    from .official_lists import OfficialListsService

    return OfficialListsService.get_default_endpoints()


def _get_official_period(args):
    """Get the period for stats endpoints.

    The order is the flag, then TRAKTOR_OFFICIAL_PERIOD, then weekly. The flag's
    parser default used to be the non-empty string "weekly", which made the
    environment fallback unreachable: a user who set the documented variable got
    weekly playlists anyway (issue #143).
    """
    # CLI argument takes precedence
    if getattr(args, "official_period", None):
        return args.official_period

    # Check environment variable
    if TRAKTOR_OFFICIAL_PERIOD:
        return TRAKTOR_OFFICIAL_PERIOD

    return "weekly"


def _get_official_periods(args):
    """Get the list of periods for stats endpoints.

    Supports multiple periods via --official-periods or TRAKTOR_OFFICIAL_PERIODS.
    If not specified, falls back to single period from _get_official_period.

    Returns:
        List of period strings (e.g., ["weekly"], ["weekly", "monthly"])
    """

    def parse_periods(period_string):
        """Parse comma-separated period string into valid periods list."""
        if not period_string:
            return []
        periods = [p.strip() for p in period_string.split(",")]
        valid = [p for p in periods if p in ("daily", "weekly", "monthly", "yearly")]
        return valid

    # Check CLI argument first
    if hasattr(args, "official_periods") and args.official_periods:
        periods = parse_periods(args.official_periods)
        if periods:
            return periods

    # Check environment variable second
    periods = parse_periods(TRAKTOR_OFFICIAL_PERIODS)
    if periods:
        return periods

    # Fall back to single period from CLI/env/default
    return [_get_official_period(args)]


def _print_summary(stats, elapsed, show_performance=False):
    """Log and print the sync summary."""
    logger.info("=" * 80)
    logger.info("SYNC SUMMARY")
    logger.info("=" * 80)
    lines = [
        f"Total time: {elapsed:.2f} seconds",
        f"Personal lists found: {stats['lists_found']}",
        f"Personal lists processed: {stats['lists_processed']}",
        f"Official playlists found: {stats['official_playlists_found']}",
        f"Official playlists processed: {stats['official_playlists_processed']}",
        f"Lists failed: {stats['lists_failed']}",
        f"Total items: {stats['items_total']}",
        f"Items matched: {stats['items_matched']}",
        f"Items not found: {stats['items_not_found']}",
        f"Playlists updated: {stats['playlists_updated']}",
        f"Playlists deleted: {stats['playlists_deleted']}",
    ]
    for line in lines:
        logger.info(line)

    if show_performance:
        perf_summary = performance_monitor.get_summary()
        bottlenecks = performance_monitor.detect_bottlenecks()

        logger.info("-" * 80)
        logger.info("PERFORMANCE SUMMARY")
        logger.info("-" * 80)

        for endpoint, call_stats in perf_summary["api_calls"].items():
            avg_ms = (
                (call_stats["total_time"] / call_stats["count"] * 1000)
                if call_stats["count"] > 0
                else 0
            )
            logger.info(
                f"API {endpoint}: {call_stats['count']} calls, "
                f"avg={avg_ms:.1f}ms, max={call_stats['max_time'] * 1000:.1f}ms"
            )

        cache = perf_summary["cache_stats"]
        logger.info(
            f"Cache: {cache['hits']} hits, {cache['misses']} misses, "
            f"hit_rate={cache['hit_rate']:.1%}"
        )

        if perf_summary["memory_samples"]:
            latest_mem = perf_summary["memory_samples"][-1]
            logger.info(f"Memory: {latest_mem['rss_mb']:.1f} MB")

        if bottlenecks:
            logger.warning("Bottlenecks detected:")
            for warning in bottlenecks:
                logger.warning(f"  {warning}")

        logger.info("-" * 80)

    logger.info("=" * 80)

    print("\n" + "=" * 60)
    print("Sync complete!")
    print(f"Total time: {elapsed:.2f} seconds")
    print("=" * 60)
    print("\nSummary:")
    for line in lines[1:]:
        print(f"  {line}")

    if show_performance:
        print("\n" + "-" * 60)
        print("Performance Report")
        print("-" * 60)
        perf_summary = performance_monitor.get_summary()
        for endpoint, call_stats in perf_summary["api_calls"].items():
            avg_ms = (
                (call_stats["total_time"] / call_stats["count"] * 1000)
                if call_stats["count"] > 0
                else 0
            )
            print(f"  {endpoint}: {call_stats['count']} calls, avg={avg_ms:.1f}ms")
        cache = perf_summary["cache_stats"]
        print(f"  Cache hit rate: {cache['hit_rate']:.1%}")
        if perf_summary["memory_samples"]:
            latest_mem = perf_summary["memory_samples"][-1]
            print(f"  Memory: {latest_mem['rss_mb']:.1f} MB")
        bottlenecks = performance_monitor.detect_bottlenecks()
        if bottlenecks:
            print("  Bottlenecks:")
            for b in bottlenecks:
                print(f"    {b}")
        print("-" * 60)
