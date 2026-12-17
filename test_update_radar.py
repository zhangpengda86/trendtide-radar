"""Offline unit tests for modules/radar/update_radar.py."""
from __future__ import annotations

import io
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError

import update_radar as radar


SAMPLE_BOARD = {
    'times': {'US': '2026-12-16T01:00:00+00:00', 'JP': '2026-12-16T01:00:00+00:00'},
    'items': [
        {
            'term': 'DeepSeek Flash',
            'volume': 500000,
            'volume_label': '500,000+',
            'growth': 1000,
            'regions': [{'code': 'US'}, {'code': 'JP'}],
            'categories': ['IT 与科技'],
        },
        {
            'term': 'bad | <script>alert(1)</script>\n[evil](javascript:alert(1))',
            'volume': 20000,
            'volume_label': '20,000+',
            'growth': None,
            'regions': [{'code': 'GB'}],
            'categories': ['商业财经'],
            'url': 'javascript:alert(1)',
        },
    ],
}

SAMPLE_TOOLS = {
    'items': [
        {
            'slug': 'match-time',
            'title': 'Cross-Timezone Match Converter',
            'summary': 'Compare kickoff times across regions.',
        },
        {
            'slug': 'leaked',
            'title': 'Evil Redirect',
            'url': 'https://evil.example.com/phish',
            'summary': 'Should be dropped because origin mismatches.',
        },
    ]
}


class RadarTests(unittest.TestCase):
    def test_render_sanitizes_markdown_and_rejects_external_or_js_links(self):
        fixed_now = datetime(2026, 12, 16, 1, 30, tzinfo=timezone.utc)
        md = radar.render_readme(
            brand='TrendTide',
            public_origin='https://www.trendtide.example',
            board_payload=SAMPLE_BOARD,
            tools_payload=SAMPLE_TOOLS,
            top_n=10,
            now=fixed_now,
        )
        self.assertIn('# TrendTide Daily Global Trends Radar', md)
        self.assertIn('`2026-12-16` (UTC+8)', md)
        self.assertIn(
            '| 1 | [DeepSeek Flash](https://www.trendtide.example/trends/global/DeepSeek%20Flash) | 500,000+ | 1,000%+ | 2 (US, JP) | IT 与科技 |',
            md,
        )
        self.assertNotIn('<script>', md)
        self.assertNotIn('[evil](javascript:', md)
        self.assertIn(r'\[evil\]', md)
        self.assertNotIn('evil.example.com', md)
        self.assertIn(
            '- [Cross-Timezone Match Converter](https://www.trendtide.example/tools/match-time)',
            md,
        )

    def test_fallback_origin_used_on_403_and_never_leaked_in_output(self):
        calls = []

        def fake_fetcher(url: str):
            calls.append(url)
            if url.startswith('https://www.trendtide.example'):
                raise HTTPError(url, 403, 'Forbidden', {}, io.BytesIO(b''))
            if '/api/global' in url:
                return SAMPLE_BOARD
            if '/api/tools' in url:
                raise HTTPError(url, 404, 'Not Found', {}, io.BytesIO(b''))
            raise AssertionError(f'Unexpected URL: {url}')

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / 'README.md'
            changed = radar.update_radar(
                public_site_url='https://www.trendtide.example',
                fallback_origin_url='https://secret-origin.up.railway.app',
                output_path=out,
                fetcher=fake_fetcher,
                now=datetime(2026, 12, 16, 1, 30, tzinfo=timezone.utc),
            )
            self.assertTrue(changed)
            text = out.read_text(encoding='utf-8')
            self.assertIn('https://www.trendtide.example', text)
            self.assertNotIn('secret-origin.up.railway.app', text)
            # Second identical run should be a no-op.
            changed_again = radar.update_radar(
                public_site_url='https://www.trendtide.example',
                fallback_origin_url='https://secret-origin.up.railway.app',
                output_path=out,
                fetcher=fake_fetcher,
                now=datetime(2026, 12, 16, 1, 30, tzinfo=timezone.utc),
            )
            self.assertFalse(changed_again)
            self.assertTrue(any('secret-origin.up.railway.app/api/global' in u for u in calls))

    def test_empty_board_fails_closed_without_clobbering_existing_readme(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / 'README.md'
            out.write_text('KEEP ME', encoding='utf-8')
            with self.assertRaises(ValueError):
                radar.update_radar(
                    public_site_url='https://www.trendtide.example',
                    output_path=out,
                    fetcher=lambda url: {'items': [], 'times': {}} if '/api/global' in url else None,
                )
            self.assertEqual(out.read_text(encoding='utf-8'), 'KEEP ME')

    def test_error_message_redacts_fallback_origin(self):
        def failing_fetcher(url: str):
            raise OSError(f'Connection refused: {url}')

        with self.assertRaises(RuntimeError) as ctx:
            radar.fetch_with_fallback(
                '/api/global',
                public_origin='https://www.trendtide.example',
                fallback_origin='https://secret-origin.up.railway.app',
                fetcher=failing_fetcher,
            )
        self.assertNotIn('secret-origin.up.railway.app', str(ctx.exception))
        self.assertNotIn('secret-origin.up.railway.app', ''.join(__import__('traceback').format_exception(ctx.exception)))


    def test_invalid_board_does_not_overwrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / 'README.md'
            out.write_text('KEEP', encoding='utf-8')
            for board in (None, {}, {'items': [None, {}, {'term': '  '}]}):
                with self.subTest(board=board), self.assertRaises(ValueError):
                    radar.update_radar('https://example.com', output_path=out,
                                       fetcher=lambda url: board)
                self.assertEqual(out.read_text(encoding='utf-8'), 'KEEP')

    def test_url_cannot_break_markdown_link(self):
        for url in ('/x)\n[evil](javascript:alert(1)', '/x|y', '//evil.example/x',
                    'javascript:alert(1)', 'https://evil.example/x', 'http://[bad'):
            with self.subTest(url=url):
                self.assertIsNone(radar.safe_public_url(url, 'https://example.com'))
        self.assertEqual(radar.safe_public_url('/safe?q=1', 'https://example.com'),
                         'https://example.com/safe?q=1')

    def test_5xx_fallback_and_default_endpoints(self):
        calls = []
        def fetch(url):
            calls.append(url)
            if url.startswith('https://public.example'):
                raise HTTPError(url, 503, 'Unavailable', {}, None)
            return SAMPLE_BOARD if '/api/global' in url else []
        with tempfile.TemporaryDirectory() as tmp:
            radar.update_radar('https://public.example', 'https://secret.example',
                               output_path=Path(tmp) / 'README.md', fetcher=fetch)
        self.assertEqual(calls, [
            'https://public.example/api/global?hours=24&limit=10',
            'https://secret.example/api/global?hours=24&limit=10',
            'https://public.example/api/tools', 'https://secret.example/api/tools'])


if __name__ == '__main__':
    unittest.main()
