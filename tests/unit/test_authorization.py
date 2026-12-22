import json
from collections.abc import Sequence
from typing import cast
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
from aiohttp import ClientSession, encode_basic_auth
from aiohttp.test_utils import make_mocked_request
from aiohttp.web import Application, HTTPException, Response, StreamResponse
from jose import jwt
from multidict import CIMultiDict
from neuro_admin_client import AdminClient, ProjectUser, ProjectUserRoleType
from neuro_auth_client import AuthClient, Permission, User
from yarl import URL

from platform_registry_api.api import (
    ADMIN,
    UPSTREAM_CLIENT,
    V2_APP,
    create_app,
    setup_security,
)
from platform_registry_api.config import Config
from platform_registry_api.upstream_client import UpstreamV2ApiClient


REPO = "org/project/img"
URI = f"image://test-cluster/{REPO}"
REPO_ROUTES = (
    [
        ("GET", "tags/list"),
        ("HEAD", "tags/list"),
    ]
    + [
        (method, suffix)
        for method in ("GET", "POST", "PATCH", "PUT", "DELETE")
        for suffix in ("tags/latest", "manifests/latest", "blobs/sha256:abc")
    ]
    + [
        ("HEAD", "manifests/latest"),
        ("HEAD", "blobs/sha256:abc"),
        ("POST", "blobs/uploads/"),
        ("PATCH", "blobs/uploads/uuid"),
        ("PUT", "blobs/uploads/uuid"),
        ("DELETE", "manifests/sha256:abc"),
    ]
)
WRITE_ROUTES = [(m, s) for m, s in REPO_ROUTES if m not in ("GET", "HEAD")]


class _Registry:
    def __init__(self, app: Application) -> None:
        self.app = app
        self.allowed: set[tuple[str, str]] = set()
        self.granted_trees: set[tuple[str, str]] = set()
        self.checked: list[Permission] = []
        self.admin = Mock(spec=AdminClient)
        self.admin.get_user.return_value = (None, [])
        self.session = MagicMock(spec=ClientSession)
        response = self.session.request.return_value.__aenter__.return_value
        response.status = 200
        response.headers = CIMultiDict()
        response.content = MagicMock()
        self.session.get.return_value.__aenter__.return_value.links = {}
        self.session.get.return_value.__aenter__.return_value.json = AsyncMock(
            return_value={"tags": ["latest"], "repositories": []}
        )

    async def permits(self, name: str, permissions: Sequence[Permission]) -> bool:
        assert name == "alice"
        self.checked.extend(permissions)
        return all(
            (p.uri, p.action) in self.allowed
            or any(
                action == p.action and (p.uri + "/").startswith(tree + "/")
                for tree, action in self.granted_trees
            )
            for p in permissions
        )

    async def request(
        self, method: str, path: str, *, anonymous: bool = False
    ) -> StreamResponse:
        headers = {"Host": "registry.test"}
        if not anonymous:
            token = jwt.encode({"identity": "alice"}, "secret", algorithm="HS256")
            headers["Authorization"] = encode_basic_auth("alice", token)
        request = make_mocked_request(method, path, headers=headers, app=self.app)
        try:
            return await self.app._handle(request)
        except HTTPException as exc:
            return exc

    def upstream_query(self) -> dict[str, str]:
        return dict(self.session.request.call_args.kwargs["url"].query)

    def assert_no_upstream(self) -> None:
        self.session.get.assert_not_called()
        self.session.request.assert_not_called()


def fail_on_server_error(resp: StreamResponse) -> None:
    if resp.status >= 500:
        pytest.fail(f"server error {resp.status}")


@pytest.fixture
async def registry(config_basic: Config) -> _Registry:
    app = await create_app(config_basic)
    registry = _Registry(app)
    auth = Mock(spec=AuthClient)
    auth.is_anonymous_access_allowed = False
    auth.get_user.return_value = User(name="alice")
    auth.check_user_permissions.side_effect = registry.permits
    setup_security(app, auth)
    upstream = UpstreamV2ApiClient(config_basic.upstream_registry)
    upstream._client = registry.session
    upstream._auth_strategy = await upstream.get_auth_strategy()
    app[V2_APP][UPSTREAM_CLIENT] = upstream
    app[V2_APP][ADMIN] = cast(AdminClient, registry.admin)
    app.freeze()
    return registry


@pytest.mark.parametrize("method", ["GET", "HEAD"])
async def test_public_ping(registry: _Registry, method: str) -> None:
    resp = await registry.request(method, "/ping", anonymous=True)
    assert resp.status == 200
    registry.assert_no_upstream()


@pytest.mark.parametrize(
    ("method", "path"),
    [(m, p) for m in ("GET", "HEAD") for p in ("/v2/", "/v2/_catalog")]
    + [(m, f"/v2/{REPO}/{s}") for m, s in REPO_ROUTES],
)
async def test_anonymous(registry: _Registry, method: str, path: str) -> None:
    resp = await registry.request(method, path, anonymous=True)
    assert resp.status == 401
    assert "WWW-Authenticate" in resp.headers
    registry.admin.get_user.assert_not_awaited()
    registry.assert_no_upstream()


@pytest.mark.parametrize("method", ["GET", "HEAD"])
async def test_version_without_grants(registry: _Registry, method: str) -> None:
    resp = await registry.request(method, "/v2/")
    assert resp.status == 200
    registry.session.get.assert_called_once()


@pytest.mark.parametrize(("method", "suffix"), REPO_ROUTES)
@pytest.mark.parametrize(
    "grant",
    [
        None,
        "image://test-cluster/org/other/img",
        "image://test-cluster/other/project/img",
        "image://other/org/project/img",
        "image://test-cluster/org/project/other",
    ],
)
async def test_repo_denied(
    registry: _Registry, method: str, suffix: str, grant: str | None
) -> None:
    if grant:
        registry.allowed.update((grant, action) for action in ("read", "write"))
    resp = await registry.request(method, f"/v2/{REPO}/{suffix}")
    assert resp.status == 403
    registry.assert_no_upstream()
    action = "read" if method in ("GET", "HEAD") else "write"
    assert registry.checked == [Permission(uri=URI, action=action)]


@pytest.mark.parametrize(("method", "suffix"), WRITE_ROUTES)
async def test_read_only(registry: _Registry, method: str, suffix: str) -> None:
    registry.allowed.add((URI, "read"))
    resp = await registry.request(method, f"/v2/{REPO}/{suffix}")
    assert resp.status == 403
    registry.assert_no_upstream()


@pytest.mark.parametrize(("method", "suffix"), REPO_ROUTES)
async def test_checked_target(registry: _Registry, method: str, suffix: str) -> None:
    action = "read" if method in ("GET", "HEAD") else "write"
    registry.allowed.add((URI, action))
    resp = await registry.request(method, f"/v2/{REPO}/{suffix}?repo=org/other/img")
    assert resp.status == 200
    assert registry.checked == [Permission(uri=URI, action=action)]
    if suffix == "tags/list":
        url = registry.session.get.call_args.args[0]
    else:
        url = registry.session.request.call_args.kwargs["url"]
    assert url.path == f"/v2/testproject/{REPO}/{suffix}"


DEFAULT_PAGE = {"n": "1000"}
NEXT = URL("http://upstream.test/v2/_catalog?last=testproject/other/project/img")


def catalog_page(repos: list[str], next_url: URL | None) -> MagicMock:
    page = MagicMock()
    page.__aenter__.return_value.json = AsyncMock(
        return_value={"repositories": [f"testproject/{repo}" for repo in repos]}
    )
    page.__aenter__.return_value.links = {"next": {"url": next_url}} if next_url else {}
    return page


@pytest.mark.parametrize(
    ("cluster", "query", "upstream_query", "expected"),
    [
        (None, "", None, []),
        ("test-cluster", "", DEFAULT_PAGE, [REPO, "org/project/img2"]),
        ("test-cluster", "?project=project2", None, []),
        ("test-cluster", "?org=other", None, []),
    ],
)
async def test_catalog(
    registry: _Registry,
    cluster: str | None,
    query: str,
    upstream_query: dict[str, str] | None,
    expected: list[str],
) -> None:
    if cluster:
        membership = ProjectUser(
            "alice", cluster, "org", "project", ProjectUserRoleType.READER
        )
        registry.admin.get_user.return_value = (None, [membership])
    registry.session.get.side_effect = [
        catalog_page([REPO, "org/project2/img", "other/project/img"], NEXT),
        catalog_page(["other/project/img2", "org/project/img2"], None),
    ]
    resp = await registry.request("GET", f"/v2/_catalog{query}")
    fail_on_server_error(resp)
    assert resp.status == 200
    registry.admin.get_user.assert_awaited_once_with("alice", include_projects=True)
    assert isinstance(resp, Response)
    assert json.loads(resp.text or "") == {"repositories": expected}
    urls = [call.args[0] for call in registry.session.get.call_args_list]
    if upstream_query is None:
        assert urls == []
    else:
        assert [dict(url.query) for url in urls] == [
            upstream_query,
            {"last": "testproject/other/project/img", "n": upstream_query["n"]},
        ]


def assert_invalid_name(registry: _Registry, resp: StreamResponse) -> None:
    assert resp.status == 404
    assert isinstance(resp, Response)
    assert json.loads(resp.text or "")["errors"][0]["code"] == "NAME_INVALID"
    assert registry.checked == []
    registry.assert_no_upstream()


def upstream_path(registry: _Registry, suffix: str) -> str:
    if suffix == "tags/list":
        return registry.session.get.call_args.args[0].path
    return registry.session.request.call_args.kwargs["url"].path


SUFFIXES = ["tags/list", "manifests/latest", "blobs/uploads/"]


def method_for(suffix: str) -> str:
    return "POST" if suffix == "blobs/uploads/" else "GET"


@pytest.mark.parametrize("suffix", SUFFIXES)
@pytest.mark.parametrize(
    "repo",
    [
        "/org/project/img",
        "org/project/../other/img",
        "org/project/./img",
        "org/project/%2e%2e/other/img",
        "org/project/..%2Fother/img",
        "org/project/img%2F..%2F..%2Fother/img",
    ],
)
async def test_repo_path_rejected(registry: _Registry, repo: str, suffix: str) -> None:
    registry.granted_trees.update(
        ("image://test-cluster/org", action) for action in ("read", "write")
    )
    resp = await registry.request(method_for(suffix), f"/v2/{repo}/{suffix}")
    assert_invalid_name(registry, resp)


@pytest.mark.parametrize(
    "suffix",
    [
        "manifests/../latest",
        "manifests/./latest",
        "manifests/%2e%2e/x",
        "manifests/..%2F..%2Fother",
        "tags/%2e%2e%2f%2e%2e%2fother",
        "blobs/..%2F..%2F..%2Fother%2Fimg%2Fblobs%2Fsha256:abc",
    ],
)
async def test_path_suffix_rejected(registry: _Registry, suffix: str) -> None:
    registry.allowed.update((URI, action) for action in ("read", "write"))
    resp = await registry.request("GET", f"/v2/{REPO}/{suffix}")
    assert_invalid_name(registry, resp)


@pytest.mark.parametrize("suffix", SUFFIXES)
async def test_repo_path_encoded_separator(registry: _Registry, suffix: str) -> None:
    action = "write" if suffix == "blobs/uploads/" else "read"
    registry.allowed.add((URI, action))
    resp = await registry.request(method_for(suffix), f"/v2/org/project%2Fimg/{suffix}")
    assert resp.status == 200
    assert registry.checked == [Permission(uri=URI, action=action)]
    assert upstream_path(registry, suffix) == f"/v2/testproject/{REPO}/{suffix}"


@pytest.mark.parametrize("suffix", SUFFIXES)
async def test_repo_path_empty_segment(registry: _Registry, suffix: str) -> None:
    registry.allowed.update((URI, action) for action in ("read", "write"))
    resp = await registry.request(method_for(suffix), f"/v2/org/project//img/{suffix}")
    assert resp.status == 403
    registry.assert_no_upstream()
    action = "write" if suffix == "blobs/uploads/" else "read"
    assert registry.checked == [
        Permission(uri="image://test-cluster/org/project//img", action=action)
    ]


@pytest.mark.parametrize("source", ["../other/img", "/org/other/img"])
@pytest.mark.parametrize(
    ("method", "suffix"), [("GET", "manifests/latest"), ("PUT", "manifests/latest")]
)
async def test_invalid_mount_source_rejected(
    registry: _Registry, method: str, suffix: str, source: str
) -> None:
    registry.allowed.update((URI, action) for action in ("read", "write"))
    resp = await registry.request(method, f"/v2/{REPO}/{suffix}?from={source}")
    assert resp.status == 404
    assert isinstance(resp, Response)
    assert json.loads(resp.text or "")["errors"][0]["detail"] == {"name": source}
    assert registry.checked == []
    registry.assert_no_upstream()


@pytest.mark.parametrize("source", ["../other/img", "/org/other/img"])
async def test_invalid_mount_source_starts_regular_upload(
    registry: _Registry, source: str
) -> None:
    registry.allowed.add((URI, "write"))
    registry.granted_trees.add(("image://test-cluster", "read"))
    resp = await registry.request(
        "POST", f"/v2/{REPO}/blobs/uploads/?mount=sha256:abc&from={source}"
    )
    assert resp.status == 200
    assert registry.checked == [Permission(uri=URI, action="write")]
    assert "from" not in registry.upstream_query()
    assert "mount" not in registry.upstream_query()


@pytest.mark.parametrize(
    "source", ["org/other/img", "other/project/img", "org/project/other"]
)
@pytest.mark.parametrize("readable", [True, False])
async def test_mount_source(registry: _Registry, source: str, readable: bool) -> None:
    registry.allowed.add((URI, "write"))
    source_uri = f"image://test-cluster/{source}"
    if readable:
        registry.allowed.add((source_uri, "read"))
    else:
        registry.allowed.add((f"image://other/{source}", "read"))
    resp = await registry.request(
        "POST", f"/v2/{REPO}/blobs/uploads/?mount=sha256:abc&from={source}"
    )
    assert resp.status == 200
    assert registry.checked == [
        Permission(uri=URI, action="write"),
        Permission(uri=source_uri, action="read"),
    ]
    url = registry.session.request.call_args.kwargs["url"]
    assert url.path == f"/v2/testproject/{REPO}/blobs/uploads/"
    if readable:
        assert url.query["from"] == f"testproject/{source}"
        assert url.query["mount"] == "sha256:abc"
    else:
        assert "from" not in url.query
        assert "mount" not in url.query
