"""Candidate ranking, adoption statistics and late rule updates for pending queries."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from service.application import Application
from service.domain import candidates, workflow


QUERY = {'quantity': '2.5 MTS', 'decimal_mark': '.', 'dimension': 'weight',
         'basis': 'net', 'equipment': 'reefer'}


def entry(record, alias, maximum='24000', equipment=('reefer',), dimension='weight', basis='net',
          factor='1000', line_kind='manifest'):
    return {'id': record, 'alias': alias, 'dimension': dimension, 'basis': basis,
            'equipment': list(equipment), 'factor': factor, 'maximum': maximum,
            'line_kind': line_kind, 'citation': 'Pier circular'}


class CandidateTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.app = Application(Path(directory.name) / 'candidates.sqlite3', workflow.configure, workflow.ACTIONS)
        packet = {'packet': 'first', 'source': 'North pier circular',
                  'entries': [entry('reefer-mass', 'MT'), entry('gp40-mass', 'MT', equipment=('gp40', 'gp20')),
                              entry('reefer-mass-2', 'MT')]}
        self.app.dispatch('stage-cargo-circular', packet)
        self.app.dispatch('publish-cargo-circular', {'packet': 'first', 'expected_version': 0})

    def publish(self, packet, entries):
        self.app.dispatch('stage-cargo-circular', {'packet': packet, 'source': 'Amendment', 'entries': entries})
        head = self.app.dispatch('publication-history', {})[0]['live_version']
        self.app.dispatch('publish-cargo-circular', {'packet': packet, 'expected_version': head})

    def search(self, **changes):
        return self.app.dispatch('interpret-cargo-quantity', QUERY | changes)[0]

    def complete(self, case, adopt):
        self.app.dispatch('capture-declaration-query', {'case': case, 'query': QUERY, 'adopt': adopt})
        version = self.app.dispatch('publication-history', {})[0]['live_version']
        self.app.dispatch('review-observation', {
            'case': case, 'operator': 'clerk', 'note': 'adopted',
            'verdict': 'needs_revision', 'expected_version': version, 'expected_incident_sequence': 0})

    # -- candidate ranking -------------------------------------------------

    def test_non_exact_term_suggests_at_most_three_valid_candidates(self):
        found = self.search()
        self.assertEqual(found['match_ids'], [])
        self.assertEqual(found['outcome'], 'unit_unknown_for_cargo')
        self.assertLessEqual(len(found['candidates']), candidates.MAX_CANDIDATES)
        self.assertTrue(found['candidates'])
        self.assertTrue(all(item['reason'] is None for item in found['candidates']))

    def test_published_alias_match_relates_to_the_typed_abbreviation(self):
        found = self.search()
        self.assertEqual({item['similarity'] for item in found['candidates']}, {'prefix'})

    def test_candidates_stop_at_three_and_explain_the_choice(self):
        self.publish('many', [entry(f'bulk{number}', 'MT') for number in range(4)])
        found = self.app.dispatch('interpret-cargo-quantity', {
            'quantity': '2.5 MTS', 'decimal_mark': '.', 'dimension': 'weight', 'basis': 'net',
            'equipment': 'reefer'})[0]
        self.assertEqual(len(found['candidates']), candidates.MAX_CANDIDATES)
        self.assertIsNotNone(found['candidate_note'])
        self.assertTrue(found['candidate_omitted'])

    def test_exact_hit_keeps_no_candidate_list(self):
        exact = self.app.dispatch('interpret-cargo-quantity', {
            'quantity': '2.5 MT', 'decimal_mark': '.', 'dimension': 'weight', 'basis': 'net',
            'equipment': 'reefer'})[0]
        self.assertEqual(exact['match_ids'], ['reefer-mass', 'reefer-mass-2'])
        self.assertEqual(exact['candidate_ids'], [])

    # -- adoption statistics and equipment diversity ----------------------

    def test_frequently_adopted_record_leads_the_candidate_order(self):
        self.assertEqual(self.search()['candidate_ids'],
                         ['reefer-mass', 'reefer-mass-2', 'gp40-mass'])
        self.complete('case-a', 'reefer-mass-2')
        self.complete('case-b', 'reefer-mass-2')
        self.assertEqual(self.search()['candidate_ids'][0], 'reefer-mass-2')

    def test_unseen_equipment_enters_and_a_slot_is_explained(self):
        self.publish('wide', [entry('gp20-mass', 'MT', equipment=('gp20',))])
        self.complete('case-a', 'reefer-mass')
        self.complete('case-b', 'reefer-mass')
        found = self.search()
        self.assertTrue(any(item['equipment_unseen'] for item in found['candidates']))
        self.assertIn('unseen equipment', found['candidate_note'] or '')

    # -- late upper-limit update ------------------------------------------

    def test_pending_query_containing_amended_rule_is_refreshed(self):
        self.app.dispatch('capture-declaration-query', {'case': 'pending', 'query': QUERY})
        self.publish('amend', [entry('reefer-mass', 'MT', maximum='2000')])
        found = self.app.dispatch('replay-observation', {'case': 'pending'})[0]
        self.assertTrue(found['candidates_invalidated'])
        self.assertIn('reefer-mass', found['changed_candidates'])
        self.assertNotIn('reefer-mass', found['candidate_ids'])
        self.assertTrue(all(item['reason'] is None for item in found['candidates']))

    def test_other_pending_queries_keep_candidates_and_order(self):
        self.app.dispatch('capture-declaration-query', {'case': 'pending', 'query': QUERY})
        self.publish('amend', [entry('unrelated', 'MTS', maximum='2000',
                                    equipment=('breakbulk',))])
        again = self.app.dispatch('capture-declaration-query', {'case': 'pending', 'query': QUERY})[0]
        self.assertFalse(again['candidates_invalidated'])
        self.assertEqual(again['candidates'], again['original_candidates'])
        self.assertEqual(again['candidate_ids'], ['reefer-mass', 'reefer-mass-2', 'gp40-mass'])

    def test_completed_query_reads_back_saved_candidates_by_case_number(self):
        self.app.dispatch('capture-declaration-query', {'case': 'done', 'query': QUERY, 'adopt': 'reefer-mass'})
        version = self.app.dispatch('publication-history', {})[0]['live_version']
        self.app.dispatch('review-observation', {'case': 'done', 'operator': 'clerk', 'note': 'done',
                                                 'verdict': 'needs_revision', 'expected_version': version,
                                                 'expected_incident_sequence': 0})
        self.publish('amend', [entry('reefer-mass', 'MT', maximum='2000')])
        again = self.app.dispatch('capture-declaration-query', {'case': 'done', 'query': QUERY})[0]
        self.assertFalse(again['candidates_invalidated'])
        self.assertEqual(again['candidate_ids'], ['reefer-mass', 'reefer-mass-2', 'gp40-mass'])
        self.assertEqual(again['adopted'], 'reefer-mass')

    def test_amended_pending_rule_not_in_candidates_is_not_refreshed_for_unknown_term(self):
        # A candidate's upper limit only affects queries whose saved candidates include it.
        packet = {'packet': 'other', 'source': 'Other circular',
                  'entries': [entry('gp40-mass', 'MT', maximum='2000', equipment=('gp40',))]}
        self.app.dispatch('stage-cargo-circular', packet)
        self.app.dispatch('capture-declaration-query', {'case': 'pending', 'query': QUERY})
        self.publish('amend', [entry('gp40-mass', 'MT', maximum='1000', equipment=('gp40',))])
        found = self.app.dispatch('replay-observation', {'case': 'pending'})[0]
        self.assertTrue(found['candidates_invalidated'])
        self.assertEqual(found['changed_candidates'], ['gp40-mass'])


if __name__ == '__main__':
    unittest.main()
