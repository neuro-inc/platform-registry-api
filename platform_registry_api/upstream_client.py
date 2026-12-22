import asyncio
import json
import logging
from collections import defaultdict
from collections.abc import AsyncIterator, Sequence
from types import TracebackType
from typing import Any, Self
from urllib.parse import quote

import aiohttp
from aiohttp.web import HTTPBadRequest, Request, StreamResponse
from multidict import MultiDict
from yarl import URL

from .auth_strategies import AbstractAuthStrategy, BasicAuthStrategy, OAuthStrategy
from .config import UpstreamRegistryConfig
from .scans import Artifact, artifact_page


MAX_HARBOR_BYTES = 16 * 1024 * 1024
MAX_HARBOR_PAGES = 100
MAX_SCAN_TAGS = 10000

LOGGER = logging.getLogger(__name__)

PROXY_STRIP_REQUEST_HEADERS = ("Host", "Transfer-Encoding", "Connection", "Cookie")
PROXY_STRIP_RESPONSE_HEADERS = (
    "Transfer-Encoding",
    "Content-Encoding",
    "Connection",
    "Set-Cookie",
)
MANIFEST_MEDIA_TYPES = (
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.docker.distribution.manifest.v2+json",
)


class UpstreamApiException(Exception):
    def __init__(self, *, code: int, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class ProjectImagesDeleteError(Exception):
    pass


class UpstreamV2ApiClient:
    def __init__(self, config: UpstreamRegistryConfig) -> None:
        self._url = config.endpoint_url
        self._repo_prefix = (
            URL(config.project) / config.repo / ""
        )  # Ensure slash at the end

        self._sem = asyncio.Semaphore(5)
        if config.scan_concurrency < 1:
            raise ValueError("Scan concurrency must be positive")
        self._scan_sem = asyncio.Semaphore(config.scan_concurrency)
        self._sock_connect_timeout_s = config.sock_connect_timeout_s
        self._sock_read_timeout_s = config.sock_read_timeout_s
        self._config = config

    def _upstream_repo_name(self, repo: str) -> str:
        if len(repo.split("/")) > 3:
            # There is a problem when registry project and org has the same name.
            # this is temporary solution.
            # when image name includes slash it will not work,
            # need to find better solution or
            # always create registry project with unique name.
            if repo.startswith(str(self._repo_prefix)):
                return repo
        return str(self._repo_prefix / repo)

    def _registry_repo_name(self, repo: str) -> str:
        if len(repo.split("/")) > 3:
            # There is a problem when registry project and org has the same name.
            # this is temporary solution.
            # when image name includes slash it will not work,
            # need to find better solution or
            # always create registry project with unique name.
            if repo.startswith(str(self._repo_prefix)):
                return repo[len(str(self._repo_prefix)) :]
        return repo

    @property
    def _v2_url(self) -> URL:
        return self._url / "v2/"

    def _v2_catalog_url(self) -> URL:
        return self._v2_url / "_catalog"

    def _v2_tags_list_url(self, repo: str) -> URL:
        return self._v2_url / self._upstream_repo_name(repo) / "tags" / "list"

    def _v2_image_manifests_tag_url(self, repo: str, tag: str) -> URL:
        return self._v2_url / self._upstream_repo_name(repo) / "manifests" / tag

    def _v2_image_manifests_digest_url(self, repo: str, digest: str) -> URL:
        return self._v2_url / self._upstream_repo_name(repo) / "manifests" / digest

    def _v2_repo_with_suffix(self, repo: str, suffix: str) -> URL:
        suffix_url = URL(suffix)
        return self._v2_url / self._upstream_repo_name(repo) / suffix_url.path

    def _get_catalog_scopes(self) -> Sequence[str]:
        return ("registry:catalog:*",)

    def _get_repo_scopes(
        self, repo: str, mounted_repo: str | None = None
    ) -> Sequence[str]:
        scopes = []
        scopes.append(f"repository:{self._upstream_repo_name(repo)}:*")
        if mounted_repo:
            scopes.append(f"repository:{self._upstream_repo_name(mounted_repo)}:*")
        return scopes

    async def get_auth_strategy(self) -> AbstractAuthStrategy:
        if self._config.is_basic:
            return BasicAuthStrategy(
                username=self._config.basic_username,
                password=self._config.basic_password,
            )
        if self._config.is_oauth:
            return OAuthStrategy(
                client=self._client,
                token_url=self._config.token_endpoint_url,
                token_service=self._config.token_service,
                token_username=self._config.token_endpoint_username,
                token_password=self._config.token_endpoint_password,
            )
        ext_txt = f"Unsupported upstream type: {self._config.type}"
        raise Exception(ext_txt)

    async def __aenter__(self) -> Self:
        self._client = await self._create_http_client()
        self._auth_strategy = await self.get_auth_strategy()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    async def _create_http_client(self) -> aiohttp.ClientSession:
        # Note: Harbor registry requires disable cookies for turn off
        # csrf token validation
        return aiohttp.ClientSession(
            raise_for_status=raise_for_status, cookie_jar=aiohttp.DummyCookieJar()
        )

    async def aclose(self) -> None:
        assert self._client
        await self._client.close()

    def _is_upstream_gar(self) -> bool:
        assert self._url.host
        return self._url.host.endswith(".pkg.dev")

    async def auth_headers(self, scopes: Sequence[str] = ()) -> dict[str, str]:
        return await self._auth_strategy.get_headers(scopes)

    def _harbor_project_url(self) -> URL:
        project = self._config.project
        if not project or "/" in project or project in {".", ".."}:
            raise ValueError("Invalid Harbor project")
        return self._url / "api/v2.0/projects" / project

    def _harbor_artifacts_url(self, repo: str) -> URL:
        name = f"{self._config.repo}/{repo}" if self._config.repo else repo
        return (
            self._harbor_project_url()
            / "repositories"
            / quote(name, safe="")
            / "artifacts"
        )

    async def _harbor_get(
        self, url: URL, *, allow_empty: bool = False
    ) -> tuple[Any, int | None]:
        timeout = aiohttp.ClientTimeout(
            total=30,
            sock_connect=self._sock_connect_timeout_s,
            sock_read=self._sock_read_timeout_s,
        )
        headers = await self.auth_headers()
        async with (
            self._scan_sem,
            self._client.get(
                url,
                headers={**headers, "Accept-Encoding": "identity"},
                auto_decompress=False,
                allow_redirects=False,
                raise_for_status=False,
                timeout=timeout,
            ) as resp,
        ):
            if resp.status == 204 and allow_empty:
                return None, None
            if resp.status != 200:
                raise UpstreamApiException(code=resp.status, message="Harbor error")
            body = bytearray()
            async for chunk in resp.content.iter_chunked(65536):
                if len(body) + len(chunk) > MAX_HARBOR_BYTES:
                    raise ValueError("Harbor response too large")
                body.extend(chunk)
            total = resp.headers.get("X-Total-Count")
            data = await asyncio.to_thread(json.loads, body)
            if data is None:
                raise ValueError("Empty Harbor response")
            return data, int(total) if total is not None else None

    async def harbor_scanner_enabled(self) -> bool:
        try:
            scanner, _ = await self._harbor_get(
                self._harbor_project_url() / "scanner", allow_empty=True
            )
        except UpstreamApiException as exc:
            if exc.code == 404:
                return False
            raise
        if scanner is None:
            return False
        if (
            not isinstance(scanner, dict)
            or not isinstance(scanner.get("name"), str)
            or not scanner["name"]
        ):
            raise ValueError("Invalid scanner")
        return True

    async def harbor_scan_tags(self, repo: str) -> list[dict[str, Any]]:
        url = self._harbor_artifacts_url(repo)
        page_size = 100
        seen = 0
        tags: list[dict[str, Any]] = []
        for page in range(1, MAX_HARBOR_PAGES + 1):
            data, total = await self._harbor_get(
                url.with_query(
                    with_scan_overview="true",
                    with_tag="true",
                    page=page,
                    page_size=page_size,
                )
            )
            count, rows = await asyncio.to_thread(
                artifact_page, data, page_size, MAX_SCAN_TAGS - len(tags)
            )
            tags.extend(rows)
            seen += count
            if total is None:
                if count < page_size:
                    return tags
            elif seen == total:
                return tags
            elif not count or seen > total:
                raise ValueError("Inconsistent Harbor pagination")
        raise ValueError("Too many Harbor pages")

    async def harbor_vulnerabilities(self, repo: str, tag: str) -> dict[str, Any]:
        url = self._harbor_artifacts_url(repo) / tag / "additions/vulnerabilities"
        report, _ = await self._harbor_get(url)
        if not isinstance(report, dict):
            raise ValueError("Invalid vulnerability report")
        return report

    async def harbor_missing_code(self, repo: str, tag: str) -> str:
        url = self._harbor_artifacts_url(repo)
        try:
            artifact, _ = await self._harbor_get(url / tag)
            if not Artifact.model_validate(artifact).digest:
                raise ValueError("Missing digest")
        except UpstreamApiException as exc:
            if exc.code != 404:
                raise
            data, _ = await self._harbor_get(url.with_query(page=1, page_size=1))
            await asyncio.to_thread(artifact_page, data, 1, MAX_SCAN_TAGS)
            return "tag_not_found"
        return "report_not_found"

    async def v2(self) -> dict[str, str]:
        headers = await self.auth_headers()
        async with self._client.get(self._v2_url, headers=headers) as response:
            return await response.json()

    async def list_images(
        self,
        org_project_filters: Sequence[str],
        n: int | None = None,
        last: str | None = None,
    ) -> AsyncIterator[str]:
        if not org_project_filters:
            return
        page_size = n or self._config.max_catalog_entries
        url = self._v2_catalog_url().with_query(n=page_size)
        if last:
            url = url.update_query(last=last)
        scopes = self._get_catalog_scopes()
        while True:
            headers = await self.auth_headers(scopes)
            async with self._client.get(url, headers=headers) as response:
                response_json = await response.json()

                if not response_json.get("repositories"):
                    break

                for image in response_json["repositories"]:
                    if any(
                        image.startswith(f"{self._repo_prefix / org_project}/")
                        for org_project in org_project_filters
                    ):
                        yield image[len(str(self._repo_prefix)) :]

                url = response.links.get("next", {}).get("url")  # type: ignore
                if not url:
                    break
                url = url.update_query(n=page_size)

    async def image_tags_list(self, repo: str) -> list[str]:
        scopes = self._get_repo_scopes(repo)
        headers = await self.auth_headers(scopes)
        async with self._client.get(
            self._v2_tags_list_url(repo), headers=headers
        ) as response:
            response_json = await response.json()
            return response_json["tags"] or []

    async def image_digest(self, repo: str, tag: str) -> str:
        scopes = self._get_repo_scopes(repo)
        headers = await self.auth_headers(scopes)
        headers["Accept"] = ", ".join(MANIFEST_MEDIA_TYPES)
        async with self._client.get(
            self._v2_image_manifests_tag_url(repo, tag),
            headers=headers,
        ) as response:
            return response.headers["Docker-Content-Digest"]

    async def delete_tag(self, repo: str, tag: str) -> None:
        async with self._sem:
            scopes = self._get_repo_scopes(repo)
            headers = await self.auth_headers(scopes)
            async with self._client.delete(
                self._v2_image_manifests_tag_url(repo, tag), headers=headers
            ) as response:
                assert response.status == 202

    async def delete_image_manifest(
        self, repo: str, digest: str, tags: list[str]
    ) -> None:
        async with self._sem:
            if self._is_upstream_gar():
                # GAR requires deleting tags before deleting the repo manifest
                async with asyncio.TaskGroup() as tg:
                    for tag in tags:
                        tg.create_task(self.delete_tag(repo, tag))
            scopes = self._get_repo_scopes(repo)
            headers = await self.auth_headers(scopes)
            async with self._client.delete(
                self._v2_image_manifests_digest_url(repo, digest), headers=headers
            ) as response:
                assert response.status == 202

    async def _get_images_for_delete(
        self, org: str, project: str, failures: list[str]
    ) -> AsyncIterator[tuple[str, str, list[str]]]:
        async for repo in self.list_images(org_project_filters=[f"{org}/{project}"]):
            try:
                repo_tags = await self.image_tags_list(repo)
            except Exception:
                LOGGER.exception("Failed to list tags of %r", repo)
                failures.append(repo)
                continue
            digest_tags = defaultdict(list)
            for tag in repo_tags:
                try:
                    digest = await self.image_digest(repo, tag)
                except Exception:
                    LOGGER.exception("Failed to get digest of %s:%s", repo, tag)
                    failures.append(f"{repo}:{tag}")
                    continue
                digest_tags[digest].append(tag)
            for digest, tags in digest_tags.items():
                yield repo, digest, tags

    async def _delete_project_image(
        self, repo: str, digest: str, tags: list[str], failures: list[str]
    ) -> None:
        try:
            await self.delete_image_manifest(repo, digest, tags)
        except Exception:
            LOGGER.exception("Failed to delete %s@%s", repo, digest)
            failures.append(f"{repo}@{digest}")

    async def delete_project_images(self, org: str, project: str) -> None:
        failures: list[str] = []
        async with asyncio.TaskGroup() as tg:
            async for repo, digest, tags in self._get_images_for_delete(
                org, project, failures
            ):
                tg.create_task(self._delete_project_image(repo, digest, tags, failures))
        if failures:
            LOGGER.error(
                "Failed to delete images of %s/%s, %d failed: %s",
                org,
                project,
                len(failures),
                ", ".join(failures),
            )
            raise ProjectImagesDeleteError

    def _is_pull_request(self, request: Request) -> bool:
        return request.method in ("HEAD", "GET")

    def _client_timeout(self, request: Request) -> aiohttp.ClientTimeout:
        sock_read_timeout_s = None
        if self._is_pull_request(request):
            sock_read_timeout_s = self._sock_read_timeout_s
        return aiohttp.ClientTimeout(
            total=None,
            connect=None,
            sock_connect=self._sock_connect_timeout_s,
            sock_read=sock_read_timeout_s,
        )

    def _proxy_params(
        self, request: Request, *, drop_mount: bool
    ) -> tuple[MultiDict[str], str | None]:
        params = MultiDict(request.query)
        if drop_mount:
            params.popall("mount", None)
            params.popall("from", None)
        if mounted_repo := params.get("from"):
            upstream_mounted_repo = self._upstream_repo_name(mounted_repo)
            params["from"] = upstream_mounted_repo
        return params, mounted_repo

    async def proxy_request(
        self, request: Request, *, drop_mount: bool = False
    ) -> StreamResponse:
        """
        This method works only for /{repo:.+}/{path_suffix:(tags|manifests|blobs)/.*}
        """
        repo = request.match_info["repo"]
        path_suffix = request.match_info["path_suffix"]

        try:
            request_origin = request.url.origin()
        except ValueError as exc:
            raise HTTPBadRequest(text="Invalid forwarded host") from exc

        headers = request.headers.copy()
        for name in PROXY_STRIP_REQUEST_HEADERS:
            headers.popall(name, None)

        if self._is_pull_request(request):
            data = None
        else:
            data = request.content.iter_any()

        params, mounted_repo = self._proxy_params(request, drop_mount=drop_mount)
        scopes = self._get_repo_scopes(repo, mounted_repo)
        auth_headers = await self.auth_headers(scopes)
        headers.update(auth_headers)
        url = self._v2_repo_with_suffix(repo, path_suffix)
        if params:
            url = url.update_query(params)

        async with self._client.request(
            method=request.method,
            url=url,
            headers=headers,
            skip_auto_headers=("Content-Type",),
            data=data,
            timeout=self._client_timeout(request),
        ) as client_response:
            response_headers = client_response.headers.copy()
            for name in PROXY_STRIP_RESPONSE_HEADERS:
                response_headers.popall(name, None)

            if "Location" in response_headers:
                location_url = URL(response_headers["Location"])
                if location_url.host:
                    response_headers["Location"] = str(
                        request_origin.join(location_url.relative())
                    )
                else:
                    response_headers["Location"] = str(self._url.join(location_url))

            response = StreamResponse(
                status=client_response.status, headers=response_headers
            )

            await response.prepare(request)

            async for chunk, _ in client_response.content.iter_chunks():
                if chunk:
                    await response.write(chunk)
                else:
                    break

            await response.write_eof()
            return response


async def raise_for_status(response: aiohttp.ClientResponse) -> None:
    if not 200 <= response.status < 300:
        raise UpstreamApiException(code=response.status, message=await response.text())
    return
