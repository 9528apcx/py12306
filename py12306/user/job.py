import base64
import subprocess
import sys
import pickle
import re
from os import path

from py12306.cluster.cluster import Cluster
from py12306.helpers.api import *
from py12306.app import *
from py12306.helpers.auth_code import AuthCode
from py12306.helpers.event import Event
from py12306.helpers.func import *
from py12306.helpers.request import Request
from py12306.helpers.type import UserType
from py12306.helpers.qrcode import print_qrcode
from py12306.log.order_log import OrderLog
from py12306.log.user_log import UserLog
from py12306.log.common_log import CommonLog
from py12306.order.order import Browser


class UserJob:
    # heartbeat = 60 * 2  # 心跳保持时长
    is_alive = True
    check_interval = 5
    key = None
    user_name = ''
    password = ''
    type = 'qr'
    user = None
    info = {}  # 用户信息
    last_heartbeat = None
    is_ready = False
    user_loaded = False  # 用户是否已加载成功
    passengers = []
    retry_time = 3
    retry_count = 0
    login_num = 0  # 尝试登录次数
    sleep_interval = {'min': 0.1, 'max': 5}

    # Init page
    global_repeat_submit_token = None
    ticket_info_for_passenger_form = None
    order_request_dto = None

    cluster = None
    lock_init_user_time = 3 * 60
    cookie = False

    def __init__(self, info):
        self.cluster = Cluster()
        self.order_lock = threading.Lock()
        self.order_review_required = False
        self.init_data(info)

    def init_data(self, info):
        self.session = Request()
        self.session.add_response_hook(self.response_login_check)
        self.key = str(info.get('key'))
        self.user_name = info.get('user_name')
        self.password = info.get('password')
        self.type = info.get('type')

    def update_user(self):
        from py12306.user.user import User
        self.user = User()
        self.load_user()

    def run(self):
        # load user
        self.update_user()
        self.start()

    def start(self):
        """
        检测心跳
        :return:
        """
        while True and self.is_alive:
            app_available_check()
            if Config().is_slave():
                self.load_user_from_remote()
            else:
                if Config().is_master() and not self.cookie: self.load_user_from_remote()  # 主节点加载一次 Cookie
                self.check_heartbeat()
            if Const.IS_TEST: return
            stay_second(self.check_interval)

    def check_heartbeat(self):
        # 心跳检测
        if self.get_last_heartbeat() and (time_int() - self.get_last_heartbeat()) < Config().USER_HEARTBEAT_INTERVAL:
            return True
        # 只有主节点才能走到这
        if self.is_first_time() or not self.check_user_is_login() or not self.can_access_passengers():
            if not self.load_user() and not self.handle_login(): return

        self.user_did_load()
        message = UserLog.MESSAGE_USER_HEARTBEAT_NORMAL.format(self.user_name, Config().USER_HEARTBEAT_INTERVAL)
        UserLog.add_quick_log(message).flush()

    def get_last_heartbeat(self):
        if Config().is_cluster_enabled():
            return int(self.cluster.session.get(Cluster.KEY_USER_LAST_HEARTBEAT, 0))

        return self.last_heartbeat

    def set_last_heartbeat(self, time=None):
        time = time if time != None else time_int()
        if Config().is_cluster_enabled():
            self.cluster.session.set(Cluster.KEY_USER_LAST_HEARTBEAT, time)
        self.last_heartbeat = time

    # def init_cookies
    def is_first_time(self):
        if Config().is_cluster_enabled():
            return not self.cluster.get_user_cookie(self.key)
        return not path.exists(self.get_cookie_path())

    def handle_login(self, expire=False):
        if expire: UserLog.print_user_expired()
        self.is_ready = False
        UserLog.print_start_login(user=self)
        if self.type == 'qr':
            try:
                return self.qr_login()
            except RuntimeError as exc:
                self.is_alive = False
                UserLog.add_quick_log(str(exc)).flush()
                return False
        else:
            return self.login2()

    def login(self):
        """
        获取验证码结果
        :return 权限校验码
        """
        data = {
            'username': self.user_name,
            'password': self.password,
            'appid': 'otn'
        }
        answer = AuthCode.get_auth_code(self.session)
        data['answer'] = answer
        self.prepare_login_session()
        response = self.session.post(API_BASE_LOGIN.get('url'), data)
        result = response.json()
        if str(result.get('result_code')) == '0':
            return self.finish_login()
        elif result.get('result_code') == 2:  # 账号之内错误
            # 登录失败，用户名或密码为空
            # 密码输入错误
            UserLog.add_quick_log(UserLog.MESSAGE_LOGIN_FAIL.format(result.get('result_message'))).flush()
        else:
            UserLog.add_quick_log(
                UserLog.MESSAGE_LOGIN_FAIL.format(result.get('result_message', result.get('message',
                                                                                          CommonLog.MESSAGE_RESPONSE_EMPTY_ERROR)))).flush()

        return False

    def qr_login(self):
        self.prepare_login_session()
        self.qr_viewer = None
        try:
            return self._poll_qr()
        finally:
            if self.qr_viewer:
                self.qr_viewer.stdin.close()
                self.qr_viewer.wait(timeout=5)

    def _poll_qr(self):
        image_uuid, png_path = self.download_code()
        refreshes = 0
        last_time = time_int()
        while self.is_alive:
            data = {
                'RAIL_DEVICEID': self.session.cookies.get('RAIL_DEVICEID'),
                'RAIL_EXPIRATION': self.session.cookies.get('RAIL_EXPIRATION'),
                'uuid': image_uuid,
                'appid': 'otn'
            }
            if self.qr_viewer and self.qr_viewer.poll() is not None:
                raise RuntimeError('扫码窗口已关闭')
            response = self.session.post(API_AUTH_QRCODE_CHECK.get('url'), data)
            result = response.json()
            try:
                result_code = int(result.get('result_code'))
            except (TypeError, ValueError):
                raise RuntimeError('二维码状态响应异常，请在铁路官网确认登录要求')
            if result_code == 0:
                time.sleep(get_interval_num(self.sleep_interval))
            elif result_code == 1:
                if self.qr_viewer:
                    print('confirm', file=self.qr_viewer.stdin, flush=True)
                UserLog.add_quick_log('请确认登录').flush()
                time.sleep(get_interval_num(self.sleep_interval))
            elif result_code == 2:
                break
            elif result_code == 3:
                try:
                    os.remove(png_path)
                except Exception as e:
                    UserLog.add_quick_log('无法删除文件: {}'.format(e)).flush()
                age = time_int() - last_time
                UserLog.add_quick_log(f'二维码已过期，已等待 {age} 秒').flush()
                if not self.qr_viewer or refreshes >= 3 or age < 5:
                    raise RuntimeError('请重新启动扫码登录')
                print('expired', file=self.qr_viewer.stdin, flush=True)
                refreshes += 1
                image_uuid, png_path = self.download_code()
                last_time = time_int()
            else:
                raise RuntimeError('无法确认二维码状态，请在铁路官网确认登录要求')
            if time_int() - last_time > 300:
                raise RuntimeError('扫码超时，请重新登录')
        else:
            return False
        try:
            os.remove(png_path)
        except Exception as e:
            UserLog.add_quick_log('无法删除文件: {}'.format(e)).flush()

        self.session.get(API_USER_LOGIN['url'], allow_redirects=True)
        return self.finish_login(qr=True)

    def finish_login(self, qr=False):
        self.is_ready = False
        token = self.auth_uamtk()
        name = self.auth_uamauthclient(token) if token else None
        if not name:
            UserLog.add_quick_log('铁路登录未完成，未取得用户身份').flush()
            return False
        if qr:
            self.session.get(API_USER_LOGIN['url'], allow_redirects=True)
        if not self.get_user_info():
            UserLog.add_quick_log('铁路登录未确认，获取用户信息失败').flush()
            return False
        self.login_did_success()
        if qr and not Config().QUERY_JOBS and not self.can_access_passengers():
            UserLog.add_quick_log('已确认身份，乘客接口暂未通过校验').flush()
        return True

    def login2(self):
        data = {
            'username': self.user_name,
            'password': self.password,
        }
        headers = {
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/94.0.4606.61 Safari/537.36",
                }
        self.session.headers.update(headers)
        cookies, post_data = Browser().request_init_slide2(self.session, data)
        if not cookies or not post_data:
            UserLog.add_quick_log("登录初始化失败，本次未提交").flush()
            return False
        for cookie in cookies:
            self.session.cookies.update({
                   cookie['name']: cookie['value']
            })
        response = self.session.post(API_BASE_LOGIN['url'], data=post_data,
                                     headers={'Content-Type': 'application/x-www-form-urlencoded'},
                                     allow_redirects=False)
        result = response.json()
        if str(result.get('result_code')) == '0':
            return self.finish_login()
        elif result.get('result_code') == 2:  # 账号之内错误
            # 登录失败，用户名或密码为空
            # 密码输入错误
            UserLog.add_quick_log(UserLog.MESSAGE_LOGIN_FAIL.format(result.get('result_message'))).flush()
        else:
            UserLog.add_quick_log(
                UserLog.MESSAGE_LOGIN_FAIL.format(result.get('result_message', result.get('message',
                                                                                          CommonLog.MESSAGE_RESPONSE_EMPTY_ERROR)))).flush()

        return False

    def download_code(self):
        try:
            UserLog.add_quick_log(UserLog.MESSAGE_QRCODE_DOWNLOADING).flush()
            response = self.session.post(API_AUTH_QRCODE_BASE64_DOWNLOAD.get('url'), data={'appid': 'otn'})
            result = response.json()
            if str(result.get('result_code')) == '0' and result.get('uuid') and result.get('image'):
                img_bytes = base64.b64decode(result.get('image'))
                try:
                    os.mkdir(Config().USER_DATA_DIR + '/qrcode')
                except FileExistsError:
                    pass
                png_path = path.normpath(Config().USER_DATA_DIR + '/qrcode/%d.png' % time.time_ns())
                with open(png_path, 'wb') as file:
                    file.write(img_bytes)
                    file.close()
                if os.name == 'nt':
                    if not self.qr_viewer:
                        self.qr_viewer = subprocess.Popen(
                            [sys.executable, '-m', 'py12306.helpers.qr_window'],
                            stdin=subprocess.PIPE, text=True, encoding='ascii',
                            creationflags=subprocess.CREATE_NO_WINDOW)
                    print(result['image'], file=self.qr_viewer.stdin, flush=True)
                else:
                    print_qrcode(png_path)
                UserLog.add_log(UserLog.MESSAGE_QRCODE_DOWNLOADED.format(png_path)).flush()
                if Config().EMAIL_ENABLED:
                    Notification.send_email_with_qrcode(Config().EMAIL_RECEIVER, '你有新的登录二维码啦!', png_path)
                self.retry_count = 0
                return result.get('uuid'), png_path
            raise KeyError('获取二维码失败: {}'.format(result.get('result_message')))
        except Exception as e:
            sleep_time = get_interval_num(self.sleep_interval)
            UserLog.add_quick_log(
                UserLog.MESSAGE_QRCODE_FAIL.format(e, sleep_time)).flush()
            time.sleep(sleep_time)
            self.retry_count += 1
            if self.retry_count >= Config().REQUEST_MAX_RETRY:
                self.retry_count = 0
                raise RuntimeError("二维码下载达到重试上限")
            return self.download_code()

    def check_user_is_login(self):
        retry = 0
        while retry < Config().REQUEST_MAX_RETRY:
            retry += 1
            response = self.session.get(API_USER_LOGIN_CHECK)
            is_login = response.json().get('data.is_login', False) == 'Y'
            if is_login:
                self.save_user()
                self.set_last_heartbeat()
                return self.get_user_info()  # 检测应该是不会维持状态，这里再请求下个人中心看有没有用，01-10 看来应该是没用  01-22 有时拿到的状态 是已失效的再加上试试
            time.sleep(get_interval_num(self.sleep_interval))
        return is_login

    def auth_uamtk(self):
        retry = 0
        while retry < Config().REQUEST_MAX_RETRY:
            retry += 1
            response = self.session.post(API_AUTH_UAMTK.get('url'), {'appid': 'otn'}, headers={
                'Referer': 'https://kyfw.12306.cn/otn/passport?redirect=/otn/login/userLogin',
                'Origin': 'https://kyfw.12306.cn'
            })
            result = response.json()
            if result.get('newapptk'):
                return result.get('newapptk')
            # TODO 处理获取失败情况
        return False

    def auth_uamauthclient(self, tk):
        retry = 0
        while retry < Config().REQUEST_MAX_RETRY:
            retry += 1
            response = self.session.post(API_AUTH_UAMAUTHCLIENT.get('url'), {'tk': tk})
            result = response.json()
            if result.get('username'):
                return result.get('username')
            # TODO 处理获取失败情况
        return False

    def prepare_login_session(self):
        response = self.session.get(API_LOGIN_PAGE, allow_redirects=False)
        if response.status_code != 200 or 'J-userName' not in response.text:
            raise RuntimeError('铁路登录页面不可用，请在官网确认服务状态')

    def login_did_success(self):
        """
        用户登录成功
        :return:
        """
        self.login_num += 1
        self.welcome_user()
        self.set_last_heartbeat()
        self.is_ready = True

    def welcome_user(self):
        UserLog.print_welcome_user(self)
        pass

    def get_cookie_path(self):
        return Config().USER_DATA_DIR + self.user_name + '.cookie'

    def update_user_info(self, info):
        self.info = {**self.info, **info}

    def get_name(self):
        return self.info.get('user_name', '')

    def save_user(self):
        if Config().is_master():
            self.cluster.set_user_cookie(self.key, self.session.cookies)
            self.cluster.set_user_info(self.key, self.info)
        with open(self.get_cookie_path(), 'wb') as f:
            pickle.dump(self.session.cookies, f)

    def did_loaded_user(self):
        """
        恢复用户成功
        :return:
        """
        UserLog.add_quick_log(UserLog.MESSAGE_LOADED_USER.format(self.user_name)).flush()
        if self.check_user_is_login() and self.can_access_passengers():
            UserLog.add_quick_log(UserLog.MESSAGE_LOADED_USER_SUCCESS.format(self.user_name)).flush()
            UserLog.print_welcome_user(self)
            self.user_did_load()
            return True
        else:
            UserLog.add_quick_log(UserLog.MESSAGE_LOADED_USER_BUT_EXPIRED).flush()
            self.set_last_heartbeat(0)
            return False

    def user_did_load(self):
        """
        用户已经加载成功
        :return:
        """
        self.is_ready = True
        if self.user_loaded: return
        self.user_loaded = True
        Event().user_loaded({'key': self.key})  # 发布通知

    def get_user_info(self):
        retry = 0
        while retry < Config().REQUEST_MAX_RETRY:
            retry += 1
            response = self.session.get(API_USER_INFO.get('url'))
            result = response.json()
            user_data = result.get('data.userDTO.loginUserDTO')
            # 子节点访问会导致主节点登录失效 TODO 可快考虑实时同步 cookie
            if isinstance(user_data, dict) and user_data.get('name'):
                self.update_user_info({**user_data, **{'user_name': user_data.get('name')}})
                self.save_user()
                return True
            time.sleep(get_interval_num(self.sleep_interval))
        return False

    def load_user(self):
        if Config().is_cluster_enabled(): return
        cookie_path = self.get_cookie_path()

        if path.exists(cookie_path):
            with open(self.get_cookie_path(), 'rb') as f:
                cookie = pickle.load(f)
                self.cookie = True
                self.session.cookies.update(cookie)
                return self.did_loaded_user()
        return None

    def load_user_from_remote(self):
        cookie = self.cluster.get_user_cookie(self.key)
        info = self.cluster.get_user_info(self.key)
        if Config().is_slave() and (not cookie or not info):
            while True:  # 子节点只能取
                UserLog.add_quick_log(UserLog.MESSAGE_USER_COOKIE_NOT_FOUND_FROM_REMOTE.format(self.user_name)).flush()
                stay_second(self.retry_time)
                return self.load_user_from_remote()
        if info: self.info = info
        if cookie:
            self.session.cookies.update(cookie)
            if not self.cookie:  # 第一次加载
                self.cookie = True
                if not Config().is_slave():
                    self.did_loaded_user()
                else:
                    self.is_ready = True  # 设置子节点用户 已准备好
                    UserLog.print_welcome_user(self)
            return True
        return False

    def check_is_ready(self):
        return self.is_ready

    def wait_for_ready(self):
        while self.is_alive and not self.is_ready:
            UserLog.add_quick_log(UserLog.MESSAGE_WAIT_USER_INIT_COMPLETE.format(self.retry_time)).flush()
            stay_second(self.retry_time)
        return self if self.is_alive else None

    def destroy(self):
        """
        退出用户
        :return:
        """
        UserLog.add_quick_log(UserLog.MESSAGE_USER_BEING_DESTROY.format(self.user_name)).flush()
        self.is_alive = False
        self.is_ready = False

    def response_login_check(self, response, **kwargs):
        if Config().is_master() and response.json().get('data.noLogin') == 'true':  # relogin
            self.handle_login(expire=True)

    def get_user_passengers(self):
        for _ in range(Config().REQUEST_MAX_RETRY):
            if not self.is_alive:
                break
            if self._load_passengers():
                return self.passengers
        return []

    def _load_passengers(self):
        if self.passengers: return self.passengers
        response = self.session.post(API_USER_PASSENGERS)
        result = response.json()
        if result.get('data.normal_passengers'):
            self.passengers = result.get('data.normal_passengers')
            # 将乘客写入到文件
            with open(Config().USER_PASSENGERS_FILE % self.user_name, 'w', encoding='utf-8') as f:
                f.write(json.dumps(self.passengers, indent=4, ensure_ascii=False))
            return self.passengers
        else:
            wait_time = get_interval_num(self.sleep_interval)
            UserLog.add_quick_log(
                UserLog.MESSAGE_GET_USER_PASSENGERS_FAIL.format(
                    result.get('messages', CommonLog.MESSAGE_RESPONSE_EMPTY_ERROR), wait_time)).flush()
            if Config().is_slave():
                self.load_user_from_remote()  # 加载最新 cookie
            stay_second(wait_time)
            return []

    def can_access_passengers(self):
        retry = 0
        while retry < Config().REQUEST_MAX_RETRY:
            retry += 1
            response = self.session.post(API_USER_PASSENGERS)
            result = response.json()
            passengers = result.get('data.normal_passengers')
            if (response.status_code == 200 and result.get('status') is True
                    and str(result.get('data.noLogin')).lower() != 'true'
                    and isinstance(passengers, list)
                    and all(isinstance(item, dict) and item.get('passenger_name') for item in passengers)):
                UserLog.add_quick_log(f'乘客接口校验成功，共 {len(passengers)} 人').flush()
                return True
            else:
                wait_time = get_interval_num(self.sleep_interval)
                UserLog.add_quick_log(
                    UserLog.MESSAGE_TEST_GET_USER_PASSENGERS_FAIL.format(
                        result.get('messages', CommonLog.MESSAGE_RESPONSE_EMPTY_ERROR), wait_time)).flush()
                if Config().is_slave():
                    self.load_user_from_remote()  # 加载最新 cookie
                stay_second(wait_time)
        return False

    def get_passengers_by_members(self, members):
        """
        获取格式化后的乘客信息
        :param members:
        :return:
        [{
            name: '项羽',
            type: 1,
            id_card: 0000000000000000000,
            type_text: '成人',
            enc_str: 'aaaaaa'
        }]
        """
        if not self.get_user_passengers():
            return False
        results = []
        for member in members:
            if not member:
                return False
            is_member_code = is_number(member)
            if not is_member_code:
                if member[0] == "*":
                    force_adult = 1
                    member = member[1:]
                else:
                    force_adult = 0
                child_check = array_dict_find_by_key_value(results, 'name', member)
            if not is_member_code and child_check:
                new_member = child_check.copy()
                new_member['type'] = UserType.CHILD
                new_member['type_text'] = dict_find_key_by_value(UserType.dicts, int(new_member['type']))
            else:
                if is_member_code:
                    passenger = next((p for p in self.passengers if str(p.get('code')) == str(member)), None)
                else:
                    passenger = array_dict_find_by_key_value(self.passengers, 'passenger_name', member)
                    if force_adult and passenger:
                        passenger = dict(passenger, passenger_type=UserType.ADULT)
                if not passenger:
                    UserLog.add_quick_log(
                        UserLog.MESSAGE_USER_PASSENGERS_IS_INVALID.format(self.user_name, member)).flush()
                    return False
                new_member = {
                    'name': passenger.get('passenger_name'),
                    'id_card': passenger.get('passenger_id_no'),
                    'id_card_type': passenger.get('passenger_id_type_code'),
                    'mobile': passenger.get('mobile_no'),
                    'type': passenger.get('passenger_type'),
                    'type_text': dict_find_key_by_value(UserType.dicts, int(passenger.get('passenger_type'))),
                    'enc_str': passenger.get('allEncStr')
                }
            results.append(new_member)

        return results

    def request_init_dc_page(self):
        """
        请求下单页面 拿到 token
        :return:
        """
        self.global_repeat_submit_token = None
        self.ticket_info_for_passenger_form = None
        self.order_request_dto = None
        response = self.session.post(API_INITDC_URL, {'_json_att': ''}, allow_redirects=False)
        if response.status_code != 200:
            OrderLog.add_quick_log(
                f'订单初始化失败（HTTP {response.status_code or "无响应"}），请在铁路官网检查登录和订单状态'
            ).flush()
            return False, False, ''

        html = response.text
        token = re.search(r"""\bglobalRepeatSubmitToken\s*=\s*['"]([^'"]+)['"]""", html)
        try:
            form = self._read_page_object(html, 'ticketInfoForPassengerForm')
            order = self._read_page_object(html, 'orderRequestDTO')
            route = form.get('queryLeftTicketRequestDTO')
            if not token or not isinstance(route, dict) or not all(
                    route.get(k) for k in ('train_no', 'station_train_code', 'from_station', 'to_station')):
                raise ValueError
            if not all(form.get(k) for k in ('leftTicketStr', 'purpose_codes', 'train_location', 'key_check_isChange')):
                raise ValueError
        except (ValueError, RecursionError):
            OrderLog.add_quick_log('订单页面缺少必要字段，请在铁路官网核对订单').flush()
            return False, False, ''

        self.global_repeat_submit_token = token[1]
        self.ticket_info_for_passenger_form = form
        self.order_request_dto = order
        slide = re.search(r"""\bif_check_slide_passcode\s*=\s*['"]?1\b""", html)
        return True, bool(slide), html

    @staticmethod
    def _read_page_object(html, name):
        match = re.search(r'\b' + re.escape(name) + r'\s*=\s*', html)
        if not match:
            raise ValueError(name)
        source = html[match.end():]
        decoder = json.JSONDecoder()
        try:
            value, _ = decoder.raw_decode(source)
        except json.JSONDecodeError:
            value, _ = decoder.raw_decode(source.replace("'", '"'))
        if not isinstance(value, dict):
            raise ValueError(name)
        return value
