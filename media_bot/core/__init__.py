"""Durable jobs, bounded admission, private capability links, and URL policy."""
import os

from . import config
from .limits import DIRECT_RETENTION_SECONDS, LINK_TTL_SECONDS

ACTIVE = ('choice', 'queued', 'running', 'cooldown', 'sending', 'paused')


def _compute_base():
    base = '/' + os.environ.get('MEDIA_BOT_BASE', '').strip('/')
    return base + '/' if base != '/' else base


if os.environ.get('MEDIA_BOT_DATA'):
    DATA = config.data_dir()
    ORIGIN = os.environ.get('MEDIA_BOT_ORIGIN', '').rstrip('/')
    BASE = _compute_base()
    SECRET_SOCKET = os.environ.get('MEDIA_BOT_SECRET_SOCKET', str(DATA / 'run' / 'broker.sock'))


def __getattr__(name):
    if name == 'DATA':
        value = config.data_dir()
        globals()['DATA'] = value
        return value
    if name == 'ORIGIN':
        value = os.environ.get('MEDIA_BOT_ORIGIN', '').rstrip('/')
        globals()['ORIGIN'] = value
        return value
    if name == 'BASE':
        value = _compute_base()
        globals()['BASE'] = value
        return value
    if name == 'SECRET_SOCKET':
        data = globals()['DATA'] if 'DATA' in globals() else __getattr__('DATA')
        value = os.environ.get('MEDIA_BOT_SECRET_SOCKET', str(data / 'run' / 'broker.sock'))
        globals()['SECRET_SOCKET'] = value
        return value
    raise AttributeError(f'module {__name__!r} has no attribute {name!r}')


from .db import (  # noqa: E402
    Connection, cleanup, db, db_keeper, get_setting, initialize,
    is_busy, retry_write, setting, setting_many, update_album_index,
)
from .ipc import UnixHTTP, digest, rpc, safe_file  # noqa: E402
from .jobs import (  # noqa: E402
    RateLimited, _group_destination, _serialized_preferences,
    enqueue, enqueue_batch, job_by_id, platform_cooldown, reserve_media, update,
)
from .urls import (  # noqa: E402
    BILIBILI_HOSTS, BILIBILI_SHORT_HOSTS, HOSTS, THREADS_HOSTS, TWITTER_HOSTS, YOUTUBE_HOSTS,
    ResolutionDeferred, classify, extract_message_urls, extract_urls, public_https, resolve, validate_url,
)
