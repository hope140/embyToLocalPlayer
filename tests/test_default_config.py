"""Exercise the distributed INI independently of any personal override."""
import os
import unittest
from configparser import ConfigParser
from pathlib import Path
from unittest import mock

from utils import http_server, tools
from utils.clouddrive2_gateway import CloudDrive2Gateway
from utils.emby_session_api import remote_control_enabled


ROOT = Path(__file__).resolve().parents[1]


class DefaultConfigTests(unittest.TestCase):
    def setUp(self):
        self.ini = ConfigParser()
        self.ini.read_string((ROOT / 'embyToLocalPlayer_config.ini').read_text(encoding='utf-8-sig'))
        raw = mock.patch.object(tools.configs, 'raw', self.ini)
        raw.start()
        self.addCleanup(raw.stop)

    def test_mpv_can_be_found_on_path_without_a_fixed_install_directory(self):
        with mock.patch.object(tools.os.path, 'isfile', return_value=False), \
                mock.patch.object(tools.shutil, 'which', return_value='mpv') as which:
            self.assertEqual(tools.resolve_mpv_executable('test.mkv', check_exists=True), 'mpv')
            which.assert_called_once_with('mpv')
            which.side_effect = lambda exe: exe if tools.is_mpvnet(exe) else None
            fallback = tools.resolve_mpv_executable('test.mkv', check_exists=True)
            self.assertTrue(tools.is_mpvnet(fallback))

    def test_example_paths_and_version_preferences_are_not_active(self):
        for section in ('src', 'dst'):
            self.assertFalse(self.ini.items(section))
        self.assertEqual(tools.translate_path_by_ini('/media/115/test.mkv'), '/media/115/test.mkv')
        self.assertFalse(self.ini.get('clouddrive2', 'path_map'))
        self.assertFalse(self.ini.getboolean('clouddrive2', 'enable'))
        # Rebuilding the entire process environment loses empty variables on Windows.
        with mock.patch('utils.clouddrive2_gateway.os', wraps=os) as gateway_os:
            gateway_os.environ = {'ETLP_CLOUDDRIVE2_TOKEN': 'fixture'}
            self.assertIsNone(CloudDrive2Gateway()._client_from_config())
        self.assertFalse(tools.configs.ini_str_split('dev', 'version_prefer'))
        self.assertFalse(tools.select_player_by_path('/media/shows/test.mkv'))
        self.assertFalse(tools.force_disk_mode_by_path('/media/shows/test.mkv'))

    def test_template_enables_playlists_for_unqualified_and_dotted_hosts(self):
        for host in ('nas:8096', 'media.example.org', '127.0.0.1:8096'):
            with self.subTest(host=host), \
                    mock.patch.object(http_server, 'get_player_cmd', return_value=['mpv', 'test.mkv']), \
                    mock.patch.object(http_server, 'ThreadWithReturnValue') as fetch, \
                    mock.patch.object(http_server, 'PlayerManager') as manager:
                episode = dict(netloc=host, media_path='test.mkv', file_path='test.mkv',
                               media_title='test', mount_disk_mode=False, sub_file=None)
                fetch.return_value.join.return_value = [episode]
                manager.return_value.player_kwargs = {'mpv': object()}
                http_server.start_play(episode)
                fetch.return_value.start.assert_called_once()
                manager.return_value.playlist_add.assert_called_once_with(eps_data=[episode])
        self.assertEqual(self.ini.getint('playlist', 'item_limit'), -1)
        self.assertEqual(self.ini.getfloat('playlist', 'prefetch_percent'), 100)
        self.assertFalse(self.ini.get('playlist', 'prefetch_host'))

    def test_remote_control_and_progress_are_enabled_with_local_listener(self):
        self.assertTrue(remote_control_enabled())
        self.assertTrue(self.ini.getboolean('emby', 'update_progress'))
        self.assertTrue(self.ini.getboolean('dev', 'playing_feedback_enable'))
        self.assertTrue(self.ini.getboolean('dev', 'listen_on_localhost'))
        self.assertFalse(self.ini.getboolean('dev', 'skip_certificate_verify'))
        self.assertFalse(self.ini.get('dev', 'http_server_token'))
        self.assertFalse(self.ini.get('clouddrive2', 'api_token'))

    def test_legacy_migration_leaves_template_untouched(self):
        with mock.patch.object(tools.configs, 'backup_ini_file') as backup, \
                mock.patch.object(tools.configs, 'overwrite_value_to_ini') as write:
            tools.configs.necessary_setting_when_server_start()
        backup.assert_not_called()
        write.assert_not_called()


if __name__ == '__main__':
    unittest.main()
