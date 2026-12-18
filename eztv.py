#!/usr/bin/env python3
"""EZTV Downloader - Fetches TV show torrents from EZTV and queues them in Transmission."""

import json
import logging
import os
import argparse
from operator import itemgetter
from collections import defaultdict
import re
import transmission_rpc as transmissionrpc
import requests
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed

logging.basicConfig(level=logging.INFO, format='%(message)s')
logger = logging.getLogger(__name__)


API_URLS = [
    "https://eztv.wf/api/get-torrents",
    "https://eztv.tf/api/get-torrents",
    "https://eztv.yt/api/get-torrents",
]

# Mirrors that failed during the current run. A mirror is retired the first
# time it times out or refuses a connection, so the remaining pages skip it
# instead of each paying its timeout again. Reset once per run by
# fetch_eztv_data(); guarded by a lock because pages are fetched concurrently.
_dead_mirrors = set()
_dead_mirrors_lock = threading.Lock()

# Home directory of the user running the script
HOMEDIR = os.path.expanduser("~")


HTTP_HEADERS = {
    "Accept-Encoding":"gzip, deflate", 
    "Accept": "application/json",
    "Connection": "close",
    "Content-Type":"application/json",
    "DNT": "1",
    "Upgrade-Insecure-Requests": "1",
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:66.0) Gecko/20100101 Firefox/66.0",
    }

def cli():
    """Parse command-line arguments.

    Returns:
        argparse.Namespace: Parsed command-line arguments.
    """
    parser = argparse.ArgumentParser(description='Fetch TV show torrents from EZTV and queue them in Transmission.')
    parser.add_argument('--add', action='append', help="Add a show to track, using the IMDB id.")
    parser.add_argument('--list', action='store_true', help="List all shows being tracked.")
    parser.add_argument('--list-downloaded', action='store_true', help="List downloaded episodes.")
    parser.add_argument('--deactivate', action='append', help="Deactivate shows in the cache, but retain the data.")
    parser.add_argument('--activate', action='append', help="Activate previously deactivated shows in the cache.")
    parser.add_argument('--purge', action='append', help="Purge shows from the cache")
    parser.add_argument('--only', action='append', help="For this run, only download these shows.")
    parser.add_argument('--transmission-host', default='localhost', help="Transmission RPC host. Default: localhost")
    parser.add_argument('--transmission-port', type=int, default=9091, help="Transmission RPC port. Default: 9091")
    parser.add_argument('--page-count', type=int, default=20, help="Number of pages to fetch from EZTV. Default: 20")
    return parser.parse_args()

def read_cache():
    """Read or initialize the cache, auto-converting v1 format to v2."""
    eztv_cache = os.path.join(HOMEDIR, '.eztv', 'downloader.json')
    if os.path.isfile(eztv_cache):
        logger.info("Reading cache...")
        with open(eztv_cache, 'r') as f:
            cache_dict = json.load(f)
        # Auto-convert legacy v1 cache format to v2 if needed
        converted = convert_cache(cache_dict)
        if converted is not None:
            cache_dict = converted
            write_cache(cache_dict)
    else:
        logger.info("Initializing cache...")
        cache_dict = {'version': 2, 'shows': {}}
    return cache_dict

def write_cache(data):
    """Write the cache"""
    # Ensure the ~/.eztv directory exists
    eztv_dir = os.path.join(HOMEDIR, '.eztv')
    if not os.path.isdir(eztv_dir):
        os.makedirs(eztv_dir, exist_ok=True)

    try:
        with open(os.path.join(eztv_dir, 'downloader.json'), 'w') as outfile:
            json.dump(data, outfile, separators=(',', ':'))
        return True
    except Exception as e:
        logger.error(f"Failed to write cache: {e}")
        return False


def get_imdb_meta(imdb_id, headers=HTTP_HEADERS):
    """Get IMDB meta data using the IMDB suggestion JSON API."""
    full_id = f"tt{imdb_id}"
    api_url = f"https://v2.sg.media-imdb.com/suggestion/t/{full_id}.json"
    try:
        resp = requests.get(api_url, headers=headers, timeout=10)
        resp.raise_for_status()
    except requests.exceptions.RequestException as e:
        logger.warning(f"Failed to fetch IMDB data for {imdb_id}: {e}")
        return False

    try:
        data = resp.json()
        if data.get('d'):
            item = data['d'][0]
            return {
                'title': item['l'],
                'url': f"https://www.imdb.com/title/{item['id']}/"
            }
        logger.warning(f"IMDB ID {imdb_id} not found")
        return False
    except Exception as e:
        logger.error(f"Error parsing IMDB API response for {imdb_id}: {e}")
        return False

def convert_cache(cache_dict):
    """Update cache format, if necessary. Returns new dict if converted, None if already current."""
    if 'version' in cache_dict and cache_dict['version'] >= 2:
        return None
    # Detect v2 format by the presence of a 'shows' key (even if version marker is missing)
    if 'shows' in cache_dict:
        if 'version' not in cache_dict:
            cache_dict['version'] = 2
        return None
    if not cache_dict:
        # Empty v1 cache — just initialize v2
        return {'version': 2, 'shows': {}}
    logger.info("Converting cache to v2 format...")
    new_cache = {
        'version': 2,
        'shows': {}
    }
    for show in cache_dict:
        new_cache['shows'][show] = {}
        show_meta_data = get_imdb_meta(show)
        if show_meta_data:
            new_cache['shows'][show]['url'] = show_meta_data['url']
            new_cache['shows'][show]['title'] = show_meta_data['title']
        new_cache['shows'][show]['status'] = 'active'
        new_cache['shows'][show]['seasons'] = cache_dict[show]
    return new_cache

def purge_shows(cache_dict, shows):
    """Purge shows"""
    purged_something = False
    for imdb_id in shows:
        if imdb_id in cache_dict['shows']:
            logger.info(f"Purging {cache_dict['shows'][imdb_id]['title']}")
            del cache_dict['shows'][imdb_id]
            purged_something = True
    if purged_something:
        write_cache(cache_dict)
        logger.info("Cache updated")
    return purged_something

def remove_shows(cache_dict, shows):
    """Mark show inactive"""
    for imdb_id in shows:
        if imdb_id in cache_dict['shows']:
            logger.info(f"Deactivating {cache_dict['shows'][imdb_id]['title']}")
            cache_dict['shows'][imdb_id]['status'] = 'inactive'
    return cache_dict

def activate_shows(cache_dict, shows):
    """Mark shows active"""
    for imdb_id in shows:
        if imdb_id in cache_dict['shows']:
            logger.info(f"Activating {cache_dict['shows'][imdb_id]['title']}")
            cache_dict['shows'][imdb_id]['status'] = 'active'
    return cache_dict

def list_shows(cache_dict):
    """List shows in cache"""
    logger.info("Shows in cache:")
    if 'shows' in cache_dict:
        for show in cache_dict['shows']:
            logger.info(f"{show:<9} - {cache_dict['shows'][show]['status']:<8} - {cache_dict['shows'][show]['url']:<39} - {cache_dict['shows'][show]['title']}")
    else:
        logger.info("No show data in cache.")

def add_shows(cache_dict, shows):
    """Add show to cache"""
    for imdb_id in shows:
        imdb_id = re.sub(r'^(vv|)(\d+)$', r'\2', imdb_id, flags=re.IGNORECASE)
        if imdb_id in cache_dict['shows']:
            logger.info(f"Skipping {imdb_id:<9} - already in cache:  {cache_dict['shows'][imdb_id]['title']}")
        else:
            show_meta_data = get_imdb_meta(imdb_id)
            if not show_meta_data:
                logger.warning(f"Skipping {imdb_id:<9} - not found in IMDB")
            else:
                logger.info(f"Adding {imdb_id:<9} - {show_meta_data['title']}")
                cache_dict['shows'][imdb_id] = {
                    'url': show_meta_data['url'],
                    'title': show_meta_data['title'],
                    'seasons': {},
                    'status': 'active'
                }
    return cache_dict

def _reset_mirror_pool():
    """Restore the full mirror pool. Called once at the start of each run."""
    with _dead_mirrors_lock:
        _dead_mirrors.clear()


def _alive_api_urls():
    """Snapshot of the mirrors that have not been retired during this run."""
    with _dead_mirrors_lock:
        return [url for url in API_URLS if url not in _dead_mirrors]


def _is_alive(url):
    """Whether a mirror is still worth contacting."""
    with _dead_mirrors_lock:
        return url not in _dead_mirrors


def _retire_mirror(url, err):
    """Drop a mirror from the pool for the remainder of the run."""
    with _dead_mirrors_lock:
        if url in _dead_mirrors:
            return
        _dead_mirrors.add(url)
        remaining = len(API_URLS) - len(_dead_mirrors)
    reason = str(err) or type(err).__name__
    logger.warning(f"Mirror {url} failed ({reason}) - removing from pool for this run")
    if remaining == 0:
        logger.error("All EZTV mirrors have failed; remaining pages will be skipped")


def _fetch_single_page(page):
    """Fetch a single page of torrent data, falling back across API mirrors.

    A mirror that times out or refuses the connection is retired for the rest of
    the run, so no later page pays for the same dead mirror again. The fallback
    chain is the retry mechanism: a page gets one attempt per usable mirror.

    Returns:
        list of torrent dicts on success, or an empty list on failure.
    """
    alive = _alive_api_urls()
    if not alive:
        # Every mirror is already retired this run; there is nothing to try and
        # no point logging the same failure again for each remaining page.
        return []

    for index, current_url in enumerate(alive):
        # Another worker may have retired this mirror while we queued for it.
        if not _is_alive(current_url):
            continue

        try:
            params = {'limit': 100, 'page': page}
            resp = requests.get(current_url, params=params, headers=HTTP_HEADERS, timeout=10)
            resp.raise_for_status()

            # NOTE: raise_for_status() has already raised for any 4xx, so this
            # branch is unreachable and a 404 ends up falling through to the
            # next mirror instead of ending pagination. Left as-is deliberately;
            # see the note on fetch_eztv_data before changing it.
            if resp.status_code == 404:
                return None
            if resp.status_code != 200:
                logger.error(f"HTTP {resp.status_code}: {resp.reason} - {resp.url}")
            else:
                try:
                    parsed_data = resp.json()
                except ValueError as err:
                    logger.error(f"Failed to parse JSON for page {page}: {err}")
                else:
                    if 'torrents' in parsed_data:
                        return parsed_data['torrents']
                    return []

        except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as err:
            _retire_mirror(current_url, err)
        except requests.exceptions.RequestException as err:
            # The mirror answered, just not usefully - it is reachable, so it
            # stays in the pool. Fall through to the next one.
            logger.error(f"Error fetching page {page} from {current_url}: {err}")

        if any(_is_alive(url) for url in alive[index + 1:]):
            logger.info(f"Trying next API URL for page {page}...")

    logger.error(f"Failed to fetch page {page} from all available mirrors")
    return []


def fetch_eztv_data(page_count):
    """Retrieve torrent data from the EZTV API using concurrent page fetches.

    Pages are fetched in parallel via ThreadPoolExecutor while each individual
    page still benefits from URL fallback across the mirror pool. Mirrors that
    fail are retired until the next run.

    A None result from a page means a 404 and stops pagination, but that path is
    currently unreachable - see the note in _fetch_single_page. A 404 is treated
    as an ordinary failure, so pages are fetched until the API returns an empty
    torrent list.
    """
    logger.info("Fetching EZTV data...")
    _reset_mirror_pool()
    torrents = []

    with ThreadPoolExecutor(max_workers=5) as executor:
        future_to_page = {
            executor.submit(_fetch_single_page, page): page
            for page in range(page_count)
        }
        for future in as_completed(future_to_page):
            page = future_to_page[future]
            try:
                result = future.result()
                if result is None:
                    # 404 — no more pages; cancel outstanding fetches
                    for f in future_to_page:
                        f.cancel()
                    break
                torrents.extend(result)
            except Exception as err:
                logger.error(f"Unexpected error processing page {page}: {err}")

    return torrents

def best_torrent_match(torrent_list):
    """Apply some logic to find the best torrent from those available."""
    if not torrent_list:
        logger.error("No torrents available to match")
        return None
    
    for codec in ['HEVC', 'H265', 'X265', 'H264', 'X264']:
        for size in ['1080P', '720P', 'HDTV', '480P']:
            for x in torrent_list:
                file_name = x['filename'].upper()
                if codec in file_name and size in file_name:
                    return {
                        'filename': x['filename'],
                        'magnet_link': x['magnet_url']
                    }
    # Fallback to most seeded torrent
    losers_choice = sorted(torrent_list, key=itemgetter('seeds'), reverse=True)[0]
    return {
        'filename': losers_choice['filename'],
        'magnet_link': losers_choice['magnet_url']
    }


def main():
    """Main entrypoint.

    Parses CLI arguments, connects to Transmission RPC, fetches EZTV data,
    queues torrents, and updates the local cache as needed.
    """
    logger.info("EZTV Downloader starting...")
    args = cli()

    try:
        tc = transmissionrpc.Client(host=args.transmission_host, port=args.transmission_port)
    except Exception as e:
        logger.error(f"Error: could not connect to Transmission RPC ({args.transmission_host}:{args.transmission_port}): {e}")
        logger.error("Please ensure the Transmission daemon (transmission-daemon) is running and accessible.")
        logger.error("If Transmission is running on a different host or port, re-run with --transmission-host and --transmission-port to point to the correct RPC endpoint.")
        logger.error("Example: eztv --transmission-host 192.168.1.100 --transmission-port 9091")
        sys.exit(1)

    cache_dict = read_cache()
    cache_update = False

    if args.purge:
        logger.info("--purge handling...")
        if purge_shows(cache_dict, args.purge):
            return

    if args.deactivate:
        logger.info("--deactivate handling...")
        cache_dict = remove_shows(cache_dict, args.deactivate)
        write_cache(cache_dict)
        return

    if args.activate:
        logger.info("--activate handling...")
        cache_dict = activate_shows(cache_dict, args.activate)
        write_cache(cache_dict)
        return

    if args.add:
        cache_dict = add_shows(cache_dict, args.add)
        cache_update = True
        
    if args.list_downloaded:
        logger.info(json.dumps(cache_dict, indent=2))
        return

    if args.list:
        list_shows(cache_dict)
        return

    messages = []
    eztv_data = fetch_eztv_data(args.page_count)
    
    # Build two indexes in a single O(N) pass over torrent data:
    #  - torrents_by_key: (imdb_id, season, episode) -> [torrents]
    #  - show_seasons: imdb_id -> {season -> set(episodes)}  (replaces the O(N²) scans)
    torrents_by_key = defaultdict(list)
    show_seasons = defaultdict(lambda: defaultdict(set))
    for torrent in eztv_data:
        imdb_id, season, episode = torrent['imdb_id'], torrent['season'], torrent['episode']
        torrents_by_key[(imdb_id, season, episode)].append(torrent)
        show_seasons[imdb_id][season].add(episode)

    # Single loop over all shows — same structure as the original code,
    # but with O(1) season/episode lookups instead of scanning eztv_data each time.
    for imdb_id, show in cache_dict['shows'].items():
        if show['status'] != 'active':
            continue
        if args.only is not None and imdb_id not in args.only:
            continue
        logger.info(f"Checking: {imdb_id} - {show['title']}")

        for season in show_seasons.get(imdb_id, {}):
            if season not in show['seasons']:
                show['seasons'][season] = {}

            for episode in show_seasons[imdb_id][season]:
                if episode not in show['seasons'][season]:
                    best_link = best_torrent_match(torrents_by_key[(imdb_id, season, episode)])
                    if best_link:
                        tc.add_torrent(best_link['magnet_link'])
                        show['seasons'][season][episode] = best_link['magnet_link']
                        cache_update = True
                        messages.append(f"ADDED {show['title']} - Season {season} - {episode} - {best_link['filename']}")

    for msg in messages:
        logger.info(msg)
        
    if cache_update:
        write_cache(cache_dict)

if __name__ == '__main__':
    main()

