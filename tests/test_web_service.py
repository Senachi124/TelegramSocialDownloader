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
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import urlencode


class WebServiceTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        data = self.root/'data'
        data.mkdir()
        salt = b'test-salt-012345'
        from media_bot import admin_auth
        verifier = 'scrypt$'+salt.hex()+'$'+admin_auth.hash_password('correct test password',salt)
        self.enterContext(patch.dict(os.environ, {
            'MEDIA_BOT_ADMIN_PASSWORD_HASH':verifier, 'MEDIA_BOT_DATA':str(data),
            'MEDIA_BOT_ORIGIN':'https://service.example', 'MEDIA_BOT_BASE':'/bot/',
            'MEDIA_BOT_SECRET_DIR':str(self.root/'private'), 'MEDIA_BOT_OWNER_ID':'90001',
            'TMPDIR':str(data/'tmp')
        }, clear=True))
        from media_bot import core, broker, web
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

    def request(self,route,*,form=None,cookie='',origin='https://service.example'):
        conn = http.client.HTTPConnection('127.0.0.1',self.port,timeout=3)
        headers = {'Cookie':cookie,'Origin':origin,'Content-Type':'application/x-www-form-urlencoded'}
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
        from media_bot.admin import maintenance_access as access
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
        with patch('media_bot.login_health.request_check') as schedule:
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
        with patch('media_bot.admin.maintenance_access.time.time', return_value=time.time() + 3 * 86400 + 5):
            self.assertEqual(self.request(route, cookie=operator)[0], 403)
        self.assertEqual(self.request('maintenance/revoke', cookie=owner, form={'csrf': owner_csrf, 'device': device_id})[0], 303)
        self.assertEqual(self.request(route, cookie=operator)[0], 403)
        self.assertIsNone(access.sign_in(device.split('=', 1)[1]))

    def test_owner_only_maintenance_rejects_paired_devices_and_preserves_owner_actions(self):
        from media_bot import login_health
        from media_bot.admin import maintenance_access as access, maintenance_console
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
        self.assertEqual((status, auth['Location']), (303, '/bot/maintenance/'))
        owner = auth['Set-Cookie'].split(';', 1)[0]
        row = dict(platform='youtube', id='fixture', label='Fixture', enabled=True, status='login_required',
                   updated_at=None, verified_at=None, expires_at=None, review_at=None)
        check = {('youtube', 'fixture'): {'state': 'login_required', 'requested_at': time.time()}}
        with patch.object(maintenance_console, '_can_connect', return_value=True), \
             patch('media_bot.admin.account_maintenance.list_accounts', return_value=[row]), \
             patch.object(login_health, 'check_requests', return_value=check):
            status, page, _ = self.request('maintenance/', cookie=owner)
        self.assertEqual(status, 200)
        self.assertNotIn('NotSena', page)
        self.assertNotIn('paired computer', page)
        self.assertIn('Open YouTube in noVNC', page)
        self.assertIn('remote browser maintains its own sign-in', page)
        self.assertIn('Downloader sign-in check: Login required', page)
        self.assertIn('Update this downloader account in <a href="/bot/accounts">Account pools</a>', page)
        self.assertIn('Import or update downloader cookies', page)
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

    def test_owner_enrolls_and_queues_browser_binding_without_exposing_a_commit_route(self):
        from media_bot.admin import maintenance_access as access, maintenance_console
        registry = self.root / 'profiles.json'
        registry.write_text(json.dumps({'profiles': [
            {'id': 'youtube-2', 'platform': 'youtube', 'label': 'Studio <second>'},
            {'id': 'youtube', 'platform': 'youtube', 'label': 'Studio'}]}))
        self.enterContext(patch.dict(os.environ, {'MEDIA_BOT_MAINTENANCE_PROFILES': str(registry)}))
        self.enterContext(patch.object(maintenance_console, '_can_connect', return_value=True))
        token = access.request_device('test')
        access.approve(access.pair_code(token))
        cookies = {access.DEVICE_COOKIE: token, access.SESSION_COOKIE: access.sign_in(token)}
        operator = '; '.join(f'{name}={value}' for name, value in cookies.items())
        operator_csrf = access.session(cookies)['csrf']
        owner, csrf = self.login()
        for slot in ('youtube', 'youtube-2'):
            self.assertEqual(self.request('maintenance/desktop-auth/' + slot, cookie=operator)[0], 403)
            self.assertEqual(self.request('maintenance/desktop-auth/' + slot, cookie=owner)[0], 204)
        self.assertEqual(self.request('maintenance/desktop-auth/youtube-3', cookie=owner)[0], 404)
        self.assertEqual(self.request('maintenance/desktop-auth/instagram', cookie=operator)[0], 204)
        form = {'platform': 'youtube', 'label': 'VM studio', 'csrf': csrf}
        route = 'maintenance/add-profile-account'
        self.assertEqual(self.request(route, cookie=operator, form=dict(form, csrf=operator_csrf))[0], 403)
        self.assertEqual(self.request(route, cookie=owner, form=dict(form, csrf=''))[0], 403)
        self.assertEqual(self.request(route, cookie=owner, form=form)[0], 303)
        row, = self.c.rpc(self.c.SECRET_SOCKET, '/accounts')['youtube']['items']
        key = row['id']
        self.assertFalse(row['enabled'] or row['browser_profile'] or row['cookie_set'])
        self.assertFalse(self.c.rpc(self.c.SECRET_SOCKET, '/select', {'platform': 'youtube'}).get('public'))
        _, page, _ = self.request('maintenance/', cookie=owner)
        self.assertIn('Studio &lt;second&gt;', page)
        self.assertIn('desktop/youtube-2/', page)
        self.assertIn('Use and verify this profile', page)
        _, paired_page, _ = self.request('maintenance/', cookie=operator)
        self.assertNotIn('desktop/youtube-2/', paired_page)
        self.assertNotIn('Use and verify this profile', paired_page)
        form.update(id=key, slot='youtube-2', revision='1')
        with patch('media_bot.profile_jobs', create=True) as jobs:
            self.assertEqual(self.request('maintenance/use-profile', cookie=operator, form=dict(form, csrf=operator_csrf))[0], 403)
            self.assertEqual(self.request('maintenance/use-profile', cookie=owner, form=dict(form, slot='instagram'))[0], 400)
            jobs.request_update.assert_not_called()
            self.assertEqual(self.request('maintenance/use-profile', cookie=owner, form=form)[0], 303)
            jobs.request_update.assert_called_once_with('youtube', key, 'youtube-2', 1)
        self.assertEqual(self.request('account', cookie=owner, form=dict(form, action='bind-profile', browser_profile='youtube-2'))[0], 400)
        bind = dict(platform='youtube', id=key, browser_profile='youtube-2', browser_subject='d' * 64, revision=1, action='bind-profile')
        with patch.object(self.broker.Handler, 'profile_worker', return_value=False):
            with self.assertRaises(ValueError):
                self.c.rpc(self.c.SECRET_SOCKET, '/accounts', bind)
        self.assertFalse(self.c.rpc(self.c.SECRET_SOCKET, '/accounts')['youtube']['items'][0]['enabled'])
        self.c.rpc(self.c.SECRET_SOCKET, '/accounts', bind)
        self.assertEqual(self.c.rpc(self.c.SECRET_SOCKET, '/select', {'platform': 'youtube'}),
                         {'cookies': {}, 'browser_profile': 'youtube-2', 'browser_subject': 'd' * 64, 'revision': 2, 'id': key})
        with patch.object(self.broker.Handler, 'profile_worker', return_value=False):
            with self.assertRaises(ValueError):
                self.c.rpc(self.c.SECRET_SOCKET, '/select', {'platform': 'youtube'})
        with patch.object(self.broker, 'save', wraps=self.broker.save) as write:
            self.assertFalse(self.c.rpc(self.c.SECRET_SOCKET, '/accounts', dict(bind, revision=2, compare_only=True))['changed'])
            self.assertEqual(self.c.rpc(self.c.SECRET_SOCKET, '/accounts', dict(bind, revision=2, browser_subject='f' * 64))['reason'], 'identity_mismatch')
            write.assert_not_called()
        self.assertEqual(self.c.rpc(self.c.SECRET_SOCKET, '/youtube-refresh/snapshot', {'id': key}), {})
        page = self.request('maintenance/', cookie=owner)[1]
        self.assertIn('Downloads use browser profile <strong>youtube-2</strong>', page)
        self.assertIn('Add browser account', page)
        self.assertEqual(self.request(route, cookie=owner, form={'csrf': csrf, 'platform': 'youtube', 'label': 'Pending'})[0], 303)
        self.assertIn('Add browser account', self.request('maintenance/', cookie=owner)[1])
        items = self.c.rpc(self.c.SECRET_SOCKET, '/accounts')['youtube']['items']
        self.assertEqual([(a['enabled'], a['pending_profile']) for a in items], [(True, False), (False, True)])
        pools = self.request('accounts?platform=youtube', cookie=owner)[1]
        maintenance = self.request('maintenance/', cookie=owner)[1]
        pattern = r'<form method="post" action="/bot/maintenance/use-profile">(.*?)</form>'
        bindings = re.findall(pattern, pools)
        self.assertEqual(bindings, re.findall(pattern, maintenance))
        self.assertEqual(len(bindings), 2)
        self.assertIn('<option value="youtube-2" selected>', bindings[0])
        self.assertNotIn('value="youtube-2"', bindings[1])
        fields = dict(re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)">', bindings[1]))
        self.assertEqual(fields, dict(csrf=csrf, platform='youtube', id=items[1]['id'], revision='1'))
        self.assertEqual(self.request('maintenance/use-profile', cookie=owner, form=dict(fields, slot='youtube'))[2]['Location'],
                         '/bot/maintenance/')
        depth = 0
        for tag in re.findall(r'<form\b|</form>', pools):
            depth += 1 if tag == '<form' else -1
            self.assertIn(depth, (0, 1))
        self.assertEqual(depth, 0)

    def test_maintenance_retry_only_resumes_bound_verified_login_failures(self):
        from media_bot.admin import account_maintenance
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
        from media_bot import push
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
        from media_bot import push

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
        from media_bot import push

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
        from media_bot import push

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
        from media_bot import error_log, push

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
        from media_bot import accounts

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
        self.assertIn('id="tiktok" open', body)
        self.assertNotIn('id="youtube" open', body)
        self.assertIn('Max-Age=0', headers['Set-Cookie'])
        self.assertNotIn('sessionid=fixture-only', body)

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
        from media_bot import features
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
        from media_bot import push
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
        from media_bot import access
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
        status,body,_=self.request('accounts',cookie=cookie)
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
        from media_bot import admin_notifications as alerts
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
        from media_bot import pool_checks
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
        from media_bot import admin_notifications as alerts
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
                self.assertEqual(form('account',{'platform':platform,'id':key,'action':action}),303)
            self.assertEqual(self.c.rpc(self.c.SECRET_SOCKET,'/accounts')[platform]['items'],[])
        self.assertEqual(form('api-key',{'action':'save','label':'First','key':'sk-example-first'}),303)
        self.assertEqual(form('api-key',{'action':'save','label':'Second','key':'sk-example-second'}),303)
        _,second=self.c.rpc(self.c.SECRET_SOCKET,'/translation/status')['keys']
        for action in ('primary','disable','enable','primary'):
            self.assertEqual(form('api-key',{'id':second['id'],'action':action}),303)
        self.assertEqual(self.c.rpc(self.c.SECRET_SOCKET,'/translation/keys')['keys'][0],'sk-example-second')
        self.assertEqual(self.request('keys',cookie=cookie)[1].count('sk-example'),0)

    def test_capability_head_range_revocation_and_expiry(self):
        from media_bot import links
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
