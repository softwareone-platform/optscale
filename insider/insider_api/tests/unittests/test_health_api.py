import json
from unittest.mock import patch

from insider.insider_api.tests.unittests.test_api_base import TestBase


class TestHealthApi(TestBase):
    def test_health_without_secret(self):
        resp = self.fetch('/insider/v2/health')
        self.assertEqual(resp.code, 200)
        body = json.loads(resp.body)
        self.assertEqual(body['status'], 'ok')
        self.assertIn('in_flight', body)
        self.assertIn('max_in_flight', body)
        self.assertIn('cloud_calls', body['cloud_cache'])
        self.assertEqual(resp.headers.get('Cache-Control'), 'no-store')

    def test_health_only_get(self):
        resp = self.fetch('/insider/v2/health', method='POST', body='{}')
        self.assertEqual(resp.code, 405)


class TestOverload(TestBase):
    def setUp(self):
        super().setUp()
        patch('insider.insider_api.controllers.flavor.FlavorController.'
              'find_aws_flavor', return_value={'flavor': 't2.micro'}).start()
        self.body = {
            'cloud_type': 'aws_cnr', 'resource_type': 'instance',
            'region': 'us-east-1', 'mode': 'current',
            'family_specs': {'source_flavor_id': 't2.micro'}}

    def _resources(self):
        return self._app.resources

    def test_request_accepted_and_slot_released(self):
        resources = self._resources()
        code, _ = self.client.find_flavor(**self.body)
        self.assertEqual(code, 200)
        self.assertEqual(resources.in_flight.count, 0)

    def test_overloaded_returns_503_with_retry_after(self):
        resources = self._resources()
        resources.in_flight.limit = 1
        self.assertTrue(resources.in_flight.try_acquire())
        try:
            resp = self.fetch('/insider/v2/flavors', method='POST',
                              body=json.dumps(self.body),
                              headers={'Secret': 'secret'})
        finally:
            resources.in_flight.release()
        self.assertEqual(resp.code, 503)
        self.assertEqual(resp.headers.get('Retry-After'), '5')
        body = json.loads(resp.body)
        self.assertEqual(body['error']['error_code'], 'OI0025')
        # the refused request did not leak a slot
        self.assertEqual(resources.in_flight.count, 0)
        # health stays green under overload: the liveness probe must not
        # restart a busy pod
        self.assertEqual(self.fetch('/insider/v2/health').code, 200)

    def test_shared_resources_passed_to_handlers(self):
        resources = self._resources()
        for rule in self._app.wildcard_router.rules:
            kwargs = getattr(rule, 'target_kwargs', None) or {}
            if 'resources' in kwargs:
                self.assertIs(kwargs['resources'], resources)
