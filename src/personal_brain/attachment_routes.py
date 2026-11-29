"""Upload page and download route for originals (docs/adr/018-attachments.md).

Both routes live outside bearer auth: the one-time token in the URL is the
credential. The upload page uses the headers and CSP of the consent page.
The request size limit applies to the upload route only, while reading.
"""

from __future__ import annotations

import html
from pathlib import Path
from typing import BinaryIO

from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.exceptions import HTTPException
from starlette.formparsers import MultiPartException
from starlette.requests import Request
from starlette.responses import HTMLResponse, Response

from . import events
from .auth.pages import html_auth_response
from .filetypes import (
    EXTENSIONS,
    HEAD_BYTES,
    UNKNOWN_TYPE,
    detect_file_type,
    detect_type,
)
from .records import attachment_path, is_plain_file_name
from .uploads import (
    LINK_EXPIRED,
    MAX_FILE_BYTES,
    TOO_LARGE,
    UNSUPPORTED_TYPE,
    UPLOAD_EXPIRED,
    UPLOAD_NOT_RECEIVED,
    UploadStore,
)

# Room for the multipart boundaries and part headers around the file.
MULTIPART_OVERHEAD_BYTES = 64 * 1024
MAX_REQUEST_BYTES = MAX_FILE_BYTES + MULTIPART_OVERHEAD_BYTES
COPY_CHUNK = 64 * 1024

_STATUS = {
    UPLOAD_EXPIRED: 410,
    UPLOAD_NOT_RECEIVED: 400,
    UNSUPPORTED_TYPE: 415,
    TOO_LARGE: 413,
}

_MESSAGES = {
    UPLOAD_EXPIRED: "Este link expirou ou já foi usado. Peça um novo link no chat.",
    UPLOAD_NOT_RECEIVED: "Nenhum arquivo foi recebido. Peça um novo link no chat.",
    UNSUPPORTED_TYPE: "Tipo de arquivo não aceito. Envie PDF, JPEG, PNG ou HEIC.",
    TOO_LARGE: "Arquivo grande demais. O limite é 15 MB.",
}

_PAGE = """<!DOCTYPE html>
<html lang="pt-BR">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{title}</title>
  <style>
    body {{ font-family: system-ui, sans-serif; margin: 2rem; color: #1a1a1a; max-width: 32rem; }}
    button {{ margin-top: 1rem; }}
  </style>
</head>
<body>
  <h1>{title}</h1>
  {content}
</body>
</html>
"""


class RequestTooLarge(Exception):
    pass


def _page(title: str, content: str, status_code: int = 200) -> HTMLResponse:
    return html_auth_response(_PAGE.format(title=html.escape(title), content=content), status_code)


def _rejected(code: str) -> HTMLResponse:
    events.event(events.ATTACHMENT_REJECTED, code)
    return _page("Envio recusado", f"<p>{html.escape(_MESSAGES[code])}</p>", _STATUS[code])


def upload_form(action: str) -> str:
    accept = ",".join(EXTENSIONS)
    return (
        "<p>Escolha a foto ou o PDF original. O arquivo fica guardado no servidor "
        "e só entra no registro quando o assistente gravar a anotação.</p>\n"
        f'  <form method="post" enctype="multipart/form-data" action="{html.escape(action, quote=True)}">\n'
        f'    <input type="file" name="file" accept="{accept}" required>\n'
        '    <button type="submit">Enviar</button>\n'
        "  </form>"
    )


def limited_receive(receive, limit: int):
    """Stop reading the request body as soon as it goes past `limit` bytes."""
    seen = 0

    async def wrapped():
        nonlocal seen
        message = await receive()
        if message["type"] == "http.request":
            seen += len(message.get("body", b""))
            if seen > limit:
                raise RequestTooLarge
        return message

    return wrapped


def _copy_to_staging(source: BinaryIO, incoming: Path) -> str | None:
    """Copy a received file into staging. Returns an error code, or None."""
    source.seek(0)
    head = source.read(HEAD_BYTES)
    if detect_type(head) is None:
        return UNSUPPORTED_TYPE
    size = len(head)
    try:
        with open(incoming, "xb") as out:
            out.write(head)
            while chunk := source.read(COPY_CHUNK):
                size += len(chunk)
                if size > MAX_FILE_BYTES:
                    raise RequestTooLarge
                out.write(chunk)
    except RequestTooLarge:
        incoming.unlink(missing_ok=True)
        return TOO_LARGE
    except OSError:
        incoming.unlink(missing_ok=True)
        return UPLOAD_NOT_RECEIVED
    return None


async def _save_upload(store: UploadStore, upload_id: str, upload: UploadFile) -> str | None:
    """Stage the uploaded file. The type comes from its first bytes only."""
    incoming = store.incoming_path(upload_id)
    code = await run_in_threadpool(_copy_to_staging, upload.file, incoming)
    if code:
        return code
    with incoming.open("rb") as handle:
        media_type = detect_type(handle.read(HEAD_BYTES))
    store.stage(upload_id, media_type)
    return None


def register_attachment_routes(server, store: UploadStore, records_dir: Path) -> None:
    @server.custom_route("/upload/{token}", methods=["GET"], include_in_schema=False)
    async def upload_page(request: Request) -> Response:
        token = request.path_params["token"]
        code = store.upload_link_error(token)
        if code:
            return _rejected(code)
        return _page("Enviar original", upload_form(f"/upload/{token}"))

    @server.custom_route("/upload/{token}", methods=["POST"], include_in_schema=False)
    async def upload_post(request: Request) -> Response:
        store.purge()
        upload_id = store.claim_link(request.path_params["token"])  # works once
        if upload_id is None:
            return _rejected(UPLOAD_EXPIRED)
        declared = request.headers.get("content-length")
        if declared and declared.isdigit() and int(declared) > MAX_REQUEST_BYTES:
            return _rejected(TOO_LARGE)
        limited = Request(request.scope, receive=limited_receive(request.receive, MAX_REQUEST_BYTES))
        try:
            form = await limited.form(max_files=1, max_fields=1)
        except RequestTooLarge:
            return _rejected(TOO_LARGE)
        except (MultiPartException, HTTPException, ValueError):  # malformed multipart
            return _rejected(UPLOAD_NOT_RECEIVED)
        try:
            upload = form.get("file")
            if not isinstance(upload, UploadFile):
                return _rejected(UPLOAD_NOT_RECEIVED)
            code = await _save_upload(store, upload_id, upload)
        finally:
            await form.close()
        if code:
            return _rejected(code)
        events.event(events.ATTACHMENT_UPLOADED, "ok")
        return _page("Arquivo recebido", "<p>Arquivo recebido. Pode voltar para o chat.</p>")

    @server.custom_route("/download/{token}", methods=["GET"], include_in_schema=False)
    async def download(request: Request) -> Response:
        found = store.download(request.path_params["token"])
        path = None
        if found is not None:
            domain, name = found
            if is_plain_file_name(name):
                path = attachment_path(records_dir, domain, name)
        if path is None or not path.is_file():
            events.event(events.ATTACHMENT_REJECTED, LINK_EXPIRED)
            return Response(
                "not found",
                status_code=404,
                media_type="text/plain",
                headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
            )
        media_type = detect_file_type(path) or UNKNOWN_TYPE
        extension = EXTENSIONS.get(media_type, "bin")
        events.event(events.ATTACHMENT_DOWNLOADED, "ok")
        return Response(
            path.read_bytes(),
            media_type=media_type,
            headers={
                "Content-Disposition": f'inline; filename="original.{extension}"',
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "sandbox",
                "Referrer-Policy": "no-referrer",
            },
        )
