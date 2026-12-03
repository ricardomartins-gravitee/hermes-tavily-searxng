"""Search-only Hermes backend: keyed Tavily with SearXNG fallback."""
import json
import re
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, build_opener, HTTPRedirectHandler
from agent.web_search_provider import WebSearchProvider, get_provider_env

TIMEOUT = 10
MAX_BODY = 2_000_000
MAX_QUERY = 4096
MAX_URL = 2048
MAX_TITLE = 512
MAX_CONTENT = 4096
_TOKEN_RE = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")

class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _request(url, payload, headers, method=None):
    # No redirects: never forward credentials or silently change endpoint.
    # Keyed Tavily is POSTed; keyless JSON endpoints are queried with GET.
    if method is None:
        method = 'POST' if headers.get('Authorization') else 'GET'
    if method == 'POST':
        request = Request(url, data=json.dumps(payload).encode(), headers=headers, method='POST')
    else:
        request = Request(url + '?' + urlencode(payload), headers=headers, method='GET')
    with build_opener(_NoRedirect()).open(request, timeout=TIMEOUT) as response:
        raw = response.read(MAX_BODY + 1)
    if len(raw) > MAX_BODY:
        raise ValueError('response too large')
    return json.loads(raw)


def _valid_base(base):
    # Trusted administrator configuration; credentials and query/fragment are rejected.
    try:
        parts = urlsplit(base)
        parts.port  # Validate the port even though it is optional.
        return (len(base) <= MAX_URL and '?' not in base and '#' not in base
                and '@' not in parts.netloc and parts.scheme in ('http', 'https')
                and bool(parts.hostname) and not any(ord(c) <= 32 or ord(c) == 127
                or 0xD800 <= ord(c) <= 0xDFFF for c in base))
    except ValueError:
        return False


def _valid_token(value):
    # HTTP header names and auth schemes must be bare tokens; anything else
    # (spaces, CR/LF, non-ASCII) could split or smuggle headers.
    return bool(_TOKEN_RE.match(value))


def _normalize(data, limit, secret=""):
    if not isinstance(data, dict) or not isinstance(data.get('results'), list) or data.get('error'):
        raise ValueError('invalid response')
    rows, skipped, altered = [], 0, 0
    for item in data['results']:
        if not isinstance(item, dict) or not isinstance(item.get('url'), str):
            skipped += 1
            continue
        url = item['url']
        title, content = item.get('title'), item.get('content')
        fields = (url, title, content)
        if (len(url) > MAX_URL or any(isinstance(v, str) and secret and secret in v for v in fields)
                or any(0xD800 <= ord(c) <= 0xDFFF for c in url)):
            skipped += 1
            continue
        try:
            parsed = urlsplit(url)
            if (parsed.scheme not in ('http', 'https') or not parsed.hostname or '@' in parsed.netloc
                    or any(ord(c) <= 32 or ord(c) == 127 for c in url)):
                skipped += 1
                continue
            parsed.port
        except ValueError:
            skipped += 1
            continue
        title = title if isinstance(title, str) else ''
        content = content if isinstance(content, str) else ''
        clean_title = title.encode('utf-8', 'replace').decode('utf-8')[:MAX_TITLE]
        clean_content = content.encode('utf-8', 'replace').decode('utf-8')[:MAX_CONTENT]
        if clean_title != title or clean_content != content:
            altered += 1
        rows.append({'title': clean_title, 'url': url,
                     'description': clean_content, 'position': len(rows) + 1})
        if len(rows) >= limit:
            break
    if data['results'] and not rows:
        raise ValueError('no usable results')
    return rows, skipped, altered


class Provider(WebSearchProvider):
    @property
    def name(self):
        return 'tavily-searxng'

    @property
    def display_name(self):
        return 'Tavily with SearXNG fallback'

    def is_available(self):
        return bool(get_provider_env('TAVILY_API_KEY') or get_provider_env('SEARXNG_URL'))

    def search(self, query, limit=5):
        try:
            limit = max(1, min(int(limit), 20))
        except (TypeError, ValueError, OverflowError):
            return {'success': False, 'error': 'Invalid search limit.'}
        if not isinstance(query, str) or not query.strip():
            return {'success': False, 'error': 'Search query must be non-empty.'}
        if len(query) > MAX_QUERY or any(0xD800 <= ord(c) <= 0xDFFF for c in query):
            return {'success': False, 'error': 'Invalid search query.'}
        key = get_provider_env('TAVILY_API_KEY')
        proxy = get_provider_env('TAVILY_BASE_URL').rstrip('/')
        header = get_provider_env('TAVILY_KEY_HEADER')
        scheme = get_provider_env('TAVILY_AUTH_SCHEME')
        searx = get_provider_env('SEARXNG_URL').rstrip('/')
        attempts = []
        if key:
            payload = {'query': query, 'max_results': limit, 'include_raw_content': False, 'include_images': False}
            if proxy:
                # Operator-configured endpoint: the key is a proxy subscription key and
                # is sent only to that base URL, never to the default Tavily API. The
                # delivery header is mandatory (TAVILY_KEY_HEADER, optionally
                # TAVILY_AUTH_SCHEME) — no built-in default, so the key is never sent
                # to an endpoint that was not explicitly configured to receive it. Any
                # missing or invalid setting disables the Tavily attempt.
                name = header
                value = (scheme + ' ' + key) if scheme else key
                if (name and _valid_token(name) and (not scheme or _valid_token(scheme))
                        and _valid_base(proxy)
                        and not any(ord(c) < 32 or ord(c) == 127 for c in value)):
                    attempts.append(('tavily', proxy + '/search', payload,
                                     {name: value, 'Content-Type': 'application/json'}, 'POST'))
            else:
                attempts.append(('tavily', 'https://api.tavily.com/search', payload,
                                 {'Authorization': 'Bearer ' + key, 'Content-Type': 'application/json'}, 'POST'))
        if searx and _valid_base(searx):
            attempts.append(('searxng', searx + '/search', {'q': query, 'format': 'json', 'pageno': 1}, {'Accept': 'application/json'}, 'GET'))
        failed = []
        for name, url, payload, headers, method in attempts:
            try:
                data = _request(url, payload, headers, method)
                rows, skipped, altered = _normalize(data, limit, key)
                if name == 'searxng' and 'unresponsive_engines' in data and not isinstance(data['unresponsive_engines'], list):
                    raise ValueError('invalid engine metadata')
                if name == 'searxng' and not rows and data.get('unresponsive_engines'):
                    raise ValueError('no results with upstream engine failures')
                partial = bool(skipped or altered or (name == 'searxng' and data.get('unresponsive_engines')))
                return {'success': True, 'data': {'web': rows}, 'metadata': {'provider': name, 'fallback': name == 'searxng' and bool(key), 'failed_providers': failed, 'skipped_results': skipped, 'altered_results': altered, 'partial': partial}}
            except Exception:
                # Neither raw exceptions nor upstream bodies may escape (they may contain secrets).
                failed.append(name)
        return {'success': False, 'error': 'No configured search provider succeeded.', 'metadata': {'failed_providers': failed}}


def register(ctx):
    ctx.register_web_search_provider(Provider())
