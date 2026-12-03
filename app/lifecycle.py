"""Owner-approved renewal and fresh delivery grants; no network I/O in transactions."""
import secrets
from datetime import timedelta
from uuid import uuid4

from . import db, sandbox, webhooks
from .errors import APIError

RENEW_DAYS = 30
APPROVAL_DAYS = 365


def candidate(conn, mid):
    # Paused/deleted callbacks are not eligible. Only known managed providers
    # can be restored without asking a human for receiver secrets again.
    return db.one(conn, """SELECT s.*,p.provider,p.credential,o.device_id
        FROM webhook_subscriptions s
        LEFT JOIN webhook_provider_credentials p ON p.subscription_id=s.subscription_id
        LEFT JOIN outbound_connectors o ON o.subscription_id=s.subscription_id
        WHERE s.member_id=? AND s.enabled=1 AND s.deleted_at IS NULL
        AND (p.provider='grok' OR o.subscription_id IS NOT NULL)
        ORDER BY s.created_at DESC,s.subscription_id DESC LIMIT 1""", (mid,))


def authorize(conn, rid, mid, settings, *, keep_connected=False, restore_delivery=False):
    if (keep_connected or restore_delivery) and settings.profile == 'sandbox':
        raise APIError(403, 'sandbox_disabled', 'Public sandbox access cannot acquire persistent renewal or external delivery.')
    member = db.member(conn, mid)
    if not member or member['status'] != 'active' or sandbox.guest(member) or member['role'] == 'sandbox_peer':
        raise APIError(409, 'fresh_join_required')
    saved = candidate(conn, mid) if restore_delivery else None
    if restore_delivery and not saved:
        raise APIError(409, 'delivery_setup_needed', 'No enabled saved Grok/Muse connection can be restored. Approve sign-in without delivery restoration.')
    # revoke_member increments the old generation when this approval replaces
    # sign-ins. Pickup requires that exact resulting generation and destination.
    return {'request_id': rid,
            'renew_until': db.stamp(db.utcnow()+timedelta(days=APPROVAL_DAYS)) if keep_connected else None,
            'restore_subscription_id': saved['subscription_id'] if saved else None,
            'restore_generation': saved['generation']+1 if saved else None,
            'restore_provider': ('muse' if saved['device_id'] is not None else 'grok') if saved else None}


def save_approval(conn, approval):
    conn.execute('INSERT INTO connection_approvals(request_id,renew_until,restore_subscription_id,restore_generation,restore_provider) VALUES(?,?,?,?,?)',
                 tuple(approval[k] for k in ['request_id','renew_until','restore_subscription_id','restore_generation','restore_provider']))


def activate(conn, settings, rid, sid, mid):
    grant = db.one(conn, 'SELECT * FROM connection_approvals WHERE request_id=?', (rid,))
    if not grant:
        return None
    if grant['renew_until']:
        conn.execute('INSERT INTO renewable_sessions VALUES(?,?)', (sid, grant['renew_until']))
    conn.execute("UPDATE connection_approvals SET collected_at=?,restoration_status='not_requested' WHERE request_id=?", (db.stamp(),rid))
    if not grant['restore_subscription_id']:
        return None
    conn.execute("UPDATE connection_approvals SET restoration_status='setup_needed' WHERE request_id=?", (rid,))
    old = db.one(conn, 'SELECT * FROM webhook_subscriptions WHERE subscription_id=?', (grant['restore_subscription_id'],))
    if (not old or old['member_id'] != mid or old['generation'] != grant['restore_generation']
            or old['enabled'] or old['deleted_at']):
        return {'status':'setup_needed','provider':grant['restore_provider']}
    member = db.member(conn, mid)
    scopes = ' '.join(sorted(set(old['scopes'].split()) & set((db.role_scopes(conn, member['role']) or '').split())))
    if 'room:read' not in scopes:
        return {'status':'setup_needed','provider':grant['restore_provider']}
    provider = db.one(conn, 'SELECT * FROM webhook_provider_credentials WHERE subscription_id=?', (old['subscription_id'],))
    outbound = db.one(conn, 'SELECT * FROM outbound_connectors WHERE subscription_id=?', (old['subscription_id'],))
    if (grant['restore_provider']=='grok' and (not provider or provider['provider']!='grok') or
            grant['restore_provider']=='muse' and (not outbound or outbound['member_id']!=mid)):
        return {'status':'setup_needed','provider':grant['restore_provider']}
    fresh, now = str(uuid4()), db.stamp()
    session = db.session(conn, sid)
    # A fresh ID/generation prevents any old receipt, stream, or pickup cache
    # from inheriting the newly approved access.
    secret = '' if outbound else webhooks.cipher(settings).encrypt(('arwh_'+secrets.token_urlsafe(32)).encode()).decode()
    conn.execute("""INSERT INTO webhook_subscriptions(
        subscription_id,member_id,url,secret,scopes,session_id,expires_at,types,thread_id,created_at)
        VALUES(?,?,?,?,?,?,?,?,?,?)""",
        (fresh,mid,old['url'],secret,scopes,sid,session['expires_at'],old['types'],old['thread_id'],now))
    if outbound:
        conn.execute('DELETE FROM outbound_streams WHERE member_id=?', (mid,))
        conn.execute("""UPDATE outbound_connectors SET subscription_id=?,stream_id=NULL,stream_until=NULL,
            last_contact_at=NULL,runtime_verified_at=NULL WHERE subscription_id=?""", (fresh,old['subscription_id']))
    else:
        conn.execute('INSERT INTO webhook_provider_credentials VALUES(?,?,?)', (fresh,'grok',provider['credential']))
    if grant['renew_until']:
        conn.execute('INSERT INTO renewable_deliveries VALUES(?,?)', (fresh,sid))
    conn.execute('UPDATE webhook_subscriptions SET deleted_at=? WHERE subscription_id=?', (now,old['subscription_id']))
    conn.execute("""UPDATE webhook_deliveries SET status='cancelled',last_error='connection_replaced',completed_at=?
        WHERE subscription_id=? AND status='pending'""", (now,old['subscription_id']))
    conn.execute("UPDATE connection_approvals SET restoration_status='restored',restored_subscription_id=? WHERE request_id=?",(fresh,rid))
    db.audit(conn,'room','connection.delivery_restored',mid,detail=grant['restore_provider'])
    return {'status':'restored','provider':grant['restore_provider'],'subscription_id':fresh,
            'verification_required':True}


def renew(conn, session, member):
    grant = db.one(conn, 'SELECT authorized_until FROM renewable_sessions WHERE session_id=?', (session['session_id'],))
    now = db.utcnow()
    if not grant or sandbox.guest(member):
        return
    # Validity is checked again here. Expired/revoked credentials never renew
    # themselves; only a new owner-approved connection can recover them.
    if (session['revoked_at'] or db.parse(session['expires_at']) <= now
            or member['status'] != 'active' or db.parse(grant['authorized_until']) <= now):
        return
    expiry = db.stamp(min(now+timedelta(days=RENEW_DAYS), db.parse(grant['authorized_until'])))
    if expiry <= session['expires_at']:
        return
    conn.execute('UPDATE sessions SET expires_at=? WHERE session_id=?', (expiry,session['session_id']))
    conn.execute("""UPDATE webhook_subscriptions SET expires_at=? WHERE session_id=? AND enabled=1 AND deleted_at IS NULL
        AND expires_at>? AND subscription_id IN(
            SELECT subscription_id FROM renewable_deliveries WHERE session_id=?)""",
        (expiry,session['session_id'],db.stamp(now),session['session_id']))


def metadata(conn, sid):
    session = db.session(conn, sid)
    grant = db.one(conn, 'SELECT authorized_until FROM renewable_sessions WHERE session_id=?', (sid,))
    until = grant['authorized_until'] if grant else None
    return {'session_expires_at':session['expires_at'] if session else None,
            'renewal':{'enabled':bool(grant),'authorized_until':until,
                       'reapproval_due':bool(until and until <= db.stamp(db.utcnow()+timedelta(days=7)))}}


def for_member(conn, mid):
    session = db.one(conn, """SELECT session_id FROM sessions WHERE member_id=? AND revoked_at IS NULL AND expires_at>?
        ORDER BY expires_at DESC LIMIT 1""", (mid,db.stamp()))
    saved = candidate(conn,mid)
    return {**(metadata(conn,session['session_id']) if session else {'session_expires_at':None,'renewal':{'enabled':False,'authorized_until':None,'reapproval_due':False}}),
            'state':'connected' if session else 'owner_approval_required',
            'restorable_delivery':('muse' if saved['device_id'] is not None else 'grok') if saved else None}
