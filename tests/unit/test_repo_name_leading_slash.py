import json
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any
from urllib.parse import unquote

import aiohttp_remotes
import pytest
from aiohttp.test_utils import TestClient as _TestClient, TestServer as _TestServer
from aiohttp.web import Application, Request, Response
from aiohttp_security import (
    AbstractAuthorizationPolicy,
    AbstractIdentityPolicy,
    setup as setup_security,
)
from yarl import URL

from platform_registry_api.api import UPSTREAM_CLIENT, V2Handler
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


class _IdentityPolicy(AbstractIdentityPolicy):
    async def identify(self, request: Request) -> str | None:
        return "user"

    async def remember(self, *args: Any, **kwargs: Any) -> None:
        pass

    async def forget(self, *args: Any, **kwargs: Any) -> None:
        pass


class _AuthorizationPolicy(AbstractAuthorizationPolicy):
    def __init__(self) -> None:
        self.checked: list[str] = []
        self.denied_actions: set[str] = set()

    async def authorized_userid(self, identity: str) -> str | None:
        return identity

    async def permits(
        self, identity: str | None, permission: Any, context: Any = None
    ) -> bool:
        self.checked.extend(p.uri for p in context)
        return all(p.action not in self.denied_actions for p in context)


class _Upstream:
    def __init__(self) -> None:
        self.requests: list[str] = []

    async def handle(self, request: Request) -> Response:
        self.requests.append(request.path_qs)
        body = "{}"
        if request.path.endswith("/tags/list"):
            body = json.dumps({"name": request.path[4:-10], "tags": ["latest", "v1"]})
        return Response(status=200, text=body, content_type="application/json")


class TestRepoNameLeadingSlash:
    @pytest.fixture
    def upstream(self) -> _Upstream:
        return _Upstream()

    @pytest.fixture
    def authorization(self) -> _AuthorizationPolicy:
        return _AuthorizationPolicy()

    @pytest.fixture
    async def client(
        self,
        aiohttp_server: _TestServerFactory,
        aiohttp_client: _TestClientFactory,
        upstream: _Upstream,
        authorization: _AuthorizationPolicy,
    ) -> AsyncIterator[_TestClient[Request, Application]]:
        upstream_app = Application()
        upstream_app.router.add_route("*", "/v2/{tail:.+}", upstream.handle)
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
            auth=AuthConfig(server_endpoint_url=None, service_token="token"),
            admin=AdminClientConfig(endpoint_url=None, token="token"),
            cluster_name="test-cluster",
        )

        async with UpstreamV2ApiClient(
            config=config.upstream_registry
        ) as upstream_client:
            app = Application()
            await aiohttp_remotes.setup(app, aiohttp_remotes.XForwardedRelaxed())
            setup_security(app, _IdentityPolicy(), authorization)
            v2_app = Application()
            V2Handler(app=v2_app, config=config).register(v2_app)
            v2_app[UPSTREAM_CLIENT] = upstream_client
            app.add_subapp("/v2", v2_app)
            yield await aiohttp_client(app)

    @pytest.mark.parametrize(
        ("method", "path"),
        [
            ("GET", "//org/project/img/tags/list"),
            ("GET", "//org/project/img/manifests/latest"),
            ("PUT", "//org/project/img/manifests/latest"),
            ("GET", "//org/project/img/blobs/sha256:abc"),
            ("POST", "//org/project/img/blobs/uploads/"),
            ("GET", "///org/project/img/tags/list"),
            ("GET", "/testproject//org/project/img/manifests/latest"),
            ("GET", "/testproject//org/project/img/tags/list"),
            ("POST", "/testproject//org/project/img/blobs/uploads/"),
        ],
    )
    async def test_leading_slash_is_invalid_name(
        self,
        client: _TestClient[Request, Application],
        upstream: _Upstream,
        authorization: _AuthorizationPolicy,
        method: str,
        path: str,
    ) -> None:
        url = URL("/v2" + path, encoded=True)

        async with client.request(method, url) as resp:
            assert resp.status == 404
            payload = await resp.json()

        assert [e["code"] for e in payload["errors"]] == ["NAME_INVALID"]
        assert upstream.requests == []
        assert authorization.checked == []

    async def test_valid_name_is_proxied(
        self,
        client: _TestClient[Request, Application],
        upstream: _Upstream,
        authorization: _AuthorizationPolicy,
    ) -> None:
        async with client.get("/v2/org/project/img/manifests/latest") as resp:
            assert resp.status == 200

        assert upstream.requests == ["/v2/testproject/org/project/img/manifests/latest"]
        assert authorization.checked == ["image://test-cluster/org/project/img"]

    async def test_mount_from_leading_slash_repo_starts_regular_upload(
        self,
        client: _TestClient[Request, Application],
        upstream: _Upstream,
        authorization: _AuthorizationPolicy,
    ) -> None:
        url = "/v2/org/project/img/blobs/uploads/?mount=sha256:abc&from=/org/other/img"

        async with client.post(url) as resp:
            assert resp.status == 200

        assert upstream.requests == ["/v2/testproject/org/project/img/blobs/uploads/"]
        assert authorization.checked == ["image://test-cluster/org/project/img"]

    async def test_mount_from_prefixed_leading_slash_repo_starts_regular_upload(
        self,
        client: _TestClient[Request, Application],
        upstream: _Upstream,
    ) -> None:
        url = URL(
            "/v2/org/project/img/blobs/uploads/"
            "?mount=sha256:abc&from=testproject//org/other/img",
            encoded=True,
        )

        async with client.post(url) as resp:
            assert resp.status == 200

        assert upstream.requests == ["/v2/testproject/org/project/img/blobs/uploads/"]

    async def test_mount_from_leading_slash_repo_without_write_forbidden(
        self,
        client: _TestClient[Request, Application],
        upstream: _Upstream,
        authorization: _AuthorizationPolicy,
    ) -> None:
        authorization.denied_actions = {"write"}
        url = "/v2/org/project/img/blobs/uploads/?mount=sha256:abc&from=/org/other/img"

        async with client.post(url) as resp:
            assert resp.status == 403

        assert upstream.requests == []
        assert authorization.checked == ["image://test-cluster/org/project/img"]

    async def test_from_leading_slash_outside_upload_is_invalid_name(
        self,
        client: _TestClient[Request, Application],
        upstream: _Upstream,
    ) -> None:
        url = "/v2/org/project/img/manifests/latest?from=/org/other/img"

        async with client.get(url) as resp:
            assert resp.status == 404
            payload = await resp.json()

        assert [e["code"] for e in payload["errors"]] == ["NAME_INVALID"]
        assert upstream.requests == []

    async def test_valid_tags_list_returns_tags(
        self,
        client: _TestClient[Request, Application],
        upstream: _Upstream,
        authorization: _AuthorizationPolicy,
    ) -> None:
        async with client.get("/v2/org/project/img/tags/list") as resp:
            assert resp.status == 200
            payload = await resp.json()

        assert payload == {"name": "org/project/img", "tags": ["latest", "v1"]}
        assert upstream.requests == ["/v2/testproject/org/project/img/tags/list"]
        assert authorization.checked == ["image://test-cluster/org/project/img"]

    @pytest.mark.parametrize(
        "path",
        [
            "/v2/org/project/img/blobs/uploads-extra?from=/org/other/img",
            "/v2/org/project/img/blobs/uploads/uuid/extra?from=/org/other/img",
            "/v2/org/project/img/blobs/sha256:abc?from=/org/other/img",
        ],
    )
    async def test_from_leading_slash_outside_upload_path_is_invalid_name(
        self,
        client: _TestClient[Request, Application],
        upstream: _Upstream,
        path: str,
    ) -> None:
        async with client.get(path) as resp:
            assert resp.status == 404
            payload = await resp.json()

        assert [e["code"] for e in payload["errors"]] == ["NAME_INVALID"]
        assert upstream.requests == []

    @pytest.mark.parametrize(
        "path",
        [
            "/v2/org/project/img/blobs/uploads?from=/org/other/img",
            "/v2/org/project/img/blobs/uploads/uuid?from=/org/other/img",
        ],
    )
    async def test_from_leading_slash_on_upload_path_is_dropped(
        self,
        client: _TestClient[Request, Application],
        upstream: _Upstream,
        path: str,
    ) -> None:
        async with client.patch(path) as resp:
            assert resp.status == 200

        assert len(upstream.requests) == 1
        assert "from" not in upstream.requests[0]

    @pytest.mark.parametrize(
        "query", ["from=&from=/org/other/img", "from=org/other/img&from=/bad"]
    )
    async def test_every_from_value_is_checked(
        self,
        client: _TestClient[Request, Application],
        upstream: _Upstream,
        query: str,
    ) -> None:
        async with client.get(f"/v2/org/project/img/manifests/latest?{query}") as resp:
            assert resp.status == 404

        assert upstream.requests == []

    @pytest.mark.parametrize(
        "query",
        [
            "mount=sha256:abc&from=&from=/bad",
            "mount=sha256:abc&from=org/other/img&from=/bad",
            "mount=sha256:abc&from=org/other/img&from=org/other/img2",
            "mount=sha256:abc&from=",
            "mount=sha256:abc",
        ],
    )
    async def test_upload_with_ambiguous_from_is_regular_upload(
        self,
        client: _TestClient[Request, Application],
        upstream: _Upstream,
        query: str,
    ) -> None:
        async with client.post(f"/v2/org/project/img/blobs/uploads/?{query}") as resp:
            assert resp.status == 200

        assert upstream.requests == ["/v2/testproject/org/project/img/blobs/uploads/"]

    @pytest.mark.parametrize(
        "suffix",
        [
            "blobs/uploads%3Fx=1",
            "blobs/uploads%23x",
            "blobs//uploads/",
        ],
    )
    async def test_mount_is_dropped_when_proxy_path_differs_from_suffix(
        self,
        client: _TestClient[Request, Application],
        upstream: _Upstream,
        authorization: _AuthorizationPolicy,
        suffix: str,
    ) -> None:
        authorization.denied_actions = {"read"}
        url = URL(
            f"/v2/org/project/img/{suffix}?mount=sha256:abc&from=org/other/img",
            encoded=True,
        )

        async with client.post(url) as resp:
            assert resp.status == 200

        assert len(upstream.requests) == 1
        assert "from=" not in upstream.requests[0]
        assert "mount=" not in upstream.requests[0]

    async def test_encoded_slash_in_suffix_is_not_routed(
        self,
        client: _TestClient[Request, Application],
        upstream: _Upstream,
    ) -> None:
        url = URL(
            "/v2/org/project/img/blobs%2Fuploads/?mount=sha256:abc&from=org/other/img",
            encoded=True,
        )

        async with client.post(url) as resp:
            assert resp.status == 404

        assert upstream.requests == []

    @pytest.mark.parametrize(
        "content_type",
        ["application/x-www-form-urlencoded", "multipart/form-data; boundary=x"],
    )
    @pytest.mark.parametrize("path", ["uploads", "uploads/", "uploads%3Fx=1"])
    async def test_form_body_on_upload_start_is_refused(
        self,
        client: _TestClient[Request, Application],
        upstream: _Upstream,
        content_type: str,
        path: str,
    ) -> None:
        url = URL(f"/v2/org/project/img/blobs/{path}", encoded=True)

        async with client.post(
            url,
            data=b"mount=sha256:abc&from=testproject/org/other/img",
            headers={"Content-Type": content_type},
        ) as resp:
            assert resp.status == 400
            payload = await resp.json()

        assert [e["code"] for e in payload["errors"]] == ["UNSUPPORTED"]
        assert upstream.requests == []

    @pytest.mark.parametrize(
        ("content_type", "data"),
        [
            (None, None),
            ("application/octet-stream", b"blob"),
            ("application/json", b"{}"),
        ],
    )
    async def test_non_form_upload_start_is_proxied(
        self,
        client: _TestClient[Request, Application],
        upstream: _Upstream,
        content_type: str | None,
        data: bytes | None,
    ) -> None:
        headers = {"Content-Type": content_type} if content_type else {}

        async with client.post(
            "/v2/org/project/img/blobs/uploads/?digest=sha256:abc",
            data=data,
            headers=headers,
        ) as resp:
            assert resp.status == 200

        assert upstream.requests == [
            "/v2/testproject/org/project/img/blobs/uploads/?digest=sha256:abc"
        ]

    @pytest.mark.parametrize("method", ["POST", "PATCH", "PUT"])
    @pytest.mark.parametrize(
        "content_type",
        [
            "application/x-www-form-urlencoded",
            "Application/X-WWW-Form-Urlencoded; charset=utf-8",
            "MULTIPART/FORM-DATA; boundary=x",
        ],
    )
    async def test_form_body_on_upload_session_is_refused(
        self,
        client: _TestClient[Request, Application],
        upstream: _Upstream,
        method: str,
        content_type: str,
    ) -> None:
        async with client.request(
            method,
            "/v2/org/project/img/blobs/uploads/uuid?digest=sha256:abc",
            data=b"mount=sha256:abc&from=testproject/org/other/img",
            headers={"Content-Type": content_type},
        ) as resp:
            assert resp.status == 400
            payload = await resp.json()

        assert [e["code"] for e in payload["errors"]] == ["UNSUPPORTED"]
        assert upstream.requests == []

    async def test_octet_stream_on_upload_session_is_proxied(
        self,
        client: _TestClient[Request, Application],
        upstream: _Upstream,
    ) -> None:
        async with client.patch(
            "/v2/org/project/img/blobs/uploads/uuid",
            data=b"chunk",
            headers={"Content-Type": "application/octet-stream"},
        ) as resp:
            assert resp.status == 200

        assert upstream.requests == [
            "/v2/testproject/org/project/img/blobs/uploads/uuid"
        ]

    @pytest.mark.parametrize(
        "path",
        [
            "/v2/org/project/img/blobs/uploads/%2E%2E/uploads",
            "/v2/org/project/img/blobs/uploads/%2e%2e",
            "/v2/org/project/img/blobs/uploads/%252E%252E/x",
            "/v2/org/project/img/blobs/uploads/%2E",
            "/v2/org/project/img/blobs/uploads/%25252E%25252E/x",
            "/v2/org/%2E%2E/img/blobs/uploads/",
            "/v2/org/%252E%252E/img/tags/list",
        ],
    )
    async def test_dot_segment_is_invalid_name(
        self,
        client: _TestClient[Request, Application],
        upstream: _Upstream,
        authorization: _AuthorizationPolicy,
        path: str,
    ) -> None:
        async with client.post(URL(path, encoded=True)) as resp:
            assert resp.status == 404
            payload = await resp.json()

        assert [e["code"] for e in payload["errors"]] == ["NAME_INVALID"]
        assert upstream.requests == []
        assert authorization.checked == []

    @pytest.mark.parametrize(
        "suffix",
        [
            "blobs/uploads",
            "blobs/uploads/",
            "blobs/uploads/uuid",
            "blobs/uploads%3Fx=1",
            "blobs/uploads%23x",
            "blobs//uploads/",
            "blobs/uploads/a%3Fb",
            "manifests/latest",
            "manifests/sha256:abc",
            "blobs/sha256:abc",
            "tags/list",
        ],
    )
    async def test_classified_suffix_is_the_upstream_path(
        self,
        client: _TestClient[Request, Application],
        upstream: _Upstream,
        suffix: str,
    ) -> None:
        url = URL(f"/v2/org/project/img/{suffix}", encoded=True)

        async with client.get(url) as resp:
            assert resp.status == 200

        assert [r.partition("?")[0] for r in upstream.requests] == [
            f"/v2/testproject/org/project/img/{URL(unquote(suffix)).path}"
        ]

    async def test_mount_on_non_upload_is_dropped_when_source_readable(
        self,
        client: _TestClient[Request, Application],
        upstream: _Upstream,
    ) -> None:
        url = "/v2/org/project/img/manifests/latest?mount=sha256:abc&from=org/other/img"

        async with client.get(url) as resp:
            assert resp.status == 200

        assert upstream.requests == ["/v2/testproject/org/project/img/manifests/latest"]

    async def test_mount_is_forwarded_when_proxy_path_is_upload_and_source_readable(
        self,
        client: _TestClient[Request, Application],
        upstream: _Upstream,
        authorization: _AuthorizationPolicy,
    ) -> None:
        url = URL(
            "/v2/org/project/img/blobs/uploads%3Fx=1"
            "?mount=sha256:abc&from=org/other/img",
            encoded=True,
        )

        async with client.post(url) as resp:
            assert resp.status == 200

        assert upstream.requests == [
            "/v2/testproject/org/project/img/blobs/uploads"
            "?mount=sha256:abc&from=testproject/org/other/img"
        ]
        assert authorization.checked == [
            "image://test-cluster/org/project/img",
            "image://test-cluster/org/other/img",
        ]

    @pytest.mark.parametrize(
        ("path", "upstream_path"),
        [
            (
                "/v2/org/project/img/blobs/x/../uploads/",
                "/v2/testproject/org/project/img/blobs/uploads/",
            ),
            (
                "/v2/org/project/img/blobs/uploads/./x",
                "/v2/testproject/org/project/img/blobs/uploads/x",
            ),
            (
                "/v2/org/project/./img/manifests/latest",
                "/v2/testproject/org/project/img/manifests/latest",
            ),
        ],
    )
    async def test_raw_dot_segment_is_resolved_before_routing(
        self,
        client: _TestClient[Request, Application],
        upstream: _Upstream,
        authorization: _AuthorizationPolicy,
        path: str,
        upstream_path: str,
    ) -> None:
        async with client.get(URL(path, encoded=True)) as resp:
            assert resp.status == 200

        assert upstream.requests == [upstream_path]
        assert authorization.checked == ["image://test-cluster/org/project/img"]

    @pytest.mark.parametrize(
        "path",
        [
            "/v2/http%3A%2F%2F%5B/img/tags/list",
            "/v2/http%3A%2F%2F%5B/img/manifests/latest",
            "/v2/http%3A%2F%2F%5B/img/blobs/uploads/",
            "/v2/p%3A%2F%2F%5B%5D%40/img/tags/list",
            "/v2/p%3A%2F%2F%5B%5D%40/img/manifests/latest",
            "/v2/%2F%2F%5Bv1.x%5D%40%40/img/tags/list",
        ],
    )
    async def test_unparsable_repo_is_invalid_name(
        self,
        client: _TestClient[Request, Application],
        upstream: _Upstream,
        authorization: _AuthorizationPolicy,
        path: str,
    ) -> None:
        async with client.get(URL(path, encoded=True)) as resp:
            assert resp.status == 404
            payload = await resp.json()

        assert [e["code"] for e in payload["errors"]] == ["NAME_INVALID"]
        assert upstream.requests == []
        assert authorization.checked == []

    @pytest.mark.parametrize(
        "suffix",
        [
            "blobs/uploads/http:%2F%2F%5B",
            "blobs/uploads/%252F%252F%255B",
            "blobs/uploads/%25252F%25252F%25255B",
        ],
    )
    async def test_unparsable_suffix_is_not_a_server_error(
        self,
        client: _TestClient[Request, Application],
        suffix: str,
    ) -> None:
        url = URL(f"/v2/org/project/img/{suffix}", encoded=True)

        async with client.post(url) as resp:
            assert resp.status < 500

    @pytest.mark.parametrize(
        "query",
        [
            "from=http%3A%2F%2F%5B",
            "from=%2F%2F%5B",
            "from=p%3A%2F%2F%5B%5D%40",
            "from=%2F%2F%5Bv1.x%5D%40%40",
            "from=org/other/img&from=p%3A%2F%2F%5B%5D%40",
            "from=org/other/img&from=http%3A%2F%2F%5B",
        ],
    )
    @pytest.mark.parametrize("suffix", ["blobs/uploads/", "manifests/latest"])
    async def test_unparsable_from_is_not_a_server_error(
        self,
        client: _TestClient[Request, Application],
        upstream: _Upstream,
        suffix: str,
        query: str,
    ) -> None:
        url = URL(
            f"/v2/org/project/img/{suffix}?mount=sha256:abc&{query}", encoded=True
        )

        async with client.post(url) as resp:
            if suffix == "manifests/latest":
                assert resp.status == 404
            else:
                assert resp.status == 200
                assert upstream.requests == [
                    "/v2/testproject/org/project/img/blobs/uploads/"
                ]
