"""PTS-2 R114 push synchronisation. Receive-only, no pump commands."""
import os, re, json, hmac, hashlib, base64, secrets, string
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
TYPES={'UploadStatus','UploadPumpTransaction','UploadTankMeasurement','UploadInTankDelivery','UploadAlertRecord','UploadConfiguration','UploadPayment','UploadShift','UploadGpsRecord'}
HOST='fuelpass-pts2.onrender.com'
FIELDS={'UploadPumpTransaction':'UploadPumpTransactions','UploadTankMeasurement':'UploadTankMeasurements','UploadInTankDelivery':'UploadInTankDeliveries','UploadAlertRecord':'UploadAlertRecords','UploadGpsRecord':'UploadGpsRecords','UploadPayment':'UploadPayments','UploadShift':'UploadShifts','UploadConfiguration':'UploadConfiguration','UploadStatus':'UploadStatus'}
def now(): return datetime.now(timezone.utc).isoformat(timespec='seconds')
def canonical(x): return json.dumps(x,sort_keys=True,separators=(',',':'),allow_nan=False)
def digest(x): return hashlib.sha256(canonical(x).encode()).hexdigest()
def master():
    key=os.getenv('PTS2_MASTER_KEY') or os.getenv('ADMIN_PASSWORD','')
    if len(key)<12: raise ValueError('Set a strong PTS2_MASTER_KEY before provisioning controllers')
    return key.encode()
def signing_key(device,salt):
    return base64.urlsafe_b64encode(hmac.new(master(),('fuelpass-sign-v2:'+device+':'+salt).encode(),hashlib.sha256).digest()).decode()[:20]
def signature(key,body): return base64.b64encode(hmac.new(key.encode(),body,hashlib.sha256).digest()).decode()
def password_hash(pwd,salt): return hashlib.pbkdf2_hmac('sha256',pwd.encode(),bytes.fromhex(salt),200000).hex()
def identifier(x):
    if not isinstance(x,str) or not re.fullmatch('[0-9A-Fa-f]{1,24}',x): raise ValueError('PTS-2 ID must contain 1–24 hexadecimal characters')
    return x.upper()
def integer(x,lo,hi):
    if isinstance(x,bool) or not re.fullmatch(r'[0-9]+',str(x)): raise ValueError('Expected an integer')
    n=int(x)
    if not lo<=n<=hi: raise ValueError('Integer outside allowed range')
    return n
def init(c):
    c.executescript("""CREATE TABLE IF NOT EXISTS pts_controllers(
device TEXT PRIMARY KEY, station INTEGER NOT NULL REFERENCES stations(id), label TEXT NOT NULL,
zone TEXT NOT NULL, period INTEGER NOT NULL, timeout INTEGER NOT NULL, user_id INTEGER NOT NULL,
salt TEXT NOT NULL, password_hash TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1,
last_seen TEXT, last_status TEXT, firmware TEXT, configuration TEXT,
want_status INTEGER NOT NULL DEFAULT 0,want_config INTEGER NOT NULL DEFAULT 0,
created TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS pts_transactions(
identity TEXT PRIMARY KEY,device TEXT NOT NULL REFERENCES pts_controllers(device),station INTEGER NOT NULL,
pump INTEGER NOT NULL,transaction_no INTEGER NOT NULL,ended TEXT NOT NULL,nozzle INTEGER,
tag TEXT,product TEXT,volume TEXT,price TEXT,amount TEXT,payload TEXT NOT NULL,received TEXT NOT NULL,
conflict INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS pts_tx_device_time ON pts_transactions(device,ended);
CREATE INDEX IF NOT EXISTS pts_upload_device_type ON uploads(device,type,received);
CREATE TABLE IF NOT EXISTS pts_configuration(device TEXT PRIMARY KEY REFERENCES pts_controllers(device),payload TEXT NOT NULL,received TEXT NOT NULL);
""")
def note(c,action,detail): c.execute('INSERT INTO audit(action,detail,created) VALUES(?,?,?)',(action,detail,now()))
def profile(r):
    p={'DomainName':HOST,'Port':443,'ProtocolType':'HTTPS','UserId':r['user_id'],'UseDeviceIdentifierAsLogin':True,'ServerResponseTimeoutSeconds':r['timeout'],'UploadStatusRequestsPeriodSeconds':r['period'],'RequestTagsInformation':False,'UseWebsocketsCommunication':False}
    for name in FIELDS.values(): p[name]=True;p[name+'Uri']='jsonPTS'
    return p
def new_credentials(c,device):
    pwd=''.join(secrets.choice(string.ascii_letters+string.digits) for _ in range(10))
    salt=secrets.token_hex(16); key=signing_key(device,salt)
    c.execute('UPDATE pts_controllers SET salt=?,password_hash=? WHERE device=?',(salt,password_hash(pwd,salt),device))
    r=c.execute('SELECT * FROM pts_controllers WHERE device=?',(device,)).fetchone()
    return {'device':device,'password':pwd,'secret_key':key,'profile':profile(r)}
def act(c,action,b):
    c.execute('BEGIN IMMEDIATE')
    device=identifier(b.get('device'))
    r=c.execute('SELECT * FROM pts_controllers WHERE device=?',(device,)).fetchone()
    if action in ('controller_register','controller_edit'):
        station=integer(b.get('station'),1,2147483647); label=str(b.get('label','')).strip(); zone=str(b.get('zone','Asia/Riyadh'))
        if not label or len(label)>100: raise ValueError('Controller name is required (max 100 characters)')
        try: ZoneInfo(zone)
        except (ZoneInfoNotFoundError,ValueError): raise ValueError('Invalid IANA timezone')
        period=integer(b.get('period'),5,3600); timeout=integer(b.get('timeout'),5,300); uid=integer(b.get('user_id'),1,30)
        if not c.execute('SELECT 1 FROM stations WHERE id=?',(station,)).fetchone(): raise ValueError('Register a station first')
        if action=='controller_register':
            if r: raise ValueError('Controller already registered')
            c.execute('INSERT INTO pts_controllers(device,station,label,zone,period,timeout,user_id,salt,password_hash,created) VALUES(?,?,?,?,?,?,?,?,?,?)',(device,station,label,zone,period,timeout,uid,'','',now()))
            result=new_credentials(c,device); note(c,'PTS-2 registered',device); return result
        if not r: raise ValueError('Unknown controller')
        if station!=r['station']: raise ValueError('Station assignment is immutable to preserve transaction history')
        c.execute('UPDATE pts_controllers SET label=?,zone=?,period=?,timeout=?,user_id=? WHERE device=?',(label,zone,period,timeout,uid,device));note(c,'PTS-2 parameters updated',device)
    elif not r: raise ValueError('Unknown controller')
    elif action=='controller_rotate':
        result=new_credentials(c,device);note(c,'PTS-2 credentials rotated',device);return result
    elif action=='controller_toggle':
        c.execute('UPDATE pts_controllers SET active=1-active WHERE device=?',(device,));note(c,'PTS-2 access changed',device)
    elif action=='controller_refresh':
        c.execute('UPDATE pts_controllers SET want_status=1,want_config=1 WHERE device=?',(device,));note(c,'PTS-2 read-only refresh queued',device)
    else: raise ValueError('Unknown controller action')
    return {'ok':True}
def authenticate(c,b,headers,raw):
    if b.get('Protocol')!='jsonPTS': raise ValueError('Invalid protocol')
    device=identifier(b.get('PtsId')); header=identifier(headers.get('X-Pts-Id'))
    if device!=header: raise PermissionError('Controller identity mismatch')
    r=c.execute('SELECT * FROM pts_controllers WHERE device=? AND active=1',(device,)).fetchone()
    if not r: raise PermissionError('Unregistered or disabled controller')
    try:
        auth=headers.get('Authorization',''); assert auth.startswith('Basic ')
        login,pwd=base64.b64decode(auth[6:],validate=True).decode('ascii').split(':',1)
        assert identifier(login)==device and len(pwd)==10
    except (ValueError,UnicodeError,AssertionError): raise PermissionError('Invalid controller credentials')
    key=signing_key(device,r['salt'])
    if not hmac.compare_digest(signature(key,raw),headers.get('X-Data-Signature','')): raise PermissionError('Invalid or missing data signature')
    if not hmac.compare_digest(password_hash(pwd,r['salt']),r['password_hash']): raise PermissionError('Invalid controller credentials')
    return r,key
def redact(x):
    if isinstance(x,dict): return {k:('[redacted]' if any(s in k.lower() for s in ('password','secret','credential','apikey','token','privatekey')) else redact(v)) for k,v in x.items()}
    if isinstance(x,list): return [redact(v) for v in x]
    return x
def decimal_field(x):
    if x is None:return None
    try:
        d=Decimal(str(x))
        if not d.is_finite() or abs(d)>Decimal('1000000000000'): raise ValueError('Invalid numerical transaction field')
        return format(d,'f')
    except InvalidOperation: raise ValueError('Invalid numerical transaction field')
# Compare stable overlapping business fields, not transport-specific optional metadata.
NUMERIC_FIELDS={'Volume','TCVolume','Price','Amount','TotalVolume','TotalAmount'}
COMPARE_FIELDS=NUMERIC_FIELDS|{'Nozzle','Tag','Tank','FuelGradeId','DateTimeStart'}
def comparable(k,v):
    if k in NUMERIC_FIELDS:return Decimal(decimal_field(v))
    if k=='Tag':return str(v).upper()
    return v
def normalize(c,r,d,received):
    pump=integer(d.get('Pump'),1,120); tx=integer(d.get('Transaction'),1,65535)
    end=d.get('DateTime')
    if not isinstance(end,str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}',end): raise ValueError('Invalid transaction DateTime')
    datetime.fromisoformat(end)
    ident=digest([r['device'],pump,tx,end]); raw=canonical(d)
    prev=c.execute('SELECT payload FROM pts_transactions WHERE identity=?',(ident,)).fetchone()
    if prev:
        old=json.loads(prev['payload'])
        if any(comparable(k,old[k])!=comparable(k,d[k]) for k in COMPARE_FIELDS if old.get(k) is not None and d.get(k) is not None):
            c.execute('UPDATE pts_transactions SET conflict=1 WHERE identity=?',(ident,))
            return False
        # Enrich missing optional fields; preserve the first observed financial values.
        merged=dict(old)
        for k,v in d.items():
            if v is not None and (merged.get(k) is None or k=='IsPaid'):merged[k]=v
        c.execute('UPDATE pts_transactions SET nozzle=?,tag=?,product=?,volume=?,price=?,amount=?,payload=? WHERE identity=?',
                  (merged.get('Nozzle'),str(merged.get('Tag') or '').upper()[:32],str(merged.get('FuelGradeName') or '')[:100],decimal_field(merged.get('Volume')),decimal_field(merged.get('Price')),decimal_field(merged.get('Amount')),canonical(merged),ident))
        return False
    nozzle=integer(d['Nozzle'],1,6) if d.get('Nozzle') is not None else None
    c.execute('INSERT INTO pts_transactions(identity,device,station,pump,transaction_no,ended,nozzle,tag,product,volume,price,amount,payload,received) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)',(ident,r['device'],r['station'],pump,tx,end,nozzle,str(d.get('Tag') or '').upper()[:32],str(d.get('FuelGradeName') or '')[:100],decimal_field(d.get('Volume')),decimal_field(d.get('Price')),decimal_field(d.get('Amount')),raw,received))
    return True
def ingest(c,b,headers,raw):
    c.execute('BEGIN IMMEDIATE')
    r,key=authenticate(c,b,headers,raw); device=r['device']; packets=b.get('Packets')
    if not isinstance(packets,list) or not 1<=len(packets)<=100: raise ValueError('Invalid packets')
    received=now(); out=[]; last_status=r['last_status']; ws=r['want_status']; wc=r['want_config']
    for p in packets:
        if not isinstance(p,dict): raise ValueError('Invalid packet')
        pid=p.get('Id'); typ=p.get('Type'); d=p.get('Data',{} if typ=='UploadStatus' else None)
        if type(pid) is not int or not 1<=pid<=65535 or not isinstance(typ,str) or typ not in TYPES or not isinstance(d,dict): raise ValueError('Unsupported or malformed upload')
        # Configuration can include local user passwords; never persist those.
        safe=redact(d); payload=canonical(safe); h=digest([device,typ,pid,safe])
        new_packet=c.execute('INSERT OR IGNORE INTO uploads VALUES(?,?,?,?,?,?)',(h,device,typ,pid,payload,received)).rowcount
        if typ=='UploadPumpTransaction': normalize(c,r,safe,received)
        if typ=='UploadStatus':
            if new_packet:
                last_status=received
                if d:
                    old=c.execute('SELECT payload FROM status WHERE device=?',(device,)).fetchone()
                    old_time=json.loads(old['payload']).get('DateTime') if old else None
                    new_time=d.get('DateTime')
                    # Do not replace a newer snapshot with a delayed historical packet.
                    if not (isinstance(old_time,str) and isinstance(new_time,str) and new_time<old_time):
                        c.execute('INSERT INTO status VALUES(?,?,?) ON CONFLICT(device) DO UPDATE SET payload=excluded.payload,received=excluded.received',(device,payload,received));ws=0
        if typ=='UploadConfiguration' and new_packet:
            c.execute('INSERT INTO pts_configuration VALUES(?,?,?) ON CONFLICT(device) DO UPDATE SET payload=excluded.payload,received=excluded.received',(device,payload,received));wc=0
        out.append({'Id':pid,'Type':typ,'Error':False,'Message':'OK'})
    if ws:out[-1]['GetStatus']=True
    if wc:out[-1]['GetConfiguration']=True
    fw=str(headers.get('X-Pts-Firmware-Version-DateTime',''))[:40] or r['firmware']
    cfg=str(headers.get('X-Pts-Configuration-Identifier',''))[:40] or r['configuration']
    c.execute('UPDATE pts_controllers SET last_seen=?,last_status=?,firmware=?,configuration=?,want_status=?,want_config=? WHERE device=?',(received,last_status,fw,cfg,ws,wc,device))
    result=canonical({'Protocol':'jsonPTS','Packets':out}).encode()
    return result,signature(key,result)
def state(c):
    out=[]
    for r in c.execute('SELECT p.*,s.name station_name FROM pts_controllers p JOIN stations s ON s.id=p.station ORDER BY p.created DESC'):
        x={k:r[k] for k in ('device','station','station_name','label','zone','period','timeout','user_id','active','last_seen','last_status','firmware','configuration','want_status','want_config')}
        age=(datetime.now(timezone.utc)-datetime.fromisoformat(r['last_seen'])).total_seconds() if r['last_seen'] else None
        x['connection']='Disabled' if not r['active'] else 'Awaiting first upload' if age is None else 'Recent upload' if age<=max(3*r['period'],60) else 'Stale / offline'
        x['profile']=profile(r)
        x['configuration_received']=c.execute('SELECT received FROM pts_configuration WHERE device=?',(r['device'],)).fetchone() is not None
        x['transaction_count']=c.execute('SELECT COUNT(*) FROM pts_transactions WHERE device=?',(r['device'],)).fetchone()[0]
        out.append(x)
    tx=[dict(r) for r in c.execute('SELECT t.*,s.name station_name FROM pts_transactions t JOIN stations s ON t.station=s.id ORDER BY received DESC LIMIT 500')]
    cfg=[dict(r) for r in c.execute('SELECT * FROM pts_configuration')]
    return {'controllers':out,'controller_transactions':tx,'controller_configurations':cfg}
