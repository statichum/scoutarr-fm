import copy
import sys
import unittest
from contextlib import ExitStack, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch, Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import scoutarr
import plex_sidecar


def meta(pid, date, week='2026-11-09'):
    return {'mbid': pid, 'date': date, 'title': f'Weekly Exploration, week of {week} Mon'}


class SameWeekTests(unittest.TestCase):
    def setUp(self):
        self.listing = [meta('b', '2026-11-29T17:36:32Z'), meta('a', '2026-11-29T17:36:27Z')]
        self.state = {}
        self.created = []
        self.imported = []
        self.plex_success = True

    def run_sync(self):
        def save(state):
            self.state = copy.deepcopy(state)

        def create(cfg, contract, **kw):
            self.created.append(copy.deepcopy(contract['weekly']['previous']))
            return self.plex_success

        cfg = {'listenbrainz': {'username': 'chris', 'weekly-exploration': True},
               'plex': {'enabled': True}, 'lidarr': {'enabled': True}}
        with ExitStack() as stack, redirect_stdout(StringIO()):
            replacements = {
                'list_config_files': lambda: [Path('chris.yaml')],
                'load_yaml': lambda _: cfg,
                'load_state': lambda: copy.deepcopy(self.state),
                'save_state': save,
                'lb_get_weekly_exploration_playlists': lambda *a, **kw: self.listing,
                'lb_get_playlist': lambda cfg, pid, **kw: {'title': next(x['title'] for x in self.listing if x['mbid'] == pid)},
                'lb_extract_tracks_from_playlist': lambda _: [],
                'lb_extract_artists_from_playlist': lambda *a, **kw: [{'mbid': 'artist', 'name': 'Artist'}],
                'plex_run_playlists': create,
                'lidarr_run_import': lambda cfg, contract, **kw: self.imported.append(contract['weekly']['current']['mbid']),
            }
            for name, value in replacements.items():
                stack.enter_context(patch.object(scoutarr, name, value))
            scoutarr.main()

    def test_older_same_week_imported_once_and_latest_held(self):
        self.run_sync()
        self.assertEqual([(p['mbid'], p['variant']) for p in self.created], [('a', 'A')])
        self.assertEqual(self.imported, ['b'])
        self.run_sync()
        self.assertEqual(len(self.created), 1)
        self.assertEqual(self.imported, ['b'])
        self.listing.append(meta('c', '2026-12-06T00:00:00Z', '2026-11-16'))
        self.run_sync()
        self.assertEqual([(p['mbid'], p['variant']) for p in self.created], [('a', 'A'), ('b', 'B')])
        self.assertEqual(self.imported, ['b', 'c'])

    def test_regular_weekly_behaviour_and_names_unchanged(self):
        self.listing = [meta('b', '2026-11-16T00:00:00Z', '2026-11-16'), meta('a', '2026-11-09T00:00:00Z')]
        self.run_sync()
        self.assertEqual([(p['mbid'], p['variant']) for p in self.created], [('a', None)])
        self.assertEqual(self.imported, ['b'])

    def test_week_completion_does_not_hide_new_id(self):
        self.run_sync()
        self.listing.append(meta('c', '2026-11-29T18:00:00Z'))
        self.run_sync()
        self.assertEqual([p['mbid'] for p in self.created], ['a', 'b'])
        self.assertEqual(self.imported, ['b', 'c'])

    def test_unsuccessful_plex_creation_remains_retryable(self):
        self.plex_success = False
        self.run_sync()
        self.assertFalse(self.state['chris']['weekly_playlists']['a']['plex_created'])
        self.plex_success = True
        self.run_sync()
        self.assertTrue(self.state['chris']['weekly_playlists']['a']['plex_created'])

    def test_offsets_are_compared_as_instants(self):
        self.listing = [meta('b', '2026-11-29T19:00:00+02:00'), meta('a', '2026-11-29T17:30:00Z')]
        self.run_sync()
        self.assertEqual(self.imported, ['a'])
        self.assertEqual(self.created[0]['mbid'], 'b')

    def test_labels_stay_stable_when_listing_changes(self):
        self.run_sync()
        self.listing.reverse()
        self.run_sync()
        entries = self.state['chris']['weekly_playlists']
        self.assertEqual(entries['a']['variant'], 'A')
        self.assertEqual(entries['b']['variant'], 'B')


class PlexNamingTests(unittest.TestCase):
    def test_variant_name_and_success_result(self):
        cfg = {'plex': {'enabled': True, 'plex-url': 'http://plex', 'plex-token': 'test',
                        'plex-library': 'Music', 'pl-name': 'Weekly'}}
        contract = {'weekly': {'previous': {'week_id': '2026-W46', 'variant': 'A',
                    'tracks': [{'artist': 'Artist', 'title': 'Song', 'album': 'Album'}]}}}
        hit = plex_sidecar.PlexTrack('1', 'Song', 'Artist', 'Album', '')
        with patch.object(plex_sidecar, '_plex_machine_id', return_value='server'), \
             patch.object(plex_sidecar, '_plex_section_id', return_value='2'), \
             patch.object(plex_sidecar, '_plex_search_track', return_value=[hit]), \
             patch.object(plex_sidecar, '_plex_playlists', return_value=[]), \
             patch.object(plex_sidecar.requests, 'post') as post, redirect_stdout(StringIO()):
            self.assertTrue(plex_sidecar.plex_run_playlists(cfg, contract))
            self.assertEqual(post.call_args.kwargs['params']['title'], 'Weekly 2026-W46 A')

    def test_no_matches_returns_false(self):
        cfg = {'plex': {'enabled': True, 'plex-url': 'http://plex', 'plex-token': 'test', 'plex-library': 'Music'}}
        with patch.object(plex_sidecar, '_plex_machine_id', return_value='server'), \
             patch.object(plex_sidecar, '_plex_section_id', return_value='2'), \
             patch.object(plex_sidecar.requests, 'post') as post, redirect_stdout(StringIO()):
            self.assertFalse(plex_sidecar.plex_run_playlists(cfg, {'weekly': {'previous': {'tracks': []}}}))
            post.assert_not_called()


if __name__ == '__main__':
    unittest.main()
