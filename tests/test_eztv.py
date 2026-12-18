import os
import json
import types
import sys
import time
from collections import defaultdict
import pytest

import sys
import pathlib

# Ensure the repository root is on sys.path so tests can import the script as a module
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import eztv


def test_read_and_write_cache(tmp_path, monkeypatch):
    # Point HOMEDIR to a temp dir
    monkeypatch.setattr(eztv, 'HOMEDIR', str(tmp_path))
    # Ensure no cache exists — fresh caches are initialized with v2 format
    cache = eztv.read_cache()
    assert cache == {'version': 2, 'shows': {}}

    data = {"version": 2, "shows": {"123": {"title": "Test Show"}}}
    assert eztv.write_cache(data) is True

    # Read back and compare
    new_cache = eztv.read_cache()
    assert new_cache == data


def test_best_torrent_match_prefers_codec_and_size():
    torrents = [
        {"filename": "show.s01e01.720p.H264.mkv", "magnet_url": "m1", "seeds": 5},
        {"filename": "show.s01e01.1080p.H265.mkv", "magnet_url": "m2", "seeds": 3},
        {"filename": "show.s01e01.480p.X264.mkv", "magnet_url": "m3", "seeds": 10},
    ]
    pick = eztv.best_torrent_match(torrents)
    assert pick["magnet_link"] == "m2"
    assert "1080" in pick["filename"].upper()


def test_best_torrent_match_falls_back_to_most_seeded():
    torrents = [
        {"filename": "a.mkv", "magnet_url": "m1", "seeds": 2},
        {"filename": "b.mkv", "magnet_url": "m2", "seeds": 9},
        {"filename": "c.mkv", "magnet_url": "m3", "seeds": 5},
    ]
    pick = eztv.best_torrent_match(torrents)
    assert pick["magnet_link"] == "m2"


def test_cli_defaults(monkeypatch):
    monkeypatch.setattr(sys, 'argv', ['eztv.py'])
    args = eztv.cli()
    assert args.page_count == 20
    assert args.transmission_host == 'localhost'
    assert args.transmission_port == 9091


def test_get_imdb_meta_handles_errors(monkeypatch):
    class DummyResp:
        def __init__(self, status_code=200, data=None):
            self.status_code = status_code
            self._data = data or {}

        def raise_for_status(self):
            if self.status_code >= 400:
                raise eztv.requests.exceptions.HTTPError()

        def json(self):
            return self._data

    def raise_exc(*a, **kw):
        raise eztv.requests.exceptions.RequestException()

    # Patch requests.get to raise a network exception
    monkeypatch.setattr(eztv.requests, 'get', raise_exc)
    assert eztv.get_imdb_meta('0000000') is False

    # Patch requests.get to return a 404 HTTP error
    monkeypatch.setattr(eztv.requests, 'get', lambda *a, **kw: DummyResp(404))
    assert eztv.get_imdb_meta('0000000') is False

    # Patch requests.get to return a 200 with no results in 'd'
    monkeypatch.setattr(eztv.requests, 'get', lambda *a, **kw: DummyResp(200, {}))
    assert eztv.get_imdb_meta('0000000') is False


def test_get_imdb_meta_success(monkeypatch):
    class DummyResp:
        def raise_for_status(self):
            pass

        def json(self):
            return {
                'd': [{'l': 'The Boroughs', 'id': 'tt27557289', 'q': 'TV series'}]
            }

    monkeypatch.setattr(eztv.requests, 'get', lambda *a, **kw: DummyResp())
    result = eztv.get_imdb_meta('27557289')
    assert result == {
        'title': 'The Boroughs',
        'url': 'https://www.imdb.com/title/tt27557289/'
    }


def test_fetch_eztv_data_handles_timeout(monkeypatch):
    class DummyResp:
        def __init__(self, status_code=200, data=None):
            self.status_code = status_code
            self._data = data or {}
            self.url = "https://eztvx.to/api/get-torrents"
            self.request = None
            self.reason = "OK"
            self.text = json.dumps(self._data)

        def raise_for_status(self):
            if self.status_code >= 400:
                raise eztv.requests.exceptions.HTTPError()

        def json(self):
            return self._data

    # Simulate a successful first page and then a timeout on later pages
    def side_effect(url, params=None, headers=None, timeout=None):
        page = (params or {}).get('page')
        if page == 0:
            return DummyResp(200, {'torrents': [{'imdb_id': '1', 'season': 1, 'episode': 1, 'filename': 'a.mkv', 'magnet_url': 'm1', 'seeds': 1}]})
        else:
            raise eztv.requests.exceptions.ReadTimeout()

    monkeypatch.setattr(eztv.requests, 'get', side_effect)

    # Should not raise and should return the torrents collected from successful pages
    torrents = eztv.fetch_eztv_data(3)
    assert any(t.get('magnet_url') == 'm1' for t in torrents)


def test_fetch_eztv_data_retries_and_succeeds(monkeypatch):
    class DummyResp:
        def __init__(self, status_code=200, data=None):
            self.status_code = status_code
            self._data = data or {}
            self.url = "https://eztvx.to/api/get-torrents"
            self.request = None
            self.reason = "OK"
            self.text = json.dumps(self._data)

        def raise_for_status(self):
            if self.status_code >= 400:
                raise eztv.requests.exceptions.HTTPError()

        def json(self):
            return self._data

    counters = {'page1': 0}

    def side_effect(url, params=None, headers=None, timeout=None):
        page = (params or {}).get('page')
        if page == 0:
            return DummyResp(200, {'torrents': [{'imdb_id': '1', 'season': 1, 'episode': 1, 'filename': 'a.mkv', 'magnet_url': 'm1', 'seeds': 1}]})
        elif page == 1:
            counters['page1'] += 1
            # Fail the first two attempts, succeed on the 3rd
            if counters['page1'] < 3:
                raise eztv.requests.exceptions.ReadTimeout()
            return DummyResp(200, {'torrents': [{'imdb_id': '2', 'season': 1, 'episode': 2, 'filename': 'b.mkv', 'magnet_url': 'm2', 'seeds': 1}]})
        else:
            return DummyResp(200, {})

    monkeypatch.setattr(eztv.requests, 'get', side_effect)

    torrents = eztv.fetch_eztv_data(2)
    assert any(t.get('magnet_url') == 'm1' for t in torrents)
    assert any(t.get('magnet_url') == 'm2' for t in torrents)


def test_main_skips_inactive_shows(monkeypatch, tmp_path):
    """Test that shows with 'inactive' status are skipped during download processing."""
    import unittest.mock as mock

    # Set up test cache with one active and one inactive show
    cache_dict = {
        'version': 2,
        'shows': {
            '111': {
                'title': 'Active Show',
                'url': 'http://imdb.com/title/tt111',
                'status': 'active',
                'seasons': {}
            },
            '222': {
                'title': 'Inactive Show',
                'url': 'http://imdb.com/title/tt222',
                'status': 'inactive',
                'seasons': {}
            }
        }
    }

    # Mock Transmission client
    mock_tc = mock.MagicMock()

    # Mock fetch_eztv_data to return torrents for both shows
    eztv_data = [
        {'imdb_id': '111', 'season': 1, 'episode': 1, 'filename': 'active.s01e01.mkv', 'magnet_url': 'm_active', 'seeds': 5},
        {'imdb_id': '222', 'season': 1, 'episode': 1, 'filename': 'inactive.s01e01.mkv', 'magnet_url': 'm_inactive', 'seeds': 5},
    ]

    # Mock functions
    monkeypatch.setattr(eztv, 'read_cache', lambda: cache_dict)
    monkeypatch.setattr(eztv, 'write_cache', lambda x: True)
    monkeypatch.setattr(eztv, 'fetch_eztv_data', lambda x: eztv_data)
    monkeypatch.setattr(eztv.transmissionrpc, 'Client', lambda *a, **kw: mock_tc)

    # Mock sys.argv to simulate no arguments
    monkeypatch.setattr(sys, 'argv', ['eztv.py'])

    # Call main
    eztv.main()

    # Verify that only the active show's torrent was added
    assert mock_tc.add_torrent.call_count == 1
    call_args = mock_tc.add_torrent.call_args
    assert call_args[0][0] == 'm_active'


def test_activate_shows_restores_status_and_keeps_history():
    """Activating flips inactive shows to active without touching history."""
    cache_dict = {
        'version': 2,
        'shows': {
            '111': {'title': 'Active Show', 'url': 'u111', 'status': 'active', 'seasons': {'1': {'1': 'm1'}}},
            '222': {'title': 'Inactive Show', 'url': 'u222', 'status': 'inactive', 'seasons': {'1': {'1': 'm2'}}},
            '333': {'title': 'Still Inactive', 'url': 'u333', 'status': 'inactive', 'seasons': {}},
        }
    }

    result = eztv.activate_shows(cache_dict, ['222', '999'])

    assert result['shows']['222']['status'] == 'active'
    assert result['shows']['222']['seasons'] == {'1': {'1': 'm2'}}
    assert result['shows']['333']['status'] == 'inactive'
    assert '999' not in result['shows']


def test_main_activate_flag_updates_cache_and_skips_download(monkeypatch):
    """--activate marks the given shows active, writes the cache, and exits."""
    import unittest.mock as mock

    cache_dict = {
        'version': 2,
        'shows': {
            '222': {'title': 'Inactive Show', 'url': 'u222', 'status': 'inactive', 'seasons': {'1': {'1': 'm2'}}},
            '333': {'title': 'Other Inactive', 'url': 'u333', 'status': 'inactive', 'seasons': {}},
        }
    }
    written = []

    def fake_write(data):
        written.append(json.loads(json.dumps(data)))
        return True

    def fail_fetch(page_count):
        raise AssertionError("--activate should exit before fetching EZTV data")

    mock_tc = mock.MagicMock()

    monkeypatch.setattr(eztv, 'read_cache', lambda: cache_dict)
    monkeypatch.setattr(eztv, 'write_cache', fake_write)
    monkeypatch.setattr(eztv, 'fetch_eztv_data', fail_fetch)
    monkeypatch.setattr(eztv.transmissionrpc, 'Client', lambda *a, **kw: mock_tc)
    monkeypatch.setattr(sys, 'argv', ['eztv.py', '--activate', '222', '--activate', '333'])

    eztv.main()

    assert written == [{
        'version': 2,
        'shows': {
            '222': {'title': 'Inactive Show', 'url': 'u222', 'status': 'active', 'seasons': {'1': {'1': 'm2'}}},
            '333': {'title': 'Other Inactive', 'url': 'u333', 'status': 'active', 'seasons': {}},
        }
    }]
    assert mock_tc.add_torrent.call_count == 0


# --- Dead-mirror retirement -------------------------------------------------

class _MirrorResp:
    """Minimal stand-in for a requests.Response from an API mirror."""

    def __init__(self, status_code=200, data=None):
        self.status_code = status_code
        self._data = data if data is not None else {}
        self.url = "https://eztv.example/api/get-torrents"
        self.request = None
        self.reason = "OK"
        self.text = json.dumps(self._data)

    def raise_for_status(self):
        if self.status_code >= 400:
            raise eztv.requests.exceptions.HTTPError()

    def json(self):
        return self._data


def _reset_pool():
    """Clear retirement state via the real entry point, fetching nothing."""
    eztv.fetch_eztv_data(0)


def _calls_per_url(monkeypatch, handler):
    """Install a requests.get stub recording how often each URL is contacted.

    handler(url, page) returns a response or raises.
    """
    calls = defaultdict(int)

    def side_effect(url, params=None, headers=None, timeout=None):
        calls[url] += 1
        return handler(url, (params or {}).get('page'))

    monkeypatch.setattr(eztv.requests, 'get', side_effect)
    return calls


def _torrent(page):
    return {
        'torrents': [{
            'imdb_id': str(page), 'season': 1, 'episode': page,
            'filename': f'p{page}.mkv', 'magnet_url': f'm{page}', 'seeds': 1,
        }]
    }


def test_timed_out_mirror_is_not_contacted_again_for_later_pages(monkeypatch):
    """Once a mirror times out it leaves the pool for the rest of the run."""
    _reset_pool()
    dead_url = eztv.API_URLS[0]

    def handler(url, page):
        if url == dead_url:
            raise eztv.requests.exceptions.ReadTimeout()
        return _MirrorResp(200, _torrent(page))

    calls = _calls_per_url(monkeypatch, handler)

    assert eztv._fetch_single_page(0)
    assert calls[dead_url] == 1, "first page should try the dead mirror exactly once"

    assert eztv._fetch_single_page(1)
    assert calls[dead_url] == 1, "dead mirror was contacted again on a later page"


def test_first_timeout_falls_over_to_next_mirror_without_backoff(monkeypatch):
    """Failover is immediate — no retry loop, no backoff sleep."""
    _reset_pool()
    sleeps = []
    monkeypatch.setattr(time, 'sleep', lambda s: sleeps.append(s))

    def handler(url, page):
        if url == eztv.API_URLS[0]:
            raise eztv.requests.exceptions.ReadTimeout()
        return _MirrorResp(200, _torrent(page))

    calls = _calls_per_url(monkeypatch, handler)

    assert eztv._fetch_single_page(0) == [{'imdb_id': '0', 'season': 1, 'episode': 0,
                                           'filename': 'p0.mkv', 'magnet_url': 'm0', 'seeds': 1}]
    assert calls[eztv.API_URLS[1]] == 1, "should fall over to the next mirror immediately"
    assert sleeps == [], f"expected no backoff sleeping, got {sleeps}"


def test_all_mirrors_retired_fails_fast(monkeypatch):
    """With the pool empty, remaining pages return immediately."""
    _reset_pool()

    def handler(url, page):
        raise eztv.requests.exceptions.ReadTimeout()

    calls = _calls_per_url(monkeypatch, handler)

    assert eztv._fetch_single_page(0) == []
    assert sum(calls.values()) == len(eztv.API_URLS), "each mirror tried once"

    assert eztv._fetch_single_page(1) == []
    assert sum(calls.values()) == len(eztv.API_URLS), "no mirror should be retried once all are dead"


def test_retired_mirrors_are_restored_for_a_subsequent_run(monkeypatch):
    """Retirement lasts one run; the next run gets the full pool back."""
    _reset_pool()
    dead_url = eztv.API_URLS[0]

    def handler(url, page):
        if url == dead_url:
            raise eztv.requests.exceptions.ReadTimeout()
        return _MirrorResp(200, _torrent(page))

    calls = _calls_per_url(monkeypatch, handler)

    eztv.fetch_eztv_data(1)
    assert calls[dead_url] == 1

    eztv.fetch_eztv_data(1)
    assert calls[dead_url] == 2, "new run should retry a mirror retired in the previous run"


def test_http_error_does_not_retire_a_mirror(monkeypatch):
    """A server-side HTTP error is not proof the mirror is unreachable."""
    _reset_pool()
    flaky_url = eztv.API_URLS[0]

    def handler(url, page):
        if url == flaky_url:
            return _MirrorResp(500, {})
        return _MirrorResp(200, _torrent(page))

    calls = _calls_per_url(monkeypatch, handler)

    assert eztv._fetch_single_page(0)
    assert eztv._fetch_single_page(1)
    assert calls[flaky_url] == 2, "an HTTP 500 should not remove the mirror from the pool"
