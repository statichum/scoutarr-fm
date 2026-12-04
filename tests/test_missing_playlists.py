import copy
import sys
import unittest
from contextlib import ExitStack, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import scoutarr
import listenbrainz_core


def http_error(status):
    response = requests.Response()
    response.status_code = status
    return requests.HTTPError(response=response)


class MissingPlaylistTests(unittest.TestCase):
    def setUp(self):
        self.state = {user: {'weekly_playlists': {
            'missing': {'week_id': '2026-W38', 'plex_created': False},
            'available': {'week_id': '2026-W39', 'plex_created': False},
        }} for user in ('chris', 'steve')}
        self.calls = []
        self.created = []
        self.status = 404
        self.now = 1000000
        self.cf_error = False

    def run_sync(self):
        def save(state):
            self.state = copy.deepcopy(state)

        def fetch(cfg, playlist_id, **kwargs):
            self.calls.append((cfg['listenbrainz']['username'], playlist_id))
            if playlist_id == 'missing' and self.status:
                raise http_error(self.status)
            return {'title': 'Weekly Exploration, week of 2026-11-09 Mon', 'track': []}

        def config(path):
            return {'listenbrainz': {'username': path.stem, 'weekly-exploration': True,
                                    'collaborative-filtering': self.cf_error},
                    'plex': {'enabled': True}, 'lidarr': {'enabled': self.cf_error}}

        with ExitStack() as stack, redirect_stdout(StringIO()):
            mocks = {
                'list_config_files': lambda: [Path('chris.yaml'), Path('steve.yaml')],
                'load_yaml': config,
                'load_state': lambda: copy.deepcopy(self.state),
                'save_state': save,
                'lb_get_weekly_exploration_playlists': lambda *a, **kw: [
                    {'mbid': 'current', 'title': 'Weekly Exploration, week of 2026-11-09 Mon',
                     'date': '2026-11-09T00:00:00Z'}],
                'lb_get_playlist': fetch,
                'plex_run_playlists': lambda cfg, contract, **kw: self.created.append(
                    (cfg['listenbrainz']['username'], contract['weekly']['previous']['mbid'])) or True,
            }
            for name, value in mocks.items():
                stack.enter_context(patch.object(scoutarr, name, value))
            stack.enter_context(patch.object(scoutarr.time, 'time', return_value=self.now))
            stack.enter_context(patch.object(scoutarr, 'lb_get_cf_artists', side_effect=RuntimeError('CF unavailable')))
            scoutarr.main()

    def test_missing_archive_does_not_block_other_playlists_or_users(self):
        for status in (404, 410):
            with self.subTest(status=status):
                self.setUp()
                self.status = status
                self.run_sync()
                self.assertEqual(self.created, [('chris', 'available'), ('steve', 'available')])
                for user in self.state.values():
                    self.assertEqual(user['created_plex_weeks'], ['2026-W39'])
                    self.assertFalse(user['weekly_playlists']['missing']['plex_created'])
                    self.assertEqual(user['weekly_playlists']['missing']['missing_http_status'], status)
                self.calls.clear()
                self.run_sync()
                self.assertFalse(any(pid == 'missing' for _, pid in self.calls))

    def test_recovery_after_cooldown(self):
        self.run_sync()
        self.now += scoutarr.MISSING_PLAYLIST_RECHECK_SECONDS + 1
        self.status = None
        self.run_sync()
        for user in self.state.values():
            info = user['weekly_playlists']['missing']
            self.assertTrue(info['plex_created'])
            self.assertNotIn('missing_retry_after', info)
            self.assertNotIn('missing_http_status', info)

    def test_other_errors_are_not_treated_as_missing(self):
        for status in (401, 403, 429, 500):
            with self.subTest(status=status):
                self.setUp()
                self.status = status
                with self.assertRaises(requests.HTTPError):
                    self.run_sync()
                self.assertNotIn('missing_retry_after', self.state['chris']['weekly_playlists']['missing'])

    def test_progress_survives_later_cf_failure(self):
        self.cf_error = True
        with self.assertRaisesRegex(RuntimeError, 'CF unavailable'):
            self.run_sync()
        user = self.state['chris']
        self.assertIn('missing_retry_after', user['weekly_playlists']['missing'])
        self.assertEqual(user['created_plex_weeks'], ['2026-W39'])

    def test_http_error_log_keeps_status(self):
        response = requests.Response()
        response.status_code = 404
        with patch.object(listenbrainz_core.requests, 'get', return_value=response), \
             patch.object(listenbrainz_core, 'log') as log:
            with self.assertRaises(requests.HTTPError):
                listenbrainz_core.lb_get_with_backoff('https://example.test', headers={})
        self.assertFalse(any('unknown' in call.args[0] for call in log.call_args_list))


if __name__ == '__main__':
    unittest.main()
