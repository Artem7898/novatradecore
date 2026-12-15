from secrets import token_urlsafe


def test_metrics_disabled_or_requires_its_own_credential(client, settings):
    settings.NOVA_METRICS_TOKEN = ""
    assert client.get("/metrics/").status_code == 404
    settings.NOVA_METRICS_TOKEN = token_urlsafe(48)
    assert client.get("/metrics/").status_code == 401
    r = client.get("/metrics/", HTTP_AUTHORIZATION="Bearer " + settings.NOVA_METRICS_TOKEN)
    assert r.status_code == 200
    assert b"novatrade_http_requests_total" in r.content
    assert settings.NOVA_METRICS_TOKEN.encode() not in r.content
