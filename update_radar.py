"""Fetch daily Top-N trends (and optional micro-sites) and render a sanitized public README."""
from __future__ import annotations

import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import Request, urlopen

BEIJING_TZ = timezone(timedelta(hours=8))
DEFAULT_TOP_N = 10
DEFAULT_TIMEOUT = 20
USER_AGENT = 'TrendTide-Radar/1.0 (+https://github.com)'
CONTROL_RE = re.compile(r'[\x00-\x1f\x7f]+')
MD_ESCAPE_RE = re.compile(r'([\\|`*_\[\]<>])')


def normalize_origin(raw: str) -> str:
    url = (raw or '').strip().rstrip('/')
    if not url:
        return ''
    parts = urlsplit(url)
    if (parts.scheme not in ('http', 'https') or not parts.netloc
            or re.search(r'[\s\x00-\x1f\x7f<>\\|()\[\]]', parts.netloc)
            or parts.username is not None or parts.password is not None):
        raise ValueError('站点地址必须为有效的 http(s) URL')
    return f'{parts.scheme}://{parts.netloc}'


def sanitize_text(value: Any, max_len: int = 120) -> str:
    cleaned = CONTROL_RE.sub(' ', str(value or '')).strip()
    cleaned = re.sub(r'\s+', ' ', cleaned)
    if len(cleaned) > max_len:
        cleaned = cleaned[: max_len - 1].rstrip() + '…'
    return MD_ESCAPE_RE.sub(r'\\\1', cleaned)


def safe_public_url(raw_url: str, public_origin: str) -> str | None:
    if not raw_url or not isinstance(raw_url, str):
        return None
    candidate = raw_url.strip()
    if candidate.startswith('/') and not candidate.startswith('//'):
        candidate = public_origin + candidate
    if re.search(r'[\s\x00-\x1f\x7f<>\\|()]', candidate):
        return None
    try:
        parts = urlsplit(candidate)
        origin_parts = urlsplit(public_origin)
    except ValueError:
        return None
    if parts.scheme not in ('http', 'https'):
        return None
    if parts.scheme != origin_parts.scheme or parts.netloc != origin_parts.netloc:
        return None
    return candidate


def redact_secret(message: str, secret_origin: str) -> str:
    if not secret_origin:
        return message
    return message.replace(secret_origin, '[REDACTED_ORIGIN]')


def http_get_json(url: str, timeout: int = DEFAULT_TIMEOUT) -> Any:
    request = Request(url, headers={'User-Agent': USER_AGENT, 'Accept': 'application/json'})
    with urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode('utf-8'))


def fetch_with_fallback(
    path: str,
    public_origin: str,
    fallback_origin: str = '',
    fetcher: Callable[[str], Any] = http_get_json,
    optional: bool = False,
) -> Any:
    origins = [public_origin]
    if fallback_origin and fallback_origin != public_origin:
        origins.append(fallback_origin)

    for index, origin in enumerate(origins):
        try:
            return fetcher(origin + path)
        except HTTPError as exc:
            if optional and exc.code == 404:
                return None
            # Retry on fallback origin when Cloudflare/WAF returns 403 or upstream 5xx.
            if index == 0 and len(origins) > 1 and (exc.code == 403 or exc.code >= 500):
                continue
            break
        except (URLError, TimeoutError, OSError, ValueError) as exc:
            if index == 0 and len(origins) > 1:
                continue
            break

    if optional:
        return None
    raise RuntimeError('Unable to fetch board') from None


def format_growth(value: Any) -> str:
    if isinstance(value, (int, float)):
        return f'{int(value):,}%+'
    return '—'


def format_regions(regions: Any) -> str:
    if not isinstance(regions, list) or not regions:
        return '—'
    codes = []
    for entry in regions:
        if isinstance(entry, dict) and isinstance(entry.get('code'), str):
            code = entry['code'].strip().upper()
            if re.fullmatch(r'[A-Z]{2}', code) and code not in codes:
                codes.append(code)
    if not codes:
        return '—'
    preview = ', '.join(codes[:5])
    return f'{len(codes)} ({preview}{"…" if len(codes) > 5 else ""})'


def render_readme(
    brand: str,
    public_origin: str,
    board_payload: dict[str, Any],
    tools_payload: Any = None,
    top_n: int = DEFAULT_TOP_N,
    now: datetime | None = None,
) -> str:
    items = board_payload.get('items') if isinstance(board_payload, dict) else None
    if not isinstance(items, list) or not items or not any(
        isinstance(item, dict) and isinstance(item.get('term'), str) and item['term'].strip()
        for item in items[:top_n]
    ):
        raise ValueError('榜单返回为空，跳过写入以保留现有 README')

    ts = (now or datetime.now(BEIJING_TZ)).astimezone(BEIJING_TZ)
    date_label = ts.strftime('%Y-%m-%d')
    brand_safe = sanitize_text(brand, max_len=60)
    region_count = len(board_payload.get('times', {})) if isinstance(board_payload.get('times'), dict) else 0

    lines = [
        f'# {brand_safe} Daily Global Trends Radar',
        '',
        f'> Updated: `{date_label}` (UTC+8) · Active markets: **{region_count or "—"}** · Live dashboard: [{public_origin}]({public_origin})',
        '',
        'Automated daily snapshot of the top global Google Trends breakout terms and featured interactive micro-tools.',
        '',
        f'## Top {min(top_n, len(items))} Global Trending Terms (24h)',
        '',
        '| # | Term | Est. Volume | Peak Growth | Markets | Categories |',
        '| :-: | :--- | ---: | ---: | :--- | :--- |',
    ]

    for idx, item in enumerate(items[:top_n], 1):
        if not isinstance(item, dict) or not isinstance(item.get('term'), str) or not item['term'].strip():
            continue
        term_raw = str(item['term']).strip()
        term_safe = sanitize_text(term_raw, max_len=100)
        explicit_url = item.get('url')
        default_url = f'/trends/global/{quote(term_raw, safe="")}' if not explicit_url else explicit_url
        term_link = safe_public_url(default_url, public_origin)
        term_cell = f'[{term_safe}]({term_link})' if term_link else term_safe
        volume = sanitize_text(item.get('volume_label') or f"{int(item.get('volume', 0)):,}+", max_len=32)
        growth = sanitize_text(format_growth(item.get('growth')), max_len=24)
        markets = sanitize_text(format_regions(item.get('regions')), max_len=60)
        cats_raw = item.get('categories') if isinstance(item.get('categories'), list) else []
        cats = sanitize_text(', '.join(str(c) for c in cats_raw[:3]) or '—', max_len=60)
        lines.append(f'| {idx} | {term_cell} | {volume} | {growth} | {markets} | {cats} |')

    tools = []
    if isinstance(tools_payload, dict) and isinstance(tools_payload.get('items'), list):
        tools = tools_payload['items']
    elif isinstance(tools_payload, list):
        tools = tools_payload

    valid_tools = []
    for tool in tools[:6]:
        if not isinstance(tool, dict):
            continue
        title = sanitize_text(tool.get('title') or tool.get('term') or '', max_len=80)
        slug = str(tool.get('slug') or '').strip()
        url = safe_public_url(tool.get('url') or (f'/tools/{quote(slug)}' if slug else ''), public_origin)
        if not title or not url:
            continue
        summary = sanitize_text(tool.get('summary') or '', max_len=140)
        valid_tools.append((title, url, summary))

    if valid_tools:
        lines.extend(['', '## Featured Interactive Micro-Tools', ''])
        for title, url, summary in valid_tools:
            suffix = f' — {summary}' if summary else ''
            lines.append(f'- [{title}]({url}){suffix}')

    lines.extend([
        '',
        '---',
        '',
        f'Powered by [{brand_safe}]({public_origin}). Data aggregated from public Google Trends feeds.',
        '',
    ])
    return '\n'.join(lines)


def update_radar(
    public_site_url: str,
    fallback_origin_url: str = '',
    brand: str = 'TrendTide',
    top_n: int = DEFAULT_TOP_N,
    output_path: Path | None = None,
    tools_path: str = '/api/tools',
    fetcher: Callable[[str], Any] = http_get_json,
    now: datetime | None = None,
) -> bool:
    public_origin = normalize_origin(public_site_url)
    if not public_origin:
        raise ValueError('必须提供 PUBLIC_SITE_URL')
    fallback_origin = normalize_origin(fallback_origin_url) if fallback_origin_url else ''
    top_n = max(1, min(50, int(top_n)))

    board = fetch_with_fallback(
        f'/api/global?hours=24&limit={top_n}',
        public_origin=public_origin,
        fallback_origin=fallback_origin,
        fetcher=fetcher,
        optional=False,
    )
    tools = None
    if tools_path:
        tools = fetch_with_fallback(
            tools_path,
            public_origin=public_origin,
            fallback_origin=fallback_origin,
            fetcher=fetcher,
            optional=True,
        )

    rendered = render_readme(
        brand=brand,
        public_origin=public_origin,
        board_payload=board,
        tools_payload=tools,
        top_n=top_n,
        now=now,
    )
    if fallback_origin and (fallback_origin in rendered or fallback_origin_url in rendered):
        raise RuntimeError('安全校验失败：渲染结果包含源站回退地址')

    target = output_path or (Path(__file__).resolve().parent / 'README.md')
    if target.exists() and target.read_text(encoding='utf-8') == rendered:
        return False
    target.write_text(rendered, encoding='utf-8')
    return True


def main() -> int:
    public_url = os.getenv('PUBLIC_SITE_URL', '').strip()
    if not public_url:
        print('Missing PUBLIC_SITE_URL environment variable.', file=sys.stderr)
        return 1
    fallback_url = os.getenv('ORIGIN_FALLBACK_URL', '').strip()
    brand = os.getenv('BRAND_NAME', 'TrendTide').strip() or 'TrendTide'
    top_n = int(os.getenv('RADAR_TOP_N', str(DEFAULT_TOP_N)))
    output = Path(os.getenv('RADAR_OUTPUT', Path(__file__).resolve().parent / 'README.md'))
    tools_path = os.getenv('RADAR_TOOLS_PATH', '/api/tools').strip()

    changed = update_radar(
        public_site_url=public_url,
        fallback_origin_url=fallback_url,
        brand=brand,
        top_n=top_n,
        output_path=output,
        tools_path=tools_path,
    )
    print(f'Radar README {"updated" if changed else "unchanged"}: {output}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
