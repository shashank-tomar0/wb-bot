"""Admin endpoints: statement upload, the spec 5.8 log table, and pending approvals. All need the admin token."""

from __future__ import annotations

import hmac
import json
import logging
from html import escape

from fastapi import APIRouter, Depends, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse

from app.domain import ApprovalStatus, InputType, LogRecord
from app.pipeline import Pipeline
from app.statement import parse_statement_report

logger = logging.getLogger(__name__)

LOG_COLUMNS = list(LogRecord.model_fields)


def admin_guard(admin_token: str):
    """Same contract as the onboarding router: header `X-Admin-Token` or `?token=`; 503 when no token is set."""

    def require_admin(request: Request) -> None:
        if not admin_token:
            raise HTTPException(status_code=503, detail="admin token is not configured")
        sent = request.headers.get("x-admin-token") or request.query_params.get("token") or ""
        if not hmac.compare_digest(sent.encode(), admin_token.encode()):
            raise HTTPException(status_code=401, detail="invalid admin token")

    return require_admin


def admin_router(pipeline: Pipeline, *, admin_token: str, business_id: str) -> APIRouter:
    store = pipeline.store
    router = APIRouter(dependencies=[Depends(admin_guard(admin_token))])

    def expire() -> None:
        # Approvals only exist once rules do; before onboarding there is nothing to expire.
        if store.get_rules(business_id) is not None:
            pipeline.expire_approvals(business_id)

    def newest_first() -> list[LogRecord]:
        expire()
        return list(reversed(store.logs(business_id)))

    @router.post("/statements")
    def upload_statement(file: UploadFile) -> JSONResponse:
        try:
            payments, skipped = parse_statement_report(file.file.read())
        except ValueError as exc:  # unknown headers, or not UTF-8
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        before = {a.approval_id for a in store.pending_approvals(business_id)}
        error = None
        try:
            pipeline.handle_statement(business_id, payments)
        except Exception as exc:  # SIE down mid-file: report what was created so far
            logger.exception("statement upload failed")
            error = f"{type(exc).__name__}: {exc}"
            store.append_log(
                LogRecord(
                    timestamp=pipeline.clock(),
                    business_id=business_id,
                    customer_id=None,
                    input_type=InputType.STATEMENT_ROW,
                    input_language=None,
                    extracted_fields={"error": error},
                    match_candidate=None,
                    match_confidence=None,
                    rule_applied=None,
                    decision=None,
                    approval_status=ApprovalStatus.NOT_REQUIRED,
                    approver=None,
                    final_message_sent=None,
                    step="error",
                )
            )
        created = [a for a in store.pending_approvals(business_id) if a.approval_id not in before]
        body = {
            "payments": [p.model_dump(mode="json") for p in payments],
            "skipped": skipped,
            "approvals": [a.model_dump(mode="json") for a in created],
        }
        if error:
            return JSONResponse({**body, "detail": error}, status_code=502)
        return JSONResponse(body)

    @router.get("/logs.json")
    def logs_json() -> list[dict]:
        return [r.model_dump(mode="json") for r in newest_first()]

    @router.get("/logs", response_class=HTMLResponse)
    def logs_html() -> HTMLResponse:
        return HTMLResponse(_logs_page([r.model_dump(mode="json") for r in newest_first()]))

    @router.get("/approvals")
    def approvals() -> list[dict]:
        expire()
        return [a.model_dump(mode="json") for a in store.pending_approvals(business_id)]

    return router


def _cell(value) -> str:
    if value is None:
        return ""
    if isinstance(value, dict | list):
        value = json.dumps(value, ensure_ascii=False)
    return escape(str(value))


def _logs_page(rows: list[dict]) -> str:
    head = "".join(f"<th>{escape(c)}</th>" for c in LOG_COLUMNS)
    body = "".join("<tr>" + "".join(f"<td>{_cell(r.get(c))}</td>" for c in LOG_COLUMNS) + "</tr>" for r in rows)
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>Audit log</title>
<style>table{{border-collapse:collapse;font:13px sans-serif}}td,th{{border:1px solid #ccc;padding:4px;
vertical-align:top}}td{{max-width:28em;overflow-wrap:anywhere}}</style></head>
<body>
<h1>Audit log ({len(rows)} records, newest first)</h1>
<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>
</body></html>
"""
