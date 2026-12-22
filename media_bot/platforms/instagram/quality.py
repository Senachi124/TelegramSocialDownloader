"""Select Instagram quality/HDR from provided variants and standard DASH metadata.

No guessed HDR from codec or bit depth. DASH transfers keep metering, limits and
credential isolation; FFmpeg only merges streams, never tone-maps or encodes.
"""
import copy
from pathlib import Path
import re
import shutil
import time
from urllib.parse import urlsplit
from xml.etree import ElementTree as ET
from ...core import download_size
from ..common import media_preferences


# Explicit transfer characteristics in ISO/IEC 23091-2 (CICP). An absent
# transfer is unknown, even when the codec profile supports ten-bit video.
_TRANSFERS = {'01': 'SDR', '06': 'SDR', '13': 'SDR', '16': 'HDR10', '18': 'HLG'}
_VP9 = re.compile(r'vp09(?:\.[0-9]{2}){5}\.([0-9]{2})(?:\.[0-9]{2}){2}', re.I)
_AV1 = re.compile(r'av01\.[0-2]\.[0-9]{2}[MH]\.(?:08|10|12)\.[01]\.[01]{2}[0-3]'
                  r'\.[0-9]{2}\.([0-9]{2})\.[0-9]{2}\.[01]', re.I)


def codec_range(codec):
    for name in str(codec or '').split(','):
        name = name.strip()
        match = _VP9.fullmatch(name) or _AV1.fullmatch(name)
        if match:
            return _TRANSFERS.get(match[1])
        if re.fullmatch(r'(?:dvhe|dvh1)\.[0-9]{2}\.[0-9]{2}', name, re.I):
            return 'DV'
    return None


def dynamic_range(item):
    value = str(item.get('dynamic_range') or '').upper()
    if value in ('SDR', 'HDR', 'HDR10', 'HDR10+', 'HLG', 'DV'):
        return value
    if type(item.get('is_hdr')) is bool:
        return 'HDR' if item['is_hdr'] else 'SDR'
    return codec_range(item.get('video_codec') or item.get('vcodec') or item.get('codecs'))


def source_mute_notice(item):
    """Classify the provider's per-video music policy without displaying upstream text."""
    if item.get('has_audio') is not False:
        return None
    info = item.get('clips_metadata')
    for key in ('music_info', 'music_consumption_info'):
        if not isinstance(info, dict):
            return None
        info = info.get(key)
    if not isinstance(info, dict) or info.get('should_mute_audio') is not True:
        return None
    reason = info.get('should_mute_audio_reason')
    if reason == "This music can't be played due to recent licensing changes with the rights holder.":
        return 'Instagram 因音樂授權異動而將這支影片靜音。'
    return 'Instagram 已將這支影片的配樂靜音。'


def record_selected_range(result, preferences, value):
    hdr = value not in (None, 'SDR')
    result['hdr_selected'] = bool(result.get('hdr_selected') or hdr)
    result['hdr_available'] = bool(result.get('hdr_available') or hdr)
    if preferences.get('prefer_hdr', True):
        label = {'HLG': 'HDR（HLG）', 'HDR10': 'HDR（PQ）', 'DV': 'HDR（Dolby Vision）'}.get(value, value)
        notice = (f'此次下載的影片標示為 {label}。' if label
                  else '無法確認此次下載影片的 HDR 或 SDR 色彩標記。')
        media_preferences.record_notice(result, notice)


def rank(item, preferences):
    value = dynamic_range(item)
    prefer = (preferences or {}).get('prefer_hdr', True)
    # An unknown direct rendition remains an SDR fallback ahead of confirmed HDR.
    if prefer:
        range_order = int(value not in (None, 'SDR'))
    else:
        range_order = 2 if value == 'SDR' else int(value is None)
    width = int(item.get('width') or 0)
    height = int(item.get('height') or 0)
    return (range_order, media_preferences.native_mp4_variant(item), min(width, height),
            width * height, float(item.get('fps') or 0),
            float(item.get('bitrate') or item.get('bandwidth') or 0))


def prepare_post(post,preferences):
    post=copy.deepcopy(post)
    items=post.get('items') or post.get('carousel_media') or [post]
    ceiling=media_preferences.quality(preferences)
    for item in items:
        images=(item.get('image_versions2') or {}).get('candidates')
        if images:
            def image_rank(variant):
                hdr=dynamic_range(variant) not in (None,'SDR')
                preferred=hdr if (preferences or {}).get('prefer_hdr',True) else not hdr
                return preferred,int(variant.get('width') or 0)*int(variant.get('height') or 0)
            images.sort(key=image_rank,reverse=True)
        videos=item.get('video_versions')
        if videos:
            eligible=[v for v in videos if not ceiling or int(v.get('height') or 0)<=ceiling]
            # Preferences never substitute a video's cover for the video. If no
            # rendition fits, choose the closest available height above the cap.
            if not eligible:
                nearest=min(int(v.get('height') or 0) for v in videos)
                eligible=[v for v in videos if int(v.get('height') or 0)==nearest]
            item['video_versions']=sorted(eligible or videos,key=lambda v:rank(v,preferences))
    return post


def annotate_manifest_formats(root,formats):
    """CICP transfer 16=PQ, 18=HLG. Inherit adaptation-set declarations."""
    def transfer(node):
        for child in node:
            if child.tag.rsplit('}', 1)[-1] in ('EssentialProperty', 'SupplementalProperty'):
                if child.get('schemeIdUri') == 'urn:mpeg:mpegB:cicp:TransferCharacteristics':
                    return _TRANSFERS.get(child.get('value', '').strip().zfill(2))
        return None

    by_id = {}
    for adaptation in root.iter():
        if adaptation.tag.rsplit('}', 1)[-1] != 'AdaptationSet':
            continue
        inherited = transfer(adaptation) or codec_range(adaptation.get('codecs'))
        for representation in adaptation:
            ident = representation.get('id')
            if not ident or representation.tag.rsplit('}', 1)[-1] != 'Representation':
                continue
            value = (transfer(representation) or codec_range(representation.get('codecs'))
                     or inherited)
            by_id['dash-' + ident] = (value, representation.get('FBContentLength', ''))

    for fmt in formats:
        key = str(fmt.get('format_id', ''))
        value, size = by_id.get(key, by_id.get('dash-' + key, (None, '')))
        if fmt.get('vcodec') != 'none':
            # yt-dlp infers HDR from a profile and later defaults unknown to SDR.
            # Preserve our own evidence through format selection for the receipt.
            fmt['_instagram_range'] = fmt['dynamic_range'] = value
        if size.isdecimal():
            fmt['filesize'] = int(size)
    return formats


def cdn_url(url):
    try:
        parsed = urlsplit(url)
        return (parsed.scheme == 'https' and not parsed.username and not parsed.password
                and parsed.port in (None, 443)
                and (parsed.hostname or '').endswith(('.cdninstagram.com', '.fbcdn.net')))
    except (TypeError, ValueError):
        return False


def install(result,preferences=None):
    from gallery_dl import config
    from gallery_dl.extractor.instagram import InstagramExtractor
    from gallery_dl.downloader.ytdl import YoutubeDLDownloader
    from yt_dlp import YoutubeDL
    from yt_dlp.networking.exceptions import HTTPError
    preferences=preferences or {}
    old_parse=InstagramExtractor._parse_post
    old_extract=YoutubeDLDownloader._extract_manifest
    old_download=YoutubeDLDownloader._download_video
    old_open=YoutubeDL.urlopen
    old_dl=YoutubeDL.dl
    config_keys=[(('extractor','instagram'),'videos'),(('downloader','ytdl'),'forward-cookies'),
                 (('downloader','ytdl'),'raw-options')]
    old_config=[(path,key,config.get(path,key)) for path,key in config_keys]
    active={}
    def progress(info):
        if info.get('status') not in ('downloading','finished'):return
        count=info.get('downloaded_bytes') or 0
        download_size.check(count);download_size.check(info.get('total_bytes'))
        key=info.get('filename') or info.get('tmpfilename')
        if key:
            active[key]=max(count,active.get(key,0))
            download_size.check(sum(active.values()))
    def parse(extractor,post):
        prepared=prepare_post(post,preferences)
        value=old_parse(extractor,prepared)
        files=value.get('_files',[])
        has_images=any(not f.get('video_url') and not f.get('audio_url') for f in files)
        image_positions=[f['num'] for f in files if not f.get('video_url') and not f.get('audio_url')]
        items = prepared.get('items') or prepared.get('carousel_media') or [prepared]
        direct = {}
        for item in items:
            versions = item.get('video_versions') or []
            if versions:
                variant = versions[-1]
                if item.get('has_audio') is False:
                    variant = {**variant, 'acodec': 'none'}
                direct[str(item.get('pk'))] = variant, source_mute_notice(item)
                if any(dynamic_range(v) not in (None, 'SDR') for v in versions):
                    result['hdr_available'] = True
        for file in files:
            file['_preference_has_images'] = has_images
            file['_preference_image_indices'] = image_positions
            variant, mute_notice = direct.get(str(file.get('media_id')), (None, None))
            if variant and file.get('video_url') == variant.get('url'):
                file['_instagram_range'] = dynamic_range(variant)
                if mute_notice:
                    file['_instagram_mute_notice'] = mute_notice
                if file.get('_ytdl_manifest_data'):
                    file['_instagram_direct_variant'] = variant
        return value
    def extract(downloader,ydl,url,data):
        if data.get('_ytdl_manifest')!='dash':return old_extract(downloader,ydl,url,data)
        text=data.get('_ytdl_manifest_data')
        if not isinstance(text,str) or len(text)>8*1024**2 or '<!DOCTYPE' in text.upper() or '<!ENTITY' in text.upper():
            raise ValueError('Instagram DASH metadata invalid')
        root=ET.fromstring(text)
        generic=ydl.get_info_extractor('Generic')
        formats,subtitles=generic._parse_mpd_formats_and_subtitles(root,mpd_id='dash')
        annotate_manifest_formats(root,formats)
        direct = data.get('_instagram_direct_variant')
        if direct and direct.get('url') == data.get('video_url'):
            direct_range = dynamic_range(direct)
            # Some Reels expose separate video tracks but keep audio only in the
            # progressive MP4. Include that file before falling back to silent DASH.
            dash_has_audio = any(f.get('acodec') not in (None, 'none') for f in formats)
            if cdn_url(direct['url']) and (direct_range or not dash_has_audio):
                formats.append(dict(format_id='progressive', url=direct['url'], protocol='https', ext='mp4',
                                    width=direct.get('width'), height=direct.get('height'),
                                    vcodec=direct.get('video_codec') or direct.get('vcodec'),
                                    acodec=direct.get('acodec') or direct.get('audio_codec'),
                                    dynamic_range=direct_range, _instagram_range=direct_range))
        if any(f.get('_instagram_range') not in (None, 'SDR') for f in formats):
            result['hdr_available'] = True
        info=ydl.process_ie_result({'id':str(data.get('media_id') or 'instagram'),
            'title':'Instagram','extractor':'','formats':formats,'subtitles':subtitles},download=False)
        chosen=info.get('requested_formats') or [info]
        if (cap:=media_preferences.quality(preferences)) and int(info.get('height') or 0)>cap:
            media_preferences.record_notice(result,'來源沒有偏好的畫質，已改為下載最接近的可用畫質。')
        data['_instagram_range'] = next((f.get('_instagram_range') for f in chosen if f.get('vcodec') != 'none'), None)
        return info
    def download(downloader,ydl,pathfmt,info):
        active.clear()
        download_size.check(sum(float(f.get('filesize') or 0) for f in (info.get('requested_formats') or [info])))
        result_value=old_download(downloader,ydl,pathfmt,info)
        from pathlib import Path
        output=Path(pathfmt.temppath or pathfmt.realpath)
        if output.is_file():download_size.check(output.stat().st_size)
        return result_value
    def urlopen(ydl,request):
        url=request if isinstance(request,str) else getattr(request,'url',None) or request.get_full_url()
        if not cdn_url(url):
            raise ValueError('Instagram DASH media host invalid')
        result['requests']+=1
        try:response=old_open(ydl,request)
        except HTTPError as error:
            response=error.response
            if response.status==429:
                from .limits import extend_cooldown
                until, _ = extend_cooldown(time.time()+900, 'http_429')
                result.update(retry_at=until, wait_reason='platform', instagram_limit_reason='http_429')
                response.close()
                raise download_size.DownloadStopped() from None
            raise
        try:download_size.declared(response.headers)
        except download_size.DownloadTooLarge:
            response.close();raise
        return response
    def transfer(ydl,name,info,subtitle=False,test=False):
        from ..common.yt_runner import _prepare_partial
        path=Path(name).resolve()
        base=Path(config.get(('extractor',),'base-directory') or '.').resolve()
        if not path.is_relative_to(base) or Path(name).is_symlink():raise ValueError('Invalid Instagram output path')
        download_size.check(info.get('filesize'))
        if not path.is_file():_prepare_partial(path,info)
        value=old_dl(ydl,name,info,subtitle,test)
        if path.is_file():download_size.check(path.stat().st_size)
        return value
    if shutil.which('ffmpeg'):
        config.set(('extractor','instagram'),'videos',True)
        config.set(('downloader','ytdl'),'forward-cookies',False)
        config.set(('downloader','ytdl'),'raw-options',dict(
            format=media_preferences.selector(preferences,prefer_mp4=True,instagram=True),format_sort=media_preferences.sort(preferences),
            format_sort_force=True,progress_hooks=[progress],cachedir=False,cookiefile=None,usenetrc=False,
            skip_unavailable_fragments=False))
    InstagramExtractor._parse_post=parse
    YoutubeDLDownloader._extract_manifest=extract
    YoutubeDLDownloader._download_video=download
    YoutubeDL.urlopen=urlopen
    YoutubeDL.dl=transfer
    def restore():
        InstagramExtractor._parse_post=old_parse
        YoutubeDLDownloader._extract_manifest=old_extract
        YoutubeDLDownloader._download_video=old_download
        YoutubeDL.urlopen=old_open
        YoutubeDL.dl=old_dl
        for path,key,value in old_config:
            if value is None:config.unset(path,key)
            else:config.set(path,key,value)
    return restore
