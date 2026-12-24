"""Synthetic railway responses only. The transport is disabled for every test."""
import json
import unittest
from unittest.mock import Mock, patch

from main import Config, Const
from py12306.app import Dict
from py12306.helpers.api import API_USER_LOGIN, API_CONFIRM_SINGLE_FOR_QUEUE
from py12306.order.order import Order
from py12306.query.job import Job
from py12306.user.job import UserJob


def reply(data=None, status=200, html=''):
    response = Mock(status_code=status, text=html)
    response.json.return_value = Dict(data or {})
    return response


class RailwayTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch('requests.Session.send', side_effect=AssertionError('Network disabled')))
        self.enterContext(patch.object(Config, 'CONFIG_FILE', 'env.py.example'))
        self.enterContext(patch('py12306.config.create_thread_and_run'))
        for key in ('OUT_PUT_LOG_TO_FILE_ENABLED', 'CLUSTER_ENABLED', 'IS_DEBUG'):
            self.enterContext(patch.object(Config(), key, False))
        self.enterContext(patch.object(Const, 'IS_TEST', False))
        self.user = UserJob({'user_name': 'fixture'})
        self.user.session = Mock()
        self.job = Job(dict(stations=dict(left='北京南', arrive='上海虹桥'), members=['测试']),
                       Mock(interval={'min': 1, 'max': 2}))
        self.job.refresh_station(self.job.stations[0])
        self.job.left_date = '2030-01-02'
        self.job.ticket_info = [''] * 34
        self.job.ticket_info[3] = 'G1'
        self.job.set_seat('二等座')
        self.order = Order(self.job, self.user)
        self.form = dict(leftTicketStr='sample', purpose_codes='00', train_location='QY',
                         key_check_isChange='fixture', queryLeftTicketRequestDTO=dict(
                             train_no='train', station_train_code='G1', from_station='VNP', to_station='AOH'))
        self.page = ('var globalRepeatSubmitToken = "sample";\nvar ticketInfoForPassengerForm = '
                     + json.dumps(self.form, indent=2) + '; var orderRequestDTO = {};')
        self.post = self.user.session.post
        self.success = self.enterContext(patch.object(self.order, 'order_did_success'))
        self.job.destroy = Mock()

    def test_no_ticket_exchange_without_identity(self):
        with patch.object(self.user, 'auth_uamtk', return_value=False), \
                patch.object(self.user, 'auth_uamauthclient') as exchange:
            self.assertFalse(self.user.finish_login())
            exchange.assert_not_called()
            self.assertFalse(self.user.is_ready)

    def test_qr_uses_url_and_requires_profile(self):
        with patch.object(self.user, 'auth_uamtk', return_value='fixture'), \
                patch.object(self.user, 'auth_uamauthclient', return_value='fixture'), \
                patch.object(self.user, 'get_user_info', return_value=False):
            self.assertFalse(self.user.finish_login(qr=True))
            self.user.session.get.assert_called_once_with(API_USER_LOGIN['url'], allow_redirects=True)
            self.assertFalse(self.user.is_ready)

    def test_qr_does_not_require_captcha_provider(self):
        from py12306.app import App
        with patch.object(Config(), 'AUTO_CODE_PLATFORM', ''), patch.object(Config(), 'AUTO_CODE_ACCOUNT', {}), \
                patch.object(Config(), 'USER_ACCOUNTS', [dict(type='qr')]):
            self.assertTrue(App.check_auto_code())

    def test_empty_jobs_still_check_passengers(self):
        with patch.object(Config(), 'QUERY_JOBS', []), \
                patch.object(self.user, 'auth_uamtk', return_value='fixture'), \
                patch.object(self.user, 'auth_uamauthclient', return_value='fixture'), \
                patch.object(self.user, 'get_user_info', return_value=True), \
                patch.object(self.user, 'can_access_passengers', return_value=True) as check:
            self.assertTrue(self.user.finish_login(qr=True))
            check.assert_called_once()
            self.assertTrue(self.user.is_ready)

    def test_passenger_check_rejects_anonymous_response(self):
        with patch.object(Config(), 'REQUEST_MAX_RETRY', 1), patch('py12306.user.job.stay_second'):
            for anonymous, people, expected in [('true', [], False), ('false', [], True),
                                                 ('false', [{}], False),
                                                 ('false', [{'passenger_name': 'fixture'}], True)]:
                self.post.return_value = reply(dict(status=True, data=dict(
                    noLogin=anonymous, normal_passengers=people)))
                self.assertEqual(self.user.can_access_passengers(), expected)

    def test_invalid_qr_response_stops_poll(self):
        self.post.return_value = reply()
        with patch.object(self.user, 'prepare_login_session'), \
                patch.object(self.user, 'download_code', return_value=('sample', 'unused')):
            self.user.type = 'qr'
            self.assertFalse(self.user.handle_login())
            self.assertFalse(self.user.is_alive)
        self.post.assert_called_once()

    def test_init_redirect_clears_state(self):
        self.user.global_repeat_submit_token = 'stale'
        self.post.return_value = reply(status=302)
        self.assertFalse(self.user.request_init_dc_page()[0])
        self.assertIsNone(self.user.global_repeat_submit_token)
        self.assertFalse(self.post.call_args.kwargs['allow_redirects'])

    def test_malformed_init(self):
        self.post.return_value = reply(html='var ticketInfoForPassengerForm = {};')
        self.assertFalse(self.user.request_init_dc_page()[0])
        self.assertIsNone(self.user.ticket_info_for_passenger_form)

    def test_wrong_station_cannot_continue(self):
        self.post.side_effect = [reply({'data': '0'}), reply(html=self.page.replace('AOH', 'SHH'))]
        self.assertFalse(self.order.order())
        self.assertEqual(self.post.call_count, 2)
        self.assertTrue(self.user.order_review_required)

    def test_test_mode_never_submits(self):
        with patch.object(Const, 'IS_TEST', True):
            self.assertFalse(self.order.order())
            self.post.assert_not_called()

    def test_missing_standing_count(self):
        self.user.ticket_info_for_passenger_form = self.form
        self.job.set_seat('无座')
        self.post.return_value = reply(dict(status=True, data={'ticket': '2'}))
        self.assertFalse(self.order.get_queue_count())

    def test_pending_order_blocks_retries(self):
        self.post.return_value = reply(dict(messages=['未处理订单']))
        self.assertFalse(self.order.order())
        self.assertTrue(self.user.order_review_required)
        self.assertFalse(self.job.do_order(self.user))
        self.post.assert_called_once()

    def test_unknown_confirmation_stops(self):
        self.user.ticket_info_for_passenger_form = self.form
        self.post.return_value = reply(status=None)
        self.assertFalse(self.order.confirm_single_for_queue())
        self.assertTrue(self.user.order_review_required)
        self.success.assert_not_called()

    def simulate_queue(self, data):
        self.post.side_effect = [
            reply(dict(data='0')), reply(html=self.page),
            reply(dict(data=dict(submitStatus=True, ifShowPassCode='N'))),
            reply(dict(status=True, data=dict(ticket='2,0', countT='0'))),
            reply(dict(status=True, data=dict(submitStatus=True))),
        ]
        self.user.session.get.return_value = reply(dict(status=True, data=data))
        result = self.order.order()
        self.assertEqual(self.post.call_args.args[0], API_CONFIRM_SINGLE_FOR_QUEUE)
        self.assertEqual(self.post.call_count, 5)
        self.assertTrue(self.user.order_review_required)
        return result

    def test_queue_without_id_stops(self):
        self.assertFalse(self.simulate_queue(dict(waitTime=-1)))
        self.success.assert_not_called()

    def test_order_id_is_required_for_success(self):
        self.assertTrue(self.simulate_queue(dict(orderId='fixture-only')))
        self.success.assert_called_once()
        self.assertEqual(self.order.order_id, 'fixture-only')

    def test_changed_numeric_account_invalidates_old_passengers(self):
        from py12306.user.user import User
        from py12306.query.query import Query
        old = dict(key=0, user_name='previous')
        user = UserJob(old)
        self.job.account_key = '0'
        self.job.passengers = [{'name': 'old'}]
        with patch.object(User(), 'users', [user]), patch.object(Query(), 'jobs', [self.job]), \
                patch.object(User(), 'user_accounts', [dict(key=0, user_name='new')]), \
                patch('py12306.user.user.create_thread_and_run'):
            User().refresh_users([old])
            self.assertFalse(user.is_alive)
            self.assertEqual(self.job.passengers, [])
            self.assertEqual(User.get_user(0).user_name, 'new')

    def test_parallel_order_is_blocked(self):
        with self.user.order_lock:
            self.assertFalse(self.job.do_order(self.user))
        self.post.assert_not_called()
