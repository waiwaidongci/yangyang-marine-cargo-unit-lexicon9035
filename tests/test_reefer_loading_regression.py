"""Regression tests for the repaired refrigerated loading inspection.

The brief scenario is fixed by the operations team: 24 reefer tickets declare
31.2 t against a 32 t payload limit; eight weighbridge readings exceed the
declarations; one ticket's abbreviation evidence is suspended but carries a
clear weighbridge reading.  The tests pin the reconciliation totals, the
hold adjudication basis readback, batch locality, conclusion readback by
original number, idempotent review retries and the P95 latency budget.
"""
from http.client import HTTPConnection
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import json
import math
import time
import unittest

from service.application import Application
from service.domain import reefer, workflow
from service.errors import ServiceError
from service.http_api import ApiServer
from service.scenario import load_steps, play
from tests import FIXTURE_DIRECTORY


CIRCULAR = {
    'packet': 'reefer-24-circular',
    'source': 'North pier reefer notation circular',
    'entries': [
        {
            'id': 'rt-mt-net',
            'alias': 'MT',
            'dimension': 'weight',
            'basis': 'net',
            'equipment': ['reefer'],
            'factor': '1000',
            'maximum': '40000',
            'line_kind': 'manifest',
            'citation': 'Pier 41 reefer notation',
        },
        {
            'id': 'rt-rq-abbr',
            'alias': 'RQ',
            'dimension': 'weight',
            'basis': 'net',
            'equipment': ['reefer'],
            'factor': '1000',
            'maximum': '40000',
            'line_kind': 'manifest',
            'citation': 'Special reefer abbreviation RQ',
        },
    ],
}

LIMIT_KG = 32000
CONCLUSION_NO = 'rl-cn07-20261208-001'


def declaration_lines():
    """23 tickets at 1.3 MT plus one RQ ticket at 1.3 t => 31,200 kg."""
    lines = [{'ticket': f'rf-{index:02d}', 'quantity': '1.3 MT', 'decimal_mark': '.'}
             for index in range(1, 24)]
    lines.append({'ticket': 'rf-24', 'quantity': '1.3 RQ', 'decimal_mark': '.'})
    return lines


def first_weighbridge_batch():
    """Seven MT tickets at +100 kg and the suspended RQ ticket at +150 kg."""
    records = [{'ticket': f'rf-{index:02d}', 'weighbridge_kg': '1400',
                'record_id': f'WB-{index:02d}',
                'measured_at': '2026-12-07T08:00:00'}
               for index in range(1, 8)]
    records.append({'ticket': 'rf-24', 'weighbridge_kg': '1450',
                    'record_id': 'WB-24', 'measured_at': '2026-12-07T09:30:00',
                    'certificate': 'scale-cert-9'})
    return {'batch': 'wb-batch-01', 'source': 'North pier weighbridge',
            'records': records}


class ReeferLoadingTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'reefer.sqlite3'
        self.app = Application(self.path, workflow.configure, workflow.ACTIONS,
                               workflow.REPLAY_ACTIONS)
        self.app.dispatch('stage-cargo-circular', CIRCULAR)
        self.app.dispatch('publish-cargo-circular',
                          {'packet': CIRCULAR['packet'], 'expected_version': 0})
        self.flagged = self.app.dispatch('flag-evidence', {
            'incident': 'rq-abbreviation-hold', 'record': 'rt-rq-abbr',
            'effect': 'block', 'cause': 'RQ abbreviation evidence suspended',
            'expected_incident_sequence': 0})[0]
        self.assertEqual(self.flagged['incident_sequence'], 1)
        self.batch = self.app.dispatch('submit-weighbridge-batch',
                                       first_weighbridge_batch())[0]
        self.assertEqual(self.batch['inserted'], 8)
        self.payload = {'reefer_payload_kg': LIMIT_KG, 'container': 'CN-REEFER-07',
                        'lines': declaration_lines()}

    def check(self):
        return self.app.dispatch('check-reefer-payload', self.payload)[0]

    def ticket(self, result, ticket_no):
        return next(t for t in result['tickets'] if t['ticket'] == ticket_no)

    def test_declared_figures_match_the_brief(self):
        result = self.check()
        self.assertEqual(result['ticket_count'], 24)
        self.assertEqual(result['declared_total_kg'], '31200')
        self.assertEqual(result['payload_limit_kg'], 32000)
        # The declaration-only view would read 31.2 t and pass; the eight scale
        # discrepancies add 7*100 + 150 = 850 kg to the whole container.
        self.assertEqual(result['scale_ticket_count'], 8)
        self.assertEqual(result['scale_over_count'], 8)
        self.assertEqual(result['scale_difference_kg'], '850')
        self.assertEqual(result['container_total_kg'], '32050')
        self.assertEqual(result['known_net_kg'], '32050')
        self.assertEqual(result['loading_status'], 'over_payload')
        self.assertFalse(result['compliant'])

    def test_scale_deltas_are_attached_to_each_ticket(self):
        result = self.check()
        for ticket_no in ('rf-01', 'rf-07'):
            ticket = self.ticket(result, ticket_no)
            self.assertEqual(ticket['declared_kg'], '1300')
            self.assertEqual(ticket['weighbridge_kg'], '1400')
            self.assertEqual(ticket['scale_difference_kg'], '100')
            self.assertTrue(ticket['scale_over_declaration'])
            self.assertEqual(ticket['effective_kg'], '1400')
            self.assertEqual(ticket['weight_source'], 'weighbridge')

    def test_suspended_ticket_with_clear_scale_is_adopted_with_basis_readback(self):
        result = self.check()
        suspended = self.ticket(result, 'rf-24')
        self.assertTrue(suspended['suspended'])
        self.assertEqual(suspended['declaration_outcome'], 'evidence_withheld')
        # The suspended declaration is still read back from the published release.
        self.assertEqual(suspended['declared_kg'], '1300')
        self.assertEqual(suspended['weighbridge_kg'], '1450')
        self.assertEqual(suspended['ruling'], reefer.ADOPT_WEIGHBRIDGE)
        self.assertEqual(suspended['decision'], 'adopt_weighbridge')
        self.assertEqual(suspended['ruling_source'], 'system')
        self.assertEqual(suspended['disposition'], 'weighbridge_substitution_adopted')
        self.assertEqual(suspended['basis_code'], 'clear_weighbridge_substitution')
        self.assertIn('WB-24', suspended['basis'])
        self.assertIn('rq-abbreviation-hold#1', suspended['basis'])
        # Not zero, not a default pass: the scale replaces the suspended evidence.
        self.assertEqual(suspended['effective_kg'], '1450')
        self.assertTrue(suspended['adopted_weighbridge'])
        self.assertEqual(result['held_count'], 1)
        self.assertEqual(result['adopted_count'], 1)
        self.assertEqual(result['awaiting_confirmation_count'], 0)
        self.assertEqual(result['unresolved_count'], 0)
        readback = next(a for a in result['basis_readback'] if a['ticket'] == 'rf-24')
        self.assertTrue(readback['adopted'])
        self.assertEqual(readback['basis_code'], 'clear_weighbridge_substitution')
        # The hold is still visible in the per-ticket evidence.
        self.assertEqual(suspended['hold'][0]['id'], 'rt-rq-abbr')

    def test_suspended_ticket_without_scale_waits_and_is_not_zero_or_passed(self):
        # Fresh state with the suspension but no weighbridge batch at all.
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        app = Application(Path(directory.name) / 'wait.sqlite3', workflow.configure,
                          workflow.ACTIONS, workflow.REPLAY_ACTIONS)
        app.dispatch('stage-cargo-circular', CIRCULAR)
        app.dispatch('publish-cargo-circular',
                     {'packet': CIRCULAR['packet'], 'expected_version': 0})
        app.dispatch('flag-evidence', {'incident': 'rq-hold', 'record': 'rt-rq-abbr',
                                      'effect': 'block', 'cause': 'pending paper',
                                      'expected_incident_sequence': 0})
        result = app.dispatch('check-reefer-payload', self.payload)[0]
        suspended = next(t for t in result['tickets'] if t['ticket'] == 'rf-24')
        self.assertEqual(suspended['ruling'], reefer.AWAIT_WRITTEN)
        self.assertEqual(suspended['basis_code'], 'written_confirmation_required')
        self.assertIsNone(suspended['effective_kg'])
        self.assertEqual(suspended['declared_kg'], '1300')  # evidence read back
        self.assertEqual(result['loading_status'], 'weight_incomplete')
        self.assertEqual(result['inspection_status'], 'pending_written_confirmation')
        self.assertFalse(result['compliant'])
        self.assertNotEqual(result['loading_status'], 'within_payload')
        # The unresolved ticket is excluded from the counted total rather than
        # silently contributing zero; the other 23 declarations still count.
        self.assertEqual(result['container_total_kg'], '29900')

        # An operator ruling recorded through the action is read back.
        adjudication = app.dispatch('adjudicate-reefer-hold', {
            'ticket': 'rf-24', 'decision': 'await_written_confirmation',
            'operator': 'desk-lead', 'basis': 'Paper confirmation requested'})[0]
        self.assertEqual(adjudication['decision'], 'await_written_confirmation')
        self.assertEqual(adjudication['basis_code'],
                         'operator_awaits_written_confirmation')
        again = app.dispatch('check-reefer-payload', self.payload)[0]
        ticket = next(t for t in again['tickets'] if t['ticket'] == 'rf-24')
        self.assertEqual(ticket['ruling_source'], 'operator_record')
        self.assertEqual(ticket['basis'], 'Paper confirmation requested')

    def test_late_batch_updates_only_the_named_tickets(self):
        late = {'batch': 'wb-batch-02-late', 'records': [
            {'ticket': 'rf-01', 'weighbridge_kg': '1420', 'record_id': 'WB-01-R2'},
            {'ticket': 'rf-24', 'weighbridge_kg': '1460', 'record_id': 'WB-24-R2'}]}
        ingestion = self.app.dispatch('submit-weighbridge-batch', late)[0]
        self.assertEqual(ingestion['affected_tickets'], ['rf-01', 'rf-24'])
        self.assertEqual((ingestion['inserted'], ingestion['updated'],
                          ingestion['unchanged']), (0, 2, 0))
        result = self.check()
        self.assertEqual(result['scale_difference_kg'], '880')  # 850 + 20 + 10
        self.assertEqual(result['container_total_kg'], '32080')
        self.assertEqual(self.ticket(result, 'rf-01')['effective_kg'], '1420')
        self.assertEqual(self.ticket(result, 'rf-24')['effective_kg'], '1460')
        # Untouched tickets keep their previous scale records.
        self.assertEqual(self.ticket(result, 'rf-02')['effective_kg'], '1400')
        self.assertEqual(self.ticket(result, 'rf-07')['effective_kg'], '1400')
        with self.app.storage.connection() as db:
            rows = {r['ticket']: dict(r) for r in db.execute(
                'SELECT ticket,batch,scale_kg FROM reefer_weighing')}
        self.assertEqual(rows['rf-02']['batch'], 'wb-batch-01')
        self.assertEqual(rows['rf-02']['scale_kg'], '1400')
        self.assertEqual(rows['rf-01']['batch'], 'wb-batch-02-late')

    def test_batch_redelivery_with_same_digest_is_idempotent(self):
        first = self.app.dispatch('submit-weighbridge-batch', first_weighbridge_batch())[0]
        self.assertFalse(first['created'])
        self.assertTrue(first['replayed'])
        with self.app.storage.connection() as db:
            count = db.execute('SELECT COUNT(*) AS n FROM reefer_weighing_batch').fetchone()['n']
            weighing = db.execute('SELECT COUNT(*) AS n FROM reefer_weighing').fetchone()['n']
        # The redelivery is the same wb-batch-01 already stored in setUp.
        self.assertEqual((count, weighing), (1, 8))
        changed = dict(first_weighbridge_batch())
        changed['records'] = [dict(changed['records'][0], weighbridge_kg='1999')]
        with self.assertRaises(ServiceError) as caught:
            self.app.dispatch('submit-weighbridge-batch', changed)
        self.assertEqual(caught.exception.code, 'batch_reused')

    def test_issue_and_read_conclusion_by_original_number(self):
        issued = self.app.dispatch('issue-reefer-conclusion', {
            **self.payload, 'conclusion_no': CONCLUSION_NO,
            'operator': 'dispatcher-1'})[0]
        self.assertTrue(issued['created'])
        self.assertEqual(issued['conclusion_no'], CONCLUSION_NO)
        self.assertEqual(issued['container_total_kg'], '32050')
        self.assertEqual(issued['loading_status'], 'over_payload')

        # Retrying issuance with the same original number and same evidence
        # returns the stored conclusion instead of creating a new one.
        retry = self.app.dispatch('issue-reefer-conclusion', {
            **self.payload, 'conclusion_no': CONCLUSION_NO,
            'operator': 'dispatcher-1'})[0]
        self.assertFalse(retry['created'])
        self.assertTrue(retry['replayed'])
        self.assertEqual(retry['conclusion']['check_digest'],
                         issued['check_digest'])
        with self.app.storage.connection() as db:
            count = db.execute('SELECT COUNT(*) AS n FROM reefer_conclusion').fetchone()['n']
        self.assertEqual(count, 1)

        # Same number bound to different evidence is a conflict.
        with self.assertRaises(ServiceError) as caught:
            self.app.dispatch('issue-reefer-conclusion', {
                **self.payload, 'reefer_payload_kg': 33000,
                'conclusion_no': CONCLUSION_NO})
        self.assertEqual(caught.exception.code, 'conclusion_reused')

        # Read back by the original number.
        read = self.app.dispatch('read-reefer-conclusion',
                                 {'conclusion_no': CONCLUSION_NO})[0]
        self.assertEqual(read['conclusion_no'], CONCLUSION_NO)
        self.assertEqual(read['container_total_kg'], '32050')
        self.assertEqual(read['tickets'][23]['ruling'], 'adopt_weighbridge')

        # A later batch changes live state but the issued conclusion is frozen.
        self.app.dispatch('submit-weighbridge-batch', {'batch': 'wb-after-issue', 'records': [
            {'ticket': 'rf-02', 'weighbridge_kg': '1500', 'record_id': 'WB-02-R3'}]})
        self.assertEqual(self.check()['container_total_kg'], '32150')
        frozen = self.app.dispatch('read-reefer-conclusion',
                                   {'conclusion_no': CONCLUSION_NO})[0]
        self.assertEqual(frozen['container_total_kg'], '32050')
        self.assertEqual(self.ticket(frozen, 'rf-02')['weighbridge_kg'], '1400')

        with self.assertRaises(ServiceError) as missing:
            self.app.dispatch('read-reefer-conclusion',
                              {'conclusion_no': 'does-not-exist'})
        self.assertEqual(missing.exception.status, 404)
        self.assertEqual(missing.exception.code, 'conclusion_unknown')

    def test_review_retries_never_add_conclusions(self):
        self.app.dispatch('issue-reefer-conclusion', {
            **self.payload, 'conclusion_no': CONCLUSION_NO,
            'operator': 'dispatcher-1'})
        first = self.app.dispatch('review-reefer-conclusion', {
            'conclusion_no': CONCLUSION_NO, 'operator': 'lead-1',
            'verdict': 'confirmed', 'note': 'Scale evidence reconciled',
            'review_id': 'review-1'})[0]
        duplicate = self.app.dispatch('review-reefer-conclusion', {
            'conclusion_no': CONCLUSION_NO, 'operator': 'lead-1',
            'verdict': 'confirmed', 'note': 'Scale evidence reconciled',
            'review_id': 'review-1'})[0]
        second = self.app.dispatch('review-reefer-conclusion', {
            'conclusion_no': CONCLUSION_NO, 'operator': 'lead-2',
            'verdict': 'needs_revision', 'note': 'Check scale certificate'})[0]
        self.assertEqual(first['ordinal'], 1)
        self.assertTrue(first['created'])
        self.assertEqual(duplicate['ordinal'], 1)
        self.assertTrue(duplicate['replayed'])
        self.assertFalse(duplicate['created'])
        self.assertEqual(second['ordinal'], 2)
        self.assertTrue(second['created'])
        # Every review retry leaves exactly one issued conclusion.
        self.assertEqual(second['conclusion_count'], 1)
        with self.app.storage.connection() as db:
            conclusions = db.execute(
                'SELECT COUNT(*) AS n FROM reefer_conclusion').fetchone()['n']
            reviews = db.execute(
                'SELECT COUNT(*) AS n FROM reefer_conclusion_review').fetchone()['n']
        self.assertEqual((conclusions, reviews), (1, 2))
        read = self.app.dispatch('read-reefer-conclusion',
                                 {'conclusion_no': CONCLUSION_NO})[0]
        self.assertEqual([r['ordinal'] for r in read['reviews']], [1, 2])

    def test_explicit_adoption_without_scale_downgrades_to_wait(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        app = Application(Path(directory.name) / 'edge.sqlite3', workflow.configure,
                          workflow.ACTIONS, workflow.REPLAY_ACTIONS)
        app.dispatch('stage-cargo-circular', CIRCULAR)
        app.dispatch('publish-cargo-circular',
                     {'packet': CIRCULAR['packet'], 'expected_version': 0})
        app.dispatch('flag-evidence', {'incident': 'rq-hold', 'record': 'rt-rq-abbr',
                                      'effect': 'block', 'cause': 'pending',
                                      'expected_incident_sequence': 0})
        payload = {**self.payload,
                   'adjudications': [{'ticket': 'rf-24',
                                      'decision': 'adopt_weighbridge'}]}
        result = app.dispatch('check-reefer-payload', payload)[0]
        ticket = next(t for t in result['tickets'] if t['ticket'] == 'rf-24')
        self.assertEqual(ticket['ruling'], reefer.AWAIT_WRITTEN)
        self.assertEqual(ticket['basis_code'], 'weighbridge_not_definitive')
        self.assertIsNone(ticket['effective_kg'])
        self.assertEqual(result['loading_status'], 'weight_incomplete')

    def test_bare_single_weighing_record_is_accepted_without_batch(self):
        result = self.app.dispatch('record-weighbridge', {
            'ticket': 'rf-09', 'weighbridge_kg': '1500', 'record_id': 'WB-09-X'})[0]
        self.assertTrue(result['adhoc'])
        self.assertIsNone(result['batch'])
        self.assertEqual(result['affected_tickets'], ['rf-09'])
        check = self.check()
        ticket = self.ticket(check, 'rf-09')
        self.assertEqual(ticket['weighbridge_kg'], '1500')
        self.assertEqual(ticket['effective_kg'], '1500')

    def test_inline_scale_and_direct_kg_inputs_are_supported(self):
        lines = [{'ticket': f'x-{i}', 'declared_kg': '1000',
                  'weighbridge_kg': '1100'} for i in range(1, 3)]
        result = self.app.dispatch('check-reefer-payload',
                                   {'reefer_payload_kg': 2500, 'lines': lines})[0]
        self.assertEqual(result['declared_total_kg'], '2000')
        self.assertEqual(result['scale_difference_kg'], '200')
        self.assertEqual(result['container_total_kg'], '2200')
        self.assertEqual(result['loading_status'], 'within_payload')
        self.assertTrue(result['compliant'])

    def test_check_24_tickets_p95_is_within_180_milliseconds(self):
        for _ in range(5):
            self.check()
        samples = []
        for _ in range(61):
            started = time.perf_counter()
            self.check()
            samples.append((time.perf_counter() - started) * 1000.0)
        samples.sort()
        p95 = samples[min(len(samples) - 1, math.ceil(0.95 * len(samples)) - 1)]
        self.assertLessEqual(p95, 180.0, f'P95 latency {p95:.1f}ms exceeded 180ms')

    def test_fixture_scenario_plays_end_to_end(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        app = Application(Path(directory.name) / 'scenario.sqlite3',
                          workflow.configure, workflow.ACTIONS, workflow.REPLAY_ACTIONS)
        steps = load_steps(FIXTURE_DIRECTORY / 'reefer-loading-24.json')
        report = play(app, steps)
        self.assertEqual(report['passed'], len(steps))
        with app.storage.connection() as db:
            self.assertEqual(db.execute(
                'SELECT COUNT(*) AS n FROM reefer_conclusion').fetchone()['n'], 1)
            self.assertEqual(db.execute(
                'SELECT COUNT(*) AS n FROM reefer_conclusion_review').fetchone()['n'], 1)

    def test_http_surface_dispatches_reefer_actions(self):
        api = ApiServer(('127.0.0.1', 0), self.app)
        self.addCleanup(api.server_close)
        thread = Thread(target=api.serve_forever, kwargs={'poll_interval': 0.02}, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(api.shutdown)
        conn = HTTPConnection(*api.server_address, timeout=5)
        body = json.dumps({'reefer_payload_kg': LIMIT_KG, 'lines': declaration_lines(),
                           'container': 'CN-REEFER-07'}).encode('utf-8')
        conn.request('POST', '/v1/actions/check-reefer-payload', body,
                     {'Content-Type': 'application/json'})
        response = conn.getresponse()
        self.assertEqual(response.status, 200)
        payload = json.loads(response.read())
        self.assertFalse(payload['replayed'])
        self.assertEqual(payload['result']['ticket_count'], 24)
        self.assertEqual(payload['result']['container_total_kg'], '32050')
        conn.request('GET', '/v1/actions')
        listed = json.loads(conn.getresponse().read())
        self.assertIn('check-reefer-payload', listed['actions'])
        self.assertIn('issue-reefer-conclusion', listed['actions'])
        self.assertIn('read-reefer-conclusion', listed['actions'])
        conn.close()


if __name__ == '__main__':
    unittest.main()
