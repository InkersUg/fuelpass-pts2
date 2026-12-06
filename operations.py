"""Read-only PTS-2 operational views and calendar reports."""
import json, csv, io, math
from datetime import datetime, date, timezone, timedelta
from decimal import Decimal, InvalidOperation
from collections import defaultdict
from zoneinfo import ZoneInfo
FIELDS=['ProductHeight','WaterHeight','Temperature','ProductVolume','WaterVolume','ProductUllage','ProductTCVolume','ProductDensity','ProductMass','TankFillingPercentage']
ALARMS=['CriticalHighProduct','HighProduct','LowProduct','CriticalLowProduct','HighWater','TankLeakage']
def obj(x): return x if isinstance(x,dict) else {}
def arr(x): return x if isinstance(x,list) else []
def num(x):
    try:return x if type(x) in (int,float) and math.isfinite(x) else None
    except OverflowError:return None
def ids(x,maximum): return [v for v in arr(x) if type(v) is int and 1<=v<=maximum]
def at(x,i): return x[i] if isinstance(x,list) and i<len(x) else None
def stamp(s):
    try: return datetime.fromisoformat(s)
    except (ValueError,TypeError): return None
def freshness(received,period,active,now):
    if not active:return 'Disabled'
    t=stamp(received)
    if not t or not t.tzinfo:return 'Unknown'
    return 'Current' if 0 <= (now-t).total_seconds() <= max(3*period,60) else 'Stale'
def decode(s):
    try:return obj(json.loads(s))
    except (ValueError,TypeError):return {}
def snapshots(c,station=0,now=None):
    now=now or datetime.now(timezone.utc)
    q='''SELECT p.device,p.label,p.station,p.zone,p.period,p.active,p.last_seen,p.firmware,p.configuration,s.name station_name,st.payload,st.received,COALESCE(q.auto,0) auto_poll FROM pts_controllers p JOIN stations s ON s.id=p.station LEFT JOIN status st ON st.device=p.device LEFT JOIN pts_poll q ON q.device=p.device WHERE (?=0 OR p.station=?) ORDER BY s.name,p.device'''
    controllers=[]; pumps=[]; tanks=[]
    for r in c.execute(q,(station,station)):
        period=max(r['period'],60) if r['auto_poll'] else r['period']
        d=decode(r['payload']); common={'device':r['device'],'station':r['station'],'station_name':r['station_name'],'controller':r['label'],'received':r['received'],'local_time':d.get('DateTime'),'freshness':freshness(r['received'],period,r['active'],now)}
        controllers.append({**common,'heartbeat':r['last_seen'],'connection':freshness(r['last_seen'],period,r['active'],now),'firmware':r['firmware'],'configuration':r['configuration'],'cpu_temperature':num(d.get('CpuTemperature')),'power_down':d.get('PowerDownDetected'),'battery':num(d.get('BatteryVoltage'))})
        found={}
        for key,status in [('IdleStatus','Idle'),('FillingStatus','Dispensing'),('EndOfTransactionStatus','Transaction ended'),('OfflineStatus','Offline')]:
            group=obj(obj(d.get('Pumps')).get(key))
            for i,pid in enumerate(arr(group.get('Ids'))):
                if not ids([pid],120):continue
                row={**common,'pump':pid,'status':status,'nozzle':at(group.get('NozzlesUp') if key=='IdleStatus' else group.get('Nozzles'),i),'transaction':at(group.get('Transactions'),i),'volume':num(at(group.get('Volumes'),i)),'amount':num(at(group.get('Amounts'),i)),'price':num(at(group.get('Prices'),i)),'product':at(group.get('FuelGradeNames'),i),'tag':at(group.get('Tags'),i)}
                if pid in found:row['status']='Conflicting status'
                found[pid]=row
        pumps.extend(found.values())
        probes=obj(d.get('Probes')); online=obj(probes.get('OnlineStatus')); offline=set(ids(obj(probes.get('OfflineStatus')).get('Ids'),20)); errors=set(ids(online.get('Errors'),20))
        measurements={m[0]:m for m in arr(online.get('Measurements')) if isinstance(m,list) and m and ids([m[0]],20)}
        for tank in sorted(set(ids(online.get('Ids'),20))|offline|errors|set(measurements)):
            values={k:num(at(measurements.get(tank,[]),i+1)) for i,k in enumerate(FIELDS)}
            alarms=[a for a in ALARMS if tank in ids(online.get(a+'Alarms'),20)]
            status='Offline' if tank in offline else 'Error' if tank in errors else 'Online' if tank in ids(online.get('Ids'),20) else 'Unknown'
            tanks.append({**common,'tank':tank,'status':status,'alarms':alarms,'source':'Status snapshot','product':None,**values})
    # Historical upload is displayed separately, never promoted to live status.
    history=[]
    q2="""SELECT u.device,u.payload,u.received,s.name station_name,p.label controller,p.station FROM uploads u JOIN pts_controllers p ON p.device=u.device JOIN stations s ON s.id=p.station WHERE u.type='UploadTankMeasurement' AND (?=0 OR p.station=?) ORDER BY u.received DESC,u.rowid DESC LIMIT 200"""
    for r in c.execute(q2,(station,station)):
        d=decode(r['payload']);history.append({'device':r['device'],'controller':r['controller'],'station':r['station'],'station_name':r['station_name'],'received':r['received'],'local_time':d.get('DateTime'),'tank':d.get('Tank'),'product':d.get('FuelGradeName'),'status':d.get('Status'),'alarms':arr(d.get('Alarms')),**{k:num(d.get(k)) for k in FIELDS}})
    events=[]
    for r in c.execute("""SELECT u.device,u.type,u.payload,u.received,s.name station_name FROM uploads u JOIN pts_controllers p ON p.device=u.device JOIN stations s ON s.id=p.station WHERE u.type IN ('UploadAlertRecord','UploadInTankDelivery') AND (?=0 OR p.station=?) ORDER BY u.received DESC,u.rowid DESC LIMIT 100""",(station,station)):
        events.append({**dict(r),'payload':decode(r['payload'])})
    storage=[t['ProductVolume'] for t in tanks if t['freshness']=='Current' and t['status']=='Online' and t['ProductVolume'] is not None]
    return {'controllers':controllers,'pumps':pumps,'tanks':tanks,'measurements':history,'events':events,'inventory':sum(storage) if storage else None,'measured_tanks':len(storage),'generated':now.isoformat()}
def bounds(anchor,period):
    d=date.fromisoformat(anchor)
    if period=='daily': start=d;end=d+timedelta(days=1)
    elif period=='weekly':start=d-timedelta(days=d.weekday());end=start+timedelta(days=7)
    elif period in ('monthly','quarterly','annual'):
        step={'monthly':1,'quarterly':3,'annual':12}[period];m=((d.month-1)//step)*step+1;start=date(d.year,m,1);end=date(d.year+(m+step-1)//12,(m+step-1)%12+1,1)
    else:raise ValueError('Invalid report period')
    return start,end
def dec(x):
    if x is None:return None
    try:
        d=Decimal(x);return d if d.is_finite() else None
    except (InvalidOperation,TypeError,ValueError):return None
def reports(c,station,period,anchor):
    start,end=bounds(anchor,period)
    rows=c.execute("""SELECT t.*,s.name station_name,p.zone FROM pts_transactions t JOIN stations s ON s.id=t.station JOIN pts_controllers p ON p.device=t.device WHERE (?=0 OR t.station=?) AND t.ended>=? AND t.ended<? ORDER BY t.ended""",(station,station,start.isoformat(),end.isoformat()))
    def acc():return {'count':0,'amount':Decimal(0),'volume':Decimal(0),'amount_count':0,'volume_count':0}
    groups={k:defaultdict(acc) for k in ('trend','products','stations','paid')}
    total=acc();conflicts=0
    def add(g,a,v):
        g['count']+=1
        if a is not None:g['amount']+=a;g['amount_count']+=1
        if v is not None:g['volume']+=v;g['volume_count']+=1
    for r in rows:
        if r['conflict']:conflicts+=1;continue
        a=dec(r['amount']);v=dec(r['volume']);payload=decode(r['payload']);paid=payload.get('IsPaid')
        keys={'trend':r['ended'][:13]+':00' if period=='daily' else r['ended'][:10] if period in ('weekly','monthly') else r['ended'][:7],'products':r['product'] or 'Unknown product','stations':r['station_name'],'paid':'Marked paid' if paid is True else 'Marked unpaid' if paid is False else 'Unknown'}
        add(total,a,v)
        for k,label in keys.items():add(groups[k][label],a,v)
    def serial(x):return {**x,'amount':format(x['amount'],'f') if x['amount_count'] else None,'volume':format(x['volume'],'f') if x['volume_count'] else None}
    return {'start':start.isoformat(),'end_exclusive':end.isoformat(),'period':period,'station':station,'total':serial(total),'conflicts':conflicts,'groups':{k:[{'label':label,**serial(v)} for label,v in sorted(g.items())] for k,g in groups.items()}}
def csv_report(data):
    s=io.StringIO();w=csv.writer(s);w.writerow(['Period start','End exclusive','Period','Station ID','Category','Label','Transactions','Reported amount','Reported volume','Amount records','Volume records','Excluded conflicts'])
    for category,rows in [('total',[{'label':'Total',**data['total']}]),*data['groups'].items()]:
        for r in rows:
            label=r['label'];label="'"+label if label.startswith(('=','+','-','@','\t','\r')) else label
            w.writerow([data['start'],data['end_exclusive'],data['period'],data['station'],category,label,r['count'],r['amount'],r['volume'],r['amount_count'],r['volume_count'],data['conflicts']])
    return s.getvalue()
