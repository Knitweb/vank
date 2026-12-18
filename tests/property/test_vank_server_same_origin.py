"""The local mint API accepts only same-origin JSON on state-changing requests."""
import http.client
import json
import threading
import urllib.error
import urllib.request
from http.server import HTTPServer

import pytest

import vank.server as srv
from vank.trust import ENV_VAR, did_key_from_public_key

REGISTER = {
    "kvk_number": "12345678",
    "xrf_lab_accreditation": "RvA L000",
    "sample_custody_ref": "custody-1",
    "materials": "vanadium",
    "ug_per_token": 1_000_000,
}
MEASURE = {
    "material": "vanadium",
    "batch_id": "batch-1",
    "mass_kg": "10",
    "grade_ppm": 5000,
    "assay_id": "assay-1",
}


@pytest.fixture
def api(tmp_path, monkeypatch):
    app = srv._MintApp(str(tmp_path / "state.json"), demo_authority=True)
    monkeypatch.setattr(srv, "_app", app)
    # the mint only accepts grants from trusted authorities; trust this test's demo authority
    monkeypatch.setenv(ENV_VAR, did_key_from_public_key(app.state.authority.keypair.public_key))
    httpd = HTTPServer(("127.0.0.1", 0), srv._Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield httpd.server_address[1]
    finally:
        httpd.shutdown()
        httpd.server_close()


def _post(port, path, body, headers):
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}", data=json.dumps(body).encode(), method="POST",
        headers=headers,
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read())


def _untouched():
    node = srv._app.state.node
    return node.grant is None and node.balance() == 0 and not node.events


@pytest.mark.parametrize(
    "headers, status",
    [
        ({"Content-Type": "text/plain", "Origin": "https://example.org"}, 415),
        ({"Content-Type": "text/plain"}, 415),
        ({"Content-Type": "application/x-www-form-urlencoded"}, 415),
        ({}, 415),
        ({"Content-Type": "application/json", "Origin": "https://example.org"}, 403),
        ({"Content-Type": "application/json", "Origin": "null"}, 403),
        ({"Content-Type": "application/json", "Origin": "http://127.0.0.1:1"}, 403),
    ],
)
def test_post_refused_without_same_origin_json(api, headers, status):
    for path, body in (("/api/register", REGISTER), ("/api/measure", MEASURE)):
        code, payload = _post(api, path, body, headers)
        assert code == status
        assert payload["ok"] is False
    assert _untouched()


@pytest.mark.parametrize("origin", [None, "127.0.0.1", "localhost"])
def test_json_post_from_own_origin_or_without_origin_is_served(api, origin):
    headers = {"Content-Type": "application/json; charset=utf-8"}
    if origin is not None:
        headers["Origin"] = f"http://{origin}:{api}"
    code, reg = _post(api, "/api/register", REGISTER, headers)
    assert code == 200 and reg["ok"] is True
    code, meas = _post(api, "/api/measure", MEASURE, headers)
    assert code == 200 and meas["ok"] is True
    assert meas["state"]["balance"] > 0


def test_refused_post_closes_keep_alive_connection(api):
    conn = http.client.HTTPConnection("127.0.0.1", api, timeout=5)
    try:
        conn.request("POST", "/api/register", body=json.dumps(REGISTER),
                     headers={"Content-Type": "text/plain"})
        resp = conn.getresponse()
        assert resp.status == 415
        assert resp.getheader("Connection") == "close"
        resp.read()
    finally:
        conn.close()
    assert _untouched()


def test_get_endpoints_unchanged(api):
    with urllib.request.urlopen(f"http://127.0.0.1:{api}/api/state", timeout=5) as resp:
        assert resp.status == 200
        assert json.loads(resp.read())["ok"] is True
