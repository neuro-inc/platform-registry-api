import asyncio
import json
import logging
import re
from collections.abc import AsyncIterator, Sequence
from contextlib import AsyncExitStack
from importlib.metadata import version
from types import SimpleNamespace
from typing import Any
from urllib.parse import unquote

import aiohttp.web
import aiohttp_remotes
from aiohttp import ClientSession
from aiohttp.hdrs import (
    METH_DELETE,
    METH_GET,
    METH_PATCH,
    METH_POST,
    METH_PUT,
)
from aiohttp.typedefs import Handler
from aiohttp.web import (
    AppKey,
    Application,
    HTTPBadRequest,
    HTTPForbidden,
    HTTPUnauthorized,
    Request,
    Response,
    StreamResponse,
    json_response,
)
from aiohttp_security import (
    check_authorized,
    check_permission,
    permits,
    setup as setup_aiohttp_security,
)
from neuro_admin_client import AdminClient, ProjectUser, User as AdminUser
from neuro_auth_client import AuthClient, Permission, User
from neuro_auth_client.security import AuthPolicy, AuthScheme, IdentityPolicy
from neuro_logging import (
    init_logging,
    setup_sentry,
    trace,
)
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from yarl import URL

from platform_registry_api.project_deleter import ProjectDeleter

from .config import (
    Config,
    EnvironConfigFactory,
)
from .scans import SEVERITIES, Severity, vulnerability_page
from .upstream_client import UpstreamApiException, UpstreamV2ApiClient


logger = logging.getLogger(__name__)

UPLOAD_PATH_RE = re.compile(r"blobs/uploads(/[^/]*)?")
FORM_CONTENT_TYPES = frozenset(
    {"application/x-www-form-urlencoded", "multipart/form-data"}
)


V2_APP: AppKey[Application] = AppKey("v2_app")
UPSTREAM_CLIENT: AppKey[UpstreamV2ApiClient] = AppKey("upstream_client")
ADMIN: AppKey[AdminClient] = AppKey("admin")


class CatalogQueryParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    org: str | None = None
    project: str | None = None
    n: int | None = None
    last: str | None = None


class RootHandler:
    def register(self, app: aiohttp.web.Application) -> None:
        app.add_routes((aiohttp.web.get("/ping", self.handle_ping),))

    async def handle_ping(self, request: Request) -> Response:
        return Response(text="pong")


class RegistryHandler:
    def __init__(self, app: Application, config: Config) -> None:
        self._app = app
        self._config = config
        self._upstream_registry_config = config.upstream_registry

    @property
    def _upstream_client(self) -> UpstreamV2ApiClient:
        return self._app[UPSTREAM_CLIENT]

    async def _get_user_from_request(self, request: Request) -> User:
        try:
            user_name = await check_authorized(request)
        except ValueError as exc:
            raise HTTPBadRequest() from exc
        except HTTPUnauthorized:
            self._raise_unauthorized()
        return User(name=user_name)

    def _raise_unauthorized(self) -> None:
        raise HTTPUnauthorized(
            headers={"WWW-Authenticate": f'Basic realm="{self._config.server.name}"'}
        )

    def _has_dot_segment(self, value: str) -> bool:
        candidates = {value}
        try:
            candidates.add(URL(value).path)
            for _ in range(3):
                value = unquote(value)
                candidates.update((value, URL(value).path))
        except Exception:
            return True
        return any(
            segment in (".", "..")
            for candidate in candidates
            for segment in candidate.split("/")
        )

    def _is_invalid_repo_name(self, repo: str) -> bool:
        return (
            repo.startswith("/")
            or self._upstream_client._registry_repo_name(repo).startswith("/")
            or self._has_dot_segment(repo)
        )

    @trace
    async def _check_user_permissions(
        self, request: Request, permissions: Sequence[Permission]
    ) -> None:
        assert self._config.cluster_name
        logger.info("Checking %s", permissions)
        try:
            await check_permission(request, "ignored", permissions)
        except HTTPUnauthorized:
            self._raise_unauthorized()

    async def _check_read(self, request: Request, repo: str) -> None:
        permission = Permission(
            uri=f"image://{self._config.cluster_name}/{repo}",
            action="read",
        )
        await self._check_user_permissions(request, [permission])


class V2Handler(RegistryHandler):
    @property
    def _admin(self) -> AdminClient:
        return self._app[ADMIN]

    def register(self, app: aiohttp.web.Application) -> None:
        app.add_routes(
            (
                aiohttp.web.get("/", self.handle_version_check),
                aiohttp.web.get("/_catalog", self.handle_catalog),
                aiohttp.web.get(r"/{repo:.+}/tags/list", self.handle_repo_tags_list),
            )
        )
        app.add_routes(
            aiohttp.web.route(
                method,
                r"/{repo:.+}/{path_suffix:(tags|manifests|blobs)/.*}",
                self.handle,
            )
            for method in (
                # METH_HEAD,
                METH_GET,
                METH_POST,
                METH_DELETE,
                METH_PATCH,
                METH_PUT,
            )
        )

    def _upstream_exc_to_response(self, exception: UpstreamApiException) -> Response:
        try:
            json_data = json.loads(exception.message)
            return json_response(status=exception.code, data=json_data)
        except json.JSONDecodeError:
            return Response(status=exception.code, text=exception.message)

    async def handle_version_check(self, request: Request) -> Response:
        await self._get_user_from_request(request)
        try:
            v2_result = await self._upstream_client.v2()
            return json_response(v2_result)
        except UpstreamApiException as e:
            return self._upstream_exc_to_response(e)

    async def handle_catalog(self, request: Request) -> Response:  # noqa: C901
        try:
            params = CatalogQueryParams(**dict(request.query))  # type: ignore[arg-type]
        except ValidationError as e:
            raise HTTPBadRequest(text=e.json()) from e

        user = await self._get_user_from_request(request)
        user_response: tuple[AdminUser, list[ProjectUser]] = await self._admin.get_user(
            user.name, include_projects=True
        )

        org_project_filters = [
            f"{project.org_name}/{project.project_name}"
            for project in user_response[1]
            if (params.org is None or project.org_name == params.org)
            and (params.project is None or project.project_name == params.project)
        ]

        # NOTE: we don't need to check permissions, cause admin.get_user
        # already return projects with at least reader permission

        try:
            repositories = [
                repo
                async for repo in self._upstream_client.list_images(
                    org_project_filters=org_project_filters,
                    n=params.n,
                    last=params.last,
                )
            ]
            return json_response(data={"repositories": repositories})
        except UpstreamApiException as e:
            return self._upstream_exc_to_response(e)

    def _invalid_repo_name_response(self, repo: str) -> Response:
        return json_response(
            status=404,
            data={
                "errors": [
                    {
                        "code": "NAME_INVALID",
                        "message": "Invalid repository name",
                        "detail": {"name": repo},
                    }
                ]
            },
        )

    def _form_upload_start_response(self) -> Response:
        return json_response(
            status=400,
            data={
                "errors": [
                    {
                        "code": "UNSUPPORTED",
                        "message": "Form body is not supported on upload start",
                        "detail": None,
                    }
                ]
            },
        )

    async def handle_repo_tags_list(self, request: Request) -> Response:
        await self._get_user_from_request(request)
        repo = request.match_info["repo"]
        if self._is_invalid_repo_name(repo):
            return self._invalid_repo_name_response(repo)

        await self._check_read(request, repo)

        try:
            tags = await self._upstream_client.image_tags_list(repo=repo)
            return json_response(data={"name": repo, "tags": tags})
        except UpstreamApiException as e:
            return self._upstream_exc_to_response(e)

    async def handle(self, request: Request) -> StreamResponse:
        await self._get_user_from_request(request)
        repo = request.match_info["repo"]
        path_suffix = request.match_info["path_suffix"]
        if self._is_invalid_repo_name(repo):
            return self._invalid_repo_name_response(repo)
        if self._has_dot_segment(path_suffix):
            return self._invalid_repo_name_response(repo)
        upstream_suffix_path = URL(path_suffix).path
        is_upload = UPLOAD_PATH_RE.fullmatch(upstream_suffix_path) is not None
        mounted_repos = request.query.getall("from", [])
        invalid_mounted_repo = next(
            (m for m in mounted_repos if self._is_invalid_repo_name(m)), None
        )
        if invalid_mounted_repo is not None and not is_upload:
            return self._invalid_repo_name_response(invalid_mounted_repo)

        registry_repo = self._upstream_client._registry_repo_name(repo)
        permission = Permission(
            uri=f"image://{self._config.cluster_name}/{registry_repo}",
            action="read" if self._is_pull_request(request) else "write",
        )
        await self._check_user_permissions(request, [permission])

        if is_upload and request.content_type in FORM_CONTENT_TYPES:
            return self._form_upload_start_response()

        drop_mount = (
            not is_upload
            or not mounted_repos
            or len(mounted_repos) > 1
            or "" in mounted_repos
            or invalid_mounted_repo is not None
        )
        if not drop_mount and mounted_repos:
            registry_mounted_repo = self._upstream_client._registry_repo_name(
                mounted_repos[0]
            )
            mounted_permission = Permission(
                uri=f"image://{self._config.cluster_name}/{registry_mounted_repo}",
                action="read",
            )
            if not await self._has_user_permissions(request, [mounted_permission]):
                logger.info("No %s, starting a regular upload", mounted_permission)
                drop_mount = True

        try:
            return await self._upstream_client.proxy_request(
                request, drop_mount=drop_mount
            )
        except UpstreamApiException as e:
            return self._upstream_exc_to_response(e)

    def _is_pull_request(self, request: Request) -> bool:
        return request.method in ("HEAD", "GET")

    @trace
    async def _has_user_permissions(
        self, request: Request, permissions: Sequence[Permission]
    ) -> bool:
        logger.info("Checking %s", permissions)
        return await permits(request, "ignored", permissions)


SCAN_TIMEOUT = 30.0
REPO_COMPONENT = re.compile(r"[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*")
REPO_ROUTE_PATTERN = "{repo:(?s:.*)}"


class ScanQueryParams(BaseModel):
    limit: int = Field(default=100, ge=1, le=500)
    offset: int = Field(default=0, ge=0)
    severity: Severity | None = None


def scan_query(request: Request) -> ScanQueryParams:
    if any(
        len(request.query.getall(key, [])) > 1 for key in ScanQueryParams.model_fields
    ):
        raise HTTPBadRequest()
    try:
        params = ScanQueryParams.model_validate(dict(request.query))
    except ValidationError as exc:
        raise HTTPBadRequest() from exc
    if params.severity is not None and params.severity.title() not in SEVERITIES:
        raise HTTPBadRequest()
    return params


@aiohttp.web.middleware
async def scan_errors(request: Request, handler: Handler) -> StreamResponse:
    try:
        async with asyncio.timeout(SCAN_TIMEOUT):
            return await handler(request)
    except HTTPUnauthorized as exc:
        headers = {"WWW-Authenticate": exc.headers["WWW-Authenticate"]}
        return json_response({"code": "unauthorized"}, status=401, headers=headers)
    except HTTPForbidden:
        return json_response({"code": "forbidden"}, status=403)
    except HTTPBadRequest:
        return json_response({"code": "bad_request"}, status=400)
    except aiohttp.web.HTTPException as exc:
        return json_response(
            {"code": exc.reason.lower().replace(" ", "_")},
            status=exc.status,
            headers={"Allow": exc.headers["Allow"]} if "Allow" in exc.headers else None,
        )
    except UpstreamApiException as exc:
        logger.warning(
            "Scan route=%s upstream_status=%s", request.match_info.route.name, exc.code
        )
        if exc.code == 404:
            return json_response({"code": "image_not_found"}, status=404)
        return json_response({"code": "upstream_error"}, status=502)
    except aiohttp.ClientError, TimeoutError, ValueError, RecursionError:
        logger.warning("Scan route=%s status=502", request.match_info.route.name)
        return json_response({"code": "upstream_error"}, status=502)
    except Exception:
        logger.error("Scan route=%s status=500", request.match_info.route.name)
        return json_response({"code": "internal_error"}, status=500)


class ScanHandler(RegistryHandler):
    def register(self, app: Application) -> None:
        app.add_routes(
            (
                aiohttp.web.get(
                    f"/images/{REPO_ROUTE_PATTERN}/scan", self.handle_scan, name="scan"
                ),
                aiohttp.web.get(
                    f"/images/{REPO_ROUTE_PATTERN}/tags/{{tag:[^/]*}}/vulnerabilities",
                    self.handle_vulnerabilities,
                    name="vulnerabilities",
                ),
            )
        )

    async def _authorize(self, request: Request) -> str:
        if not (
            self._upstream_registry_config.is_basic
            and self._upstream_registry_config.scan_enabled
        ):
            raise aiohttp.web.HTTPNotFound(reason="scan_not_supported")
        if (
            self._config.auth.server_endpoint_url is None
            or "Authorization" not in request.headers
        ):
            self._raise_unauthorized()
        await self._get_user_from_request(request)
        repo = request.match_info["repo"]
        if (
            "%" in request.rel_url.raw_path
            or len(repo) > 255
            or repo.count("/") < 2
            or not all(REPO_COMPONENT.fullmatch(part) for part in repo.split("/"))
        ):
            raise HTTPBadRequest()
        await self._check_read(request, repo)
        return repo

    async def handle_scan(self, request: Request) -> Response:
        repo = await self._authorize(request)
        scan_query(request)
        tags = await self._upstream_client.harbor_scan_tags(repo)
        enabled = await self._upstream_client.harbor_scanner_enabled()
        return json_response(
            {"scanner": "enabled" if enabled else "disabled", "tags": tags},
        )

    async def handle_vulnerabilities(self, request: Request) -> Response:
        repo = await self._authorize(request)
        tag = request.match_info["tag"]
        if not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,127}", tag):
            raise HTTPBadRequest()
        params = scan_query(request)
        try:
            reports = await self._upstream_client.harbor_vulnerabilities(repo, tag)
        except UpstreamApiException as exc:
            if exc.code != 404:
                raise
            code = await self._upstream_client.harbor_missing_code(repo, tag)
            return json_response({"code": code}, status=404)
        page = await asyncio.to_thread(
            vulnerability_page, reports, params.severity, params.offset, params.limit
        )
        if page is None:
            return json_response({"code": "report_not_found"}, status=404)
        return json_response(page)


package_version = version("platform-registry-api")


async def add_version_to_header(request: Request, response: StreamResponse) -> None:
    response.headers["X-Service-Version"] = f"platform-registry-api/{package_version}"


class StrictAuthPolicy(AuthPolicy):
    def get_user_name_from_identity(self, identity: str | None) -> str | None:
        name = super().get_user_name_from_identity(identity)
        return name if isinstance(name, str) else None


def setup_security(app: aiohttp.web.Application, auth_client: AuthClient) -> None:
    identity_policy = IdentityPolicy(
        auth_scheme=AuthScheme.BASIC,
        default_identity="user" if auth_client.is_anonymous_access_allowed else None,
    )
    setup_aiohttp_security(app, identity_policy, StrictAuthPolicy(auth_client))


async def create_app(config: Config) -> aiohttp.web.Application:
    app = aiohttp.web.Application()

    await aiohttp_remotes.setup(app, aiohttp_remotes.XForwardedRelaxed())

    async def _init_app(app: aiohttp.web.Application) -> AsyncIterator[None]:
        async with AsyncExitStack() as exit_stack:

            async def on_request_redirect(
                session: ClientSession, ctx: SimpleNamespace, params: Any
            ) -> None:
                logger.debug("upstream redirect response: %s", params.response)

            trace_config = aiohttp.TraceConfig()
            trace_config.on_request_redirect.append(on_request_redirect)

            logger.info("Initializing Registry Client Session")

            auth_client = await exit_stack.enter_async_context(
                AuthClient(
                    url=config.auth.server_endpoint_url,
                    token=config.auth.service_token,
                )
            )

            setup_security(app, auth_client)

            upstream_client = await exit_stack.enter_async_context(
                UpstreamV2ApiClient(config=config.upstream_registry)
            )

            app[V2_APP][UPSTREAM_CLIENT] = upstream_client
            scan_app[UPSTREAM_CLIENT] = upstream_client

            admin = await exit_stack.enter_async_context(
                AdminClient(
                    base_url=config.admin.endpoint_url,
                    service_token=config.admin.token,
                )
            )
            app[V2_APP][ADMIN] = admin

            await exit_stack.enter_async_context(
                ProjectDeleter(upstream_client, config.events, config.cluster_name)
            )

            yield

    app.cleanup_ctx.append(_init_app)

    root_handler = RootHandler()
    root_handler.register(app)

    v2_app = aiohttp.web.Application()
    v2_handler = V2Handler(app=v2_app, config=config)
    v2_handler.register(v2_app)

    app[V2_APP] = v2_app

    app.add_subapp("/v2", v2_app)

    scan_app = Application(middlewares=[scan_errors])
    ScanHandler(scan_app, config).register(scan_app)
    app.add_subapp("/apis/registry/v1", scan_app)

    app.on_response_prepare.append(add_version_to_header)

    return app


def main() -> None:
    init_logging()

    config = EnvironConfigFactory().create()
    logger.info("Loaded config: %r", config)
    setup_sentry(ignore_errors=[HTTPUnauthorized, HTTPForbidden])
    aiohttp.web.run_app(
        create_app(config), host=config.server.host, port=config.server.port
    )


if __name__ == "__main__":
    main()
