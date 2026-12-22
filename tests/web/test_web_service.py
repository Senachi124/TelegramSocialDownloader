import http.client
import http.server
import json
import os
import re
import socketserver
import threading
import time
import unittest
from pathlib import Path
from html import unescape
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import urlencode


class WebServiceTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        data = self.root/'data'
        data.mkdir()
        salt = b'test-salt-012345'
        from media_bot.web import auth as admin_auth
        verifier = 'scrypt$'+salt.hex()+'$'+admin_auth.hash_password('correct test password',salt)
        self.enterContext(patch.dict(os.environ, {
            'MEDIA_BOT_ADMIN_PASSWORD_HASH':verifier, 'MEDIA_BOT_DATA':str(data),
            'MEDIA_BOT_ORIGIN':'https://service.example', 'MEDIA_BOT_BASE':'/bot/',
            'MEDIA_BOT_SECRET_DIR':str(self.root/'private'), 'MEDIA_BOT_OWNER_ID':'90001',
            'MEDIA_BOT_MAINTENANCE_PROFILES':str(self.root/'no-profiles.json'),
            'TMPDIR':str(data/'tmp')
        }, clear=True))
        from media_bot import core
        from media_bot.accounts import broker
        from media_bot.web import server as web
        self.c = core
        self.broker = broker
        self.web = web
        socket = str(self.root/'credentials.sock')
        for name,value in [('DATA',data),('BASE','/bot/'),('ORIGIN','https://service.example'),('SECRET_SOCKET',socket)]:
            self.enterContext(patch.object(core,name,value))
        core.initialize()
        broker.bootstrap()
        self.serve(socketserver.UnixStreamServer(socket,broker.Handler))
        httpd = http.server.ThreadingHTTPServer(('127.0.0.1',0),web.Handler)
        self.port = httpd.server_port
        self.serve(httpd)

    def serve(self, server):
        def close():
            server.shutdown()
            server.server_close()
            thread.join(2)
        thread = threading.Thread(target=server.serve_forever,kwargs={'poll_interval':0.01},daemon=True)
        self.addCleanup(close)
        thread.start()

    def request(self,route,*,form=None,cookie='',origin='https://service.example',extra_headers=None):
        conn = http.client.HTTPConnection('127.0.0.1',self.port,timeout=3)
        headers = {'Cookie':cookie,'Origin':origin,'Content-Type':'application/x-www-form-urlencoded'}
        headers.update(extra_headers or {})
        conn.request('POST' if form is not None else 'GET','/bot/'+route,urlencode(form) if form is not None else None,headers)
        response = conn.getresponse()
        data = (response.status,response.read().decode(),response.headers)
        conn.close()
        return data

    def login(self):
        code,body,headers = self.request('login')
        self.assertEqual(code,200)
        csrf = re.search('name="csrf" value="([^"]+)"',body)[1]
        cookie = headers.get('Set-Cookie').split(';',1)[0]
        form = {'username':'sena','password':'correct test password','csrf':csrf}
        self.assertEqual(self.request('login',form=form)[0],403)
        status,_,headers = self.request('login',form=form,cookie=cookie)
        self.assertEqual(status,303)
        session = headers.get_all('Set-Cookie')[0]
        for field in ('Secure','HttpOnly','SameSite=Strict','Max-Age=259200','Path=/bot/'):
            self.assertIn(field,session)
        cookie = session.split(';',1)[0]
        status,body,_ = self.request('',cookie=cookie)
        self.assertEqual(status,200)
        return cookie,re.search('name="csrf" value="([^"]+)"',body)[1]

    def test_device_pairing_is_scoped_expires_and_rechecks_desktop_access(self):
        from media_bot.web.admin import maintenance_access as access
        def enter(cookie=''):
            status, body, headers = self.request('maintenance/', cookie=cookie)
            self.assertEqual(status, 200)
            csrf = re.search('name="csrf" value="([^"]+)"', body)[1]
            return csrf, headers.get('Set-Cookie').split(';', 1)[0], body

        csrf, form_cookie, _ = enter()
        route = 'maintenance/desktop-auth/instagram'
        self.assertEqual(self.request(route)[0], 403)
        self.assertEqual(self.request('maintenance/pair', cookie=form_cookie, form={'csrf': csrf},
                                      origin='https://other.example')[0], 403)
        status, _, headers = self.request('maintenance/pair', cookie=form_cookie, form={'csrf': csrf})
        self.assertEqual(status, 303)
        issued = headers.get_all('Set-Cookie')[0]
        for attr in ('Path=/bot/maintenance/', 'Secure', 'HttpOnly', 'SameSite=Strict'):
            self.assertIn(attr, issued)
        device = issued.split(';', 1)[0]
        csrf, preauth, page = enter(device)
        code = re.search(r'[0-9A-F]{6}-[0-9A-F]{6}', page)[0]
        user_cookies = device + '; ' + preauth
        self.assertEqual(self.request('maintenance/sign-in', cookie=user_cookies, form={'csrf': csrf})[0], 403)
        self.assertEqual(self.request('maintenance/approve', cookie=user_cookies, form={'csrf': csrf, 'code': code})[0], 401)
        owner, owner_csrf = self.login()
        self.assertEqual(self.request('maintenance/approve', cookie=owner, form={'csrf': owner_csrf, 'code': code})[0], 303)
        self.assertFalse(access.approve(code))
        status, _, headers = self.request('maintenance/sign-in', cookie=user_cookies, form={'csrf': csrf})
        self.assertEqual(status, 303)
        session_cookie = headers.get_all('Set-Cookie')[0].split(';', 1)[0]
        operator = device + '; ' + session_cookie
        self.assertEqual(self.request(route, cookie=operator)[0], 204)
        self.assertEqual(self.request(route, cookie=session_cookie)[0], 403)
        self.assertEqual(self.request('maintenance/desktop-auth/twitter', cookie=operator)[0], 404)
        status, page, _ = self.request('maintenance/', cookie=operator)
        self.assertEqual(status, 200)
        self.assertIn('Login incident history', page)
        self.assertNotIn('Approve device', page)
        op_csrf = re.search('name="csrf" value="([^"]+)"', page)[1]
        check_form = {'platform': 'youtube', 'id': 'test-account', 'csrf': op_csrf}
        with patch('media_bot.accounts.login_health.request_check') as schedule:
            self.assertEqual(self.request('maintenance/check', form=check_form)[0], 401)
            self.assertEqual(self.request('maintenance/check', cookie=operator, form=dict(check_form, csrf=''))[0], 403)
            self.assertEqual(self.request('maintenance/check', cookie=operator, form=dict(check_form, platform='twitter'))[0], 400)
            schedule.assert_not_called()
            self.assertEqual(self.request('maintenance/check', cookie=operator, form=check_form)[0], 303)
            schedule.assert_called_once_with('youtube', 'test-account')
        self.assertEqual(self.request('accounts', cookie=operator)[0], 303)
        self.assertEqual(self.request('account', cookie=operator, form={'csrf': op_csrf})[0], 401)
        self.assertEqual(self.request('maintenance/revoke', cookie=operator, form={'csrf': op_csrf})[0], 403)
        device_id = access.authorized_devices()[0]['id']
        with patch('media_bot.web.admin.maintenance_access.time.time', return_value=time.time() + 3 * 86400 + 5):
            self.assertEqual(self.request(route, cookie=operator)[0], 403)
        self.assertEqual(self.request('maintenance/revoke', cookie=owner, form={'csrf': owner_csrf, 'device': device_id})[0], 303)
        self.assertEqual(self.request(route, cookie=operator)[0], 403)
        self.assertIsNone(access.sign_in(device.split('=', 1)[1]))

    def test_owner_only_maintenance_rejects_paired_devices_and_preserves_owner_actions(self):
        from media_bot.accounts import login_health
        from media_bot.web.admin import maintenance_access as access, maintenance_console
        token = access.request_device('fixture')
        self.assertTrue(access.approve(access.pair_code(token)))
        session = access.sign_in(token)
        cookies = {access.DEVICE_COOKIE: token, access.SESSION_COOKIE: session}
        csrf = access.session(cookies)['csrf']
        paired = '; '.join(f'{name}={value}' for name, value in cookies.items())
        self.assertEqual(self.request('maintenance/desktop-auth/youtube', cookie=paired)[0], 204)
        self.enterContext(patch.dict(os.environ, {'MEDIA_BOT_MAINTENANCE_PAIRED_ACCESS': '0'}))

        for cookie in ('', paired):
            status, _, headers = self.request('maintenance/', cookie=cookie)
            self.assertEqual((status, headers['Location']), (303, '/bot/login?maintenance=1'))
            self.assertIsNone(headers.get('Set-Cookie'))
            self.assertEqual(self.request('maintenance/desktop-auth/youtube', cookie=cookie)[0], 403)
        for action in ('check', 'retry'):
            self.assertEqual(self.request('maintenance/' + action, cookie=paired, form={'csrf': csrf})[0], 401)
        _, page, headers = self.request('login?maintenance=1')
        self.assertIn('name="maintenance" value="1"', page)
        login_csrf = re.search('name="csrf" value="([^"]+)"', page)[1]
        status, _, auth = self.request('login', cookie=headers['Set-Cookie'].split(';', 1)[0], form={
            'csrf': login_csrf, 'maintenance': '1', 'username': 'sena', 'password': 'correct test password'})
        self.assertEqual((status, auth['Location']), (303, '/bot/accounts'))
        owner = auth['Set-Cookie'].split(';', 1)[0]
        self.assertEqual(self.request('maintenance/', cookie=owner)[2]['Location'], '/bot/accounts')
        status, page, _ = self.request('accounts?platform=youtube', cookie=owner)
        self.assertEqual(status, 200)
        self.assertNotIn('NotSena', page)
        self.assertNotIn('paired computer', page)
        self.assertNotIn('desktop/youtube/', page)
        self.assertIn('Add account with a browser', page)
        self.assertIn('Add account with cookies', page)
        owner_csrf = re.search('name="csrf" value="([^"]+)"', page)[1]
        for action in ('pair', 'sign-in', 'approve', 'revoke', 'logout'):
            status, _, headers = self.request('maintenance/' + action, cookie=owner, form={'csrf': owner_csrf})
            self.assertEqual(status, 404, action)
            self.assertIsNone(headers.get('Set-Cookie'))
        for platform in ('instagram', 'youtube'):
            self.assertEqual(self.request('maintenance/desktop-auth/' + platform, cookie=owner)[0], 204)
        with patch.object(login_health, 'request_check') as check:
            self.assertEqual(self.request('maintenance/check', cookie=owner, form={
                'csrf': owner_csrf, 'platform': 'instagram', 'id': 'fixture'})[0], 303)
            check.assert_called_once_with('instagram', 'fixture')
        self.assertEqual(self.request('accounts', cookie=owner)[0], 200)

    def test_accounts_open_and_verify_only_the_owned_browser_and_retire_it_after_confirmation(self):
        from media_bot.browser import ownership as profile_ownership
        from media_bot.web.admin import maintenance_access as access, maintenance_console

        registry = self.root / 'profiles.json'
        seed = '1' * 32
        registry.write_text(json.dumps({'profiles': [
            {'id': 'youtube', 'platform': 'youtube', 'label': 'Studio', 'account_allocatable': True,
             'account_generation': seed}]}))
        self.enterContext(patch.dict(os.environ, {'MEDIA_BOT_MAINTENANCE_PROFILES': str(registry)}))
        self.enterContext(patch.object(maintenance_console, '_can_connect', return_value=True))
        token = access.request_device('test')
        access.approve(access.pair_code(token))
        creds = {access.DEVICE_COOKIE: token, access.SESSION_COOKIE: access.sign_in(token)}
        paired = '; '.join(f'{k}={v}' for k, v in creds.items())
        owner, csrf = self.login()
        form = {'platform': 'youtube', 'label': 'Studio <one>', 'csrf': csrf}
        enroll = 'maintenance/add-profile-account'
        auth = 'maintenance/desktop-auth/youtube'
        url = '/bot/maintenance/desktop/youtube/'
        def access_status(cookie, generation):
            return self.request(auth, cookie=cookie, extra_headers={'X-Maintenance-Generation': generation})[0]
        def pool():
            return self.c.rpc(self.c.SECRET_SOCKET, '/accounts')['youtube']
        def displayed():
            status, html, _ = self.request('accounts?platform=youtube', cookie=owner)
            self.assertEqual(status, 200)
            return html
        self.assertEqual(access_status(owner, seed), 403)
        self.assertEqual(self.request(enroll, cookie=owner, form=dict(form, csrf=''))[0], 403)
        self.assertEqual(self.request(enroll, cookie=paired, form=dict(form, csrf=access.session(creds)['csrf']))[0], 403)
        self.assertEqual(self.request(enroll, cookie=owner, form=form)[2]['Location'], '/bot/accounts?platform=youtube#youtube')
        row, = pool()['items']
        self.assertEqual(row['browser_state'], 'waiting')
        self.assertNotIn(url, displayed())
        with patch.object(profile_ownership, '_reset', return_value='reset'):
            profile_ownership.reset_next()
        row, = pool()['items']
        current_epoch = row['profile_generation']
        self.assertNotEqual(current_epoch, seed)
        self.assertEqual(row['owned_profile'], 'youtube')
        self.assertFalse(row['enabled'] or row['cookie_set'] or row['browser_profile'])
        fields = {'csrf': csrf, 'platform': 'youtube', 'id': row['id'], 'revision': row['revision'],
                  'generation': current_epoch}
        html = displayed()
        self.assertIn('Studio &lt;one&gt;', html)
        self.assertIn('YouTube 1', html)
        self.assertIn(url + current_epoch + '/', html)
        self.assertIn('Verify browser · YouTube 1', html)
        self.assertNotIn('Use saved cookies', html)
        self.assertNotIn('name="slot"', html)
        self.assertNotIn(url, self.request('maintenance/', cookie=paired)[1])
        self.assertEqual(access_status(paired, current_epoch), 403)
        self.assertEqual(access_status(owner, ''), 403)
        self.assertEqual(access_status(owner, '2' * 32), 403)
        self.assertEqual(access_status(owner, seed), 403)
        self.assertEqual(access_status(owner, current_epoch), 204)
        with patch('media_bot.browser.jobs.request_update', return_value=True) as check:
            route = 'maintenance/verify-profile'
            self.assertEqual(self.request(route, cookie=owner, form=dict(fields, slot='youtube-2'))[0], 400)
            self.assertEqual(self.request(route, cookie=owner, form=dict(fields, revision=0))[0], 409)
            status, _, headers = self.request(route, cookie=owner, form=fields)
            self.assertEqual((status, headers['Location']), (303, '/bot/accounts?platform=youtube#account-' + row['id']))
            check.assert_called_once_with('youtube', row['id'], 'youtube', row['revision'])
        bind = dict(fields, action='bind-profile', browser_profile='youtube', browser_subject='d' * 64, profile_generation=current_epoch)
        self.assertEqual(self.request('account', cookie=owner, form=bind)[0], 400)
        with patch.object(self.broker.Handler, 'profile_worker', return_value=False):
            with self.assertRaises(ValueError):
                self.c.rpc(self.c.SECRET_SOCKET, '/accounts', bind)
        self.assertTrue(self.c.rpc(self.c.SECRET_SOCKET, '/accounts', bind)['ok'])
        with patch.object(self.broker.Handler, 'profile_worker', return_value=False):
            with self.assertRaises(ValueError):
                self.c.rpc(self.c.SECRET_SOCKET, '/select', {'platform': 'youtube'})
        html = displayed()
        self.assertIn('<dt>Download sign-in method</dt><dd>Dedicated browser · YouTube 1</dd>', html)
        self.assertIn('Switch to imported cookies', html)
        self.assertNotIn('Switch to browser · YouTube 1', html)
        self.assertNotIn('d' * 64, html)
        self.assertNotIn('Delete account permanently', html)
        row, = pool()['items']
        fields['revision'] = row['revision']
        self.assertEqual(self.request('account', cookie=owner, form=dict(fields, action='import-cookies', label=row['label']))[0], 400)
        cookie_line = '.youtube.com\tTRUE\t/\tTRUE\t4102444800\tSAPISID\tfixture-only'
        import_form = dict(fields, label=row['label'], cookie=cookie_line, action='import-cookies')
        self.assertEqual(self.request('account', cookie=owner, form=import_form)[0], 303)
        html = displayed()
        self.assertIn('<dt>Download sign-in method</dt><dd>Imported cookies</dd>', html)
        self.assertIn(url + current_epoch + '/', html)
        self.assertNotIn('fixture-only', html)
        fields['revision'] = pool()['items'][0]['revision']
        switch, verify = 'maintenance/use-profile', 'maintenance/verify-profile'
        location = '/bot/accounts?platform=youtube#account-' + row['id']
        with patch('media_bot.browser.jobs.request_update', return_value=True) as probe:
            self.assertEqual(self.request(verify, cookie=owner, form=fields)[0], 409)
            for route in (switch, verify):
                self.assertEqual(self.request(route, cookie=paired, form=dict(fields, csrf=access.session(creds)['csrf']))[0], 403)
                self.assertEqual(self.request(route, cookie=owner, form=dict(fields, csrf=''))[0], 403)
            self.assertEqual(self.request(switch, cookie=owner, form=dict(fields, generation=seed))[0], 409)
            self.assertEqual(self.request(switch, cookie=owner, form=dict(fields, slot='youtube-2'))[0], 400)
            status, _, headers = self.request(switch, cookie=owner, form=fields)
            self.assertEqual((status, headers['Location']), (303, location))
            probe.assert_not_called()
            selected, = pool()['items']
            self.assertGreater(selected['revision'], fields['revision'])
            self.assertTrue(selected['pending_profile'] and selected['stored_cookie_set'])
            self.assertFalse(selected['cookie_set'] or selected['browser_profile'])
            self.assertEqual(self.request(switch, cookie=owner, form=fields)[0], 409)
            html = displayed()
            self.assertIn('Dedicated browser · YouTube 1', html)
            self.assertIn('Downloads for this account are paused', html)
            self.assertIn('Use saved cookies', html)
            self.assertNotIn('Check downloader sign-in', html)
            self.assertNotIn('fixture-only', html)
            fields['revision'] = selected['revision']
            self.assertEqual(self.request(verify, cookie=owner, form=fields)[0], 303)
            probe.assert_called_once_with('youtube', row['id'], 'youtube', fields['revision'])
        restore = dict(fields, action='restore-cookies')
        self.assertEqual(self.request('account', cookie=paired, form=restore)[0], 401)
        self.assertEqual(self.request('account', cookie=owner, form=dict(restore, csrf=''))[0], 403)
        self.assertEqual(self.request('account', cookie=owner, form=dict(restore, revision=0))[0], 409)
        status, _, headers = self.request('account', cookie=owner, form=restore)
        self.assertEqual((status, headers['Location']), (303, location))
        self.assertEqual(self.request('account', cookie=owner, form=restore)[0], 409)
        self.assertIn('<dt>Download sign-in method</dt><dd>Imported cookies</dd>', displayed())
        self.assertNotIn('Use saved cookies', displayed())
        fields['revision'] = pool()['items'][0]['revision']
        self.assertEqual(self.request('account', cookie=owner, form=dict(fields, action='disable'))[0], 303)
        fields['revision'] = pool()['items'][0]['revision']
        self.assertIn('Delete account permanently', displayed())
        self.assertIn('Reassignment is possible only after cleanup succeeds', displayed())
        for confirmation in ({}, {'confirm_label': 'wrong'}, {'confirm_label': row['label'], 'revision': 0}):
            self.assertEqual(self.request('account', cookie=owner, form={**fields, 'action': 'delete', **confirmation})[0], 400)
        status, _, headers = self.request('account', cookie=owner, form=dict(fields, action='delete', confirm_label=row['label']))
        self.assertEqual((status, headers['Location']), (303, '/bot/accounts?platform=youtube#youtube'))
        self.assertEqual(access_status(owner, seed), 403)
        with patch.dict(os.environ, {'MEDIA_BOT_MAINTENANCE_PROFILES': str(self.root / 'missing-registry')}):
            self.assertEqual(access_status(owner, ''), 403)
            self.assertEqual(access_status(paired, ''), 403)
            self.assertNotIn('desktop/youtube/', self.request('maintenance/', cookie=paired)[1])
        work = self.c.rpc(self.c.SECRET_SOCKET, '/profile-lifecycle', {'op': 'claim'})['work']
        self.assertEqual(work['expected_generation'], current_epoch)
        self.c.rpc(self.c.SECRET_SOCKET, '/profile-lifecycle', {'op': 'finish', 'state': 'reset',
                   'slot': 'youtube', 'generation': work['generation']})
        self.assertEqual(self.request(enroll, cookie=owner, form=dict(form, label='Next account'))[0], 303)
        self.assertEqual(pool()['items'][0]['browser_state'], 'waiting')
        self.assertNotIn(url, displayed())
        self.assertEqual(access_status(owner, work['generation']), 403)
        with patch.object(profile_ownership, '_reset', return_value='reset'):
            profile_ownership.reset_next()
        next_row, = pool()['items']
        new_epoch = next_row['profile_generation']
        self.assertNotIn(new_epoch, (seed, current_epoch, work['generation']))
        self.assertEqual(access_status(owner, current_epoch), 403)
        self.assertEqual(access_status(owner, new_epoch), 204)
        new_html = displayed()
        self.assertNotIn(url + seed, new_html)
        self.assertIn(url + new_epoch, new_html)
        depth = 0
        for tag in re.findall(r'<form\b|</form>', new_html):
            depth += 1 if tag == '<form' else -1
            self.assertIn(depth, (0, 1))
        self.assertEqual(depth, 0)

    def test_manual_instagram_limit_is_owner_only_and_shows_the_preserved_deadline(self):
        from media_bot.platforms.instagram import limits
        owner, csrf = self.login()
        route = 'instagram-pause'
        self.assertEqual(self.request(route, form={'csrf': csrf})[0], 401)
        self.assertEqual(self.request(route, cookie=owner, form={'csrf': ''})[0], 403)
        self.assertEqual(self.c.platform_cooldown('instagram')[0], 0)
        longer = time.time() + 3600
        limits.extend_cooldown(longer, 'http_429')
        general = 'accounts?platform=instagram&scope=general'
        self.assertEqual(self.request(route, cookie=owner, form={'csrf': csrf})[2]['Location'], '/bot/' + general + '#instagram')
        self.assertEqual(self.c.platform_cooldown('instagram'), (longer, 'http_429'))
        html = self.request('accounts', cookie=owner)[1]
        self.assertIn('Instagram requests are paused until at least', html)
        self.assertIn('HKT', html)
        self.assertNotIn('Report HTTP 429', html)
        self.assertIn('Report HTTP 429', self.request(general, cookie=owner)[1])
        self.assertNotIn('Report HTTP 429', self.request('accounts?platform=youtube&scope=general', cookie=owner)[1])

    def test_owner_can_refresh_and_cancel_the_displayed_instagram_cooldown(self):
        from media_bot.platforms.instagram import limits

        owner, csrf = self.login()
        general = 'accounts?platform=instagram&scope=general'
        route = 'instagram-cancel-cooldown'
        fields = {'platform': 'instagram', 'label': 'Local fixture', 'action': 'save',
                  'cookie': 'sessionid=fixture; csrftoken=fixture', 'csrf': csrf}
        self.assertEqual(self.request('account', cookie=owner, form=fields)[0], 303)
        account, = self.c.rpc(self.c.SECRET_SOCKET, '/accounts')['instagram']['items']
        self.enterContext(patch.object(http.client.HTTPSConnection, 'connect', side_effect=AssertionError))
        html = self.request(general, cookie=owner)[1]
        self.assertIn('No active Instagram cooldown.', html)
        self.assertNotIn('Cancel cooldown', html)
        self.assertIn('Local fixture</a> · Imported cookies', html)
        self.assertIn('#account-' + account['id'], html)
        self.assertNotIn('Sign in again and replace cookies', html)
        refresh = unescape(re.search(r'href="([^"]+)">Refresh now</a>', html)[1])
        self.assertRegex(refresh, r'^/bot/accounts\?platform=instagram&scope=general&refresh=\d+#instagram$')
        self.c.rpc(self.c.SECRET_SOCKET, '/report', {'platform': 'instagram', 'id': account['id'],
                  'revision': account['revision'], 'outcome': 'auth_required'})
        until, _ = limits.pause_after_browser_limit()
        status, active, _ = self.request(refresh.removeprefix('/bot/').split('#')[0], cookie=owner)
        self.assertEqual(status, 200)
        self.assertIn('Instagram returned HTTP 429', active)
        self.assertIn('Cancel cooldown', active)
        self.assertIn('Sign in again and replace cookies', active)
        with self.c.db() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM account_check_requests').fetchone()[0], 0)
        form = {'csrf': csrf, 'until': re.search(r'name="until" value="([^"]+)"', active)[1]}
        self.assertEqual(float(form['until']), until)
        self.assertEqual(self.request(route, form=form)[0], 401)
        self.assertEqual(self.request(route, cookie=owner, form=dict(form, csrf=''))[0], 403)
        self.assertEqual(self.request(route, cookie=owner)[0], 404)
        self.assertEqual(self.request(route, cookie=owner, form=dict(form, until='nan'))[0], 400)
        self.assertEqual(self.c.platform_cooldown('instagram'), (until, 'http_429'))
        later = until + 120
        limits.extend_cooldown(later, 'upstream_restriction')
        self.assertEqual(self.request(route, cookie=owner, form=form)[0], 409)
        self.assertEqual(self.c.platform_cooldown('instagram'), (later, 'upstream_restriction'))
        status, _, headers = self.request(route, cookie=owner, form=dict(form, until=str(later)))
        self.assertEqual((status, headers['Location']), (303, '/bot/' + general + '#instagram'))
        flash = headers['Set-Cookie'].split(';', 1)[0]
        html = self.request(general, cookie=owner + '; ' + flash)[1]
        self.assertIn('Instagram cooldown cancelled.', html)
        self.assertIn('No active Instagram cooldown.', html)
        self.assertNotIn('Cancel cooldown', html)
        for page in ('accounts', 'accounts?platform=youtube&scope=general'):
            html = self.request(page, cookie=owner)[1]
            self.assertNotIn('Refresh now', html)
            self.assertNotIn('Cancel cooldown', html)

    def test_maintenance_retry_only_resumes_bound_verified_login_failures(self):
        from media_bot.web.admin import account_maintenance
        self.enterContext(patch.dict(os.environ, {'MEDIA_BOT_MAINTENANCE_PAIRED_ACCESS': '0'}))
        owner, csrf = self.login()
        now = time.time()
        auth_error = 'Instagram 此工作帳號的 Cookie 需在帳號池更新'
        with self.c.db() as db:
            for key, account, message in [('eligible','abc',auth_error), ('other','def',auth_error),
                                          ('unbound','',auth_error), ('disk','abc','Storage full')]:
                db.execute("""INSERT INTO jobs(id,chat,platform,mode,state,message,account_id,created)
                           VALUES (?,1,'instagram','post','paused',?,?,?)""", (key, message, account, now))
        form = {'csrf': csrf, 'platform': 'instagram', 'id': 'abc'}
        row = {'platform': 'instagram', 'id': 'abc', 'enabled': True, 'status': 'login_required'}
        with patch.object(account_maintenance, 'list_accounts', return_value=[row]):
            self.assertEqual(self.request('maintenance/retry', cookie=owner, form=form)[0], 409)
            row['status'] = 'verified'
            self.assertEqual(self.request('maintenance/retry', cookie=owner, form=form)[0], 303)
        with self.c.db() as db:
            self.assertEqual([r[0] for r in db.execute("SELECT id FROM jobs WHERE state='queued'")], ['eligible'])

    def test_provider_refresh_token_save_requires_admin_and_csrf(self):
        from media_bot.telegram import push
        entry = {'control': '/run/test-provider.sock', 'uid': 2000}
        self.enterContext(patch.object(push, 'providers', return_value={'takaneko': entry}))
        provider = self.enterContext(patch.object(push, 'control', return_value={
            'ok': True, 'users': [], 'capabilities': ['set_session']
        }))
        raw_token = "sample-secret+/.%&=~_Ac:10=="
        form = {'provider': 'takaneko', 'action': 'set_session', 'refresh_token': raw_token}
        self.assertEqual(self.request('subscriptions', form=form)[0], 401)
        cookie, csrf = self.login()
        self.assertEqual(self.request('subscriptions', form=form, cookie=cookie)[0], 403)
        self.assertEqual(self.request('subscriptions', form=dict(form, csrf=csrf),
                                      cookie=cookie, origin='https://other.example')[0], 403)
        provider.assert_not_called()
        status, _, headers = self.request('subscriptions', form=dict(form, csrf=csrf), cookie=cookie + '; mb_fc_test=previous')
        self.assertEqual(status, 303)
        self.assertTrue(any(value.startswith('mb_fc_test=;') and 'Max-Age=0' in value
                            for value in headers.get_all('Set-Cookie')))
        provider.assert_called_once_with(entry, 'set_session', session={'refreshToken': raw_token})
        status, body, _ = self.request('subscriptions', cookie=cookie)
        self.assertEqual(status, 200)
        self.assertIn('<h1>Takaneko subscriptions</h1>', body)
        self.assertIn('aria-current="page">Takaneko subscriptions</a>', body)
        self.assertIn('aria-describedby="fanclub-login-help"', body)
        self.assertIn('Save refresh token', body)
        self.assertNotIn('sample-secret', body)

    def test_subscriptions_render_only_management_and_ignore_legacy_review(self):
        from media_bot.telegram import push

        cookie, csrf = self.login()
        self.c.setting('push_health.takaneko', 'uncertain')
        self.enterContext(patch.object(push, 'providers', return_value={'takaneko': {}}))
        listing = {'users': [90001], 'capabilities': ['review_deliveries', 'set_session']}
        provider = self.enterContext(patch.object(push, 'control', return_value=listing))
        status, page, _ = self.request('subscriptions?review_after=14', cookie=cookie + '; mb_update=delivery-review')
        self.assertEqual(status, 200)
        self.assertIn('Save refresh token', page)
        self.assertIn('Unsubscribe', page)
        self.assertIn('href="/bot/errors">Error log</a>', page)
        for text in ('Delivery review', 'delivery-review', 'Delivery decision', 'manual confirmation', 'Save decision'):
            self.assertNotIn(text, page)
        provider.assert_called_once_with({}, 'list')
        provider.reset_mock()
        legacy = dict(csrf=csrf, provider='takaneko', delivery_id='14', position='1',
                      decision='retry', confirmed='1', attempt='a' * 32)
        self.assertEqual(self.request('delivery-review', cookie=cookie, form=legacy)[0], 404)
        self.assertEqual(self.request('delivery-review', cookie=cookie)[0], 404)
        provider.assert_not_called()

    def test_refresh_token_form_is_script_free_and_rejects_stale_or_invalid_values(self):
        from media_bot.telegram import push

        cookie, csrf = self.login()
        self.enterContext(patch.object(push, 'providers', return_value={'takaneko': {}}))
        provider = self.enterContext(patch.object(push, 'control', return_value={
            'users': [], 'capabilities': ['set_session']}))
        status, page, headers = self.request('subscriptions', cookie=cookie)
        self.assertEqual(status, 200)
        self.assertIn('Refresh token<input type="password" name="refresh_token" value=""', page)
        self.assertIn('Application → Local Storage', page)
        for text in ('<script', 'Copy script', 'JSON', 'cookie array', 'name="session"', '>Test connection<'):
            self.assertNotIn(text, page)
        self.assertIn("default-src 'none'", headers['Content-Security-Policy'])
        self.assertNotIn('script-src', headers['Content-Security-Policy'])
        provider.assert_called_once_with({}, 'list')
        provider.reset_mock()
        base = {'provider': 'takaneko', 'action': 'set_session', 'csrf': csrf}
        for fields in ({}, {'session': '{"refreshToken":"sample-secret"}'},
                       {'refresh_token': 'sample-secret', 'session': 'old-value'},
                       *({'refresh_token': bad} for bad in ('', '  ', 'token\n', 'token\t', 'token\x7f',
                          'a' * 16385, '{"refreshToken":"sample-secret"}', '["sample-secret"]', '"sample-secret"',
                          'refreshToken=sample-secret', 'refreshToken:sample-secret', 'Cookie:sample-secret'))):
            status, page, _ = self.request('subscriptions', cookie=cookie, form={**base, **fields})
            self.assertEqual(status, 400)
            self.assertIn('Paste the refreshToken value', page)
            self.assertNotIn('sample-secret', page)
        duplicate = [*base.items(), ('refresh_token', 'sample-secret'), ('refresh_token', 'other-value')]
        self.assertEqual(self.request('subscriptions', cookie=cookie, form=duplicate)[0], 400)
        provider.assert_not_called()

    def test_fanclub_connection_checks_only_saved_session_and_reports_fixed_result(self):
        from media_bot.telegram import push

        entry = {'uid': 2500, 'control': '/fixture/provider.sock'}
        self.enterContext(patch.object(push, 'providers', return_value={'takaneko': entry}))
        rpc = self.enterContext(patch.object(push.push_socket, 'exchange'))
        cookie, csrf = self.login()
        form = {'csrf': csrf}
        self.assertEqual(self.request('fanclub-test', form=form)[0], 401)
        self.assertEqual(self.request('fanclub-test', cookie=cookie)[0], 404)
        self.assertEqual(self.request('fanclub-test', cookie=cookie, form={'csrf': 'bad'})[0], 403)
        self.assertEqual(self.request('fanclub-test', cookie=cookie, origin='https://other.example', form=form)[0], 403)
        status, page, _ = self.request('fanclub-test', cookie=cookie, form=dict(form, refresh_token='unsaved-secret'))
        self.assertEqual(status, 400)
        self.assertNotIn('unsaved-secret', page)
        self.assertIn('href="/bot/subscriptions#fanclub-connection"', page)
        rpc.assert_not_called()

        listing = {'ok': True, 'users': [], 'capabilities': ['set_session', 'test_session']}
        for reply, message, role in [
                ({'ok': True, 'result': 'connected'}, 'Connected. The saved login', 'status'),
                ({'ok': True, 'result': 'no_session'}, 'Save a refresh token', 'alert'),
                ({'ok': True, 'result': 'unauthorized'}, 'Fanclub rejected', 'alert'),
                ({'ok': True, 'result': 'forbidden'}, 'Fanclub denied', 'alert'),
                ({'ok': True, 'result': 'changed'}, 'The saved login changed', 'alert'),
                ({'ok': False, 'result': 'connected'}, 'The provider could not confirm', 'alert'),
                ({'ok': True, 'result': 'provider-raw-secret'}, 'The provider could not confirm', 'alert'),
                (TimeoutError('provider-raw-secret'), 'The provider could not confirm', 'alert')]:
            rpc.side_effect = [reply, listing]
            status, _, headers = self.request('fanclub-test', cookie=cookie, form=form)
            self.assertEqual((status, headers['Location']), (303, '/bot/subscriptions#fanclub-connection'))
            self.assertEqual(rpc.call_args.args, (entry['control'], entry['uid'], {'op': 'test_session'}))
            flash = headers['Set-Cookie'].split(';', 1)[0]
            self.assertNotIn('provider-raw-secret', flash)
            status, page, headers = self.request('subscriptions', cookie=cookie + '; ' + flash)
            self.assertEqual(status, 200)
            section = page.split('id="fanclub-connection"', 1)[1].split('</div>', 1)[0]
            self.assertIn('action="/bot/fanclub-test"', section)
            self.assertNotIn('name="refresh_token"', section)
            self.assertIn(f'role="{role}">{message}', section)
            self.assertNotIn('provider-raw-secret', page)
            self.assertIn('Max-Age=0', headers['Set-Cookie'])
        rpc.side_effect = [listing]
        _, page, _ = self.request('subscriptions', cookie=cookie + '; mb_fc_test=connected.fake')
        self.assertNotIn('Connected. The saved login', page)

    def test_error_log_is_authenticated_read_only_and_has_no_provider_dependency(self):
        from media_bot.core import error_log
        from media_bot.telegram import push

        provider = self.enterContext(patch.object(push, 'control'))
        entries = [
            dict(observed=1704067200.7, source='Takaneko', message='Telegram could not confirm delivery.',
                 user_id=817123456, url='https://private.example/file', title='private title', delivery_id=767654321),
            dict(observed=None, source='Download <fixture>', message='Request & processing failed.'),
        ]
        recent = self.enterContext(patch.object(error_log, 'recent', return_value=entries))
        status, _, headers = self.request('errors')
        self.assertEqual((status, headers['Location']), (303, '/bot/login'))
        recent.assert_not_called()

        cookie, csrf = self.login()
        recent.assert_called_once_with(5)
        recent.reset_mock()
        status, page, headers = self.request('errors', cookie=cookie)
        self.assertEqual(status, 200)
        self.assertEqual(headers['Cache-Control'], 'no-store')
        self.assertIn('aria-current="page">Error log</a>', page)
        self.assertIn('<h1>Error log</h1>', page)
        self.assertIn('2024-01-01 08:00:00 HKT</time>', page)
        self.assertIn('Time unavailable', page)
        self.assertIn('Download &lt;fixture&gt;', page)
        self.assertIn('Request &amp; processing failed.', page)
        self.assertLess(page.index('Telegram could not confirm delivery.'), page.index('Time unavailable'))
        main = page.split('<main', 1)[1]
        for text in ('817123456', 'private.example', 'private title', '767654321', '<form', '<button', '<a '):
            self.assertNotIn(text, main)
        self.assertEqual(self.request('errors', cookie=cookie, form={'csrf': csrf, 'action': 'retry'})[0], 404)
        recent.assert_called_once_with()
        provider.assert_not_called()

        recent.return_value = []
        status, page, _ = self.request('errors', cookie=cookie)
        self.assertEqual(status, 200)
        self.assertIn('No recent errors.', page)

    def test_home_shows_only_latest_five_sanitized_errors_when_broker_is_down(self):
        with self.c.db() as db:
            for reason in ('format','account','rate_limit','access','network','unavailable'):
                db.execute("INSERT INTO admin_errors(observed,source,reason) VALUES (1704067200,'youtube',?)", (reason,))
        status, body, headers = self.request('')
        self.assertEqual((status, headers['Location']), (303, '/bot/login'))
        self.assertNotIn('Recent errors', body)
        cookie, _ = self.login()
        with patch.object(self.c, 'rpc', side_effect=OSError('private broker path')):
            status, page, _ = self.request('', cookie=cookie)
        self.assertEqual(status, 200)
        self.assertIn('credential broker is unavailable', page)
        self.assertIn('href="/bot/errors">View error history', page)
        self.assertEqual(page.count('2024-01-01 08:00:00 HKT'), 5)
        self.assertLess(page.index('The source content is unavailable'), page.index('The platform connection failed'))
        self.assertNotIn('The downloader could not process this format', page)
        self.assertNotIn('private broker path', page)

    def test_independent_connection_forms_and_validation_return(self):
        from media_bot.accounts import pool as accounts

        cookie, csrf = self.login()
        options = {'csrf': csrf, 'enabled': '1', 'failure_alerts': '1'}
        self.assertEqual(self.request('bot-options', cookie=cookie, form=options)[0], 303)
        limits = {platform + '_media_limit': '37' for platform in accounts.PLATFORMS}
        limits['csrf'] = csrf
        status, _, headers = self.request('media-limits', cookie=cookie, form=limits)
        self.assertEqual((status, headers['Location']), (303, '/bot/#media-limits'))
        self.assertTrue(self.c.get_setting('enabled', False))
        self.assertTrue(self.c.get_setting('failure_alerts', False))
        for platform in accounts.PLATFORMS:
            self.assertEqual(self.c.get_setting(platform + '_media_limit', 0), 37)

        invalid = dict(limits, twitter_media_limit='1001', youtube_media_limit='9')
        status, body, _ = self.request('media-limits', cookie=cookie, form=invalid)
        self.assertEqual(status, 400)
        self.assertIn('role="alert"', body)
        self.assertIn('href="/bot/#media-limits"', body)
        self.assertEqual(self.c.get_setting('youtube_media_limit', 0), 37)

        self.assertEqual(self.request('bot-options', cookie=cookie, form={'csrf': csrf})[0], 303)
        self.assertFalse(self.c.get_setting('enabled', True))
        self.assertFalse(self.c.get_setting('failure_alerts', True))
        self.assertEqual(self.c.get_setting('twitter_media_limit', 0), 37)

    def test_pool_edit_returns_to_open_platform_with_scoped_confirmation(self):
        cookie, csrf = self.login()
        form = {'csrf': csrf, 'action': 'save', 'platform': 'tiktok',
                'label': 'Fixture account', 'cookie': 'sessionid=fixture-only'}
        status, _, headers = self.request('account', cookie=cookie, form=form)
        self.assertEqual((status, headers['Location']), (303, '/bot/accounts?platform=tiktok#tiktok'))
        notice_cookie = headers['Set-Cookie'].split(';', 1)[0]
        session = cookie + '; ' + notice_cookie
        status, body, _ = self.request('features', cookie=session)
        self.assertEqual(status, 200)
        self.assertNotIn('Account pool updated.', body)
        status, body, headers = self.request('accounts?platform=tiktok', cookie=session)
        self.assertEqual(status, 200)
        self.assertIn('role="status">Account pool updated.', body)
        self.assertIn('aria-current="page">TikTok</a>', body)
        self.assertNotIn('class="pool" id="youtube"', body)
        self.assertIn('Max-Age=0', headers['Set-Cookie'])
        self.assertNotIn('sessionid=fixture-only', body)

        general = 'accounts?platform=tiktok&scope=general'
        self.assertIn('href="/bot/accounts?platform=tiktok&amp;scope=general#tiktok"', body)
        policy = {'csrf': csrf, 'action': 'policy', 'platform': 'tiktok', 'policy': 'round_robin'}
        status, _, headers = self.request('account', cookie=cookie, form=policy)
        self.assertEqual((status, headers['Location']), (303, '/bot/' + general + '#tiktok'))
        status, body, _ = self.request(general, cookie=cookie)
        self.assertEqual(status, 200)
        self.assertIn('aria-current="page">General settings</a>', body)
        self.assertIn('href="/bot/accounts?platform=youtube&amp;scope=general#youtube"', body)
        self.assertIn('href="/bot/accounts?platform=tiktok#tiktok"', body)
        self.assertIn('name="policy"', body)
        self.assertNotIn('name="cookie"', body)
        self.assertNotIn('Login incident history', self.request('accounts?platform=tiktok', cookie=cookie)[1])
        self.assertIn('Login incident history', body)
        with patch('media_bot.accounts.pool_checks.start') as check:
            url = 'https://www.tiktok.com/@fixture/video/12345'
            status, _, headers = self.request('pool-check/tiktok', cookie=cookie, form={'csrf': csrf, 'url': url})
            self.assertEqual((status, headers['Location']), (303, '/bot/' + general + '#tiktok'))
            check.assert_called_once_with('tiktok', url)

    def test_conflicting_youtube_inputs_return_to_editor(self):
        from requests_toolbelt import MultipartEncoder

        cookie, csrf = self.login()
        body = MultipartEncoder({'csrf': csrf, 'platform': 'youtube', 'cookie': 'synthetic-paste',
                                 'youtube_cookie_file': ('cookies.txt', 'synthetic-file', 'text/plain')})
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=3)
        try:
            conn.request('POST', '/bot/account', body.to_string(), {'Content-Type': body.content_type,
                         'Origin': self.c.ORIGIN, 'Cookie': cookie})
            reply = conn.getresponse()
            page = reply.read().decode()
            self.assertEqual(reply.status, 400)
            self.assertIn('Choose either an upload or pasted cookies.', page)
            self.assertIn('href="/bot/accounts?platform=youtube#youtube"', page)
            self.assertNotIn('synthetic-', page)
        finally:
            conn.close()
        self.assertNotIn('Account pool updated.', self.request('accounts?platform=tiktok', cookie=cookie)[1])

    def test_token_is_changed_only_by_its_own_form(self):
        cookie, csrf = self.login()
        token = '90009:' + 'example' * 5
        status, _, headers = self.request('bot-token', cookie=cookie, form={'csrf': csrf, 'token': token})
        self.assertEqual((status, headers['Location']), (303, '/bot/#bot-token'))
        status, body, headers = self.request('bot-token', cookie=cookie, form={'csrf': csrf, 'token': '  '})
        self.assertEqual(status, 400)
        self.assertIn('href="/bot/#bot-token"', body)
        self.assertNotIn('Set-Cookie', headers)
        form = {'csrf': csrf, 'enabled': '1', 'token': '90008:' + 'stale' * 6}
        self.assertEqual(self.request('bot-options', cookie=cookie, form=form)[0], 303)
        self.assertEqual(self.c.rpc(self.c.SECRET_SOCKET, '/telegram')['token'], token)
        self.assertNotIn(token, self.request('', cookie=cookie)[1])

    def test_feature_switches_are_authenticated_independent_and_persistent(self):
        from media_bot.core import features
        form = {'feature': 'download_twitter', 'enabled': '0'}
        self.assertEqual(self.request('features')[0], 303)
        self.assertEqual(self.request('features', form=form)[0], 401)
        cookie, csrf = self.login()
        self.assertEqual(self.request('features', cookie=cookie, form=form)[0], 403)
        form['csrf'] = csrf
        self.assertEqual(self.request('features', cookie=cookie, form=form, origin='https://wrong.example')[0], 403)
        status, body, headers = self.request('features', cookie=cookie)
        self.assertEqual(status, 200)
        self.assertEqual(headers['Referrer-Policy'], 'same-origin')
        self.assertIn('href="/bot/features" aria-current="page"', body)
        self.assertIn('Not installed', body)
        for label in features.LABELS.values():
            self.assertIn(f'aria-label="Pause {label}"', body)
        for _ in range(2):
            status, _, headers = self.request('features', cookie=cookie, form=form)
            self.assertEqual(status, 303)
            self.assertEqual(headers['Location'], '/bot/features#download_twitter')
        self.assertEqual([key for key, value in features.snapshot().items() if not value], ['download_twitter'])
        body = self.request('features', cookie=cookie)[1]
        self.assertIn('aria-label="Enable Twitter / X downloads"', body)
        self.assertIn('aria-label="Pause TikTok downloads"', body)
        for invalid in [dict(feature='enabled'), dict(feature='download_other'), dict(enabled='yes'),
                        dict(feature='takaneko', enabled='1')]:
            self.assertEqual(self.request('features', cookie=cookie, form={**form, **invalid})[0], 400)
        self.assertEqual(self.request('features', cookie=cookie, form={**form, 'feature': 'translation'})[0], 303)
        self.assertEqual(self.request('features', cookie=cookie, form={**form, 'enabled': '1'})[0], 303)
        with self.c.db() as db:
            self.assertEqual([key for key, value in features.snapshot(db).items() if not value], ['translation'])

    def test_fanclub_switch_reflects_and_updates_provider_state(self):
        from media_bot.telegram import push
        entry = {'control': '/run/test-provider.sock', 'uid': 2000}
        self.enterContext(patch.object(push, 'providers', return_value={'takaneko': entry}))
        control = self.enterContext(patch.object(push, 'control'))
        cookie, csrf = self.login()
        form = {'csrf': csrf, 'feature': 'takaneko', 'enabled': '1'}
        control.return_value = {'ok': True, 'enabled': False, 'session_configured': False}
        status, body, _ = self.request('features', cookie=cookie)
        self.assertEqual(status, 200)
        self.assertIn('Add a refresh token in Takaneko subscriptions', body)
        self.assertNotIn('aria-label="Enable Takaneko Fanclub"', body)
        control.assert_called_once_with(entry, 'feature_status')
        control.return_value['session_configured'] = True
        self.assertIn('aria-label="Enable Takaneko Fanclub"', self.request('features', cookie=cookie)[1])
        control.return_value['enabled'] = True
        status, _, headers = self.request('features', cookie=cookie, form=form)
        self.assertEqual((status, headers['Location']), (303, '/bot/features#takaneko'))
        control.assert_called_with(entry, 'set_enabled', enabled=True)
        control.return_value['session_configured'] = None
        self.assertIn('aria-label="Pause Takaneko Fanclub"', self.request('features', cookie=cookie)[1])
        control.side_effect = push.FanclubSessionRequired()
        self.assertEqual(self.request('features', cookie=cookie, form=form)[0], 400)
        control.side_effect = OSError('test socket unavailable')
        status, body, _ = self.request('features', cookie=cookie)
        self.assertEqual(status, 200)
        self.assertIn('Unavailable', body)
        self.assertIn('aria-label="Pause TikTok downloads"', body)
        self.assertEqual(self.request('features', cookie=cookie, form=form)[0], 503)
        control.side_effect = None
        for reply in ({'ok': True}, {'ok': True, 'enabled': False, 'session_configured': True}):
            control.return_value = reply
            self.assertEqual(self.request('features', cookie=cookie, form=form)[0], 503)

    def test_login_access_pools_api_and_subscriptions(self):
        from media_bot.telegram import access
        self.assertEqual(self.request('users')[0],303)
        member = access.observe({'id':405,'first_name':'A & B'})
        self.assertEqual(member['state'],'pending')
        cookie,csrf = self.login()
        for path in ('','users','accounts','subscriptions','keys'):
            self.assertEqual(self.request(path,cookie=cookie)[0],200,path)
        form={'csrf':csrf,'user_id':'405','action':'approve'}
        self.assertEqual(self.request('access',cookie=cookie,form=form,origin='https://wrong.example')[0],403)
        self.assertEqual(self.request('access',cookie=cookie,form={**form,'csrf':''})[0],403)
        self.assertFalse(access.allowed(405))
        self.assertEqual(self.request('access',cookie=cookie,form=form)[0],303)
        self.assertTrue(access.allowed(405))
        form={'csrf':csrf,'action':'save','platform':'tiktok','label':'Test pool','cookie':'sessionid=test-canary-cookie'}
        self.assertEqual(self.request('account',cookie=cookie,form=form)[0],303)
        status,body,_=self.request('accounts?platform=tiktok',cookie=cookie)
        self.assertEqual(status,200)
        self.assertIn('Test pool',body)
        self.assertNotIn('canary-cookie',body)
        key='sk-test-placeholder'
        self.assertEqual(self.request('api-key',cookie=cookie,form={'csrf':csrf,'action':'save','label':'Test key','key':key})[0],303)
        self.assertNotIn(key,self.request('keys',cookie=cookie)[1])
        self.assertEqual(self.c.rpc(self.c.SECRET_SOCKET,'/translation/keys')['keys'],[key])
        self.assertEqual(self.request('local-api',cookie=cookie,form={'csrf':csrf,'api_id':'12345','api_hash':'1'*32})[0],303)
        self.assertEqual((self.root/'private'/'local-api.env').stat().st_mode & 0o777,0o600)
        self.assertEqual(self.request('logout',cookie=cookie,form={'csrf':csrf})[0],303)
        self.assertEqual(self.request('users',cookie=cookie)[0],303)

    def test_public_deployment_receipt(self):
        receipt = self.root/'status.json'
        with patch.object(self.web, 'DEPLOYMENT_RECEIPT', receipt):
            self.assertEqual(self.request('deployment-status')[0], 404)
            expected = {'deployment': 111, 'sha': 'b'*40, 'state': 'success'}
            receipt.write_text(json.dumps(dict(expected, extra='private')))
            status, body, _ = self.request('deployment-status?deployment=111')
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body), expected)

    def test_expired_session_and_removed_routes(self):
        cookie,csrf = self.login()
        for path in ('history','admin-media/1','llm-traces','unknown'):
            self.assertEqual(self.request(path,cookie=cookie)[0],404)
        with self.c.db() as db:
            db.execute('UPDATE sessions SET expires=?',(time.time()-1,))
        self.assertEqual(self.request('users',cookie=cookie)[0],303)
        self.assertEqual(self.request('admission',form={'csrf':csrf,'enabled':'1'},cookie=cookie)[0],401)

    def test_failure_alert_survives_retirement_without_content_or_duplicate_sends(self):
        from media_bot.core import notifications as alerts
        with self.c.db() as db:
            db.execute("""INSERT INTO jobs(id,chat,url,platform,state,message) VALUES
                       ('job',90001,'https://example.invalid/test-canary','instagram','queued','')""")
            db.execute("UPDATE jobs SET state='failed',message='cookie test-canary' WHERE id='job'")
            db.execute("DELETE FROM jobs WHERE id='job'")
            queue = list(map(dict,db.execute('SELECT * FROM admin_alert_queue')))
            self.assertEqual([q['reason'] for q in queue],['account'])
            self.assertNotIn('test-canary',json.dumps(queue))
        messages=[]
        alerts.tick(lambda _,message:messages.append(message) or {'message_id':123})
        self.assertEqual(len(messages),1)
        self.assertIn('cookies',messages[0]['text'])
        self.assertNotIn('test-canary',messages[0]['text'])
        alerts.tick(lambda *_:self.fail('Alert was sent twice'))
        with self.c.db() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM admin_alert_queue').fetchone()[0],0)

    def test_pool_check_requires_operator_input_and_clears_finished_urls(self):
        from media_bot.accounts import pool_checks
        url='https://www.instagram.com/p/test-canary/'
        with self.c.db() as db:
            db.execute("INSERT INTO jobs(id,chat,url,mode,platform,state) VALUES ('test',90001,?,'post','instagram','queued')",(url,))
        with self.assertRaises(ValueError):
            pool_checks.start('instagram','')
        pool_checks.start('instagram',url)
        with patch.object(pool_checks,'_run',return_value=('passed','Verified.')):
            self.assertTrue(pool_checks.run_next('instagram'))
        with self.c.db() as db:
            self.assertEqual(db.execute('SELECT url FROM admin_pool_checks').fetchone()[0],'')
        with self.assertRaises(ValueError):
            pool_checks.start('instagram','')

    def test_upgrade_retires_announcements_and_keeps_operational_alerts(self):
        from media_bot.core import notifications as alerts
        key = 'release_announcement:1.0.2:test'
        self.c.setting(key, {'broadcast_authorized': True})
        with self.c.db() as db:
            db.execute('CREATE TABLE release_preview_outbox(event_key TEXT, state TEXT, message_id TEXT)')
            db.executemany('INSERT INTO release_preview_outbox VALUES (?,?,?)', [
                ('release-preview:sent', 'sent', '123'),
                ('release-preview:waiting', 'pending', None),
                ('release-preview:unknown', 'uncertain', None)])
            db.execute("""CREATE TABLE admin_notification_outbox(event_key TEXT, state TEXT,
                       message_id TEXT, attempts INTEGER, next_attempt REAL)""")
            db.executemany('INSERT INTO admin_notification_outbox VALUES (?,?,?,?,?)', [
                ('release-preview:legacy', 'pending', None, 0, 0),
                ('job:legacy', 'pending', None, 1, 0)])
        alerts.initialize()
        alerts.initialize()
        with self.c.db() as db:
            self.assertIsNone(db.execute("SELECT 1 FROM settings WHERE key=?", (key,)).fetchone())
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='release_preview_outbox'").fetchone())
            receipts = db.execute('SELECT state,message_id FROM retired_release_receipts ORDER BY state')
            self.assertEqual([tuple(row) for row in receipts], [('sent', '123'), ('uncertain', None)])
        sent = []
        def send(method, message):
            sent.append(message['text'])
            return {'message_id': 1}
        alerts.tick(send)
        alerts.tick(send)
        self.assertEqual(sent, [alerts.MESSAGES['previous']])

    def test_each_account_pool_and_key_rotation(self):
        cookie,csrf = self.login()
        form=lambda route,fields:self.request(route,form={**fields,'csrf':csrf},cookie=cookie)[0]
        cookie_line='.youtube.com\tTRUE\t/\tTRUE\t4102444800\tSAPISID\tunit-test-example\n'
        samples={'instagram':'sessionid=example; csrftoken=csrf-example',
                 'tiktok':'sessionid=example','twitter':'auth_token=example; ct0=csrf-example',
                 'threads':'sessionid=example; csrftoken=csrf-example','youtube':cookie_line}
        for platform,raw in samples.items():
            label=platform+' test'
            fields={'platform':platform,'label':label,'action':'save','cookie':raw}
            if platform=='youtube':
                from requests_toolbelt import MultipartEncoder
                fields={**fields,'cookie':'','csrf':csrf,'youtube_cookie_file':('cookies.txt',raw,'text/plain')}
                payload=MultipartEncoder(fields)
                conn=http.client.HTTPConnection('127.0.0.1',self.port)
                conn.request('POST','/bot/account',payload.to_string(),
                             {'Content-Type':payload.content_type,'Origin':self.c.ORIGIN,'Cookie':cookie})
                res=conn.getresponse()
                self.assertEqual(res.status,303)
                res.read();conn.close()
            else:
                self.assertEqual(form('account',fields),303)
            pool=self.c.rpc(self.c.SECRET_SOCKET,'/accounts')[platform]
            account,=pool['items']
            key=account['id']
            self.assertNotIn('cookies',account)
            self.assertEqual(pool['primary'],key)
            self.assertEqual(form('account',{**fields,'id':key,'label':'Updated','cookie':raw}),303)
            self.assertEqual(form('account',{'platform':platform,'action':'policy','policy':'round_robin'}),303)
            selected=self.c.rpc(self.c.SECRET_SOCKET,'/select',{'platform':platform})
            self.assertEqual(selected['revision'],2)
            for action in ('disable','enable','primary','disable','delete'):
                details = {'platform':platform,'id':key,'action':action}
                if action == 'delete':
                    current, = self.c.rpc(self.c.SECRET_SOCKET, '/accounts')[platform]['items']
                    details.update(revision=current['revision'], confirm_label=current['label'])
                self.assertEqual(form('account',details),303)
            self.assertEqual(self.c.rpc(self.c.SECRET_SOCKET,'/accounts')[platform]['items'],[])
        self.assertEqual(form('api-key',{'action':'save','label':'First','key':'sk-example-first'}),303)
        self.assertEqual(form('api-key',{'action':'save','label':'Second','key':'sk-example-second'}),303)
        _,second=self.c.rpc(self.c.SECRET_SOCKET,'/translation/status')['keys']
        for action in ('primary','disable','enable','primary'):
            self.assertEqual(form('api-key',{'id':second['id'],'action':action}),303)
        self.assertEqual(self.c.rpc(self.c.SECRET_SOCKET,'/translation/keys')['keys'][0],'sk-example-second')
        self.assertEqual(self.request('keys',cookie=cookie)[1].count('sk-example'),0)

    def test_capability_head_range_revocation_and_expiry(self):
        from media_bot.core import links
        media=self.c.DATA/'media'/'range-file'
        media.write_bytes(b'0123456789')
        with self.c.db() as db:
            db.execute("INSERT INTO jobs(id,chat,state) VALUES ('range-job',90001,'completed')")
            key=db.execute("INSERT INTO files(job,path,name,size,state) VALUES (?,?,?,?,?)",
                           ('range-job',str(media),'fixture',10,'sent')).lastrowid
        route=links.create(key).split('/bot/')[1]
        def fetch(method,rng=None):
            conn=http.client.HTTPConnection('127.0.0.1',self.port)
            conn.request(method,'/bot/'+route,headers={'Range':rng} if rng else {})
            response=conn.getresponse()
            answer=response.status,response.read(),response.headers
            conn.close()
            return answer
        for method in ('HEAD','GET'):
            code,body,headers=fetch(method,'bytes=2-4')
            self.assertEqual((code,headers['Content-Range'],headers['Accept-Ranges']), (206,'bytes 2-4/10','bytes'))
            self.assertEqual(body,b'234' if method=='GET' else b'')
        self.assertEqual(fetch('GET','bytes=12-')[0],416)
        self.assertEqual(fetch('GET','bytes=-3')[1],b'789')
        with self.c.db() as db:
            db.execute("UPDATE jobs SET cancel=1 WHERE id='range-job'")
        self.assertEqual(fetch('GET')[0],404)
        with self.c.db() as db:
            db.execute("UPDATE jobs SET cancel=0 WHERE id='range-job'")
            db.execute('UPDATE links SET expires=0')
        self.assertEqual(fetch('GET')[0],404)
