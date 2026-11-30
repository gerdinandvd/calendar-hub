"""HTML pages. All mutations go through application use-cases."""

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse

from app.domain.errors import DomainError, NotFoundError, ValidationError
from app.ui.render import (
    _ADMIN,
    _health_view,
    _page,
    _render,
    _sentence,
    _sync_rows,
    _t,
)
from app.ui.source_errors import SourceFailure, domain_to_failure
from app.ui.source_views import (
    _after_mutation,
    _blank_errors,
    _chosen_kind,
    _create_mode,
    _draft,
    _edit_context,
    _errors,
    _find_source,
    _form,
    _form_fragment,
    _form_page,
    _kind_values,
    _listed_sources,
    _redirect,
    _saved,
    _source_main,
    _sources_panel,
)

router = APIRouter()


def _service(request: Request):
    return request.app.state.source_service


def _sync_service(request: Request):
    return request.app.state.ics_sync_service


def _token_service(request: Request):
    return request.app.state.token_service


def _caldav_context(request: Request) -> dict:
    info = _service(request).build_caldav_info()
    return {
        "host": info.host,
        "username": info.username,
        "collections": [
            {
                "name": item.name,
                "url": item.url,
                "color": item.color,
                "color_name": item.color_name,
            }
            for item in info.collections
        ],
    }


@router.get("/")
def home(request: Request) -> HTMLResponse:
    translate = _t(request)
    return _page(
        request,
        "home.html",
        {
            "title": translate("brand"),
            "sources": _listed_sources(request),
            "caldav": _caldav_context(request),
            "notice": "",
        },
    )


@router.get("/sources")
def sources_page(request: Request) -> HTMLResponse:
    return _page(
        request,
        "sources.html",
        {
            "title": _t(request)("nav.sources"),
            "sources": _listed_sources(request),
            "error": "",
        },
    )


@router.get("/sources/new")
def new_source_page(request: Request, kind: str = "private") -> HTMLResponse:
    mode = _create_mode(kind)
    chosen = _chosen_kind(kind)
    return _form_page(
        request,
        mode=mode,
        draft=_draft("", "Europe/Amsterdam", kind=chosen),
        errors=_blank_errors(),
    )


@router.post("/sources")
async def create_source_page(request: Request, kind: str = "private") -> HTMLResponse:
    form = await _form(request)
    chosen = _chosen_kind(kind)
    mode = _create_mode(kind)
    extra, extra_error = _kind_values(form, chosen, create=True)
    if isinstance(extra_error, SourceFailure):
        return _form_fragment(
            request,
            mode=mode,
            draft=_draft(
                form.get("name", ""), "Europe/Amsterdam", form=form, kind=chosen
            ),
            errors=_errors(extra_error, request),
        )
    try:
        if chosen == "ics":
            result = _service(request).create_ics(
                name=form.get("name", ""),
                timezone_name=None,
                enabled=True,
                ics_url=extra.get("ics_url"),
                ics_allow_http=bool(extra.get("ics_allow_http")),
                poll_seconds=extra.get("poll_seconds"),
                ics_authorization_header=extra.get("ics_authorization_header"),
            )
        else:
            result = _service(request).create_private(
                name=form.get("name", ""),
                timezone_name=None,
                enabled=True,
            )
    except DomainError as exc:
        failure = domain_to_failure(exc)
        return _form_fragment(
            request,
            mode=mode,
            draft=_draft(
                form.get("name", ""), "Europe/Amsterdam", form=form, kind=chosen
            ),
            errors=_errors(failure, request),
        )
    return _redirect(f"/sources/{result.id}")


@router.get("/sources/{source_id}")
def edit_source_page(source_id: str, request: Request) -> HTMLResponse:
    found = _find_source(request, source_id)
    if found is None:
        raise HTTPException(status_code=404)
    return _page(request, "source_page.html", _edit_context(request, found))


@router.post("/sources/{source_id}")
async def update_source_page(source_id: str, request: Request) -> HTMLResponse:
    form = await _form(request)
    found = _find_source(request, source_id)
    if found is None:
        raise HTTPException(status_code=404)
    extra, extra_error = _kind_values(form, found["kind"], create=False)
    if isinstance(extra_error, SourceFailure):
        return _form_fragment(
            request,
            mode="edit",
            draft=_draft(
                form.get("name", ""),
                form.get("timezone", ""),
                source_id,
                form=form,
                source=found,
            ),
            errors=_errors(extra_error, request),
            kind=found["kind"],
        )
    try:
        if found["kind"] == "ics":
            _service(request).update_ics(
                source_id,
                name=form.get("name", ""),
                timezone_name=form.get("timezone", ""),
                ics_url=extra.get("ics_url"),
                ics_allow_http=bool(extra.get("ics_allow_http")),
                poll_seconds=extra.get("poll_seconds"),
                ics_authorization_header=extra.get("ics_authorization_header"),
                clear_ics_authorization=bool(extra.get("clear_ics_authorization")),
            )
        else:
            _service(request).update_private(
                source_id,
                name=form.get("name", ""),
                timezone_name=form.get("timezone", ""),
            )
    except NotFoundError:
        raise HTTPException(status_code=404) from None
    except DomainError as exc:
        failure = domain_to_failure(exc)
        return _form_fragment(
            request,
            mode="edit",
            draft=_draft(
                form.get("name", ""),
                form.get("timezone", ""),
                source_id,
                form=form,
                source=found,
            ),
            errors=_errors(failure, request),
            kind=found["kind"],
        )
    return _saved(request, source_id)


@router.post("/sources/{source_id}/enabled")
async def set_enabled(source_id: str, request: Request) -> HTMLResponse:
    form = await _form(request)
    raw = form.get("enabled", "")
    if raw not in {"0", "1"}:
        return _after_mutation(request, source_id, "sentence.enabled")
    try:
        _service(request).set_enabled(source_id, enabled=raw == "1")
    except NotFoundError:
        raise HTTPException(status_code=404) from None
    except DomainError as exc:
        return _after_mutation(request, source_id, domain_to_failure(exc).detail)
    return _after_mutation(request, source_id, "")


@router.post("/sources/{source_id}/delete")
async def delete_source_page(source_id: str, request: Request) -> HTMLResponse:
    form = await _form(request)
    confirm = form.get("confirm") == "true"
    try:
        _service(request).delete_source(source_id, confirm=confirm)
    except NotFoundError:
        raise HTTPException(status_code=404) from None
    except DomainError as exc:
        return _after_mutation(request, source_id, domain_to_failure(exc).detail)
    if request.query_params.get("view", "") == "source":
        return _redirect("/sources")
    return _sources_panel(request, "")


@router.post("/sources/{source_id}/sync")
def sync_source_page(source_id: str, request: Request) -> HTMLResponse:
    form_error = ""
    try:
        _sync_service(request).start_sync(source_id)
    except NotFoundError:
        raise HTTPException(status_code=404) from None
    except DomainError as exc:
        form_error = domain_to_failure(exc).detail
    view = request.query_params.get("view", "")
    if view == "sync":
        return _render(
            request,
            "sync_panel.html",
            {"sources": _sync_rows(request), "error": _sentence(request, form_error)},
        )
    if view == "source":
        return _source_main(request, source_id, banner=form_error)
    return _sources_panel(request, form_error)


@router.get("/calendars")
def calendars_page(request: Request) -> HTMLResponse:
    return _page(
        request,
        "calendars.html",
        {
            "title": _t(request)("nav.calendars"),
            "calendars": _listed_sources(request),
        },
    )


@router.get("/tokens")
def tokens_page(request: Request) -> HTMLResponse:
    return _page(
        request,
        "tokens.html",
        _tokens_context(
            request,
            error="",
            plaintext="",
            draft_name="",
            draft_scopes=["calendars:read"],
        ),
    )


@router.post("/tokens")
async def tokens_create(request: Request) -> HTMLResponse:
    form = await request.form()
    name = str(form.get("name") or "")
    scopes = [str(value) for value in form.getlist("scope")]
    try:
        created = _token_service(request).create_token(name=name, scopes=scopes)
    except DomainError as exc:
        return _tokens_response(
            request,
            error=_token_error(request, exc),
            plaintext="",
            draft_name=name,
            draft_scopes=scopes or ["calendars:read"],
        )
    response = _tokens_response(
        request,
        error="",
        plaintext=created.plaintext,
        draft_name="",
        draft_scopes=["calendars:read"],
    )
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"
    return response


@router.post("/tokens/{token_id}/revoke")
def tokens_revoke(request: Request, token_id: str) -> HTMLResponse:
    error = ""
    try:
        _token_service(request).revoke_token(token_id)
    except DomainError as exc:
        error = _token_error(request, exc)
    return _tokens_response(
        request,
        error=error,
        plaintext="",
        draft_name="",
        draft_scopes=["calendars:read"],
    )


def _token_error(request: Request, exc: DomainError) -> str:
    if isinstance(exc, ValidationError):
        return _sentence(request, domain_to_failure(exc).detail)
    if isinstance(exc, NotFoundError):
        return _sentence(request, "sentence.not_found")
    return _sentence(request, str(exc))


def _tokens_context(
    request: Request,
    *,
    error: str,
    plaintext: str,
    draft_name: str,
    draft_scopes: list[str],
) -> dict:
    return {
        "title": _t(request)("nav.tokens"),
        "tokens": _token_service(request).list_tokens(),
        "error": error,
        "plaintext": plaintext,
        "draft_name": draft_name,
        "draft_scopes": draft_scopes,
    }


def _tokens_response(
    request: Request,
    *,
    error: str,
    plaintext: str,
    draft_name: str,
    draft_scopes: list[str],
) -> HTMLResponse:
    context = _tokens_context(
        request,
        error=error,
        plaintext=plaintext,
        draft_name=draft_name,
        draft_scopes=draft_scopes,
    )
    if request.headers.get("hx-request", "").strip():
        return _render(request, "tokens_panel.html", context)
    return _page(request, "tokens.html", context)


@router.get("/health")
def health_page(request: Request) -> HTMLResponse:
    return _page(
        request,
        "health.html",
        {"title": _t(request)("nav.health"), "health": _health_view(request)},
    )


@router.get("/health/panel")
def health_panel(request: Request) -> HTMLResponse:
    return _render(request, "health_panel.html", {"health": _health_view(request)})


@router.get("/sync")
def sync_page(request: Request) -> HTMLResponse:
    return _page(
        request,
        "sync.html",
        {
            "title": _t(request)("nav.sync"),
            "sources": _sync_rows(request),
            "error": "",
        },
    )


@router.get("/sync/panel")
def sync_panel(request: Request) -> HTMLResponse:
    return _render(
        request,
        "sync_panel.html",
        {"sources": _sync_rows(request), "error": ""},
    )


@router.get("/app.css")
def stylesheet() -> FileResponse:
    return FileResponse(_ADMIN / "app.css", media_type="text/css")


@router.get("/htmx.min.js")
def htmx_script() -> FileResponse:
    return FileResponse(_ADMIN / "htmx.min.js", media_type="text/javascript")


@router.get("/app.js")
def app_script() -> FileResponse:
    return FileResponse(_ADMIN / "app.js", media_type="text/javascript")
