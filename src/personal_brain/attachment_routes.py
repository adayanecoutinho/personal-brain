"""Upload page and download route for originals (docs/adr/018-attachments.md).

Both routes live outside bearer auth: the short-lived token in the URL is the
credential. They are rate-limited by prefix (auth/middleware.py). The upload page
uses the headers and CSP of the consent page. The request size limit applies to
the upload route only, while reading. The multipart body is parsed as it streams
and the file goes straight to the uploads volume, never to /tmp. Database and disk
work runs outside the event loop.
"""

from __future__ import annotations

import asyncio
import html
from pathlib import Path

import anyio
from python_multipart.multipart import MultipartParser, parse_options_header
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, RedirectResponse, Response

from . import events
from .auth.pages import apply_auth_headers, html_auth_response
from .filetypes import (
    EXTENSIONS,
    HEAD_BYTES,
    UNKNOWN_TYPE,
    detect_file_type,
    detect_type,
)
from .records import attachment_path
from .uploads import (
    LINK_EXPIRED,
    MAX_FILE_BYTES,
    MAX_STAGING_BYTES,
    STAGING_FULL,
    TOO_LARGE,
    UNSUPPORTED_TYPE,
    UPLOAD_EXPIRED,
    UPLOAD_IN_PROGRESS,
    UPLOAD_NOT_RECEIVED,
    UPLOAD_USED,
    Attempt,
    UploadStore,
)

# Room for the multipart boundaries and part headers around the file.
MULTIPART_OVERHEAD_BYTES = 64 * 1024
MAX_REQUEST_BYTES = MAX_FILE_BYTES + MULTIPART_OVERHEAD_BYTES

_STATUS = {
    UPLOAD_IN_PROGRESS: 409,
    UPLOAD_USED: 410,
    UPLOAD_EXPIRED: 410,
    UPLOAD_NOT_RECEIVED: 400,
    UNSUPPORTED_TYPE: 415,
    TOO_LARGE: 413,
    STAGING_FULL: 507,
}

# Where a successful upload lands (303 after the POST), so a reload never sends the file again.
DONE_PATH = "/upload/done"
DONE_MESSAGE = "Arquivo recebido. Volte para o chat e diga 'enviei.'"

_MESSAGES = {
    UPLOAD_IN_PROGRESS: "Um envio já está em andamento. Espere alguns segundos e tente de novo.",
    UPLOAD_USED: "Este link já recebeu um arquivo. Volte para o chat e diga 'enviei.'",
    UPLOAD_EXPIRED: "Este link expirou ou já foi usado. Peça um novo link no chat.",
    UPLOAD_NOT_RECEIVED: "Nenhum arquivo foi recebido. Tente enviar de novo.",
    UNSUPPORTED_TYPE: "Tipo de arquivo não aceito. Envie PDF, JPEG, PNG ou HEIC.",
    TOO_LARGE: "Arquivo grande demais. O limite é 15 MB.",
    STAGING_FULL: "O servidor está sem espaço para novos envios agora. Tente mais tarde.",
}

DOWNLOAD_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "sandbox; frame-ancestors 'none'",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
}

_PAGE = """<!DOCTYPE html>
<html lang="pt-BR">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{title}</title>
  <style>
    body {{ font-family: system-ui, sans-serif; margin: 2rem; color: #1a1a1a; max-width: 32rem; }}
    label.pick {{ display: block; margin-top: 1.5rem; padding: 1.25rem 1rem; font-size: 1.25rem; font-weight: 600;
      text-align: center; border: 2px solid #1a1a1a; border-radius: 0.75rem; }}
    input[type=file] {{ display: block; width: 100%; margin-top: 1rem; font-size: 1rem; }}
    button {{ display: block; width: 100%; margin-top: 1.5rem; padding: 1rem; font-size: 1.25rem; }}
  </style>
</head>
<body>
  <h1>{title}</h1>
  {content}
</body>
</html>
"""


def _page(title: str, content: str, status_code: int = 200) -> HTMLResponse:
    return html_auth_response(_PAGE.format(title=html.escape(title), content=content), status_code)


def _rejected(code: str, reason: str | None = None) -> HTMLResponse:
    events.event(events.ATTACHMENT_REJECTED, code, reason=reason)
    title = "Link já usado" if code == UPLOAD_USED else "Envio recusado"
    return _page(title, f"<p>{html.escape(_MESSAGES[code], quote=False)}</p>", _STATUS[code])


def upload_form(action: str) -> str:
    accept = ",".join(EXTENSIONS)
    return (
        "<p>Escolha a foto ou o PDF original. O arquivo fica guardado no servidor "
        "e só entra no registro quando o assistente gravar a anotação.</p>\n"
        f'  <form method="post" enctype="multipart/form-data" action="{html.escape(action, quote=True)}">\n'
        '    <label class="pick" for="file">Escolher foto ou PDF</label>\n'
        f'    <input type="file" id="file" name="file" accept="{accept}" required>\n'
        '    <button type="submit">Enviar</button>\n'
        "    <p>Fotos grandes podem levar alguns segundos. Toque em Enviar só uma vez e espere.</p>\n"
        "  </form>"
    )


class StreamingUpload:
    """Writes the single `file` part of a multipart body into `incoming`, as it arrives.

    Only one file part is accepted. Errors are kept as codes; `feed` never raises
    for bad input, and the caller decides what to answer.
    """

    def __init__(self, boundary: bytes, incoming: Path, budget: int) -> None:
        self.incoming = incoming
        self.budget = budget  # bytes the staging folder can still take
        self.size = 0
        self.head = b""
        self.error: str | None = None
        self.reason: str | None = None  # why `upload_not_received`, from events.REJECT_REASONS
        self.files = 0
        self.part_ended = False  # the file part was closed by its boundary
        self.ended = False  # the closing boundary of the message arrived
        self.aborted = False
        self._out = None
        self._is_file = False
        self._header_field = b""
        self._header_value = b""
        self._disposition = b""
        self.parser = MultipartParser(
            boundary,
            {
                "on_part_begin": self._part_begin,
                "on_header_field": self._header_field_cb,
                "on_header_value": self._header_value_cb,
                "on_header_end": self._header_end,
                "on_headers_finished": self._headers_finished,
                "on_part_data": self._part_data,
                "on_part_end": self._part_end,
                "on_end": self._end,
            },
        )

    def fail(self, code: str, reason: str | None = None) -> None:
        """Keep the first error only."""
        if self.error is None:
            self.error = code
            self.reason = reason

    def _part_begin(self) -> None:
        self._disposition = b""
        self._is_file = False

    def _header_field_cb(self, data: bytes, start: int, end: int) -> None:
        self._header_field += data[start:end]

    def _header_value_cb(self, data: bytes, start: int, end: int) -> None:
        self._header_value += data[start:end]

    def _header_end(self) -> None:
        if self._header_field.lower() == b"content-disposition":
            self._disposition = self._header_value
        self._header_field = b""
        self._header_value = b""

    def _headers_finished(self) -> None:
        _, options = parse_options_header(self._disposition)
        if options.get(b"name") == b"file" and b"filename" in options:
            self.files += 1
            if self.files > 1:
                self.fail(UPLOAD_NOT_RECEIVED, "no_file_part")  # not exactly one file part
                return
            if self.aborted:
                return
            self._is_file = True
            self._out = open(self.incoming, "xb")  # noqa: SIM115 - closed in _part_end/close

    def _part_data(self, data: bytes, start: int, end: int) -> None:
        if not self._is_file or self.error or self._out is None:
            return
        chunk = data[start:end]
        if len(self.head) < HEAD_BYTES:
            self.head += chunk[: HEAD_BYTES - len(self.head)]
        self.size += len(chunk)
        if self.size > MAX_FILE_BYTES:
            self.fail(TOO_LARGE)
            return
        if self.size > self.budget:
            self.fail(STAGING_FULL)
            return
        self._out.write(chunk)

    def _part_end(self) -> None:
        if self._is_file:
            self.part_ended = True
        self._is_file = False
        if self._out is not None:
            self._out.close()
            self._out = None

    def _end(self) -> None:
        self.ended = True

    @property
    def complete(self) -> bool:
        """One file part, closed by its boundary, inside a message that was closed too."""
        return self.error is None and self.files == 1 and self.part_ended and self.ended

    def feed(self, chunk: bytes) -> None:
        if self.error or self.aborted:
            return
        try:
            self.parser.write(chunk)
        except Exception:  # noqa: BLE001 - malformed multipart from the network
            self.fail(UPLOAD_NOT_RECEIVED, "no_file_part")  # no usable file part

    def close(self) -> None:
        if self._out is not None:
            self._out.close()
            self._out = None

    def discard(self) -> None:
        self.close()
        self.incoming.unlink(missing_ok=True)


def _boundary(request: Request) -> bytes | None:
    content_type, options = parse_options_header(request.headers.get("content-type", ""))
    if content_type != b"multipart/form-data":
        return None
    return options.get(b"boundary") or None


async def _receive_upload(
    request: Request, store: UploadStore, attempt: Attempt
) -> tuple[str | None, str | None]:
    """Stream the body into staging. Returns (error code, reason), or (None, None) when staged.

    The reason is only set for `upload_not_received` and comes from a closed list.
    """
    boundary = _boundary(request)
    if boundary is None:
        return UPLOAD_NOT_RECEIVED, "no_boundary"
    used = await run_in_threadpool(store.staging_bytes)
    budget = MAX_STAGING_BYTES - used
    if budget <= 0:
        return STAGING_FULL, None
    upload = StreamingUpload(boundary, store.incoming_path(attempt), budget)
    read = 0
    staged = False
    try:
        try:
            async for chunk in request.stream():
                read += len(chunk)
                if read > MAX_REQUEST_BYTES:
                    upload.fail(TOO_LARGE)
                if upload.error:
                    break  # stop reading at once; nothing more is accepted
                await run_in_threadpool(upload.feed, chunk)
        except asyncio.CancelledError:
            events.event(events.ATTACHMENT_REJECTED, UPLOAD_NOT_RECEIVED, reason="client_disconnected")
            raise
        except Exception:  # noqa: BLE001 - client went away mid-upload
            upload.fail(UPLOAD_NOT_RECEIVED, "client_disconnected")
        await run_in_threadpool(upload.close)
        if upload.error is None and not upload.complete:
            # The body ended without a whole file: nothing, a second file, or cut short.
            upload.fail(UPLOAD_NOT_RECEIVED, "no_file_part" if upload.ended and upload.files == 0 else "truncated_body")
        if upload.error is None and upload.size == 0:
            upload.fail(UPLOAD_NOT_RECEIVED, "empty_file")
        if upload.error is None:
            media_type = detect_type(upload.head)
            if media_type is None:
                upload.fail(UNSUPPORTED_TYPE)
            elif await run_in_threadpool(store.stage, attempt, media_type):
                staged = True
            else:
                # Another attempt took the link while this one was slow. Its file is not
                # promoted, and `finally` deletes only this attempt's own partial file.
                upload.fail(UPLOAD_IN_PROGRESS)
        return upload.error, upload.reason
    finally:
        if not staged:
            # Any exit without a staged file, including CancelledError: no await here, so
            # a cancellation cannot interrupt the clean-up.
            upload.aborted = True
            upload.discard()


def _download_target(store: UploadStore, records_dir: Path, token: str) -> Path | None:
    found = store.download(token)
    if found is None:
        return None
    domain, name = found
    path = attachment_path(records_dir, domain, name)  # refuses symlinks and escapes
    if path is None or not path.is_file():
        return None
    return path


def register_attachment_routes(server, store: UploadStore, records_dir: Path) -> None:
    @server.custom_route(DONE_PATH, methods=["GET"], include_in_schema=False)
    async def upload_done(request: Request) -> Response:  # registered before /upload/{token}
        return _page("Arquivo recebido", f"<p>{DONE_MESSAGE}</p>")

    @server.custom_route("/upload/{token}", methods=["GET"], include_in_schema=False)
    async def upload_page(request: Request) -> Response:
        token = request.path_params["token"]
        code = await run_in_threadpool(store.upload_link_error, token)
        if code:
            return _rejected(code)
        return _page("Enviar original", upload_form(f"/upload/{token}"))

    @server.custom_route("/upload/{token}", methods=["POST"], include_in_schema=False)
    async def upload_post(request: Request) -> Response:
        attempt = await run_in_threadpool(store.begin_upload, request.path_params["token"])
        if isinstance(attempt, str):
            return _rejected(attempt)
        try:
            declared = request.headers.get("content-length")
            if declared and declared.isdigit() and int(declared) > MAX_REQUEST_BYTES:
                return _rejected(TOO_LARGE)
            code, reason = await _receive_upload(request, store, attempt)
        finally:
            # Any failure, cancellation included, frees the link for another try, but only
            # if this attempt still holds it. After a staged file it does nothing: the link
            # is used. Shielded, so a cancelled request still gets to run it.
            with anyio.CancelScope(shield=True):
                await run_in_threadpool(store.release_link, attempt)
        if code:
            return _rejected(code, reason)
        events.event(events.ATTACHMENT_UPLOADED, "ok")
        # 303: the browser follows with a GET, so the success page survives a reload or a back
        # button without posting the file again. The target is relative, so same-origin.
        return apply_auth_headers(RedirectResponse(DONE_PATH, status_code=303))

    @server.custom_route("/download/{token}", methods=["GET"], include_in_schema=False)
    async def download(request: Request) -> Response:
        path = await run_in_threadpool(_download_target, store, records_dir, request.path_params["token"])
        if path is None:
            events.event(events.ATTACHMENT_REJECTED, LINK_EXPIRED)
            return Response(
                "not found",
                status_code=404,
                media_type="text/plain",
                headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
            )
        media_type = await run_in_threadpool(detect_file_type, path) or UNKNOWN_TYPE
        extension = EXTENSIONS.get(media_type, "bin")
        events.event(events.ATTACHMENT_DOWNLOADED, "ok")
        return FileResponse(
            path,
            media_type=media_type,
            headers={
                "Content-Disposition": f'inline; filename="original.{extension}"',
                **DOWNLOAD_HEADERS,
            },
        )
