"""The upload page on a phone: redirect after success, a clear second visit, a big picker. Fictional data only."""

from __future__ import annotations

import re

from test_attachments import PDF, _call, _setup, _upload
from writehelpers import PUBLIC_URL


def _link(tmp_path):
    server, http, *_ = _setup(tmp_path)
    link = _call(server, "create_upload_link", {"domain": "health"})
    return http, link["url"].removeprefix(PUBLIC_URL)


def test_the_form_has_a_big_label_tied_to_the_file_input_and_keeps_the_csp(tmp_path):
    http, path = _link(tmp_path)
    page = http.get(path)
    assert page.status_code == 200
    label = re.search(r'<label class="pick" for="([^"]+)">([^<]+)</label>', page.text)
    assert label and label.group(2).strip()
    assert re.search(rf'<input type="file" id="{label.group(1)}" name="file"', page.text)
    assert 'method="post"' in page.text and 'enctype="multipart/form-data"' in page.text
    csp = page.headers["content-security-policy"]
    assert "form-action 'self'" in csp and "default-src 'none'" in csp and "frame-ancestors 'none'" in csp
    assert page.headers["cache-control"] == "no-store"


def test_a_successful_post_answers_303_to_a_success_page(tmp_path):
    http, path = _link(tmp_path)
    posted = http.post(path, files={"file": ("a.pdf", PDF, "application/pdf")}, follow_redirects=False)
    assert posted.status_code == 303
    assert posted.headers["location"] == "/upload/done"  # relative: same origin, so form-action 'self' holds
    assert posted.headers["cache-control"] == "no-store"
    assert "form-action 'self'" in posted.headers["content-security-policy"]
    done = http.get(posted.headers["location"])
    assert done.status_code == 200
    assert "Arquivo recebido. Volte para o chat e diga 'enviei.'" in done.text
    assert http.get("/upload/done").text == done.text  # a reload shows the same page, no new upload
    assert path.rsplit("/", 1)[1] not in done.text  # the page never repeats the token


def test_a_second_visit_to_a_link_that_received_a_file_says_so(tmp_path):
    http, path = _link(tmp_path)
    assert _upload(http, PUBLIC_URL + path, PDF).status_code == 200  # follows the 303
    again = http.get(path)
    assert again.status_code == 410
    assert "Este link já recebeu um arquivo." in again.text
    assert "expirou" not in again.text
    assert "form-action 'self'" in again.headers["content-security-policy"]


def test_a_failed_attempt_frees_the_link_and_the_page_still_opens(tmp_path):
    http, path = _link(tmp_path)
    assert http.post(path, content=b"", headers={"content-type": "text/plain"}).status_code == 400
    again = http.get(path)
    assert again.status_code == 200 and 'type="file"' in again.text
    assert http.get("/upload/not-a-real-token").status_code == 410


def test_the_page_tells_the_user_to_tap_once_and_wait(tmp_path):
    http, path = _link(tmp_path)
    text = http.get(path).text
    button = text.index('<button type="submit">Enviar</button>')
    note = "Fotos grandes podem levar alguns segundos. Toque em Enviar só uma vez e espere."
    assert text.index(note) > button  # below the button
    assert "<script" not in text
