"""The OpenClaw proxy rewrites the control UI's root-absolute asset URLs to
/proxy/openclaw, stamps the mount base path, and pins upstream Accept-Encoding."""
from __future__ import annotations

import json
import re

import proxies

HTML = (
    '<!doctype html>\n'
    '<html data-openclaw-control-ui-base-path="" lang="en"><head>'
    '<link rel="icon" href="/favicon.svg" />'
    '<link rel="modulepreload" href="/assets/lit-runtime-B.js" />'
    '<link rel="stylesheet" href="/assets/control-ui-core-C.css" />'
    '<script type="module" src="/assets/index-A.js"></script>'
    "<script src='/assets/single-quoted.js'></script>"
    '<link href="//cdn.example/x.css" />'
    '<a href="https://docs.openclaw.ai/web/control-ui">docs</a>'
    '<img src="data:image/png;base64,AAAA" />'
    '<img data-src="/lazy.png" />'
    '<script>a.href="/login";b.src="/x.js"</script>'
    '</head><body></body></html>'
)


def test_root_absolute_href_and_src_get_the_prefix():
    out = proxies._rewrite_openclaw_html(HTML)
    assert 'href="/proxy/openclaw/favicon.svg"' in out
    assert 'href="/proxy/openclaw/assets/lit-runtime-B.js"' in out
    assert 'href="/proxy/openclaw/assets/control-ui-core-C.css"' in out
    assert 'src="/proxy/openclaw/assets/index-A.js"' in out
    assert "src='/proxy/openclaw/assets/single-quoted.js'" in out


def test_non_root_urls_are_left_alone():
    out = proxies._rewrite_openclaw_html(HTML)
    assert 'href="//cdn.example/x.css"' in out
    assert 'href="https://docs.openclaw.ai/web/control-ui"' in out
    assert 'src="data:image/png;base64,AAAA"' in out
    assert 'data-src="/lazy.png"' in out
    assert 'a.href="/login";b.src="/x.js"' in out


def test_empty_base_path_is_stamped_with_the_prefix():
    out = proxies._rewrite_openclaw_html(HTML)
    assert 'data-openclaw-control-ui-base-path="/proxy/openclaw"' in out


def test_configured_base_path_is_not_overwritten():
    html = HTML.replace('data-openclaw-control-ui-base-path=""', 'data-openclaw-control-ui-base-path="/claw"')
    out = proxies._rewrite_openclaw_html(html)
    assert 'data-openclaw-control-ui-base-path="/claw"' in out


def test_rewrite_is_idempotent():
    once = proxies._rewrite_openclaw_html(HTML)
    assert proxies._rewrite_openclaw_html(once) == once


IMPORTMAP = (
    '<head><script type="importmap" data-cfasync="false">{"imports":{'
    '"/assets/_1___.css":"/assets/control-ui-connection-l4.css",'
    '"./rel.js":"/assets/rel-R.js",'
    '"//cdn.example/x.js":"https://cdn.example/y.js",'
    '"/proxy/openclawx/a.js":"/proxy/openclaw/assets/done-D.js"},'
    '"scopes":{"/assets/":{"/assets/s.js":"/assets/s-S.js"}},'
    '"integrity":{"/assets/rel-R.js":"sha384-abc"}}</script>'
    '<script>var p="/assets/inline.js"</script></head>'
)


def _map(out, n=0):
    return json.loads(re.findall(r'type=["\']?importmap["\']?(?=[\s/>])[^>]*>(.*?)</script>', out, re.S | re.I)[n])


def test_importmap_values_get_the_prefix_and_root_keys_gain_a_prefixed_copy():
    m = _map(proxies._rewrite_openclaw_html(IMPORTMAP))
    imp = m["imports"]
    assert imp["/assets/_1___.css"] == "/proxy/openclaw/assets/control-ui-connection-l4.css"
    assert imp["/proxy/openclaw/assets/_1___.css"] == "/proxy/openclaw/assets/control-ui-connection-l4.css"
    assert imp["./rel.js"] == "/proxy/openclaw/assets/rel-R.js"
    assert imp["//cdn.example/x.js"] == "https://cdn.example/y.js"
    assert imp["/proxy/openclaw/proxy/openclawx/a.js"] == "/proxy/openclaw/assets/done-D.js"
    assert m["scopes"]["/proxy/openclaw/assets/"]["/proxy/openclaw/assets/s.js"] == "/proxy/openclaw/assets/s-S.js"
    assert m["scopes"]["/assets/"]["/assets/s.js"] == "/proxy/openclaw/assets/s-S.js"
    assert m["integrity"]["/proxy/openclaw/assets/rel-R.js"] == "sha384-abc"


def test_importmap_rewrite_leaves_other_scripts_and_is_idempotent():
    out = proxies._rewrite_openclaw_html(IMPORTMAP)
    assert 'var p="/assets/inline.js"' in out
    assert proxies._rewrite_openclaw_html(out) == out


def test_importmap_attribute_shapes_and_several_maps():
    html = ("<script id=m type=importmap>{\"imports\" : {\"/a.js\" : \"/b.js\"}}</script>"
            "<script nonce='n' TYPE='importmap'>{\"imports\":{\"\\/c.js\":\"\\/d.js\"}}</script>"
            '<script type="importmap-shim">{"imports":{"/e.js":"/f.js"}}</script>')
    out = proxies._rewrite_openclaw_html(html)
    assert _map(out, 0)["imports"]["/proxy/openclaw/a.js"] == "/proxy/openclaw/b.js"
    assert _map(out, 1)["imports"]["/proxy/openclaw/c.js"] == "/proxy/openclaw/d.js"
    assert '"/e.js":"/f.js"' in out


def test_importmap_that_is_not_json_is_left_alone():
    html = '<script type="importmap">{not json "/a.js"}</script>'
    assert proxies._rewrite_openclaw_html(html) == html


def test_full_page_rewrites_attributes_map_and_base_path_together():
    out = proxies._rewrite_openclaw_html(HTML.replace("</head>", IMPORTMAP[6:-7] + "</head>"))
    assert 'src="/proxy/openclaw/assets/index-A.js"' in out
    assert 'data-openclaw-control-ui-base-path="/proxy/openclaw"' in out
    assert _map(out)["imports"]["/proxy/openclaw/assets/_1___.css"].startswith("/proxy/openclaw/")


def test_forward_headers_pin_accept_encoding_to_what_urllib3_decodes():
    from flask import Flask
    app = Flask(__name__)
    with app.test_request_context("/proxy/openclaw/", headers={
            "Host": "manager:5000", "Accept-Encoding": "gzip, deflate, br, zstd",
            "Cookie": "theme=dark", "Content-Length": "0", "Transfer-Encoding": "chunked"}):
        out = proxies._forward_headers()
    assert out["Accept-Encoding"] == "gzip, deflate"
    assert out.get("Cookie") == "theme=dark"
    for k in out:
        assert k.lower() not in ("host", "content-length", "transfer-encoding")


def test_ws_shim_dials_the_bridge_with_a_ticket_when_the_bridge_is_on():
    js = proxies._build_openclaw_ws_patch("10.0.0.5:18789", "18789", "wss://mgr:5446/ws/openclaw", "1.n.s")
    assert '"wss://mgr:5446/ws/openclaw"' in js
    assert 'Q=["1.n.s"]' in js
    assert "/api/openclaw-ws-ticket" in js
    assert "Q.shift()" in js
    assert "10\\.0\\.0\\.5:18789" in js  # gateway-host dials are caught too
    assert "$1" not in js  # no direct host rewrite


def test_ws_shim_rewrites_the_host_directly_without_a_bridge():
    js = proxies._build_openclaw_ws_patch("10.0.0.5:18789", "18789")
    assert "10.0.0.5:18789" in js
    assert "openclaw-ws-ticket" not in js


def test_openclaw_ws_url_for_browser_prefers_wss_on_https(monkeypatch):
    from types import SimpleNamespace
    monkeypatch.setattr(proxies, "settings", SimpleNamespace(manager=SimpleNamespace(ws_proxy_port=5444)))
    monkeypatch.setattr(proxies, "_deps", SimpleNamespace(
        wss_bridge_port=lambda: 5446, request_is_https=lambda: True, request_host_no_port=lambda: "mgr"))
    assert proxies.openclaw_ws_url_for_browser() == "wss://mgr:5446/ws/openclaw"
    proxies._deps.request_is_https = lambda: False
    assert proxies.openclaw_ws_url_for_browser() == "ws://mgr:5444/ws/openclaw"
    proxies.settings.manager.ws_proxy_port = 0
    assert proxies.openclaw_ws_url_for_browser() == ""


def test_link_header_targets_get_the_prefix():
    v = ('</assets/control-ui-connection-l4.css>; rel=preload; as=style; crossorigin, '
         '<//cdn.example/x.css>; rel=preload, <https://a.example/y.js>; rel=modulepreload, '
         '</proxy/openclaw/assets/done.css>; rel=preload, </proxy/openclawx/z.css>; rel=preload')
    out = proxies._rewrite_openclaw_link(v)
    assert '</proxy/openclaw/assets/control-ui-connection-l4.css>; rel=preload; as=style; crossorigin' in out
    assert '<//cdn.example/x.css>' in out
    assert '<https://a.example/y.js>' in out
    assert '</proxy/openclaw/assets/done.css>' in out
    assert '</proxy/openclaw/proxy/openclawx/z.css>' in out
    assert proxies._rewrite_openclaw_link(out) == out


def test_proxy_rewrites_the_upstream_link_header(monkeypatch):
    from flask import Flask

    class Upstream:
        status_code = 200
        headers = {"Content-Type": "text/css",
                   "Link": "</assets/control-ui-connection-l4.css>; rel=preload; as=style"}

        def iter_content(self, chunk_size=8192):
            return iter([b"a{}"])

    monkeypatch.setattr(proxies.requests, "request", lambda **kw: Upstream())
    app = Flask(__name__)
    with app.test_request_context("/proxy/openclaw/assets/x.css", headers={"Accept": "text/css"}):
        resp = proxies._proxy_openclaw("assets/x.css", "http://10.0.0.5:18789")
    assert resp.headers["Link"] == "</proxy/openclaw/assets/control-ui-connection-l4.css>; rel=preload; as=style"


def test_importmap_explicit_prefixed_key_wins_and_null_passes_through():
    html = ('<script type="importmap">{"imports":{"/assets/a.js":"/assets/a-1.js",'
            '"/proxy/openclaw/assets/a.js":"/proxy/openclaw/assets/a-2.js","/n.js":null}}</script>')
    imp = _map(proxies._rewrite_openclaw_html(html))["imports"]
    assert imp["/proxy/openclaw/assets/a.js"] == "/proxy/openclaw/assets/a-2.js"
    assert imp["/assets/a.js"] == "/proxy/openclaw/assets/a-1.js"
    assert imp["/n.js"] is None and imp["/proxy/openclaw/n.js"] is None


def test_importmap_output_cannot_close_its_script_tag():
    html = '<script type="importmap">{"imports":{"/a.js":"/x\\u003c/script\\u003e.js"}}</script><p>after</p>'
    out = proxies._rewrite_openclaw_html(html)
    assert out.count("</script>") == 1
    assert _map(out)["imports"]["/proxy/openclaw/a.js"] == "/proxy/openclaw/x</script>.js"


def test_data_type_attribute_is_not_an_importmap():
    html = '<script data-type="importmap">{"imports":{"/a.js":"/b.js"}}</script>'
    assert proxies._rewrite_openclaw_html(html) == html
