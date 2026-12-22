"""Synthetic offline coverage for Bilibili downloads and sign-in."""
import gzip
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

with tempfile.TemporaryDirectory() as bootstrap, patch.dict(os.environ, {'MEDIA_BOT_DATA':bootstrap}):
    from media_bot.accounts import pool as accounts, broker, pool_checks
    from media_bot import core as c
    from media_bot.core import features
    from media_bot.platforms import worker
    from media_bot.telegram import polling, preferences
    from media_bot.platforms.common import gallery_runner, video, yt_runner
    from media_bot.web.admin import actions

BV = 'BV1Test00001'
URL = 'https://www.bilibili.com/video/'+BV
AV = 'https://www.bilibili.com/video/av42'
SHORT = 'https://b23.tv/abc123'
PLATFORM = 'bilibili'
SAMPLE = 'synthetic-only'
HEADER = 'SESSDATA='+SAMPLE
NETSCAPE = '.bilibili.com\tTRUE\t/\tTRUE\t4102444800\tSESSDATA\t'+SAMPLE


class Offline(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {'MEDIA_BOT_DATA':str(self.root),'PATH':os.environ['PATH'],
                                                 'TMPDIR':str(self.root),'MEDIA_BOT_MAINTENANCE_PROFILES':'/nonexistent-profiles.json',
                                                 'MEDIA_BOT_ALLOWED_USERS':'123'}, clear=True))
        self.enterContext(patch.object(c,'DATA',self.root))
        self.enterContext(patch.object(c.urls.socket,'getaddrinfo',side_effect=AssertionError('network')))
        self.enterContext(patch.object(c.urls.socket.socket,'connect',side_effect=AssertionError('network')))
        self.send = self.enterContext(patch.object(polling,'telegram',return_value={'message_id':7}))
        self.enterContext(patch.object(worker,'disk_ok'))
        self.data = {}
        self.enterContext(patch.object(c,'rpc',side_effect=self.dispatch))
        c.initialize()

    def dispatch(self, socket, path, params=None):
        if path == '/accounts':
            if params:
                return accounts.edit(self.data, params, broker.parse_cookies)
            return accounts.public_summary(self.data)
        return {'/select':accounts.select,'/report':accounts.report}[path](self.data,params)

    def save(self):
        return accounts.edit(self.data,dict(action='save',platform=PLATFORM,label='fixture',
                                            cookie=HEADER),broker.parse_cookies)['id']

    def test_links_and_parts(self):
        self.assertEqual(c.validate_url(URL.replace('www.','m.')+'/?share=abc&p=2#x'),URL+'?p=2')
        self.assertEqual(c.validate_url(AV+'/?from=app'),AV)
        self.assertEqual(c.classify(SHORT),(PLATFORM,'resolve'))
        self.assertEqual(c.classify(URL),(PLATFORM,'post'))
        self.assertEqual(pool_checks._post(PLATFORM,URL+'?p=3&tracking=yes'),URL+'?p=3')
        for bad in ('?p=','?p=0','?p=2&p=1','?p=-2','?p=３','/other','x','?p=10000000000'):
            with self.assertRaises(ValueError):
                c.validate_url(URL+bad)
        for bad in ('http://b23.tv/a',SHORT+'/b',AV+'x',AV.replace('av42','av0'),
                    URL.replace('www.','@www.'),URL.replace('www.','live.'),
                    URL.replace('/video/','/bangumi/'),URL.replace('.com','.com.test')):
            with self.assertRaises(ValueError):
                c.validate_url(bad)

    def test_short_link_pinned_and_restricted(self):
        with patch.object(c.urls.socket,'getaddrinfo',return_value=[(0,0,0,'',('8.8.8.8',443))]) as lookup, \
                patch.object(c.urls.http.client,'HTTPSConnection') as connection:
            response = connection.return_value.getresponse.return_value
            response.status = 302
            response.getheader.side_effect = [SHORT+'x',URL+'/?p=3&source=x']
            self.assertEqual(c.resolve(SHORT+'?tracking=x'),URL+'?p=3')
            self.assertEqual(lookup.call_count,2)
            for call in connection.return_value.request.call_args_list:
                self.assertNotIn('Cookie',call.kwargs['headers'])
                self.assertNotIn('tracking',call.args[1])
            response.getheader.side_effect = ['https://x.com/example/status/123']
            with self.assertRaises(ValueError):
                c.resolve(SHORT)
            lookup.return_value = [(0,0,0,'',('127.0.0.1',443))]
            with self.assertRaises(ValueError):
                c.resolve(SHORT)
            features.set_enabled('download_bilibili',False)
            with self.assertRaises(c.ResolutionDeferred):
                c.resolve(SHORT)

    def test_private_hidden_target_group_reply_batch_and_settings(self):
        preferences.save(123,PLATFORM,'quality','720')
        preferences.save(123,PLATFORM,'prefer_hdr',False)
        message = dict(message_id=4,chat=dict(id=123,type='private'),text='🎥 '+AV,
                       entities=[dict(type='text_link',offset=3,length=len(AV),url=URL+'?p=2&share=abc')])
        message['from'] = {'id':123}
        polling.handle_update(dict(update_id=1,message=message))
        group = dict(message,chat=dict(id=-42,type='supergroup'),text='/download@fixture_bot',
                     entities=[],reply_to_message=dict(message,chat={'id':-42}),quote=dict(text=AV,position=3))
        with patch.object(polling,'bot_username',return_value='fixture_bot'):
            polling.handle_update(dict(update_id=2,message=group))
        polling.handle_update(dict(update_id=3,message=dict(message,text=URL+' https://x.com/a/status/3',entities=[])))
        preferences.save(123,PLATFORM,'quality','480')
        with c.db() as db:
            rows = db.execute('SELECT * FROM jobs ORDER BY update_key').fetchall()
            self.assertEqual([r['url'] for r in rows],[URL+'?p=2',URL+'?p=2',URL])
            self.assertEqual(rows[1]['group_chat_id'],-42)
            self.assertEqual(json.loads(rows[0]['preferences'])[PLATFORM],{'quality':'720','prefer_hdr':False})
            self.assertEqual([r[0] for r in db.execute('SELECT platform FROM batch_items ORDER BY position')],
                             [PLATFORM,'twitter'])
        with self.assertRaises(ValueError):
            c.enqueue('unauthorized',999,URL)
        features.set_enabled('download_bilibili',False)
        with self.assertRaisesRegex(ValueError,'Bilibili'):
            c.enqueue_batch('paused',123,[AV,URL],1)
        preferences.show(self.send,123,PLATFORM)
        self.assertNotIn('最高畫質',str(self.send.call_args))
        for label in ('匿名', '已驗證登入', '大會員', '短邊', 'fps'):
            self.assertIn(label, self.send.call_args.args[1]['text'])

    def test_import_is_minimal_and_scoped(self):
        def parse(raw):
            return broker.parse_cookies(raw,'bilibili.com')
        self.assertEqual(parse('Cookie: '+HEADER+'; tracking=ignored'),{'SESSDATA':SAMPLE})
        self.assertEqual(parse('#HttpOnly_'+NETSCAPE)['SESSDATA'],SAMPLE)
        for bad in (NETSCAPE.replace('.bilibili.com','.youtube.com'),NETSCAPE.replace('4102444800','1'),
                    NETSCAPE.replace('/','/video'),NETSCAPE.replace('TRUE','FALSE'),HEADER+'; SESSDATA=other',
                    HEADER+'\r\nInjected: value','sessionid=synthetic',HEADER+',x',HEADER+' bad',
                    NETSCAPE.replace('.bilibili.com','www.bilibili.com'),NETSCAPE.replace('4102444800','later')):
            with self.assertRaises(ValueError) as error:
                parse(bad)
            self.assertNotIn(SAMPLE,str(error.exception))

    def test_empty_only_and_revision(self):
        def select(key=''):
            return accounts.select(self.data,dict(platform=PLATFORM,id=key))
        self.assertTrue(select()['public'])
        self.assertFalse(select('gone').get('public'))
        key = self.save()
        self.assertNotIn(SAMPLE,json.dumps(accounts.public_summary(self.data)))
        selected = select()
        accounts.report(self.data,dict(platform=PLATFORM,id=key,revision=1,outcome='auth_required'))
        self.assertFalse(select().get('public'))
        self.assertFalse(select()['cookies'])
        accounts.edit(self.data,dict(action='disable',platform=PLATFORM,id=key),broker.parse_cookies)
        self.assertFalse(select().get('public'))
        self.assertGreater(accounts.public_summary(self.data)[PLATFORM]['items'][0]['revision'],selected['revision'])

    def test_legacy_limit_form_preserves_new_limit(self):
        old = {p+'_media_limit':'25' for p in ('instagram','tiktok','threads','twitter','youtube')}
        self.assertNotIn('bilibili_media_limit',actions._media_limits(old))
        with self.assertRaises(ValueError):
            actions._media_limits(dict(old,bilibili_media_limit='0'))

    def test_configured_file_is_imported_once_on_upgrade(self):
        data = {'external_files_imported': True}
        with patch.dict(os.environ, {'BILIBILI_COOKIES_FILE':'fixture'}), \
                patch.object(broker, 'load', return_value=data), patch.object(broker, 'save') as save, \
                patch.object(broker.config, '_read_external', return_value=NETSCAPE) as read:
            broker.bootstrap()
            broker.bootstrap()
        read.assert_called_once_with('BILIBILI_COOKIES_FILE', optional=True)
        save.assert_called_once()
        self.assertFalse(accounts.select(data, {'platform':PLATFORM}).get('public'))
        self.assertNotIn(SAMPLE, json.dumps(accounts.public_summary(data)))

    def test_network_error_does_not_expire_the_account(self):
        self.save()
        job = c.job_by_id(c.enqueue('offline',123,URL))
        result = dict(code=1,files=[],retry_at=0,cookie_used=True,auth_required=False,failure='network_error')
        with patch.object(worker,'capture',return_value=result):
            self.assertFalse(worker.download(job))
        self.assertTrue(accounts.select(self.data,dict(platform=PLATFORM))['cookies'])
        self.assertEqual(c.job_by_id(job['id'])['state'],'failed')

    def test_worker_rejects_stale_result_and_pauses_pinned_batch(self):
        key = self.save()
        job = c.job_by_id(c.enqueue('one',123,URL))
        def change(job, cookies):
            self.assertEqual((job['account_id'],job['account_revision']),(key,1))
            accounts.edit(self.data,dict(action='disable',platform=PLATFORM,id=key),broker.parse_cookies)
            return dict(code=0,files=[],retry_at=0,cookie_used=True,login_verified=True)
        with patch.object(worker,'capture',side_effect=change) as capture:
            self.assertFalse(worker.download(job))
            self.assertEqual(c.job_by_id(job['id'])['state'],'paused')
            batch = c.enqueue_batch('two',123,[AV,URL],3)
            c.update(batch,account_id=key)
            worker.process_batch(c.job_by_id(batch))
            self.assertEqual(c.job_by_id(batch)['state'],'paused')
            self.assertEqual(capture.call_count,1)

    def test_public_batch_and_invalid_login(self):
        batch = c.enqueue_batch('batch',123,[URL,'https://x.com/a/status/3'],1)
        result = dict(code=1,files=[],retry_at=0,cookie_used=False,auth_required=False,failure='forbidden')
        with patch.object(worker,'capture',return_value=result) as capture:
            worker.process_batch(c.job_by_id(batch))
            self.assertEqual(capture.call_args.args[1],{})
            self.assertEqual(c.job_by_id(batch)['platform'],'twitter')
            self.save()
            result.update(auth_required=True,cookie_used=True,failure='login_required')
            job = c.job_by_id(c.enqueue('one',123,AV))
            self.assertFalse(worker.download(job))
            self.assertEqual(c.job_by_id(job['id'])['state'],'paused')
            self.assertEqual(accounts.pool(self.data,PLATFORM)['items'][0]['last_result'],'auth_required')

    def test_worker_capture_isolates_outputs_and_partials_per_revision(self):
        job = dict(id='fixture', platform=PLATFORM, mode='post', url=URL)
        roots = []
        names = (BV+'_00_.mp4', BV+'_00_.f80.mp4', BV+'_00_.f30280.m4a.part')
        def run_child(message):
            payload = json.loads(message)
            root = Path(payload['root'])
            marker = str(len(roots)).encode()
            if root not in roots:
                for name in names:
                    with (root/name).open('xb') as stream:
                        stream.write(marker)
            roots.append(root)
            (root/'result.json').write_text(json.dumps(dict(code=0,files=[{'path':str(root/names[0])}])))
        with patch.object(worker.capture_process.subprocess, 'Popen') as start:
            start.return_value.stdin.write.side_effect = run_child
            start.return_value.poll.return_value = 0
            for account, revision in (('',0), ('account-one',1), ('account-two',1),
                                      ('account-one',2), ('account-one',2), ('',0)):
                bound = dict(job,account_id=account,account_revision=revision) if account else job
                result = worker.capture(bound, {'SESSDATA':SAMPLE} if account else {}, should_cancel=lambda:False)
                self.assertEqual(Path(result['files'][0]['path']).parent, roots[-1])
                self.assertNotIn('account-', str(roots[-1]))
                self.assertNotIn(SAMPLE, str(roots[-1]))
        self.assertEqual(len(set(roots[:4])), 4)
        self.assertEqual(roots[4:], [roots[3], roots[0]])
        for i, root in enumerate(roots[:4]):
            for name in names:
                self.assertEqual((root/name).read_bytes(), str(i).encode())

    def test_admin_policy_and_pinned(self):
        c.setting('enabled',True)
        def capture(job, cookies, *, root, **kwargs):
            self.assertEqual(job['url'],URL+'?p=2')
            path = root/'example.mp4'
            path.write_bytes(b'mock')
            return dict(code=0,files=[dict(path=str(path),size=4)],cookie_used=bool(cookies),
                        selected_format=dict(width=720,height=1280,fps=59.94),
                        login_verified=bool(cookies),auth_required=False,retry_at=0)
        with patch.object(worker,'capture',side_effect=capture) as run, patch.object(pool_checks.storage,'check'), \
                patch.object(pool_checks,'_has_visual_stream',return_value=True):
            for public in (True,False):
                key = '' if public else self.save()
                pool_checks.start(PLATFORM,URL+'?p=2&x=1',key)
                pool_checks.run_next(PLATFORM)
                with c.db() as db:
                    row = db.execute('SELECT * FROM admin_pool_checks').fetchone()
                self.assertEqual(row['state'],'passed',row['detail'])
                self.assertEqual(bool(run.call_args.args[1]),not public)
                self.assertIn('匿名' if public else '已驗證',row['simulated_reply'])
                self.assertIn('720×1280', row['simulated_reply'])
                self.assertIn('59.94 fps', row['simulated_reply'])
                self.assertNotIn(SAMPLE,str(tuple(row)))

    def run_video(self, **kwargs):
        return yt_runner.run(dict(platform=PLATFORM,root=str(self.root),mode='post',url=kwargs.pop('url',URL),**kwargs))

    def info(self, **fields):
        return {**dict(extractor='BiliBili',extractor_key='BiliBili',id=BV,duration=60,
                       _old_archive_ids=['bilibili 42_part1'],formats=[dict(url='https://example.bilivideo.com/a.mp4')]),**fields}

    def test_refuse_wrong_identity_or_preview_before_processing(self):
        for fields in (dict(_type='playlist'),dict(_type='url'),dict(extractor_key='Generic'),
                       dict(id=BV+'_p2'),dict(id='BV1234567890'),dict(is_live=True),dict(is_preview=True),
                       dict(entries=[]),dict(duration=0)):
            with patch.object(yt_runner.YoutubeDL,'extract_info',return_value=self.info(**fields)), \
                    patch.object(yt_runner.YoutubeDL,'process_ie_result') as process:
                self.assertEqual(self.run_video()['files'],[])
                process.assert_not_called()

    def test_av_part_identity_split_streams_and_single_output(self):
        def process(ydl, info, **kwargs):
            for ext in ('f1.mp4','f2.m4a'):
                ydl.dl(str(self.root/('stream.'+ext)),{})
            path = self.root/(info['id']+'_00_.mp4')
            path.write_bytes(b'fixture')
            return dict(info,requested_downloads=[{'filepath':str(path)}])
        info = self.info(id=BV+'_p2',_old_archive_ids=['bilibili 42_part2'])
        payload = dict(platform=PLATFORM,root=str(self.root),url=AV+'?p=2',mode='post',cookies={})
        with patch('sys.stdin',io.StringIO(json.dumps(payload))), \
                patch.object(yt_runner.YoutubeDL,'extract_info',return_value=info) as extract, \
                patch.object(yt_runner.YoutubeDL,'process_ie_result',process), patch.object(yt_runner.YoutubeDL,'dl'), \
                patch.object(video,'attributes',return_value={'duration':60}),patch.object(video,'file_has_audio',return_value=True):
            gallery_runner.main()
            result = json.loads((self.root/'result.json').read_text())
            self.assertEqual((result['code'],result['media_attempts'],len(result['files'])),(0,1,1))
            self.assertFalse(extract.call_args.kwargs['process'])
            self.assertEqual(extract.call_args.kwargs['ie_key'],'BiliBili')
            self.assertIn('匿名',result['preference_notice'])
            self.assertNotIn('最高畫質',result['preference_notice'])
            self.assertNotIn('fps',result['preference_notice'])
            self.assertNotIn('×',result['preference_notice'])
            with c.db() as db:
                self.assertEqual([r[0] for r in db.execute('SELECT platform FROM media_budget')],[PLATFORM])
            self.assertFalse(self.run_video(url=AV.replace('42','43')+'?p=2')['files'])

    def test_nav_login_must_be_confirmed(self):
        from media_bot.platforms import bilibili
        for data, auth, verified in (({'code':0,'data':{'isLogin':True}},False,True),
                                     ({'code':-101,'data':{'isLogin':False}},True,False),
                                     ({'code':0,'data':{'isLogin':'true'}},False,False),
                                     ({'code':-412},False,False)):
            with patch.object(bilibili,'open_request',return_value=Mock(status=200,headers={},
                    read=Mock(return_value=json.dumps(data).encode()))) as request, \
                    patch.object(yt_runner.YoutubeDL,'extract_info',return_value=None) as extract:
                result = self.run_video(cookies={'SESSDATA':SAMPLE})
                self.assertEqual(request.call_args.args[0].url,'https://api.bilibili.com/x/web-interface/nav')
                self.assertEqual((result['auth_required'],extract.called),(auth,verified))
                self.assertNotIn(SAMPLE,json.dumps(result))
        with patch.object(bilibili,'open_request',side_effect=TimeoutError(SAMPLE)):
            result = self.run_video(cookies={'SESSDATA':SAMPLE})
            self.assertEqual((result['failure'],result['auth_required']),('network_error',False))
            self.assertNotIn(SAMPLE,json.dumps(result))

    def test_vertical_resolution_and_frame_rate(self):
        from media_bot.platforms import bilibili
        from media_bot.platforms.common import media_preferences
        prefs = {'quality':'1080'}
        formats = [dict(url=f'https://example.bilivideo.com/{w}-{fps}.mp4',width=w,height=h,fps=fps,
                        vcodec='h264',acodec='aac',ext='mp4',format_id=f'{w}-{fps}')
                   for w,h,fps in [(480,854,30),(1080,1920,30),(1080,1920,60),(1440,2560,60)]]
        bilibili.mark_resolution(formats)
        with yt_runner.YoutubeDL(dict(quiet=True,format=bilibili.selector(prefs,False),
                format_sort=media_preferences.sort(prefs),format_sort_force=True)) as ydl:
            result=ydl.process_ie_result(dict(id=BV,title='fixture',formats=formats),download=False)
        self.assertEqual(result['format_id'],'1080-60')

    def portrait_info(self):
        formats = [dict(format_id=f'{w}-{fps}', width=w, height=h, fps=fps,
                        url=f'https://upos-hz-mirrorakam.akamaized.net/{w}-{fps}.mp4',
                        vcodec='avc1.640028',acodec='mp4a.40.2',ext='mp4')
                   for w,h,fps in ((360,640,30),(480,852,30),(720,1280,30),
                                   (1080,1920,60),(1080,1920,30))]
        return self.info(title='fixture',formats=formats)

    def test_runner_selected_portrait_file_and_notice(self):
        for cap, selected, display in (('best','1080-60','1080×1920'), ('1080','1080-60','1080×1920'),
                                       ('720','720-30','720×1280'), ('480','480-30','480×852')):
            with self.subTest(cap=cap), patch.object(c,'public_https') as connect, \
                    patch.object(yt_runner.YoutubeDL,'extract_info',return_value=self.portrait_info()), \
                    patch.object(video,'attributes',return_value={'duration':60}), \
                    patch.object(video,'file_has_audio',return_value=True):
                raw = io.BytesIO(b'fixture')
                raw.status, raw.headers = 200, {'Content-Length':'7'}
                connect.return_value.getresponse.return_value = raw
                result = yt_runner.run(dict(platform=PLATFORM,root=str(self.root/cap),url=URL,
                                            preferences={'quality':cap}))
                self.assertEqual(result['code'],0,result)
                self.assertEqual(connect.return_value.request.call_args.args[1], '/'+selected+'.mp4')
                self.assertEqual([f['name'] for f in result['files']], [BV+'_00_.mp4'])
                notice = result['preference_notice']
                self.assertIn('匿名', notice)
                self.assertIn(display, notice)
                self.assertIn(selected.split('-')[1]+' fps', notice)
                self.assertNotIn('最接近', notice)

    def test_media_429_stops_transfer_and_closes_response(self):
        raw = io.BytesIO(b'')
        raw.status, raw.headers = 429, {'Retry-After':'1200'}
        with patch.object(c,'public_https') as connect, \
                patch.object(yt_runner.YoutubeDL,'extract_info',return_value=self.portrait_info()):
            connect.return_value.getresponse.return_value = raw
            result = self.run_video()
        self.assertEqual((result['code'],result['files'],result['http_errors']), (1,[],[429]))
        self.assertEqual((result['wait_reason'],result['media_attempts']), ('platform',1))
        self.assertGreaterEqual(c.get_setting('bilibili_cooldown'),result['started']+1200)
        self.assertIsNone(c.get_setting('youtube_cooldown'))
        self.assertFalse(result['auth_required'])
        self.assertTrue(raw.closed)
        connect.assert_called_once()

    def test_media_chunks_stop_on_403_then_resume_on_job_retry(self):
        chunk = 4 * 1024 * 1024
        body = bytes(range(256)) * (chunk // 256 + 1)
        ranges, responses = [], []
        def serve():
            value = connect.return_value.request.call_args.kwargs['headers']['Range']
            start, end = map(int,value.removeprefix('bytes=').split('-'))
            # On a new attempt the downloader learns the full length from this response.
            end = min(end,len(body)-1)
            ranges.append((start,end))
            if len(ranges) == 2:
                raw = io.BytesIO()
                raw.status, raw.headers = 403, {}
            else:
                raw = io.BytesIO(body[start:end+1])
                raw.status = 206
                raw.headers = {'Content-Range':f'bytes {start}-{end}/{len(body)}',
                               'Content-Length':str(end-start+1)}
            responses.append(raw)
            return raw
        with patch.object(c,'public_https') as connect, \
                patch.object(yt_runner.YoutubeDL,'extract_info',side_effect=lambda *a,**k:self.portrait_info()), \
                patch.object(video,'attributes',return_value={'duration':60}), \
                patch.object(video,'file_has_audio',return_value=True):
            connect.return_value.getresponse.side_effect = serve
            failed = self.run_video()
            self.assertEqual((failed['files'],failed['failure'],failed['http_errors']),([], 'forbidden',[403]))
            self.assertEqual(len(ranges),2)
            self.assertTrue(responses[1].closed)
            self.assertEqual(ranges[0][0],0)
            offset = ranges[0][1]+1
            self.assertTrue(int(chunk*0.95) <= offset <= chunk)
            self.assertEqual(ranges[1],(offset,len(body)-1))
            self.assertEqual((self.root/(BV+'_00_.mp4.part')).read_bytes(),body[:offset])
            result = self.run_video()
        self.assertEqual(result['code'],0,result)
        self.assertEqual(ranges[2:], [ranges[1]])
        self.assertEqual((failed['media_attempts'],result['media_attempts']),(1,0))
        self.assertEqual(Path(result['files'][0]['path']).read_bytes(),body)

    def test_missing_dimensions_and_frame_rate(self):
        from media_bot.platforms import bilibili
        formats = [dict(height=720),dict(width=480),dict(width=1920,height=1080),{}]
        bilibili.mark_resolution(formats)
        self.assertEqual([f.get('bili_resolution') for f in formats],[720,480,1080,None])
        selected = bilibili.selected_format(dict(formats=self.portrait_info()['formats'],
                    requested_downloads=[dict(requested_formats=[dict(vcodec='none',fps=60),
                        dict(vcodec='h264',height=720,fps=None)])]))
        self.assertEqual(selected, {'height':720})
        self.assertEqual(bilibili.format_details(selected),'')
        self.assertEqual(bilibili.format_details(dict(width=720,height=1280)), '720×1280')
        self.assertEqual(bilibili.format_details(dict(fps=29.97)), '29.97 fps')

    def test_combined_transfer_limit(self):
        def process(ydl, info, **kwargs):
            for name in ('video','audio'):
                ydl.params['progress_hooks'][0](dict(status='downloading',filename=name,downloaded_bytes=1_000_000_001))
        with patch.object(yt_runner.YoutubeDL,'extract_info',return_value=self.info()), \
                patch.object(yt_runner.YoutubeDL,'process_ie_result',process):
            result = self.run_video()
            self.assertTrue(result.get('oversize'))
            self.assertFalse(result['files'])

    def test_gzip_metadata_limits_headers_and_cleanup(self):
        from media_bot.platforms import bilibili
        from yt_dlp.networking import Request, Response
        from yt_dlp.networking.exceptions import TransportError
        with patch.object(c, 'public_https') as connect, patch.object(bilibili.client, 'MAX_METADATA', 128):
            payload = b'x' * 128
            for url in (URL, bilibili.NAV):
                for encoding, body, accepted in (
                        ('GZip', gzip.compress(payload), True), ('identity', payload, True),
                        ('gzip', gzip.compress(payload+b'x'), False), ('identity', payload+b'x', False),
                        ('gzip', gzip.compress(b'x') + bytes(128), False),
                        ('gzip', gzip.compress(payload)[:-2], False), ('br', b'x', False)):
                    with self.subTest(url=url, encoding=encoding, size=len(body)):
                        raw = io.BytesIO(body)
                        raw.status = 200
                        raw.headers = {'content-encoding':encoding, 'Content-Type':'text/plain'}
                        if url == URL:
                            raw.headers['Transfer-Encoding'] = 'chunked'
                        else:
                            raw.headers['Content-Length'] = str(len(body))
                        connect.return_value.getresponse.return_value = raw
                        if accepted:
                            with bilibili.open_request(Request(url), {}) as response:
                                self.assertIsInstance(response, Response)
                                self.assertEqual(response.read(), payload)
                                self.assertEqual(response.headers['Content-Length'], '128')
                                self.assertEqual(response.headers['Content-Type'], 'text/plain')
                                self.assertNotIn('Content-Encoding', response.headers)
                                self.assertNotIn('Transfer-Encoding', response.headers)
                        else:
                            with self.assertRaises(TransportError):
                                bilibili.open_request(Request(url), {})
                        self.assertTrue(raw.closed)
                        connect.return_value.close.assert_called_once()
                        connect.reset_mock()

    def test_exact_media_host_range_and_redirect(self):
        from media_bot.platforms import bilibili
        from yt_dlp.networking import Request
        host = 'upos-hz-mirrorakam.akamaized.net'
        url = 'https://'+host+'/a.mp4'
        with patch.object(c,'public_https') as connect:
            for bad in ('other.akamaized.net', 'sub.'+host, host+'.example.org', host+':444'):
                with self.assertRaises(ValueError):
                    bilibili.open_request(Request(url.replace(host,bad)), {})
            connect.assert_not_called()
            redirect = Mock(status=302)
            redirect.getheader.return_value = url
            raw = io.BytesIO(b'partial')
            raw.status, raw.headers = 206, {'Content-Range':'bytes 5-11/12'}
            connect.return_value.getresponse.side_effect = [redirect, raw]
            request = Request('https://cdn.bilivideo.com/a.mp4',headers={'Cookie':HEADER,'Range':'bytes=5-11'})
            with bilibili.open_request(request, {'SESSDATA':SAMPLE}) as response:
                self.assertEqual(connect.call_args.args[0], host)
                self.assertEqual(raw.tell(), 0)
                self.assertEqual(response.read(), b'partial')
                self.assertEqual(response.headers['Content-Range'], 'bytes 5-11/12')
                for call in connect.return_value.request.call_args_list:
                    self.assertNotIn('Cookie', call.kwargs['headers'])
                    self.assertEqual(call.kwargs['headers']['Range'], 'bytes=5-11')
            self.assertTrue(raw.closed)

    def test_only_exact_https_origins_get_login(self):
        from media_bot.platforms import bilibili
        from yt_dlp.networking import Request
        with patch.object(c,'public_https') as connect:
            response = connect.return_value.getresponse.return_value
            response.status = 200
            response.headers = {}
            response.read.return_value = b''
            response.closed = False
            for host,expected in (('www.bilibili.com',True),('api.bilibili.com',True),
                                  ('cdn.bilivideo.com',False)):
                path = '/x/web-interface/nav' if host.startswith('api') else '/video/'+BV
                bilibili.open_request(Request('https://'+host+path),{'SESSDATA':SAMPLE})
                headers = connect.return_value.request.call_args.kwargs['headers']
                self.assertEqual('Cookie' in headers,expected)
            for bad in (SHORT,URL.replace('https','http'),URL.replace('www','cdn'),
                        URL.replace('www','www.bilibili.com@evil')):
                with self.assertRaises(ValueError):
                    bilibili.open_request(Request(bad),{'SESSDATA':SAMPLE})
            response.status = 302
            response.getheader.return_value = 'https://cdn.bilivideo.com/video.mp4'
            connect.reset_mock()
            with self.assertRaises(ValueError):
                bilibili.open_request(Request(URL),{'SESSDATA':SAMPLE})
            self.assertEqual(connect.call_count,1)

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'),'FFmpeg required')
    def test_real_extractor_and_lossless_merge_over_synthetic_responses(self):
        from urllib.parse import urlsplit
        # Real yt-dlp parsing, selection, streaming and merge. No provider or bot connections.
        subprocess.run(['ffmpeg','-nostdin','-loglevel','error','-f','lavfi','-i','color=size=64x64:duration=2',
                        '-f','lavfi','-i','sine=duration=2','-map','0:v','-c:v','mpeg4',str(self.root/'v.mp4'),
                        '-map','1:a','-c:a','aac',str(self.root/'a.m4a')],check=True,timeout=15)
        base = 'https://upos-hz-mirrorakam.akamaized.net/'
        pages = [{'page':1,'cid':9,'duration':2},{'page':2,'cid':10,'duration':2}]
        state = dict(videoData=dict(aid=42,bvid=BV,cid=10,pages=pages,title='fixture'))
        play = dict(timelength=2000,dash=dict(
            video=[dict(id=80,baseUrl=base+'v.mp4',mimeType='video/mp4',codecs='avc1.640028',
                        height=64,width=64,frameRate='25')],
            audio=[dict(id=30280,baseUrl=base+'a.m4a',mimeType='audio/mp4',codecs='mp4a.40.2')]))
        connect = self.enterContext(patch.object(c,'public_https'))
        def respond():
            call = connect.return_value.request.call_args
            path = urlsplit(call.args[1]).path
            cookies = 'Cookie' in call.kwargs['headers']
            headers = {}
            if path.startswith('/video/'):
                payload = ('<script>window.__INITIAL_STATE__='+json.dumps(state)+';</script>'
                           '<script>window.__playinfo__='+json.dumps({'data':play})+';</script>').encode()
            elif path in ('/v.mp4','/a.m4a'):
                self.assertFalse(cookies)
                self.assertIn('Range',call.kwargs['headers'])
                payload = (self.root/path[1:]).read_bytes()
            else:
                images = dict(img_url='https://example.test/'+'a'*32+'.png',
                              sub_url='https://example.test/'+'b'*32+'.png')
                data = {'/x/web-interface/nav':dict(isLogin=bool(cookies),wbi_img=images),'/x/player/pagelist':pages,
                        '/x/player/wbi/v2':{},'/x/player/wbi/playurl':play}
                payload = json.dumps(dict(code=0,data=data[path])).encode()
            if path.startswith(('/video/', '/x/')):
                headers['Content-Encoding'] = 'gzip'
                payload = gzip.compress(payload)
            raw = io.BytesIO(payload)
            raw.status, raw.headers = 200, {**headers, 'Content-Length':str(len(payload))}
            return raw
        connect.return_value.getresponse.side_effect = respond
        result = self.run_video(url=AV+'?p=2',cookies={'SESSDATA':SAMPLE})
        self.assertEqual(result['code'],0,result)
        self.assertTrue(result['login_verified'])
        self.assertIn('已驗證登入 · 64×64 · 25 fps',result['preference_notice'])
        self.assertIn('不保證大會員',result['preference_notice'])
        self.assertEqual([f['name'] for f in result['files']],[BV+'_p2_00_.mp4'])
        self.assertEqual(result['media_attempts'],1)
        self.assertNotIn(SAMPLE,json.dumps(result))
        result = self.run_video()
        self.assertEqual(result['code'],0,result)
        self.assertFalse(result['login_verified'])
        self.assertIn('匿名',result['preference_notice'])
        self.assertIn('64×64 · 25 fps',result['preference_notice'])
        self.assertEqual([f['name'] for f in result['files']],[BV+'_p1_00_.mp4'])
        self.assertEqual(result['media_attempts'],1)
        play['accept_description'] = ['试看']
        with patch.object(yt_runner.YoutubeDL,'process_ie_result') as process:
            self.assertFalse(self.run_video()['files'])
            process.assert_not_called()

    def test_admin_import_ui_and_error_source(self):
        from media_bot.web.admin import forms, views
        from media_bot.core import error_log
        from requests_toolbelt import MultipartEncoder
        form = MultipartEncoder({'platform':PLATFORM,'action':'save','label':'fixture',
                                 'bilibili_cookie_file':('fixture.txt',NETSCAPE,'text/plain')})
        fields = forms.parse_form(form.content_type,form.to_string(),allow_upload=True)
        accounts.edit(self.data,fields,broker.parse_cookies)
        item, = accounts.public_summary(self.data)[PLATFORM]['items']
        page = views._account_record(PLATFORM,'',item,True,can_simulate=True)
        self.assertIn('bilibili_cookie_file',page)
        self.assertNotIn('Switch to browser',page)
        self.assertNotIn(SAMPLE,page)
        key = c.enqueue('incident',123,URL)
        c.update(key,state='failed',message='Bilibili 連線失敗')
        with c.db() as db:
            row = db.execute('SELECT source,reason FROM admin_errors ORDER BY id DESC LIMIT 1').fetchone()
        self.assertEqual(tuple(row),(PLATFORM,'network'))
        self.assertEqual(error_log.SOURCES[PLATFORM],'Bilibili downloads')

    def test_unverified_result_cannot_register_files(self):
        self.save()
        job = c.job_by_id(c.enqueue('unverified',123,URL))
        result = dict(code=0,cookie_used=True,auth_required=False,retry_at=0,files=[{'path':'fixture'}])
        with patch.object(worker,'capture',return_value=result):
            self.assertFalse(worker.download(job))
        with c.db() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM files').fetchone()[0],0)
        self.assertEqual(c.job_by_id(job['id'])['state'],'failed')

    def test_cooldown_and_account_failures(self):
        from media_bot.platforms import bilibili
        with patch.object(bilibili,'open_request',return_value=Mock(status=429,headers={'Retry-After':'1200'})):
            result = self.run_video(cookies={'SESSDATA':SAMPLE})
        self.assertEqual(result['wait_reason'],'platform')
        self.assertGreaterEqual(c.get_setting('bilibili_cooldown'),result['started']+1200)
        self.assertIsNone(c.get_setting('youtube_cooldown'))
        for cookies in ({'sessionid':SAMPLE},{'SESSDATA':SAMPLE,'expires':1},{'SESSDATA':SAMPLE,'auth_token':'other'}):
            with patch.object(bilibili,'open_request') as network:
                result = self.run_video(cookies=cookies)
                self.assertTrue(result['auth_required'])
                network.assert_not_called()

    def test_malformed_or_incomplete_final_is_never_delivered(self):
        path = self.root/(BV+'_00_.mp4')
        path.write_bytes(b'incomplete')
        single = [dict(filepath=str(path))]
        for downloaded, duration, audio in ((single*2,60,True),(single,3,True),(single,60,False),([],60,True)):
            with patch.object(yt_runner.YoutubeDL,'extract_info',return_value=self.info()), \
                    patch.object(yt_runner.YoutubeDL,'process_ie_result',return_value=self.info(requested_downloads=downloaded)), \
                    patch.object(video,'attributes',return_value={'duration':duration}),patch.object(video,'file_has_audio',return_value=audio):
                result = self.run_video()
                self.assertEqual((result['code'],result['files']),(1,[]))
                self.assertNotIn('selected_format',result)

    def test_http11_keep_alive_media_stream_remains_open_until_response_closes(self):
        import http.client
        import socket
        import threading
        from media_bot.platforms import bilibili
        from yt_dlp.networking import Request

        client_sock, server_sock = socket.socketpair()
        received = []

        def serve_keep_alive():
            received.append(server_sock.recv(4096).decode('latin1'))
            server_sock.sendall(
                b'HTTP/1.1 206 Partial Content\r\n'
                b'Content-Length: 11\r\n'
                b'Content-Range: bytes 0-10/11\r\n'
                b'Connection: keep-alive\r\n\r\n'
                b'hello-bili!'
            )
            server_sock.close()

        thread = threading.Thread(target=serve_keep_alive, daemon=True)
        thread.start()
        conn = http.client.HTTPConnection('upos-hz-mirrorakam.akamaized.net')
        conn.sock = client_sock
        with patch.object(c, 'public_https', return_value=conn):
            req = Request('https://upos-hz-mirrorakam.akamaized.net/clip.mp4',
                          headers={'Range': 'bytes=0-10', 'Cookie': HEADER})
            with bilibili.open_request(req, {'SESSDATA': SAMPLE}) as resp:
                self.assertEqual(resp.status, 206)
                self.assertEqual(resp.read(), b'hello-bili!')
            self.assertIsNone(conn.sock)
        thread.join(2)
        self.assertIn('Origin: https://www.bilibili.com\r\n', received[0])
        self.assertNotIn('Cookie:', received[0])

    def test_session_subdir_manifests_and_scratch_are_cleaned_on_retire_and_expiry(self):
        from media_bot.core import retention

        job_id = '0123456789abcdef'
        sess = 'session-' + 'a' * 64
        media_root = self.root / 'media'
        single_dir = media_root / job_id / sess
        batch_dir = media_root / job_id / 'item-0' / sess
        scratch_name = '.playback-' + 'b' * 32 + '.encoding.mp4'
        for folder in (single_dir, batch_dir):
            folder.mkdir(parents=True, exist_ok=True)
            (folder / 'result.json').write_text('{}')
            (folder / 'clip.mp4.format.json').write_text('{}')
            (folder / scratch_name).write_bytes(b'scratch')

        worker._recover_playback_scratch()
        for folder in (single_dir, batch_dir):
            self.assertFalse((folder / scratch_name).exists())

        video_file = single_dir / (BV + '_00_.mp4')
        video_file.write_bytes(b'merged')
        retention._delete_manifests(job_id)
        for folder in (single_dir, batch_dir):
            self.assertFalse((folder / 'result.json').exists())
            self.assertFalse((folder / 'clip.mp4.format.json').exists())

        with c.db() as db:
            db.execute('INSERT INTO media_expiry VALUES (?, ?)', (str(video_file), 0))
        batch_dir.rmdir()
        (media_root / job_id / 'item-0').rmdir()
        retention._expire_files()
        self.assertFalse(video_file.exists())
        self.assertFalse(single_dir.exists())
        self.assertFalse((media_root / job_id).exists())

    def test_pcdn_filtering_backup_url_failover_short_links_and_http_412_cooldown(self):
        from media_bot.platforms import bilibili

        # bili2233.cn short links and /s/video/ share URLs normalize cleanly
        self.assertEqual(c.validate_url('https://bili2233.cn/xyz987?p=2&spm=1'), 'https://bili2233.cn/xyz987?p=2')
        self.assertEqual(c.classify('https://bili2233.cn/xyz987'), (PLATFORM, 'resolve'))
        self.assertEqual(c.validate_url('https://www.bilibili.com/s/video/' + BV + '?p=2&share=1'), URL + '?p=2')

        # PCDN/MCDN & non-443 baseUrls promote clean UPOS/Akamai backupUrls first
        urls = bilibili.ordered_media_urls(
            'https://xy123.mcdn.bilivideo.cn:4483/v.m4s',
            [
                'https://upos-sz-mirror08hw.bilivideo.szbdyd.com/v.m4s',
                'https://mcdn.bilivideo.cn/v.m4s',
                'https://upos-sz-mirrorcosov.bilivideo.com/v.m4s',
                'https://upos-hz-mirrorakam.akamaized.net/v.m4s',
            ],
        )
        self.assertEqual(urls, [
            'https://upos-sz-mirrorcosov.bilivideo.com/v.m4s',
            'https://upos-hz-mirrorakam.akamaized.net/v.m4s',
            'https://mcdn.bilivideo.cn/v.m4s',
        ])

        ext = bilibili.extractor(True, 1)
        formats = ext.extract_formats({
            'timelength': 60000,
            'dash': {
                'video': [{
                    'id': 80,
                    'baseUrl': 'https://xy.mcdn.bilivideo.cn:4483/v.mp4',
                    'backupUrl': [
                        'https://upos-sz-mirrorcosov.bilivideo.com/v.mp4',
                        'https://upos-hz-mirrorakam.akamaized.net/v.mp4',
                    ],
                    'mimeType': 'video/mp4',
                    'codecs': 'avc1.640028',
                    'width': 1080,
                    'height': 1920,
                    'frameRate': '60',
                }],
                'audio': [{
                    'id': 30280,
                    'baseUrl': 'https://upos-hz-mirrorakam.akamaized.net/a.m4a',
                    'mimeType': 'audio/mp4',
                    'codecs': 'mp4a.40.2',
                }],
            },
        })
        vfmt = next(f for f in formats if f.get('vcodec') != 'none')
        self.assertEqual(vfmt['url'], 'https://upos-sz-mirrorcosov.bilivideo.com/v.mp4')
        self.assertEqual(vfmt['backup_urls'], ['https://upos-hz-mirrorakam.akamaized.net/v.mp4'])

        # Unselected fragmented/unapproved candidate formats are pruned when valid formats exist
        mixed = self.info(formats=[
            {'url': 'https://xy.mcdn.bilivideo.cn:4483/bad.flv', 'fragments': [{'url': 'https://xy.mcdn.bilivideo.cn:4483/1.flv'}]},
            {'url': 'https://upos-hz-mirrorakam.akamaized.net/good.mp4', 'ext': 'mp4'},
        ])
        self.assertEqual(bilibili.validate_info(mixed, BV, 1), BV)
        self.assertEqual([f['url'] for f in mixed['formats']], ['https://upos-hz-mirrorakam.akamaized.net/good.mp4'])

        # Initial 403 on primary mirror fails over cleanly to verified backup_urls
        tried_hosts = []

        def serve_with_failover():
            host = connect.call_args.args[0]
            tried_hosts.append(host)
            if host == 'upos-sz-mirrorcosov.bilivideo.com':
                raw = io.BytesIO()
                raw.status, raw.headers = 403, {}
                return raw
            raw = io.BytesIO(b'valid-mp4-stream')
            raw.status, raw.headers = 200, {'Content-Length': '16'}
            return raw

        failover_info = self.info(title='fixture', formats=[{
            'format_id': '80',
            'width': 1080,
            'height': 1920,
            'fps': 60,
            'url': 'https://upos-sz-mirrorcosov.bilivideo.com/v.mp4',
            'backup_urls': ['https://upos-hz-mirrorakam.akamaized.net/v.mp4'],
            'vcodec': 'avc1.640028',
            'acodec': 'mp4a.40.2',
            'ext': 'mp4',
        }])
        with patch.object(c, 'public_https') as connect, \
                patch.object(yt_runner.YoutubeDL, 'extract_info', return_value=failover_info), \
                patch.object(video, 'attributes', return_value={'duration': 60}), \
                patch.object(video, 'file_has_audio', return_value=True):
            connect.return_value.getresponse.side_effect = serve_with_failover
            res = self.run_video()
        self.assertEqual(res['code'], 0, res)
        self.assertEqual(tried_hosts, ['upos-sz-mirrorcosov.bilivideo.com', 'upos-hz-mirrorakam.akamaized.net'])
        self.assertEqual(res['media_attempts'], 1)

        # HTTP 412 triggers platform cooldown
        with patch.object(bilibili, 'open_request', return_value=Mock(status=412, headers={})):
            res412 = self.run_video(cookies={'SESSDATA': SAMPLE})
        self.assertEqual(res412['wait_reason'], 'platform')
        self.assertGreaterEqual(c.get_setting('bilibili_cooldown'), res412['started'] + 900)

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'FFmpeg required')
    def test_wbi_api_direct_engine_risk_cookie_bootstrap_retry_and_cooldown_cancel(self):
        from urllib.parse import urlsplit
        from media_bot.platforms import bilibili
        from media_bot.web.admin import views
        from yt_dlp.networking import Request

        # 1. Full .bilibili.com risk cookies are preserved while unknown/cross-site keys stay filtered/rejected
        rich_hdr = (
            f'Cookie: SESSDATA={SAMPLE}*21; buvid3=B3-FIXTUREinfoc; buvid4=B4-FIXTURE:1%3D%3D; '
            'b_nut=1797700000; _uuid=UUID-FIXTUREinfoc; bili_jct=csrfhex123; DedeUserID=998877; tracking=ignored'
        )
        parsed = broker.parse_cookies(rich_hdr, 'bilibili.com')
        self.assertEqual(parsed, {
            'SESSDATA': SAMPLE + '*21',
            'buvid3': 'B3-FIXTUREinfoc',
            'buvid4': 'B4-FIXTURE:1%3D%3D',
            'b_nut': '1797700000',
            '_uuid': 'UUID-FIXTUREinfoc',
            'bili_jct': 'csrfhex123',
            'DedeUserID': '998877',
        })
        rich_netscape = (
            '#HttpOnly_' + NETSCAPE + '\n'
            '.bilibili.com\tTRUE\t/\tFALSE\t4102444800\tbuvid3\tB3-NETSCAPEinfoc\n'
            '.bilibili.com\tTRUE\t/\tFALSE\t4102444800\tbili_ticket\teyJ.ticket.sig\n'
        )
        parsed_ns = broker.parse_cookies(rich_netscape, 'bilibili.com')
        self.assertEqual(parsed_ns['buvid3'], 'B3-NETSCAPEinfoc')
        self.assertEqual(parsed_ns['bili_ticket'], 'eyJ.ticket.sig')

        # 2. WBI API-Direct extraction + automatic finger/spi & GenWebTicket bootstrap NEVER scrapes /video/ HTML
        subprocess.run([
            'ffmpeg', '-nostdin', '-loglevel', 'error',
            '-f', 'lavfi', '-i', 'color=size=64x64:duration=2',
            '-f', 'lavfi', '-i', 'sine=duration=2',
            '-map', '0:v', '-c:v', 'mpeg4', str(self.root / 'dv.mp4'),
            '-map', '1:a', '-c:a', 'aac', str(self.root / 'da.m4a'),
        ], check=True, timeout=15)

        base = 'https://upos-hz-mirrorakam.akamaized.net/'
        pages = [{'page': 1, 'cid': 101, 'duration': 2, 'part': 'P1'}, {'page': 2, 'cid': 102, 'duration': 2, 'part': 'P2'}]
        view_data = {
            'aid': 42,
            'bvid': BV,
            'cid': 101,
            'duration': 4,
            'title': 'direct-fixture',
            'owner': {'name': 'Author', 'mid': 77},
            'pages': pages,
        }
        play_data = {
            'timelength': 2000,
            'dash': {
                'video': [{
                    'id': 80,
                    'baseUrl': 'https://xy.mcdn.bilivideo.cn:4483/dv.mp4',
                    'backupUrl': [base + 'dv.mp4'],
                    'mimeType': 'video/mp4',
                    'codecs': 'avc1.640028',
                    'height': 64,
                    'width': 64,
                    'frameRate': '30',
                }],
                'audio': [{
                    'id': 30280,
                    'baseUrl': base + 'da.m4a',
                    'mimeType': 'audio/mp4',
                    'codecs': 'mp4a.40.2',
                }],
            },
        }
        images = {
            'img_url': 'https://i0.hdslb.com/bfs/wbi/' + 'a' * 32 + '.png',
            'sub_url': 'https://i0.hdslb.com/bfs/wbi/' + 'b' * 32 + '.png',
        }
        seen_paths = []
        seen_api_cookies = []

        connect = self.enterContext(patch.object(c, 'public_https'))

        def serve_direct():
            call = connect.return_value.request.call_args
            method, target = call.args[0], call.args[1]
            path = urlsplit(target).path
            hdrs = call.kwargs.get('headers') or {}
            seen_paths.append((method, path))
            if path.startswith('/video/'):
                raise AssertionError('Direct WBI engine must not scrape www.bilibili.com/video/* HTML')
            if path in ('/dv.mp4', '/da.m4a'):
                self.assertNotIn('Cookie', hdrs)
                payload = (self.root / path[1:]).read_bytes()
                raw = io.BytesIO(payload)
                raw.status, raw.headers = 200, {'Content-Length': str(len(payload))}
                return raw
            if 'Cookie' in hdrs:
                seen_api_cookies.append(hdrs['Cookie'])
            table = {
                '/x/web-interface/nav': {'isLogin': True, 'wbi_img': images},
                '/x/frontend/finger/spi': {'b_3': 'BOOT-B3-infoc', 'b_4': 'BOOT-B4-val'},
                '/bapis/bilibili.api.ticket.v1.Ticket/GenWebTicket': {
                    'ticket': 'eyJ.bootstrapped.ticket',
                    'created_at': int(c.jobs.time.time()),
                    'ttl': 259200,
                    'nav': {'img': images['img_url'], 'sub': images['sub_url']},
                },
                '/x/internal/gaia-gateway/ExClimbWuzhi': {},
                '/x/web-interface/wbi/view': view_data,
                '/x/player/wbi/playurl': play_data,
            }
            payload = json.dumps({'code': 0, 'data': table[path]}).encode('utf-8')
            raw = io.BytesIO(payload)
            raw.status, raw.headers = 200, {'Content-Length': str(len(payload))}
            return raw

        connect.return_value.getresponse.side_effect = serve_direct
        out_logged = yt_runner.run(dict(
            platform=PLATFORM, root=str(self.root / 'direct-logged'), mode='post',
            url=AV + '?p=2', cookies={'SESSDATA': SAMPLE},
        ))
        self.assertEqual(out_logged['code'], 0, out_logged)
        self.assertEqual([f['name'] for f in out_logged['files']], [BV + '_p2_00_.mp4'])
        # nav was only called ONCE (during verify_login; WBI key was cached for wbi/view + wbi/playurl!)
        self.assertEqual([p for _, p in seen_paths].count('/x/web-interface/nav'), 1)
        self.assertIn(('GET', '/x/web-interface/wbi/view'), seen_paths)
        self.assertIn(('GET', '/x/frontend/finger/spi'), seen_paths)
        self.assertIn(('POST', '/bapis/bilibili.api.ticket.v1.Ticket/GenWebTicket'), seen_paths)
        # Subsequent API calls carried both SESSDATA and bootstrapped buvid3 + bili_ticket
        view_cookie = seen_api_cookies[-1]
        self.assertIn('SESSDATA=' + SAMPLE, view_cookie)
        self.assertIn('buvid3=BOOT-B3-infoc', view_cookie)
        self.assertIn('bili_ticket=eyJ.bootstrapped.ticket', view_cookie)

        # Second anonymous download reuses cached client state & 30m WBI keys (0 nav or bootstrap calls!)
        seen_paths.clear()
        out_anon = yt_runner.run(dict(
            platform=PLATFORM, root=str(self.root / 'direct-anon'), mode='post',
            url=URL, cookies={},
        ))
        self.assertEqual(out_anon['code'], 0, out_anon)
        self.assertEqual([p for _, p in seen_paths], [
            '/x/web-interface/wbi/view',
            '/x/player/wbi/playurl',
            '/dv.mp4',
            '/da.m4a',
        ])

        # 3. Transient HTTP 412 without Retry-After refreshes risk cookies once and succeeds
        attempts_412 = []

        def serve_412_then_200():
            call = connect.return_value.request.call_args
            path = urlsplit(call.args[1]).path
            attempts_412.append(path)
            if path == '/x/web-interface/wbi/view' and attempts_412.count(path) == 1:
                raw = io.BytesIO(b'')
                raw.status, raw.headers = 412, {}
                return raw
            payload = json.dumps({'code': 0, 'data': {'b_3': 'REFRESHED-B3', 'b_4': 'REFRESHED-B4'}}).encode()
            raw = io.BytesIO(payload)
            raw.status, raw.headers = 200, {'Content-Length': str(len(payload))}
            return raw

        connect.return_value.getresponse.side_effect = serve_412_then_200
        with patch.object(bilibili.client.time, 'sleep'):
            with bilibili.open_request(
                Request('https://api.bilibili.com/x/web-interface/wbi/view?bvid=' + BV),
                {'SESSDATA': SAMPLE},
                risk_cookies=bilibili.cached_risk_cookies(),
            ) as recovered:
                self.assertEqual(recovered.status, 200)
        self.assertEqual(attempts_412.count('/x/web-interface/wbi/view'), 2)

        # 4. Admin Panel Bilibili cooldown status, 1-click cancel, and auto-clear on cookie save
        deadline = round(c.jobs.time.time() + 900, 3)
        c.setting('bilibili_cooldown', deadline)
        job_id = c.enqueue('cd-job', 123, URL)
        c.update(job_id, state='cooldown', retry_at=deadline)

        general_html = views.pools('', PLATFORM, 'general')
        self.assertIn('bilibili-cancel-cooldown', general_html)
        self.assertIn('Cancel cooldown', general_html)
        accounts_html = views.pools('', PLATFORM, '')
        self.assertIn('Bilibili requests are paused until at least', accounts_html)

        target = actions.manage('bilibili-cancel-cooldown', {'until': str(deadline)})
        self.assertIn('platform=bilibili&scope=general', target)
        self.assertEqual(c.get_setting('bilibili_cooldown', 0), 0)
        self.assertEqual(c.job_by_id(job_id)['retry_at'], 0)

        # Saving a Bilibili cookie also clears any active bilibili_cooldown automatically
        c.setting('bilibili_cooldown', c.jobs.time.time() + 900)
        with patch.object(actions, 'edit_account', return_value={'id': 'b1'}):
            actions.manage('account', {'platform': PLATFORM, 'action': 'save', 'label': 'sena', 'cookie': HEADER})
        self.assertEqual(c.get_setting('bilibili_cooldown', 0), 0)

    def test_omniget_cookie_health_json_import_verify_and_qr_login(self):
        from urllib.parse import urlsplit
        from media_bot.accounts import usage as account_usage
        from media_bot.web import server as web
        from media_bot.platforms import bilibili
        from media_bot.platforms.bilibili import qr_svg
        from media_bot.web.admin import forms, views

        # 1. Pure-Python QR SVG renders crisp inline SVG and preserves strict JS-free CSP
        qr_url = 'https://passport.bilibili.com/h5-app/passport/login/scan?navhide=1&qrcode_key=' + 'a1b2' * 8
        svg = qr_svg.render_svg(qr_url)
        self.assertTrue(svg.startswith('<svg ') and svg.endswith('</svg>'))
        self.assertIn('<path fill="#0f172a" d="', svg)
        self.assertNotIn('<script', svg.lower())
        with open(web.__file__, encoding='utf-8') as src:
            web_source = src.read()
        self.assertIn("default-src 'none'", web_source)
        self.assertNotIn('script-src', web_source)

        # 2. Multi-format JSON cookie import + embedded SESSDATA timestamp & 7d/28d health states
        now = int(c.jobs.time.time())
        future_exp = now + 45 * 86400
        sess_token = f'synthid%2C{future_exp}%2Csynthsig*b1'
        self.assertEqual(bilibili.sessdata_expires_at(sess_token), future_exp)

        json_export = json.dumps([
            {
                'domain': '.bilibili.com', 'hostOnly': False, 'path': '/', 'secure': True,
                'expirationDate': future_exp + 100, 'name': 'SESSDATA', 'value': sess_token,
            },
            {
                'domain': '.bilibili.com', 'hostOnly': False, 'path': '/', 'secure': False,
                'expirationDate': future_exp, 'name': 'bili_jct', 'value': 'csrf-fixture',
            },
            {
                'domain': '.bilibili.com', 'hostOnly': False, 'path': '/', 'secure': False,
                'expirationDate': future_exp, 'name': 'buvid3', 'value': 'B3-JSON-FIXTURE',
            },
            {
                'domain': '.example.com', 'hostOnly': False, 'path': '/', 'secure': True,
                'name': 'ignored_other', 'value': 'x',
            },
        ])
        parsed_json = broker.parse_cookies(json_export, 'bilibili.com')
        self.assertEqual(parsed_json['SESSDATA'], sess_token)
        self.assertEqual(parsed_json['bili_jct'], 'csrf-fixture')
        self.assertEqual(parsed_json['buvid3'], 'B3-JSON-FIXTURE')
        self.assertEqual(parsed_json['expires'], future_exp + 100)

        wrapped_export = json.dumps({'cookies': json.loads(json_export)})
        self.assertEqual(broker.parse_cookies(wrapped_export, 'bilibili.com')['SESSDATA'], sess_token)

        # Header without explicit expires still extracts embedded SESSDATA deadline
        hdr_cookies = broker.parse_cookies(f'SESSDATA={sess_token}; bili_jct=csrf-1', 'bilibili.com')
        h_fresh = bilibili.cookie_health_summary(hdr_cookies, updated=now - 2 * 86400, now=now)
        self.assertEqual((h_fresh['status'], h_fresh['expires_at'], h_fresh['cookie_count']), ('fresh', future_exp, 2))
        h_aging = bilibili.cookie_health_summary({'SESSDATA': SAMPLE}, updated=now - 10 * 86400, now=now)
        self.assertEqual((h_aging['status'], h_aging['age_days'], h_aging['expires_in_days']), ('aging', 10, 18))
        h_exp = bilibili.cookie_health_summary({'SESSDATA': SAMPLE}, updated=now - 30 * 86400, now=now)
        self.assertEqual(h_exp['status'], 'expired')
        h_auth_fail = bilibili.cookie_health_summary(hdr_cookies, updated=now, last_result='auth_required', now=now)
        self.assertEqual(h_auth_fail['status'], 'expired')

        # 3. QR Login flow (generate -> pending 86101 -> scanned 86090 -> success 0 -> auto-named VIP account)
        qr_key = '9f8e7d6c5b4a3210fedcba9876543210'
        vip_due_ms = (now + 90 * 86400) * 1000
        poll_queue = [
            {'code': 0, 'data': {'code': 86101, 'message': '未扫码'}},
            {'code': 0, 'data': {'code': 86090, 'message': '已扫码未确认'}},
            {
                'code': 0,
                'data': {
                    'code': 0,
                    'url': (
                        'https://passport.biligame.com/x/passport-login/web/crossDomain'
                        f'?DedeUserID=889900&DedeUserID__ckMd5=deadbeef&Expires=15552000'
                        f'&SESSDATA={sess_token}&bili_jct=qr_csrf_tok&gourl=https%3A%2F%2Fwww.bilibili.com'
                    ),
                },
            },
        ]
        nav_response = {
            'code': 0,
            'data': {
                'isLogin': True,
                'uname': 'OmniSena',
                'mid': 889900,
                'vipStatus': 1,
                'vip_due_date': vip_due_ms,
                'wbi_img': {
                    'img_url': 'https://i0.hdslb.com/bfs/wbi/' + 'c' * 32 + '.png',
                    'sub_url': 'https://i0.hdslb.com/bfs/wbi/' + 'd' * 32 + '.png',
                },
            },
        }
        connect = self.enterContext(patch.object(c, 'public_https'))

        def serve_qr_and_nav():
            call = connect.return_value.request.call_args
            target = call.args[1]
            path = urlsplit(target).path
            if path == '/x/passport-login/web/qrcode/generate':
                body = {'code': 0, 'data': {'url': qr_url, 'qrcode_key': qr_key}}
            elif path == '/x/passport-login/web/qrcode/poll':
                body = poll_queue.pop(0)
            elif path == '/x/web-interface/nav':
                body = nav_response
            else:
                body = {'code': 0, 'data': {'b_3': 'QR-B3-infoc', 'b_4': 'QR-B4-val'}}
            payload = json.dumps(body).encode('utf-8')
            raw = io.BytesIO(payload)
            raw.status, raw.headers = 200, {'Content-Length': str(len(payload))}
            return raw

        connect.return_value.getresponse.side_effect = serve_qr_and_nav

        dest_gen = actions.manage('bilibili-qr', {'action': 'generate', 'label': ''})
        self.assertEqual(dest_gen, 'accounts?platform=bilibili#bilibili-qr')
        page_pending = views.pools('', PLATFORM, '')
        self.assertIn('<svg ', page_pending)
        self.assertIn('Waiting for scan', page_pending)

        actions.manage('bilibili-qr', {'action': 'poll'})
        self.assertEqual(c.get_setting('bilibili_qr_session')['phase'], 'pending')

        actions.manage('bilibili-qr', {'action': 'poll'})
        self.assertEqual(c.get_setting('bilibili_qr_session')['phase'], 'scanned')
        page_scanned = views.pools('', PLATFORM, '')
        self.assertIn('Scanned — awaiting confirmation', page_scanned)

        dest_ok = actions.manage('bilibili-qr', {'action': 'poll'})
        self.assertIsNone(c.get_setting('bilibili_qr_session'))
        created_items = accounts.public_summary(self.data)[PLATFORM]['items']
        self.assertEqual(len(created_items), 1)
        created = created_items[0]
        self.assertIn(f'#account-{created["id"]}', dest_ok)
        self.assertEqual(created['label'], 'OmniSena')
        self.assertEqual(created['last_result'], 'login_verified')
        self.assertEqual(created['cookie_health']['status'], 'fresh')
        self.assertEqual(created['bili_profile']['mid'], 889900)
        self.assertTrue(created['bili_profile']['is_vip'])
        self.assertNotIn(sess_token, json.dumps(created))

        rendered_card = views.pools('', PLATFORM, '')
        self.assertIn('OmniSena', rendered_card)
        self.assertIn('UID 889900', rendered_card)
        self.assertIn('VIP', rendered_card)
        self.assertIn('Fresh', rendered_card)
        self.assertIn('Verify sign-in', rendered_card)
        self.assertNotIn(sess_token, rendered_card)
        self.assertNotIn('qr_csrf_tok', rendered_card)

        # 4. 1-click Verify sign-in (valid VIP -> login_verified; -101 -> auth_required + FormError)
        actions.manage('bilibili-verify-account', {'id': created['id']})
        usage = account_usage.by_platform(PLATFORM)[created['id']]
        self.assertGreaterEqual(usage['succeeded'], 2)

        nav_response = {'code': -101, 'data': {'isLogin': False}}
        with self.assertRaises(forms.FormError):
            actions.manage('bilibili-verify-account', {'id': created['id']})
        after_expire = accounts.public_summary(self.data)[PLATFORM]['items'][0]
        self.assertEqual(after_expire['last_result'], 'auth_required')
        self.assertEqual(after_expire['cookie_health']['status'], 'expired')
        self.assertNotIn('bili_profile', after_expire)

        # 5. In-place QR cookie refresh on existing account restores Fresh + VIP status while keeping label
        new_sess = f'refreshed%2C{future_exp + 86400}%2Cnewsig*b1'
        poll_queue.append({
            'code': 0,
            'data': {
                'code': 0,
                'url': (
                    'https://passport.bilibili.com/x/passport-login/web/crossDomain'
                    f'?DedeUserID=889900&Expires=15552000&SESSDATA={new_sess}&bili_jct=new_csrf'
                ),
            },
        })
        nav_response = {
            'code': 0,
            'data': {'isLogin': True, 'uname': 'DifferentName', 'mid': 889900, 'vipStatus': 1, 'vip_due_date': vip_due_ms},
        }
        actions.manage('bilibili-qr', {'action': 'generate', 'id': created['id']})
        actions.manage('bilibili-qr', {'action': 'poll', 'id': created['id']})
        refreshed = accounts.public_summary(self.data)[PLATFORM]['items'][0]
        self.assertEqual(refreshed['id'], created['id'])
        self.assertEqual(refreshed['label'], 'OmniSena')
        self.assertEqual(refreshed['last_result'], 'login_verified')
        self.assertEqual(refreshed['cookie_health']['status'], 'fresh')
