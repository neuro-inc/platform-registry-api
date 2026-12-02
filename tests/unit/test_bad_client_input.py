import base64
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import aiohttp_remotes
import pytest
from aiohttp.test_utils import TestClient as _TestClient, TestServer as _TestServer
from aiohttp.web import Application, Request, Response, json_response
from jose import jwt
from neuro_auth_client import AuthClient

from platform_registry_api.api import UPSTREAM_CLIENT, V2Handler, setup_security
from platform_registry_api.config import (
    AdminClientConfig,
    AuthConfig,
    Config,
    ServerConfig,
    UpstreamRegistryConfig,
    UpstreamType,
)
from platform_registry_api.upstream_client import UpstreamV2ApiClient
from tests import _TestClientFactory


_TestServerFactory = Callable[[Application], Awaitable[_TestServer]]


def _jwt(claims: dict[str, Any]) -> str:
    return jwt.encode(claims, "secret", algorithm="HS256")


def _basic(token: str) -> dict[str, str]:
    raw = base64.b64encode(f"user:{token}".encode()).decode()
    return {"Authorization": f"Basic {raw}"}


class TestBadAuthIdentity:
    @pytest.fixture
    async def client(
        self,
        aiohttp_server: _TestServerFactory,
        aiohttp_client: _TestClientFactory,
    ) -> AsyncIterator[_TestClient[Request, Application]]:
        async def get_user(request: Request) -> Response:
            return json_response({"name": request.match_info["name"]})

        auth_app = Application()
        auth_app.router.add_get("/api/v1/users/{name}", get_user)
        auth_server = await aiohttp_server(auth_app)

        async def upstream_version(request: Request) -> Response:
            return json_response({})

        upstream_app = Application()
        upstream_app.router.add_get("/v2/", upstream_version)
        upstream_server = await aiohttp_server(upstream_app)
        config = Config(
            server=ServerConfig(),
            upstream_registry=UpstreamRegistryConfig(
                type=UpstreamType.BASIC,
                endpoint_url=upstream_server.make_url(""),
                project="testproject",
                basic_username="testuser",
                basic_password="testpassword",
            ),
            auth=AuthConfig(
                server_endpoint_url=auth_server.make_url(""), service_token="token"
            ),
            admin=AdminClientConfig(endpoint_url=None, token="token"),
            cluster_name="test-cluster",
        )
        async with (
            AuthClient(
                url=config.auth.server_endpoint_url, token=config.auth.service_token
            ) as auth_client,
            UpstreamV2ApiClient(config=config.upstream_registry) as upstream_client,
        ):
            app = Application()
            await aiohttp_remotes.setup(app, aiohttp_remotes.XForwardedRelaxed())
            setup_security(app, auth_client)
            v2_app = Application()
            V2Handler(app=v2_app, config=config).register(v2_app)
            v2_app[UPSTREAM_CLIENT] = upstream_client
            app.add_subapp("/v2", v2_app)
            yield await aiohttp_client(app)

    @pytest.mark.parametrize("claim", [123, 1.5, True, ["a"], {"a": "b"}], ids=repr)
    @pytest.mark.parametrize(
        "name", ["identity", "https://platform.neuromation.io/user"]
    )
    async def test_non_string_identity_claim(
        self,
        client: _TestClient[Request, Application],
        name: str,
        claim: Any,
    ) -> None:
        async with client.get("/v2/", headers=_basic(_jwt({name: claim}))) as resp:
            assert resp.status == 401

    @pytest.mark.parametrize(
        "authorization",
        [
            "Basic",
            "Basic !!!",
            "Basic dXNlcg==",
            "Basic " + base64.b64encode(b"user:").decode(),
            "Basic " + base64.b64encode(b"user:not-a-jwt").decode(),
            "Basic " + base64.b64encode(b"\xff\xfe:\xff").decode(),
            "Basic " + base64.b64encode(b"user:abc.def.ghi").decode(),
            "Bearer " + _jwt({"identity": "a"}),
            "Digest abc",
            "x" * 5000,
        ],
    )
    async def test_malformed_authorization_header(
        self, client: _TestClient[Request, Application], authorization: str
    ) -> None:
        async with client.get("/v2/", headers={"Authorization": authorization}) as resp:
            assert 400 <= resp.status < 500

    async def test_string_identity_claim_passes_authorization(
        self, client: _TestClient[Request, Application]
    ) -> None:
        headers = _basic(_jwt({"identity": "alice"}))
        async with client.get("/v2/", headers=headers) as resp:
            assert resp.status == 200

    @pytest.mark.parametrize("host", ["registry.example:abc", "registry.example:99999"])
    async def test_version_check_ignores_forwarded_host(
        self, client: _TestClient[Request, Application], host: str
    ) -> None:
        headers = _basic(_jwt({"identity": "alice"})) | {"X-Forwarded-Host": host}
        async with client.get("/v2/", headers=headers) as resp:
            assert resp.status == 200


class TestBadForwardedHost:
    @pytest.fixture
    def upstream_requests(self) -> list[str]:
        return []

    @pytest.fixture
    async def client(
        self,
        aiohttp_server: _TestServerFactory,
        aiohttp_client: _TestClientFactory,
        upstream_requests: list[str],
    ) -> AsyncIterator[_TestClient[Request, Application]]:
        async def handle(request: Request) -> Response:
            upstream_requests.append(request.path)
            return Response(
                status=202,
                headers={"Location": "http://upstream.example/v2/org/project/img/x"},
            )

        upstream_app = Application()
        upstream_app.router.add_route("*", "/v2/{tail:.+}", handle)
        upstream_server = await aiohttp_server(upstream_app)
        config = UpstreamRegistryConfig(
            type=UpstreamType.BASIC,
            endpoint_url=upstream_server.make_url(""),
            project="testproject",
            basic_username="testuser",
            basic_password="testpassword",
        )
        async with UpstreamV2ApiClient(config=config) as upstream_client:

            async def proxy(request: Request) -> Response:
                return await upstream_client.proxy_request(request)  # type: ignore[return-value]

            app = Application()
            await aiohttp_remotes.setup(app, aiohttp_remotes.XForwardedRelaxed())
            app.router.add_route(
                "*", r"/v2/{repo:.+}/{path_suffix:(tags|manifests|blobs)/.*}", proxy
            )
            yield await aiohttp_client(app)

    @pytest.mark.parametrize("host", ["registry.example:abc", "registry.example:99999"])
    async def test_invalid_forwarded_host_port(
        self,
        client: _TestClient[Request, Application],
        upstream_requests: list[str],
        host: str,
    ) -> None:
        headers = {"X-Forwarded-Host": host, "X-Forwarded-Proto": "https"}
        async with client.post(
            "/v2/org/project/img/blobs/uploads/", headers=headers
        ) as resp:
            assert resp.status == 400
        assert upstream_requests == []

    async def test_valid_forwarded_host_rewrites_location(
        self, client: _TestClient[Request, Application]
    ) -> None:
        headers = {"X-Forwarded-Host": "registry.example:5000"}
        async with client.post(
            "/v2/org/project/img/blobs/uploads/", headers=headers
        ) as resp:
            assert resp.status == 202
            assert resp.headers["Location"].startswith("http://registry.example:5000/")
