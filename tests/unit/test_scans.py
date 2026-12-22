import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import Any

import pytest
from aiohttp import encode_basic_auth
from aiohttp.test_utils import TestClient as _TestClient, TestServer as _TestServer
from aiohttp.web import Application, Request, Response, json_response
from jose import jwt
from yarl import URL

from platform_registry_api.api import create_app
from platform_registry_api.config import Config, EnvironConfigFactory
from tests import _TestClientFactory


_Client = _TestClient[Request, Application]
REPO = "org/project/sub/image"
SCAN = f"/apis/registry/v1/images/{REPO}/scan"
REPORT = f"/apis/registry/v1/images/{REPO}/tags/latest/vulnerabilities"
PROJECT = "/api/v2.0/projects/neuro"
ARTIFACTS = f"{PROJECT}/repositories/org%252Fproject%252Fsub%252Fimage/artifacts"
MIME = "application/vnd.security.vulnerability.report; version=1.1"
TOKEN = jwt.encode({"identity": "user"}, "secret", algorithm="HS256")
HEADERS = {"Authorization": encode_basic_auth("user", TOKEN)}


class Harbor:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.checked: list[str] = []
        self.responses: dict[str, Response] = {}
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.release.set()
        self.concurrency = 4
        self.cluster = "test-cluster"
        self.anonymous = False
        self.enabled = True
        self.allowed = True
        self.repo = REPO
        self.missing = False
        self.scanner = True
        self.artifacts: list[dict[str, Any]] = [
            {"tags": [{"name": "latest"}], "digest": "sha256:abc"}
        ]
        self.items: list[dict[str, Any]] = []
        self.pages: list[int] = []

    async def user(self, request: Request) -> Response:
        return json_response({"name": "user"})

    async def permissions(self, request: Request) -> Response:
        permissions = await request.json()
        self.checked.append(permissions[0]["uri"])
        allowed = self.allowed and permissions == [
            {"uri": f"image://test-cluster/{self.repo}", "action": "read"}
        ]
        return json_response({"missing": [] if allowed else permissions})

    async def handle(self, request: Request) -> Response:
        assert request.headers["Authorization"] == encode_basic_auth(
            "testuser", "testpassword"
        )
        path = request.rel_url.raw_path
        self.calls.append(path)
        self.started.set()
        await self.release.wait()
        if path in self.responses:
            return self.responses[path]
        if path == f"{PROJECT}/scanner":
            if not self.scanner:
                return Response(status=204)
            return json_response({"name": "Trivy"})
        if self.missing:
            return Response(status=404)
        if path == ARTIFACTS:
            if request.query["page_size"] != "1":
                assert request.query["with_scan_overview"] == "true"
                assert request.query["with_tag"] == "true"
            page = int(request.query["page"])
            self.pages.append(page)
            size = int(request.query["page_size"])
            return json_response(
                self.artifacts[(page - 1) * size : page * size],
                headers={"X-Total-Count": str(len(self.artifacts))},
            )
        if path == f"{ARTIFACTS}/latest":
            return json_response(self.artifacts[0])
        if path == f"{ARTIFACTS}/latest/additions/vulnerabilities":
            assert not request.query
            return json_response(
                {"application/spdx+json": {}, MIME: {"vulnerabilities": self.items}}
            )
        return Response(status=404)


@pytest.fixture
def harbor(request: pytest.FixtureRequest) -> Harbor:
    harbor = Harbor()
    harbor.enabled = getattr(request, "param", True) is not False
    harbor.anonymous = getattr(request, "param", None) == "anonymous"
    if getattr(request, "param", None) == "other-cluster":
        harbor.cluster = "other-cluster"
    if getattr(request, "param", None) == "serial":
        harbor.concurrency = 1
    return harbor


@pytest.fixture
async def client(
    harbor: Harbor,
    config_basic: Config,
    aiohttp_server: Callable[[Application], Awaitable[_TestServer]],
    aiohttp_client: _TestClientFactory,
) -> _Client:
    app = Application()
    app.router.add_get("/api/v1/users/user", harbor.user)
    app.router.add_post("/api/v1/users/user/permissions/check", harbor.permissions)
    app.router.add_get("/api/v2.0/{tail:.+}", harbor.handle)
    server = await aiohttp_server(app)
    url = server.make_url("")
    config = replace(
        config_basic,
        cluster_name=harbor.cluster,
        auth=replace(
            config_basic.auth, server_endpoint_url=None if harbor.anonymous else url
        ),
        upstream_registry=replace(
            config_basic.upstream_registry,
            endpoint_url=url,
            project="neuro",
            scan_enabled=harbor.enabled,
            scan_concurrency=harbor.concurrency,
        ),
    )
    return await aiohttp_client(await create_app(config))


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        ("Pending", "pending"),
        ("Scheduled", "pending"),
        ("Running", "running"),
        ("Error", "failed"),
        ("Stopped", "stopped"),
        ("Success", "success"),
        (None, "not_scanned"),
    ],
)
async def test_scan(
    client: _Client, harbor: Harbor, state: str | None, expected: str
) -> None:
    if state:
        harbor.artifacts[0]["scan_overview"] = {
            "application/spdx+json": {"scan_status": "Scheduled"},
            MIME: {
                "scan_status": state,
                "severity": "High",
                "start_time": "start",
                "end_time": "end",
                "summary": {
                    "total": 3,
                    "fixable": 1,
                    "summary": {"High": 2, "Negligible": 1},
                },
            },
        }
    resp = await client.get(SCAN, headers=HEADERS)
    assert resp.status == 200
    success = expected == "success"
    assert await resp.json() == {
        "scanner": "enabled",
        "tags": [
            {
                "tag": "latest",
                "digest": "sha256:abc",
                "scan_status": expected,
                "started_at": "start" if state else None,
                "finished_at": "end"
                if expected in {"failed", "success", "stopped"}
                else None,
                "severity": "High" if success else None,
                "total": 3 if success else None,
                "fixable": 1 if success else None,
                "counts": {
                    "Critical": 0,
                    "High": 2,
                    "Medium": 0,
                    "Low": 0,
                    "None": 1,
                    "Unknown": 0,
                }
                if success
                else None,
            }
        ],
    }


async def test_clean_and_paging(client: _Client, harbor: Harbor) -> None:
    harbor.scanner = False
    harbor.artifacts = [{"tags": None} for _ in range(100)] + [
        {
            "digest": "sha256:abc",
            "tags": [{"name": "a"}, {"name": "b"}],
            "scan_overview": {
                MIME: {"scan_status": "Success", "summary": {"total": 0}}
            },
        }
    ]
    resp = await client.get(SCAN, headers=HEADERS)
    data = await resp.json()
    assert harbor.pages == [1, 2]
    assert data["scanner"] == "disabled"
    assert [row["tag"] for row in data["tags"]] == ["a", "b"]
    for row in data["tags"]:
        assert row["scan_status"] == "success"
        assert row["total"] == row["fixable"] == 0
        assert list(row["counts"].values()) == [0] * 6


async def test_vulnerabilities(client: _Client, harbor: Harbor) -> None:
    harbor.items = [
        {
            "id": str(i),
            "package": "lib",
            "version": "1",
            "severity": "High" if i % 2 else "Low",
            "fix_version": "",
            "links": None,
        }
        for i in range(101)
    ]
    resp = await client.get(REPORT, headers=HEADERS)
    assert resp.status == 200
    assert len((await resp.json())["items"]) == 100
    resp = await client.get(REPORT + "?severity=high&limit=1&offset=1", headers=HEADERS)
    assert await resp.json() == {
        "total": 50,
        "total_all": 101,
        "items": [
            {
                "id": "3",
                "package": "lib",
                "version": "1",
                "severity": "High",
                "fix_version": None,
                "links": [],
            }
        ],
    }


@pytest.mark.parametrize("path", [SCAN, REPORT])
async def test_errors(client: _Client, harbor: Harbor, path: str) -> None:
    resp = await client.get(path)
    assert resp.status == 401
    assert await resp.json() == {"code": "unauthorized"}
    harbor.allowed = False
    resp = await client.get(path, headers=HEADERS)
    assert resp.status == 403
    assert await resp.json() == {"code": "forbidden"}
    assert not harbor.calls
    harbor.allowed = True
    harbor.missing = True
    resp = await client.get(path, headers=HEADERS)
    assert resp.status == 404
    assert await resp.json() == {"code": "image_not_found"}


async def test_fix_and_links(client: _Client, harbor: Harbor) -> None:
    item = {
        "id": "CVE-1",
        "package": "lib",
        "version": "1",
        "severity": "High",
        "fix_version": "2",
        "links": ["https://example.org/CVE-1"],
    }
    harbor.items = [item]
    resp = await client.get(REPORT + "?limit=500", headers=HEADERS)
    assert await resp.json() == {"total": 1, "total_all": 1, "items": [item]}


async def test_missing_tag(client: _Client, harbor: Harbor) -> None:
    resp = await client.get(REPORT.replace("latest", "missing"), headers=HEADERS)
    assert resp.status == 404
    assert await resp.json() == {"code": "tag_not_found"}
    assert harbor.calls == [
        f"{ARTIFACTS}/missing/additions/vulnerabilities",
        f"{ARTIFACTS}/missing",
        ARTIFACTS,
    ]


@pytest.mark.parametrize("harbor", [False], indirect=True)
@pytest.mark.parametrize("path", [SCAN, REPORT])
async def test_unsupported(client: _Client, path: str) -> None:
    resp = await client.get(path, headers=HEADERS)
    assert resp.status == 404
    assert await resp.json() == {"code": "scan_not_supported"}


@pytest.mark.parametrize("query", ["limit=501", "limit=0", "offset=-1", "limit=x"])
async def test_invalid_page(client: _Client, query: str) -> None:
    resp = await client.get(f"{REPORT}?{query}", headers=HEADERS)
    assert resp.status == 400
    assert await resp.json() == {"code": "bad_request"}


def test_harbor_config() -> None:
    env = {
        "NP_REGISTRY_UPSTREAM_TYPE": "basic",
        "NP_REGISTRY_UPSTREAM_URL": "https://harbor",
        "NP_REGISTRY_UPSTREAM_PROJECT": "neuro",
    }
    assert not EnvironConfigFactory(env).create_upstream_registry().scan_enabled
    env["NP_REGISTRY_UPSTREAM_SCAN_ENABLED"] = "true"
    config = EnvironConfigFactory(env).create_upstream_registry()
    assert config.scan_enabled
    assert config.scan_concurrency == 4
    env["NP_REGISTRY_UPSTREAM_SCAN_CONCURRENCY"] = "2"
    assert EnvironConfigFactory(env).create_upstream_registry().scan_concurrency == 2


ADDITION = f"{ARTIFACTS}/latest/additions/vulnerabilities"


@pytest.mark.parametrize("path", [SCAN, REPORT])
@pytest.mark.parametrize(
    "repo", ["evil/project/image", "org/other/image", "neuro/org/project/image"]
)
async def test_permission_scope(
    client: _Client, harbor: Harbor, path: str, repo: str
) -> None:
    resp = await client.get(path.replace(REPO, repo), headers=HEADERS)
    assert resp.status == 403
    assert harbor.checked == [f"image://test-cluster/{repo}"]
    assert not harbor.calls


async def test_prefix_collision(client: _Client, harbor: Harbor) -> None:
    repo = f"neuro/{REPO}"
    path = ARTIFACTS.replace("repositories/", "repositories/neuro%252F")
    harbor.responses[path] = json_response([])
    harbor.repo = repo
    resp = await client.get(SCAN.replace(REPO, repo), headers=HEADERS)
    assert resp.status == 200
    assert harbor.checked == [f"image://test-cluster/{repo}"]
    assert harbor.calls == [path, f"{PROJECT}/scanner"]


@pytest.mark.parametrize("harbor", ["anonymous"], indirect=True)
async def test_no_auth_service(client: _Client, harbor: Harbor) -> None:
    resp = await client.get(SCAN, headers=HEADERS)
    assert resp.status == 401
    assert await resp.json() == {"code": "unauthorized"}
    assert not harbor.calls


@pytest.mark.parametrize(
    "value",
    [
        "..",
        ".",
        "%2e%2e",
        "%2F",
        "%252F",
        "a%3Fb",
        "a%23b",
        "a%0D%0A",
        "sha256:" + "a" * 64,
    ],
)
@pytest.mark.parametrize("path", [SCAN, REPORT])
async def test_bad_segment(
    client: _Client, harbor: Harbor, path: str, value: str
) -> None:
    target = path.replace("sub" if path == SCAN else "latest", value)
    async with client.session.get(
        URL(str(client.make_url("/")).rstrip("/") + target, encoded=True),
        headers=HEADERS,
    ) as resp:
        assert resp.status == 400
        assert await resp.json() == {"code": "bad_request"}
    assert not harbor.calls


@pytest.mark.parametrize(
    "path",
    [
        SCAN.replace("sub", ""),
        REPORT.replace("latest", ""),
        SCAN.replace(REPO, ""),
        SCAN.replace(REPO, "image"),
        SCAN + "?severity=invalid",
        REPORT + "?limit=1&limit=2",
        REPORT + "?severity=x%0D%0A",
        REPORT + "?severity=invalid",
    ],
)
async def test_invalid_input(client: _Client, harbor: Harbor, path: str) -> None:
    resp = await client.get(path, headers=HEADERS)
    assert resp.status == 400
    assert await resp.json() == {"code": "bad_request"}
    assert not harbor.calls


@pytest.mark.parametrize(
    ("path", "endpoint"),
    [(SCAN, ARTIFACTS), (REPORT, ADDITION), (SCAN, f"{PROJECT}/scanner")],
)
@pytest.mark.parametrize("status", [301, 401, 403, 500, 503])
async def test_harbor_failure(
    client: _Client, harbor: Harbor, path: str, endpoint: str, status: int
) -> None:
    harbor.responses[endpoint] = Response(
        status=status, headers={"Location": f"{PROJECT}/redirect"}, text="secret"
    )
    resp = await client.get(path, headers=HEADERS)
    assert resp.status == 502
    assert await resp.json() == {"code": "upstream_error"}
    assert harbor.calls[-1] == endpoint


@pytest.mark.parametrize(
    ("path", "endpoint", "body"),
    [
        (SCAN, ARTIFACTS, "["),
        (SCAN, ARTIFACTS, "{}"),
        (SCAN, ARTIFACTS, '[{"tags":[{}]}]'),
        (SCAN, f"{PROJECT}/scanner", "[]"),
        (REPORT, ADDITION, "null"),
        (REPORT, ADDITION, '{"' + MIME + '":{}}'),
        (REPORT, ADDITION, "[]"),
        (REPORT, ADDITION, "invalid"),
    ],
)
async def test_invalid_response(
    client: _Client, harbor: Harbor, path: str, endpoint: str, body: str
) -> None:
    harbor.responses[endpoint] = Response(text=body)
    resp = await client.get(path, headers=HEADERS)
    assert resp.status == 502
    assert await resp.json() == {"code": "upstream_error"}
    assert harbor.calls[-1] == endpoint


async def test_missing_report(client: _Client, harbor: Harbor) -> None:
    harbor.responses[ADDITION] = Response(status=404)
    resp = await client.get(REPORT, headers=HEADERS)
    assert resp.status == 404
    assert await resp.json() == {"code": "report_not_found"}
    assert harbor.calls == [ADDITION, f"{ARTIFACTS}/latest"]


async def test_report_priority(client: _Client, harbor: Harbor) -> None:
    legacy = "application/vnd.scanner.adapter.vuln.report.harbor+json; version=1.0"
    harbor.responses[f"{PROJECT}/scanner"] = Response(status=404)
    harbor.artifacts[0]["scan_overview"] = {
        "application/spdx+json": {"scan_status": "Running"}
    }
    harbor.artifacts.append(
        {
            "digest": "abc",
            "tags": [{"name": "other"}],
            "scan_overview": {
                legacy: {"scan_status": "Running"},
                MIME: {"scan_status": "Error"},
            },
        }
    )
    resp = await client.get(SCAN, headers=HEADERS)
    assert resp.status == 200
    data = await resp.json()
    assert data["scanner"] == "disabled"
    assert [row["scan_status"] for row in data["tags"]] == ["not_scanned", "failed"]


@pytest.mark.parametrize(
    "bound", ["MAX_HARBOR_BYTES", "MAX_HARBOR_PAGES", "MAX_SCAN_TAGS"]
)
async def test_bounds(
    client: _Client, harbor: Harbor, monkeypatch: pytest.MonkeyPatch, bound: str
) -> None:
    monkeypatch.setattr(f"platform_registry_api.upstream_client.{bound}", 1)
    harbor.artifacts *= 101
    path = REPORT if bound == "MAX_HARBOR_BYTES" else SCAN
    resp = await client.get(path, headers=HEADERS)
    assert resp.status == 502
    assert await resp.json() == {"code": "upstream_error"}
    assert harbor.calls == [ADDITION if path == REPORT else ARTIFACTS]


async def test_timeout(
    client: _Client, harbor: Harbor, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("platform_registry_api.api.SCAN_TIMEOUT", 0.1)
    harbor.release.clear()
    resp = await client.get(SCAN, headers=HEADERS)
    harbor.release.set()
    assert resp.status == 502
    assert await resp.json() == {"code": "upstream_error"}
    assert harbor.calls == [ARTIFACTS]


@pytest.mark.parametrize("harbor", ["other-cluster"], indirect=True)
async def test_cluster_scope(client: _Client, harbor: Harbor) -> None:
    resp = await client.get(REPORT, headers=HEADERS)
    assert resp.status == 403
    assert harbor.checked == [f"image://other-cluster/{REPO}"]
    assert not harbor.calls


async def test_routes(client: _Client, harbor: Harbor) -> None:
    resp = await client.get(f"/v2/{REPO}/scan", headers=HEADERS)
    assert resp.status == 404
    resp = await client.post(SCAN, headers=HEADERS)
    assert resp.status == 405
    assert "GET" in resp.headers["Allow"]
    assert await resp.json() == {"code": "method_not_allowed"}
    assert not harbor.calls


@pytest.mark.parametrize("total", ["invalid", "1", "-1"])
async def test_inconsistent_page(client: _Client, harbor: Harbor, total: str) -> None:
    harbor.responses[ARTIFACTS] = json_response([], headers={"X-Total-Count": total})
    resp = await client.get(SCAN, headers=HEADERS)
    harbor.release.set()
    assert resp.status == 502
    assert await resp.json() == {"code": "upstream_error"}
    assert harbor.calls == [ARTIFACTS]


async def test_oversized_digest(client: _Client, harbor: Harbor) -> None:
    harbor.artifacts[0]["digest"] = "x" * 256
    resp = await client.get(SCAN, headers=HEADERS)
    assert resp.status == 502
    assert await resp.json() == {"code": "upstream_error"}


async def test_malformed_tag_lookup(client: _Client, harbor: Harbor) -> None:
    harbor.responses[ADDITION] = Response(status=404)
    harbor.responses[f"{ARTIFACTS}/latest"] = json_response({})
    resp = await client.get(REPORT, headers=HEADERS)
    assert resp.status == 502
    assert await resp.json() == {"code": "upstream_error"}


async def test_negligible_scan(client: _Client, harbor: Harbor) -> None:
    harbor.artifacts[0]["scan_overview"] = {
        MIME: {
            "scan_status": "Success",
            "severity": "Negligible",
            "summary": {"total": 2, "summary": {"None": 1, "Negligible": 1}},
        }
    }
    resp = await client.get(SCAN, headers=HEADERS)
    tag = (await resp.json())["tags"][0]
    assert tag["severity"] == "None"
    assert tag["counts"]["None"] == 2
    assert len(tag["counts"]) == 6


@pytest.mark.parametrize("query", ["", "?severity=none", "?severity=NeGliGible"])
async def test_negligible_items(client: _Client, harbor: Harbor, query: str) -> None:
    harbor.items = [
        {"id": level, "severity": level, "package": "lib", "version": "1"}
        for level in ("Negligible", "None", "Low")
    ]
    resp = await client.get(REPORT + query, headers=HEADERS)
    data = await resp.json()
    expected = ["None", "None"] if query else ["None", "None", "Low"]
    assert [item["severity"] for item in data["items"]] == expected
    assert data["total"] == len(expected)
    assert data["total_all"] == 3


@pytest.mark.parametrize("path", [SCAN, REPORT])
async def test_unknown_query(client: _Client, path: str) -> None:
    resp = await client.get(
        path + "?_=1&_=2&project=x&url=http://evil", headers=HEADERS
    )
    assert resp.status == 200
    resp = await client.get(path + "?_=1&limit=0", headers=HEADERS)
    assert resp.status == 400
    assert await resp.json() == {"code": "bad_request"}


@pytest.mark.parametrize("body", [{}, {"application/spdx+json": {}}, {MIME: None}])
async def test_absent_report(
    client: _Client, harbor: Harbor, body: dict[str, Any]
) -> None:
    harbor.responses[ADDITION] = json_response(body)
    resp = await client.get(REPORT, headers=HEADERS)
    assert resp.status == 404
    assert await resp.json() == {"code": "report_not_found"}
    assert harbor.calls == [ADDITION]


@pytest.mark.parametrize("harbor", ["serial"], indirect=True)
async def test_scan_queue_timeout(
    client: _Client, harbor: Harbor, monkeypatch: pytest.MonkeyPatch
) -> None:
    harbor.release.clear()
    first = asyncio.ensure_future(client.get(REPORT, headers=HEADERS))
    try:
        await asyncio.wait_for(harbor.started.wait(), 2)
        monkeypatch.setattr("platform_registry_api.api.SCAN_TIMEOUT", 0.1)
        resp = await client.get(SCAN, headers=HEADERS)
        assert resp.status == 502
        assert await resp.json() == {"code": "upstream_error"}
        assert harbor.calls == [ADDITION]
        assert len(harbor.checked) == 2
    finally:
        harbor.release.set()
        assert (await first).status == 200


async def test_scan_error_log(
    client: _Client, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def fail(*args: Any) -> None:
        raise RuntimeError("https://harbor/artifacts?value=secret")

    monkeypatch.setattr(
        "platform_registry_api.upstream_client.UpstreamV2ApiClient.harbor_scan_tags",
        fail,
    )
    resp = await client.get(SCAN + "?value=secret", headers=HEADERS)
    assert resp.status == 500
    assert await resp.json() == {"code": "internal_error"}
    assert "Scan route=scan status=500" in caplog.messages
    assert "secret" not in caplog.text
