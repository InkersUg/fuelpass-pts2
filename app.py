import os, json, sqlite3, hmac, hashlib, base64, secrets, uuid, csv, io, re
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit, parse_qs
import pts2, operations, polling, threading, access, workflows, monitoring
ROOT=Path(__file__).parent
DB=os.getenv('DB_PATH',str(ROOT/'fuelpass.db'))
ADMIN=os.getenv('ADMIN_USER','admin')
PASSWORD=os.getenv('ADMIN_PASSWORD','')
DEVICE_SECRET=os.getenv('PTS2_SECRET','')
DEVICE_ID=os.getenv('PTS2_ID','')
CURRENCY=os.getenv('CURRENCY','SAR')
TYPES={'UploadStatus','UploadPumpTransaction','UploadTankMeasurement','UploadInTankDelivery','UploadAlertRecord','UploadConfiguration','UploadPayment','UploadShift','UploadGpsRecord'}
def now(): return datetime.now(timezone.utc).isoformat(timespec='seconds')
class ClosingConnection(sqlite3.Connection):
    def __exit__(self,*args):
        try: return super().__exit__(*args)
        finally: self.close()
def conn():
    c=sqlite3.connect(DB,timeout=10,factory=ClosingConnection); c.row_factory=sqlite3.Row; c.execute('PRAGMA foreign_keys=ON'); c.execute('PRAGMA busy_timeout=10000'); return c
def init():
    Path(DB).parent.mkdir(parents=True,exist_ok=True)
    with conn() as c:
        c.execute('PRAGMA journal_mode=WAL')
        c.executescript('''CREATE TABLE IF NOT EXISTS customers(id INTEGER PRIMARY KEY,name TEXT NOT NULL,kind TEXT NOT NULL,balance INTEGER NOT NULL DEFAULT 0 CHECK(balance>=0));
CREATE TABLE IF NOT EXISTS vehicles(id INTEGER PRIMARY KEY,customer INTEGER REFERENCES customers(id),plate TEXT UNIQUE NOT NULL,tag TEXT UNIQUE NOT NULL,product TEXT NOT NULL, daily_limit INTEGER NOT NULL CHECK(daily_limit>0),active INTEGER NOT NULL DEFAULT 1);
CREATE TABLE IF NOT EXISTS stations(id INTEGER PRIMARY KEY,name TEXT NOT NULL,device TEXT UNIQUE NOT NULL);
CREATE TABLE IF NOT EXISTS sales(id TEXT PRIMARY KEY,vehicle INTEGER REFERENCES vehicles(id),station INTEGER REFERENCES stations(id),pump INTEGER,nozzle INTEGER,product TEXT,litres TEXT,amount INTEGER,created TEXT,mode TEXT);
CREATE TABLE IF NOT EXISTS ledger(id TEXT PRIMARY KEY,customer INTEGER REFERENCES customers(id),amount INTEGER,reason TEXT,created TEXT);
CREATE TABLE IF NOT EXISTS audit(id INTEGER PRIMARY KEY,action TEXT,detail TEXT,created TEXT);
CREATE TABLE IF NOT EXISTS uploads(hash TEXT PRIMARY KEY,device TEXT,type TEXT,packet INTEGER,payload TEXT,received TEXT);
CREATE TABLE IF NOT EXISTS status(device TEXT PRIMARY KEY,payload TEXT,received TEXT);''')
        pts2.init(c)
        polling.init(c)
        access.init(c)
        workflows.init(c)
        monitoring.init(c)
def rows(c,q,args=()): return [dict(r) for r in c.execute(q,args)]
def money(v):
    try: d=Decimal(str(v)); assert d.is_finite() and d>0 and d<=10000000 and d==d.quantize(Decimal('.01')); return int(d*100)
    except (InvalidOperation,AssertionError,ValueError): raise ValueError('Enter a positive amount with up to two decimal places')
def field(b,k,maxlen=100):
    s=b.get(k); 
    if not isinstance(s,str) or not s.strip() or len(s)>maxlen: raise ValueError('Invalid '+k)
    return s.strip()
def audit(c,a,d): c.execute('INSERT INTO audit(action,detail,created) VALUES(?,?,?)',(a,d,now()))
def state(c):
    return {**pts2.state(c),**polling.state(c),'currency':CURRENCY,'customers':rows(c,'SELECT * FROM customers ORDER BY id DESC'),'vehicles':rows(c,'SELECT v.*,c.name customer_name FROM vehicles v JOIN customers c ON v.customer=c.id ORDER BY v.id DESC'),'stations':rows(c,'SELECT * FROM stations ORDER BY id DESC'),'sales':rows(c,'SELECT s.*,v.plate,st.name station_name FROM sales s JOIN vehicles v ON s.vehicle=v.id JOIN stations st ON s.station=st.id ORDER BY created DESC LIMIT 500'),'ledger':rows(c,'SELECT l.*,c.name FROM ledger l JOIN customers c ON l.customer=c.id ORDER BY created DESC LIMIT 500'),'audit':rows(c,'SELECT * FROM audit ORDER BY id DESC LIMIT 100'),'uploads':rows(c,'SELECT device,type,packet,received,payload FROM uploads ORDER BY received DESC LIMIT 100'),'status':rows(c,'SELECT * FROM status'),'receiver_enabled':bool(c.execute('SELECT 1 FROM pts_controllers WHERE active=1 LIMIT 1').fetchone())}
def act(c,action,b):
    c.execute('BEGIN IMMEDIATE')
    if action=='customer':
        name=field(b,'name'); kind=field(b,'kind');
        if kind not in ('Corporate','Individual','Government'): raise ValueError('Invalid account type')
        c.execute('INSERT INTO customers(name,kind) VALUES(?,?)',(name,kind)); audit(c,'Customer created',name)
    elif action=='vehicle':
        plate=field(b,'plate').upper(); tag=field(b,'tag').upper(); product=field(b,'product'); customer=int(b['customer']); limit=money(b['daily_limit'])
        if product not in ('Diesel','Petrol 91','Petrol 95'): raise ValueError('Invalid product')
        c.execute('INSERT INTO vehicles(customer,plate,tag,product,daily_limit) VALUES(?,?,?,?,?)',(customer,plate,tag,product,limit)); audit(c,'Vehicle registered',plate)
    elif action=='toggle':
        v=int(b['id']); c.execute('UPDATE vehicles SET active=1-active WHERE id=?',(v,)); audit(c,'Vehicle status changed',str(v))
    elif action=='station':
        name=field(b,'name'); device=field(b,'device'); c.execute('INSERT INTO stations(name,device) VALUES(?,?)',(name,device)); audit(c,'PTS-2 station registered',name)
    elif action=='credit':
        cid=int(b['customer']); amount=money(b['amount']); reason=field(b,'reason');
        if not c.execute('UPDATE customers SET balance=balance+? WHERE id=?',(amount,cid)).rowcount: raise ValueError('Unknown customer')
        c.execute('INSERT INTO ledger VALUES(?,?,?,?,?)',(uuid.uuid4().hex,cid,amount,'Manual demo credit: '+reason,now())); audit(c,'Demo credit recorded',str(cid))
    elif action=='simulate':
        request=field(b,'request',64); amount=money(b['amount']); tag=field(b,'tag').upper(); station=int(b['station']); pump=int(b['pump']); nozzle=int(b['nozzle']); product=field(b,'product');
        if not re.fullmatch('[a-f0-9-]{36}',request): raise ValueError('Invalid request ID')
        if c.execute('SELECT 1 FROM sales WHERE id=?',(request,)).fetchone(): return
        if not 1<=pump<=64 or not 1<=nozzle<=6: raise ValueError('Invalid pump/nozzle')
        v=c.execute('SELECT v.*,c.balance FROM vehicles v JOIN customers c ON c.id=v.customer WHERE tag=?',(tag,)).fetchone()
        if not v or not v['active']: raise ValueError('Unknown or blocked RFID tag')
        if product!=v['product']: raise ValueError('Fuel product not authorised')
        if not c.execute('SELECT 1 FROM stations WHERE id=?',(station,)).fetchone(): raise ValueError('Unknown station')
        spent=c.execute('SELECT COALESCE(SUM(amount),0) FROM sales WHERE vehicle=? AND substr(created,1,10)=?',(v['id'],now()[:10])).fetchone()[0]
        if spent+amount>v['daily_limit']: raise ValueError('Daily fuel limit exceeded')
        if amount>v['balance']: raise ValueError('Insufficient demo wallet balance')
        price={'Diesel':Decimal('1.79'),'Petrol 91':Decimal('2.18'),'Petrol 95':Decimal('2.33')}[product]
        litres=str((Decimal(amount)/100/price).quantize(Decimal('.001')))
        c.execute('UPDATE customers SET balance=balance-? WHERE id=?',(amount,v['customer']))
        c.execute('INSERT INTO sales VALUES(?,?,?,?,?,?,?,?,?,?)',(request,v['id'],station,pump,nozzle,product,litres,amount,now(),'SIMULATED'))
        c.execute('INSERT INTO ledger VALUES(?,?,?,?,?)',(uuid.uuid4().hex,v['customer'],-amount,'Simulated sale '+request,now())); audit(c,'Simulated fuel transaction',request)
    else: raise ValueError('Unknown operation')
def ingest(c,b):
    if b.get('Protocol')!='jsonPTS' or b.get('PtsId')!=DEVICE_ID or not DEVICE_ID: raise ValueError('Unknown PTS-2 device or protocol')
    packets=b.get('Packets');
    if not isinstance(packets,list) or not 1<=len(packets)<=100: raise ValueError('Invalid packets')
    out=[]; c.execute('BEGIN IMMEDIATE')
    for p in packets:
        if not isinstance(p,dict): raise ValueError('Invalid packet')
        pid=p.get('Id'); typ=p.get('Type'); data=p.get('Data')
        if type(pid) is not int or not 1<=pid<=65535 or typ not in TYPES or not isinstance(data,dict): raise ValueError('Unsupported or malformed upload')
        raw=json.dumps(data,sort_keys=True,separators=(',',':'),allow_nan=False)
        digest=hashlib.sha256(json.dumps([DEVICE_ID,typ,pid,raw]).encode()).hexdigest()
        c.execute('INSERT OR IGNORE INTO uploads VALUES(?,?,?,?,?,?)',(digest,DEVICE_ID,typ,pid,raw,now()))
        if typ=='UploadStatus': c.execute('INSERT INTO status VALUES(?,?,?) ON CONFLICT(device) DO UPDATE SET payload=excluded.payload,received=excluded.received',(DEVICE_ID,raw,now()))
        out.append({'Id':pid,'Type':typ,'Message':'OK'})
    return {'Protocol':'jsonPTS','Packets':out}
class Handler(BaseHTTPRequestHandler):
    def log_message(self,fmt,*args): print(self.address_string(),fmt%args,flush=True)
    def reply(self,status,body,content_type='application/json',headers=None):
        if isinstance(body,(dict,list)): body=json.dumps(body).encode()
        elif isinstance(body,str): body=body.encode()
        self.send_response(status); self.send_header('Content-Type',content_type); self.send_header('Content-Length',str(len(body))); self.send_header('Cache-Control','no-store'); self.send_header('X-Content-Type-Options','nosniff'); self.send_header('X-Frame-Options','DENY'); self.send_header('Referrer-Policy','no-referrer'); self.send_header('Content-Security-Policy',"default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'")
        for k,v in (headers or {}).items(): self.send_header(k,v)
        self.end_headers(); self.wfile.write(body)
    def auth(self,user,password):
        expected='Basic '+base64.b64encode((user+':'+password).encode()).decode()
        return bool(password) and hmac.compare_digest(self.headers.get('Authorization',''),expected)
    def principal(self):
        with conn() as c:p=access.session(c,self.headers,ADMIN)
        if not p and self.headers.get('X-FuelPass-UI')!='1' and self.auth(ADMIN,PASSWORD):
            p=access.principal(ADMIN,'Administrator',True)
        return p
    def require_user(self):
        try:p=self.principal()
        except sqlite3.Error:self.reply(503,{'error':'Database unavailable'});return None
        if not p:self.reply(401,{'error':'Sign in required'})
        return p
    def require_feature(self,p,feature,manage=False):
        if access.permitted(p,feature,manage):return True
        self.reply(403,{'error':'You do not have permission for this feature'});return False
    def require_admin(self,p):
        if p['admin']:return True
        self.reply(403,{'error':'Administrator access required'});return False
    def do_HEAD(self):
        path=urlsplit(self.path).path
        public=path in ('/health','/','/style.css','/app.js')
        allowed=public or bool(self.principal())
        self.send_response(200 if allowed else 401)
        if not allowed:self.send_header('WWW-Authenticate','Basic realm="FuelPass", charset="UTF-8"')
        self.send_header('Content-Length','0');self.end_headers()
    def do_GET(self):
        path=urlsplit(self.path).path
        if path=='/health':
            try:
                with conn() as c:c.execute('SELECT 1 FROM pts_controllers LIMIT 1').fetchone()
            except sqlite3.Error:return self.reply(503,{'status':'database unavailable'})
            return self.reply(200,{'status':'ok','controller':'PTS-2','live_control':False,'sync_version':8})
        assets={'/':('index.html','text/html; charset=utf-8'),'/style.css':('style.css','text/css'),'/app.js':('app.js','text/javascript')}
        if path in assets:
            f,t=assets[path];return self.reply(200,(ROOT/f).read_bytes(),t)
        p=self.require_user()
        if not p:return
        if path=='/api/me':return self.reply(200,p)
        if path in ('/api/monitor/alarms','/api/monitor/equipment','/api/monitor/telemetry','/api/monitor/telemetry.csv'):
            key=path.rsplit('/',1)[1].split('.')[0]
            if not self.require_feature(p,monitoring.FEATURES[key]):return
            try:
                params=parse_qs(urlsplit(self.path).query);station=int(params.get('station',['0'])[0])
                if station<0:raise ValueError('Invalid station')
                today=datetime.now(timezone.utc).date().isoformat()
                with conn() as c:
                    if key=='alarms':result=monitoring.alarms(c,station)
                    elif key=='equipment':result=monitoring.equipment(c,station)
                    else:result=monitoring.telemetry(c,station,params.get('kind',['levels'])[0],params.get('start',[today])[0],params.get('end',[today])[0])
                if path.endswith('.csv'):return self.reply(200,monitoring.export(result),'text/csv',{'Content-Disposition':'attachment; filename="pts2-operational-report.csv"'})
                return self.reply(200,result)
            except (ValueError,OverflowError):return self.reply(400,{'error':'Invalid station or report parameters'})
            except sqlite3.Error:return self.reply(503,{'error':'Database unavailable'})
        if path.startswith('/api/workflow/'):
            key=path.rsplit('/',1)[1];export=key.endswith('.csv');kind=key[:-4] if export else key
            if kind not in workflows.FEATURES:return self.reply(404,{'error':'Unknown workflow'})
            if not self.require_feature(p,workflows.FEATURES[kind]):return
            try:
                with conn() as c:
                    if export:return self.reply(200,workflows.csv_export(c,kind),'text/csv',{'Content-Disposition':'attachment; filename="'+kind+'.csv"'})
                    return self.reply(200,workflows.state(c,kind))
            except sqlite3.Error:return self.reply(503,{'error':'Database unavailable'})
        if path=='/api/users':
            if not self.require_admin(p):return
            with conn() as c:return self.reply(200,{'users':access.users(c),'features':access.FEATURES,'manage_features':sorted(access.MANAGE)})
        if path in ('/api/operations','/api/analytics','/api/analytics.csv'):
            try:
                params=parse_qs(urlsplit(self.path).query); station=int(params.get('station',['0'])[0])
                if station<0: raise ValueError('Invalid station')
                if path=='/api/operations':
                    feature='Tank monitoring' if params.get('view',['forecourt'])[0]=='tanks' else 'Live forecourt'
                    if not self.require_feature(p,feature):return
                elif not self.require_feature(p,'Reports & analytics'):return
                with conn() as c:
                    if path=='/api/operations':
                        result=operations.snapshots(c,station)
                        if not p['admin']:
                            if feature=='Tank monitoring':
                                result['pumps']=[];result['controllers']=[]
                            else:
                                result['tanks']=[];result['measurements']=[]
                    else:result=operations.reports(c,station,params.get('period',['daily'])[0],params.get('date',[datetime.now(timezone.utc).date().isoformat()])[0])
                if path.endswith('.csv'):return self.reply(200,operations.csv_report(result),'text/csv',{'Content-Disposition':'attachment; filename="fuelpass-analytics.csv"'})
                return self.reply(200,result)
            except (ValueError,OverflowError):return self.reply(400,{'error':'Invalid station, date or report period'})
            except sqlite3.Error:return self.reply(503,{'error':'Database unavailable'})
        if path=='/api/state':
            try:
                with conn() as c:return self.reply(200,access.filter_state(state(c),p))
            except sqlite3.Error:return self.reply(503,{'error':'Database unavailable'})
        if path=='/api/controller-report.csv':
            if not self.require_feature(p,'Controller transactions'):return
            with conn() as c: data=pts2.state(c)['controller_transactions']
            s=io.StringIO(); keys=['device','station_name','pump','nozzle','transaction_no','ended','tag','product','volume','price','amount','conflict','received']; w=csv.DictWriter(s,fieldnames=keys,extrasaction='ignore'); w.writeheader()
            for record in data:
                w.writerow({k: ("'"+v if isinstance(v,str) and v.startswith(('=','+','-','@','\t','\r')) else v) for k,v in record.items()})
            return self.reply(200,s.getvalue(),'text/csv',{'Content-Disposition':'attachment; filename="controller-transactions.csv"'})
        if path=='/api/report.csv':
            if not self.require_feature(p,'Transactions'):return
            with conn() as c: data=rows(c,'SELECT * FROM sales ORDER BY created DESC')
            s=io.StringIO(); keys=['id','vehicle','station','pump','nozzle','product','litres','amount','created','mode']; w=csv.DictWriter(s,fieldnames=keys);w.writeheader();w.writerows(data);return self.reply(200,s.getvalue(),'text/csv',{'Content-Disposition':'attachment; filename="simulated-sales.csv"'})
        self.reply(404,{'error':'Not found'})
    def do_POST(self):
        path=urlsplit(self.path).path; device=path=='/jsonPTS'
        p=None
        if not device and path!='/api/login':
            p=self.require_user()
            if not p:return
        try:
            if self.headers.get_content_type()!='application/json': raise ValueError('JSON required')
            n=int(self.headers.get('Content-Length','0'))
            if not 0<n<=1024*1024: raise ValueError('Invalid request length')
            raw=self.rfile.read(n); b=json.loads(raw,parse_constant=lambda x: (_ for _ in ()).throw(ValueError('Non-finite JSON number')));
            if not isinstance(b,dict): raise ValueError('JSON object required')
            if not device and self.headers.get('X-FuelPass-Request')!='1': raise ValueError('Missing request header')
            if path=='/api/login':
                if not access.limit(b.get('username')):return self.reply(429,{'error':'Too many sign-in attempts; try again in a minute'})
                with conn() as c:
                    user=access.check(c,b.get('username'),b.get('password'),ADMIN,PASSWORD)
                    if user:
                        access.logout(c,self.headers)
                        token=access.start(c,user)
                if not user:return self.reply(401,{'error':'Incorrect username or password'})
                return self.reply(200,{'user':user},headers={'Set-Cookie':access.cookie(token)})
            if path=='/api/logout':
                with conn() as c:access.logout(c,self.headers)
                return self.reply(200,{'ok':True},headers={'Set-Cookie':access.cookie('',True)})
            if not device:
                operation=path[5:] if path.startswith('/api/') else ''
                if operation in ('user_create','user_update','user_toggle','user_password'):
                    if not self.require_admin(p):return
                    with conn() as c:result=access.change(c,operation,b,ADMIN)
                    return self.reply(200,result)
                feature=access.POST_FEATURE.get(operation)
                if not feature:return self.reply(404,{'error':'Unknown operation'})
                if not self.require_feature(p,feature,True):return
            if path in ('/api/poll_test','/api/poll_sync'):
                result=polling.execute(conn,b.get('device'),'test' if path.endswith('_test') else 'manual')
                return self.reply(200,result)
            with conn() as c:
                if path=='/api/equipment_save':result=monitoring.save_equipment(c,b,p['username'])
                elif path=='/api/alarm_ack':result=monitoring.acknowledge(c,b,p['username'])
                elif path.startswith('/api/workflow_'):result=workflows.action(c,path[len('/api/workflow_'):],b,p['username'])
                elif path=='/api/poll_save': result=polling.save(c,b)
                elif device: result,sig=pts2.ingest(c,b,self.headers,raw)
                elif path.startswith('/api/controller_'): result=pts2.act(c,path[5:],b)
                elif path.startswith('/api/'): act(c,path[5:],b);result={'ok':True}
                else: return self.reply(404,{'error':'Not found'})
            self.reply(200,result,headers={'X-Data-Signature':sig} if device else None)
        except PermissionError: self.reply(401,{'error':'Device authentication failed'},headers={'WWW-Authenticate':'Basic realm="PTS-2"'})
        except (ValueError,KeyError,TypeError,sqlite3.IntegrityError,OverflowError) as e: self.reply(400,{'error':str(e) if not isinstance(e,sqlite3.IntegrityError) else 'Duplicate or invalid record'})
        except sqlite3.Error: self.reply(503,{'error':'Database unavailable'})
if __name__=='__main__':
    if len(PASSWORD)<12: raise SystemExit('Set ADMIN_PASSWORD to at least 12 characters')
    if DEVICE_SECRET and len(DEVICE_SECRET)<24: raise SystemExit('PTS2_SECRET must be at least 24 characters')
    init(); threading.Thread(target=polling.worker,args=(conn,),daemon=True).start(); ThreadingHTTPServer(('0.0.0.0',int(os.getenv('PORT','8000'))),Handler).serve_forever()
