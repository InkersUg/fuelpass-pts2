"""Read-only equipment monitoring, web alarm acknowledgements and upload reports."""
import json, csv, io, math
from datetime import date,datetime,timezone,timedelta
import pts2,operations,workflows
FEATURES={'alarms':'Alarm monitoring','equipment':'Equipment management','telemetry':'Operational reports'}
MANAGE={'Alarm monitoring','Equipment management'}
REPORT_TYPES={'levels':'UploadTankMeasurement','intake':'UploadInTankDelivery','alarms':'UploadAlertRecord','shifts':'UploadShift','payments':'UploadPayment'}
def init(c):
    c.executescript("""CREATE TABLE IF NOT EXISTS equipment_registry(device TEXT NOT NULL REFERENCES pts_controllers(device),kind TEXT NOT NULL,logical_id INTEGER NOT NULL,label TEXT NOT NULL,product TEXT,capacity TEXT,serial TEXT,notes TEXT,updated TEXT NOT NULL,actor TEXT NOT NULL,PRIMARY KEY(device,kind,logical_id));
CREATE TABLE IF NOT EXISTS alarm_ack(identity TEXT PRIMARY KEY,actor TEXT NOT NULL,acknowledged TEXT NOT NULL,note TEXT NOT NULL);""")
def now():return datetime.now(timezone.utc).isoformat(timespec='seconds')
def selectors(c):
    return {'stations':[dict(r) for r in c.execute('SELECT id,name FROM stations ORDER BY name')]}
def equipment(c,station=0):
    snap=operations.snapshots(c,station)
    regs={}
    for r in c.execute("""SELECT e.*,p.station,s.name station_name FROM equipment_registry e JOIN pts_controllers p ON p.device=e.device JOIN stations s ON s.id=p.station WHERE (?=0 OR p.station=?)""",(station,station)):
        x=dict(r);regs[(x['device'],x['kind'],x['logical_id'])]=x
    rows=[]
    for kind,items,k in [('pump',snap['pumps'],'pump'),('probe',snap['tanks'],'tank')]:
        for t in items:
            identity=(t['device'],kind,t[k]);r=regs.pop(identity,{})
            rows.append({**r,'device':t['device'],'kind':kind,'logical_id':t[k],'label':r.get('label') or kind.title()+' '+str(t[k]),'station_name':t['station_name'],'station':t['station'],'status':t['status'],'freshness':t['freshness'],'received':t['received'],'registered':bool(r),'product':r.get('product') or t.get('product'),'volume':t.get('ProductVolume'),'temperature':t.get('Temperature'),'fill':t.get('TankFillingPercentage')})
    for r in regs.values():rows.append({**r,'status':'No status received','freshness':'Unknown','registered':True,'volume':None,'temperature':None,'fill':None})
    return {**selectors(c),'controllers':[dict(r) for r in c.execute('SELECT device,label,station FROM pts_controllers WHERE (?=0 OR station=?) ORDER BY label',(station,station))],'equipment':sorted(rows,key=lambda r:(r['station_name'],r['device'],r['kind'],r['logical_id']))}
def save_equipment(c,b,actor):
    device=pts2.identifier(b.get('device'));kind=b.get('kind')
    if kind not in ('pump','probe'):raise ValueError('Select pump or probe')
    logical=pts2.integer(b.get('logical_id'),1,120 if kind=='pump' else 20)
    label=workflows.text(b,'label',100);product=workflows.text(b,'product',100,False);serial=workflows.text(b,'serial',100,False);notes=workflows.text(b,'notes',500,False)
    capacity=workflows.dec(b,'capacity',True) if kind=='probe' else None
    if capacity is not None and float(capacity)<=0:raise ValueError('Capacity must be positive')
    c.execute('BEGIN IMMEDIATE')
    if not c.execute('SELECT 1 FROM pts_controllers WHERE device=?',(device,)).fetchone():raise ValueError('Register PTS-2 controller first')
    c.execute("""INSERT INTO equipment_registry VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(device,kind,logical_id) DO UPDATE SET label=excluded.label,product=excluded.product,capacity=excluded.capacity,serial=excluded.serial,notes=excluded.notes,updated=excluded.updated,actor=excluded.actor""",(device,kind,logical,label,product,capacity,serial,notes,now(),actor))
    pts2.note(c,'Equipment registry',actor+': '+device+' '+kind+' '+str(logical))
    return {'ok':True}
def alarms(c,station=0):
    snap=operations.snapshots(c,station);rows=[]
    def append(device,station_name,kind,logical,code,severity,received,freshness,source,identity=None,detail=None):
        key=identity or pts2.digest([device,kind,logical,code,received])
        rows.append({'id':key,'device':device,'station_name':station_name,'equipment':kind+' '+str(logical) if logical is not None else kind,'code':code,'severity':severity,'received':received,'freshness':freshness,'source':source,'detail':detail})
    for t in snap['tanks']:
        if t['freshness']!='Current':continue
        for code in t['alarms']:
            append(t['device'],t['station_name'],'Probe',t['tank'],code,'Critical' if code.startswith('Critical') or code=='TankLeakage' else 'Warning',t['received'],'Current','Controller status')
        if t['status'] in ('Error','Offline'):append(t['device'],t['station_name'],'Probe',t['tank'],t['status'],'Warning',t['received'],'Current','Controller status')
    for p in snap['pumps']:
        if p['freshness']=='Current' and p['status'] in ('Offline','Conflicting status'):append(p['device'],p['station_name'],'Pump',p['pump'],p['status'],'Warning',p['received'],'Current','Controller status')
    for r in snap['controllers']:
        if r['connection'] in ('Stale','Unknown'):append(r['device'],r['station_name'],'Controller',None,'Communication '+r['connection'].lower(),'Advisory',r['heartbeat'],r['connection'],'Portal connectivity')
        if r['freshness']=='Current' and r['power_down'] is True:append(r['device'],r['station_name'],'Controller',None,'Power down detected','Warning',r['received'],'Current','Controller status')
    for r in c.execute("""SELECT u.hash,u.device,u.received,u.payload,s.name station_name FROM uploads u JOIN pts_controllers p ON p.device=u.device JOIN stations s ON s.id=p.station WHERE u.type='UploadAlertRecord' AND (?=0 OR p.station=?) ORDER BY u.received DESC,u.rowid DESC LIMIT 500""",(station,station)):
        d=operations.decode(r['payload'])
        append(r['device'],r['station_name'],'Controller alert',None,str(d.get('Alert') or d.get('Type') or d.get('Message') or 'Uploaded alert')[:160],'Reported',r['received'],'Historical','UploadAlertRecord',r['hash'],d)
    for r in rows:
        a=c.execute('SELECT actor,acknowledged,note FROM alarm_ack WHERE identity=?',(r['id'],)).fetchone()
        r['ack']=dict(a) if a else None
    return {**selectors(c),'alarms':rows,'generated':snap['generated']}
def acknowledge(c,b,actor):
    key=workflows.text(b,'id',64);note=workflows.text(b,'note',500,False)
    c.execute('BEGIN IMMEDIATE')
    if not any(r['id']==key for r in alarms(c)['alarms']):raise ValueError('Alarm snapshot changed; refresh the list')
    c.execute('INSERT OR IGNORE INTO alarm_ack VALUES(?,?,?,?)',(key,actor,now(),note))
    pts2.note(c,'Web alarm acknowledgement',actor+': '+key)
    return {'ok':True}
def telemetry(c,station,kind,start,end):
    if kind not in REPORT_TYPES:raise ValueError('Invalid report category')
    a=date.fromisoformat(start);b=date.fromisoformat(end)
    if b<a or (b-a).days>366:raise ValueError('Choose a date range up to 367 days')
    records=[]
    for r in c.execute("""SELECT u.hash,u.device,u.type,u.received,u.payload,s.name station_name FROM uploads u JOIN pts_controllers p ON p.device=u.device JOIN stations s ON s.id=p.station WHERE u.type=? AND (?=0 OR p.station=?) AND u.received>=? AND u.received<? ORDER BY u.received DESC,u.rowid DESC LIMIT 2001""",(REPORT_TYPES[kind],station,station,a.isoformat(),(b+timedelta(days=1)).isoformat())):
        x=dict(r);x['payload']=operations.decode(x['payload']);records.append(x)
    return {**selectors(c),'records':records[:2000],'truncated':len(records)>2000,'kind':kind,'start':start,'end':end}
def export(report):
    s=io.StringIO();w=csv.writer(s);w.writerow(['Station','Controller','Type','Received UTC','Payload JSON'])
    def safe(v):
        v=str(v);return "'"+v if v.startswith(('=','+','-','@','\t','\r')) else v
    for r in report['records']:w.writerow([safe(v) for v in (r['station_name'],r['device'],r['type'],r['received'],json.dumps(r['payload'],ensure_ascii=False))])
    return s.getvalue()
