import copy
import fcntl
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

with tempfile.TemporaryDirectory() as bootstrap, patch.dict(os.environ, {'MEDIA_BOT_DATA': bootstrap}):
    from media_bot.accounts import pool as accounts
from media_bot.browser import ownership, profiles as browser_profiles, protocol as profile_protocol, service as profile_service


def host(slot, seed, *, fresh=False):
    return {'id':slot, 'platform':'instagram', 'label':slot, 'account_allocatable':fresh, 'account_generation':seed*32}


class AccountOwnership(unittest.TestCase):
    def setUp(self):
        self.inventory = {item['id']:item for item in [host('instagram', '1'), host('instagram-2', '2', fresh=True)]}
        self.data = accounts.normalize({})
        self.enterContext(patch.object(browser_profiles, 'configured', return_value=self.inventory))
        ownership.reconcile(self.data, self.inventory)

    def account(self, key):
        return next(a for a in accounts.pool(self.data, 'instagram')['items'] if a['id'] == key)

    def edit(self, action, **fields):
        return accounts.edit(self.data, dict(platform='instagram', action=action, **fields), lambda raw, domain: {'test':raw})

    def work(self, now=1):
        result, _ = ownership.lifecycle_request(self.data, {'op':'claim'}, now)
        return result['work']

    def finish(self, work, state='reset', now=2):
        result, _ = ownership.lifecycle_request(self.data, dict(op='finish', slot=work['slot'],
                                                state=state, generation=work['generation']), now)
        return result['ok']

    def test_first_allocation_delete_and_recycle_are_generation_fenced(self):
        first = self.edit('add-pending-profile', label='one')['id']
        row = self.account(first)
        self.assertEqual(row['owned_profile'], 'instagram-2')
        self.assertEqual(ownership.summary(self.data, row)['browser_state'], 'waiting')
        with self.assertRaises(ownership.CapacityError):
            self.edit('save', label='other', cookie='other')
        work = self.work()
        self.assertEqual(work['expected_generation'], '2'*32)
        self.assertNotEqual(work['expected_generation'], work['generation'])
        self.assertIsNone(self.work(now=3))
        self.assertTrue(self.finish(work))
        self.assertEqual(ownership.summary(self.data, row)['profile_generation'], work['generation'])
        self.assertTrue(self.edit('bind-profile', id=first, revision=1, browser_profile='instagram-2',
                                  browser_subject='a'*64, profile_generation=work['generation'])['ok'])
        self.edit('disable', id=first, revision=2)
        self.edit('delete', id=first, revision=3)
        with self.assertRaises(ownership.CapacityError):
            self.edit('add-pending-profile', label='next')
        pending = self.work(now=4)
        self.assertEqual(pending['expected_generation'], work['generation'])
        self.assertFalse(self.finish(work))  # delayed ack for an old reset
        self.assertTrue(self.finish(pending, 'busy', now=5))
        self.assertIsNone(self.work(now=6))
        again = self.work(now=100)
        self.assertEqual(again, pending)
        self.assertTrue(self.finish(again, now=101))
        free_snapshot = copy.deepcopy(self.data)
        second = self.edit('save', label='second', cookie='current')['id']
        allocated = self.account(second)
        self.assertEqual(allocated['owned_profile'], 'instagram-2')
        self.assertEqual(ownership.summary(self.data, allocated)['browser_state'], 'waiting')
        provision = self.work(now=102)
        self.assertEqual(provision['expected_generation'], pending['generation'])
        self.assertTrue(self.finish(provision))
        self.assertEqual(ownership.summary(self.data, allocated)['profile_generation'], provision['generation'])
        self.assertFalse(self.finish(pending))
        self.assertFalse(self.edit('bind-profile', id=first, revision=3, browser_profile='instagram-2',
                                   browser_subject='a'*64, profile_generation=work['generation'])['ok'])
        self.assertNotIn('instagram', self.data['profile_slots'])
        self.data = free_snapshot
        third = self.edit('add-pending-profile', label='restored')['id']
        rolled_back = self.work(now=200)
        self.assertEqual(rolled_back['expected_generation'], pending['generation'])
        self.assertNotEqual(rolled_back['generation'], provision['generation'])
        self.assertTrue(self.finish(rolled_back, state='stale'))
        self.assertEqual(ownership.summary(self.data,self.account(third))['browser_state'], 'unavailable')

    def test_restore_before_feature_cannot_reuse_a_later_occupants_profile(self):
        initial = copy.deepcopy(self.data)
        first = self.edit('add-pending-profile', label='owner one')['id']
        old_work = self.work()
        self.assertTrue(self.finish(old_work))
        self.data = initial
        second = self.edit('add-pending-profile', label='owner two')['id']
        self.assertNotEqual(first, second)
        new_work = self.work()
        self.assertNotEqual(old_work['generation'], new_work['generation'])
        # The host already rotated its immutable seed for the first owner.
        self.assertTrue(self.finish(new_work, 'stale'))
        self.assertEqual(self.data['profile_slots']['instagram-2']['state'], 'quarantined')
        self.assertEqual(ownership.summary(self.data, self.account(second))['owned_profile'], '')
        self.assertFalse(ownership.reconcile(self.data, self.inventory))
        self.assertIsNone(self.work(now=1000))

    def test_deleting_an_account_during_initial_reset_never_resurrects_it(self):
        key = self.edit('add-pending-profile', label='new')['id']
        work = self.work()
        self.edit('delete', id=key, revision=1)
        self.assertTrue(self.finish(work))
        self.assertEqual(self.data['profile_slots'][work['slot']], {'state':'free', 'generation':work['generation']})
        summary = accounts.public_summary(self.data)['instagram']
        self.assertTrue(summary['managed_browsers'])
        self.assertFalse(summary['items'])

    def test_adopts_previously_bound_account_without_touching_working_login(self):
        row = dict(id='existing', label='legacy', enabled=True, cookies={}, revision=8, updated=5,
                   last_used=3, last_result='success', last_result_at=2, browser_subject='c'*64, browser_profile='instagram')
        self.data['account_pools']['instagram']['items'].append(row)
        self.assertTrue(ownership.reconcile(self.data, self.inventory))
        self.assertFalse(ownership.reconcile(self.data, self.inventory))
        self.assertEqual((row['revision'], row['browser_subject'], row['owned_profile']), (8, 'c'*64, 'instagram'))
        self.assertEqual(ownership.summary(self.data,row)['profile_generation'], '1'*32)
        self.assertIsNone(self.work())
        cookie_row = self.edit('save', label='existing cookie', cookie='kept')['id']
        self.assertEqual(accounts.select(self.data, {'platform':'instagram','id':cookie_row})['cookies'], {'test':'kept'})

    def test_native_lease_holds_through_operation_and_stale_generation_fails(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(profile_service, 'LIFECYCLE', directory))
        (directory / 'lease').touch()
        current = 'a'*32
        (directory / 'status.json').write_text(json.dumps({'generation':current, 'pending':None}))
        with profile_service.ownership_lease(current) as denial:
            self.assertEqual(denial, '')
            with (directory/'lease').open('rb') as rival, self.assertRaises(BlockingIOError):
                fcntl.flock(rival, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for stale in ('', 'b'*32):
            with profile_service.ownership_lease(stale) as denial:
                self.assertEqual(denial, 'stale_profile')
        (directory / 'status.json').write_text(json.dumps({'generation':current, 'pending':'c'*32}))
        with profile_service.ownership_lease(current) as denial:
            self.assertEqual(denial, 'stale_profile')
        self.assertEqual(profile_protocol.request('instagram', {'op':'check', 'generation':current})['generation'], current)
