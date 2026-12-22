"""Bilibili yt-dlp extractor customization, WBI API-direct fetch, and format selection."""
import json
import math
import re
import time
from urllib.parse import parse_qs, urlencode, urlsplit

from ..common import media_preferences, video
from . import client
from .client import (
    BV, CDN_SUFFIXES, COOKIE_ERROR, LoginExpired, UnsupportedVideo, VIDEO, WBI_VIEW,
)

def _preview(info):
    return (any(info.get(key) for key in ('is_preview', 'isPreview', 'preview', 'is_trial', 'is_trailer'))
            or info.get('play_video_type') in ('preview', 'PLAY_PREVIEW')
            or any('试看' in str(s) or '試看' in str(s) for s in info.get('accept_description') or ()))


class _FallbackToWebpage(Exception):
    pass


def extractor(verified, page, *, cookies=None, risk_state=None):
    from yt_dlp.extractor.bilibili import BiliBiliIE as Base
    from yt_dlp.networking.exceptions import TransportError
    from yt_dlp.utils import ExtractorError

    class BiliBiliIE(Base):
        # Keep the pinned extractor key and archive ID namespace.
        @property
        def is_logged_in(self):
            return verified

        def _get_wbi_key(self, video_id):
            cached, ts = client.cached_wbi_key()
            if cached:
                self._wbi_key_cache.update({'key': cached, 'ts': ts})
                return cached
            key = super()._get_wbi_key(video_id)
            if isinstance(key, str) and len(key) == 32:
                client._save_client_state({'wbi_key': key, 'wbi_ts': time.time()})
            return key

        def _extract_via_wbi_api(self, url):
            parts = urlsplit(url)
            match = VIDEO.fullmatch(parts.path)
            if not match:
                raise _FallbackToWebpage()
            requested = match[1]
            query = {'bvid': requested} if requested.startswith('BV') else {'aid': requested[2:]}
            headers = {'Referer': url, 'Origin': 'https://www.bilibili.com'}
            try:
                signed = self._sign_wbi(dict(query), requested)
                view_raw = self._download_json(
                    WBI_VIEW, requested, query=signed, headers=headers,
                    note='Downloading video metadata via WBI API',
                )
            except (KeyError, TransportError, ExtractorError):
                raise _FallbackToWebpage() from None
            if not isinstance(view_raw, dict):
                raise _FallbackToWebpage()
            code = view_raw.get('code')
            if code == -101:
                raise LoginExpired(COOKIE_ERROR)
            if code in (-404, -403, -400, 62002, 6002003, 62004):
                raise UnsupportedVideo()
            if code != 0 or not isinstance(view_raw.get('data'), dict):
                raise _FallbackToWebpage()

            video = view_raw['data']
            bvid = video.get('bvid')
            if not isinstance(bvid, str) or not re.fullmatch(BV, bvid):
                raise UnsupportedVideo()
            if (video.get('is_upower_exclusive') or (video.get('rights') or {}).get('is_stein_gate')
                    or video.get('redirect_url') or _preview(video)):
                raise UnsupportedVideo()

            pages = video.get('pages') or []
            if pages:
                if len(pages) < page or not pages[page - 1].get('cid') or pages[page - 1].get('page') != page:
                    raise UnsupportedVideo()
                self.page_duration = pages[page - 1].get('duration')
                self.page_cid = cid = pages[page - 1]['cid']
                is_anthology = len(pages) > 1
                part_title = str(pages[page - 1].get('part') or '')
            else:
                if page > 1 or not video.get('cid'):
                    raise UnsupportedVideo()
                self.page_duration = video.get('duration')
                self.page_cid = cid = video['cid']
                is_anthology = False
                part_title = ''

            play_query = {'try_look': 1} if not self.is_logged_in else None
            play_info = self._download_playinfo(bvid, cid, headers=headers, query=play_query, fatal=True)
            formats = self.extract_formats(play_info)
            if not play_info.get('dash') and formats:
                seen_qns = {fmt.get('quality') for fmt in formats if fmt.get('quality') is not None}
                for qn in play_info.get('accept_quality') or ():
                    if isinstance(qn, int) and qn not in seen_qns:
                        extra = self._download_playinfo(bvid, cid, headers=headers, query={'qn': qn}, fatal=False)
                        if extra:
                            for fmt in self.extract_formats(extra):
                                if fmt.get('quality') not in seen_qns:
                                    formats.append(fmt)
                                    seen_qns.add(fmt.get('quality'))
                non_frag = [fmt for fmt in formats if not fmt.get('fragments')]
                if non_frag:
                    formats = non_frag

            explicit_p = parse_qs(parts.query).get('p', [None])[-1]
            part_id = int(explicit_p) if explicit_p and explicit_p.isdigit() else (1 if is_anthology else None)
            title = str(video.get('title') or bvid)
            if is_anthology:
                title += f' p{(part_id or 1):02d} {part_title}'
            aid = video.get('aid')
            timelength = play_info.get('timelength')
            duration = (timelength / 1000.0 if isinstance(timelength, (int, float)) and timelength > 0
                        else float(self.page_duration or video.get('duration') or 0))
            owner = video.get('owner') if isinstance(video.get('owner'), dict) else {}
            return {
                'id': f'{bvid}_p{part_id}' if part_id else bvid,
                '_old_archive_ids': [f'bilibili {aid}_part{part_id or 1}'] if aid is not None else None,
                'title': title,
                'description': video.get('desc') if isinstance(video.get('desc'), str) else None,
                'uploader': owner.get('name') if isinstance(owner.get('name'), str) else None,
                'uploader_id': str(owner['mid']) if owner.get('mid') else None,
                'timestamp': video.get('pubdate') if isinstance(video.get('pubdate'), int) else None,
                'duration': duration,
                'formats': formats,
                'http_headers': {'Referer': url},
            }

        def _real_extract(self, url):
            if isinstance(risk_state, dict):
                risk_state['cookies'] = client.ensure_risk_cookies(user_cookies=cookies)
            cached, ts = client.cached_wbi_key()
            if cached:
                self._wbi_key_cache.update({'key': cached, 'ts': ts})
            try:
                return self._extract_via_wbi_api(url)
            except _FallbackToWebpage:
                return super()._real_extract(url)

        def _search_json(self, start_pattern, string, name, *args, **kwargs):
            data = super()._search_json(start_pattern, string, name, *args, **kwargs)
            if name == 'initial state' and data and data.get('videoData'):
                video = data['videoData']
                pages = video.get('pages') or []
                if (video.get('is_upower_exclusive') or (video.get('rights') or {}).get('is_stein_gate')
                        or video.get('redirect_url') or _preview(video)):
                    raise UnsupportedVideo()
                if page > 1 or pages:
                    if len(pages) < page or not pages[page - 1].get('cid') or pages[page - 1].get('page') != page:
                        raise UnsupportedVideo()
                    self.page_duration = pages[page - 1].get('duration')
                    self.page_cid = pages[page - 1]['cid']
                    self.require_play_api = video.get('cid') != self.page_cid
            if name == 'play info' and getattr(self, 'require_play_api', False):
                # A page may embed a different part. Fetch only the selected CID.
                return None
            return data

        def _download_playinfo(self, bvid, cid, headers=None, query=None, fatal=True):
            if not cid or cid != getattr(self, 'page_cid', cid):
                raise UnsupportedVideo()
            merged = {'fnver': 0, 'fourk': 1, **(query or {})}
            if self.is_logged_in and 'qn' not in merged:
                merged['qn'] = 127
            return super()._download_playinfo(bvid, cid, headers=headers, query=merged, fatal=fatal)

        def extract_formats(self, play_info):
            if (not play_info or _preview(play_info) or
                    (play_info.get('cid') and play_info['cid'] != getattr(self, 'page_cid', play_info['cid']))):
                raise UnsupportedVideo()
            duration = getattr(self, 'page_duration', None)
            if duration and (play_info.get('timelength') or 0) < (duration - 2) * 1000:
                raise UnsupportedVideo()
            normalized, backup_map = _normalize_play_info(play_info)
            formats = super().extract_formats(normalized)
            for fmt in formats:
                backups = backup_map.get(fmt.get('url'))
                if backups:
                    fmt['backup_urls'] = list(backups)
            return formats

    return BiliBiliIE()


def _rewrite_stream_entry(entry, backup_map, *, durl=False):
    if not isinstance(entry, dict):
        return entry
    primary = entry.get('url') if durl else (entry.get('baseUrl') or entry.get('base_url') or entry.get('url'))
    backups = entry.get('backup_url') if durl else (entry.get('backupUrl') or entry.get('backup_url') or ())
    urls = client.ordered_media_urls(primary, backups)
    if not urls:
        return entry
    updated = dict(entry)
    best = urls[0]
    if durl:
        updated['url'] = best
    else:
        updated['baseUrl'] = best
        if 'base_url' in updated:
            updated['base_url'] = best
        if 'url' in updated:
            updated['url'] = best
    if len(urls) > 1:
        existing = backup_map.setdefault(best, [])
        for alt in urls[1:]:
            if alt not in existing:
                existing.append(alt)
    return updated


def _normalize_play_info(play_info):
    """Promote official UPOS/Akamai backupUrl mirrors ahead of MCDN/PCDN baseUrl entries."""
    if not isinstance(play_info, dict):
        return play_info, {}
    backup_map = {}
    normalized = dict(play_info)
    dash = play_info.get('dash')
    if isinstance(dash, dict):
        new_dash = dict(dash)
        for field in ('video', 'audio'):
            if isinstance(dash.get(field), list):
                new_dash[field] = [_rewrite_stream_entry(item, backup_map) for item in dash[field]]
        dolby = dash.get('dolby')
        if isinstance(dolby, dict) and isinstance(dolby.get('audio'), list):
            new_dash['dolby'] = {**dolby, 'audio': [_rewrite_stream_entry(item, backup_map) for item in dolby['audio']]}
        flac = dash.get('flac')
        if isinstance(flac, dict) and isinstance(flac.get('audio'), dict):
            new_dash['flac'] = {**flac, 'audio': _rewrite_stream_entry(flac['audio'], backup_map)}
        normalized['dash'] = new_dash
    if isinstance(play_info.get('durl'), list):
        normalized['durl'] = [_rewrite_stream_entry(item, backup_map, durl=True) for item in play_info['durl']]
    return normalized, backup_map


def validate_info(info, requested, page):
    if (not isinstance(info, dict) or info.get('_type', 'video') != 'video' or 'entries' in info
            or info.get('partial') or info.get('is_upower_exclusive') or info.get('is_interactive')
            or info.get('extractor_key') != 'BiliBili' or info.get('extractor') != 'BiliBili'
            or info.get('ie_key') or info.get('is_live') or info.get('live_status') not in (None, 'not_live')
            or _preview(info) or info.get('has_drm') or not info.get('formats')
            or info.get('availability') in ('premium_only','subscriber_only','needs_auth','private')
            or not 0 < float(info.get('duration') or 0) < math.inf):
        raise UnsupportedVideo()
    match = re.fullmatch('(' + BV + r')(?:_p([1-9][0-9]{0,3}))?', info.get('id') or '')
    if not match or int(match[2] or 1) != page:
        raise UnsupportedVideo()
    if requested.startswith('BV'):
        if match[1] != requested:
            raise UnsupportedVideo()
    elif info.get('_old_archive_ids') != [f'bilibili {requested[2:]}_part{page}']:
        raise UnsupportedVideo()
    if any(_preview(fmt) for fmt in info['formats']):
        raise UnsupportedVideo()
    valid_formats = [
        fmt for fmt in info['formats']
        if not fmt.get('fragments') and fmt.get('protocol') in (None, 'https')
        and client.is_media_url(fmt.get('url'))
    ]
    if not valid_formats:
        raise UnsupportedVideo()
    info['formats'] = valid_formats
    for download in info.get('requested_downloads') or ():
        streams = download.get('requested_formats') or [download]
        for fmt in streams:
            if (_preview(fmt) or fmt.get('fragments') or fmt.get('protocol') not in (None, 'https')
                    or (fmt.get('url') is not None and not client.is_media_url(fmt.get('url')))):
                raise UnsupportedVideo()
    return info['id']


def resolution(fmt):
    # Match yt-dlp's res sort, including formats with only one known dimension.
    return min((n for n in (fmt.get('width'), fmt.get('height'))
                if type(n) is int and n > 0), default=0)


def mark_resolution(formats):
    for fmt in formats:
        if side := resolution(fmt):
            fmt['bili_resolution'] = side


def selected_format(info):
    """Use only the confirmed download or its video track, never the candidate list."""
    download = info['requested_downloads'][0]
    streams = download.get('requested_formats') or info.get('requested_formats')
    if streams:
        fmt = next((s for s in streams if s.get('vcodec') != 'none'), {})
    else:
        # yt-dlp removes fields shared with the parent from requested_downloads.
        fmt = {**info, **download}
    selected = {k: fmt[k] for k in ('width', 'height') if type(fmt.get(k)) is int and fmt[k] > 0}
    fps = fmt.get('fps')
    if type(fps) in (int, float) and 0 < fps < math.inf:
        selected['fps'] = fps
    return selected


def format_details(selected):
    width, height, fps = (selected.get(k) for k in ('width', 'height', 'fps'))
    details = []
    if all(type(n) is int and n > 0 for n in (width, height)):
        details.append(f'{width}×{height}')
    if type(fps) in (int, float) and 0 < fps < math.inf:
        details.append(f'{int(fps) if fps == int(fps) else fps} fps')
    return ' · '.join(details)


def selector(preferences, merge):
    expression = media_preferences.selector(preferences, merge=merge, prefer_mp4=True)
    cap = media_preferences.quality(preferences)
    if not cap:
        return expression
    # yt-dlp's res sort uses the shorter side. Filter on the same dimension.
    return expression.replace('[height<=', '[bili_resolution<=')


def complete(path, duration):
    actual = video.attributes(path).get('duration')
    return bool(actual and abs(actual - duration) <= 2 and video.file_has_audio(path) is True)


def failure_message(reason):
    return {
        'login_required': 'Bilibili 影片需要登入或額外觀看權限。',
        'network_error': 'Bilibili 連線失敗或暫時無法核實登入，請稍後重試。',
        'forbidden': 'Bilibili 拒絕存取，請確認觀看權限。',
        'unsupported_video': '只支援可完整觀看的 Bilibili 一般影片，請確認影片及分 P。',
        'too_large': 'Bilibili 影片超過 2000 MB。',
    }.get(reason, 'Bilibili 未能取得完整影片，請確認連結、分 P 及觀看權限。')
