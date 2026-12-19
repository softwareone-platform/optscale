"""A remote response or library error text must never reach the API
response or a stored error field: only our messages and provider error
codes (MPT-29715)"""
import unittest
from unittest.mock import MagicMock, PropertyMock, patch

import grpc
import requests
from aliyunsdkcore.acs_exception.exceptions import ServerException
from azure.core.exceptions import HttpResponseError, ResourceNotFoundError
from botocore.exceptions import ClientError, EndpointConnectionError
from google.api_core import exceptions as api_exceptions

from tools.cloud_adapter.exceptions import (
    UNEXPECTED_ERROR_MESSAGE, CloudAdapterBaseException, CloudConnectionError,
    InvalidParameterException, InvalidResourceStateException,
    MetricsNotFoundException, MetricsServerTimeoutException,
    ReportConfigurationException, ResourceNotFound, is_error_code,
    provider_error, provider_error_code, public_error_text)
from tools.cloud_adapter.clouds.alibaba import Alibaba
from tools.cloud_adapter.clouds.databricks import Databricks
from tools.cloud_adapter.clouds.focus import RowParseError
from tools.cloud_adapter.lib.azure_partner.exceptions import (
    AzurePartnerHttpException)
from tools.cloud_adapter.clouds.aws import Aws
from tools.cloud_adapter.clouds.azure import Azure, azure_auth_error
from tools.cloud_adapter.clouds.focus import Focus
from tools.cloud_adapter.clouds.gcp import GCP_CONNECTION_ERROR, Gcp
from tools.cloud_adapter.clouds.gcp_tenant import GcpTenant
from google.auth.exceptions import RefreshError
from tools.cloud_adapter.clouds.kubernetes import Kubernetes
from tools.cloud_adapter.clouds.nebius import Nebius

LEAK = '{"node": {"key": "/secret/cluster", "value": "LEAKED"}}'


def client_error(code='AccessDenied', operation='ListObjectsV2'):
    return ClientError({'Error': {'Code': code, 'Message': LEAK}}, operation)


class FakeRpcError(grpc.RpcError):
    def __init__(self, code):
        super().__init__(LEAK)
        self._code = code

    def code(self):
        return self._code

    def details(self):
        return LEAK


def http_error(status=403):
    response = requests.Response()
    response.status_code = status
    response._content = LEAK.encode()  # pylint: disable=protected-access
    response.url = 'http://prometheus/api/v1/query'
    return requests.exceptions.HTTPError(LEAK, response=response)


def adapter(cls, config=None):
    """Adapter instance without clients: none of them is created"""
    obj = cls.__new__(cls)
    obj.config = config or {}
    return obj


class AssertNoLeak(unittest.TestCase):
    def assertNoLeak(self, text):  # pylint: disable=invalid-name
        self.assertNotIn('secret', text)
        self.assertNotIn('LEAKED', text)


class TestProviderErrorCode(AssertNoLeak):
    def test_codes(self):
        cases = [
            (client_error('AccessDenied'), 'AccessDenied'),
            (ServerException('InvalidInstanceId.NotFound', LEAK),
             'InvalidInstanceId.NotFound'),
            (FakeRpcError(grpc.StatusCode.NOT_FOUND), 'NOT_FOUND'),
            (http_error(502), '502'),
            (api_exceptions.Forbidden(LEAK), '403'),
        ]
        for exc, code in cases:
            with self.subTest(exc=type(exc).__name__):
                self.assertEqual(provider_error_code(exc), code)

    def test_azure_code(self):
        exc = HttpResponseError(message=LEAK)
        exc.error = MagicMock(code='ResourceNotFound')
        self.assertEqual(provider_error_code(exc), 'ResourceNotFound')

    def test_message_like_code_rejected(self):
        # a code that is really a message is not returned
        for code in [LEAK, 'Access denied for user', 'a' * 65, '']:
            with self.subTest(code=code):
                self.assertIsNone(provider_error_code(client_error(code)))

    def test_trailing_newline_rejected(self):
        # re.match with $ accepts a final newline: the whole value must match
        for code in ['AccessDenied\n', 'AccessDenied\r\n', 'Accèss',
                     'a' * 65, '', None, ['AccessDenied']]:
            with self.subTest(code=code):
                self.assertFalse(is_error_code(code))
        self.assertIsNone(provider_error_code(client_error('AccessDenied\n')))
        self.assertTrue(is_error_code('InvalidInstanceId.NotFound'))

    def test_no_code(self):
        self.assertIsNone(provider_error_code(RuntimeError(LEAK)))
        self.assertIsNone(provider_error_code(EndpointConnectionError(
            endpoint_url='http://internal:2379')))

    def test_provider_error(self):
        self.assertEqual(provider_error('Unable to list', client_error()),
                         'Unable to list (AccessDenied)')
        self.assertEqual(provider_error('Unable to list', ValueError(LEAK)),
                         'Unable to list')

    def test_azure_auth_codes_kept(self):
        exc = Exception('AADSTS7000215: Invalid client secret. ' + LEAK)
        text = azure_auth_error('Unable to authenticate to Azure', exc)
        self.assertEqual(
            text, 'Unable to authenticate to Azure (AADSTS7000215)')


class TestPublicErrorText(AssertNoLeak):
    def test_adapter_errors_kept(self):
        self.assertEqual(public_error_text(ResourceNotFound('Not found')),
                         'Not found')

    def test_library_errors_replaced(self):
        cases = [
            (RuntimeError(LEAK), UNEXPECTED_ERROR_MESSAGE),
            (ValueError(LEAK), UNEXPECTED_ERROR_MESSAGE),
            (client_error(), 'Unexpected error (AccessDenied)'),
            (http_error(), 'Unexpected error (403)'),
            (FakeRpcError(grpc.StatusCode.INTERNAL),
             'Unexpected error (INTERNAL)'),
        ]
        for exc, expected in cases:
            with self.subTest(exc=type(exc).__name__):
                text = public_error_text(exc)
                self.assertNoLeak(text)
                self.assertEqual(text, expected)

    def test_safe_types(self):
        class ImportFailed(Exception):
            pass
        self.assertEqual(public_error_text(ImportFailed('bad file'),
                                           (ImportFailed,)), 'bad file')

    def test_custom_message(self):
        self.assertEqual(public_error_text(RuntimeError(LEAK), message='Failed'),
                         'Failed')


class TestGcpValidateCredentials(AssertNoLeak):
    """The path exploited in MPT-29710: the token endpoint response is in
    the RefreshError"""
    STEPS = ['_validate_project_id', '_validate_billing_config',
             '_validate_billing_type', '_validate_cloud_connection',
             '_test_bigquery_connection', '_validate_credentials']

    def _validate(self, cls, exc):
        obj = adapter(cls, {'project_id': 'project'})
        patches = [patch.object(cls, name, create=True)
                   for name in self.STEPS]
        mocks = [p.start() for p in patches]
        self.addCleanup(lambda: [p.stop() for p in patches])
        mocks[-2].side_effect = exc
        with self.assertRaises(CloudConnectionError) as ctx:
            obj.validate_credentials()
        return str(ctx.exception)

    def test_refresh_error_body_not_returned(self):
        for cls in (Gcp, GcpTenant):
            with self.subTest(cls=cls.__name__):
                text = self._validate(cls, RefreshError(
                    'No access token in response.', LEAK))
                self.assertNoLeak(text)
                self.assertEqual(text, GCP_CONNECTION_ERROR)

    def test_own_errors_kept(self):
        for cls in (Gcp, GcpTenant):
            with self.subTest(cls=cls.__name__):
                text = self._validate(cls, InvalidParameterException(
                    'billing_table should be set'))
                self.assertEqual(text, 'billing_table should be set')

    def test_cloud_connection_error(self):
        gcp = adapter(Gcp)
        with patch.object(Gcp, 'regions', new_callable=PropertyMock,
                          side_effect=RefreshError('failed', LEAK)):
            with self.assertRaises(CloudConnectionError) as ctx:
                gcp._validate_cloud_connection()
        self.assertNoLeak(str(ctx.exception))


class TestAdapters(AssertNoLeak):
    """Every adapter error built from a provider error"""

    def assertRaisesSafe(self, exc_cls, func, *args):  # pylint: disable=invalid-name
        with self.assertRaises(exc_cls) as ctx:
            func(*args)
        self.assertIsInstance(ctx.exception, CloudAdapterBaseException)
        self.assertNoLeak(str(ctx.exception))
        # the original error is kept as the cause, for the logs
        self.assertIsNotNone(ctx.exception.__cause__)
        return str(ctx.exception)

    def test_aws_validate_credentials(self):
        aws = adapter(Aws)
        aws._retry = MagicMock(side_effect=client_error(
            'InvalidClientTokenId'))
        with patch.object(Aws, 'sts', new_callable=PropertyMock):
            text = self.assertRaisesSafe(
                InvalidParameterException, aws.validate_credentials)
        self.assertIn('InvalidClientTokenId', text)

    def test_aws_report_configuration(self):
        aws = adapter(Aws)
        aws._retry = MagicMock(side_effect=client_error())
        text = self.assertRaisesSafe(
            ReportConfigurationException, aws._wrap, 'list bucket', None)
        self.assertEqual(text, 'Not enough permissions to list bucket '
                               '(AccessDenied)')

    def test_aws_instances(self):
        aws = adapter(Aws)
        session = MagicMock()
        ec2 = session.client.return_value
        ec2.start_instances.side_effect = client_error(
            'InvalidInstanceID.NotFound', 'StartInstances')
        ec2.stop_instances.side_effect = ClientError(
            {'Error': {'Code': 'IncorrectInstanceState',
                       'Message': LEAK}}, 'StopInstances')
        with patch.object(Aws, 'session', new_callable=PropertyMock,
                          return_value=session):
            self.assertRaisesSafe(ResourceNotFound, aws.start_instance,
                                  ['i-1'], 'eu-west-1')
            self.assertRaisesSafe(InvalidResourceStateException,
                                  aws.stop_instance, ['i-1'], 'eu-west-1')

    def test_kubernetes_prometheus(self):
        k8s = adapter(Kubernetes)
        response = MagicMock()
        response.raise_for_status.side_effect = http_error(502)
        with patch.object(Kubernetes, 'url', new_callable=PropertyMock,
                          return_value='http://prometheus'), \
                patch('requests.request', return_value=response):
            text = self.assertRaisesSafe(
                InvalidParameterException, k8s._prometheus_request, '/q')
        self.assertIn('502', text)
        with patch.object(Kubernetes, 'url', new_callable=PropertyMock,
                          return_value='http://prometheus'), \
                patch('requests.request', side_effect=(
                    requests.exceptions.ConnectionError(LEAK))):
            self.assertRaisesSafe(
                CloudConnectionError, k8s._prometheus_request, '/q')

    def test_nebius_grpc(self):
        nebius = adapter(Nebius, {'cloud_name': 'cloud'})
        service = MagicMock()
        service.List.side_effect = FakeRpcError(
            grpc.StatusCode.PERMISSION_DENIED)
        with patch.object(Nebius, 'cloud_service', new_callable=PropertyMock,
                          return_value=service):
            text = self.assertRaisesSafe(
                CloudConnectionError, nebius.validate_credentials)
        self.assertIn('PERMISSION_DENIED', text)

    def test_nebius_s3(self):
        nebius = adapter(Nebius)
        method = MagicMock(side_effect=client_error('InternalError'))
        self.assertRaisesSafe(ReportConfigurationException, nebius._wrap,
                              'get report', method)

    def test_nebius_instances(self):
        nebius = adapter(Nebius)
        service = MagicMock()
        service.Start.side_effect = FakeRpcError(
            grpc.StatusCode.FAILED_PRECONDITION)
        service.Stop.side_effect = FakeRpcError(grpc.StatusCode.NOT_FOUND)
        with patch.object(Nebius, 'instance_service',
                          new_callable=PropertyMock, return_value=service):
            self.assertRaisesSafe(InvalidResourceStateException,
                                  nebius.start_instance, 'id')
            self.assertRaisesSafe(ResourceNotFound,
                                  nebius.stop_instance, 'id')

    def test_focus_read_object(self):
        focus = adapter(Focus, {'bucket_name': 'bucket'})
        s3 = MagicMock()
        s3.get_paginator.return_value.paginate.return_value = [
            {'Contents': [{'Key': 'report.csv'}]}]
        s3.head_object.side_effect = client_error('InternalError')
        with patch.object(Focus, 's3', new_callable=PropertyMock,
                          return_value=s3), \
                patch.object(Focus, '_matches', return_value=True):
            text = self.assertRaisesSafe(
                CloudConnectionError, focus._check_access)
        self.assertIn('InternalError', text)

    def test_azure_subscription(self):
        azure = adapter(Azure)
        subscription = MagicMock()
        subscription.subscriptions.get.side_effect = ResourceNotFoundError(
            message=LEAK)
        with patch.object(Azure, 'subscription', new_callable=PropertyMock,
                          return_value=subscription):
            self.assertRaisesSafe(ResourceNotFound,
                                  azure._check_subscription, 'sub')

    def test_azure_instances(self):
        azure = adapter(Azure)
        exc = HttpResponseError(message=LEAK)
        exc.error = MagicMock(code='ResourceNotFound')
        compute = MagicMock()
        compute.virtual_machines.begin_start.side_effect = exc
        compute.virtual_machines.begin_deallocate.side_effect = exc
        with patch.object(Azure, 'compute', new_callable=PropertyMock,
                          return_value=compute):
            self.assertRaisesSafe(ResourceNotFound, azure.start_instance,
                                  'vm', 'group')
            self.assertRaisesSafe(ResourceNotFound, azure.stop_instance,
                                  'vm', 'group')

    def test_gcp_instances(self):
        gcp = adapter(Gcp, {'project_id': 'project'})
        client = MagicMock()
        client.start.side_effect = api_exceptions.NotFound(LEAK)
        client.stop.side_effect = api_exceptions.NotFound(LEAK)
        with patch.object(Gcp, 'compute_instances_client',
                          new_callable=PropertyMock, return_value=client), \
                patch.object(Gcp, 'project_id', new_callable=PropertyMock,
                             return_value='project'):
            self.assertRaisesSafe(ResourceNotFound, gcp.start_instance,
                                  'vm', 'zone')
            self.assertRaisesSafe(ResourceNotFound, gcp.stop_instance,
                                  'vm', 'zone')

    def test_alibaba_instances(self):
        alibaba = adapter(Alibaba)
        alibaba._find_region = MagicMock(return_value='region')
        alibaba._send_request = MagicMock(side_effect=ServerException(
            'InvalidInstanceId.NotFound', LEAK))
        self.assertRaisesSafe(ResourceNotFound, alibaba.start_instance,
                              ['i-1'], 'region')
        alibaba._send_request.side_effect = ServerException(
            'IncorrectInstanceStatus', LEAK)
        self.assertRaisesSafe(InvalidResourceStateException,
                              alibaba.stop_instance, ['i-1'], 'region')


class TestReviewFindings(AssertNoLeak):
    """Remote data reaching adapter errors without an exception (PR #551)"""

    def _partner_error(self, error_codes):
        azure = adapter(Azure, {'tenant': 't', 'subscription_id': 's'})
        partner = MagicMock()
        partner.customers.return_value.subscriptions.return_value \
            .get.side_effect = AzurePartnerHttpException(LEAK, error_codes,
                                                         400)
        with patch.object(Azure, 'partner', new_callable=PropertyMock,
                          return_value=partner, create=True):
            with self.assertRaises(InvalidParameterException) as ctx:
                azure._check_partner_account()
        text = str(ctx.exception)
        self.assertNoLeak(text)
        return text

    def test_azure_partner_codes(self):
        self.assertEqual(self._partner_error([900, 'InvalidTenant']),
                         'Error from Azure Partner Center '
                         '(codes: 900, InvalidTenant)')

    def test_azure_partner_codes_not_a_list(self):
        # a string is not split into characters, a long or message-like
        # code is dropped
        for codes in ['abcdef', 'x' * 200, [LEAK, 'A' * 65], None]:
            with self.subTest(codes=str(codes)[:20]):
                self.assertEqual(self._partner_error(codes),
                                 'Error from Azure Partner Center')

    def _metrics_error(self, content):
        azure = adapter(Azure)
        azure._batch_request = MagicMock(return_value={
            'responses': [{'content': content}]})
        # without the @retry decorator, which retries timeouts for 20 s
        get_metric = getattr(Azure.get_metric, '__wrapped__')
        with self.assertRaises(CloudAdapterBaseException) as ctx:
            get_metric(azure, 'ns', ['cpu'], ['/vm/1'], 300,
                       MagicMock(), MagicMock())
        self.assertNoLeak(str(ctx.exception))
        return ctx.exception

    def test_azure_metrics_errors(self):
        exc = self._metrics_error(
            {'error': {'code': 'ServerTimeout', 'message': LEAK}})
        self.assertIsInstance(exc, MetricsServerTimeoutException)
        exc = self._metrics_error(
            {'error': {'code': 'InvalidMetric', 'message': LEAK}})
        self.assertIsInstance(exc, MetricsNotFoundException)
        self.assertEqual(str(exc), 'Azure metrics not found (InvalidMetric)')
        exc = self._metrics_error(
            {'error': {'code': LEAK, 'message': LEAK}})
        self.assertEqual(str(exc), 'Azure metrics not found')
        exc = self._metrics_error({'code': 'BadRequest', 'message': LEAK})
        self.assertIsInstance(exc, MetricsNotFoundException)

    def test_databricks_value_error(self):
        databricks = adapter(Databricks)
        client = MagicMock()
        client.service_principals.list.side_effect = ValueError(LEAK)
        with patch.object(Databricks, 'account_client',
                          new_callable=PropertyMock, return_value=client), \
                patch.object(Databricks, 'client_id',
                             new_callable=PropertyMock, return_value='id'):
            with self.assertRaises(InvalidParameterException) as ctx:
                databricks.validate_credentials()
        self.assertNoLeak(str(ctx.exception))
        self.assertIsNotNone(ctx.exception.__cause__)

    def test_focus_row_error_has_no_value(self):
        error = RowParseError('start_date', 'ChargePeriodStart', LEAK,
                              'cannot parse date', error=ValueError(LEAK))
        self.assertNoLeak(str(error))
        self.assertEqual(str(error), 'start_date: cannot parse date value '
                                     'in column ChargePeriodStart')
        # the details stay available for the logs
        self.assertIn('LEAKED', error.detail)


if __name__ == '__main__':
    unittest.main()
