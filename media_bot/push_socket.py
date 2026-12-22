"""Host compatibility entrypoint for ``from media_bot.push_socket import exchange``."""
from .bridges.push_socket import _PACKET, _pack, _receive, _serve_one, exchange, peer_uid, serve
