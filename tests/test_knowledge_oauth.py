"""OAuth flow and refresh tests for knowledge connectors."""

from __future__ import annotations

import datetime as dt
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from test_knowledge_helpers import (
    CasFailStore,
    is_app_err_kind,
    json_response,
    set_transport,
)

from hhcortex import apperr
from hhcortex.domain import constants as dc
from hhcortex.domain import models as dm
from hhcortex.knowledge import connector_common as cc
from hhcortex.knowledge import crypto, oauth, oauth_discovery
from hhcortex.knowledge import service_oauth as so
from hhcortex.knowledge.service import ConnectorInput, Service


@pytest.fixture(autouse=True)
def _allow_loopback(monkeypatch):
    monkeypatch.setattr(oauth, "oauth_allow_loopback_for_test", True)
    yield
    cc.native_http_transport_factory = None


def test_oauth_discovery_helpers_and_fallbacks():
    hdr = (
        'Bearer realm="example, inc", error="bad \\"quote\\"", '
        "resource_metadata=https://a.example/rm, xresource_metadata=https://bad"
    )
    assert oauth_discovery.parse_auth_param(hdr, "realm") == "example, inc"
    assert oauth_discovery.parse_auth_param(hdr, "error") == 'bad "quote"'
    assert oauth_discovery.parse_auth_param(hdr, "resource_metadata") == "https://a.example/rm"
    assert oauth_discovery.parse_auth_param("xresource_metadata=1", "resource_metadata") == ""
    assert oauth_discovery.parse_auth_param("", "realm") == ""

    assert (
        oauth_discovery.canonical_resource("HTTPS://User:Pass@MCP.Example.COM?k=1#frag")
        == "https://mcp.example.com/?k=1"
    )
    assert oauth_discovery.canonical_resource("not-a-url") == "not-a-url"


async def test_oauth_discovery_well_known_oidc_probe_and_dcr():
    base = "https://127.0.0.1:27124"
    mode = {"m": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/mcp":
            if mode["m"] == 1:
                return httpx.Response(200)
            return httpx.Response(
                401, headers={"WWW-Authenticate": f'Bearer resource_metadata="{base}/rm-bad"'}
            )
        if path == "/rm-bad":
            return httpx.Response(404)
        if path == "/rm-good":
            return json_response({"authorization_servers": [base + "/auth"]})
        if path == "/.well-known/oauth-protected-resource/mcp":
            if mode["m"] == 2:
                return httpx.Response(404)
            return json_response({"authorization_servers": [base]})
        if path == "/.well-known/oauth-protected-resource":
            return httpx.Response(404)
        if path == "/.well-known/oauth-authorization-server":
            return httpx.Response(404)
        if path == "/.well-known/openid-configuration":
            if mode["m"] == 3:
                return json_response(
                    {
                        "authorization_endpoint": "javascript:alert(1)",
                        "token_endpoint": base + "/token",
                    }
                )
            if mode["m"] == 4:
                return json_response({"authorization_endpoint": base + "/authz"})
            return json_response(
                {"authorization_endpoint": base + "/authz", "token_endpoint": base + "/token"}
            )
        if path == "/register":
            m = mode["m"]
            if m == 5:
                return json_response({"error_description": "redirect_uri rejected"}, status=400)
            if m == 6:
                return httpx.Response(500)
            if m == 7:
                return httpx.Response(200, text="{bad-json")
            if m == 8:
                return json_response({"error": "invalid_client_metadata"})
            if m == 9:
                return json_response({"client_secret": "only-secret"})
            return json_response({"client_id": "dcr-id-1"})
        return httpx.Response(404)

    set_transport(handler)
    with pytest.raises(RuntimeError):
        await oauth_discovery.discover_protected_resource("not-valid", "")
    rm_hdr = await oauth_discovery.discover_protected_resource(
        base + "/mcp", f'Bearer resource_metadata="{base}/rm-good"'
    )
    assert rm_hdr.authorization_servers == [base + "/auth"]
    rm_wk = await oauth_discovery.discover_protected_resource(
        base + "/mcp", f'Bearer resource_metadata="{base}/rm-bad"'
    )
    assert rm_wk.authorization_servers == [base]
    mode["m"] = 2
    rm_origin = await oauth_discovery.discover_protected_resource(base + "/mcp", "")
    assert rm_origin.authorization_servers == [base]
    mode["m"] = 0

    with pytest.raises(RuntimeError):
        await oauth_discovery.discover_auth_server("bad")
    as_meta = await oauth_discovery.discover_auth_server(base)
    assert as_meta.issuer == base and as_meta.token_endpoint == base + "/token"
    mode["m"] = 3
    with pytest.raises(Exception, match="http/https"):
        await oauth_discovery.discover_auth_server(base)
    mode["m"] = 4
    with pytest.raises(Exception, match="缺少 endpoint"):
        await oauth_discovery.discover_auth_server(base)
    mode["m"] = 0

    assert "resource_metadata" in await oauth_discovery.probe_www_authenticate(base + "/mcp")
    mode["m"] = 1
    assert await oauth_discovery.probe_www_authenticate(base + "/mcp") == ""
    mode["m"] = 0

    with pytest.raises(ValueError):
        await oauth_discovery.register_client("javascript:alert(1)", "https://cb", "")
    for m in (5, 6, 7, 8, 9):
        mode["m"] = m
        with pytest.raises(RuntimeError):
            await oauth_discovery.register_client(base + "/register", "https://cb", "")
    mode["m"] = 0
    reg = await oauth_discovery.register_client(base + "/register", "https://cb", "")
    assert reg.client_id == "dcr-id-1"
    assert reg.token_endpoint_auth_method == oauth.OAuthAuthMethodBasic


async def test_oauth_core_helpers_state_token_and_http(monkeypatch):
    monkeypatch.setenv("AGENTFLOW_SESSION_SECRET", "core-oauth-test-secret")
    monkeypatch.setenv("HHCORTEX_OAUTH_TENCENT_DOCS_CLIENT_ID", "td-cid")
    monkeypatch.setenv("HHCORTEX_OAUTH_TENCENT_DOCS_CLIENT_SECRET", "td-sec")
    monkeypatch.setenv("HHCORTEX_OAUTH_TENCENT_DOCS_SCOPES", "all, doc:read")

    assert oauth.find_oauth_preset("FEISHU")[1] is True
    assert oauth.find_oauth_preset("unknown")[1] is False
    app = oauth.env_oauth_app("tencent-docs")
    assert app.client_id == "td-cid" and app.client_secret == "td-sec"
    assert len(app.scopes) == 2

    key = oauth.oauth_state_secret()
    valid = oauth.sign_state(
        key,
        oauth.OAuthStatePayload(nonce="n1", exp=int(dt.datetime.now(dt.UTC).timestamp()) + 60),
    )
    assert oauth.verify_oauth_state_nonce(valid) == "n1"
    with pytest.raises(ValueError):
        oauth.verify_state_at(key, "bad", dt.datetime.now(dt.UTC))
    with pytest.raises(ValueError):
        oauth.verify_state_at(key, valid + "0", dt.datetime.now(dt.UTC))
    expired = oauth.sign_state(key, oauth.OAuthStatePayload(nonce="n1", exp=100))
    with pytest.raises(ValueError):
        oauth.verify_state_at(key, expired, dt.datetime.fromtimestamp(200, tz=dt.UTC))

    h, p = oauth.oauth_token_header(
        dm.KnowledgeConnectorConfig(extra={"oauthTokenHeader": "X-UAT", "oauthTokenPrefix": ""})
    )
    assert (h, p) == ("X-UAT", "")
    monkeypatch.setenv("HHCORTEX_OAUTH_CIMD_ENABLED", "")
    assert oauth.cimd_client_id("https://app.example.com") == ""
    monkeypatch.setenv("HHCORTEX_OAUTH_CIMD_ENABLED", "1")
    assert oauth.cimd_client_id("http://app.example.com") == ""
    assert (
        oauth.cimd_client_id("https://app.example.com/")
        == "https://app.example.com/oauth-client-metadata.json"
    )
    assert oauth.parse_secret_expiry("") is None
    assert oauth.parse_secret_expiry("bad") is None
    assert oauth.parse_secret_expiry("2026-11-27T10:00:00.123456Z") is not None

    for raw in (
        b"{bad",
        b'{"code":1001,"msg":"bad"}',
        b'{"error":"invalid_grant","error_description":"expired"}',
        b'{"ok":true}',
    ):
        with pytest.raises(RuntimeError):
            oauth.parse_token_response(raw)
    parsed = oauth.parse_token_response(b'{"access_token":"at-1","expires_in_seconds":"120"}')
    assert parsed.expires_in == 120

    with pytest.raises(ValueError):
        await oauth.exchange_token(oauth.TokenRequest())

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/token-err":
            return json_response({"error_description": "bad code"}, status=400)
        if path == "/cross":
            return httpx.Response(302, headers={"Location": "https://other.example.com/steal"})
        if path == "/loop":
            return httpx.Response(302, headers={"Location": "/loop"})
        return httpx.Response(200)

    set_transport(handler)
    with pytest.raises(Exception, match="bad code"):
        await oauth.exchange_token(
            oauth.TokenRequest(token_url="https://127.0.0.1:27124/token-err", code="c1")
        )
    with pytest.raises(Exception, match="跨源重定向"):
        await oauth.oauth_fetch("GET", "https://127.0.0.1:27124/cross")
    with pytest.raises(Exception, match="重定向次数过多"):
        await oauth.oauth_fetch("GET", "https://127.0.0.1:27124/loop")


async def test_service_oauth_error_paths_cimd_callback_and_cas(monkeypatch):
    monkeypatch.setenv("AGENTFLOW_SESSION_SECRET", "svc-oauth-extra-secret")
    monkeypatch.setenv("HHCORTEX_OAUTH_CIMD_ENABLED", "")
    base = "https://127.0.0.1:27124"
    token_mode = {"m": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path in (
            "/.well-known/oauth-protected-resource",
            "/.well-known/oauth-protected-resource/mcp",
        ):
            return json_response({"authorization_servers": [base]})
        if path == "/.well-known/oauth-authorization-server":
            return json_response(
                {
                    "issuer": base,
                    "authorization_endpoint": base + "/authorize?prompt=consent",
                    "token_endpoint": base + "/token",
                    "client_id_metadata_document_supported": True,
                }
            )
        if path == "/token":
            if token_mode["m"] == 1:
                return json_response({"access_token": ""})
            return json_response(
                {"access_token": "at-new", "refresh_token": "rt-new", "expires_in": 3600}
            )
        return httpx.Response(404)

    set_transport(handler)
    store = CasFailStore()
    svc = Service(store, new_id=lambda: "id1")
    ctx = None

    cases = [
        (None, oauth.OAuthAuthMethodPost, False),
        (["client_secret_basic", "none"], oauth.OAuthAuthMethodBasic, False),
        (["client_secret_post"], oauth.OAuthAuthMethodPost, False),
        (["none"], oauth.OAuthAuthMethodNone, False),
        (["private_key_jwt"], "", True),
    ]
    for supported, want, err in cases:
        if err:
            with pytest.raises(apperr.AppError):
                svc._pick_token_auth_method(supported)
        else:
            assert svc._pick_token_auth_method(supported) == want

    with pytest.raises(apperr.AppError) as exc:
        await svc.start_oauth(ctx, 1, "missing", "https://app.example.com")
    assert is_app_err_kind(exc.value, apperr.Kind.NOT_FOUND)

    non_oauth = await svc.create_connector(
        ctx,
        1,
        ConnectorInput(
            name="Plain",
            type=dc.ConnectorTypeMCP,
            endpoint=base + "/mcp",
            secret=dm.KnowledgeConnectorSecret(token="plain-tok"),
        ),
    )
    with pytest.raises(apperr.AppError) as exc:
        await svc.start_oauth(ctx, 1, non_oauth.id, "https://app.example.com")
    assert is_app_err_kind(exc.value, apperr.Kind.INVALID)
    sec = await svc.ensure_valid_secret(ctx, 1, non_oauth.id, False, "")
    assert sec.auth_type == dc.ConnectorAuthBearer and sec.token == "plain-tok"

    auto_conn = await svc.create_connector(
        ctx,
        1,
        ConnectorInput(
            id="kc-auto",
            name="Auto MCP",
            type=dc.ConnectorTypeMCP,
            endpoint=base + "/mcp",
            config=dm.KnowledgeConnectorConfig(extra={"oauthMode": so.OAuthModeAuto}),
        ),
    )
    with pytest.raises(apperr.AppError) as exc:
        await svc.start_oauth(ctx, 1, auto_conn.id, "")
    assert is_app_err_kind(exc.value, apperr.Kind.INVALID)
    with pytest.raises(apperr.AppError) as exc:
        await svc.start_oauth(ctx, 1, auto_conn.id, "https://app.example.com")
    assert is_app_err_kind(exc.value, apperr.Kind.INVALID)

    monkeypatch.setenv("HHCORTEX_OAUTH_CIMD_ENABLED", "1")
    auth_url, _redirect = await svc.start_oauth(ctx, 1, auto_conn.id, "https://app.example.com")
    assert "?prompt=consent&" in auth_url and "oauth-client-metadata.json" in auth_url
    state = parse_qs(urlsplit(auth_url).query)["state"][0]

    with pytest.raises(so.OAuthCallbackError):
        await svc.complete_oauth_callback(ctx, dc.ConnectorTypeMCP, "bad-state", "c", "")
    with pytest.raises(so.OAuthCallbackError) as cb:
        await svc.complete_oauth_callback(ctx, dc.ConnectorTypeNotion, state, "c", "")
    assert cb.value.code == so.OAuthCallbackCodeConnectorChanged
    with pytest.raises(so.OAuthCallbackError) as cb:
        await svc.complete_oauth_callback(ctx, dc.ConnectorTypeMCP, state, "c", "")
    assert cb.value.code == so.OAuthCallbackCodeStateInvalid

    auth_url2, _ = await svc.start_oauth(ctx, 1, auto_conn.id, "https://app.example.com")
    state2 = parse_qs(urlsplit(auth_url2).query)["state"][0]
    with pytest.raises(so.OAuthCallbackError) as cb:
        await svc.complete_oauth_callback(ctx, dc.ConnectorTypeMCP, state2, "", "access_denied")
    assert cb.value.code == so.OAuthCallbackCodeFailed
    auth_url3, _ = await svc.start_oauth(ctx, 1, auto_conn.id, "https://app.example.com")
    state3 = parse_qs(urlsplit(auth_url3).query)["state"][0]
    with pytest.raises(so.OAuthCallbackError) as cb:
        await svc.complete_oauth_callback(ctx, dc.ConnectorTypeMCP, state3, "", "")
    assert cb.value.code == so.OAuthCallbackCodeFailed

    with pytest.raises(apperr.AppError) as exc:
        await svc.ensure_valid_secret(ctx, 1, "missing", False, "")
    assert is_app_err_kind(exc.value, apperr.Kind.NOT_FOUND)
    with pytest.raises(apperr.AppError) as exc:
        await svc.ensure_valid_secret(ctx, 1, auto_conn.id, False, "")
    assert is_app_err_kind(exc.value, apperr.Kind.FORBIDDEN)

    expired_at = (dt.datetime.now(dt.UTC) - dt.timedelta(minutes=1)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    custom = await svc.create_connector(
        ctx,
        1,
        ConnectorInput(
            id="kc-cust",
            name="Custom OAuth",
            type=dc.ConnectorTypeMCP,
            endpoint=base + "/mcp",
            config=dm.KnowledgeConnectorConfig(
                extra={"oauthMode": oauth.OAuthModeCustom, "oauthTokenUrl": base + "/token"}
            ),
            secret=dm.KnowledgeConnectorSecret(
                token="at-old",
                refresh_token="rt-old",
                expires_at=expired_at,
                oauth_token_url=base + "/token",
                oauth_client_id="cid",
            ),
        ),
    )
    token_mode["m"] = 1
    with pytest.raises(apperr.AppError) as exc:
        await svc.ensure_valid_secret(ctx, 1, custom.id, False, "")
    assert is_app_err_kind(exc.value, apperr.Kind.UPSTREAM)
    token_mode["m"] = 0

    store.fail_secret_cas = 2
    with pytest.raises(apperr.AppError) as exc:
        await svc.ensure_valid_secret(ctx, 1, custom.id, False, "")
    assert is_app_err_kind(exc.value, apperr.Kind.CONFLICT)
    sec, = (await svc.ensure_valid_secret(ctx, 1, custom.id, False, ""),)
    assert sec.token == "at-new"
    sec2 = await svc.ensure_valid_secret(ctx, 1, custom.id, False, "")
    assert sec2.token == "at-new"

    assert len(svc.oauth_presets()) == 4
    decorated = await svc.get_connector(1, custom.id)
    assert decorated is not None and decorated.oauth_status == "authorized"
    raw_saved = store.items[custom.id]
    raw_saved.secret_enc = "corrupted"
    bad = svc._decorate_oauth(raw_saved)
    assert bad.oauth_status == "unauthorized"

    svc._put_pending(
        "expired-nonce",
        so.PendingOAuth(
            uid=1,
            connector_id=custom.id,
            expires_at=dt.datetime.now(dt.UTC) - dt.timedelta(seconds=1),
        ),
    )
    svc._clear_oauth_state(1, custom.id)
    assert "expired-nonce" not in svc.oauth_pending

    # A successful auto-flow callback persists the token and marks authorized.
    auth_url4, _ = await svc.start_oauth(ctx, 1, auto_conn.id, "https://app.example.com")
    state4 = parse_qs(urlsplit(auth_url4).query)["state"][0]
    saved = await svc.complete_oauth_callback(ctx, dc.ConnectorTypeMCP, state4, "code-1", "")
    assert saved == auto_conn.id
    opened = crypto.open_secret(1, auto_conn.id, store.items[auto_conn.id].secret_enc)
    assert opened.token == "at-new"
    fetched = await svc.get_connector(1, auto_conn.id)
    assert fetched is not None and fetched.oauth_status == "authorized"