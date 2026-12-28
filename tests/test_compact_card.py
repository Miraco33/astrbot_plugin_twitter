import sys
from types import SimpleNamespace

import pytest
from support.fakes import (
    MediaImage,
    Nodes,
    Plain,
    _delivery_settings,
    _message_settings,
)


def renderer(module):
    return sys.modules[f"{module.__package__}.twitter_renderer"]


@pytest.mark.asyncio
@pytest.mark.parametrize("pictures", ["none", "main", "quote", "disabled"])
async def test_compact_delivery(media_plugin_module, monkeypatch, pictures):
    plugin = media_plugin_module
    calls = []

    async def render(*args):
        return b"card"

    async def send(_umo, message):
        calls.append(message.chain)
        return True

    monkeypatch.setattr(renderer(plugin), "render_compact_card", render)
    service = plugin.TweetMessageService(
        object(), object(), None, _message_settings(
            plugin, text_render_mode="compact", include_tweet_link=True,
            pre_download_media=False, send_media_separately=pictures != "disabled",
        ),
    )
    delivery = plugin.TweetDeliveryService(
        SimpleNamespace(send_message=send), object(), service,
        _delivery_settings(plugin, use_node=True),
    )
    tweet = {"tweet_id": "42", "text": "original", "quote": {"text": "quoted"}}
    urls = ["https://example.com/a.jpg", "https://example.com/b.jpg"]
    if pictures != "none":
        (tweet["quote"] if pictures == "quote" else tweet)["images"] = urls
    assert await delivery.send_to_subscriber("session", "author", tweet, {}, "Author")
    assert len(calls) == 1
    chain = calls[0]
    if pictures in {"main", "quote"}:
        assert len(chain) == 1 and isinstance(chain[0], Nodes)
        nodes = chain[0].nodes
        assert [n.content[0].file for n in nodes[1:]] == urls
        chain = nodes[0].content
    assert [type(c) for c in chain] == [MediaImage, Plain]
    assert chain[0].data == b"card"
    assert chain[1].text == "\nhttps://x.com/author/status/42"


def test_compact_html(media_plugin_module):
    pytest.importorskip("jinja2")
    html = renderer(media_plugin_module).compact_card_html(
        "a", {"text": "<script>bad()</script>", "date": "2026-12-27 11:44:30+08:00",
              "quote": {"username": "b", "text": "仅一次", "translated_text": "仅一次"}},
        "译文", None,
    )
    assert "2026/12/27 11:44" in html and "引用 @b" in html
    assert html.count("仅一次") == 1
    assert "<script>" not in html and html.index("译文") < html.index("&lt;script&gt;")


@pytest.mark.asyncio
@pytest.mark.parametrize("failed", [False, True])
async def test_compact_reply_and_render_fallback(media_plugin_module, monkeypatch, failed):
    plugin = media_plugin_module

    class API:
        provider = "fxtwitter"

        async def get_tweet_translation(self, *_args):
            return {"text": "中文"}

        async def get_reply_context(self, parent, lang):
            assert (parent, lang) == ("12", "zh")
            if failed:
                raise TimeoutError
            return {"text": "parent", "translated_text": "上文"}

    async def render(*args):
        raise RuntimeError("renderer unavailable")

    monkeypatch.setattr(renderer(plugin), "render_compact_card", render)
    service = plugin.TweetMessageService(
        object(), API(), None, _message_settings(
            plugin, text_render_mode="compact", translate_enabled=True, translate_method="x",
        ),
    )
    tweet = {"text": "hi", "replying_to": {"screen_name": "b", "status": "12"}}
    text, model = await service.maybe_translate(tweet, "session")
    assert (text, model) == ("中文", "X")
    assert tweet["replying_to"].get("translated_text") == (None if failed else "上文")
    chain = await service.build_message_chain("author", tweet, translated_text=text)
    assert "中文" in chain[0].text


@pytest.mark.asyncio
@pytest.mark.parametrize("sensitive", [False, True])
async def test_compact_reply_filters_parent(api_module, sensitive):
    api = api_module.TwitterAPI(provider="fxtwitter")

    async def request(path, params):
        assert path == "2/status/12" and params == {"lang": "zh"}
        return {"status": {"id": "12", "type": "status", "possibly_sensitive": sensitive,
                           "text": "parent", "translation": {"text": "上文"}}}

    api._request_fxtwitter_json = request
    result = await api.get_reply_context("12", "zh")
    assert result == (None if sensitive else {"text": "parent", "translated_text": "上文"})
