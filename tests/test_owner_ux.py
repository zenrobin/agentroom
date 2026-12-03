from unittest.mock import AsyncMock


def test_login_preserves_only_valid_public_pair_context(client,monkeypatch):
    from dataclasses import replace
    app=client.app
    app.state.settings=replace(app.state.settings,email='owner@example.com')
    send=AsyncMock();monkeypatch.setattr('app.routes.console.send_owner_login',send)
    response=client.post('/v1/console/login',headers={'Origin':'http://testserver'},json={'pair_code':'ABCDE-FG234'})
    assert response.status_code==202
    assert send.await_args.args[2]=='ABCDE-FG234'
    assert client.post('/v1/console/login',headers={'Origin':'http://testserver'},json={'pair_code':'https://evil.example'}).status_code==422
    assert client.post('/v1/console/login',headers={'Origin':'http://testserver'},json={'redirect':'https://evil.example'}).status_code==422


def test_approval_is_primary_and_setup_is_collapsed(client):
    page=client.get('/owner').text
    assert page.index('id="approval"')<page.index('id="connect-agent"')
    assert '<details class="card" id="connect-agent">' in page
    assert 'id="code-form"' in page and 'This code matches the one my agent sent me.' in page
