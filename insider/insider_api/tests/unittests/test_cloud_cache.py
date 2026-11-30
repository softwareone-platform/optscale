import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from unittest.mock import patch

import mongomock

from insider.insider_api.controllers.base import (
    AdapterCache, CloudCallCache, InFlightLimiter, CachedThreadPoolExecutor)
from tools.optscale_time import utcnow


class Counter:
    """A fake cloud call that records how many times it ran"""

    def __init__(self, result=None, delay=0.0, error=None):
        self.calls = 0
        self.result = result if result is not None else {'skus': [1, 2, 3]}
        self.delay = delay
        self.error = error
        self._lock = threading.Lock()

    def __call__(self, *args, **kwargs):
        with self._lock:
            self.calls += 1
        if self.delay:
            time.sleep(self.delay)
        if self.error:
            raise self.error
        return self.result

    # CloudCallCache keys entries by fn.__name__
    __name__ = 'get_flavors_info'


class TestCloudCallCache(unittest.TestCase):
    def setUp(self):
        self.mongo = mongomock.MongoClient()
        self.collection = self.mongo.insider.cache

    def _cache(self, **kwargs):
        params = dict(cache_time=3600, stale_grace=600, local_ttl=300,
                      local_size=8)
        params.update(kwargs)
        return CloudCallCache(**params)

    def test_miss_calls_cloud_once_and_stores(self):
        cache = self._cache()
        fn = Counter()
        self.assertEqual(cache.get(self.collection, fn, 'a', x=1), fn.result)
        self.assertEqual(cache.get(self.collection, fn, 'a', x=1), fn.result)
        self.assertEqual(fn.calls, 1)
        docs = list(self.collection.find({}))
        self.assertEqual(len(docs), 1)
        doc = docs[0]
        self.assertEqual(doc['key'], cache.make_key('get_flavors_info',
                                                    ['a'], {'x': 1}))
        self.assertEqual(doc['func_name'], 'get_flavors_info')
        self.assertEqual(doc['args'], ['a'])
        self.assertEqual(doc['kwargs'], {'x': 1})
        self.assertEqual(doc['result'], fn.result)

    def test_different_args_are_different_entries(self):
        cache = self._cache()
        fn = Counter()
        cache.get(self.collection, fn, 'a')
        cache.get(self.collection, fn, 'b')
        cache.get(self.collection, fn, 'a', region='x')
        self.assertEqual(fn.calls, 3)
        self.assertEqual(self.collection.count_documents({}), 3)

    def test_mongo_hit_without_local_cache(self):
        # a second process (no local cache) must read the Mongo entry
        first = self._cache()
        fn = Counter()
        first.get(self.collection, fn)
        second = self._cache(local_size=0)
        self.assertEqual(second.get(self.collection, fn), fn.result)
        self.assertEqual(fn.calls, 1)
        self.assertEqual(second.stats['mongo_hits'], 1)

    def test_singleflight_concurrent_misses_call_cloud_once(self):
        cache = self._cache()
        fn = Counter(delay=0.2)
        with ThreadPoolExecutor(max_workers=10) as pool:
            futures = [pool.submit(cache.get, self.collection, fn, 'r')
                       for _ in range(10)]
            results = [f.result() for f in futures]
        self.assertEqual(fn.calls, 1)
        self.assertTrue(all(r == fn.result for r in results))
        self.assertEqual(self.collection.count_documents({}), 1)

    def test_singleflight_error_is_not_cached(self):
        cache = self._cache()
        fn = Counter(error=ValueError('boom'))
        with self.assertRaises(ValueError):
            cache.get(self.collection, fn)
        self.assertEqual(self.collection.count_documents({}), 0)
        fn.error = None
        self.assertEqual(cache.get(self.collection, fn), fn.result)
        self.assertEqual(fn.calls, 2)

    def test_expired_entry_is_refetched(self):
        cache = self._cache(stale_grace=0)
        fn = Counter()
        cache.get(self.collection, fn)
        cache.clear_local()
        self.collection.update_many({}, {'$set': {
            'updated_at': utcnow() - timedelta(seconds=3601)}})
        fn.result = {'skus': ['new']}
        self.assertEqual(cache.get(self.collection, fn), {'skus': ['new']})
        self.assertEqual(fn.calls, 2)
        self.assertEqual(self.collection.count_documents({}), 1)

    def test_stale_entry_served_while_refreshing_once(self):
        cache = self._cache()
        fn = Counter()
        old_result = cache.get(self.collection, fn)
        cache.clear_local()
        self.collection.update_many({}, {'$set': {
            'updated_at': utcnow() - timedelta(seconds=3700)}})
        fn.result = {'skus': ['new']}
        fn.delay = 0.2
        # stale window: callers get the old value immediately
        start = time.monotonic()
        results = [cache.get(self.collection, fn) for _ in range(5)]
        self.assertLess(time.monotonic() - start, 0.2)
        self.assertTrue(all(r == old_result for r in results))
        # one background refresh runs and lands in Mongo and in memory
        deadline = time.monotonic() + 5
        while fn.calls < 2 and time.monotonic() < deadline:
            time.sleep(0.05)
        cache._refresh_executor.shutdown(wait=True)
        self.assertEqual(fn.calls, 2)
        self.assertEqual(self.collection.find_one({})['result'],
                         {'skus': ['new']})
        self.assertEqual(cache.stats['stale_hits'], 5)
        self.assertEqual(cache.get(self.collection, fn), {'skus': ['new']})
        self.assertEqual(fn.calls, 2)

    def test_legacy_entry_is_adopted(self):
        # entry written by the previous version: no key field
        self.collection.insert_one({
            'func_name': 'get_flavors_info', 'args': ['a'], 'kwargs': {},
            'result': {'legacy': True}, 'updated_at': utcnow()})
        cache = self._cache()
        fn = Counter()
        self.assertEqual(cache.get(self.collection, fn, 'a'), {'legacy': True})
        self.assertEqual(fn.calls, 0)
        doc = self.collection.find_one({})
        self.assertEqual(doc['key'], cache.make_key('get_flavors_info',
                                                    ['a'], {}))
        self.assertEqual(self.collection.count_documents({}), 1)

    def test_rewrite_removes_legacy_duplicates(self):
        self.collection.insert_one({
            'func_name': 'get_flavors_info', 'args': [], 'kwargs': {},
            'result': {'legacy': True},
            'updated_at': utcnow() - timedelta(days=2)})
        cache = self._cache(stale_grace=0)
        fn = Counter()
        self.assertEqual(cache.get(self.collection, fn), fn.result)
        self.assertEqual(fn.calls, 1)
        docs = list(self.collection.find({}))
        self.assertEqual(len(docs), 1)
        self.assertIn('key', docs[0])

    def test_oversized_result_is_not_written_but_served(self):
        cache = self._cache(max_document_size=1024)
        fn = Counter(result={'blob': 'x' * 4096})
        self.assertEqual(cache.get(self.collection, fn), fn.result)
        self.assertEqual(self.collection.count_documents({}), 0)
        self.assertEqual(cache.stats['oversized'], 1)
        # same process: served from memory, no second cloud call
        self.assertEqual(cache.get(self.collection, fn), fn.result)
        self.assertEqual(fn.calls, 1)

    def test_local_cache_is_bounded(self):
        cache = self._cache(local_size=2)
        fn = Counter()
        for i in range(5):
            cache.get(self.collection, fn, i)
        self.assertEqual(len(cache._local), 2)

    def test_local_cache_expiry_falls_back_to_mongo(self):
        cache = self._cache(local_ttl=0.01)
        fn = Counter()
        cache.get(self.collection, fn)
        time.sleep(0.02)
        self.assertEqual(cache.get(self.collection, fn), fn.result)
        self.assertEqual(fn.calls, 1)
        self.assertEqual(cache.stats['mongo_hits'], 1)

    def test_executor_submits_through_cache(self):
        cache = self._cache()
        fn = Counter()
        with CachedThreadPoolExecutor(self.mongo, cache) as executor:
            self.assertEqual(executor._max_workers, 8)
            futures = [executor.submit(fn, 'r') for _ in range(4)]
            for f in futures:
                self.assertEqual(f.result(), fn.result)
        self.assertEqual(fn.calls, 1)

    def test_key_is_order_independent_for_kwargs(self):
        self.assertEqual(CloudCallCache.make_key('f', [1], {'a': 1, 'b': 2}),
                         CloudCallCache.make_key('f', (1,), {'b': 2, 'a': 1}))
        self.assertNotEqual(CloudCallCache.make_key('f', [1], {}),
                            CloudCallCache.make_key('g', [1], {}))


class FakeAdapter:
    instances = 0

    def __init__(self, config):
        self.config = config
        FakeAdapter.instances += 1


class ClosableAdapter(FakeAdapter):
    def __init__(self, config):
        super().__init__(config)
        self.closed = 0

    def close(self):
        self.closed += 1


class BrokenCloseAdapter(FakeAdapter):
    def close(self):
        raise RuntimeError('channel already closed')


class TestAdapterCache(unittest.TestCase):
    def setUp(self):
        FakeAdapter.instances = 0

    def test_same_config_reuses_adapter(self):
        cache = AdapterCache(ttl=60, size=4)
        config = {'client_id': 'a', 'secret': 's', 'nested': {'x': [1, 2]}}
        first = cache.get(FakeAdapter, config)
        second = cache.get(FakeAdapter, dict(config))
        self.assertIs(first, second)
        self.assertEqual(FakeAdapter.instances, 1)

    def test_different_config_creates_new_adapter(self):
        cache = AdapterCache(ttl=60, size=4)
        cache.get(FakeAdapter, {'client_id': 'a'})
        cache.get(FakeAdapter, {'client_id': 'b'})
        self.assertEqual(FakeAdapter.instances, 2)

    def test_expired_adapter_is_rebuilt(self):
        cache = AdapterCache(ttl=0.01, size=4)
        cache.get(FakeAdapter, {'client_id': 'a'})
        time.sleep(0.02)
        cache.get(FakeAdapter, {'client_id': 'a'})
        self.assertEqual(FakeAdapter.instances, 2)

    def test_size_is_bounded(self):
        cache = AdapterCache(ttl=60, size=2)
        for i in range(5):
            cache.get(FakeAdapter, {'client_id': i})
        self.assertEqual(len(cache), 2)

    def test_disabled_cache_builds_every_time(self):
        cache = AdapterCache(ttl=0, size=0)
        cache.get(FakeAdapter, {'client_id': 'a'})
        cache.get(FakeAdapter, {'client_id': 'a'})
        self.assertEqual(FakeAdapter.instances, 2)

    def test_secret_is_not_in_key(self):
        key = AdapterCache.make_key(FakeAdapter, {'secret': 'hunter2'})
        self.assertNotIn('hunter2', key)

    def test_evicted_adapter_is_closed(self):
        cache = AdapterCache(ttl=60, size=1)
        first = cache.get(ClosableAdapter, {'client_id': 'a'})
        cache.get(ClosableAdapter, {'client_id': 'b'})
        self.assertEqual(first.closed, 1)

    def test_expired_adapter_is_closed_on_next_access(self):
        cache = AdapterCache(ttl=0.01, size=4)
        first = cache.get(ClosableAdapter, {'client_id': 'a'})
        time.sleep(0.02)
        second = cache.get(ClosableAdapter, {'client_id': 'a'})
        self.assertIsNot(first, second)
        self.assertEqual(first.closed, 1)
        self.assertEqual(second.closed, 0)

    def test_clear_closes_all(self):
        cache = AdapterCache(ttl=60, size=4)
        adapters = [cache.get(ClosableAdapter, {'client_id': i})
                    for i in range(3)]
        cache.clear()
        self.assertEqual([a.closed for a in adapters], [1, 1, 1])
        self.assertEqual(len(cache), 0)

    def test_close_failure_does_not_break_cache(self):
        cache = AdapterCache(ttl=60, size=1)
        cache.get(BrokenCloseAdapter, {'client_id': 'a'})
        second = cache.get(BrokenCloseAdapter, {'client_id': 'b'})
        self.assertIs(cache.get(BrokenCloseAdapter, {'client_id': 'b'}),
                      second)


class TestInFlightLimiter(unittest.TestCase):
    def test_limit(self):
        limiter = InFlightLimiter(2)
        self.assertTrue(limiter.try_acquire())
        self.assertTrue(limiter.try_acquire())
        self.assertFalse(limiter.try_acquire())
        limiter.release()
        self.assertTrue(limiter.try_acquire())
        self.assertEqual(limiter.count, 2)

    def test_unlimited(self):
        limiter = InFlightLimiter(0)
        for _ in range(100):
            self.assertTrue(limiter.try_acquire())

    def test_release_never_negative(self):
        limiter = InFlightLimiter(1)
        limiter.release()
        self.assertEqual(limiter.count, 0)


class TestEnvSettings(unittest.TestCase):
    def test_env_int(self):
        from insider.insider_api.controllers.base import _env_int
        with patch.dict('os.environ', {'X_TEST_INT': '12'}):
            self.assertEqual(_env_int('X_TEST_INT', 3), 12)
        with patch.dict('os.environ', {'X_TEST_INT': 'nope'}):
            self.assertEqual(_env_int('X_TEST_INT', 3), 3)
        with patch.dict('os.environ', {'X_TEST_INT': ''}):
            self.assertEqual(_env_int('X_TEST_INT', 3), 3)
