from contextlib import contextmanager
from copy import deepcopy
from dataclasses import asdict
import fcntl
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from ..model import Conflict, ContractError, Missing, encoded, fingerprint, identifier, integer, mapping, text
from .contracts import Snapshot, parse_changes


class DocumentStore:
    def __init__(self, location):
        self.data = Path(location).with_suffix('.json')
        self.data.parent.mkdir(exist_ok=True, parents=True)
        self.mutex = self.data.with_suffix('.lock')

    @contextmanager
    def transaction(self, update=False):
        with self.mutex.open('a') as gate:
            fcntl.flock(gate, fcntl.LOCK_EX if update else fcntl.LOCK_SH)
            try:
                if self.data.exists():
                    contents = json.loads(self.data.read_bytes())
                else:
                    contents = {'clock': 0, 'current': 0, 'editions': [], 'events': [], 'embargoes': {},
                                'watermark': {}}
                before = encoded(contents) if update else None
                yield contents
                if update and encoded(contents) != before:
                    self.commit(contents)
            finally:
                fcntl.flock(gate, fcntl.LOCK_UN)

    def commit(self, body):
        temporary = None
        try:
            with NamedTemporaryFile(dir=self.data.parent, delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(encoded(body).encode())
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.data)
            parent = os.open(self.data.parent, os.O_DIRECTORY)
            try:
                os.fsync(parent)
            finally:
                os.close(parent)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)


def edition(document, number):
    if number == 0:
        return {'rows': {}, 'index': {}, 'policy': {}, 'latest': {}, 'parent': 0, 'digest': '',
                'quarantine': []}
    if number > len(document['editions']):
        raise Missing('UNKNOWN_GENERATION')
    return document['editions'][number-1]


def assert_revision(document, request):
    expected = integer(request.get('expected_epoch'), 'expected_epoch')
    if document['clock'] != expected:
        raise Conflict('STALE_EPOCH')


def append_activation(document, operation, owner):
    document['clock'] += 1
    document['events'].append({'epoch': document['clock'], 'version': document['current'],
                               'operation': operation, 'operator': owner})


def quarantine_impact(changes, records):
    """Classify isolated bad rows by whether they would have altered the recall
    competition (same business key) or the visible group composition (same group)."""
    groups = {row['group'] for row in records.values()}
    impacted = set()
    for item in changes.quarantined:
        if item.get('key') is not None and item['key'] in records:
            impacted.add(item['key'])
        if item.get('group') in groups:
            impacted.add(item['group'])
    return impacted


class Catalog:
    def __init__(self, path, compiler):
        self.database = DocumentStore(path)
        self.compiler = compiler

    def read(self):
        with self.database.transaction() as doc:
            current = doc['current']
            payload = edition(doc, current)
            return Snapshot(doc['clock'], current, payload['parent'], payload['digest'], payload['index'],
                            payload['policy'], doc['embargoes'], payload['rows'], tuple(payload.get('quarantine', ())))

    def promote(self, request):
        mapping(request, 'catalog acceptance')
        changes = parse_changes(request)
        owner = identifier(request.get('operator', 'desk'), 'operator')
        with self.database.transaction(update=True) as doc:
            assert_revision(doc, request)
            active = doc['current']
            former = edition(doc, active)
            records, latest = former['rows'].copy(), former['latest'].copy()
            watermark = doc.setdefault('watermark', {})
            for key in changes.removed.keys() | changes.records.keys():
                incoming = changes.records.get(key)
                incoming_revision = incoming['revision'] if incoming else changes.removed[key]
                # The watermark is document-wide and never moves backwards. An equal revision is an
                # idempotent retry (deduped below), but anything older stays blocked — even after a
                # rollback, so an old withdrawal keeps rejecting stale revisions.
                if incoming_revision < watermark.get(key, 0):
                    raise Conflict(f'{key}: STALE_RECORD' if incoming else f'{key}: STALE_TOMBSTONE')
                watermark[key] = max(watermark.get(key, 0), incoming_revision)
                latest[key] = max(latest.get(key, 0), incoming_revision)
                if incoming is None:
                    records.pop(key, None)
                else:
                    records[key] = incoming
            if len(records) > 3000:
                raise ContractError('CATALOG_CAPACITY')
            policy = mapping(request.get('policy', former['policy']), 'catalog policy')
            index = self.compiler(records, policy, former['index'], changes.records.keys() | changes.removed.keys())
            impacted_groups = sorted(quarantine_impact(changes, records))
            entry = dict(rows=records, latest=latest, policy=policy, index=index,
                         quarantine=list(changes.quarantined), impacted_groups=impacted_groups)
            digest = fingerprint(entry)
            receipt = dict(rejected=changes.rejected, quarantine=list(changes.quarantined),
                           impacted_groups=impacted_groups, degraded=bool(impacted_groups))
            if digest == former['digest']:
                return dict(epoch=doc['clock'], version=active, digest=digest, unchanged=True, **receipt)
            doc['editions'].append(entry | {'parent':active,'digest':digest})
            doc['current'] = len(doc['editions'])
            append_activation(doc, 'publish', owner)
            return dict(epoch=doc['clock'], version=doc['current'], digest=digest,
                        accepted=len(changes.records), removed=len(changes.removed), **receipt)

    def restore(self, request):
        edition_no = integer(request.get('version'), 'target edition', 1)
        owner = identifier(request.get('operator', 'desk'), 'operator')
        with self.database.transaction(update=True) as data:
            assert_revision(data, request)
            old = data['current']
            edition(data, edition_no)
            if edition_no != old:
                data['current'] = edition_no
                append_activation(data, 'rollback', owner)
            return dict(epoch=data['clock'], version=edition_no, previous=old)

    def hold(self, request):
        key = identifier(request.get('key'), 'held item')
        rev = integer(request.get('revision'), 'hold sequence', 1)
        before = request.get('blocked')
        if before not in (True, False) or type(before) is not bool:
            raise ContractError('blocked: BOOLEAN_REQUIRED')
        reason = text(request.get('reason'), 'recorded cause', 120)
        proprietor = identifier(request.get('operator', 'desk'), 'operator')
        with self.database.transaction(update=True) as data:
            assert_revision(data, request)
            if rev <= data['embargoes'].get(key, {}).get('revision', 0):
                raise Conflict('STALE_HOLD')
            flag = dict(revision=rev, blocked=before, reason=reason)
            data['embargoes'][key] = flag
            append_activation(data, 'hold', proprietor)
            return dict(key=key, epoch=data['clock'], version=data['current'], **flag)

    def release_info(self, version):
        with self.database.transaction() as data:
            item = edition(data, version)
            return {'version':version, 'records':len(item['rows']), 'digest':item['digest'], 'parent':item['parent'],
                    'tombstones':len(item['latest'].keys()-item['rows'].keys()),
                    'quarantined':len(item.get('quarantine', ())),
                    'impacted_groups':list(item.get('impacted_groups', ())),
                    'degraded':bool(item.get('impacted_groups'))}

    def history(self, after=0):
        with self.database.transaction() as current:
            return current['events'][after:after+100]
