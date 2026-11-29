"""HTTP contract and operator boundary. Run exactly one API process."""
from collections import defaultdict, deque
from dataclasses import replace
from contextlib import asynccontextmanager
import hmac
import ipaddress
import logging
import os
from decimal import InvalidOperation
import re
import secrets
import threading
import time
import sqlite3
from typing import Literal

from fastapi import FastAPI, Header, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field

from . import __version__
from .config import ROOT, Settings, load_local_env, runtime_code_hash
from .service import CURATED_MODES, PUBLIC_MODES, RunService, ServiceError
from .storage import RunNotFound, StoreConflict
from .workspace import WorkspaceError
from .web_imports import IMPORT_BODY_LIMIT, WebImportError, WebImportStore
from .members import MemberRegistry, digest
from .demo_budget import DemoBilling
from .demo_quota import PublicDemoIPQuota
from .exports import repair_zip

CSP = ("default-src 'self'; script-src 'self'; style-src 'self'; "
       "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")


class CreateRun(BaseModel):
    model_config = ConfigDict(extra="forbid")
    task_id: str = Field(pattern=r"^[a-z0-9-]{3,64}$")
    mode: Literal["demo", "live", "curated"] = "demo"
    preflight_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")


class MemberLogin(BaseModel):
    model_config = ConfigDict(extra="forbid")
    invite_code: str = Field(strict=True, min_length=16, max_length=256)
    api_key: str = Field(strict=True, min_length=16, max_length=256)


class ApproveRun(BaseModel):
    model_config = ConfigDict(extra="forbid")
    proposal_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    expected_version: int = Field(ge=0, strict=True)


class ResumeRun(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_version: int = Field(ge=0, strict=True)


class UploadedSource(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str = Field(strict=True, min_length=1, max_length=512)
    content: str = Field(strict=True, max_length=128 * 1024)


class PreviewImport(BaseModel):
    model_config = ConfigDict(extra="forbid")
    manifest: dict = Field(strict=True)
    files: list[UploadedSource] = Field(min_length=2, max_length=200)


class CommitImport(BaseModel):
    model_config = ConfigDict(extra="forbid")
    preview_id: str = Field(strict=True, pattern=r"^upload-[a-f0-9]{64}$")


def _configured_service(settings):
    """Wire the site-funded provider only for the main application instance."""
    if not settings.public_demo or os.getenv("PATCHTRAIL_CURATED_DEMO", "").strip().lower() != "true":
        return RunService(settings)
    logger = logging.getLogger(__name__)
    try:
        quota = PublicDemoIPQuota(max_starts=int(os.getenv("PATCHTRAIL_CURATED_IP_LIMIT", "2")))
    except ValueError:
        logger.warning("Public model demo unavailable: invalid PATCHTRAIL_CURATED_IP_LIMIT")
        quota = None
    try:
        billing = DemoBilling(settings.data_dir / "curated-billing",
                              os.getenv("PATCHTRAIL_CURATED_API_KEY", "").strip(),
                              daily_cap_yuan=os.getenv("PATCHTRAIL_CURATED_DAILY_CNY", "2"))
    except (InvalidOperation, ValueError):
        logger.warning("Public model demo unavailable: invalid PATCHTRAIL_CURATED_DAILY_CNY")
        billing = None
    return RunService(settings, billing=billing, demo_limiter=quota)


def create_app(service=None, *, load_project_env=True):
    owned = service is None
    if owned and load_project_env:
        load_local_env()
    active = service if service is not None else _configured_service(Settings())

    @asynccontextmanager
    async def lifespan(app):
        yield
        members.close()
        for member_service in member_services.values():
            member_service.close()
        if owned:
            active.close()

    app = FastAPI(title="PatchTrail", version=__version__, docs_url=None, redoc_url=None,
                  openapi_url="/api/openapi.json", lifespan=lifespan)
    app.state.service = active
    imports = WebImportStore(active.settings.data_dir / "web-imports", active.catalog)
    app.state.web_imports = imports
    members = MemberRegistry(active.settings.data_dir)
    member_services, member_imports = {}, {}
    app.state.members = members
    app.state.member_services = member_services

    def member_service(member_id):
        with active.pool.lock:
            if member_id not in member_services:
                settings = replace(active.settings, data_dir=members.directory / member_id,
                                   api_key="", admin_token="", base_url="https://api.deepseek.com",
                                   provider_kind="deepseek", model=active.settings.member_model,
                                   compatible_api_key="", model_options={}, preserve_reasoning_content=False,
                                   output_token_parameter="max_tokens")
                current = RunService(settings, runner=active.runner, dispatch=active.dispatch,
                    pool=active.pool, member=True,
                    credential_provider=lambda credential: members.provider(credential, settings))
                member_services[member_id] = current
                member_imports[member_id] = WebImportStore(settings.data_dir / "web-imports", current.catalog)
            return member_services[member_id]

    # Register dormant members too, so their durable active runs count globally.
    for member_id in members.member_ids():
        member_service(member_id)
    recent = defaultdict(deque)
    rate_lock = threading.Lock()

    def is_operator(request):
        configured = active.settings.admin_token
        supplied = request.headers.get("authorization", "")
        return bool(configured) and hmac.compare_digest(supplied.encode(), ("Bearer " + configured).encode())

    def trusted_transport(request):
        # Use the ASGI scheme established by the trusted server/proxy layer;
        # never read client-supplied forwarding headers here.
        if request.url.scheme == "https":
            return True
        client_host = request.client.host if request.client else ""
        requested_host = request.url.hostname or ""
        def loopback(value):
            try:
                return ipaddress.ip_address(value).is_loopback
            except ValueError:
                return False
        return (request.url.scheme == "http" and loopback(client_host)
                and (requested_host == "localhost" or loopback(requested_host)))

    def require_member_transport(request):
        if trusted_transport(request):
            return
        raise ServiceError("https_required", "Member credentials require HTTPS; HTTP is allowed only for local loopback development", 400)

    def scope(request):
        if is_operator(request):
            return active, imports, "operator", None
        authorization = request.headers.get("authorization", "")
        if authorization:
            if not authorization.startswith("Bearer "):
                raise ServiceError("session_expired", "Invalid authentication", 401)
            credential = digest(authorization[7:])
            session = members.session(credential)
            require_member_transport(request)
            current = member_service(session["member_id"])
            return current, member_imports[session["member_id"]], "member", credential
        return active, imports, "anonymous", None

    def operator(request):
        current, store, role, credential = scope(request)
        if role == "anonymous":
            raise ServiceError("operator_required", "Member or operator authentication is required", 401)
        return current, store, role, credential

    def cookie_name(request):
        return "__Host-patchtrail-visitor" if request.url.scheme == "https" else "patchtrail-local-visitor"

    def visitor_hash(request):
        if not trusted_transport(request):
            return None
        token = request.cookies.get(cookie_name(request), "")
        return digest(token) if re.fullmatch("[a-f0-9]{64}", token) else None

    def issue_visitor_cookie(request, response):
        response.set_cookie(cookie_name(request), secrets.token_hex(32), max_age=30 * 86400,
                            path="/", httponly=True, secure=request.url.scheme == "https", samesite="strict")

    def require_same_origin(request):
        # Browser ambient cookies may also be sent from a sibling origin on the same site.
        origin = request.headers.get("origin")
        if ((origin and origin != f"{request.url.scheme}://{request.url.netloc}")
                or request.headers.get("sec-fetch-site") in {"same-site", "cross-site"}):
            raise ServiceError("visitor_origin_required", "Use the public demonstration on its own origin", 403)

    def can_control(request, row):
        if is_operator(request):
            return True
        owner = row.get("curated_owner_hash")
        visitor = visitor_hash(request)
        return bool(owner and visitor and hmac.compare_digest(owner, visitor))

    def present(request, current, row, *, include_usage=True):
        result = current.present(row, include_usage=include_usage)
        if row["mode"] in CURATED_MODES:
            result["can_control"] = can_control(request, row)
        return result

    def access_run(request, row, *, mutate=False):
        current, _, role, _ = scope(request)
        if role == "anonymous" and (row["mode"] not in PUBLIC_MODES or not current.settings.public_demo):
            operator(request)
        if mutate and row["mode"] in CURATED_MODES and role == "anonymous":
            require_same_origin(request)
            if not can_control(request, row):
                raise ServiceError("visitor_owner_required", "Only the initiating visitor or operator can change this run", 403)

    @app.middleware("http")
    async def headers(request, call_next):
        def finish(response):
            response.headers["X-Content-Type-Options"] = "nosniff"
            response.headers["Referrer-Policy"] = "no-referrer"
            response.headers["Content-Security-Policy"] = CSP
            if request.url.path.startswith("/api/"):
                response.headers["Cache-Control"] = "no-store"
            return response

        # Reject login/session traffic before inspecting or consuming its body,
        # including when the caller supplies an operator token or no token.
        if request.url.path.rstrip("/") == "/api/session":
            try:
                require_member_transport(request)
            except ServiceError as exc:
                return finish(JSONResponse({"error": {"code": exc.code, "message": str(exc)}}, status_code=exc.status))
        if request.url.path.startswith("/api/") and request.headers.get("authorization"):
            try:
                scope(request)
            except ServiceError as exc:
                return finish(JSONResponse({"error": {"code": exc.code, "message": str(exc)}}, status_code=exc.status))
        is_import = request.url.path.startswith("/api/imports/")
        # Authenticate imports before consuming a byte of the source request body.
        if is_import:
            try:
                operator(request)
            except ServiceError as exc:
                return finish(JSONResponse({"error": {"code": exc.code, "message": str(exc)}}, status_code=exc.status))
            if request.headers.get("content-encoding", "identity").lower() not in {"", "identity"}:
                return finish(JSONResponse({"error": {"code": "import_invalid", "message": "Import uses uncompressed JSON text files only"}}, status_code=415))
            if request.method == "POST" and request.headers.get("content-type", "").split(";", 1)[0].lower() != "application/json":
                return finish(JSONResponse({"error": {"code": "import_invalid", "message": "Import requests require application/json"}}, status_code=415))
        limit = IMPORT_BODY_LIMIT if request.method == "POST" and request.url.path == "/api/imports/preview" else 4096
        try:
            length = int(request.headers.get("content-length", "0"))
        except ValueError:
            return finish(JSONResponse({"error": {"code": "invalid_length", "message": "Invalid request length"}}, status_code=400))
        if length < 0:
            return finish(JSONResponse({"error": {"code": "invalid_length", "message": "Invalid request length"}}, status_code=400))
        if length > limit:
            return finish(JSONResponse({"error": {"code": "request_too_large", "message": "Request exceeds this endpoint's body limit"}}, status_code=413))
        if request.method == "POST":
            parts, size = [], 0
            async for part in request.stream():
                size += len(part)
                if size > limit:
                    return finish(JSONResponse({"error": {"code": "request_too_large", "message": "Request exceeds this endpoint's body limit"}}, status_code=413))
                parts.append(part)
            # Starlette's fixed-version _CachedRequest replays this bounded body.
            request._body = b"".join(parts)
        response = await call_next(request)
        return finish(response)

    @app.exception_handler(WebImportError)
    async def invalid_web_import(request, exc):
        return JSONResponse({"error": {"code": exc.code, "message": str(exc)}}, status_code=exc.status)

    @app.exception_handler(ServiceError)
    async def service_error(request, exc):
        return JSONResponse({"error": {"code": exc.code, "message": str(exc)}}, status_code=exc.status)

    @app.exception_handler(StoreConflict)
    async def conflict(request, exc):
        return JSONResponse({"error": {"code": "state_conflict", "message": str(exc)}}, status_code=409)

    @app.exception_handler(RunNotFound)
    async def absent(request, exc):
        return JSONResponse({"error": {"code": "not_found", "message": "Run not found"}}, status_code=404)

    @app.exception_handler(WorkspaceError)
    async def invalid_project(request, exc):
        return JSONResponse({"error": {"code": "project_unavailable", "message": "Imported project snapshot validation failed"}}, status_code=503)

    @app.exception_handler(sqlite3.OperationalError)
    async def database_error(request, exc):
        busy = (getattr(exc, "sqlite_errorcode", 0) & 255) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
        if busy:
            return JSONResponse({"error": {"code": "storage_busy", "message":
                "Storage is temporarily busy; retry reads or reuse the original request key"}},
                status_code=503, headers={"Retry-After": "1"})
        return JSONResponse({"error": {"code": "storage_error", "message": "Storage operation failed"}}, status_code=500)

    @app.exception_handler(RequestValidationError)
    async def invalid(request, exc):
        # Do not echo arbitrary input (especially Authorization or operator values).
        return JSONResponse({"error": {"code": "invalid_request", "message": "Request fields do not match the API contract"}}, status_code=422)

    @app.post("/api/session")
    def login(body: MemberLogin, request: Request):
        key = "login:" + (request.client.host if request.client else "local")
        with rate_lock:
            now = time.monotonic()
            queue = recent[key]
            while queue and queue[0] < now - 60:
                queue.popleft()
            if len(queue) >= 12:
                raise ServiceError("rate_limited", "Please wait before signing in again", 429)
            queue.append(now)
        result = members.login(body.invite_code, body.api_key, active.settings.member_model)
        member_service(result["member_id"])
        return result

    @app.get("/api/session")
    def session_status(request: Request):
        current, _, role, credential = operator(request)
        result = {"role": role, "model": current.settings.model}
        if role == "member":
            session = members.session(credential)
            result.update(member_id=session["member_id"], expires_at=session["expires_at"])
        return result

    @app.delete("/api/session")
    def logout(request: Request):
        _, _, _, credential = operator(request)
        if credential:
            members.logout(credential)
        return {"logged_out": True}

    @app.get("/api/health")
    def health(request: Request, response: Response):
        if (active.settings.public_demo and not request.headers.get("authorization")
                and trusted_transport(request) and visitor_hash(request) is None):
            issue_visitor_cookie(request, response)
        return {"status": "ok", "version": __version__, "model_configured": bool(active.settings.live_api_key),
                "runtime_code_hash": runtime_code_hash(), "run_limits": active.settings.limits,
                "model": active.settings.model, "operator_configured": bool(active.settings.admin_token),
                "container_available": active.runner.available(), "public_demo": active.settings.public_demo,
                "pytest_configured": bool(active.settings.pytest_image),
                "web_import_available": True, "byok_available": True, "session_ttl_seconds": members.ttl,
                "member_limits": {"active_runs": 2, "total_runs": 20, "snapshots": 5},
                "web_import_limits": {"max_files": 200, "max_file_bytes": 128 * 1024, "max_source_bytes": 2 * 1024 * 1024, "max_request_bytes": IMPORT_BODY_LIMIT},
                "demo_mode": "scripted provider by default; actual container verifier required",
                "curated_demo": active.curated_availability(),
                "scope": "public curated demo; operator-only bounded source-file previews and private snapshots; fixed tests; no archives, remote Git or shell"}

    @app.get("/api/demo/stats")
    def curated_stats():
        if not active.settings.public_demo:
            raise ServiceError("public_demo_disabled", "Public demo is disabled", 404)
        return active.curated_stats()

    @app.get("/api/tasks")
    def tasks(request: Request):
        current, _, role, _ = scope(request)
        return {"tasks": current.task_list(private=role != "anonymous"),
                "evaluation_scope": "public authored fixtures and operator-only imported snapshots; not blind external benchmark"}

    @app.get("/api/projects")
    def projects(request: Request):
        current, _, _, _ = operator(request)
        return {"projects": current.catalog.list_projects(), "import_method": "operator-only browser preview/commit or local manifest CLI"}

    def import_call(operation, *args):
        try:
            return operation(*args)
        except WebImportError:
            raise
        except (WorkspaceError, OSError, ValueError, TypeError):
            raise WebImportError("import_unavailable", "Import preview storage is unavailable; inspect it before retrying", 503) from None

    @app.post("/api/imports/preview")
    def preview_import(body: PreviewImport, request: Request):
        _, private_imports, _, _ = operator(request)
        return import_call(private_imports.preview, body.manifest, [item.model_dump() for item in body.files])

    @app.post("/api/imports/commit")
    def commit_import(body: CommitImport, request: Request):
        current, private_imports, role, _ = operator(request)
        with current.lock:
            preview = import_call(private_imports.get, body.preview_id)
            if role == "member" and not preview.get("committed_task") and len(current.catalog.list_tasks()) >= 5:
                raise ServiceError("member_quota", "Member project quota reached (5 snapshots)", 429)
            return import_call(private_imports.commit, body.preview_id)

    @app.get("/api/imports/{preview_id}")
    def import_status(preview_id: str, request: Request):
        _, private_imports, _, _ = operator(request)
        return import_call(private_imports.get, preview_id)

    @app.get("/api/runs")
    def runs(request: Request):
        current, _, role, _ = scope(request)
        if not current.settings.public_demo:
            operator(request)
        rows = current.store.list_runs()
        if role == "anonymous":
            rows = [row for row in rows if row["mode"] in PUBLIC_MODES]
        return {"runs": [present(request, current, row, include_usage=False) for row in rows]}

    @app.get("/api/runs/{run_id}")
    def run(run_id: str, request: Request):
        current, _, _, _ = scope(request)
        row = current.store.get_run(run_id)
        access_run(request, row)
        return present(request, current, row)

    @app.get("/api/runs/{run_id}/events")
    def events(run_id: str, request: Request, after: int = 0):
        current, _, _, credential = scope(request)
        access_run(request, current.store.get_run(run_id))
        if after < 0:
            raise ServiceError("invalid_cursor", "Event cursor cannot be negative")
        return {"events": current.store.events(run_id, after)}

    @app.get("/api/runs/{run_id}/report")
    def report(run_id: str, request: Request):
        current, _, _, _ = scope(request)
        row = current.store.get_run(run_id)
        access_run(request, row)
        return {"run": present(request, current, row), "events": current.store.events(run_id),
                "evidence_boundary": "scripted runtime checks and live model outcomes are separate; no claim of general repair accuracy"}

    @app.get("/api/runs/{run_id}/patch.diff", response_class=PlainTextResponse)
    def patch(run_id: str, request: Request):
        current, _, _, _ = scope(request)
        row = current.store.get_run(run_id)
        access_run(request, row)
        if not row.get("proposal"):
            raise ServiceError("patch_not_available", "This run has no patch proposal", 404)
        return PlainTextResponse(row["proposal"]["diff"], headers={
            "Content-Disposition": f'attachment; filename="patchtrail-{row["id"]}.diff"',
            "X-Proposal-Digest": row["proposal"]["digest"]})

    @app.post("/api/tasks/{task_id}/preflight")
    def preflight(task_id: str, request: Request):
        current, _, _, _ = operator(request)
        return current.preflight(task_id)

    @app.get("/api/runs/{run_id}/files.zip")
    def files(run_id: str, request: Request):
        current, _, _, _ = scope(request)
        access_run(request, current.store.get_run(run_id))
        return Response(repair_zip(current, run_id), media_type="application/zip", headers={
            "Content-Disposition": f'attachment; filename="patchtrail-{run_id}-files.zip"'})

    @app.post("/api/runs", status_code=201)
    def create(body: CreateRun, request: Request,
               idempotency_key: str = Header(alias="Idempotency-Key", min_length=8, max_length=128)):
        current, _, role, credential = scope(request)
        if body.mode == "curated" and (role == "member" or not current.settings.public_demo):
            raise ServiceError("curated_only", "Use a public built-in task for the sponsored demonstration", 403)
        if body.mode == "live" or body.task_id.startswith("project-") or not current.settings.public_demo:
            operator(request)
        owner_hash = None
        if body.mode == "curated" and role == "anonymous":
            require_same_origin(request)
            if not trusted_transport(request):
                raise ServiceError("https_required", "Public model runs need HTTPS or local loopback", 400)
            owner_hash = visitor_hash(request)
            if owner_hash is None:
                if request.query_params.get("visitor_cookie") == "1":
                    raise ServiceError("visitor_cookie_required", "Allow this site's cookie to start a public model run", 428)
                # Establish control before creating or billing. Repeating a lost handshake has no side effects.
                response = RedirectResponse(request.url.path + "?visitor_cookie=1", status_code=307)
                issue_visitor_cookie(request, response)
                return response
        key = (role + ":" + (credential or "")) if role == "member" else request.client.host if request.client else "local"
        # A retry of an existing key does not consume another public start allowance.
        if not current.store.find_request(idempotency_key):
            with rate_lock:
                now = time.monotonic()
                queue = recent[key]
                while queue and queue[0] < now - 60:
                    queue.popleft()
                if len(queue) >= 6:
                    raise ServiceError("rate_limited", "Please wait before starting another run", 429)
                queue.append(now)
        row = current.create(body.task_id, body.mode, idempotency_key, body.preflight_id, credential,
                             demo_peer=request.client.host if request.client else None, visitor_hash=owner_hash)
        return present(request, current, row)

    @app.post("/api/runs/{run_id}/approve")
    def approve(run_id: str, body: ApproveRun, request: Request):
        current, _, _, credential = scope(request)
        access_run(request, current.store.get_run(run_id), mutate=True)
        return present(request, current, current.approve(run_id, body.proposal_digest, body.expected_version))

    @app.post("/api/runs/{run_id}/cancel")
    def cancel(run_id: str, request: Request):
        current, _, _, credential = scope(request)
        access_run(request, current.store.get_run(run_id), mutate=True)
        return present(request, current, current.cancel(run_id))

    @app.post("/api/runs/{run_id}/resume")
    def resume(run_id: str, body: ResumeRun, request: Request):
        current, _, _, credential = scope(request)
        access_run(request, current.store.get_run(run_id), mutate=True)
        return present(request, current, current.resume(run_id, body.expected_version, credential))

    web = ROOT / "web"
    app.mount("/assets", StaticFiles(directory=web), name="assets")

    @app.get("/")
    def index():
        return FileResponse(web / "index.html")

    return app
