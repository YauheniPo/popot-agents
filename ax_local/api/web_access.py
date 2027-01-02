"""Public search and page reading through Ollama. Only the API holds the provider key."""

import hmac
import ipaddress
import json
import re
import secrets
from dataclasses import dataclass, field
from http.client import HTTPException, HTTPSConnection
from socket import getaddrinfo
from urllib.parse import unquote, urlsplit

from popot_agents.progress import redact_text


def _public_page(url):
    if not isinstance(url, str) or not url or len(url) > 2000:
        return False
    if any(ch.isspace() or ch == '\\' or ord(ch) < 32 for ch in url):
        return False
    parsed = urlsplit(url)
    host = (parsed.hostname or '').rstrip('.').lower()
    labels = host.split('.')
    if (parsed.scheme != 'https' or parsed.username is not None or parsed.port not in (443, None)
            or len(labels) < 2 or not re.fullmatch(r'[a-z]{2,63}', labels[-1])
            or not all(re.fullmatch(r'[a-z0-9-]{1,63}', label) for label in labels[:-1])
            or host.endswith(('.internal', '.local', '.localhost', '.home.arpa', '.lan'))):
        return False
    addresses = getaddrinfo(host, 443)
    return bool(addresses) and all(ipaddress.ip_address(row[4][0]).is_global for row in addresses)


def _arguments(tool, body):
    data = json.loads(body)
    if not isinstance(data, dict):
        raise ValueError
    text = unquote(json.dumps(data, ensure_ascii=False))
    if redact_text(text) != text:
        raise ValueError
    if tool == 'web_search':
        query, count = data.get('query'), data.get('max_results', 5)
        if (set(data) - {'query', 'max_results'} or not isinstance(query, str)
                or not query.strip() or len(query) > 500 or type(count) is not int or not 1 <= count <= 10):
            raise ValueError
        return {'query': query, 'max_results': count}, 0
    offset = data.pop('offset', 0)
    if set(data) != {'url'} or type(offset) is not int or offset < 0 or not _public_page(data['url']):
        raise ValueError
    return data, offset


def _page(data, arguments, offset):
    if 'query' in arguments:
        results = data['results']
        if not isinstance(results, list):
            raise ValueError
        return {'results': [{'title': item['title'][:300], 'url': item['url'][:2000],
                             'content': item['content'][:1800]} for item in results[:arguments['max_results']]]}
    text = data['content']
    if not isinstance(text, str):
        raise ValueError
    page = {'url': arguments['url'], 'title': data.get('title', '')[:300],
            'content': text[offset:offset + 30000]}
    if offset + len(page['content']) < len(text):
        page['next_offset'] = offset + len(page['content'])
    return page


@dataclass(frozen=True, repr=False)
class WebAccess:
    key: str
    token: str = field(default_factory=lambda: secrets.token_urlsafe(32))

    def authorized(self, header):
        return hmac.compare_digest(header.encode(), f'Bearer {self.token}'.encode())

    def request(self, tool, body):
        if tool not in {'web_search', 'web_fetch'} or len(body) > 8192:
            return 400, b'{}'
        try:
            arguments, offset = _arguments(tool, body)
        except (ValueError, OSError):
            return 400, b'{}'
        # The URL supplied by the model is data, never the connection destination.
        connection = HTTPSConnection('ollama.com', timeout=30)
        try:
            connection.request('POST', '/api/' + tool, body=json.dumps(arguments).encode(),
                               headers={'Authorization': f'Bearer {self.key}', 'Content-Type': 'application/json'})
            response = connection.getresponse()
            if response.status != 200:
                return (response.status if 400 <= response.status <= 599 else 502), b'{}'
            raw = response.read(2_000_001)
            if len(raw) > 2_000_000:
                return 502, b'{}'
            page = _page(json.loads(raw), arguments, offset)
            payload = json.dumps(page, ensure_ascii=False)
            if self.key in payload or self.token in payload:
                return 502, b'{}'
            return 200, payload.encode()
        except (OSError, HTTPException, TypeError, KeyError, ValueError):
            return 502, b'{}'
        finally:
            connection.close()
