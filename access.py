"""Feature access and server-side sessions."""
import re,json,secrets,hashlib,hmac,time,threading
from http.cookies import SimpleCookie,CookieError
from datetime import datetime,timezone
FEATURES=['Overview','Live forecourt','Tank monitoring','Reports & analytics','Customers & wallets','Vehicles & RFID','Stations','Fuel authorisation','Transactions','PTS-2 integration','PTS-2 configuration','Controller transactions','Audit log']
MANAGE={'Customers & wallets','Vehicles & RFID','Stations','Fuel authorisation','PTS-2 integration','PTS-2 configuration'}
POST_FEATURE={'customer':'Customers & wallets','credit':'Customers & wallets','vehicle':'Vehicles & RFID','toggle':'Vehicles & RFID','station':'Stations','simulate':'Fuel authorisation','controller_register':'PTS-2 integration','controller_edit':'PTS-2 integration','controller_rotate':'PTS-2 integration','controller_toggle':'PTS-2 integration','controller_refresh':'PTS-2 integration','poll_save':'PTS-2 configuration','poll_test':'PTS-2 configuration','poll_sync':'PTS-2 configuration'}
from workflows import FEATURES as WORKFLOW_FEATURES
FEATURES.extend(WORKFLOW_FEATURES.values())
MANAGE.update(WORKFLOW_FEATURES.values())
POST_FEATURE.update({'workflow_'+k:v for k,v in WORKFLOW_FEATURES.items()})
from monitoring import FEATURES as MONITOR_FEATURES, MANAGE as MONITOR_MANAGE
FEATURES.extend(MONITOR_FEATURES.values())
MANAGE.update(MONITOR_MANAGE)
POST_FEATURE.update({'equipment_save':'Equipment management','alarm_ack':'Alarm monitoring'})
TTL=43200
def init(c):
    c.executescript("""CREATE TABLE IF NOT EXISTS app_users(username TEXT PRIMARY KEY,display_name TEXT NOT NULL,salt TEXT NOT NULL,password_hash TEXT NOT NULL,permissions TEXT NOT NULL,active INTEGER NOT NULL DEFAULT 1,created TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS app_sessions(token_hash TEXT PRIMARY KEY,username TEXT NOT NULL,is_admin INTEGER NOT NULL,expires INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS app_sessions_user ON app_sessions(username);""")
def now():return datetime.now(timezone.utc).isoformat(timespec='seconds')
def name(v):
    if not isinstance(v,str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{2,39}',v):raise ValueError('Username must be 3–40 letters, digits, dots, hyphens or underscores')
    return v.lower()
def derive(v,salt):return hashlib.pbkdf2_hmac('sha256',v.encode(),bytes.fromhex(salt),310000).hex()
def pw(v):
    if not isinstance(v,str) or not 12<=len(v)<=128:raise ValueError('Password must be 12–128 characters')
    salt=secrets.token_hex(16);return salt,derive(v,salt)
def permissions(p):
    if not isinstance(p,dict):raise ValueError('Invalid feature permissions')
    result={}
    for k,v in p.items():
        if k not in FEATURES or v not in ('view','manage','none'):raise ValueError('Invalid feature or access level')
        if v=='manage' and k not in MANAGE:v='view'
        if v!='none':result[k]=v
    return result
def principal(username,display,admin=False,grants=None):
    return {'username':username,'display_name':display,'admin':admin,'permissions':{k:('manage' if k in MANAGE else 'view') for k in FEATURES} if admin else permissions(grants or {})}
def permitted(p,feature,manage=False):
    return bool(p and (p['admin'] or p['permissions'].get(feature) in (('manage',) if manage else ('view','manage'))))
def users(c):
    return [dict(username=r['username'],display_name=r['display_name'],active=bool(r['active']),permissions=json.loads(r['permissions']),created=r['created']) for r in c.execute('SELECT * FROM app_users ORDER BY username')]
def change(c,action,b,admin):
    username=name(b.get('username'))
    if username==admin.lower():raise ValueError('Built-in administrator is managed in Render')
    c.execute('BEGIN IMMEDIATE')
    r=c.execute('SELECT * FROM app_users WHERE username=?',(username,)).fetchone()
    if action in ('user_create','user_update'):
        display=b.get('display_name')
        if not isinstance(display,str) or not display.strip() or len(display)>100:raise ValueError('Display name is required')
        grants=json.dumps(permissions(b.get('permissions')),sort_keys=True)
        if action=='user_create':
            if r:raise ValueError('Username already exists')
            salt,digest=pw(b.get('password'))
            c.execute('INSERT INTO app_users VALUES(?,?,?,?,?,?,?)',(username,display.strip(),salt,digest,grants,1,now()))
        else:
            if not r:raise ValueError('Unknown user')
            c.execute('UPDATE app_users SET display_name=?,permissions=? WHERE username=?',(display.strip(),grants,username))
    elif action=='user_toggle':
        if not r:raise ValueError('Unknown user')
        c.execute('UPDATE app_users SET active=1-active WHERE username=?',(username,))
        c.execute('DELETE FROM app_sessions WHERE username=? AND is_admin=0',(username,))
    elif action=='user_password':
        if not r:raise ValueError('Unknown user')
        salt,digest=pw(b.get('password'))
        c.execute('UPDATE app_users SET salt=?,password_hash=? WHERE username=?',(salt,digest,username))
        c.execute('DELETE FROM app_sessions WHERE username=? AND is_admin=0',(username,))
    else:raise ValueError('Unknown user operation')
    c.execute('INSERT INTO audit(action,detail,created) VALUES(?,?,?)',(action,username,now()))
    return {'ok':True}
def check(c,username,password,admin,admin_password):
    if not isinstance(username,str) or not isinstance(password,str) or not 1<=len(password)<=128:return None
    if admin_password and hmac.compare_digest(username.encode(),admin.encode()) and hmac.compare_digest(password.encode(),admin_password.encode()):return principal(admin,'Administrator',True)
    try:username=name(username)
    except ValueError:return None
    r=c.execute('SELECT * FROM app_users WHERE username=? AND active=1',(username,)).fetchone()
    expected=r['password_hash'] if r else '0'*64
    actual=derive(password,r['salt'] if r else '0'*32)
    if r and hmac.compare_digest(actual,expected):return principal(username,r['display_name'],False,json.loads(r['permissions']))
    return None
def hash_token(t):return hashlib.sha256(t.encode()).hexdigest()
def start(c,p):
    token=secrets.token_urlsafe(32);c.execute('DELETE FROM app_sessions WHERE expires<=?',(int(time.time()),))
    c.execute('INSERT INTO app_sessions VALUES(?,?,?,?)',(hash_token(token),p['username'],int(p['admin']),int(time.time())+TTL))
    return token
def cookie(token,clear=False):return 'fuelpass_session='+token+'; Path=/; HttpOnly; Secure; SameSite=Strict; Max-Age='+str(0 if clear else TTL)
def token(headers):
    try:
        c=SimpleCookie();c.load(headers.get('Cookie',''));v=c.get('fuelpass_session')
        return v.value if v and re.fullmatch(r'[A-Za-z0-9_-]{43}',v.value) else None
    except (CookieError,ValueError):return None
def session(c,headers,admin):
    t=token(headers)
    if not t:return None
    r=c.execute('SELECT * FROM app_sessions WHERE token_hash=? AND expires>?',(hash_token(t),int(time.time()))).fetchone()
    if not r:return None
    if r['is_admin']:return principal(admin,'Administrator',True) if r['username']==admin else None
    u=c.execute('SELECT * FROM app_users WHERE username=? AND active=1',(r['username'],)).fetchone()
    return principal(u['username'],u['display_name'],False,json.loads(u['permissions'])) if u else None
def logout(c,headers):
    t=token(headers)
    if t:c.execute('DELETE FROM app_sessions WHERE token_hash=?',(hash_token(t),))
ATTEMPTS={}
LOCK=threading.Lock()
def limit(username):
    key=str(username).lower()[:40];now=time.monotonic()
    with LOCK:
        for k in list(ATTEMPTS):
            if ATTEMPTS[k][0]+60<now:del ATTEMPTS[k]
        if len(ATTEMPTS)>2000:return False
        start,count=ATTEMPTS.get(key,(now,0))
        if count>=12 or sum(v[1] for v in ATTEMPTS.values())>=120:return False
        ATTEMPTS[key]=(start,count+1);return True
def filter_state(raw,p):
    if p['admin']:return {**raw,'user':p}
    allowed=lambda k:permitted(p,k)
    out={'currency':raw['currency'],'user':p,'receiver_enabled':False}
    out['stations']=raw['stations'] if allowed('Stations') else [{'id':s['id'],'name':s['name']} for s in raw['stations']] if any(allowed(k) for k in ('Live forecourt','Tank monitoring','Reports & analytics','Fuel authorisation','PTS-2 integration','PTS-2 configuration')) else []
    out['customers']=raw['customers'] if allowed('Customers & wallets') else [{'id':s['id'],'name':s['name']} for s in raw['customers']] if allowed('Vehicles & RFID') else []
    mapping={'vehicles':'Vehicles & RFID','sales':'Transactions','ledger':'Customers & wallets','audit':'Audit log','uploads':'PTS-2 integration','status':'PTS-2 integration','controller_configurations':'PTS-2 integration','controller_transactions':'Controller transactions','poll_settings':'PTS-2 configuration','sync_history':'PTS-2 configuration'}
    for field,feature in mapping.items():out[field]=raw[field] if allowed(feature) else []
    out['controllers']=raw['controllers'] if allowed('PTS-2 integration') else [{'device':r['device'],'station':r['station'],'station_name':r['station_name'],'label':r['label']} for r in raw['controllers']] if allowed('PTS-2 configuration') else []
    if allowed('Overview'):out['overview']={'sales':sum(r['amount'] for r in raw['sales']),'volume':sum(float(r['litres']) for r in raw['sales']),'vehicles':len(raw['vehicles']),'wallets':sum(r['balance'] for r in raw['customers'])}
    return out
