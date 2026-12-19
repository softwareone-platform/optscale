import logging
import re

_LOG = logging.getLogger(__name__)

# a provider error code is shown only if it looks like one: never a message
# or a response body (MPT-29715)
_ERROR_CODE_RE = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,63}', re.ASCII)
UNEXPECTED_ERROR_MESSAGE = 'Unexpected error'


class CloudAdapterBaseException(Exception):
    """
    The message of these exceptions is returned to API users and stored in
    error fields the API returns: it must be written by us. Never build it
    from a remote response either (an error body, a field of a response). Never put the
    text of a library exception or of a remote response in it: use
    provider_error() and raise ... from exc (MPT-29715).
    """


class ResourceNotFound(CloudAdapterBaseException):
    pass


class RegionNotFoundException(ResourceNotFound):
    pass


class PricingNotFoundException(ResourceNotFound):
    pass


class AuthorizationException(CloudAdapterBaseException):
    pass


class InvalidParameterException(CloudAdapterBaseException):
    pass


class ReportConfigurationException(CloudAdapterBaseException):
    pass


class ReportFilesNotFoundException(CloudAdapterBaseException):
    pass


class CloudSettingNotSupported(CloudAdapterBaseException):
    pass


class BucketNotFoundException(CloudAdapterBaseException):
    pass


class BucketNameValidationError(CloudAdapterBaseException):
    pass


class ReportNameValidationError(CloudAdapterBaseException):
    pass


class BucketPrefixValidationError(CloudAdapterBaseException):
    pass


class CloudConnectionError(CloudAdapterBaseException):
    pass


class ConnectionTimeout(CloudAdapterBaseException):
    pass


class S3ConnectionError(CloudAdapterBaseException):
    pass


class InvalidResourceTypeException(CloudAdapterBaseException):
    pass


class MetricsNotFoundException(ResourceNotFound):
    pass


class MetricsServerTimeoutException(ResourceNotFound):
    pass


class InvalidResourceStateException(CloudAdapterBaseException):
    pass


class ForbiddenException(CloudAdapterBaseException):
    pass


def is_error_code(value):
    """True if the value is a short error code, never a message: the whole
    value must match (re.match with $ would accept a final newline)"""
    return (isinstance(value, str) and
            _ERROR_CODE_RE.fullmatch(value) is not None)


def _candidate_codes(exc):
    response = getattr(exc, 'response', None)
    if isinstance(response, dict):
        # botocore ClientError
        yield response.get('Error', {}).get('Code')
    # Alibaba ClientException / ServerException
    get_error_code = getattr(exc, 'get_error_code', None)
    if callable(get_error_code):
        yield get_error_code()
    # Azure HttpResponseError
    yield getattr(getattr(exc, 'error', None), 'code', None)
    # google api_core errors
    yield getattr(exc, 'reason', None)
    code = getattr(exc, 'code', None)
    if callable(code):
        # gRPC RpcError
        yield getattr(code(), 'name', None)
    else:
        yield code
    # requests HTTPError
    yield getattr(response, 'status_code', None)


def provider_error_code(exc):
    """Short error code of a provider / library exception, if it has one
    that looks like a code: never its message"""
    try:
        for code in _candidate_codes(exc):
            if code is None or isinstance(code, bool):
                continue
            code = str(code)
            if is_error_code(code):
                return code
    except Exception:  # pylint: disable=broad-except
        pass
    return None


def provider_error(message, exc):
    """Public message for a provider / library error: our message and the
    provider error code. The original error is logged, never returned."""
    _LOG.warning('%s: %s', message, exc)
    code = provider_error_code(exc)
    return '%s (%s)' % (message, code) if code else message


def public_error_text(exc, safe_types=(), message=UNEXPECTED_ERROR_MESSAGE):
    """Error text that can be returned to users or stored in an error field
    the API returns: our own exceptions keep their message, anything else
    (library errors, remote responses) becomes the fixed message, with the
    provider error code if any"""
    if isinstance(exc, (CloudAdapterBaseException, *safe_types)):
        return str(exc)
    _LOG.warning('Error not returned to the user: %s: %s',
                 type(exc).__name__, exc)
    code = provider_error_code(exc)
    return '%s (%s)' % (message, code) if code else message
