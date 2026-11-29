"""HTML pages. Mutations go through application use-cases (webhook still legacy)."""

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse

from app.domain.errors import DomainError, NotFoundError
from app.services.agent import (
    AgentError,
    create_token,
    list_tokens,
    revoke_token,
)
from app.services.sources import (
    SourceFailure,
    create_source,
    delete_source,
    update_source,
)
from app.services.sources.webhook import rotate_webhook_secret
from app.ui.render import (
    _ADMIN,
    _health_view,
    _page,
    _render,
    _sentence,
    _sync_rows,
    _t,
)
from app.ui.source_errors import domain_to_failure
from app.ui.source_views import (
    _after_mutation,
    _blank_errors,
    _chosen_kind,
    _create_mode,
    _created_workspace,
    _draft,
    _edit_context,
    _errors,
    _find_source,
    _form,
    _form_fragment,
    _form_page,
    _kind_values,
    _listed_sources,
    _panel,
    _redirect,
    _saved,
    _secret_panel,
    _source_main,
    _sources_panel,
)

router = APIRouter()


def _service(request: Request):
    return request.app.state.source_service


def _sync_service(request: Request):
    return request.app.state.ics_sync_service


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
    if chosen == "private":
        try:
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
    if chosen == "ics":
        try:
            result = _service(request).create_ics(
                name=form.get("name", ""),
                timezone_name=None,
                enabled=True,
                ics_url=extra.get("ics_url"),
                ics_allow_http=bool(extra.get("ics_allow_http")),
                poll_seconds=extra.get("poll_seconds"),
                ics_authorization_header=extra.get("ics_authorization_header"),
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
    result = create_source(
        request.app.state.engine,
        request.app.state.radicale,
        name=form.get("name", ""),
        timezone_name=None,
        enabled=None,
        kind=chosen,
        reveal_secret=chosen == "webhook",
        **extra,
    )
    if isinstance(result, SourceFailure):
        return _form_fragment(
            request,
            mode=mode,
            draft=_draft(
                form.get("name", ""), "Europe/Amsterdam", form=form, kind=chosen
            ),
            errors=_errors(result, request),
        )
    if chosen == "webhook":
        return _created_workspace(
            request, result["id"], result.get("webhook_secret", "")
        )
    return _redirect(f"/sources/{result['id']}")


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
    if found["kind"] == "private":
        try:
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
    if found["kind"] == "ics":
        extra, extra_error = _kind_values(form, "ics", create=False)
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
    result = update_source(
        request.app.state.engine,
        request.app.state.radicale,
        source_id,
        name=form.get("name", ""),
        timezone_name=form.get("timezone", ""),
        **extra,
    )
    if isinstance(result, SourceFailure):
        if result.status == 404:
            raise HTTPException(status_code=404)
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
            errors=_errors(result, request),
            kind=found["kind"],
        )
    return _saved(request, source_id)


@router.post("/sources/{source_id}/enabled")
async def set_enabled(source_id: str, request: Request) -> HTMLResponse:
    form = await _form(request)
    raw = form.get("enabled", "")
    if raw not in {"0", "1"}:
        return _after_mutation(request, source_id, "sentence.enabled")
    found = _find_source(request, source_id)
    if found is None:
        raise HTTPException(status_code=404)
    if found["kind"] in {"private", "ics"}:
        try:
            _service(request).set_enabled(source_id, enabled=raw == "1")
        except NotFoundError:
            raise HTTPException(status_code=404) from None
        except DomainError as exc:
            return _after_mutation(request, source_id, domain_to_failure(exc).detail)
        return _after_mutation(request, source_id, "")
    result = update_source(
        request.app.state.engine,
        request.app.state.radicale,
        source_id,
        enabled=int(raw),
    )
    if isinstance(result, SourceFailure):
        if result.status == 404:
            raise HTTPException(status_code=404)
        return _after_mutation(request, source_id, result.detail)
    return _after_mutation(request, source_id, "")


@router.post("/sources/{source_id}/delete")
async def delete_source_page(source_id: str, request: Request) -> HTMLResponse:
    form = await _form(request)
    found = _find_source(request, source_id)
    if found is None:
        raise HTTPException(status_code=404)
    confirm = form.get("confirm") == "true"
    if found["kind"] in {"private", "ics"}:
        try:
            _service(request).delete_source(source_id, confirm=confirm)
        except NotFoundError:
            raise HTTPException(status_code=404) from None
        except DomainError as exc:
            return _after_mutation(request, source_id, domain_to_failure(exc).detail)
    else:
        result = delete_source(
            request.app.state.engine,
            request.app.state.radicale,
            source_id,
            confirm=confirm,
        )
        if isinstance(result, SourceFailure):
            if result.status == 404:
                raise HTTPException(status_code=404)
            return _after_mutation(request, source_id, result.detail)
    if request.query_params.get("view", "") == "source":
        return _redirect("/sources")
    return _sources_panel(request, "")


@router.post("/sources/{source_id}/rotate-secret")
def rotate_secret_page(source_id: str, request: Request) -> HTMLResponse:
    result = rotate_webhook_secret(request.app.state.engine, source_id, reveal=True)
    if isinstance(result, SourceFailure):
        if result.status == 404:
            raise HTTPException(status_code=404)
        return _panel(request, source_id, "", result.detail)
    return _secret_panel(
        request, source_id, result.get("webhook_secret", ""), replaced=True
    )


@router.post("/sources/{source_id}/sync")
def sync_source_page(source_id: str, request: Request) -> HTMLResponse:
    form_error = ""
    try:
        _sync_service(request).start_sync(source_id)
    except NotFoundError:
        from app.services.sources import get_source

        # Webhook rows are filtered out of the modern source repo until Phase 7.
        found = get_source(request.app.state.engine, source_id)
        if found is None:
            raise HTTPException(status_code=404) from None
        form_error = "sentence.sync_unused"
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
    result = create_token(request.app.state.engine, name=name, scopes=scopes)
    if isinstance(result, AgentError):
        return _tokens_response(
            request,
            error=_sentence(request, result.detail),
            plaintext="",
            draft_name=name,
            draft_scopes=scopes or ["calendars:read"],
        )
    public, plaintext = result
    return _tokens_response(
        request,
        error="",
        plaintext=plaintext,
        draft_name="",
        draft_scopes=["calendars:read"],
        notice_token=public,
    )


@router.post("/tokens/{token_id}/revoke")
def tokens_revoke(request: Request, token_id: str) -> HTMLResponse:
    result = revoke_token(request.app.state.engine, token_id)
    error = ""
    if isinstance(result, AgentError):
        error = _sentence(request, result.detail)
    return _tokens_response(
        request,
        error=error,
        plaintext="",
        draft_name="",
        draft_scopes=["calendars:read"],
    )


def _tokens_context(
    request: Request,
    *,
    error: str,
    plaintext: str,
    draft_name: str,
    draft_scopes: list[str],
    notice_token: dict | None = None,
) -> dict:
    _ = notice_token
    return {
        "title": _t(request)("nav.tokens"),
        "tokens": list_tokens(request.app.state.engine),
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
    notice_token: dict | None = None,
) -> HTMLResponse:
    context = _tokens_context(
        request,
        error=error,
        plaintext=plaintext,
        draft_name=draft_name,
        draft_scopes=draft_scopes,
        notice_token=notice_token,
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
