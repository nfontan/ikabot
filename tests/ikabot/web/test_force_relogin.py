import collections
import json
import logging
import os
import sys
import unittest
from unittest import mock

import requests

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '../../../')))

from ikabot.web import session as session_module
from ikabot.web.session import Session

HOST = "s1-en.ikariam.gameforge.com"
BASE = "https://{}/index.php?".format(HOST)
LOGIN_LINK = '{"url": "https://%s/index.php?action=loginAvatar&function=login"}' % HOST


def response(body):
    r = requests.models.Response()
    r.status_code = 200
    r._content = body.encode()
    r.encoding = "utf-8"
    r.url = BASE
    return r


class FakeHttp:
    """requests.Session stand-in: every new session answers from the same script"""

    script = collections.deque()
    calls = []

    def __init__(self):
        self.cookies = requests.cookies.RequestsCookieJar()
        self.headers = {}
        self.proxies = {}

    def _next(self, method, url):
        FakeHttp.calls.append((method, url, dict(self.headers)))
        item = FakeHttp.script.popleft()
        if isinstance(item, Exception):
            raise item
        body, cookies = item if isinstance(item, tuple) else (item, {})
        for name, value in cookies.items():
            self.cookies.set(name, value, domain=HOST)
        return response(body)

    def get(self, url, **kwargs):
        return self._next("GET", url)

    def post(self, url, **kwargs):
        return self._next("POST", url)


class TestForceRelogin(unittest.TestCase):
    """A forced relogin keeps the current session while it is valid and retries once the server dropped it"""

    def setUp(self):
        for patcher in (
            mock.patch.object(session_module.time, "sleep"),
            mock.patch.object(session_module.requests, "Session", FakeHttp),
            mock.patch.object(session_module, "getNewBlackBoxToken", lambda session: "blackbox"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        FakeHttp.script = collections.deque()
        FakeHttp.calls = []

    def make_session(self, script, alive):
        FakeHttp.script.extend(script)
        session = object.__new__(Session)
        logger = logging.getLogger("test_force_relogin")
        logger.propagate = False
        session.logger = logger
        session.host = HOST
        session.urlBase = BASE
        session.account = {"id": 1}
        session.accept_language = "en-GB"
        session.locale = "en-GB"
        session.user_agent = "test"
        session.login_servidor = "en"
        session.mundo = "1"
        session.s = requests.Session()
        session.stored = {
            "cookies": {"PHPSESSID": "old"},
            "actionRequestToken": "oldtoken",
            "shared": {"lobby": {"gf-token-production": "lobbytoken"}},
        }

        def get_session_data():
            return json.loads(json.dumps(session.stored))

        def set_session_data(data, shared=False):
            shared_data = session.stored["shared"]
            session.stored = json.loads(json.dumps(data))
            session.stored["shared"] = shared_data

        session.getSessionData = get_session_data
        session.setSessionData = set_session_data
        session._Session__update_proxy = lambda obj=None, sessionData=None: None
        session._Session__isSessionAlive = lambda: alive
        session.adopted = []
        session._Session__getCookie = lambda data=None: session.adopted.append(data["cookies"]["PHPSESSID"])
        return session

    def login_links(self):
        return [call for call in FakeHttp.calls if call[1].endswith("/loginLink")]

    def test_failure_after_login_link_keeps_the_current_session_while_valid(self):
        session = self.make_session(
            ["{}", LOGIN_LINK, requests.exceptions.Timeout()], alive=True
        )
        self.assertFalse(session.forceRelogin())
        self.assertEqual(session.stored["cookies"]["PHPSESSID"], "old")
        self.assertNotIn("forcedReloginStarted", session.stored)
        self.assertEqual(len(self.login_links()), 1)

    def test_failure_after_login_link_with_dropped_session_is_retried(self):
        session = self.make_session(
            [
                "{}",
                LOGIN_LINK,
                requests.exceptions.Timeout(),
                LOGIN_LINK,
                ("<html>game</html>", {"PHPSESSID": "new"}),
            ],
            alive=False,
        )
        self.assertTrue(session.forceRelogin())
        self.assertEqual(session.stored["cookies"]["PHPSESSID"], "new")
        self.assertNotIn("forcedReloginStarted", session.stored)
        self.assertNotIn("actionRequestToken", session.stored)
        self.assertEqual(session.adopted, ["new"])
        # the lobby bearer token is not sent to the game server
        game_page = FakeHttp.calls[-1]
        self.assertEqual(game_page[1], "https://{}/index.php?action=loginAvatar&function=login".format(HOST))
        self.assertNotIn("authorization", {k.lower() for k in game_page[2]})

    def test_gives_up_after_three_attempts(self):
        session = self.make_session(
            ["{}"] + [LOGIN_LINK, requests.exceptions.Timeout()] * 3, alive=False
        )
        self.assertFalse(session.forceRelogin())
        self.assertEqual(session.stored["cookies"]["PHPSESSID"], "old")
        self.assertNotIn("forcedReloginStarted", session.stored)
        self.assertEqual(len(self.login_links()), 3)


class TestReloggedByBot(unittest.TestCase):
    """The other tasks wait for the new cookies as long as the relogin keeps its marker fresh"""

    def test_waits_while_the_marker_is_refreshed(self):
        clock = [1000.0]

        def sleep(seconds):
            clock[0] += seconds

        session = object.__new__(Session)
        session.logger = logging.getLogger("test_force_relogin")
        session.adopted = []
        session._Session__getCookie = lambda data=None: session.adopted.append(data["cookies"]["PHPSESSID"])

        def get_session_data():
            # the relogin retries for 100 s, refreshing its marker on every attempt
            sid = "new" if clock[0] >= 1100 else "old"
            return {"cookies": {"PHPSESSID": sid}, "forcedReloginStarted": clock[0] - 10}

        session.getSessionData = get_session_data
        with mock.patch.object(session_module.time, "time", lambda: clock[0]), mock.patch.object(
            session_module.time, "sleep", sleep
        ):
            self.assertTrue(session._Session__reloggedByBot("old"))
        self.assertEqual(session.adopted, ["new"])


if __name__ == "__main__":
    unittest.main()
