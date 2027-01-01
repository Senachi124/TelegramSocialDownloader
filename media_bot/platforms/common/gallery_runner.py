"""Isolated downloads; credentials stay on stdin, quota and files survive restart."""
import json
import logging
from pathlib import Path
import sys
import time
from email.utils import parsedate_to_datetime
from ... import core as c
from ...core import download_size
from . import media_format, media_preferences, video

_IMAGE_EXTENSIONS = ('.jpg','.jpeg','.png','.webp','.gif','.heic','.heif','.avif')
_RECOGNIZED_EXTENSIONS = set(video.VIDEO_DEMUXERS) | set(_IMAGE_EXTENSIONS)


def _normalize_media_extension(path, root):
    try:
        if path.parent.resolve() != root.resolve() or path.is_symlink() or not path.is_file():
            return path
        with path.open('rb') as stream:
            header = stream.read(128)
    except OSError:
        return path
    detected = media_format.sniff_extension(header, hint=path.suffix)
    if not detected or media_format.canonical_extension(path.suffix) == media_format.canonical_extension(detected):
        return path
    target_suffix = '.' + detected
    if target_suffix not in _RECOGNIZED_EXTENSIONS:
        return path
    target = path.with_suffix(target_suffix)
    if target.parent != path.parent or target.is_symlink() or target.exists():
        return path
    try:
        path.rename(target)
        return target
    except OSError:
        return path

class StopDownload(BaseException):pass

def main():
    from .. import instagram, tiktok
    p=json.load(sys.stdin);platform=p.get('platform','tiktok')
    if platform=='twitter':
        from ..twitter.runner import run
        run(p);return
    if platform in ('youtube','bilibili') or tiktok.uses_yt_dlp(p):
        from .yt_runner import run
        run(p);return
    import requests
    from gallery_dl import config,job
    adapter=instagram if platform=='instagram' else tiktok
    preferences=p.get('preferences') or {}
    single_story=(platform=='instagram' and p.get('mode')=='stories' and preferences.get('story_scope')=='single')
    root=Path(p['root']);root.mkdir(parents=True,exist_ok=True)
    result={'code':1,'retry_at':0,'auth_required':False,'files':[],
            'failure':'','http_errors':[],'cookie_used':bool(p.get('cookies')),'started':time.time(),'requests':0,'media_attempts':0,'wait_reason':''}
    preferences=media_preferences.effective(preferences,p['url'],p.get('mode','post'),platform=platform,result=result)
    options={'extractor':{'base-directory':str(root),'directory':[],
        'filename':'{media_id}.{extension}' if platform=='instagram' else '{id}_{num:02}_{file_id}.{extension}',
        'sleep':0,'sleep-request':0,
        'sleep-retries':'exp=2','retries':2,'timeout':30,
        platform:adapter.options(p['cookies'])},'output':{'progress':False}}
    config.clear()
    for key,value in options.items():config.set((),key,value)
    original=requests.adapters.HTTPAdapter.send
    def send(session,*args,**kwargs):
        result['requests']+=1
        response=original(session,*args,**kwargs)
        if response.status_code in (401,403,404,429):result['http_errors'].append(response.status_code)
        if platform=='tiktok' and '/login' in response.headers.get('Location',''):result['failure']='login_required'
        if response.status_code==429:
            value=response.headers.get('Retry-After','900')
            try:until=time.time()+float(value)
            except ValueError:
                try:until=parsedate_to_datetime(value).timestamp()
                except Exception:until=time.time()+900
            until=max(time.time()+900,until)
            if platform == 'instagram':
                from ..instagram.limits import extend_cooldown
                until, _ = extend_cooldown(until, 'http_429')
                result['instagram_limit_reason'] = 'http_429'
            else:
                c.setting(platform+'_cooldown',until)
            result.update(retry_at=until,wait_reason='platform')
            response.close();raise StopDownload()
        if response.status_code in (200,206):
            offset=0
            if response.status_code==206:
                prefix=(response.headers.get('Content-Range','').partition(' ')[2].partition('-')[0])
                if prefix.isdecimal():offset=int(prefix)
            try:download_size.declared(response.headers,offset=offset)
            except download_size.DownloadTooLarge:
                response.close();raise
            original_content=response.iter_content
            consumed=offset
            def content(*args,**kwargs):
                nonlocal consumed
                for chunk in original_content(*args,**kwargs):
                    consumed+=len(chunk)
                    try:download_size.check(consumed)
                    except download_size.DownloadTooLarge:
                        response.close();raise
                    yield chunk
            response.iter_content=content
        return response
    requests.adapters.HTTPAdapter.send=send
    class Errors(logging.Handler):
        def emit(self,record):
            message=record.getMessage().lower()
            if record.levelno>=logging.ERROR:result['error']=True
            if platform=='instagram':
                if any(x in message for x in ('authrequired','login required','loginrequired','login_required','captcha','challenge','checkpoint','feedback_required')):result['auth_required']=True
                return
            if record.levelno<logging.WARNING:return
            if any(x in message for x in ('login required','login page','login_required')):result['failure']='login_required'
            elif any(x in message for x in ('timed out','connection error','connectionerror','connection refused')):result['failure']='network_error'
            elif 'region locked' in message:result['failure']='region_restricted'
            elif any(x in message for x in ('captcha','failed to solve javascript challenge')):result['failure']='challenge'
            elif any(x in message for x in ('not available','not found','could not be found')):result['failure']='unavailable'
    handler=Errors();logging.getLogger().addHandler(handler)
    original_download=job.DownloadJob.download
    completed_transfer = None
    def download(self,url):
        nonlocal completed_transfer
        try:
            if c.reserve_media(platform,str(Path(self.pathfmt.realpath).resolve())):result['media_attempts']+=1
        except c.RateLimited as error:
            result.update(retry_at=error.until,wait_reason='quota');raise StopDownload()
        success = original_download(self,url)
        if platform == 'instagram' and success and self.pathfmt.temppath:
            completed_transfer = (Path(self.pathfmt.realpath), url)
        return success
    job.DownloadJob.download=download
    ordered=[];handle_url=job.DownloadJob.handle_url
    def handle(self,url,data):
        nonlocal completed_transfer
        position=int(data.get('num') or 1)
        total=data.get('count')
        if platform=='tiktok':
            if p.get('mode')=='stories':
                position=result.get('_story_positions',{}).get(str(data.get('id')),0)
                total=result.get('_story_count')
            elif isinstance(data.get('imagePost'),dict):total=len(data['imagePost'].get('images') or [])
        extension = '.' + str(data.get('extension', '')).lower()
        is_video = bool(data.get('video_url') or data.get('_ytdl_manifest') or extension in video.VIDEO_DEMUXERS)
        if not media_preferences.include(preferences,position,video=is_video,total=total,
                                         has_images=data.get('_preference_has_images'),
                                         image_positions=data.get('_preference_image_indices'),result=result):return
        if platform=='instagram' and is_video:
            if data.get('_ytdl_manifest'):
                # A failed manifest must not silently bypass the selected HDR variant.
                data.pop('_fallback',None)
                data.pop('_instagram_range', None)
            elif (cap:=media_preferences.quality(preferences)) and int(data.get('height') or 0)>cap:
                media_preferences.record_notice(result,'來源沒有偏好的畫質，已改為下載最接近的可用畫質。')
        if platform=='tiktok' and data.get('type')=='image' and isinstance(data.get('image'),dict):
            url_list=(data['image'].get('imageURL') or {}).get('urlList')
            fallbacks=[u for u in (url_list or ()) if isinstance(u,str) and u and u!=url]
            if fallbacks:data['_fallback']=fallbacks
            else:data.pop('_fallback',None)
        completed_transfer = None
        value=handle_url(self,url,data)
        path=Path(self.pathfmt.realpath)
        if platform in ('instagram', 'tiktok') and path.is_file() and not path.is_symlink():
            path = _normalize_media_extension(path, root)
        if path.is_file() and not path.is_symlink() and path not in ordered:
            ordered.append(path)
            if (platform == 'instagram' and is_video and not data.get('audio_url')
                    and path.suffix.lower() in video.VIDEO_DEMUXERS
                    and not video.is_playback_derivative(path)):
                from ..instagram.quality import record_selected_range
                recorded = video.file_dynamic_range(path)
                if recorded is None and completed_transfer == (path, url):
                    recorded = data.get('_instagram_range')
                record_selected_range(result, preferences, recorded)
                if data.get('_instagram_mute_notice') and video.file_has_audio(path) is False:
                    media_preferences.record_notice(result, data['_instagram_mute_notice'])
        return value
    job.DownloadJob.handle_url=handle
    restore_adapter=lambda:None
    try:
        restore_adapter=adapter.install(result,preferences)
        if single_story:
            from ..instagram.story import SingleStoryExtractor
            url=instagram.target(p['url'],'stories',single_story=True)
            source=SingleStoryExtractor.from_url(url)
        else:
            source=adapter.target(p['url'],p.get('mode','post'))
        result['code']=job.DownloadJob(source).run() or 0
        if single_story and source.unavailable:
            result.update(code=1,failure='story_unavailable')
        if result.get('error') or result['auth_required']:result['code']=1
    except download_size.DownloadTooLarge:download_size.mark(result)
    except download_size.DownloadStopped:result['code']=1
    except StopDownload:result['code']=1
    except Exception as error:
        result['code']=1;result['exception']=type(error).__name__
        if platform=='tiktok' and isinstance(error,requests.RequestException):result['failure']='network_error'
    finally:
        requests.adapters.HTTPAdapter.send=original;logging.getLogger().removeHandler(handler)
        job.DownloadJob.handle_url=handle_url
        job.DownloadJob.download=original_download
        restore_adapter()
        # Prefer this capture's selected files. A resumed directory may also
        # contain a previous representation of the same gallery item.
        files=ordered
        if not single_story and (not ordered or result['code']):
            files=[*ordered,*sorted(set(root.iterdir())-set(ordered))]
        for f in files:
            if video.is_playback_derivative(f):
                continue
            extension = f.suffix.lower()
            if f.is_file() and not f.is_symlink() and extension in _RECOGNIZED_EXTENSIONS:
                size=f.stat().st_size
                if size>download_size.limits.MAX_DOWNLOAD_BYTES:download_size.mark(result)
                else:result['files'].append({'path':str(f),'name':f.name,'size':size})
        if platform=='tiktok':
            failed=bool(result['code'] or result.get('error'))
            if p.get('mode')=='stories' and result.get('story_listing') not in ('found','empty'):
                failed=True
            if not result['files'] and not (p.get('mode')=='stories' and result.get('story_listing')=='empty'):
                failed=True
            if failed:
                result['code']=1
                if result.get('oversize'):result['failure']='too_large'
                elif 401 in result['http_errors']:result['failure']='login_required'
                elif 403 in result['http_errors'] and result['failure']!='login_required':result['failure']='forbidden'
                if not result['failure']:
                    result['failure']=('login_required' if 401 in result['http_errors'] else 'forbidden' if 403 in result['http_errors'] else 'unavailable' if 404 in result['http_errors'] else 'extractor_error' if result.get('error') else 'empty_unconfirmed')
            else:result['failure']=''
        result['finished']=time.time()
        result.pop('_story_positions',None);result.pop('_story_count',None)
        tmp=root/'result.tmp';tmp.write_text(json.dumps(result));tmp.replace(root/'result.json')

if __name__=='__main__':main()
