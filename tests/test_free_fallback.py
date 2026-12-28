"""免费备用站仅处理已有订阅的增量和失败详情。"""

import asyncio

import httpx
import pytest


def client(module, handler, **kwargs):
    api = module.TwitterAPI(provider="fxtwitter", free_fallback=True, **kwargs)
    for source in [api, *api.fallbacks]:
        source._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return api


def timeline(*ids, author="demo", bottom=""):
    return httpx.Response(200, json={
        "code": 200, "cursor": {"bottom": bottom},
        "results": [
            {"type": "status", "id": str(i), "author": {"screen_name": author}, "text": str(i)}
            for i in ids
        ],
    })


def nitter(*ids, author="demo"):
    return httpx.Response(200, text="".join(
        f'<div class="timeline-item"><a class="tweet-link" href="/{author}/status/{i}"></a></div>'
        for i in ids
    ))


@pytest.mark.asyncio
async def test_primary_recovers_and_detail_is_cached(api_module):
    hosts = []
    recovered = False

    def handle(req):
        hosts.append(req.url.host)
        if req.url.host == "api.fxtwitter.com":
            return timeline(103, 102) if recovered else httpx.Response(404)
        return timeline(102, 101, 100)

    api = client(api_module, handle)
    try:
        items = await api.get_user_timeline_items("demo", "100")
        assert [i["tweet_id"] for i in items] == ["101", "102"]
        assert (await api.get_tweet("demo", "101"))["text"] == "101"
        recovered = True
        assert [i["tweet_id"] for i in await api.get_user_timeline_items("demo", "102")] == ["103"]
        assert hosts == ["api.fxtwitter.com", "api-canary.fxtwitter.com", "api.fxtwitter.com"]
    finally:
        await api.close()
    assert all(s._client is None for s in api.fallbacks)


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["empty", "gap", "author", "challenge", "partial"])
async def test_unusable_mirror_never_reports_success(api_module, bad):
    hosts = []

    def handle(req):
        hosts.append(req.url.host)
        if req.url.host == "api.fxtwitter.com":
            return httpx.Response(404)
        if req.url.host == "api-canary.fxtwitter.com":
            return timeline(105, 104)
        return {
            "empty": nitter(), "gap": nitter(105, 104), "author": nitter(103, 100, author="other"),
            "challenge": httpx.Response(200, text="<title>checking</title>"),
            "partial": httpx.Response(200, text=nitter(101, 100).text + '<div class="timeline-item"></div>'),
        }[bad]

    api = client(api_module, handle)
    try:
        for _ in range(2):
            with pytest.raises(api_module.TwitterTimelineError):
                await api.get_user_timeline_items("demo", "100")
        assert hosts == ["api.fxtwitter.com", "api-canary.fxtwitter.com", "nitter.net", "api.fxtwitter.com"]
        assert not api._status_cache
    finally:
        await api.close()


@pytest.mark.asyncio
async def test_partial_primary_restarts_at_mirror_and_deduplicates(api_module):
    def handle(req):
        if req.url.host == "api.fxtwitter.com":
            if "cursor" in req.url.params:
                return httpx.Response(404)
            return timeline(105, bottom="page2")
        if req.url.host == "api-canary.fxtwitter.com":
            assert "cursor" not in req.url.params
            return httpx.Response(500)
        if req.url.path.endswith("/status/101"):
            return httpx.Response(200, text=(
                '<div class="main-tweet"><span class="tweet-date"><a href="/demo/status/101"></a></span>'
                '<div class="tweet-content media-body">hello</div></div>'
            ))
        return nitter(102, 102, 101, 100, 99)

    api = client(api_module, handle, fallback_nitter_url="https://nitter.net/")
    try:
        assert len(api.fallbacks) == 2
        items = await api.get_user_timeline_items("demo", "100")
        assert [i["tweet_id"] for i in items] == ["101", "102"]
        assert "105" not in api._status_cache
        assert (await api.get_tweet("demo", "101"))["text"] == "hello"
        assert await api.get_user_timeline_items("demo", "102") == []
    finally:
        await api.close()


@pytest.mark.asyncio
async def test_cancel_and_new_subscription_do_not_contact_extra_sources(api_module):
    assert not api_module.TwitterAPI(provider="fxtwitter").fallbacks
    assert not api_module.TwitterAPI(free_fallback=True).fallbacks
    hosts = []

    def handle(req):
        hosts.append(req.url.host)
        if len(hosts) == 1:
            return httpx.Response(404)
        raise asyncio.CancelledError

    api = client(api_module, handle)
    try:
        with pytest.raises(api_module.TwitterTimelineError):
            await api.get_user_timeline_items("demo")
        with pytest.raises(asyncio.CancelledError):
            await api.get_user_timeline_items("demo", "100")
        assert hosts == ["api.fxtwitter.com"] * 2
    finally:
        await api.close()


@pytest.mark.asyncio
async def test_fallback_polls_despite_failed_initial_probe(provider_plugin_module):
    plugin = provider_plugin_module.TwitterPlugin(
        object(), {"basic": {"twitter_data_provider": "fxtwitter", "twitter_free_fallback": True}},
    )
    assert plugin.twitter_api.kwargs["free_fallback"]
    plugin.twitter_api.fallbacks = [object()]
    plugin._running = True
    calls = []

    async def once():
        calls.append(True)
        plugin._running = False

    plugin._check_all_subscriptions = once
    await asyncio.wait_for(plugin._poll_tweets(), 1)
    assert calls == [True]


@pytest.mark.asyncio
async def test_primary_rate_limit_does_not_block_other_subscriptions(api_module):
    calls = []

    def handle(req):
        calls.append(req.url.host)
        if req.url.host == "api.fxtwitter.com":
            return httpx.Response(429, headers={"Retry-After": "600"})
        return timeline(102, 100, author=req.url.path.split("/")[-2])

    api = client(api_module, handle)
    try:
        for user in ("demo", "second"):
            items = await api.get_user_timeline_items(user, "100")
            assert [i["tweet_id"] for i in items] == ["102"]
        assert calls == ["api.fxtwitter.com"] + ["api-canary.fxtwitter.com"] * 2
    finally:
        await api.close()
