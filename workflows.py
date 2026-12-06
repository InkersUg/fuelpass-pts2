"""Station and fleet workflows. All entries are manually recorded, not hardware commands."""
import json, re, csv, io
from decimal import Decimal, InvalidOperation
from datetime import date,datetime,timezone,timedelta
FEATURES={'deliveries':'Fuel deliveries','shifts':'Shift management','tickets':'Support tickets','maintenance':'Fleet maintenance','compliance':'Fleet compliance','variance':'Stock reconciliation'}
TRANSITIONS={'deliveries':{'Ordered':['In transit','Cancelled'],'In transit':['Received','Cancelled']},'shifts':{'Open':['Closed']},'tickets':{'Open':['In progress','Resolved'],'In progress':['Resolved'],'Resolved':['Closed','In progress']},'maintenance':{'Scheduled':['In progress','Completed','Cancelled'],'In progress':['Completed','Cancelled']},'compliance':{'Recorded':['Archived']},'variance':{'Pending':['Reviewed']}}
INITIAL={'deliveries':'Ordered','shifts':'Open','tickets':'Open','maintenance':'Scheduled','compliance':'Recorded','variance':'Pending'}
def now():return datetime.now(timezone.utc).isoformat(timespec='seconds')
def init(c):
    c.executescript("""CREATE TABLE IF NOT EXISTS workflow_records(id INTEGER PRIMARY KEY,kind TEXT NOT NULL,station INTEGER REFERENCES stations(id),vehicle INTEGER REFERENCES vehicles(id),reference TEXT NOT NULL,status TEXT NOT NULL,payload TEXT NOT NULL,created TEXT NOT NULL,updated TEXT NOT NULL,actor TEXT NOT NULL,UNIQUE(kind,reference));
CREATE INDEX IF NOT EXISTS workflow_kind ON workflow_records(kind,updated);
CREATE TABLE IF NOT EXISTS workflow_events(id INTEGER PRIMARY KEY,record INTEGER NOT NULL REFERENCES workflow_records(id),actor TEXT NOT NULL,action TEXT NOT NULL,detail TEXT NOT NULL,created TEXT NOT NULL);""")
def text(b,k,n=160,required=True):
    v=b.get(k,'')
    if not isinstance(v,str) or len(v)>n or (required and not v.strip()):raise ValueError('Invalid '+k.replace('_',' '))
    return v.strip()
def dec(b,k,optional=False):
    v=b.get(k)
    if optional and v in (None,''):return None
    try:
        d=Decimal(str(v))
        if not d.is_finite() or not 0<=d<=Decimal('1000000000000') or d!=d.quantize(Decimal('.001')):raise ValueError()
        return format(d,'f')
    except (ValueError,InvalidOperation):raise ValueError('Invalid '+k.replace('_',' ')+' (nonnegative, max 3 decimals)')
def day(b,k):
    v=text(b,k,10);return date.fromisoformat(v).isoformat()
def key(c,table,v):
    if not re.fullmatch(r'[1-9][0-9]{0,9}',str(v)):raise ValueError('Select an existing '+table[:-1])
    i=int(v)
    if not c.execute('SELECT 1 FROM '+table+' WHERE id=?',(i,)).fetchone():raise ValueError('Unknown '+table[:-1])
    return i
def choose(b,k,options):
    v=text(b,k)
    if v not in options:raise ValueError('Invalid '+k)
    return v
def payload_create(kind,b):
    if kind=='deliveries':
        p={k:text(b,k,160,k in ('supplier','product','tank')) for k in ('supplier','product','tank','depot','truck','driver','po','invoice')}
        p['ordered']=dec(b,'ordered')
        if Decimal(p['ordered'])<=0:raise ValueError('Ordered volume must be positive')
        return p
    if kind=='shifts':return {'shift':choose(b,'shift',['Morning','Evening','Night','Other']),'attendant':text(b,'attendant'),'opening_cash':dec(b,'opening_cash'),'opened':now()}
    if kind=='tickets':return {'title':text(b,'title'),'description':text(b,'description',2000),'priority':choose(b,'priority',['Low','Normal','High','Critical']),'category':choose(b,'category',['PTS-2','Pump','Tank','Network','Software','Other']),'assignee':text(b,'assignee',160,False)}
    if kind=='maintenance':return {'task':text(b,'task'),'due':day(b,'due'),'odometer_due':dec(b,'odometer_due',True),'notes':text(b,'notes',1000,False)}
    if kind=='compliance':
        p={'document':choose(b,'document',['Insurance','Registration','Inspection','Permit','Other']),'issued':day(b,'issued'),'expires':day(b,'expires'),'issuer':text(b,'issuer',160,False)}
        if p['expires']<p['issued']:raise ValueError('Expiry precedes issue date')
        return p
    if kind=='variance':
        p={'tank':text(b,'tank'),'product':text(b,'product'),'date':day(b,'date'),**{k:dec(b,k) for k in ('opening','deliveries','dispensed','closing')},'notes':text(b,'notes',1000,False)}
        expected=Decimal(p['opening'])+Decimal(p['deliveries'])-Decimal(p['dispensed'])
        if expected<0:raise ValueError('Expected stock is negative; check input values')
        p['expected']=format(expected,'f');p['variance']=format(Decimal(p['closing'])-expected,'f')
        return p
    raise ValueError('Unknown workflow')
def action(c,kind,b,actor):
    if kind not in FEATURES:raise ValueError('Unknown workflow')
    c.execute('BEGIN IMMEDIATE');op=b.get('operation');stamp=now()
    if op=='create':
        station=key(c,'stations',b.get('station')) if kind in ('deliveries','shifts','tickets','variance') else None
        vehicle=key(c,'vehicles',b.get('vehicle')) if kind in ('maintenance','compliance') else None
        ref=text(b,'reference',80);p=payload_create(kind,b)
        if kind=='shifts' and c.execute("SELECT 1 FROM workflow_records WHERE kind='shifts' AND station=? AND status='Open'",(station,)).fetchone():raise ValueError('Close the existing station shift first')
        rid=c.execute('INSERT INTO workflow_records(kind,station,vehicle,reference,status,payload,created,updated,actor) VALUES(?,?,?,?,?,?,?,?,?)',(kind,station,vehicle,ref,INITIAL[kind],json.dumps(p),stamp,stamp,actor)).lastrowid
        detail='Created '+ref
    elif op=='transition':
        rid=key(c,'workflow_records',b.get('id'));r=c.execute('SELECT * FROM workflow_records WHERE id=? AND kind=?',(rid,kind)).fetchone()
        if not r:raise ValueError('Record does not belong to selected workflow')
        target=choose(b,'status',TRANSITIONS[kind].get(r['status'],[]));p=json.loads(r['payload'])
        if kind=='deliveries' and target=='Received':
            p['received']=dec(b,'received');p['before']=dec(b,'before',True);p['after']=dec(b,'after',True);p['grn']=text(b,'grn',80,False)
            p['order_variance']=format(Decimal(p['received'])-Decimal(p['ordered']),'f')
            if p['before'] is not None and p['after'] is not None:
                p['observed_change']=format(Decimal(p['after'])-Decimal(p['before']),'f')
        if kind=='shifts' and target=='Closed':
            p['cash_handover']=dec(b,'cash_handover');p['expected_cash']=dec(b,'expected_cash');p['cash_variance']=format(Decimal(p['cash_handover'])-Decimal(p['expected_cash']),'f');p['closed']=stamp
        if kind=='maintenance' and target=='Completed':p['completed']=stamp
        p['last_note']=text(b,'note',1000,False)
        c.execute('UPDATE workflow_records SET status=?,payload=?,updated=?,actor=? WHERE id=?',(target,json.dumps(p),stamp,actor,rid))
        detail=r['status']+' → '+target
    else:raise ValueError('Unknown workflow operation')
    c.execute('INSERT INTO workflow_events(record,actor,action,detail,created) VALUES(?,?,?,?,?)',(rid,actor,op,detail,stamp))
    c.execute('INSERT INTO audit(action,detail,created) VALUES(?,?,?)',(FEATURES[kind],actor+': '+detail,stamp))
    return {'ok':True,'id':rid}
def records(c,kind):
    if kind not in FEATURES:raise ValueError('Unknown workflow')
    result=[]
    for r in c.execute('SELECT w.*,s.name station_name,v.plate vehicle_plate FROM workflow_records w LEFT JOIN stations s ON w.station=s.id LEFT JOIN vehicles v ON w.vehicle=v.id WHERE kind=? ORDER BY updated DESC,id DESC LIMIT 1000',(kind,)):
        x=dict(r);x['payload']=json.loads(x['payload']);x['next']=TRANSITIONS[kind].get(x['status'],[])
        if kind in ('maintenance','compliance') and x['status'] not in ('Completed','Cancelled','Archived'):
            deadline=date.fromisoformat(x['payload']['due' if kind=='maintenance' else 'expires']);delta=(deadline-datetime.now(timezone.utc).date()).days
            x['advisory']='Overdue' if delta<0 else 'Due soon' if delta<=(14 if kind=='maintenance' else 30) else 'Upcoming'
        result.append(x)
    return result
def state(c,kind):
    r=records(c,kind)
    return {'records':r,'stations':[dict(x) for x in c.execute('SELECT id,name FROM stations ORDER BY name')],'vehicles':[dict(x) for x in c.execute('SELECT id,plate FROM vehicles ORDER BY plate')] if kind in ('maintenance','compliance') else []}
def csv_export(c,kind):
    s=io.StringIO();w=csv.writer(s);w.writerow(['Reference','Station','Vehicle','Status','Created UTC','Updated UTC','Actor','Details JSON'])
    def safe(x):
        v=str(x or '');return "'"+v if v.startswith(('=','+','-','@','\t','\r')) else v
    for r in records(c,kind):w.writerow([safe(x) for x in (r['reference'],r['station_name'],r['vehicle_plate'],r['status'],r['created'],r['updated'],r['actor'],json.dumps(r['payload'],ensure_ascii=False))])
    return s.getvalue()
