from typing import Annotated, Any

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    NonNegativeInt,
    TypeAdapter,
)


SCAN_STATUSES = {
    "Pending": "pending",
    "Scheduled": "pending",
    "Running": "running",
    "Success": "success",
    "Error": "failed",
    "Stopped": "stopped",
}
SEVERITIES = ("Critical", "High", "Medium", "Low", "None", "Unknown")
REPORT_TYPES = (
    "application/vnd.security.vulnerability.report; version=1.1",
    "application/vnd.scanner.adapter.vuln.report.harbor+json; version=1.0",
    "application/vnd.security.vulnerability.report",
)


def normalize_severity(value: str) -> str:
    return "None" if value.lower() == "negligible" else value


Severity = Annotated[str, AfterValidator(normalize_severity)]


class HarborModel(BaseModel):
    model_config = ConfigDict(strict=True)


class Summary(HarborModel):
    total: NonNegativeInt
    fixable: NonNegativeInt = 0
    summary: dict[str, NonNegativeInt] | None = None


class Scan(HarborModel):
    model_config = ConfigDict(str_max_length=128)

    scan_status: str
    severity: Severity | None = None
    start_time: str | None = None
    end_time: str | None = None
    summary: Summary | None = None


class Tag(HarborModel):
    name: str = Field(min_length=1, max_length=128)


class Artifact(HarborModel):
    digest: str | None = Field(default=None, max_length=255)
    tags: list[Tag] | None = None
    scan_overview: dict[str, Any] | None = None


class Vulnerability(HarborModel):
    id: str
    package: str
    version: str
    fix_version: str | None = None
    severity: Severity
    links: list[str] | None = None


class Report(HarborModel):
    vulnerabilities: list[Vulnerability] | None


ARTIFACTS = TypeAdapter(list[Artifact])


def vulnerability_report(reports: dict[str, Any]) -> Any:
    for mime in REPORT_TYPES:
        if mime in reports:
            return reports[mime]
    return None


def scan_rows(artifact: Artifact) -> list[dict[str, Any]]:
    if not artifact.tags:
        return []
    if not artifact.digest:
        raise ValueError("Missing digest")
    report = vulnerability_report(artifact.scan_overview or {})
    scan = Scan.model_validate(report) if report is not None else Scan(scan_status="")
    status = SCAN_STATUSES.get(scan.scan_status, "not_scanned")
    success = status == "success"
    finished = status in {"success", "failed", "stopped"}
    summary = scan.summary if success else None
    counts = None
    if success:
        if summary is None:
            raise ValueError("Missing summary")
        values = summary.summary or {}
        counts = {name: values.get(name, 0) for name in SEVERITIES}
        counts["None"] += values.get("Negligible", 0)
    return [
        {
            "tag": tag.name,
            "digest": artifact.digest,
            "scan_status": status,
            "severity": scan.severity if success else None,
            "started_at": scan.start_time,
            "finished_at": scan.end_time if finished else None,
            "total": summary.total if summary else None,
            "fixable": summary.fixable if summary else None,
            "counts": counts,
        }
        for tag in artifact.tags
    ]


def artifact_page(
    data: Any, page_size: int, remaining: int
) -> tuple[int, list[dict[str, Any]]]:
    if not isinstance(data, list) or len(data) > page_size:
        raise ValueError("Invalid Harbor page")
    artifacts = ARTIFACTS.validate_python(data)
    if sum(len(artifact.tags or []) for artifact in artifacts) > remaining:
        raise ValueError("Too many tags")
    return len(artifacts), [
        row for artifact in artifacts for row in scan_rows(artifact)
    ]


def vulnerability_page(
    reports: dict[str, Any], severity: str | None, offset: int, limit: int
) -> dict[str, Any] | None:
    data = vulnerability_report(reports)
    if data is None:
        return None
    report = Report.model_validate(data)
    items = report.vulnerabilities or []
    total_all = len(items)
    if severity is not None:
        items = [item for item in items if item.severity.lower() == severity.lower()]
    return {
        "total": len(items),
        "total_all": total_all,
        "items": [
            {
                **item.model_dump(),
                "fix_version": item.fix_version or None,
                "links": item.links or [],
            }
            for item in items[offset : offset + limit]
        ],
    }
