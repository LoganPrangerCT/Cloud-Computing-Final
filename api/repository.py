"""League snapshots and optimistic concurrency for Azure Table Storage."""
from copy import deepcopy
from datetime import datetime, timezone
from functools import lru_cache
import json
import os
from threading import RLock
from uuid import NAMESPACE_URL, uuid4, uuid5
from zlib import compress, decompress

from azure.core import MatchConditions
from azure.core.exceptions import ResourceExistsError, ResourceModifiedError, ResourceNotFoundError
from azure.data.tables import TableClient, UpdateMode
from azure.identity import DefaultAzureCredential

from fantasy.validation import ValidationError

PARTITION = 'league'
TABLE = 'FantasyLeagues'


def utc_now():
    return datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')


def snapshot_id(league_id, owner=None):
    if league_id is None:
        return str(uuid4())
    # Salt deterministic Sleeper IDs by owner so dashboard users have isolated libraries.
    url = f'https://api.sleeper.app/v1/league/{league_id}'
    return str(uuid5(NAMESPACE_URL, f'{url}#{owner}' if owner else url))


def _new_snapshot(fields, resource_id, created_at, owner):
    return {**fields, 'id': resource_id, 'createdAt': created_at,
            'updatedAt': utc_now(), 'needsReview': False, **({'_owner': owner} if owner else {})}


class WriteConflict(Exception):
    pass


def _compress_entity(record):
    # Zlib-compress and split into 60 KB chunks to fit Azure Table Storage 64 KB property / 1 MB entity limits.
    data = compress(json.dumps(record, ensure_ascii=False, allow_nan=False).encode())
    chunk_size = 60_000
    if len(data) > 900_000:
        raise ValidationError('League snapshot exceeds the storage limit')
    return {
        'PartitionKey': PARTITION,
        'RowKey': record['id'],
        **({'Owner': record['_owner']} if '_owner' in record else {}),
        **{f'payload{index}': data[start:start + chunk_size]
           for index, start in enumerate(range(0, len(data), chunk_size))},
    }


def _decompress_entity(entity):
    chunks = sorted((k for k in entity if k.startswith('payload')), key=lambda k: int(k[7:]))
    return json.loads(decompress(b''.join(entity[k] for k in chunks)))


class _MemoryStore:
    def __init__(self):
        self.records = {}
        self.lock = RLock()

    def all(self, owner=None):
        with self.lock:
            return [(None, deepcopy(r)) for r in self.records.values()
                    if owner is None or r.get('_owner') == owner]

    def get(self, resource_id):
        with self.lock:
            record = self.records.get(resource_id)
            return (None, deepcopy(record)) if record is not None else None

    def create(self, record):
        with self.lock:
            if record['id'] in self.records:
                return False
            self.records[record['id']] = deepcopy(record)
            return True

    def replace(self, _token, record):
        with self.lock:
            if record['id'] not in self.records:
                return False
            self.records[record['id']] = deepcopy(record)
            return True

    def delete(self, _token, resource_id):
        with self.lock:
            return self.records.pop(resource_id, None) is not None


class _TableStore:
    def __init__(self, table):
        self.table = table

    def _query_rows(self, owner=None):
        if owner is not None:
            return self.table.query_entities(
                f"PartitionKey eq '{PARTITION}' and Owner eq @owner",
                parameters={'owner': owner},
            )
        return self.table.query_entities(f"PartitionKey eq '{PARTITION}'")

    def _get_row(self, resource_id):
        try:
            return self.table.get_entity(PARTITION, resource_id)
        except ResourceNotFoundError:
            return None

    def all(self, owner=None):
        return [(row.metadata['etag'], _decompress_entity(row)) for row in self._query_rows(owner)]

    def get(self, resource_id):
        row = self._get_row(resource_id)
        return (row.metadata['etag'], _decompress_entity(row)) if row is not None else None

    def create(self, record):
        try:
            self.table.create_entity(_compress_entity(record))
        except ResourceExistsError:
            return False
        return True

    def replace(self, etag, record):
        try:
            self.table.update_entity(_compress_entity(record), mode=UpdateMode.REPLACE,
                                     etag=etag, match_condition=MatchConditions.IfNotModified)
        except ResourceNotFoundError:
            return False
        except ResourceModifiedError:
            raise WriteConflict from None
        return True

    def delete(self, etag, resource_id):
        try:
            self.table.delete_entity(PARTITION, resource_id, etag=etag,
                                     match_condition=MatchConditions.IfNotModified)
        except ResourceNotFoundError:
            return False
        except ResourceModifiedError:
            raise WriteConflict from None
        return True


class LeagueRepository:
    """Shared CRUD and batch-validation orchestration over memory or Azure Table Storage."""

    def __init__(self, store=None):
        self._store = store or _MemoryStore()

    def all(self, owner=None):
        return [record for _, record in self._store.all(owner)]

    def get(self, resource_id):
        entry = self._store.get(resource_id)
        return entry[1] if entry is not None else None

    def create(self, fields, owner=None):
        saved = _new_snapshot(fields, snapshot_id(fields.get('leagueId'), owner), utc_now(), owner)
        return saved if self._store.create(saved) else None

    def replace(self, resource_id, fields):
        entry = self._store.get(resource_id)
        if entry is None:
            return None
        token, old = entry
        saved = _new_snapshot(fields, resource_id, old['createdAt'], old.get('_owner'))
        return saved if self._store.replace(token, saved) else None

    def delete(self, resource_id, owner=None):
        entry = self._store.get(resource_id)
        if entry is None:
            return False
        token, record = entry
        if owner is not None and record.get('_owner') != owner:
            return False
        return self._store.delete(token, resource_id)

    def validate(self, rule):
        updated = 0
        for token, record in self._store.all():
            for _ in range(5):
                review = rule(record)
                if record.get('needsReview', False) == review:
                    break
                record['needsReview'] = review
                try:
                    if not self._store.replace(token, record):
                        break
                except WriteConflict:
                    refreshed = self._store.get(record['id'])
                    if refreshed is None:
                        break
                    token, record = refreshed
                    continue
                updated += 1
                break
            else:
                raise WriteConflict('Validation encountered repeated concurrent writes')
        return updated


class TableLeagueRepository(LeagueRepository):
    def __init__(self, table):
        super().__init__(_TableStore(table))


@lru_cache
def make_repository():
    if os.environ.get('TABLE_CONNECTION_STRING'):
        table = TableClient.from_connection_string(os.environ['TABLE_CONNECTION_STRING'], TABLE)
    elif os.environ.get('TABLE_ENDPOINT'):
        table = TableClient(endpoint=os.environ['TABLE_ENDPOINT'], table_name=TABLE,
                            credential=DefaultAzureCredential())
    elif os.environ.get('KEY_VAULT_URL') or os.environ.get('WEBSITE_SITE_NAME'):
        raise RuntimeError('Hosted API requires TABLE_ENDPOINT')
    else:
        return LeagueRepository()
    return TableLeagueRepository(table)
