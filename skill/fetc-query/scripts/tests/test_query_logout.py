import sys, unittest
from pathlib import Path
from unittest import mock
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import fetc_query


class LogoutTests(unittest.TestCase):
    def run_logout(self, replies):
        calls = []
        def fake(tab, js, timeout=30):
            calls.append(js)
            return replies.pop(0)
        with mock.patch.object(fetc_query, 'run_js', fake), mock.patch.object(fetc_query.time, 'sleep'):
            return fetc_query.logout('12', wait=5), calls

    def test_clicks_once_and_waits_for_member_page_to_go(self):
        out, calls = self.run_logout([{'clicked': True},
                                      {'path': '/Member', 'ready': True, 'logout_link': True},
                                      {'path': '/', 'ready': True, 'logout_link': False}])
        self.assertEqual(out, {'state': 'logged_out'})
        self.assertEqual(sum(js is fetc_query.LOGOUT_CLICK for js in calls), 1)

    def test_no_visible_link_means_already_logged_out(self):
        out, calls = self.run_logout([{'clicked': False, 'path': '/'}])
        self.assertEqual(out, {'state': 'already_logged_out'})
        self.assertEqual(len(calls), 1)

    def test_other_site_is_refused(self):
        out, _ = self.run_logout([{'error': 'not_fetc'}])
        self.assertEqual(out, {'state': 'error', 'error': 'not_fetc'})

    def test_never_clicks_twice_when_not_confirmed(self):
        stuck = {'path': '/Member', 'ready': True, 'logout_link': True}
        with mock.patch.object(fetc_query.time, 'time', side_effect=[0, 1, 2, 99]):
            out, calls = self.run_logout([{'clicked': True}, stuck, stuck])
        self.assertEqual(out['state'], 'not_confirmed')
        self.assertEqual(sum(js is fetc_query.LOGOUT_CLICK for js in calls), 1)

    def test_cli(self):
        with mock.patch.object(fetc_query, 'logout', return_value={'state': 'logged_out'}) as m, \
             mock.patch('builtins.print') as p:
            self.assertEqual(fetc_query.main(['logout', '12']), 0)
        m.assert_called_once_with('12')
        with self.assertRaises(SystemExit):
            fetc_query.main(['logout', 'abc'])


if __name__ == '__main__':
    unittest.main()
