"""Offline regression tests for the local deployment."""
import datetime
import io
import unittest
from unittest.mock import Mock, patch

import requests

from main import Config, Const, Query, Web
from py12306.app import Dict
from py12306.helpers.request import Request
from py12306.query.job import Job
from py12306.user.job import UserJob


class LocalTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(Config, 'CONFIG_FILE', 'env.py.example'))
        self.enterContext(patch('py12306.config.create_thread_and_run'))
        self.config = Config()
        for target, key, value in [(self.config, 'OUT_PUT_LOG_TO_FILE_ENABLED', 0),
                                   (self.config, 'CLUSTER_ENABLED', 0),
                                   (Const, 'IS_TEST', True)]:
            self.enterContext(patch.object(target, key, value))
        self.enterContext(patch('requests.Session.send', side_effect=AssertionError('Unexpected network')))
        self.query = Mock(interval={'min': 1, 'max': 1})
        self.job = Job(dict(stations={'left': '北京南', 'arrive': '上海虹桥'},
                            members=['测试'], seats=[], period={'from': '08:30'}), self.query)
        self.job.refresh_station(self.job.stations[0])
        self.row = [''] * 34
        self.row[1], self.row[3], self.row[6:9] = '预订', 'G1', ['VNP', 'AOH', '08:30']
        self.row[11], self.row[13], self.row[30] = 'Y', '20261222', '有'

    def test_requests_html_hook(self):
        session = Request()
        r = requests.Response()
        r._content = b'{"data":{"result":["ok"]}}'
        for hook in session.hooks['response']:
            r = hook(r)
        self.assertEqual(r.json().get('data.result'), ['ok'])

    def test_no_network_on_init(self):
        with patch.object(self.config, 'QUERY_JOBS', [{}]):
            Query().update_query_jobs()

    def test_init_failure_does_not_recurse(self):
        q = Query()
        with patch.object(q, 'session') as session, patch.object(q, 'api_type', None):
            session.get.return_value.status_code = 503
            self.assertIsNone(q.get_query_api_type())
            session.get.assert_called_once()

    def test_station_time_and_short_rows(self):
        wrong = self.row.copy()
        wrong[7] = 'SHH'
        early = self.row.copy()
        early[8] = '08:29'
        rows = ['broken', None, '|'.join(wrong), '|'.join(early), '|'.join(self.row)]
        r = Mock(status_code=200)
        r.json.return_value = Dict(data={'result': rows})
        with patch.object(self.job, 'handle_seats') as handle:
            self.job.handle_response(r)
            handle.assert_called_once_with(self.job.allow_seats, self.row)
        self.assertIn('二等座', self.job.allow_seats)
        self.assertEqual(self.job.from_time, datetime.timedelta(hours=8, minutes=30))

    def test_invalid_seat_and_count(self):
        self.job.handle_seats(['未知', '二等座'], [''])
        for count in ['0', '候补', '*', '无', '--', '']:
            self.assertFalse(self.job.is_has_ticket_by_seat(count))

    def test_success_stops_after_first_seat(self):
        self.job.ticket_info = self.row
        self.row[31] = '有'
        with patch.object(Const, 'IS_TEST', False), patch('py12306.query.job.User') as users, \
                patch('py12306.query.job.Event'), patch.object(self.job, 'do_order', return_value=True) as submit:
            users.is_empty.return_value = False
            users.get_user.return_value.key = 'test'
            self.job.handle_seats(['二等座', '一等座'], self.row)
            submit.assert_called_once()
            self.assertFalse(self.job.is_alive)

    def test_query_without_members_never_orders(self):
        self.job.ticket_info = self.row
        self.job.members = []
        with patch.object(Const, 'IS_TEST', False), patch.object(self.job, 'do_order') as submit:
            self.job.handle_seats(['二等座'], self.row)
            submit.assert_not_called()

    def test_conflicting_berth_code_blocks_order(self):
        self.job.ticket_info = self.row
        self.row[33] = '有'
        with patch.object(Const, 'IS_TEST', False), patch('py12306.query.job.User.is_empty', return_value=False), \
                patch.object(self.job, 'do_order') as submit:
            self.job.handle_seats(['动卧'], self.row)
            submit.assert_not_called()

    def test_failed_passengers_stop_order(self):
        with patch.object(self.job, 'check_passengers', return_value=False), patch('py12306.query.job.Order') as order:
            self.assertFalse(self.job.do_order(UserJob({})))
            order.assert_not_called()

    def test_passenger_retry_limit(self):
        user = UserJob({})
        with patch.object(user, '_load_passengers', return_value=[]) as load:
            self.assertEqual(user.get_user_passengers(), [])
            self.assertEqual(load.call_count, self.config.REQUEST_MAX_RETRY)

    def test_login_page_failure(self):
        user = UserJob({})
        with patch.object(user.session, 'get', return_value=Mock(status_code=503)) as get:
            with self.assertRaises(RuntimeError):
                user.prepare_login_session()
            get.assert_called_once()

    def test_web_boundary(self):
        c = Web().session.test_client()
        self.assertEqual(c.get('/', headers={'Host': 'example.org'}).status_code, 400)
        self.assertEqual(c.get('/users').status_code, 401)
        self.assertEqual(c.post('/login', json=[]).status_code, 400)
        with patch.object(self.config, 'WEB_USER', {'username': 'demo', 'password': 'test-only'}):
            token = c.post('/login', json=self.config.WEB_USER).get_json()['access_token']
            self.assertEqual(c.get('/user/info', headers={'Authorization': 'Bearer '+token}).status_code, 200)

    def test_console_welcome(self):
        from py12306.log.common_log import CommonLog
        with patch('sys.stdout', new_callable=io.StringIO) as output:
            CommonLog.print_welcome()
            self.assertIn('py12306', output.getvalue())

    def test_invalid_log_bytes(self):
        from py12306.helpers.func import get_file_total_line_num
        with patch('builtins.open', side_effect=lambda *a, **kw: io.TextIOWrapper(io.BytesIO(b'x\xff\ny'), encoding=kw['encoding'], errors=kw.get('errors'))):
            self.assertEqual(get_file_total_line_num('unused'), 2)
