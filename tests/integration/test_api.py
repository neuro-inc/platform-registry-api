from collections.abc import Awaitable, Callable

import pytest
from neuro_auth_client import AuthClient, Permission
from yarl import URL

from platform_registry_api.api import create_app
from platform_registry_api.config import (
    AdminClientConfig,
    AuthConfig,
    Config,
    ServerConfig,
    UpstreamRegistryConfig,
)
from tests import _TestClientFactory
from tests.integration.conftest import _User


@pytest.fixture
def config(admin_token: str, cluster_name: str) -> Config:
    upstream_registry = UpstreamRegistryConfig(
        endpoint_url=URL("http://localhost:5002"),
        project="testproject",
        token_endpoint_url=URL("http://localhost:5001/auth"),
        token_service="upstream",
        token_endpoint_username="testuser",
        token_endpoint_password="testpassword",
    )
    auth = AuthConfig(
        server_endpoint_url=URL("http://localhost:5003"), service_token=admin_token
    )
    admin = AdminClientConfig(endpoint_url=URL("http://admin-api"), token=admin_token)
    return Config(
        server=ServerConfig(),
        upstream_registry=upstream_registry,
        auth=auth,
        admin=admin,
        cluster_name=cluster_name,
    )


class TestPing:
    async def test_ping(
        self, aiohttp_client: _TestClientFactory, config: Config
    ) -> None:
        app = await create_app(config)
        client = await aiohttp_client(app)
        async with client.get("/ping") as resp:
            assert resp.status == 200


class TestV2Api:
    async def test_unauthorized(
        self, aiohttp_client: _TestClientFactory, config: Config
    ) -> None:
        app = await create_app(config)
        client = await aiohttp_client(app)
        async with client.get("/v2/") as resp:
            assert resp.status == 401
            assert resp.headers["WWW-Authenticate"] == ('Basic realm="Docker Registry"')

    async def test_invalid_credentials(
        self, aiohttp_client: _TestClientFactory, config: Config
    ) -> None:
        app = await create_app(config)
        client = await aiohttp_client(app)
        headers = {"Authorization": "Basic ab"}
        async with client.get("/v2/", headers=headers) as resp:
            assert resp.status == 400

    async def test_version_check(
        self,
        aiohttp_client: _TestClientFactory,
        config: Config,
        regular_user_factory: Callable[[], Awaitable[_User]],
    ) -> None:
        user = await regular_user_factory()
        app = await create_app(config)
        client = await aiohttp_client(app)
        headers = user.get_auth_headers()
        async with client.get("/v2/", headers=headers) as resp:
            assert resp.status == 200

    async def test_version_check_includes_service_version(
        self,
        aiohttp_client: _TestClientFactory,
        config: Config,
        regular_user_factory: Callable[[], Awaitable[_User]],
    ) -> None:
        user = await regular_user_factory()
        app = await create_app(config)
        client = await aiohttp_client(app)
        headers = user.get_auth_headers()
        async with client.get("/v2/", headers=headers) as resp:
            assert resp.status == 200
            assert "platform-registry-api" in resp.headers["X-Service-Version"]

    async def test_catalog(
        self,
        aiohttp_client: _TestClientFactory,
        config: Config,
        regular_user_factory: Callable[[], Awaitable[_User]],
        org: str,
        project: str,
    ) -> None:
        user = await regular_user_factory()
        app = await create_app(config)
        client = await aiohttp_client(app)
        headers = user.get_auth_headers()
        url = "/v2/_catalog"
        params = {"org": org, "project": project}
        async with client.get(url, headers=headers, params=params) as resp:
            assert resp.status == 200, await resp.text()
            data = await resp.json()
            assert "repositories" in data
            assert isinstance(data["repositories"], list)

        # without org
        params = {"project": project}
        async with client.get(url, headers=headers, params=params) as resp:
            assert resp.status == 200

        # without project
        params = {"org": org}
        async with client.get(url, headers=headers, params=params) as resp:
            assert resp.status == 200

        # without project and org
        async with client.get(url, headers=headers) as resp:
            assert resp.status == 200

    async def test_catalog__no_auth(
        self, aiohttp_client: _TestClientFactory, config: Config, org: str, project: str
    ) -> None:
        app = await create_app(config)
        client = await aiohttp_client(app)
        params = {"org": org, "project": project}
        url = "/v2/_catalog"
        async with client.get(url, params=params) as resp:
            assert resp.status == 401, await resp.text()

    async def test_repo_unauthorized(
        self, aiohttp_client: _TestClientFactory, config: Config
    ) -> None:
        app = await create_app(config)
        client = await aiohttp_client(app)
        async with client.get("/v2/neuromation/unknown/tags/list") as resp:
            assert resp.status == 401
            assert resp.headers["WWW-Authenticate"] == ('Basic realm="Docker Registry"')

    async def test_unknown_repo(
        self,
        aiohttp_client: _TestClientFactory,
        config: Config,
        regular_user_factory: Callable[[], Awaitable[_User]],
        org: str,
        project: str,
    ) -> None:
        user = await regular_user_factory()
        app = await create_app(config)
        client = await aiohttp_client(app)
        headers = user.get_auth_headers()
        repo = f"{org}/{project}/unknown"
        url = f"/v2/{repo}/tags/list"
        async with client.get(url, headers=headers) as resp:
            assert resp.status == 404
            payload = await resp.json()
            assert payload == {
                "errors": [
                    {
                        "code": "NAME_UNKNOWN",
                        "detail": {"name": f"testproject/{repo}"},
                        "message": "repository name not known to registry",
                    }
                ]
            }

    async def test_cross_repo_blob_mount(
        self,
        aiohttp_client: _TestClientFactory,
        config: Config,
        regular_user_factory: Callable[[], Awaitable[_User]],
        org: str,
        project: str,
    ) -> None:
        user = await regular_user_factory()
        app = await create_app(config)
        client = await aiohttp_client(app)
        headers = user.get_auth_headers()
        repo = f"{org}/{project}/unknown"
        url = f"/v2/{repo}/blobs/uploads/?from={org}/{project}/unknown2"
        async with client.post(url, headers=headers) as resp:
            assert resp.status == 202, await resp.text()

    async def test_cross_repo_blob_mount_forbidden(
        self,
        aiohttp_client: _TestClientFactory,
        config: Config,
        regular_user_factory: Callable[[], Awaitable[_User]],
    ) -> None:
        user = await regular_user_factory()
        app = await create_app(config)
        client = await aiohttp_client(app)
        headers = user.get_auth_headers()
        url = f"/v2/{user.name}/unknown/blobs/uploads/?from={user.name}-other/unknown"
        async with client.post(url, headers=headers) as resp:
            assert resp.status == 403

    async def test_x_forwarded_proto(
        self,
        aiohttp_client: _TestClientFactory,
        config: Config,
        regular_user_factory: Callable[[], Awaitable[_User]],
        org: str,
        project: str,
    ) -> None:
        user = await regular_user_factory()
        app = await create_app(config)
        client = await aiohttp_client(app)
        headers = {"X-Forwarded-Proto": "https"} | user.get_auth_headers()
        repo = f"{org}/{project}/unknown"
        url = f"/v2/{repo}/image/blobs/uploads/"
        async with client.post(url, headers=headers) as resp:
            assert resp.status == 202
            location_url = URL(resp.headers["Location"])
            assert location_url.scheme == "https"

    async def test_x_forwarded_proto_cross_repo_blob_mount_forbidden(
        self,
        aiohttp_client: _TestClientFactory,
        config: Config,
        regular_user_factory: Callable[[], Awaitable[_User]],
        org: str,
        project: str,
    ) -> None:
        user = await regular_user_factory()
        app = await create_app(config)
        client = await aiohttp_client(app)
        headers = {"X-Forwarded-Proto": "https"} | user.get_auth_headers()
        repo = f"{org}/{project}/unknown"
        url = (
            f"/v2/{repo}/blobs/uploads/"
            f"?mount=sha256:{'0' * 64}&from={user.name}-other/unknown"
        )
        async with client.post(url, headers=headers) as resp:
            assert resp.status == 202, await resp.text()
            location_url = URL(resp.headers["Location"])
            assert location_url.scheme == "https"

    @pytest.mark.parametrize(
        ("method", "suffix"),
        [
            ("GET", "tags/list"),
            ("GET", "manifests/latest"),
            ("POST", "blobs/uploads/"),
            ("PATCH", "blobs/uploads/uuid"),
            ("PUT", "manifests/latest"),
            ("DELETE", "manifests/latest"),
        ],
    )
    async def test_project_permissions(
        self,
        aiohttp_client: _TestClientFactory,
        config: Config,
        regular_user_factory: Callable[[], Awaitable[_User]],
        auth_client: AuthClient,
        method: str,
        suffix: str,
    ) -> None:
        user = await regular_user_factory()
        cluster = config.cluster_name
        await auth_client.grant_user_permissions(
            user.name,
            [
                Permission(uri=f"image://{cluster}/other/a", action="manage"),
                Permission(uri="image://other/other/b", action="manage"),
                Permission(uri=f"image://{cluster}/other/reader", action="read"),
            ],
        )
        client = await aiohttp_client(await create_app(config))
        headers = user.get_auth_headers()
        for granted in ("other/a/img", "other/reader/img"):
            async with client.get(f"/v2/{granted}/tags/list", headers=headers) as resp:
                assert resp.status == 404, await resp.text()
                payload = await resp.json()
                assert payload["errors"][0]["code"] == "NAME_UNKNOWN"
        async with client.post(
            "/v2/other/a/img/blobs/uploads/", headers=headers
        ) as resp:
            assert resp.status == 202, await resp.text()
        async with client.request(
            method, f"/v2/other/b/img/{suffix}", headers=headers
        ) as resp:
            assert resp.status == 403
        if method != "GET":
            async with client.request(
                method, f"/v2/other/reader/img/{suffix}", headers=headers
            ) as resp:
                assert resp.status == 403
