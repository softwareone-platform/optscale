import functools
import hashlib
import json
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import bson
from cachetools import TTLCache
from pymongo import MongoClient
from pymongo.errors import DuplicateKeyError
from tornado.ioloop import IOLoop

from optscale_client.rest_api_client.client_v2 import Client as RestClient
from tools.optscale_exceptions.http_exc import OptHTTPError
from tools.optscale_time import utcnow
from insider.insider_api.exceptions import Err

LOG = logging.getLogger(__name__)


def _env_int(name, default):
    value = os.environ.get(name)
    if value is None or value == '':
        return default
    try:
        return int(value)
    except ValueError:
        LOG.warning('Invalid value %r for %s, using %s', value, name, default)
        return default


# size of the pool that runs controller methods for the request handlers
REQUEST_WORKERS = _env_int('INSIDER_API_REQUEST_WORKERS', 30)
# requests in flight (running + queued) above which new ones get 503
MAX_IN_FLIGHT = _env_int('INSIDER_API_MAX_IN_FLIGHT', REQUEST_WORKERS * 2)
RETRY_AFTER_SECONDS = _env_int('INSIDER_API_RETRY_AFTER', 5)
# threads used by one request to call the clouds (was 50)
MAX_PARALLEL_REQUESTS = _env_int('INSIDER_API_CLOUD_CALL_WORKERS', 8)
# validity of a cached cloud call stored in insider.cache
DEFAULT_CACHE_TIME = _env_int('INSIDER_API_CACHE_TIME', 60 * 60 * 12)
# after expiry, a stale entry is still served for this long while one
# background refresh runs, so the daily expiry never produces a burst
STALE_GRACE_TIME = _env_int('INSIDER_API_CACHE_STALE_GRACE', 60 * 60)
# in-process copy of the hottest cache entries
LOCAL_CACHE_TTL = _env_int('INSIDER_API_LOCAL_CACHE_TTL', 15 * 60)
LOCAL_CACHE_SIZE = _env_int('INSIDER_API_LOCAL_CACHE_SIZE', 32)
# cloud adapters (SDK clients, tokens, sessions) reused across requests
ADAPTER_CACHE_TTL = _env_int('INSIDER_API_ADAPTER_TTL', 60 * 60)
ADAPTER_CACHE_SIZE = _env_int('INSIDER_API_ADAPTER_CACHE_SIZE', 64)
# a cached result above this size is not written to Mongo (16 MB BSON limit)
MAX_CACHE_DOCUMENT_SIZE = 15 * 1024 * 1024
MONGO_CLIENT_OPTIONS = {
    'serverSelectionTimeoutMS': 30000,
    'connectTimeoutMS': 20000,
    'socketTimeoutMS': 120000,
}

tp_executor = ThreadPoolExecutor(REQUEST_WORKERS,
                                 thread_name_prefix='insider-request')

_MISSING = object()


def _short_repr(value, limit=200):
    text = repr(value)
    return text if len(text) <= limit else text[:limit] + '...'


class InFlightLimiter:
    """Counts requests handed to the request executor and refuses new ones
    above the limit, so the queue (and the memory it holds) stays bounded."""

    def __init__(self, limit):
        self.limit = limit
        self._count = 0
        self._lock = threading.Lock()

    @property
    def count(self):
        return self._count

    def try_acquire(self):
        with self._lock:
            if self.limit and self._count >= self.limit:
                return False
            self._count += 1
            return True

    def release(self):
        with self._lock:
            if self._count > 0:
                self._count -= 1


def _close_quietly(obj):
    """Release SDK resources (gRPC channels, sessions) of an evicted
    adapter when it offers a close() method."""
    close = getattr(obj, 'close', None)
    if not callable(close):
        return
    try:
        close()
    except Exception as exc:  # pylint: disable=broad-exception-caught
        LOG.warning('Failed to close %s: %s', type(obj).__name__, exc)


class _AdapterStore(TTLCache):
    """TTLCache that closes adapters it drops, whether by size, by expiry
    or by clear(). Not thread-safe: callers hold AdapterCache._lock."""

    def popitem(self):
        key, adapter = super().popitem()
        _close_quietly(adapter)
        return key, adapter

    def expire(self, now=None):  # pylint: disable=arguments-renamed
        expired = super().expire(now) or []
        for _key, adapter in expired:
            _close_quietly(adapter)
        return expired


class AdapterCache:
    """Cloud adapters keyed by (class, hash of config) with a TTL. Reusing
    them keeps SDK clients, MSAL tokens and boto3 sessions alive across
    requests instead of rebuilding them for every call. Every adapter
    refreshes its own tokens (MSAL, STS assume-role, google-auth, the
    yandexcloud auth plugin), so the TTL only bounds how long a stale
    client configuration survives, it is not a credential lifetime."""

    def __init__(self, ttl=ADAPTER_CACHE_TTL, size=ADAPTER_CACHE_SIZE):
        self.ttl = ttl
        self.size = size
        self._lock = threading.Lock()
        self._items = (_AdapterStore(maxsize=size, ttl=ttl)
                       if size > 0 and ttl > 0 else None)

    @staticmethod
    def make_key(adapter_cls, config):
        digest = hashlib.sha256(json.dumps(
            config, sort_keys=True, default=str).encode('utf-8')).hexdigest()
        return '%s.%s:%s' % (adapter_cls.__module__, adapter_cls.__name__,
                             digest)

    def get(self, adapter_cls, config):
        if self._items is None:
            return adapter_cls(config)
        key = self.make_key(adapter_cls, config)
        with self._lock:
            adapter = self._items.get(key)
            if adapter is None:
                adapter = adapter_cls(config)
                self._items[key] = adapter
            return adapter

    def clear(self):
        if self._items is None:
            return
        with self._lock:
            self._items.clear()

    def __len__(self):
        if self._items is None:
            return 0
        with self._lock:
            return len(self._items)


class CloudCallCache:
    """Memoisation of cloud SDK calls.

    Lookup order: in-process LRU (short TTL) -> insider.cache in Mongo
    (12 h) -> the cloud. A per-key lock makes concurrent misses wait for one
    fetch instead of each calling the cloud (singleflight). An entry between
    12 h and 13 h old is served stale while a single background refresh
    runs. Results bigger than the BSON limit are kept in the local cache only.
    """

    def __init__(self, cache_time=DEFAULT_CACHE_TIME,
                 stale_grace=STALE_GRACE_TIME, local_ttl=LOCAL_CACHE_TTL,
                 local_size=LOCAL_CACHE_SIZE,
                 max_document_size=MAX_CACHE_DOCUMENT_SIZE):
        self.cache_time = cache_time
        self.stale_grace = stale_grace
        self.local_ttl = local_ttl
        self.local_size = local_size
        self.max_document_size = max_document_size
        self._lock = threading.Lock()
        self._key_locks = {}
        self._local = (TTLCache(maxsize=local_size, ttl=local_ttl)
                       if local_size > 0 and local_ttl > 0 else None)
        self._refreshing = set()
        self._refresh_executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix='insider-cache-refresh')
        self.stats = {'local_hits': 0, 'mongo_hits': 0, 'stale_hits': 0,
                      'cloud_calls': 0, 'oversized': 0}

    @staticmethod
    def make_key(func_name, args, kwargs):
        payload = json.dumps([func_name, list(args), kwargs],
                             sort_keys=True, default=str)
        return hashlib.sha1(payload.encode('utf-8')).hexdigest()

    # --- in-process cache -------------------------------------------------
    def _local_get(self, key):
        if self._local is None:
            return _MISSING
        with self._lock:
            return self._local.get(key, _MISSING)

    def _local_put(self, key, result):
        if self._local is None:
            return
        with self._lock:
            self._local[key] = result

    def clear_local(self):
        if self._local is None:
            return
        with self._lock:
            self._local.clear()

    # --- Mongo tier -------------------------------------------------------
    def _find(self, collection, key, func_name, args, kwargs):
        doc = collection.find_one({'key': key})
        if doc is not None:
            return doc
        # entry written before keys existed: adopt it so the next lookup
        # uses the index
        legacy = collection.find_one({
            'func_name': func_name, 'args': list(args), 'kwargs': kwargs,
            'key': {'$exists': False}})
        if legacy is not None:
            collection.update_one({'_id': legacy['_id']},
                                  {'$set': {'key': key}})
        return legacy

    def _age(self, doc):
        updated_at = doc.get('updated_at')
        if updated_at is None:
            return float('inf')
        return (utcnow() - updated_at).total_seconds()

    def _store(self, collection, key, func_name, args, kwargs, result):
        doc = {
            'key': key,
            'func_name': func_name,
            'args': list(args),
            'kwargs': kwargs,
            'result': result,
            'updated_at': utcnow(),
        }
        try:
            size = len(bson.encode(doc))
        except Exception as exc:  # pylint: disable=broad-exception-caught
            LOG.warning('Could not measure cache entry for %s: %s',
                        func_name, exc)
            size = 0
        if size > self.max_document_size:
            self.stats['oversized'] += 1
            LOG.warning('Cache entry for %s (%s) is %.1f MB, above the %d MB '
                        'limit; kept in memory only', func_name,
                        _short_repr(args), size / 1048576,
                        self.max_document_size // 1048576)
            return False
        try:
            collection.update_one({'key': key}, {'$set': doc}, upsert=True)
        except DuplicateKeyError:
            # another process stored the same key between our lookup and
            # this upsert; its copy is as good as ours
            LOG.info('Cache entry for %s written concurrently', func_name)
            return True
        collection.delete_many({
            'func_name': func_name, 'args': list(args), 'kwargs': kwargs,
            'key': {'$exists': False}})
        return True

    # --- fetch ------------------------------------------------------------
    def _key_lock(self, key):
        with self._lock:
            lock = self._key_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._key_locks[key] = lock
            return lock

    def _call(self, fn, args, kwargs):
        func_name = fn.__name__
        start = time.monotonic()
        result = fn(*args, **kwargs)
        self.stats['cloud_calls'] += 1
        LOG.info('Cloud call %s%s executed in %.1fs', func_name,
                 _short_repr((list(args), kwargs)), time.monotonic() - start)
        return result

    def _fetch(self, collection, key, fn, args, kwargs):
        func_name = fn.__name__
        with self._key_lock(key):
            # another thread may have finished the same fetch while we waited
            result = self._local_get(key)
            if result is not _MISSING:
                return result
            doc = self._find(collection, key, func_name, args, kwargs)
            if doc is not None and self._age(doc) < self.cache_time:
                self._local_put(key, doc['result'])
                return doc['result']
            result = self._call(fn, args, kwargs)
            self._local_put(key, result)
            self._store(collection, key, func_name, args, kwargs, result)
            return result

    def _refresh(self, collection, key, fn, args, kwargs):
        try:
            with self._key_lock(key):
                doc = self._find(collection, key, fn.__name__, args, kwargs)
                if doc is not None and self._age(doc) < self.cache_time:
                    return
                result = self._call(fn, args, kwargs)
                self._local_put(key, result)
                self._store(collection, key, fn.__name__, args, kwargs,
                            result)
        except Exception as exc:  # pylint: disable=broad-exception-caught
            LOG.warning('Background refresh of %s failed: %s',
                        fn.__name__, exc)
        finally:
            with self._lock:
                self._refreshing.discard(key)

    def _schedule_refresh(self, collection, key, fn, args, kwargs):
        with self._lock:
            if key in self._refreshing:
                return False
            self._refreshing.add(key)
        self._refresh_executor.submit(
            self._refresh, collection, key, fn, args, kwargs)
        return True

    def get(self, collection, fn, *args, **kwargs):
        func_name = fn.__name__
        key = self.make_key(func_name, args, kwargs)
        result = self._local_get(key)
        if result is not _MISSING:
            self.stats['local_hits'] += 1
            return result
        doc = self._find(collection, key, func_name, args, kwargs)
        if doc is not None:
            age = self._age(doc)
            if age < self.cache_time:
                self.stats['mongo_hits'] += 1
                self._local_put(key, doc['result'])
                return doc['result']
            if age < self.cache_time + self.stale_grace:
                self.stats['stale_hits'] += 1
                self._schedule_refresh(collection, key, fn, args, kwargs)
                return doc['result']
        return self._fetch(collection, key, fn, args, kwargs)

    def close(self):
        self._refresh_executor.shutdown(wait=False)


class SharedResources:
    """Per-process objects shared by every request: Mongo and REST clients,
    cloud adapters, the cloud call cache and the in-flight limiter."""

    def __init__(self, config_cl):
        self.config_cl = config_cl
        self._lock = threading.Lock()
        self._mongo_client = None
        self._rest_client = None
        self.adapters = AdapterCache()
        self.cloud_cache = CloudCallCache()
        self.in_flight = InFlightLimiter(MAX_IN_FLIGHT)

    @property
    def mongo_client(self):
        if self._mongo_client is None:
            with self._lock:
                if self._mongo_client is None:
                    mongo_params = self.config_cl.mongo_params()
                    self._mongo_client = MongoClient(
                        mongo_params[0], **MONGO_CLIENT_OPTIONS)
        return self._mongo_client

    @property
    def rest_client(self):
        if self._rest_client is None:
            with self._lock:
                if self._rest_client is None:
                    self._rest_client = RestClient(
                        url=self.config_cl.restapi_url(), verify=False,
                        secret=self.config_cl.cluster_secret())
        return self._rest_client

    def cloud_executor(self, mongo_client=None):
        return CachedThreadPoolExecutor(
            mongo_client if mongo_client is not None else self.mongo_client,
            self.cloud_cache)

    def close(self):
        self.cloud_cache.close()
        if self._mongo_client is not None:
            self._mongo_client.close()


class CachedCloudCaller:
    def __init__(self, mongo_cl, cache=None):
        self.mongo_cl = mongo_cl
        self.cache = cache if cache is not None else CloudCallCache()

    @property
    def cache_collection(self):
        return self.mongo_cl.insider.cache

    def cached_cloud_call(self, fn, *args, **kwargs):
        return self.cache.get(self.cache_collection, fn, *args, **kwargs)


class CachedThreadPoolExecutor(ThreadPoolExecutor):
    def __init__(self, mongo_cl, cache=None, max_workers=None):
        super().__init__(max_workers=max_workers or MAX_PARALLEL_REQUESTS,
                         thread_name_prefix='insider-cloud-call')
        self.caller = CachedCloudCaller(mongo_cl, cache)

    def submit(self, fn, *args, **kwargs):
        return super().submit(self.caller.cached_cloud_call,
                              fn, *args, **kwargs)


class BaseController(object):

    def __init__(self, config=None, resources=None):
        super().__init__()
        self._config = config
        self._resources = (resources if resources is not None
                           else SharedResources(config))

    @property
    def resources(self):
        return self._resources

    @property
    def mongo_client(self):
        return self._resources.mongo_client

    @property
    def discoveries_collection(self):
        return self.mongo_client.insider.discoveries

    @property
    def azure_prices_collection(self):
        return self.mongo_client.insider.azure_prices

    @property
    def rest_client(self):
        return self._resources.rest_client

    def get_adapter(self, adapter_cls, config):
        return self._resources.adapters.get(adapter_cls, config)

    def cloud_caller(self):
        return CachedCloudCaller(self.mongo_client,
                                 self._resources.cloud_cache)

    def cloud_executor(self):
        return CachedThreadPoolExecutor(self.mongo_client,
                                        self._resources.cloud_cache)

    def get_cloud_account(self, cloud_account_id):
        _, resp = self.rest_client.cloud_account_get(
                cloud_account_id)
        return resp

    def get_service_credentials(self, cloud_type):
        return self._config.read_branch(f'/service_credentials/{cloud_type}')


class BaseAsyncControllerWrapper(object):
    """
    Used to wrap sync controller methods to return futures
    """
    def __init__(self, config_cl=None, resources=None):
        self.config_cl = config_cl
        self.resources = (resources if resources is not None
                          else SharedResources(config_cl))
        self.executor = tp_executor
        self._controller = None
        self.io_loop = IOLoop.current()

    @property
    def controller(self):
        if not self._controller:
            self._controller = self._get_controller_class()(
                self.config_cl, resources=self.resources)
        return self._controller

    def _get_controller_class(self):
        raise NotImplementedError

    def get_awaitable(self, meth_name, *args, **kwargs):
        method = getattr(self.controller, meth_name)
        limiter = self.resources.in_flight
        if not limiter.try_acquire():
            LOG.warning('Too many requests in flight (%s), refusing %s',
                        limiter.count, meth_name)
            raise OptHTTPError(503, Err.OI0025, [])
        try:
            future = self.io_loop.run_in_executor(
                self.executor, functools.partial(method, *args, **kwargs))
        except Exception:
            limiter.release()
            raise
        future.add_done_callback(lambda _f: limiter.release())
        return future

    def __getattr__(self, name):
        def _missing(*args, **kwargs):
            return self.get_awaitable(name, *args, **kwargs)
        return _missing
