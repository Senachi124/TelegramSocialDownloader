"""User-visible explanations for finite browser video capture diagnostics."""

_MEDIA_FAILURES = {
    'human_verification': ('YouTube 要求為這條影片完成人手驗證。', 'The provider requested human verification for the video.'),
    'upstream_login': ('YouTube 要求為這條影片再次登入。', 'The provider requested another sign-in for this video.'),
    'upstream_forbidden': ('YouTube 拒絕存取這條影片。', 'The provider refused access to the video.'),
    'provider_unavailable': ('YouTube 回報這條影片無法觀看。', 'The provider reported that the video is unavailable.'),
    'live_unsupported': (
        '這個下載器暫不支援正在直播、未開始或仍在處理的影片。',
        'The downloader does not support live, upcoming or still-processing broadcasts.'),
    'unexpected_client_result': ('下載器取得了與這條影片不符的資料。', 'The downloader received unexpected video information.'),
    'protected_formats': (
        '下載器未取得可用的影片格式，並偵測到部分格式受保護或需要額外授權。',
        'The downloader found no usable video format and reported protection or an additional access requirement for some formats.'),
    'local_format_processing': (
        '下載器未取得可用的影片格式，並回報目前的瀏覽器下載環境未能處理部分格式。',
        'The downloader found no usable video format and reported a format-processing limitation in the browser download environment.'),
    'local_runtime_unavailable': (
        '下載器未取得可用的影片格式，並回報這個瀏覽器下載環境沒有可用的 JavaScript 執行環境。',
        'The downloader found no usable video format and reported that no supported JavaScript runtime was available for this browser download.'),
    'provider_format_restricted': (
        '下載器未取得可用的影片格式。', 'The downloader found no usable video format.'),
    'no_direct_formats': (
        '下載器未取得可直接下載的 HTTPS 影片格式。', 'The downloader found no supported direct HTTPS media format.'),
    'no_matching_format': (
        '下載器找到可直接下載的串流，但無法選出符合條件的影片格式。',
        'The downloader found direct streams but could not select a matching video format.'),
    'destination_denied': (
        '影片使用的下載網域超出這個瀏覽器的允許範圍。', 'The video requested a destination outside this browser profile’s network policy.'),
    'transport_error': ('連線至影片來源失敗。', 'The media connection failed.'),
    'provider_client_error': ('下載器未能讀取影片資料。', 'The downloader could not read the video information.'),
    'missing_output': ('下載器未產生完整的影片檔案。', 'The downloader produced no finished media file.'),
}


def youtube_profile_media_error(result, *, english=False):
    diagnostic = result.get('profile_diagnostic')
    if not result.get('code') or not isinstance(diagnostic, dict):
        return ''
    if diagnostic.get('stage') not in ('provider_extraction', 'format_selection', 'media_transfer', 'file_validation'):
        return ''
    reason = diagnostic.get('reason')
    message = _MEDIA_FAILURES.get(reason) if isinstance(reason, str) else None
    if not message and result.get('failure') == 'unknown':
        message = ('下載器未能完成這條影片的下載。', 'The downloader could not finish retrieving this video.')
    if not message:
        return ''
    return ('The browser account was verified. ' + message[1] if english else '已驗證瀏覽器帳戶。' + message[0])
