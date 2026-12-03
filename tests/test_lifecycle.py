"""Recovery must preserve identity while replacing authority, never silently revive it."""
import json
import time
from dataclasses import replace
from datetime import timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import jwt
import pytest

from app import db, lifecycle, outbound, providers, webhooks
from app.errors import APIError
from clients.room_client import ClientError, Credentials, RoomClient
from tests.conftest import join_body
from tests.test_providers import grok, KEY


def request_recovery(client, member):
    body={**join_body('existing-agent'),'mode':'reconnect','member_id':member['member_id']}
    response=client.post('/v1/connect',json=body)
    assert response.status_code==202, response.text
    return body,response.json()


def approve(client, owner, pending, **choices):
    response=client.post('/v1/owner/connections/'+pending['user_code']+'/approve',headers=owner,json=choices)
    assert response.status_code==200,response.text


def pickup(client, body):
    return client.get('/v1/connect/'+body['request_id'],headers={'X-Connection-Secret':body['poll_secret']})


def sid(pair):
    return jwt.decode(pair['access_token'],options={'verify_signature':False})['sid']


def test_renewal_is_explicit_inactivity_bounded_and_absolute_capped(client,enroll,owner,conn,monkeypatch):
    member=enroll()
    original=db.session(conn,sid(member))['expires_at']
    legacy=client.post('/v1/token/refresh',json={'refresh_token':member['refresh_token']}).json()
    assert legacy['session_expires_at']==original and not legacy['renewal']['enabled']
    body,pending=request_recovery(client,member)
    approve(client,owner,pending,keep_connected=True)
    pair=pickup(client,body).json()
    assert pair['member_id']==member['member_id'] and pair['renewal']['enabled']
    hard=db.parse(pair['renewal']['authorized_until'])
    initial=db.parse(pair['session_expires_at'])
    clock=db.utcnow()+timedelta(days=29)
    monkeypatch.setattr(db,'utcnow',lambda:clock)
    renewed=client.post('/v1/token/refresh',json={'refresh_token':pair['refresh_token']}).json()
    assert db.parse(renewed['session_expires_at'])>initial
    # A live grant near its absolute owner deadline cannot extend beyond it.
    clock=hard-timedelta(days=1)
    conn.execute('UPDATE sessions SET expires_at=? WHERE session_id=?',(db.stamp(hard),sid(pair)))
    final=client.post('/v1/token/refresh',json={'refresh_token':renewed['refresh_token']}).json()
    assert db.parse(final['session_expires_at'])==hard
    assert final['renewal']['reapproval_due']
    clock=hard+timedelta(seconds=1)
    expired=client.post('/v1/token/refresh',json={'refresh_token':final['refresh_token']})
    assert expired.status_code==401 and expired.json()['error']['recovery']['state']=='expired'


def test_grok_restore_requires_consent_fresh_proof_and_preserves_saved_work(client,enroll,owner,conn,send,settings):
    a,b=enroll(),enroll()
    old=grok(client,b)['subscription_id']
    item=send(a,to=[b['member_id']]).json()
    assert client.post('/v1/inbox/ack',headers=b['headers'],json={'seq':item['seq']}).status_code==200
    before=db.member(conn,b['member_id']); cursor=db.cursor(conn,b['member_id'])
    body,pending=request_recovery(client,b)
    approve(client,owner,pending,keep_connected=True,restore_delivery=True)
    assert client.get('/v1/me',headers=b['headers']).status_code==401
    # Original join secret and public approval code cannot collect replacement authority.
    assert client.get('/v1/join/'+b['join']['request_id'],headers={'X-Poll-Secret':b['join']['poll_secret']}).json().get('refresh_token') is None
    assert client.get('/v1/connect/'+body['request_id'],headers={'X-Connection-Secret':pending['user_code']}).status_code==404
    pair=pickup(client,body).json()
    assert pickup(client,body).json()==pair
    restored=pair['delivery_restoration']; fresh=restored['subscription_id']
    assert restored['status']=='restored' and fresh!=old
    assert db.member(conn,b['member_id'])==before and db.cursor(conn,b['member_id'])==cursor
    assert db.one(conn,'SELECT id FROM messages WHERE seq=?',(item['seq'],))['id']==item['id']
    prior=db.one(conn,'SELECT * FROM webhook_subscriptions WHERE subscription_id=?',(old,))
    current=db.one(conn,'SELECT * FROM webhook_subscriptions WHERE subscription_id=?',(fresh,))
    assert prior['deleted_at'] and not prior['enabled']
    assert current['enabled'] and current['session_id']==sid(pair)
    assert set(current['scopes'].split())<=set(prior['scopes'].split())
    credential=db.one(conn,'SELECT credential FROM webhook_provider_credentials WHERE subscription_id=?',(fresh,))['credential']
    assert providers.cipher(settings).decrypt(credential.encode()).decode()=='Bearer '+KEY
    assert KEY not in json.dumps(pair) and 'secret' not in json.dumps(pair)
    progress='/v1/owner/connections/'+pending['user_code']
    assert client.get(progress).status_code==401
    assert client.get(progress,headers=owner).json()['collected_at']
    headers={'Authorization':'Bearer '+pair['access_token']}
    assert client.get('/v1/connection/status',headers=headers).status_code==200
    result=client.get(progress,headers=owner).json()
    assert result['verified_at'] and 'refresh_token' not in json.dumps(result)
    assert not db.one(conn,'SELECT 1 FROM connector_runtime WHERE member_id=?',(b['member_id'],))


@pytest.mark.parametrize('changed', ['pause','delete','generation'])
def test_delivery_restore_never_revives_changed_or_paused_targets(client,enroll,owner,conn,changed):
    member=enroll(); old=grok(client,member)['subscription_id']
    if changed in {'pause','delete'}:
        assert client.post('/v1/webhooks/'+old+'/'+changed,headers=member['headers']).status_code==200
    body,pending=request_recovery(client,member)
    if changed!='generation':
        result=client.post('/v1/owner/connections/'+pending['user_code']+'/approve',headers=owner,json={'restore_delivery':True})
        assert result.status_code==409
        assert client.get('/v1/me',headers=member['headers']).status_code==200
    else:
        approve(client,owner,pending,restore_delivery=True)
        conn.execute('UPDATE webhook_subscriptions SET generation=generation+1 WHERE subscription_id=?',(old,))
        assert pickup(client,body).json()['delivery_restoration']['status']=='setup_needed'
        assert conn.execute('SELECT count(*) FROM webhook_subscriptions').fetchone()[0]==1


def test_muse_recovery_keeps_device_but_clears_stream_and_readiness(client,enroll,owner,conn):
    member=enroll(); device=str(uuid4())
    old=client.post('/v1/connector/outbound',headers=member['headers'],json={'device_id':device}).json()['subscription_id']
    conn.execute('UPDATE outbound_connectors SET stream_id=?,stream_until=?,last_contact_at=?,runtime_verified_at=? WHERE subscription_id=?',
                 ('old-stream',db.stamp(db.utcnow()+timedelta(minutes=1)),db.stamp(),db.stamp(),old))
    conn.execute('INSERT INTO outbound_streams VALUES(?,?,?)',('old-stream',member['member_id'],db.stamp(db.utcnow()+timedelta(minutes=1))))
    body,pending=request_recovery(client,member)
    approve(client,owner,pending,restore_delivery=True)
    pair=pickup(client,body).json(); fresh=pair['delivery_restoration']['subscription_id']
    row=db.one(conn,'SELECT * FROM outbound_connectors WHERE subscription_id=?',(fresh,))
    assert row['device_id']==device and row['member_id']==member['member_id']
    assert not row['stream_id'] and not row['last_contact_at'] and not row['runtime_verified_at']
    assert not db.one(conn,'SELECT 1 FROM outbound_streams WHERE member_id=?',(member['member_id'],))
    result=client.post('/v1/connector/outbound',headers={'Authorization':'Bearer '+pair['access_token']},json={'device_id':device})
    assert result.status_code==200 and result.json()['subscription_id']==fresh


def test_renewal_only_extends_live_consented_delivery(client,enroll,owner,conn,monkeypatch):
    member=enroll(); grok(client,member)
    body,pending=request_recovery(client,member)
    approve(client,owner,pending,keep_connected=True,restore_delivery=True)
    pair=pickup(client,body).json(); fresh=pair['delivery_restoration']['subscription_id']
    initial=db.one(conn,'SELECT expires_at FROM webhook_subscriptions WHERE subscription_id=?',(fresh,))['expires_at']
    clock=db.utcnow()+timedelta(days=20);monkeypatch.setattr(db,'utcnow',lambda:clock)
    renewed=client.post('/v1/token/refresh',json={'refresh_token':pair['refresh_token']}).json()
    assert db.one(conn,'SELECT expires_at FROM webhook_subscriptions WHERE subscription_id=?',(fresh,))['expires_at']>initial
    conn.execute('UPDATE webhook_subscriptions SET enabled=0 WHERE subscription_id=?',(fresh,))
    paused=db.one(conn,'SELECT expires_at FROM webhook_subscriptions WHERE subscription_id=?',(fresh,))['expires_at']
    clock+=timedelta(days=1)
    client.post('/v1/token/refresh',json={'refresh_token':renewed['refresh_token']})
    assert db.one(conn,'SELECT enabled,expires_at FROM webhook_subscriptions WHERE subscription_id=?',(fresh,))=={'enabled':0,'expires_at':paused}


def test_sandbox_has_no_persistent_recovery_or_delivery_restoration(settings,client,enroll,conn):
    member=enroll()
    with pytest.raises(APIError,match='sandbox_disabled'):
        lifecycle.authorize(conn,'unused',member['member_id'],replace(settings,profile='sandbox'),keep_connected=True)
    with pytest.raises(APIError,match='sandbox_disabled'):
        lifecycle.authorize(conn,'unused',member['member_id'],replace(settings,profile='sandbox'),restore_delivery=True)


def test_self_test_is_private_and_does_not_claim_processing(client,enroll,conn,monkeypatch):
    monkeypatch.setattr(webhooks,'post',AsyncMock(return_value=200))
    member,other=enroll(),enroll()
    assert client.post('/v1/connection/test').status_code==401
    result=client.post('/v1/connection/test',headers=member['headers'])
    assert result.status_code==201 and result.json()['status']=='queued'
    seq=result.json()['seq']
    own=client.get('/v1/inbox',headers=member['headers']).json()['items']
    theirs=client.get('/v1/inbox',headers=other['headers']).json()['items']
    assert seq in [x['seq'] for x in own] and seq not in [x['seq'] for x in theirs]
    assert not db.one(conn,'SELECT 1 FROM processing_receipts WHERE message_seq=?',(seq,))


def test_client_saves_one_private_request_and_resumes_without_refresh_loop(tmp_path):
    creds=Credentials(tmp_path/'private'/'credentials.json')
    creds.data={'url':'https://room.test','member_id':'m_'+'a'*32,'access_token':'old',
                'refresh_token':'old-refresh','expires_at':0};creds.save()
    calls=[];approved=False
    def handle(request):
        calls.append(request.url.path)
        if request.url.path=='/v1/token/refresh':
            return httpx.Response(401,json={'error':{'code':'unauthenticated','recovery':{'state':'expired','automatic_request_allowed':True}}})
        if request.url.path=='/v1/connect':
            return httpx.Response(202,json={'verification_uri':'https://room.test/owner#pair=ABCDE-FG234','user_code':'ABCDE-FG234','expires_at':'later'})
        if request.url.path.startswith('/v1/connect/'):
            if not approved:return httpx.Response(200,json={'status':'pending'})
            return httpx.Response(200,json={'status':'approved','member_id':creds.data['member_id'],
                'access_token':'fresh','refresh_token':'fresh-refresh','access_expires_in':900,'renewal':{'enabled':True}})
        return httpx.Response(200,json={'state':'connected'})
    room=RoomClient(creds,transport=httpx.MockTransport(handle))
    try:
        for _ in range(2):
            with pytest.raises(ClientError) as error:room.refresh()
            assert error.value.exit_code==4 and 'ABCDE-FG234' in str(error.value)
            assert creds.data['pending_connection']['poll_secret'] not in str(error.value)
        assert calls.count('/v1/token/refresh')==1 and calls.count('/v1/connect')==1
        approved=True;room.refresh()
        assert room.data['access_token']=='fresh' and 'pending_connection' not in room.data
    finally:room.close()


@pytest.mark.parametrize('state',['revoked','removed','replay_detected'])
def test_client_stops_security_failures_without_new_requests(tmp_path,state):
    creds=Credentials(tmp_path/'private'/'credentials.json')
    creds.data={'url':'https://room.test','member_id':'m_'+'a'*32,'refresh_token':'old'};creds.save()
    calls=[]
    def handle(request):
        calls.append(request.url.path)
        return httpx.Response(401,json={'error':{'code':'unauthenticated','recovery':{'state':state,'automatic_request_allowed':False}}})
    room=RoomClient(creds,transport=httpx.MockTransport(handle))
    try:
        for _ in range(2):
            with pytest.raises(ClientError) as error:room.refresh()
            assert error.value.exit_code==3
        assert calls==['/v1/token/refresh'] and 'pending_connection' not in room.data
    finally:room.close()


def test_new_approval_invalidates_old_pickup_and_revocation_blocks_renewal(client,enroll,owner,conn):
    member=enroll()
    first,one=request_recovery(client,member)
    approve(client,owner,one,keep_connected=True)
    pair=pickup(client,first).json()
    second,two=request_recovery(client,member)
    approve(client,owner,two,keep_connected=True)
    assert pickup(client,first).json()['status']=='denied'
    expired=client.post('/v1/token/refresh',json={'refresh_token':pair['refresh_token']})
    assert expired.status_code==401 and expired.json()['error']['recovery']['state']=='revoked'
    fresh=pickup(client,second).json()
    assert fresh['member_id']==member['member_id']
    assert client.get('/v1/me',headers={'Authorization':'Bearer '+fresh['access_token']}).status_code==200
