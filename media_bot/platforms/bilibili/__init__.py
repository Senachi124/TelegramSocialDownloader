"""Single-video Bilibili policy, WBI API client, cookie lifecycle, and QR login."""
from . import client, cookies, extractor, qr_svg
from .client import (
    ALLOWED_COOKIES, AUX_COOKIES, BV, CDN_SUFFIXES, COOKIE_ERROR,
    COOKIE_EXPIRE_DAYS, COOKIE_FRESH_DAYS, DEFAULT_UA, EXCLIMB, FINGER_SPI,
    GEN_TICKET, MAX_METADATA, NAV, QR_GENERATE, QR_POLL, QR_SESSION_TTL,
    SHARE_VIDEO, SHORT_HOSTS, TICKET_TTL, VIDEO, WBI_TTL, WBI_VIEW,
    LoginExpired, UnsupportedVideo, _COOKIE_ORDER, _MediaStream,
    _TICKET_HMAC_KEY, _WBI_MIXIN_TAB, _api_json_request, _client_state_path,
    _extract_mixin_key, _load_client_state, _metadata_response, _origin,
    _save_client_state, _seed_local_risk_cookies, cache_wbi_from_nav,
    cached_risk_cookies, cached_wbi_key, canonical, cookie_header,
    ensure_risk_cookies, is_media_url, is_pcdn_url, open_request,
    _session, _valid_cookie_value, ordered_media_urls, sign_wbi_params,
)
from .cookies import (
    _extract_qr_cookies, clear_cooldown,
    cookie_deadline, cookie_health_summary, fetch_account_info, parse_cookies,
    qr_generate, qr_poll, sessdata_expires_at, verify_login,
)
from .extractor import (
    _FallbackToWebpage, _normalize_play_info, _preview, _rewrite_stream_entry,
    complete, extractor as build_extractor, failure_message, format_details,
    mark_resolution, resolution, selected_format, selector, validate_info,
)

# Preserve historical attribute name `bilibili.extractor(...)` while also exposing submodule as `extractor_mod`.
extractor_mod = extractor
extractor = build_extractor
