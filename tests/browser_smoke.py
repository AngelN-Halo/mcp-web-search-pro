"""Run inside the search service. No internet connection or API keys needed."""
import asyncio
import os
from playwright.async_api import BrowserType
from unittest.mock import patch

import server


async def check():
    assert os.geteuid() != 0
    url = 'https://example.org/'
    body = b'<title>Before</title><script>document.title = "Rendered " + (6*7)</script><p>Browser check</p>'
    async def fixture(target, *args):
        assert target == url
        return server.FetchPayload(url, 'text/html', body, 200)
    launch = BrowserType.launch

    async def checked_launch(browser_type, **options):
        assert options.get('chromium_sandbox') is True
        assert '--no-sandbox' not in options.get('args', [])
        return await launch(browser_type, **options)

    with patch.object(BrowserType, 'launch', checked_launch), patch.object(server, '_assert_public_url'), patch.object(server, '_safe_get', fixture):
        result = await server._render_document(url, 100, 15)
    assert result['title'] == 'Rendered 42', result['title']
    print('Non-root Chromium executed JavaScript through the application renderer.')


if __name__ == '__main__':
    asyncio.run(check())
