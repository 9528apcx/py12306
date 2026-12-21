"""Anonymous, read-only checks. Does not load env.py or saved railway sessions."""
import datetime as dt
import re
import sys

import requests

from py12306.helpers.api import (
    API_QUERY_INIT_PAGE, API_USER_LOGIN_CHECK, API_USER_PASSENGERS,
    API_LOGIN_PAGE, LEFT_TICKETS,
)


def run():
    failures = []
    with requests.Session() as session:
        session.trust_env = False

        def check(label, url, validate, method='GET'):
            try:
                response = session.request(method, url, timeout=(5, 12), allow_redirects=False)
                if response.status_code != 200:
                    raise ValueError('HTTP ' + str(response.status_code))
                result = validate(response)
                if not result:
                    raise ValueError('返回内容不符合预期')
                print(f'通过  {label}  {result if isinstance(result, str) else "HTTP 200"}')
                return result
            except (requests.RequestException, ValueError, TypeError, AttributeError, KeyError) as exc:
                failures.append(label)
                print(f'失败  {label}  {type(exc).__name__}')
                return None

        check('登录页', API_LOGIN_PAGE,
              lambda r: 'J-userName' in r.text and 'J-password' in r.text)
        check('匿名登录状态', API_USER_LOGIN_CHECK, lambda r: r.json()['data']['is_login'] == 'N')
        check('乘客接口拒绝匿名访问', API_USER_PASSENGERS,
              lambda r: str(r.json()['data']['noLogin']).lower() == 'true'
              and not r.json()['data'].get('normal_passengers'), 'POST')

        def query_type(response):
            match = re.search(r"""CLeftTicketUrl\s*=\s*['"](leftTicket/query[A-Za-z]*)['"]""", response.text)
            return match and match[1]

        route = check('查询初始化', API_QUERY_INIT_PAGE, query_type)
        if route:
            tomorrow = dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).date() + dt.timedelta(days=1)
            url = LEFT_TICKETS['url'].format(type=route, left_date=tomorrow,
                                            left_station='VNP', arrive_station='AOH')

            def trains(response):
                payload = response.json()
                rows = payload['data']['result']
                if payload.get('status') is not True or not isinstance(rows, list):
                    return False
                fields = [row.split('|') for row in rows]
                if any(len(row) <= 32 for row in fields):
                    return False
                exact = sum(row[6:8] == ['VNP', 'AOH'] for row in fields)
                return f'{tomorrow} 共 {len(rows)} 条，北京南至上海虹桥精确匹配 {exact} 条'

            check('公开余票查询', url, trains)
        else:
            print('跳过  公开余票查询，初始化未通过')
    return int(bool(failures))


if __name__ == '__main__':
    sys.exit(run())
