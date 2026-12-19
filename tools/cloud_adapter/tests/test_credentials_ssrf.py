import unittest
from unittest.mock import patch

from google.auth import exceptions as auth_exceptions

from tools.cloud_adapter.exceptions import (
    CloudConnectionError, InvalidParameterException)
from tools.cloud_adapter.clouds.azure import Azure, BaseUrl
from tools.cloud_adapter.clouds.azure_tenant import AzureTenant
from tools.cloud_adapter.clouds.gcp import (
    AUTH_ERROR_MESSAGE, Gcp, safe_error_text, validate_service_account_info)
from tools.cloud_adapter.clouds.gcp_tenant import GcpTenant

INTERNAL_URL = 'http://internal-service:2379/private'


def service_account(**overrides):
    info = {
        'type': 'service_account',
        'project_id': 'project',
        'private_key_id': 'key-id',
        'private_key': 'not-a-real-key',
        'client_email': 'sa@project.iam.gserviceaccount.com',
        'client_id': '123',
        'token_uri': 'https://oauth2.googleapis.com/token',
    }
    info.update(overrides)
    return {k: v for k, v in info.items() if v is not None}


class TestValidateServiceAccountInfo(unittest.TestCase):
    def test_google_token_uris_accepted(self):
        validate_service_account_info(service_account())
        validate_service_account_info(service_account(
            token_uri='https://accounts.google.com/o/oauth2/token'))
        validate_service_account_info(service_account(
            universe_domain='googleapis.com'))

    def test_rejected(self):
        for credentials in (
                'not a dict',
                service_account(type='external_account'),
                service_account(type=None),
                service_account(token_uri=INTERNAL_URL),
                service_account(token_uri=None),
                # malformed JSON values: validation error, not HTTP 500
                service_account(token_uri=[]),
                service_account(token_uri={}),
                service_account(token_uri=['https://oauth2.googleapis.com/token']),
                service_account(token_uri=123),
                service_account(universe_domain=[]),
                service_account(universe_domain={}),
                service_account(
                    token_uri='https://oauth2.googleapis.com/token/../x'),
                service_account(universe_domain='internal-service:2379'),
        ):
            with self.subTest(credentials=credentials):
                with self.assertRaises(InvalidParameterException):
                    validate_service_account_info(credentials)


class TestSafeErrorText(unittest.TestCase):
    def test_auth_error_body_not_returned(self):
        exc = auth_exceptions.RefreshError(
            'No access token in response.', {'secret': 'value'})
        self.assertEqual(safe_error_text(exc), AUTH_ERROR_MESSAGE)
        exc = auth_exceptions.TransportError('body with secret value')
        self.assertEqual(safe_error_text(exc), AUTH_ERROR_MESSAGE)

    def test_other_errors_kept(self):
        self.assertEqual(safe_error_text(ValueError('bad table')),
                         'bad table')


class TestGcpValidateCredentials(unittest.TestCase):
    def config(self, credentials):
        return {
            'credentials': credentials,
            'billing_data': {'dataset_name': 'd',
                             'table_name': 'gcp_billing_export_v1_x'},
        }

    def test_bad_token_uri_rejected_before_any_client(self):
        for cls in (Gcp, GcpTenant):
            with self.subTest(cls=cls.__name__), patch(
                    'google.cloud.bigquery.Client.from_service_account_info'
            ) as bigquery:
                adapter = cls(self.config(
                    service_account(token_uri=INTERNAL_URL)))
                with self.assertRaises(InvalidParameterException):
                    adapter.validate_credentials()
                bigquery.assert_not_called()

    def test_refresh_error_body_not_returned(self):
        refresh_error = auth_exceptions.RefreshError(
            'No access token in response.', {'secret': 'value'})
        for cls in (Gcp, GcpTenant):
            with self.subTest(cls=cls.__name__), patch.object(
                    cls, '_validate_billing_type',
                    side_effect=refresh_error):
                adapter = cls(self.config(service_account()))
                with self.assertRaises(CloudConnectionError) as ctx:
                    adapter.validate_credentials()
                self.assertNotIn('secret', str(ctx.exception))
                self.assertIn(AUTH_ERROR_MESSAGE, str(ctx.exception))


class TestAzureBaseUrl(unittest.TestCase):
    def config(self, base_url):
        return {'subscription_id': 'sub', 'secret': 's', 'client_id': 'c',
                'tenant': 't', 'base_url': base_url}

    def test_unknown_base_url_rejected(self):
        for cls in (Azure, AzureTenant):
            for base_url in (INTERNAL_URL, 'https://management.azure.com.x',
                             'https://evil.example/management.azure.com'):
                with self.subTest(cls=cls.__name__, base_url=base_url), \
                        patch.object(cls, '_validate_credentials') as check:
                    with self.assertRaises(InvalidParameterException):
                        cls(self.config(base_url)).validate_credentials()
                    check.assert_not_called()

    def test_known_base_urls_accepted(self):
        for base_url in (None, '', BaseUrl.AZURE_GLOBAL, BaseUrl.AZURE_CN,
                         BaseUrl.AZURE_GLOBAL + '/'):
            with self.subTest(base_url=base_url), patch.object(
                    Azure, '_validate_credentials',
                    return_value={'account_id': 'sub', 'warnings': []}):
                result = Azure(self.config(base_url)).validate_credentials()
                self.assertEqual(result['account_id'], 'sub')


if __name__ == '__main__':
    unittest.main()
