import json
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch
from freezegun import freeze_time
from sqlalchemy.orm import Query
from tools.optscale_time import utcnow
from auth.auth_server.controllers.base import (
    MAX_VERIFICATION_CODE_ATTEMPTS)
from auth.auth_server.controllers.verification_code import (
    VERIFICATION_CODE_LIFETIME_MIN)
from auth.auth_server.models.models import Type, VerificationCode
from auth.auth_server.tests.unittests.test_api_base import TestAuthBase
from auth.auth_server.utils import get_digest

CODE = 123456
WRONG_CODE = 654321


class TestVerificationCodeLimits(TestAuthBase):
    """Brute force protection of verification codes (MPT-29712)"""

    def setUp(self, version="v2"):
        super().setUp(version)
        self.user = self.create_root_user(password='toor')
        session = self.db_session
        session.add(self.user)
        session.add(Type(name='partner', parent=self.user.type))
        session.commit()
        self.secret = self.client.secret

    def _create_code(self, code=CODE):
        self.client.secret = self.secret
        status, response = self.client.verification_code_create(
            self.user.email, code)
        self.client.secret = None
        return status, response

    def _token_by_code(self, code):
        self.client.secret = None
        return self.client.post('tokens', {
            'email': self.user.email, 'verification_code': code})

    def _active_code(self):
        self.db_session.expire_all()
        return self.db_session.query(VerificationCode).filter(
            VerificationCode.email == self.user.email,
            VerificationCode.code == get_digest(str(CODE))
        ).one()

    def test_wrong_attempts_are_counted(self):
        self._create_code()
        status, response = self._token_by_code(WRONG_CODE)
        self.assertEqual(status, 403)
        self.assertEqual(response['error']['error_code'], 'OA0071')
        self.assertEqual(self._active_code().attempts, 1)

    def test_code_invalidated_after_max_attempts(self):
        self._create_code()
        for _ in range(MAX_VERIFICATION_CODE_ATTEMPTS):
            status, _ = self._token_by_code(WRONG_CODE)
            self.assertEqual(status, 403)
        vc = self._active_code()
        self.assertEqual(vc.attempts, MAX_VERIFICATION_CODE_ATTEMPTS)
        self.assertNotEqual(vc.deleted_at, 0)
        # the right code is now rejected with the same error
        status, response = self._token_by_code(CODE)
        self.assertEqual(status, 403)
        self.assertEqual(response['error']['error_code'], 'OA0071')

    def test_right_code_on_last_attempt(self):
        self._create_code()
        for _ in range(MAX_VERIFICATION_CODE_ATTEMPTS - 1):
            status, _ = self._token_by_code(WRONG_CODE)
            self.assertEqual(status, 403)
        status, response = self._token_by_code(CODE)
        self.assertEqual(status, 201)
        self.assertEqual(response['user_email'], self.user.email)
        self.assertNotEqual(self._active_code().deleted_at, 0)

    def test_attempts_reserved_in_database(self):
        # the limit is enforced by the UPDATE condition on the stored
        # counter, so requests running in parallel cannot exceed it
        self._create_code()
        vc = self._active_code()
        vc.attempts = MAX_VERIFICATION_CODE_ATTEMPTS
        self.db_session.commit()
        status, response = self._token_by_code(CODE)
        self.assertEqual(status, 403)
        self.assertEqual(response['error']['error_code'], 'OA0071')
        vc = self._active_code()
        self.assertEqual(vc.attempts, MAX_VERIFICATION_CODE_ATTEMPTS)
        self.assertNotEqual(vc.deleted_at, 0)

    def test_new_code_after_exhausted_one(self):
        now = utcnow()
        with freeze_time(now):
            self._create_code()
            for _ in range(MAX_VERIFICATION_CODE_ATTEMPTS):
                self._token_by_code(WRONG_CODE)
        with freeze_time(now + timedelta(minutes=2)):
            new_code = 111222
            status, _ = self._create_code(new_code)
            self.assertEqual(status, 201)
            status, _ = self._token_by_code(new_code)
            self.assertEqual(status, 201)

    def test_expired_code_rejected(self):
        now = utcnow()
        with freeze_time(now):
            status, response = self._create_code()
            self.assertEqual(status, 201)
        with freeze_time(now + timedelta(
                minutes=VERIFICATION_CODE_LIFETIME_MIN, seconds=1)):
            status, response = self._token_by_code(CODE)
        self.assertEqual(status, 403)
        self.assertEqual(response['error']['error_code'], 'OA0071')

    def test_hourly_generation_limit(self):
        now = utcnow()
        for i in range(3):
            with freeze_time(now + timedelta(minutes=2 * i)):
                status, _ = self._create_code(i + 1)
                self.assertEqual(status, 201)
        with freeze_time(now + timedelta(minutes=10)):
            status, response = self._create_code(4)
        self.assertEqual(status, 403)
        self.assertEqual(response['error']['error_code'], 'OA0093')
        # the first code leaves the one-hour window
        with freeze_time(now + timedelta(hours=1, seconds=1)):
            status, _ = self._create_code(5)
        self.assertEqual(status, 201)

    def test_daily_generation_limit(self):
        now = utcnow()
        # every 21 minutes: at most 3 codes in any one-hour window
        for i in range(10):
            with freeze_time(now + timedelta(minutes=21 * i)):
                status, _ = self._create_code(i + 1)
                self.assertEqual(status, 201)
        with freeze_time(now + timedelta(minutes=21 * 10)):
            status, response = self._create_code(11)
        self.assertEqual(status, 403)
        self.assertEqual(response['error']['error_code'], 'OA0093')

    def test_used_code_rejected(self):
        self._create_code()
        status, _ = self._token_by_code(CODE)
        self.assertEqual(status, 201)
        status, response = self._token_by_code(CODE)
        self.assertEqual(status, 403)
        self.assertEqual(response['error']['error_code'], 'OA0071')

    def test_used_codes_counted_in_limits(self):
        now = utcnow()
        for i in range(3):
            with freeze_time(now + timedelta(minutes=2 * i)):
                status, _ = self._create_code(i + 1)
                self.assertEqual(status, 201)
                # used right away: it still counts
                status, _ = self._token_by_code(i + 1)
                self.assertEqual(status, 201)
        with freeze_time(now + timedelta(minutes=10)):
            status, response = self._create_code(4)
        self.assertEqual(status, 403)
        self.assertEqual(response['error']['error_code'], 'OA0093')

    def test_daily_generation_limit_window(self):
        now = utcnow()
        for i in range(10):
            with freeze_time(now + timedelta(minutes=21 * i)):
                status, _ = self._create_code(i + 1)
                self.assertEqual(status, 201)
        # last allowed code above; the first one leaves the one-day window
        with freeze_time(now + timedelta(days=1, seconds=-1)):
            status, response = self._create_code(11)
            self.assertEqual(status, 403)
            self.assertEqual(response['error']['error_code'], 'OA0093')
        with freeze_time(now + timedelta(days=1, seconds=1)):
            status, _ = self._create_code(12)
        self.assertEqual(status, 201)

    def test_generation_locks_user_row(self):
        # concurrent requests for an email are serialized by locking the
        # user row (SELECT ... FOR UPDATE on MySQL; the test database
        # ignores it, so the lock request itself is checked)
        with patch.object(Query, 'with_for_update', autospec=True,
                          side_effect=lambda query, *a, **kw: query) as lock:
            status, _ = self._create_code()
        self.assertEqual(status, 201)
        self.assertTrue(any(
            q.column_descriptions[0]['type'].__name__ == 'User'
            for (q, *_), _kw in lock.call_args_list))

    def test_reject_delay(self):
        self._create_code()
        sleep = AsyncMock()
        # only the asyncio name of the tokens module is replaced: tornado
        # uses asyncio.sleep too, and the real one must keep working
        with patch('auth.auth_server.handlers.v2.tokens.REJECT_DELAY_SEC',
                   (1, 3)), \
                patch('auth.auth_server.handlers.v2.tokens.asyncio',
                      MagicMock(sleep=sleep)):
            status, _ = self._token_by_code(WRONG_CODE)
            self.assertEqual(status, 403)
            sleep.assert_awaited_once()
            delay = sleep.await_args.args[0]
            self.assertTrue(1 <= delay <= 3, delay)
            sleep.reset_mock()
            # no delay for a valid code
            status, _ = self._token_by_code(CODE)
            self.assertEqual(status, 201)
            sleep.assert_not_awaited()

    def test_code_lifetime(self):
        now = utcnow().replace(microsecond=0)
        with freeze_time(now):
            status, response = self._create_code()
        self.assertEqual(status, 201)
        self.assertEqual(
            response['valid_until'],
            (now + timedelta(minutes=15)).isoformat())

    def test_attempts_not_settable(self):
        self.client.secret = self.secret
        status, response = self.client.post('verification_codes', {
            'email': self.user.email, 'code': CODE, 'attempts': 0})
        self.assertEqual(status, 400)
        self.assertEqual(response['error']['error_code'], 'OA0021')


class TestClientIpAddress(TestAuthBase):
    def setUp(self, version="v2"):
        super().setUp(version)
        self.password = 'toor'
        self.user = self.create_root_user(password=self.password)
        self.db_session.add(self.user)
        self.db_session.commit()

    def _token_ip(self, headers=None):
        response = self.fetch(
            '/auth/v2/tokens', method='POST',
            body=json.dumps({'email': self.user.email,
                             'password': self.password}),
            headers={'Content-type': 'application/json', **(headers or {})})
        self.assertEqual(response.code, 201)
        return json.loads(response.body)['ip']

    def test_spoofed_forwarded_for_ignored(self):
        # the client sends its own value first; the proxy appends the
        # address it sees, which is the one used
        ip = self._token_ip(
            {'X-Forwarded-For': '1.2.3.4, 203.0.113.10'})
        self.assertEqual(ip, '203.0.113.10')

    def test_single_forwarded_for(self):
        ip = self._token_ip({'X-Forwarded-For': '203.0.113.10'})
        self.assertEqual(ip, '203.0.113.10')

    def test_no_forwarded_for(self):
        self.assertEqual(self._token_ip(), '127.0.0.1')
