"""YouTube browser-profile identity verification and capture."""
from html.parser import HTMLParser
import json
from pathlib import Path
import re
import shutil
from urllib.parse import urljoin, urlsplit

from ...core import download_size
from ...platforms.common import media_preferences
from . import common
from .common import (
    CHANNEL, EXTENSIONS, MAX_METADATA, YT_ACCOUNT, YT_SETTINGS,
    _NoChannelId, _Stop, _endpoint, _http,
)

class _SettingsData(HTMLParser):
    """Read the settings bootstrap only from an executable inline script."""

    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.script = False
        self.inert = []
        self.data = None

    def handle_starttag(self, tag, attrs):
        if tag in {'noscript', 'template', 'iframe', 'textarea', 'style', 'title'}:
            self.inert.append(tag)
        if tag == 'script':
            attrs = dict(attrs)
            self.script = (not self.inert and 'src' not in attrs and 'nomodule' not in attrs
                           and (attrs.get('type') or '').lower() in {'', 'text/javascript', 'application/javascript'})

    def handle_endtag(self, tag):
        if self.inert and self.inert[-1] == tag:
            self.inert.pop()
        if tag == 'script':
            self.script = False

    def handle_data(self, text):
        if not self.script:
            return
        match = re.match(r'\s*(?:var\s+ytInitialData|window\["ytInitialData"\])\s*=\s*', text)
        if match:
            try:
                value, end = json.JSONDecoder().raw_decode(text, match.end())
            except (ValueError, RecursionError):
                return
            if isinstance(value, dict) and text[end:].strip() in ('', ';'):
                self.data = value


def _youtube_subject(page):
    from ...platforms.youtube.bootstrap import ConfigParser

    parser = ConfigParser()
    parser.feed(page)
    parser.close()
    if parser.signed_in is False:
        raise _Stop('login_required')
    if parser.signed_in is not True:
        raise _Stop('unknown')
    # Read structured settings data. Other pages can contain unrelated creators'
    # channel IDs. Only pair a field explicitly labelled "Channel ID" with its value.
    settings = _SettingsData()
    settings.feed(page)
    settings.close()
    data = settings.data or {}
    if not isinstance(data.get('contents'), dict):
        raise _Stop('unknown')
    identifiers = set()

    def walk(value, depth):
        if depth > 48:
            return
        if isinstance(value, list):
            for child in value:
                yield from walk(child, depth + 1)
        if isinstance(value, dict):
            for child in value.values():
                yield from walk(child, depth + 1)
        if isinstance(value, str):
            yield value

    def fields(node, depth=0):
        if depth > 40:
            return
        if isinstance(node, list):
            for child in node:
                fields(child, depth + 1)
        if not isinstance(node, dict):
            return
        labels = ('label', 'title', 'labelText', 'name', 'primaryText', 'fieldLabel', 'settingLabel')
        if any(any(re.sub(r'[\s_-]', '', text.casefold()) in {'channelid', 'youtubechannelid'}
                   for text in walk(node.get(key), 0)) for key in labels):
            values = {text for text in walk(node, 0) if CHANNEL.fullmatch(text)}
            identifiers.update(values)
        for child in node.values():
            fields(child, depth + 1)

    fields(data.get('contents', {}))
    if not identifiers:
        raise _NoChannelId('identity_unavailable')
    if len(identifiers) != 1:
        raise _Stop('identity_unavailable')
    return common._subject('youtube', identifiers.pop())


def _components(entries, key):
    return [entry[key] for entry in entries if isinstance(entry, dict) and isinstance(entry.get(key), dict)]


def _channel_destination(endpoint):
    browse = endpoint.get('browseEndpoint') or {}
    if CHANNEL.fullmatch(str(browse.get('browseId', ''))):
        return 'existing'
    navigation = (endpoint.get('commandMetadata') or {}).get('webCommandMetadata') or {}
    raw = navigation.get('url') or (endpoint.get('urlEndpoint') or {}).get('url')
    if not isinstance(raw, str):
        return ''
    route = urlsplit(urljoin('https://www.youtube.com/', raw))
    if (route.scheme != 'https' or route.hostname != 'www.youtube.com' or route.port not in (None, 443)
            or route.username is not None or route.password is not None):
        return ''
    if route.path.rstrip('/') == '/create_channel':
        return 'create'
    if re.fullmatch(r'/channel/UC[A-Za-z0-9_-]{22}/?', route.path) or route.path.startswith('/@'):
        return 'existing'
    return ''


def _no_channel_option(row):
    if _channel_destination(row.get('avatarEndpoint') or {}) == 'existing':
        return False
    creation = False
    markers = ('create a channel', 'create channel', '建立頻道', '創建頻道', '创建频道')
    for link in row.get('links', []):
        for run in link.get('runs', []):
            text = str(run.get('text', '')).strip().casefold()
            destination = _channel_destination(run.get('navigationEndpoint') or {})
            if destination == 'existing' or 'add or manage' in text:
                return False
            if destination == 'create' and any(marker in text for marker in markers):
                creation = True
    return creation


def _viewer_settings_subject(page):
    from ...platforms.youtube.bootstrap import ConfigParser

    login = ConfigParser()
    login.feed(page)
    login.close()
    if login.signed_in is not True:
        raise _Stop('login_required' if login.signed_in is False else 'identity_unavailable')
    settings = _SettingsData()
    settings.feed(page)
    settings.close()
    contents = (settings.data or {}).get('contents') or {}
    columns = contents.get('twoColumnBrowseResultsRenderer') or {}
    selected = [tab for tab in _components(columns.get('tabs', []), 'tabRenderer') if tab.get('selected') is True]
    if len(selected) != 1:
        raise _Stop('identity_unavailable')
    section_list = (selected[0].get('content') or {}).get('sectionListRenderer') or {}
    sections = _components(section_list.get('contents', []), 'itemSectionRenderer')
    rows = [entry for section in sections for entry in section.get('contents', [])]
    intros = _components(rows, 'pageIntroductionRenderer')
    channel_rows = [channel for options in _components(rows, 'settingsOptionsRenderer')
                    for channel in _components(options.get('options', []), 'channelOptionsRenderer')]
    if len(intros) != 1 or len(channel_rows) != 1 or not _no_channel_option(channel_rows[0]):
        raise _Stop('identity_unavailable')
    # This is the Account settings introduction's current-person address run.
    # Never inspect account switcher entries, arbitrary page text, or link data.
    email = re.compile(r"[A-Za-z0-9.!#$%&'*+/=?^_\x60{|}~-]{1,64}@[A-Za-z0-9.-]{1,189}\.[A-Za-z]{2,63}")
    address_runs = [run['text'].strip() for run in (intros[0].get('bodyText') or {}).get('runs', [])
                    if isinstance(run, dict) and isinstance(run.get('text'), str) and email.fullmatch(run['text'].strip())]
    if len(address_runs) != 1 or len(address_runs[0]) > 254:
        raise _Stop('identity_unavailable')
    return common._viewer_digest(address_runs[0])


def _owner_page(client, url):
    expected = urlsplit(url)
    with client.urlopen(url) as response:
        final = urlsplit(response.url)
        if final.hostname != expected.hostname or final.path != expected.path:
            raise _Stop('unknown')
        page = response.read(MAX_METADATA + 1)
        if len(page) > MAX_METADATA:
            raise _Stop('unknown')
        return page.decode('utf-8')


def _youtube(result, target, preferences, root):
    from yt_dlp import YoutubeDL
    from yt_dlp.networking.exceptions import HTTPError, RequestError
    from yt_dlp.utils import DownloadError, determine_protocol
    from ...platforms.common.yt_runner import _final_video

    video_id = target.rsplit('=', 1)[1] if target else None
    transferred = {}
    diagnostic = result['profile_diagnostic']
    format_hints = set()

    def format_failure():
        if 'protected_formats' in format_hints:
            return 'protected_formats'
        if 'local_runtime_unavailable' in format_hints:
            return 'local_runtime_unavailable'
        if 'local_format_processing' in format_hints:
            return 'local_format_processing'
        return 'no_direct_formats'

    class Logger:
        def debug(self, message):
            pass

        def warning(self, message):
            value = message.lower()
            if any(marker in value for marker in ('not a bot', 'not a robot', 'captcha', 'verify you are human',
                                                  "confirm you're human", 'confirm you’re human', 'confirm your age',
                                                  'verify your age')):
                raise _Stop('challenge', reason='human_verification')
            if any(marker in value for marker in ('login required', 'sign in to', 'log in to')):
                raise _Stop('login_required')
            if ('formats require a gvs po token which was not provided' in value
                    or 'formats have been skipped as they are drm protected' in value
                    or 'this video is drm protected' in value):
                format_hints.add('protected_formats')
            if 'no supported javascript runtime' in value:
                format_hints.add('local_runtime_unavailable')
            if 'signature solving failed' in value or 'n challenge solving failed' in value:
                format_hints.add('local_format_processing')

        def error(self, message):
            self.warning(message)
            value = message.lower()
            if any(marker in value for marker in ('requested format is not available', 'no video formats',
                                                  'this video is drm protected')):
                reason = ('no_matching_format' if diagnostic['stage'] == 'format_selection'
                          else format_failure())
                raise _Stop('unsupported_media', reason=reason)
            if 'private video' in value or 'video unavailable' in value or 'has been removed' in value:
                raise _Stop('unavailable', reason='provider_unavailable')

    class Client(YoutubeDL):
        def urlopen(self, request):
            common._tick(result)
            _endpoint(request if isinstance(request, str) else request.url, 'youtube')
            try:
                response = super().urlopen(request)
            except HTTPError as exc:
                try:
                    _endpoint(exc.response.url, 'youtube')
                    _http(exc.status, exc.response.headers)
                finally:
                    exc.response.close()
                raise
            except RequestError:
                raise _Stop('network_error', reason='transport_error') from None
            try:
                _endpoint(response.url, 'youtube')
                _http(response.status, response.headers)
                return response
            except BaseException:
                response.close()
                raise

        def process_video_result(self, info, download=True):
            diagnostic['stage'] = 'format_selection'
            if info.get('id') != video_id:
                raise _Stop('extractor_error', reason='unexpected_client_result')
            if info.get('is_live') or info.get('live_status') in {'is_live', 'is_upcoming', 'post_live'}:
                raise _Stop('live_unsupported', reason='live_unsupported')
            eligible = []
            for fmt in info.get('formats') or ():
                if fmt.get('has_drm') is True:
                    format_hints.add('protected_formats')
                if not fmt.get('url') or determine_protocol(fmt) != 'https' or fmt.get('fragments') or fmt.get('has_drm'):
                    continue
                # Thumbnail/storyboard formats are not video or audio. A provider may
                # return these on a different origin alongside a perfectly usable stream.
                if fmt.get('vcodec') == fmt.get('acodec') == 'none':
                    continue
                try:
                    if _endpoint(fmt['url'], 'youtube') == 'media':
                        eligible.append(fmt)
                except _Stop as exc:
                    if exc.reason != 'destination_denied':
                        raise
            if not eligible:
                raise _Stop('unsupported_media', reason=format_failure())
            # yt-dlp can fall back to audio-only for "best" on audio-only inputs.
            # The Telegram video path cannot deliver those as completed videos.
            if all(fmt.get('vcodec') == 'none' for fmt in eligible):
                raise _Stop('unsupported_media', reason='no_matching_format')
            info['formats'] = eligible
            return super().process_video_result(info, download)

        def process_info(self, info):
            diagnostic['stage'] = 'quota'
            if result['media_attempts'] or info.get('id') != video_id:
                raise _Stop('extractor_error', reason='unexpected_client_result')
            streams = info.get('requested_formats') or [info]
            common._space(root, sum(f.get('filesize') or 0 for f in streams))
            common._reserve('media', 1)
            result['media_attempts'] = 1
            diagnostic['stage'] = 'media_transfer'
            return super().process_info(info)

    def progress(event):
        if event.get('status') in {'downloading', 'finished'}:
            download_size.check(event.get('total_bytes'))
            name = event.get('filename')
            transferred[name] = max(transferred.get(name, 0), event.get('downloaded_bytes') or 0)
            download_size.check(sum(transferred.values()))

    params = {'cookiesfrombrowser': ('chromium', str(common.PROFILE)), 'cookiefile': None, 'cachedir': False,
              'logger': Logger(), 'quiet': True, 'noprogress': True, 'noplaylist': True, 'usenetrc': False,
              'socket_timeout': 15, 'retries': 0, 'fragment_retries': 0, 'extractor_retries': 0,
              'js_runtimes': {'deno': {}}, 'remote_components': [], 'geo_bypass': False}
    if root:
        params.update(outtmpl=str(root / '%(id)s_00_.%(ext)s'),
                      format=media_preferences.selector(preferences, merge=bool(shutil.which('ffmpeg')), prefer_mp4=True),
                      format_sort=media_preferences.sort(preferences), format_sort_force=True, progress_hooks=[progress])
    with Client(params, auto_init=False) as client:
        try:
            subject = _youtube_subject(_owner_page(client, YT_SETTINGS))
        except _NoChannelId:
            subject = _viewer_settings_subject(_owner_page(client, YT_ACCOUNT))
        common._bind_subject(result, subject, preferences.get('_profile_subject'))
        if root is not None:
            from yt_dlp.extractor.youtube import YoutubeIE
            diagnostic['stage'] = 'provider_extraction'
            client.add_info_extractor(YoutubeIE())
            try:
                info = client.extract_info(target, ie_key='Youtube', download=True)
            except DownloadError:
                raise _Stop('extractor_error', reason='provider_client_error') from None
            diagnostic['stage'] = 'file_validation'
            path = _final_video(root, info or {}, video_id, allow_legacy_name=False)
            if path is None:
                raise _Stop('extractor_error', reason='missing_output')
            common._register(result, root, path)


