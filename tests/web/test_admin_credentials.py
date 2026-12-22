import os
import re
from html import unescape
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.parse import urldefrag

with TemporaryDirectory() as bootstrap, patch.dict(os.environ, {'MEDIA_BOT_DATA': bootstrap}):
    from media_bot.accounts import pool as accounts
    from media_bot.core import features
    from media_bot.web.admin import views


class CredentialViewTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {'MEDIA_BOT_MAINTENANCE_PROFILES': '/nonexistent-profiles.json'}))

    def test_sign_in_controls_match_the_download_method(self):
        from media_bot.web.admin.maintenance_console import account_checks

        row = dict(platform='instagram', id='fixture', enabled=True, status='unverified')
        key = (row['platform'], row['id'])
        retired = dict(state='deferred', requested_at=1, retry_at=2)
        for owner in (True, False):
            html = account_checks(row, '', {key: retired}, owner)
            self.assertNotIn('Check downloader sign-in', html)
            self.assertNotIn('next check allowed', html)
            candidate = dict(retired, candidate_profile='instagram-5')
            self.assertIn('Browser sign-in verification', account_checks(row, '', {key: candidate}, owner))
            for supported in (dict(row, browser_profile='instagram-5'), dict(row, platform='youtube')):
                self.assertIn('Check downloader sign-in', account_checks(supported, '', {}, owner))

    def test_instagram_account_displays_the_reported_upstream_limit(self):
        data = {}
        accounts.update_primary(data, 'instagram', {'fixture': 'value'})
        item, = accounts.public_summary(data)['instagram']['items']
        report = {'platform': 'instagram', 'id': item['id'], 'revision': item['revision']}
        for reason, label in [('http_429', 'Instagram returned HTTP 429'),
                              ('upstream_restriction', 'in its response body')]:
            accounts.report(data, dict(report, outcome=reason))
            saved, = accounts.public_summary(data)['instagram']['items']
            self.assertIn(label, views._account_record('instagram', '', saved, True))
        with self.assertRaises(ValueError):
            accounts.report(data, dict(report, platform='twitter', outcome='http_429'))

    def test_pool_editing_and_download_check_states(self):
        data = accounts.public_summary({})
        data['instagram']['items'] = [
            dict(id='fixture1', label='Photo <team>', enabled=True, revision=2, last_result='auth_required',
                 owned_profile='instagram', profile_generation='a' * 32, browser_state='ready'),
            dict(id='fixture2', label='Backup', enabled=False, revision=1, last_result='unknown',
                 owned_profile='instagram-2', profile_generation='b' * 32, browser_state='ready'),
        ]
        latest = {'state': 'queued', 'account_label': '', 'detail': '', 'requested': 0}
        flags = {f'download_{p}': p != 'twitter' for p in accounts.PLATFORMS}
        with (patch.object(views.c, 'rpc', return_value=data),
              patch.object(views.account_maintenance.login_health, 'check_requests', return_value={}),
              patch('media_bot.web.admin.maintenance_console.owner_extras', return_value='<p>Service maintenance fixture</p>'),
              patch('media_bot.web.admin.maintenance_console._can_connect', return_value=True),
              patch.object(views.c, 'platform_cooldown', return_value=(0, '')),
              patch.object(views.account_maintenance.login_health, 'observations', return_value={}),
              patch.object(views.c, 'get_setting', return_value=True),
              patch.object(features, 'snapshot', return_value=flags),
              patch.object(views.pool_checks, 'latest', side_effect=lambda p: latest if p == 'youtube' else None)):
            page = views.pools('', selected_platform='instagram')
            general = views.pools('', selected_platform='instagram', scope='general')
            youtube = views.pools('', selected_platform='youtube')
            youtube_general = views.pools('', selected_platform='youtube', scope='general')
            twitter_general = views.pools('', selected_platform='twitter', scope='general')
        self.assertIn('aria-current="page">Instagram</a>', page)
        articles = re.findall(r'<article\b[^>]*>.*?</article>', page, re.S)
        self.assertEqual(len(articles), 2)
        for card, item in zip(articles, data['instagram']['items'], strict=True):
            heading = re.search(r'aria-labelledby="([^"]+)"', card)[1]
            self.assertRegex(card, rf'<h3\b[^>]* id="{re.escape(heading)}"')
            self.assertIn(f'desktop/{item["owned_profile"]}/{item["profile_generation"]}/', card)
            forms = re.findall(r'<form\b.*?</form>', card, re.S)
            self.assertTrue(forms)
            for account_form in forms:
                self.assertEqual(re.findall(r'name="id" value="([^"]*)"', account_form), [item['id']])
            self.assertNotIn('Add account', card)
        self.assertIn('Photo &lt;team&gt;', articles[0])
        self.assertIn('Backup', articles[1])
        self.assertNotIn('Delete account permanently', articles[0])
        self.assertIn('Delete account permanently', articles[1])
        outside_cards = re.sub(r'<article\b[^>]*>.*?</article>', '', page, flags=re.S)
        self.assertNotRegex(outside_cards, r'name="id" value="fixture[12]"')
        self.assertIn('Add account with a browser', outside_cards)
        self.assertNotIn('Check downloader sign-in', page)
        self.assertIn('Credential dates', page)
        self.assertIn('Import fresh Instagram cookies for the next download.', page)
        self.assertIn('Last credential update</dt><dd>Unknown', page)
        self.assertIn('Sign in again and replace cookies', page)
        for shared in ('Choose an enabled account as primary', 'Report HTTP 429', 'Service maintenance fixture'):
            self.assertNotIn(shared, page)
            self.assertIn(shared, general)
        self.assertNotIn('<article', general)
        self.assertNotIn('Add account with cookies', general)
        self.assertIn('features#download_twitter', twitter_general)
        self.assertNotIn('pool-check/twitter"', twitter_general)
        self.assertIn('pool-check/youtube"', youtube_general)  # An old queued check may be replaced.
        self.assertIn('multipart/form-data', page)
        self.assertIn('name="youtube_cookie_file"', youtube)
        self.assertIn('name="instagram_cookie_file"', page)

    def test_browser_selection_and_verification_are_independent(self):
        item = dict(id='first', label='Private', enabled=True, revision=4, last_result='unknown', cookie_set=True,
                    owned_profile='instagram-5', profile_generation='c' * 32, browser_state='ready')
        key = ('instagram', item['id'])
        check = dict(state='queued', revision=4, candidate_profile='instagram-5', retry_at=0)

        def display(checks, cooldown=(0, '')):
            return views._account_record('instagram', '', item, False, checks=checks, gateway=True,
                                         platform_cooldown=cooldown)

        switch = 'Switch to browser · Instagram 5'
        self.assertIn(switch, display({key: check}, (4102444800, 'http_429')))
        self.assertNotIn('Use saved cookies', display({}))
        item.update(pending_profile=True, stored_cookie_set=True, cookie_set=False)
        verify = 'Verify browser · Instagram 5'
        for other in ({('instagram', 'other'): check}, {key: dict(check, revision=3)},
                      {key: dict(check, candidate_profile='')}, {key: dict(check, candidate_profile='instagram-6')}):
            html = display(other)
            self.assertIn(verify, html)
            self.assertIn('action="' + views.c.BASE + 'maintenance/verify-profile"', html)
            self.assertNotIn('Previous browser verification', html)
        with patch.object(views.time, 'time_ns', side_effect=[101, 102]):
            queued = display({key: check})
            running = display({key: dict(check, state='running')})
        def refresh_target(html):
            return urldefrag(unescape(re.search(r'<a href="([^"]+)">Refresh verification status</a>', html)[1]))
        first, second = refresh_target(queued), refresh_target(running)
        self.assertEqual((first.fragment, second.fragment), ('account-first', 'account-first'))
        self.assertNotEqual(first.url, views.c.BASE + 'accounts?platform=instagram')
        self.assertNotEqual(first.url, second.url)
        self.assertIn('Browser verification is queued', queued)
        self.assertIn('Close noVNC', queued)
        self.assertIn('Refresh verification status', queued)
        self.assertIn('<dd>Dedicated browser · Instagram 5</dd>', queued)
        self.assertIn('Downloads for this account are paused', queued)
        self.assertIn('Use saved cookies', queued)
        disabled = r'<button[^>]*disabled[^>]*aria-describedby="([^"]+)"[^>]*>(?:Verify browser|Retry verification) · Instagram 5'
        feedback = re.search(disabled, queued)[1]
        self.assertIn(f'id="{feedback}"', queued)
        self.assertNotIn('action="' + views.c.BASE + 'maintenance/verify-profile"', queued)
        failed = dict(check, state='login_required', retry_at=180)
        with patch.object(views.time, 'time', return_value=120):
            waiting = display({key: failed})
            self.assertIn('Sign in to the provider', waiting)
            self.assertIn('Try again after <time', waiting)
            self.assertRegex(waiting, disabled)
        with patch.object(views.time, 'time', return_value=200):
            self.assertIn('Retry verification · Instagram 5', display({key: failed}))
            deferred = {key: dict(check, state='deferred')}
            paused = display(deferred, (480, 'http_429'))
            self.assertIn('Browser verification is paused. Instagram returned HTTP 429', paused)
            self.assertIn('Try again after <time', paused)
            self.assertNotIn('Close any open noVNC', paused)
            self.assertRegex(paused, disabled)
            self.assertIn('Retry verification · Instagram 5', display(deferred, (180, 'http_429')))
            self.assertNotIn('HTTP 429', display(deferred))

    def test_failed_browser_check_exposes_only_finite_current_diagnostics(self):
        from media_bot.web.admin.maintenance_console import account_checks

        item = dict(id='fixture', label='Private', enabled=True, revision=4, last_result='unknown', pending_profile=True,
                    owned_profile='instagram-5', profile_generation='a' * 32, browser_state='ready')
        row = dict(platform='instagram', id='fixture', enabled=True, status='unverified', revision=4)
        key = ('instagram', 'fixture')
        diagnostic = dict(stage='account_verification', reason='upstream_forbidden', http_status=403,
                          url='sensitive-raw-value')
        check = dict(state='forbidden', revision=4, candidate_profile='instagram-5',
                     requested_at=1, finished_at=2, retry_at=0, profile_diagnostic=diagnostic)

        def card(candidate):
            return views._account_record('instagram', '', item, False, checks={key: candidate}, gateway=True)

        pages = [card(check), account_checks(row, '', {key: check}, True),
                 account_checks(row, '', {key: check}, False)]
        for html in pages:
            self.assertIn('Account verification · access refused · HTTP 403', html)
            self.assertNotIn('sensitive-raw-value', html)
        self.assertIn('<dd>Dedicated browser · Instagram 5</dd>', pages[0])
        self.assertIn('action="' + views.c.BASE + 'maintenance/verify-profile"', pages[0])
        self.assertNotIn('Use saved cookies', pages[0])
        older = dict(check, revision=3)
        self.assertRegex(card(older), r'Previous browser verification.*Account verification · access refused · HTTP 403')
        self.assertNotIn('HTTP 403', card(dict(older, candidate_profile='instagram-6')))
        self.assertNotIn('HTTP 403', account_checks(row, '', {key: older}, True))
        for field in ('stage', 'reason', 'http_status'):
            invalid = dict(check, profile_diagnostic=dict(diagnostic, **{field: 'sensitive-raw-value'}))
            html = card(invalid)
            self.assertNotIn('sensitive-raw-value', html)
            self.assertNotIn('HTTP 403', html)

    def test_identity_redirect_details_only_show_finite_destination_classes(self):
        diagnostic = dict(stage='account_verification', reason='identity_redirect', http_status=302)
        for kind, message in [('home', 'provider home page'), ('login', 'provider sign-in'),
                              ('verification', 'provider verification'), ('same_origin', 'on the same site'),
                              ('external', 'another site'), ('invalid', 'unrecognized redirect destination')]:
            text = views._verification_details({'profile_diagnostic': dict(diagnostic, redirect=kind)})
            self.assertIn(message, text)
            self.assertIn('HTTP 302', text)
        for reason in ('unexpected_client_result', 'identity_redirect'):
            text = views._verification_details({'profile_diagnostic': dict(diagnostic, reason=reason, redirect='private-url')})
            self.assertEqual(text, 'Account verification · redirect did not identify the account · HTTP 302')

    def test_key_actions_match_enabled_and_primary_state(self):
        keys = [{'id': 'one', 'label': 'Primary', 'primary': True, 'enabled': True},
                {'id': 'two', 'label': 'Spare', 'primary': False, 'enabled': False}]
        with patch.object(views.c, 'rpc', side_effect=[{'credentials_set': True}, {'keys': keys}]) as rpc:
            page = views.keys('')
        self.assertEqual([args[0][1] for args in rpc.call_args_list], ['/local-api/status', '/translation/status'])
        self.assertIn('aria-label="Disable key Primary"', page)
        self.assertNotIn('aria-label="Delete key Primary"', page)
        self.assertIn('aria-label="Delete key Spare"', page)
        self.assertIn('aria-label="Enable key Spare"', page)
        self.assertIn('Replace credentials', page)
