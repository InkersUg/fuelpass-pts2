"""FuelSync-style read-only direct jsonPTS polling with deployment-side allowlist."""
import os,re,json,base64,ssl,urllib.request,urllib.error,threading,time,ipaddress
from datetime import datetime,timedelta,timezone
import pts2
LOCK=threading.Lock()
BUSY=set()
READ={'GetUniqueIdentifier','GetControllerType','GetFirmwareInformation','GetDateTime','GetPumpsConfiguration','GetProbesConfiguration','GetFuelGradesConfiguration','GetFuelGradesPrices','PumpGetStatus','ProbeGetMeasurements','ReportGetPumpTransactions'}
def init(c):
    c.executescript("""CREATE TABLE IF NOT EXISTS pts_poll(
device TEXT PRIMARY KEY REFERENCES pts_controllers(device),host TEXT NOT NULL,port INTEGER NOT NULL,protocol TEXT NOT NULL,auth TEXT NOT NULL,username TEXT NOT NULL,auto INTEGER NOT NULL DEFAULT 0,verified INTEGER NOT NULL DEFAULT 0,revision INTEGER NOT NULL DEFAULT 1,model TEXT,firmware TEXT,last_test TEXT,last_sync TEXT,cursor TEXT,last_error TEXT);
CREATE TABLE IF NOT EXISTS pts_sync_history(id INTEGER PRIMARY KEY,device TEXT NOT NULL,kind TEXT NOT NULL,outcome TEXT NOT NULL,detail TEXT NOT NULL,created TEXT NOT NULL);""")
def password_env(device):return 'PTS2_POLL_PASSWORD_'+device
def host_value(v):
    if not isinstance(v,str):raise ValueError('Host is required')
    v=v.strip().lower()
    if len(v)>253 or not re.fullmatch(r'[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?',v) or '..' in v or any(not re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?',p) for p in v.split('.')):raise ValueError('Enter a hostname or IPv4 address, not a URL')
    if v=='localhost' or v.endswith(('.localhost','.internal','.localdomain')):raise ValueError('Local server names are not accepted')
    try:
        ip=ipaddress.ip_address(v)
        if ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_unspecified or ip.is_reserved:raise ValueError('Unsafe controller address')
    except ValueError:
        if re.fullmatch(r'[0-9.]+',v):raise ValueError('Invalid or unsafe IPv4 address')
    return v
def origin(r):return f"{r['protocol']}://{r['host']}:{r['port']}"
def approved(r):
    allow={s.strip().lower() for s in os.getenv('PTS2_POLL_ALLOWED_ORIGINS','').split(',') if s.strip()}
    if origin(r) not in allow:raise ValueError('Destination is not approved in Render PTS2_POLL_ALLOWED_ORIGINS')
    if r['protocol']=='http' and os.getenv('PTS2_POLL_ALLOW_HTTP')!='true':raise ValueError('HTTP disabled: use HTTPS or explicitly approve a trusted isolated LAN')
    secret=os.getenv(password_env(r['device']),'')
    if not secret:raise ValueError('Set '+password_env(r['device'])+' in Render environment')
    return secret
def state(c):
    rows=[]
    for r in c.execute('SELECT q.*,p.label,p.station,s.name station_name,p.active FROM pts_poll q JOIN pts_controllers p ON p.device=q.device JOIN stations s ON s.id=p.station ORDER BY s.name,q.device'):
        x=dict(r);x['password_env']=password_env(r['device']);x['password_configured']=bool(os.getenv(x['password_env']));x['approved']=origin(r) in {s.strip().lower() for s in os.getenv('PTS2_POLL_ALLOWED_ORIGINS','').split(',')};rows.append(x)
    return {'poll_settings':rows,'sync_history':[dict(r) for r in c.execute('SELECT * FROM pts_sync_history ORDER BY id DESC LIMIT 100')]}
def save(c,b):
    device=pts2.identifier(b.get('device'));host=host_value(b.get('host'));port=pts2.integer(b.get('port'),1,65535);protocol=b.get('protocol');auth=b.get('auth');username=str(b.get('username','')).strip()
    if protocol not in ('http','https') or auth not in ('digest','basic') or not username or len(username)>64 or ':' in username or not username.isascii():raise ValueError('Invalid protocol, authentication or username')
    auto=b.get('auto')=='true' or b.get('auto') is True
    c.execute('BEGIN IMMEDIATE')
    if not c.execute('SELECT 1 FROM pts_controllers WHERE device=?',(device,)).fetchone():raise ValueError('Register controller first')
    old=c.execute('SELECT * FROM pts_poll WHERE device=?',(device,)).fetchone()
    changed=not old or tuple(old[k] for k in ('host','port','protocol','auth','username'))!=(host,port,protocol,auth,username)
    if auto and (changed or not old['verified']):raise ValueError('Save settings and verify controller identity before enabling auto sync')
    c.execute("""INSERT INTO pts_poll(device,host,port,protocol,auth,username,auto) VALUES(?,?,?,?,?,?,?)
ON CONFLICT(device) DO UPDATE SET host=excluded.host,port=excluded.port,protocol=excluded.protocol,auth=excluded.auth,username=excluded.username,auto=excluded.auto,verified=CASE WHEN ? THEN 0 ELSE pts_poll.verified END,revision=pts_poll.revision+1,cursor=CASE WHEN ? THEN NULL ELSE pts_poll.cursor END,last_error=NULL""",(device,host,port,protocol,auth,username,int(auto),int(changed),int(changed)))
    pts2.note(c,'PTS-2 polling settings saved',device);return {'ok':True}
class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):raise ValueError('Controller redirects are not supported')
class Client:
    def __init__(self,r):
        self.url=origin(r)+'/jsonPTS';self.password=approved(r);self.username=r['username'];self.auth=r['auth'];self.seq=0;self.deadline=time.monotonic()+100
        handlers=[NoRedirect(),urllib.request.ProxyHandler({}),urllib.request.HTTPSHandler(context=ssl.create_default_context())]
        if self.auth=='digest':
            mgr=urllib.request.HTTPPasswordMgrWithDefaultRealm();mgr.add_password(None,self.url,self.username,self.password);handlers.append(urllib.request.HTTPDigestAuthHandler(mgr))
        self.opener=urllib.request.build_opener(*handlers)
    def call(self,typ,data=None):
        if typ not in READ:raise ValueError('Only documented read commands permitted')
        remaining=self.deadline-time.monotonic()
        if remaining<=0:raise ValueError('Controller sync exceeded time budget')
        self.seq=self.seq%65535+1;p={'Id':self.seq,'Type':typ}
        if data is not None:p['Data']=data
        body=json.dumps({'Protocol':'jsonPTS','Packets':[p]}).encode()
        headers={'Content-Type':'application/json','Accept':'application/json'}
        if self.auth=='basic':headers['Authorization']='Basic '+base64.b64encode((self.username+':'+self.password).encode()).decode()
        req=urllib.request.Request(self.url,data=body,headers=headers,method='POST')
        try:
            with self.opener.open(req,timeout=min(8,remaining)) as resp:
                raw=resp.read(4*1024*1024+1)
                if len(raw)>4*1024*1024:raise ValueError('Controller reply too large')
        except urllib.error.HTTPError as e:raise ValueError('Controller returned HTTP '+str(e.code)) from None
        except (urllib.error.URLError,TimeoutError,OSError):raise ValueError('Controller unreachable or TLS certificate invalid from Render') from None
        try:
            res=json.loads(raw);packets=res['Packets'];q=next(p for p in packets if p['Id']==self.seq)
            if res['Protocol']!='jsonPTS' or q.get('Error') or q.get('Type')=='Error' or 'Data' not in q:raise ValueError('Controller rejected '+typ)
            return q['Type'],q['Data']
        except (KeyError,TypeError,StopIteration,json.JSONDecodeError):raise ValueError('Invalid jsonPTS response for '+typ) from None
def data(client,typ,payload=None,expected=None):
    t,d=client.call(typ,payload)
    if expected and t not in expected:raise ValueError('Unexpected response type for '+typ)
    return d
def identity(client,device):
    d=data(client,'GetUniqueIdentifier',expected={'UniqueIdentifier'})
    if not isinstance(d,dict) or pts2.identifier(d.get('Id',d.get('ID')))!=device:raise ValueError('Physical PTS-2 identifier does not match registration')
    model=data(client,'GetControllerType',expected={'ControllerType'});fw=data(client,'GetFirmwareInformation',expected={'FirmwareInformation'})
    if not isinstance(model,dict) or not str(model.get('Type','')).startswith('PTS-2'):raise ValueError('Controller is not PTS-2')
    return {'model':str(model['Type'])[:80],'firmware':json.dumps(pts2.redact(fw),separators=(',',':'))[:1000]}
def configured(d,k,maxid):
    if not isinstance(d,dict) or not isinstance(d.get(k),list):raise ValueError('Invalid equipment configuration')
    return sorted({x['Id'] for x in d[k] if isinstance(x,dict) and type(x.get('Id')) is int and 1<=x['Id']<=maxid})
MEAS=['ProductHeight','WaterHeight','Temperature','ProductVolume','WaterVolume','ProductUllage','ProductTCVolume','ProductDensity','ProductMass','TankFillingPercentage']
ALARMS=['CriticalHighProduct','HighProduct','LowProduct','CriticalLowProduct','HighWater','TankLeakage']
def collect(client,r,kind):
    ident=identity(client,r['device'])
    if kind=='test':return {'identity':ident}
    clock=data(client,'GetDateTime',expected={'DateTime'});end=datetime.fromisoformat(clock['DateTime'])
    if end.tzinfo is not None:raise ValueError('Expected controller-local clock')
    start=end-timedelta(hours=24)
    if kind=='auto' and r.get('cursor'):
        prev=datetime.fromisoformat(r['cursor'])
        if prev<=end:
            start=prev-timedelta(minutes=2);end=min(end,start+timedelta(hours=24))
    pc=data(client,'GetPumpsConfiguration',expected={'PumpsConfiguration'});pr=data(client,'GetProbesConfiguration',expected={'ProbesConfiguration'})
    grades=data(client,'GetFuelGradesConfiguration',expected={'FuelGradesConfiguration'});prices=data(client,'GetFuelGradesPrices',expected={'FuelGradesPrices'})
    pumps={k:{'Ids':[]} for k in ('IdleStatus','FillingStatus','EndOfTransactionStatus','OfflineStatus')}
    probes={'OnlineStatus':{'Ids':[],'Errors':[],'Measurements':[],**{a+'Alarms':[] for a in ALARMS}},'OfflineStatus':{'Ids':[]}}
    for n in configured(pc,'Pumps',120):
        typ,d=client.call('PumpGetStatus',{'Pump':n})
        names={'PumpIdleStatus':'IdleStatus','PumpFillingStatus':'FillingStatus','PumpEndOfTransactionStatus':'EndOfTransactionStatus','PumpOfflineStatus':'OfflineStatus'}
        if typ not in names or not isinstance(d,dict) or d.get('Pump')!=n:raise ValueError('Unexpected pump status or logical ID')
        g=pumps[names[typ]];g['Ids'].append(n)
        for key,field in [('NozzlesUp','NozzleUp'),('Nozzles','Nozzle'),('Transactions','Transaction'),('Volumes','Volume'),('Amounts','Amount'),('Prices','Price'),('FuelGradeNames','FuelGradeName'),('Tags','Tag')]:g.setdefault(key,[]).append(d.get(field))
    measurements=[]
    for n in configured(pr,'Probes',20):
        d=data(client,'ProbeGetMeasurements',{'Probe':n},expected={'ProbeMeasurements'})
        if not isinstance(d,dict) or d.get('Probe')!=n:raise ValueError('Unexpected probe logical ID')
        if d.get('Status')=='Offline':probes['OfflineStatus']['Ids'].append(n);continue
        if d.get('Status') not in ('OK','Error'):raise ValueError('Unknown probe status')
        g=probes['OnlineStatus'];g['Ids'].append(n)
        if d['Status']=='Error':g['Errors'].append(n)
        for a in ALARMS:
            if a in (d.get('Alarms') or []):g[a+'Alarms'].append(n)
        g['Measurements'].append([n]+[d.get(k) for k in MEAS])
        m={k:v for k,v in d.items() if k!='Probe'};m['Tank']=n;measurements.append(m)
    tx=data(client,'ReportGetPumpTransactions',{'Pump':0,'DateTimeStart':start.isoformat(timespec='seconds'),'DateTimeEnd':end.isoformat(timespec='seconds')},expected={'ReportPumpTransactions'})
    if not isinstance(tx,list) or len(tx)>50000 or any(not isinstance(x,dict) for x in tx):raise ValueError('Invalid or oversized controller transaction report')
    status={'DateTime':clock['DateTime'],'Pumps':pumps,'Probes':probes}
    return {'identity':ident,'snapshot':status,'measurements':measurements,'transactions':tx,'configuration':{'PumpsConfiguration':pc,'ProbesConfiguration':pr,'FuelGradesConfiguration':grades,'FuelGradesPrices':prices},'cursor':end.isoformat(timespec='seconds'),'start':start.isoformat(timespec='seconds')}
def log(c,device,kind,outcome,detail):
    c.execute('INSERT INTO pts_sync_history(device,kind,outcome,detail,created) VALUES(?,?,?,?,?)',(device,kind,outcome,detail[:500],pts2.now()))
def execute(conn,device,kind,client_factory=Client):
    device=pts2.identifier(device)
    with LOCK:
        if device in BUSY:raise ValueError('Controller sync already running')
        BUSY.add(device)
    try:
        with conn() as c:
            r=c.execute('SELECT q.*,p.active FROM pts_poll q JOIN pts_controllers p ON p.device=q.device WHERE q.device=?',(device,)).fetchone()
            if not r or not r['active']:raise ValueError('Save settings for an active controller first')
            r=dict(r)
        try:
            if kind=='auto' and not (r['auto'] and r['verified']):raise ValueError('Auto sync is not enabled and verified')
            client=client_factory(r);result=collect(client,r,kind)
            with conn() as c:
                c.execute('BEGIN IMMEDIATE')
                current=c.execute('SELECT q.*,p.active FROM pts_poll q JOIN pts_controllers p ON p.device=q.device WHERE q.device=?',(device,)).fetchone()
                if not current or not current['active'] or current['revision']!=r['revision']:raise ValueError('Settings changed during sync; retry')
                ident=result['identity'];now=pts2.now()
                c.execute('UPDATE pts_poll SET verified=1,model=?,firmware=?,last_test=?,last_error=NULL WHERE device=?',(ident['model'],ident['firmware'],now,device))
                if kind!='test':
                    controller=c.execute('SELECT * FROM pts_controllers WHERE device=?',(device,)).fetchone()
                    # Same logical transaction key as push. Report and upload can have different optional fields.
                    inserted=0
                    for t in result['transactions']:
                        safe=pts2.redact(t); key=pts2.digest([device,safe.get('Pump'),safe.get('Transaction'),safe.get('DateTime')])
                        prior=c.execute('SELECT payload FROM pts_transactions WHERE identity=?',(key,)).fetchone()
                        if prior:
                            p=json.loads(prior['payload'])
                            def differs(k):
                                if p.get(k) is None or safe.get(k) is None:return False
                                if k in ('Volume','Price','Amount','TotalVolume','TotalAmount'):return pts2.decimal_field(p[k])!=pts2.decimal_field(safe[k]) and float(p[k])!=float(safe[k])
                                return p[k]!=safe[k]
                            if any(differs(k) for k in ('Nozzle','Volume','Price','Amount','Tag','TotalVolume','TotalAmount')):c.execute('UPDATE pts_transactions SET conflict=1 WHERE identity=?',(key,))
                        else:pts2.normalize(c,controller,safe,now);inserted+=1
                    snapshot=pts2.canonical(pts2.redact(result['snapshot']))
                    c.execute('INSERT INTO status VALUES(?,?,?) ON CONFLICT(device) DO UPDATE SET payload=excluded.payload,received=excluded.received',(device,snapshot,now))
                    for m in result['measurements']:
                        safe=pts2.redact(m);h=pts2.digest([device,'poll-measurement',safe]);c.execute('INSERT OR IGNORE INTO uploads VALUES(?,?,?,?,?,?)',(h,device,'UploadTankMeasurement',0,pts2.canonical(safe),now))
                    c.execute('INSERT INTO pts_configuration VALUES(?,?,?) ON CONFLICT(device) DO UPDATE SET payload=excluded.payload,received=excluded.received',(device,pts2.canonical(pts2.redact(result['configuration'])),now))
                    c.execute('UPDATE pts_controllers SET last_seen=?,last_status=? WHERE device=?',(now,now,device))
                    c.execute('UPDATE pts_poll SET last_sync=?,cursor=? WHERE device=?',(now,result['cursor'],device))
                    detail=f"Read {len(result['transactions'])} transactions; {inserted} new; {len(result['measurements'])} probe readings"
                else:detail='Physical controller identity verified'
                log(c,device,kind,'Success',detail)
            return {'ok':True,'detail':detail,'identity':ident}
        except Exception as e:
            detail=str(e)[:300] if isinstance(e,ValueError) else 'Controller sync failed; check network and protocol configuration'
            with conn() as c:
                c.execute('UPDATE pts_poll SET last_error=? WHERE device=? AND revision=?',(detail,device,r['revision']));log(c,device,kind,'Failed',detail)
            raise ValueError(detail) from None
    finally:
        with LOCK:BUSY.discard(device)
def worker(conn):
    while True:
        time.sleep(60)
        try:
            with conn() as c: devices=[r[0] for r in c.execute('SELECT q.device FROM pts_poll q JOIN pts_controllers p ON p.device=q.device WHERE q.auto=1 AND q.verified=1 AND p.active=1')]
            for device in devices:
                try:execute(conn,device,'auto')
                except (ValueError,OSError):pass
        except Exception:pass
