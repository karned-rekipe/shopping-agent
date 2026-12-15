from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID

from fastapi import HTTPException, Request
import pytest

from adapters.input.fastapi import dependencies as http_dependencies
from adapters.input.fastapi.security import (
    api_documentation_kwargs,
    auth_bypass_enabled,
    enforce_local_bypass_request,
    validate_security_mode,
)
from adapters.input.fastmcp import authorization
from adapters.input.fastmcp import dependencies as mcp_dependencies
from arclith.domain.models.tenant import AdapterTenantCoords, TenantContext as StorageContext
from domain.models.tenant_context import TenantContext

TENANT_A = "fc880718-cfc4-57e4-b7c5-2ceaad4199af"
TENANT_B = "dc18b14d-54b5-48a5-b865-2ea4f517e22f"
MEMBERSHIP_A = "8ec10692-f31b-5aba-9771-1b9da653c33e"


def _claims(*, roles: list[str] | None = None) -> dict[str, object]:
    return {
        "sub": "keycloak-user",
        "scope": "shopping-agent:invoke",
        "rekipe_tenants": {
            "schema_version": 1,
            "memberships": [
                {
                    "tenant_id": TENANT_A,
                    "membership_id": MEMBERSHIP_A,
                    "roles": roles or ["member"],
                    "version": 1,
                }
            ],
        },
    }


def _context(*, roles: frozenset[str] = frozenset({"member"})) -> TenantContext:
    return TenantContext(
        user_id="keycloak-user",
        tenant_id=UUID(TENANT_A),
        membership_id=UUID(MEMBERSHIP_A),
        roles=roles,
        request_id="request-a",
        scopes=frozenset({"shopping-agent:invoke"}),
    )


def _request(
    *,
    host: str = "127.0.0.1",
    tenant_id: str | None = TENANT_A,
) -> Request:
    headers = [(b"x-request-id", b"request-a")]
    if tenant_id is not None:
        headers.append((b"x-rekipe-tenant-id", tenant_id.encode()))
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/v1/agent_runs/",
            "headers": headers,
            "client": (host, 12345),
        }
    )


def _storage() -> StorageContext:
    return StorageContext(
        adapters={
            "mongodb": AdapterTenantCoords(
                params={
                    "uri": "mongodb://mongo",
                    "shopping_agent_db_name": "tenant_agent",
                }
            )
        }
    )


def _resolver(*, side_effect: Exception | None = None) -> MagicMock:
    resolver = MagicMock()
    resolver.resolve = AsyncMock(return_value=_storage(), side_effect=side_effect)
    return resolver


async def _enter_authenticated_request(
    request: Request,
    monkeypatch: pytest.MonkeyPatch,
    *,
    bypass: bool = False,
    resolver: MagicMock | None = None,
):
    monkeypatch.setattr(http_dependencies, "auth_bypass_enabled", lambda: bypass)
    monkeypatch.setattr(
        http_dependencies,
        "_get_header_tenant_resolver",
        lambda: resolver or _resolver(),
    )
    monkeypatch.setattr(http_dependencies, "refresh_vault_token_from_file", lambda: None)
    if bypass:
        monkeypatch.setattr(
            http_dependencies, "enforce_local_bypass_request", lambda request: None
        )
        monkeypatch.setenv("REKIPE_TENANT_ID", TENANT_A)
        monkeypatch.setenv("REKIPE_MEMBERSHIP_ID", MEMBERSHIP_A)
        monkeypatch.setenv("REKIPE_TENANT_URI", "foyer-demo")
    else:
        monkeypatch.setattr(
            http_dependencies,
            "_get_require_auth_fn",
            lambda: AsyncMock(return_value=_claims()),
        )
    generator = http_dependencies.require_authenticated_request(request, None)
    context = await anext(generator)
    return generator, context


async def test_http_request_authenticates_resolves_storage_and_cleans_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request = _request()
    generator, context = await _enter_authenticated_request(request, monkeypatch)
    assert context.tenant_id == UUID(TENANT_A)
    assert request.state.identity["sub"] == "keycloak-user"
    assert request.state.tenant_context == context
    await generator.aclose()


async def test_http_local_bypass_uses_only_configured_tenant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    generator, context = await _enter_authenticated_request(
        _request(), monkeypatch, bypass=True
    )
    assert context.user_id == "local-dev"
    await generator.aclose()

    with pytest.raises(HTTPException) as exc_info:
        await anext(
            http_dependencies.require_authenticated_request(
                _request(tenant_id=TENANT_B), None
            )
        )
    assert exc_info.value.status_code == 403


async def test_http_storage_failure_is_sanitized(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request = _request()
    with pytest.raises(HTTPException) as exc_info:
        await anext(
            (awaitable := http_dependencies.require_authenticated_request(request, None))
        )
    await awaitable.aclose()
    assert exc_info.value.status_code in {401, 503}

    failing = _resolver(side_effect=RuntimeError("vault secret"))
    with pytest.raises(HTTPException) as storage_error:
        await _enter_authenticated_request(request, monkeypatch, resolver=failing)
    assert storage_error.value.status_code == 503
    assert "vault secret" not in str(storage_error.value.detail)


async def test_http_dependency_guards_and_cached_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request = _request()
    request.state.identity = {"sub": "cached"}
    assert await http_dependencies.require_auth(request, None) == {"sub": "cached"}

    request.state.tenant_context = _context(roles=frozenset({"guest"}))
    await http_dependencies.inject_tenant_uri(request)
    with pytest.raises(HTTPException) as writer_error:
        await http_dependencies.require_writer(request)
    with pytest.raises(HTTPException) as admin_error:
        await http_dependencies.require_admin(request)
    assert writer_error.value.status_code == admin_error.value.status_code == 403

    request.state.tenant_context = _context(roles=frozenset({"admin"}))
    assert await http_dependencies.require_writer(request) == request.state.tenant_context
    assert await http_dependencies.require_admin(request) == request.state.tenant_context

    del request.state.tenant_context
    with pytest.raises(HTTPException, match="401"):
        await http_dependencies.inject_tenant_uri(request)

    monkeypatch.setattr(http_dependencies, "auth_bypass_enabled", lambda: True)
    monkeypatch.setattr(
        http_dependencies, "enforce_local_bypass_request", lambda request: None
    )
    request.state.identity = None
    assert (await http_dependencies.require_auth(request, None))["auth_disabled"] is True


async def test_issuer_decoder_and_storage_coordinate_errors() -> None:
    delegate = MagicMock()
    delegate.decode = AsyncMock(return_value={"iss": "https://issuer"})
    decoder = http_dependencies._IssuerValidatingDecoder(delegate, "https://issuer")
    assert await decoder.decode("token") == {"iss": "https://issuer"}

    delegate.decode.return_value = {"iss": "https://other"}
    with pytest.raises(ValueError, match="Issuer"):
        await decoder.decode("token")

    for storage in (
        StorageContext(),
        StorageContext(adapters={"mongodb": AdapterTenantCoords(params={})}),
    ):
        with pytest.raises(RuntimeError, match="absente"):
            http_dependencies._agent_storage_context(storage)


def test_local_runtime_policy_is_loopback_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("REKIPE_AUTH_DISABLED", raising=False)
    assert auth_bypass_enabled() is False
    validate_security_mode()
    assert api_documentation_kwargs("127.0.0.1") != {}

    monkeypatch.setenv("REKIPE_AUTH_DISABLED", "true")
    monkeypatch.setenv("REKIPE_ENVIRONMENT", "local")
    assert auth_bypass_enabled() is True
    assert api_documentation_kwargs("localhost") == {}
    enforce_local_bypass_request(_request())
    with pytest.raises(HTTPException, match="403"):
        enforce_local_bypass_request(_request(host="10.0.0.1"))


def _mcp_context(headers: dict[str, str] | None = None) -> MagicMock:
    ctx = MagicMock()
    request = SimpleNamespace(headers=headers or {})
    ctx.request_context = SimpleNamespace(request=request)
    ctx.request_id = "request-a"
    ctx.get_state = AsyncMock(return_value=None)
    ctx.set_state = AsyncMock()
    return ctx


async def test_mcp_oauth_scope_tenant_and_session_binding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = _mcp_context({"X-Rekipe-Tenant-Id": TENANT_A})
    token = SimpleNamespace(
        scopes=[authorization.INVOKE_SCOPE], claims=_claims()
    )
    monkeypatch.setattr(mcp_dependencies, "auth_bypass_enabled", lambda: False)
    monkeypatch.setattr(mcp_dependencies, "get_access_token", lambda: token)

    assert (await mcp_dependencies.require_auth_mcp(ctx))["sub"] == "keycloak-user"
    assert (await mcp_dependencies.require_writer_mcp(ctx))["sub"] == "keycloak-user"
    ctx.set_state.assert_awaited()

    token.scopes = []
    with pytest.raises(PermissionError, match="insufficient_scope"):
        await mcp_dependencies.require_auth_mcp(ctx)
    monkeypatch.setattr(mcp_dependencies, "get_access_token", lambda: None)
    with pytest.raises(PermissionError, match="authentication_required"):
        await mcp_dependencies.require_auth_mcp(ctx)


async def test_mcp_roles_local_bypass_and_invalid_tenant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    guest = _context(roles=frozenset({"guest"}))
    with patch.object(
        mcp_dependencies,
        "_logical_tenant_context",
        new=AsyncMock(return_value=(guest, {"sub": "user"})),
    ):
        with pytest.raises(PermissionError, match="forbidden_role"):
            await mcp_dependencies.require_writer_mcp(_mcp_context())
        with pytest.raises(PermissionError, match="forbidden_role"):
            await mcp_dependencies.require_admin_mcp(_mcp_context())

    monkeypatch.setattr(mcp_dependencies, "auth_bypass_enabled", lambda: True)
    monkeypatch.setattr(
        mcp_dependencies, "enforce_local_bypass_request", lambda request: None
    )
    monkeypatch.setenv("REKIPE_TENANT_ID", TENANT_A)
    monkeypatch.setenv("REKIPE_MEMBERSHIP_ID", MEMBERSHIP_A)
    context, identity = await mcp_dependencies._logical_tenant_context(_mcp_context())
    assert context.tenant_id == UUID(TENANT_A)
    assert identity["auth_disabled"] is True

    with pytest.raises(PermissionError, match="invalid_tenant"):
        await mcp_dependencies._logical_tenant_context(
            _mcp_context({"x-rekipe-tenant-id": TENANT_B})
        )


async def test_mcp_storage_resolution_and_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = _mcp_context()
    logical = AsyncMock(return_value=(_context(), {"sub": "user"}))
    monkeypatch.setattr(mcp_dependencies, "_logical_tenant_context", logical)
    monkeypatch.setattr(mcp_dependencies, "auth_bypass_enabled", lambda: False)
    monkeypatch.setattr(mcp_dependencies, "refresh_vault_token_from_file", lambda: None)
    monkeypatch.setattr(
        mcp_dependencies, "_get_header_tenant_resolver", lambda: _resolver()
    )
    assert (await mcp_dependencies.inject_tenant_uri(ctx)).tenant_id == UUID(TENANT_A)

    monkeypatch.setattr(
        mcp_dependencies,
        "_get_header_tenant_resolver",
        lambda: _resolver(side_effect=RuntimeError("vault secret")),
    )
    with pytest.raises(PermissionError, match="tenant_storage_unavailable"):
        await mcp_dependencies.inject_tenant_uri(ctx)

    empty_ctx = MagicMock()
    empty_ctx.request_context = None
    assert mcp_dependencies._extract_headers(empty_ctx) == {}
    with pytest.raises(RuntimeError, match="requis"):
        mcp_dependencies._required_local_value("MISSING_SECURITY_TEST_VALUE")


def test_mcp_authorization_helpers_and_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    assert authorization._valid_expiration(20, 10)
    assert not authorization._valid_expiration(True, 10)
    assert authorization._valid_future_date(None, 10)
    assert authorization._valid_future_date(10, 10)
    assert not authorization._valid_future_date(True, 10)

    monkeypatch.setenv("REKIPE_AUTH_DISABLED", "true")
    assert authorization.build_mcp_auth_provider() is None
    monkeypatch.setenv("REKIPE_AUTH_DISABLED", "false")
    monkeypatch.setenv("REKIPE_MCP_AUTH_REQUIRED_ROLE", "")
    with pytest.raises(RuntimeError, match="vide"):
        authorization.build_mcp_auth_provider()
