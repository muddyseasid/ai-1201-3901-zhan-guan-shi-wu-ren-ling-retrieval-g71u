import json
import subprocess
import sys
import threading
from urllib.error import HTTPError
from urllib.request import Request as Call, urlopen

from hallclaim.http_api import Server
from tests.fixture import Base, DEGRADED, QUERY, REGISTRY, SAMPLE


class TestEntryPoint(Base):
    def test_cli_demo_applies_correction_with_quarantine(self):
        output = subprocess.check_output([sys.executable,'-m','hallclaim','demo','--degraded'], text=True)
        result = json.loads(output)
        self.assertEqual(result['previous']['version'], 1)
        self.assertEqual(result['decision']['version'], 2)
        self.assertGreater(len(result['update']['rejected']), 0)
        self.assertNotIn('private', [item['key'] for item in result['decision']['items']])
        self.assertTrue(result['previous']['items'])

    def test_http_same_state_then_reopen(self):
        with Server(('127.0.0.1', 0), self.home) as server:
            runner = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .02})
            runner.start()
            try:
                base = f'http://127.0.0.1:{server.server_port}'
                def request(path, payload=None):
                    body = json.dumps(payload).encode() if payload is not None else None
                    req = Call(base+path, data=body, headers={'Content-Type':'application/json'})
                    with urlopen(req, timeout=3) as res:
                        self.assertEqual(res.status, 200)
                        return json.load(res)

                self.assertIn('/find-claim', request('/routes')['POST'])
                self.assertEqual(request('/healthz')['epoch'], 0)
                one = request('/releases', REGISTRY)
                first = request('/find-claim', QUERY)
                self.assertEqual((one['version'], first['version']), (1,1))
                self.assertTrue(first['items'])
                self.assertEqual(request('/find-claim', QUERY), first)
                two = request('/releases', DEGRADED)
                self.assertEqual(len(two['rejected']), 1)
                with self.assertRaises(HTTPError) as error:
                    request('/releases', DEGRADED)
                self.assertEqual(error.exception.code, 409)
                error.exception.close()
                self.assertEqual(request('/activity')['generation']['version'], 2)
            finally:
                server.shutdown()
                runner.join(timeout=3)
        self.assertEqual(self.restart().status()['version'], 2)

    def test_impactful_bad_row_keeps_cards_but_downgrades_suggestion(self):
        self.desk.catalog.promote(REGISTRY)
        live_group = SAMPLE['group']
        rogue = {'key': 'rogue', 'group': live_group, 'title': SAMPLE['title'],
                 'starts': 15001, 'ends': 15000}
        sibling = SAMPLE | {'key': 'extra', 'revision': 2, 'group': 'textile',
                            'title': '梅厅雨伞登记转交'}
        release = self.desk.catalog.promote(
            {'expected_epoch': 1, 'records': [sibling, rogue]})
        self.assertTrue(release['degraded'])
        decision = self.desk.find(QUERY)
        self.assertEqual(decision['decision'], 'NEEDS_REVIEW')
        self.assertTrue(decision['items'])
        self.assertEqual(decision['verification']['quarantine_groups'], [live_group])
        self.assertNotIn('rogue', [item['key'] for item in decision['items']])

    def test_re_eval_after_rollback_keeps_old_receipt_and_reblocks_stale_revision(self):
        from hallclaim.model import Conflict
        self.desk.catalog.promote(REGISTRY)
        original = self.desk.find(QUERY)
        self.assertEqual((original['epoch'], original['version']), (1, 1))
        self.desk.catalog.promote({'expected_epoch': 1,
                                   'records': [SAMPLE | {'revision': 2}]})
        self.desk.catalog.restore({'expected_epoch': 2, 'version': 1})
        # Same request_id is re-evaluated against the new activation (new epoch,
        # restored version), while the receipt from the earlier epoch remains on file.
        replayed = self.desk.find(QUERY)
        self.assertEqual(replayed['version'], 1)
        self.assertGreater(replayed['epoch'], original['epoch'])
        recalled = self.desk.receipts.recall_decision(original['epoch'], original['run'])
        self.assertEqual(recalled['response']['run'], original['run'])
        # The old revision cannot be resurrected after the rollback.
        with self.assertRaises(Conflict):
            self.desk.catalog.promote({'expected_epoch': 3, 'records': [SAMPLE]})

    def test_generation_change_during_request_reevaluates_and_keeps_old_receipt(self):
        from unittest.mock import patch
        self.desk.catalog.promote(REGISTRY)
        original_epoch = self.desk.catalog.read().epoch
        real_read = self.desk.catalog.read
        reads = {'count': 0}

        def moving_read():
            snap = real_read()
            reads['count'] += 1
            # On the first loop-top read, a new generation lands before the re-check,
            # so the epoch computed against becomes stale and the request must retry.
            if reads['count'] == 1:
                self.desk.catalog.promote(
                    {'expected_epoch': original_epoch, 'records': [SAMPLE | {'revision': 2}]})
            return snap

        with patch.object(self.desk.catalog, 'read', side_effect=moving_read):
            decision = self.desk.find(QUERY)
        self.assertEqual(decision['epoch'], original_epoch + 1)
        self.assertEqual(decision['version'], 2)
        # The receipt computed against the earlier epoch is retained, not dropped.
        retained = self.desk.receipts.recall_decision(original_epoch, QUERY['request_id'])
        self.assertEqual(retained['run'], QUERY['request_id'])
