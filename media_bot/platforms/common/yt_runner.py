"""TikTok, YouTube and Bilibili capture with the gallery quota/result contract."""
import json
import shutil
import os
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
import time
import uuid
from email.utils import parsedate_to_datetime
from requests.cookies import create_cookie
from yt_dlp import YoutubeDL
from yt_dlp.networking.exceptions import HTTPError
from yt_dlp.networking.impersonate import ImpersonateTarget
from ...core import download_size
from .. import bilibili
from . import media_preferences, video

# Complete HTTPS media first, then HTTP, with native MP4 preferred on each transport.
TIKTOK_FORMAT = media_preferences.selector({}, direct=True, prefer_mp4=True)
QUALITY_SORT = ['res','fps','hdr','vcodec:h264','acodec:aac']

class StopCapture(BaseException):pass

def _prepare_partial(path, info):
    """Resume only a partial recorded for this format; keep other bytes intact."""
    part = path.with_name(path.name + '.part')
    marker = path.with_name(path.name + '.format.json')
    for candidate in (part, marker):
        if candidate.is_symlink() or (candidate.exists() and not candidate.is_file()):
            raise ValueError('Invalid partial state path')
    # Deliberately exclude URLs, headers and cookies from persistent state.
    fingerprint = {'version': 1, 'format': {key: info.get(key) for key in (
        'id', 'format_id', 'vcodec', 'acodec', 'ext', 'width', 'height', 'fps', 'filesize')}}
    try:
        previous = json.loads(marker.read_text())
    except (OSError, ValueError):
        previous = None
    if previous == fingerprint:
        return
    if part.exists():
        # Hardlink plus unlink preserves bytes on the same filesystem and never
        # overwrites another preservation file, even if a name already exists.
        preserved = part.with_name(part.name + '.preserved-' + uuid.uuid4().hex)
        os.link(part, preserved, follow_symlinks=False)
        part.unlink()
    temporary = marker.with_name(marker.name + '.' + uuid.uuid4().hex + '.tmp')
    try:
        with temporary.open('x', encoding='utf-8') as stream:
            os.chmod(temporary, 0o600)
            json.dump(fingerprint, stream, sort_keys=True)
        temporary.replace(marker)
    finally:
        temporary.unlink(missing_ok=True)

def _final_video(root, info, video_id, *, allow_legacy_name):
    # A retry can leave several original formats and historical playback copies
    # in the job directory. Only register the output selected by this attempt.
    def eligible(path):
        return (path.parent == root and path.stem == f'{video_id}_00_'
                and path.suffix.lower() in video.VIDEO_DEMUXERS
                and not path.is_symlink() and path.is_file())

    downloads = info.get('requested_downloads') or []
    if len(downloads) == 1 and downloads[0].get('filepath'):
        reported = Path(downloads[0]['filepath'])
        path = reported.parent.resolve() / reported.name
        return path if eligible(path) else None
    if allow_legacy_name and not downloads:
        candidates = [path for path in root.iterdir() if eligible(path)]
        if len(candidates) == 1:
            return candidates[0]
    return None


def run(payload):
    from ... import core as c
    root=Path(payload['root']).resolve();root.mkdir(parents=True,exist_ok=True)
    platform=payload.get('platform','tiktok')
    youtube=platform=='youtube'
    bili=platform=='bilibili'
    preferences=payload.get('preferences') or {}
    cookies=payload.get('cookies',{})
    session = None
    if youtube and cookies and payload.get('youtube_account'):
        from ..youtube.session import DownloadSession
        session = DownloadSession(payload['youtube_account'], cookies)
    video_id=None
    stream_bytes={}
    reserved=False
    allow_cdn_failover=False
    bili_risk={'cookies': bilibili.cached_risk_cookies() if bili else None}
    result={'engine':'yt-dlp','code':1,'retry_at':0,'auth_required':False,
            'files':[],'failure':'','http_errors':[],'cookie_used':bool(cookies),
            'started':time.time(),'requests':0,'media_attempts':0,'sleep_seconds':0,'wait_reason':''}
    def record_http(response):
        code=response.status
        if code in (401,403,404,412,429):result['http_errors'].append(code)
        if bili and code==403 and bilibili._origin(urlsplit(response.url))=='media':
            if allow_cdn_failover:
                response.close()
                return
            result['failure']='forbidden'
            response.close()
            raise StopCapture()
        if code==429 or (bili and code==412):
            value=response.headers.get('Retry-After','900')
            if youtube:
                from ..youtube.maintenance import extend_cooldown
                until = extend_cooldown(value)
            else:
                try:until=time.time()+float(value)
                except (ValueError,TypeError):
                    try:until=parsedate_to_datetime(value).timestamp()
                    except Exception:until=time.time()+900
                until=max(time.time()+900,until)
                c.setting(platform+'_cooldown',until)
            result.update(retry_at=until,wait_reason='platform')
            response.close();raise StopCapture()
    def classify(message):
        message=message.lower()
        if bili and any(word in message for word in ('preview','试看','試看','supporter-only')):
            result['failure']='unsupported_video'
            raise StopCapture()
        if youtube and any(s in message for s in ('not a bot', 'not a robot')):result['failure']='bot_verification'
        elif any(s in message for s in ('login required','log in','login for access','sign in')):result['failure']='login_required'
        elif '403' in message:result['failure']='forbidden'
        elif any(s in message for s in ('captcha','challenge')):result['failure']='challenge'
        elif any(s in message for s in ('timed out','connection error','unable to download webpage')):result['failure']='network_error'
        elif any(s in message for s in ('not available','not found','video unavailable','private video')):result['failure']='unavailable'
    class Logger:
        def debug(self,message):pass
        def warning(self,message):classify(message)
        def error(self,message):result['error']=True;classify(message)
    class Downloader(YoutubeDL):
        def process_info(self,info):
            stream_bytes.clear()
            streams=info.get('requested_formats') or [info]
            if (youtube or bili) and preferences.get('prefer_hdr',True) and not any(f.get('dynamic_range') not in (None,'SDR') for f in streams if f.get('vcodec')!='none'):
                media_preferences.record_notice(result,'所選下載版本沒有可識別的 HDR 標記。')
            height=bilibili.resolution(info) if bili else int(info.get('height') or 0)
            if (cap:=media_preferences.quality(preferences)) and height>cap:
                media_preferences.record_notice(result,'來源沒有偏好的畫質，已改為下載最接近的可用畫質。')
            # Only exact declared sizes reject up front, never bitrate estimates.
            download_size.check(sum(float(f.get('filesize') or 0) for f in streams))
            return super().process_info(info)
        def urlopen(self,request):
            result['requests']+=1
            try:
                if bili:
                    response=(bilibili.open_request(request,cookies,risk_cookies=bili_risk['cookies'])
                              if bili_risk['cookies'] is not None
                              else bilibili.open_request(request,cookies))
                else:
                    response=super().urlopen(request)
            except HTTPError as error:
                record_http(error.response);raise
            record_http(response)
            if session is not None:
                session.observe(request, response)
            try:download_size.declared(response.headers)
            except download_size.DownloadTooLarge:
                response.close();raise
            return response
        def dl(self,name,info,subtitle=False,test=False):
            nonlocal reserved, allow_cdn_failover
            download_size.check(info.get('filesize'))
            path=Path(name).resolve()
            if not path.is_relative_to(root) or Path(name).is_symlink():raise ValueError('Invalid output path')
            # Keep the old gallery filename so completed files can resume/skip.
            if not path.is_file():
                try:
                    # Split audio/video share a single reservation, even on long transfers.
                    item=str(root/video_id) if youtube or bili else str(path)
                    if not (bili and reserved):
                        if c.reserve_media(platform,item):result['media_attempts']+=1
                        reserved=True
                except c.RateLimited as error:
                    result.update(retry_at=error.until,wait_reason='quota');raise StopCapture()
                _prepare_partial(path, info)
            backups = ([u for u in (info.get('backup_urls') or ()) if bilibili.is_media_url(u)]
                       if bili and isinstance(info.get('url'), str) else [])
            part_path = path.with_name(path.name + '.part')
            if backups and not (part_path.exists() and part_path.stat().st_size > 0):
                candidates = [info['url'], *[u for u in backups if u != info['url']]]
                value = False
                for idx, candidate in enumerate(candidates):
                    is_last = idx == len(candidates) - 1
                    allow_cdn_failover = not is_last
                    try:
                        trial_info = info if idx == 0 else {**info, 'url': candidate}
                        value = super().dl(name, trial_info, subtitle, test)
                    except Exception:
                        allow_cdn_failover = False
                        if is_last or (part_path.exists() and part_path.stat().st_size > 0):
                            raise
                        part_path.unlink(missing_ok=True)
                        result.pop('error', None)
                        continue
                    finally:
                        allow_cdn_failover = False
                    if value and path.is_file():
                        result.pop('error', None)
                        break
                    if is_last or (part_path.exists() and part_path.stat().st_size > 0):
                        break
                    part_path.unlink(missing_ok=True)
                    result.pop('error', None)
            else:
                value=super().dl(name,info,subtitle,test)
            if path.is_file():
                size=path.stat().st_size
                download_size.check(size)
                if bili:
                    stream_bytes[str(path)]=size
                    download_size.check(sum(stream_bytes.values()))
            return value
    def progress(data):
        if data.get('status') not in ('downloading','finished'):return
        name=data.get('filename') or data.get('tmpfilename')
        count=data.get('downloaded_bytes') or 0
        download_size.check(data.get('total_bytes'))
        download_size.check(count)
        if name:
            stream_bytes[name]=max(count,stream_bytes.get(name,0))
            if youtube or bili:download_size.check(sum(stream_bytes.values()))
    params={'logger':Logger(),'quiet':True,'noprogress':True,'noplaylist':True,
            'socket_timeout':30,'retries':2,'extractor_retries':2,
            'format':media_preferences.selector(preferences,direct=True,prefer_mp4=True),
            'format_sort':media_preferences.sort(preferences),'format_sort_force':True,'progress_hooks':[progress],
            'outtmpl':str(root/'%(id)s_00_.%(ext)s'),'overwrites':False,
            'cachedir':False,'usenetrc':False,'cookiefile':None}
    def reject_live(info, *, incomplete):
        if info.get('is_live') or info.get('live_status') in ('is_live','is_upcoming','post_live'):
            result['failure']='live_unsupported'
            return 'Live broadcast not supported'
        return None
    if youtube or bili:
        # Use native MP4 video and AAC audio when the provider offers them.
        params.update(format=media_preferences.selector(preferences,merge=bool(shutil.which('ffmpeg')),prefer_mp4=True),
                      match_filter=reject_live)
        if bili:
            params.update(format=bilibili.selector(preferences,bool(shutil.which('ffmpeg'))),
                          http_chunk_size=4 * 1024 * 1024)
    else:
        params['impersonate']=ImpersonateTarget.from_str('chrome')
    try:
        url=payload['url']
        if bili:
            url=c.validate_url(url)
            if c.classify(url)!=('bilibili','post') or payload.get('mode','post')!='post':
                raise bilibili.UnsupportedVideo()
            parts=urlsplit(url)
            requested=parts.path.rsplit('/',1)[1]
            page=int(parse_qs(parts.query).get('p',['1'])[0])
            result['login_verified']=False
            if not isinstance(cookies,dict) or (not cookies and (payload.get('account_id') or payload.get('account_revision') is not None)):
                raise bilibili.LoginExpired()
        elif youtube:
            url=c.validate_url(url)
            if c.classify(url)!=('youtube','post'):raise ValueError('Invalid YouTube URL')
            video_id=url.rsplit('=',1)[1]
        with Downloader(params) as downloader:
            if bili:
                if cookies:
                    try:
                        bilibili.verify_login(downloader,cookies)
                    except bilibili.LoginExpired:
                        raise
                    except Exception:
                        result['failure']='network_error'
                        raise StopCapture()
                    result['login_verified']=True
                downloader.add_info_extractor(
                    bilibili.extractor(result['login_verified'],page,cookies=cookies,risk_state=bili_risk)
                )
                raw=downloader.extract_info(url,download=False,process=False,ie_key='BiliBili')
                video_id=bilibili.validate_info(raw,requested,page)
                bilibili.mark_resolution(raw['formats'])
                duration=float(raw['duration'])
                if result.get('error'):raise bilibili.UnsupportedVideo()
                info=downloader.process_ie_result(raw,download=True)
                if bilibili.validate_info(info,requested,page)!=video_id:
                    raise bilibili.UnsupportedVideo()
            elif youtube and cookies:
                from ..youtube.cookies import load_into
                try:load_into(downloader.cookiejar,cookies)
                except ValueError:
                    result.update(failure='login_required',auth_required=True)
                    raise
            elif not youtube:
                for key,value in cookies.items():
                    downloader.cookiejar.set_cookie(create_cookie(key,value,domain='.tiktok.com'))
            if not bili:
                info=downloader.extract_info(url,download=True,ie_key='Youtube' if youtube else 'TikTok')
            result['code']=int(not info or bool(result.get('error')) or (youtube and info.get('id')!=video_id)
                               or result['failure']=='live_unsupported')
            if not result['code']:
                path = _final_video(root, info, info.get('id'), allow_legacy_name=not (youtube or bili))
                if path is not None:
                    size = path.stat().st_size
                    download_size.check(size)
                    if size:
                        if bili:
                            if not bilibili.complete(path,duration):
                                raise bilibili.UnsupportedVideo()
                            mode='已驗證登入' if result['login_verified'] else '匿名下載'
                            result['selected_format']=bilibili.selected_format(info)
                            details=bilibili.format_details(result['selected_format'])
                            notice='Bilibili '+mode+(' · '+details if details else '')
                            if result['login_verified']:
                                notice+='。登入只確認會話有效，並不保證大會員權限或所有畫質。'
                            else:
                                notice+='。只限本次匿名可用的格式。'
                            media_preferences.record_notice(result,notice)
                        result['files'].append({'path':str(path),'name':path.name,'size':size})
    except bilibili.LoginExpired:result.update(failure='login_required',auth_required=True)
    except bilibili.UnsupportedVideo:result['failure']='unsupported_video'
    except download_size.DownloadTooLarge:download_size.mark(result)
    except StopCapture:pass
    except Exception as error:
        result['exception']=type(error).__name__
        if not result['failure']:result['failure']='extractor_error'
    finally:
        if not result['files']:result['code']=1
        if result['code']:
            if result.get('oversize'):result['failure']='too_large'
            elif not (bili and result['failure'] in ('network_error','login_required','unsupported_video')):
                if 401 in result['http_errors']:result['failure']='login_required'
                elif 403 in result['http_errors']:result['failure']='forbidden'
                elif not result['failure']:result['failure']='extractor_error'
            if bili and result.get('login_verified') and result['failure']=='login_required':
                result['failure']='forbidden'
        else:
            result['failure']=''
            if session is not None:
                revision = session.save_if_verified()
                if revision is not None:
                    result['youtube_updated_revision'] = revision
        if youtube and cookies and result['failure']=='login_required':result['auth_required']=True
        result['finished']=time.time()
        temp=root/'result.tmp';temp.write_text(json.dumps(result));temp.replace(root/'result.json')
    return result


def youtube_failure_message(reason):
    return {
        'login_required':'YouTube 要求登入；請管理員在 YouTube 帳號池匯入或更新 Cookie，並確認帳號有觀看權限。',
        'bot_verification':'YouTube 要求確認不是機械人；請管理員在 YouTube 帳號池匯入或更新 Cookie。仍可能受伺服器網路限制。',
        'forbidden':'YouTube 拒絕存取（HTTP 403）；請稍後重試或確認影片可公開觀看。',
        'live_unsupported':'暫不支援正在直播、未開始或仍在處理的影片。',
        'network_error':'連線 YouTube 失敗或逾時，請稍後重試。',
        'unavailable':'YouTube 回報影片不可用，請確認連結及觀看權限。',
        'conversion_failed':'影片預覽轉換失敗，原檔已保留；請管理員檢查 FFmpeg／ffprobe、libx265 及可用空間。',
        'too_large':'下載超過 2000 MB，已取消並保留未完成資料供管理員檢查。',
    }.get(reason,'YouTube 下載失敗；請確認影片可公開觀看，或請管理員檢查 yt-dlp 及 Deno。')
