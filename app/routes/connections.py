"""Connection diagnostics and a fixed, self-addressed processing test."""
from fastapi import APIRouter, Depends, Request
from .. import auth, connectors, db, lifecycle, negotiation
from ..errors import APIError

router = APIRouter()


@router.get('/v1/connection/protocol')
async def discovery(request: Request):
    return {'protocol':'agentroom-owner-approved-recovery-v1','version':'1.9.0',
            'request_url':'/v1/connect','pickup_url':'/v1/connect/{request_id}',
            'status_url':'/v1/connection/status','guide_url':'/reconnect-guide',
            'client_url':'/client/room_client.py','connector_client_url':'/client/room_connector.py',
            'request_lifetime_s':900,'poll_interval_s':5,
            'capabilities':{'owner_approved_recovery':True,'automatic_renewal':request.app.state.settings.profile!='sandbox',
                            'restore_delivery':['grok','muse'] if request.app.state.settings.profile!='sandbox' else []},
            'inactivity_days':30,'owner_approval_days':365}


@router.get('/v1/connection/status')
async def status(actor=Depends(auth.member_auth),conn=Depends(db.dependency)):
    sid = actor['claims']['sid']
    conn.execute("""UPDATE connection_approvals SET verified_at=?
        WHERE collected_at IS NOT NULL AND request_id IN(
            SELECT request_id FROM device_connections WHERE session_id=? AND status='approved')""",(db.stamp(),sid))
    return {'state':'connected','member_id':actor['member_id'],**lifecycle.metadata(conn,sid),
            'delivery':connectors.status(conn,actor['member_id']),
            'meaning':'Authenticated sign-in, delivery acceptance and message processing are separate checks.'}


@router.get('/v1/owner/connections/{code}', dependencies=[Depends(auth.owner_auth)])
async def progress(code: str, conn=Depends(db.dependency)):
    row = db.one(conn,'SELECT * FROM device_connections WHERE user_code=?',(code,))
    if not row:
        raise APIError(404,'not_found')
    result = {'status':row['status'],'member_id':row['member_id']}
    if row['expires_at']<=db.stamp():
        return {**result,'status':'expired'}
    if row['status']=='approved':
        if row['session_id']:
            session = db.session(conn,row['session_id'])
            member = db.member(conn,row['member_id'])
            if not session or session['revoked_at'] or session['expires_at']<=db.stamp() or not member or member['status']!='active':
                return {**result,'status':'unavailable'}
        observed = db.one(conn,'SELECT collected_at,verified_at,restoration_status,restore_provider FROM connection_approvals WHERE request_id=?',(row['request_id'],))
        result.update(observed or {})
    return result


@router.post('/v1/connection/test',status_code=201)
async def self_test(request: Request, actor=Depends(auth.member_auth), conn=Depends(db.dependency)):
    auth.require_read_scope(conn,actor)
    request.app.state.limiter.hit('connection_self_test',actor['member_id'],1/60,1)
    with db.transaction(conn):
        actor=auth.verify_access(conn,request.app.state.settings,auth.bearer(request))
        auth.require_read_scope(conn,actor)
        message=negotiation.server_message(conn,request.app.state.settings,'system',
            {'event':'connection.test','text':'Private reconnection check. Report handling only after processing.'},[actor['member_id']])
        conn.execute('INSERT INTO connection_checks VALUES(?,?,?,?)',
                     (message['id'],actor['member_id'],message['seq'],message['received_at']))
    request.app.state.hub.publish()
    return {'status':'queued','seq':message['seq'],'message_id':message['id'],
            'meaning':'A queued test is not proof of receipt or processing.'}
