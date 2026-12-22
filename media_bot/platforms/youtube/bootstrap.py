"""Parse the directly executed YouTube login-state bootstrap."""
from html.parser import HTMLParser
import json
import re


_CONFIG_CALL = re.compile(
    r'\s*(?:(?P<bootstrap>\(function(?: ytBootstrapConfig)?\(\)\s*\{\s*window\.ytplayer\s*=\s*\{\}\s*;)\s*)?'
    r'(?:window\.)?ytcfg\.set\s*\(\s*')
_BOOTSTRAP_END = re.compile(
    r'\}\)\(\);(?:\s*ytcfg\.set\(["\'][A-Za-z0-9_]+["\'],\s*window\.inner(?:Width|Height)\);)*'
    r'(?:\s*//# sourceURL=yt-desktop-config\.js)?\s*\Z')
_INERT = {'noscript', 'template', 'textarea', 'title', 'iframe', 'style'}


class ConfigParser(HTMLParser):
    """Read only directly executed configuration scripts in the page head."""

    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.head = self.done = self.script = False
        self.inert = []
        self.signed_in = None
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if self.done:
            return
        if tag in _INERT or self.inert:
            if tag in _INERT:
                self.inert.append(tag)
            return
        if tag == 'head':
            self.head = True
        elif tag == 'body':
            self.done = True
        elif tag == 'script' and self.head:
            attrs = dict(attrs)
            self.script = ('src' not in attrs and 'nomodule' not in attrs and (attrs.get('type') or '').lower()
                           in ('', 'text/javascript', 'application/javascript'))
        elif self.head and tag not in ('base', 'link', 'meta'):
            # A body element implicitly ends the HTML head.
            self.done = True

    def handle_endtag(self, tag):
        if self.inert:
            if tag == self.inert[-1]:
                self.inert.pop()
        elif tag == 'script' and self.script:
            self._read_config(''.join(self.parts))
            self.parts.clear()
            self.script = False
        elif tag == 'head':
            self.done = True

    def handle_data(self, data):
        if self.script and not self.inert and not self.done:
            self.parts.append(data)

    def _read_config(self, data):
        start = _CONFIG_CALL.match(data)
        if not start:
            return
        try:
            config, end = json.JSONDecoder().raw_decode(data, start.end())
        except (ValueError, RecursionError):
            return
        if not re.match(r'\s*\)\s*;', data[end:]) or not isinstance(config, dict):
            return
        if start.group('bootstrap') and not _BOOTSTRAP_END.search(data, end):
            return
        if type(config.get('LOGGED_IN')) is bool:
            self.signed_in = config['LOGGED_IN']
            self.done = True
