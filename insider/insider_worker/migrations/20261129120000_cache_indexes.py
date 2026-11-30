import logging
from insider.insider_worker.migrations.base import BaseMigration

LOG = logging.getLogger(__name__)
CACHE_TTL_SECONDS = 7 * 24 * 60 * 60
KEY_INDEX = 'CacheKey'
TTL_INDEX = 'CacheUpdatedAtTtl'


class Migration(BaseMigration):
    """insider.cache (memoised cloud calls of insider-api):
    - unique index on `key` (sha1 of func_name/args/kwargs) so lookups stop
      scanning the collection; partial, because entries written before the
      key existed have no `key` field
    - TTL index on `updated_at` so stale entries are purged by Mongo
    """

    @property
    def cache(self):
        return self.db.cache

    def get_indexes(self):
        return [x['name'] for x in self.cache.list_indexes()]

    def upgrade(self):
        existing_indexes = self.get_indexes()
        if KEY_INDEX not in existing_indexes:
            LOG.info('Creating index %s', KEY_INDEX)
            self.cache.create_index(
                [('key', 1)], name=KEY_INDEX, unique=True, background=True,
                partialFilterExpression={'key': {'$exists': True}})
        else:
            LOG.info('Index %s already exists', KEY_INDEX)
        if TTL_INDEX not in existing_indexes:
            LOG.info('Creating index %s', TTL_INDEX)
            self.cache.create_index(
                [('updated_at', 1)], name=TTL_INDEX, background=True,
                expireAfterSeconds=CACHE_TTL_SECONDS)
        else:
            LOG.info('Index %s already exists', TTL_INDEX)

    def downgrade(self):
        existing_indexes = self.get_indexes()
        for index_name in (KEY_INDEX, TTL_INDEX):
            if index_name in existing_indexes:
                LOG.info('Dropping index %s', index_name)
                self.cache.drop_index(index_name)
            else:
                LOG.info('Index %s doesn\'t exist', index_name)
