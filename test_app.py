import unittest,tempfile,uuid,sqlite3
import app
class Tests(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory();app.DB=self.tmp.name+'/test.db';app.DEVICE_ID='PTS2-TEST';app.init()
  self.do('customer',{'name':'Fleet A','kind':'Corporate'});self.do('credit',{'customer':1,'amount':'100','reason':'test'});self.do('vehicle',{'customer':1,'plate':'TEST1','tag':'ABC','product':'Diesel','daily_limit':'60'});self.do('station',{'name':'Station A','device':'PTS2-TEST'})
 def tearDown(self): self.tmp.cleanup()
 def do(self,a,b):
  with app.conn() as c: app.act(c,a,b)
 def sale(self,**kw):
  return dict({'request':str(uuid.uuid4()),'amount':'40','tag':'ABC','station':1,'pump':1,'nozzle':1,'product':'Diesel'},**kw)
 def test_sale_and_duplicate(self):
  s=self.sale();self.do('simulate',s);self.do('simulate',s)
  with app.conn() as c:
   self.assertEqual(c.execute('select balance from customers').fetchone()[0],6000);self.assertEqual(c.execute('select count(*) from sales').fetchone()[0],1)
 def test_daily_limit(self):
  self.do('simulate',self.sale());self.assertRaises(ValueError,self.do,'simulate',self.sale())
 def test_blocked(self):
  self.do('toggle',{'id':1});self.assertRaises(ValueError,self.do,'simulate',self.sale())
 def test_product(self): self.assertRaises(ValueError,self.do,'simulate',self.sale(product='Petrol 91'))
 def test_insufficient_balance(self):
  with app.conn() as c: c.execute('update customers set balance=100')
  self.assertRaises(ValueError,self.do,'simulate',self.sale())
 def test_invalid_amount(self):
  for x in ['NaN','0','-1','1.001']: self.assertRaises(ValueError,app.money,x)
 def test_ingest(self):
  b={'Protocol':'jsonPTS','PtsId':'PTS2-TEST','Packets':[{'Id':1,'Type':'UploadStatus','Data':{'Pumps':{'IdleStatus':{'Ids':[1]}}}}]}
  for _ in range(2):
   with app.conn() as c: self.assertEqual(app.ingest(c,b)['Packets'][0]['Message'],'OK')
  with app.conn() as c: self.assertEqual(c.execute('select count(*) from uploads').fetchone()[0],1);self.assertEqual(c.execute('select count(*) from status').fetchone()[0],1)
 def test_unknown_device(self):
  with app.conn() as c: self.assertRaises(ValueError,app.ingest,c,{'Protocol':'jsonPTS','PtsId':'OTHER','Packets':[]})
class SyncTests(unittest.TestCase):
 def setUp(self):
  import pts2,os
  os.environ['PTS2_MASTER_KEY']='test-only-master-key-not-production'
  self.tmp=tempfile.TemporaryDirectory();app.DB=self.tmp.name+'/sync.db';app.init()
  self.device='003A003A3435510938393730'
  with app.conn() as c: app.act(c,'station',{'name':'Station A','device':'site-a'})
  with app.conn() as c:self.creds=pts2.act(c,'controller_register',{'device':self.device,'station':1,'label':'Controller A','zone':'Asia/Riyadh','period':30,'timeout':30,'user_id':1})
 def tearDown(self): self.tmp.cleanup()
 def send(self,packets,device=None,bad=False):
  import pts2,json,base64
  device=device or self.device;b={'Protocol':'jsonPTS','PtsId':device,'Packets':packets};raw=json.dumps(b).encode()
  hdr={'X-Pts-Id':device,'Authorization':'Basic '+base64.b64encode((device+':'+self.creds['password']).encode()).decode(),'X-Data-Signature': 'invalid' if bad else pts2.signature(self.creds['secret_key'],raw),'X-Pts-Firmware-Version-DateTime':'2025-08-17T00:00:00','X-Pts-Configuration-Identifier':'1234ABCD'}
  with app.conn() as c: result,sig=pts2.ingest(c,b,hdr,raw)
  self.assertEqual(sig,pts2.signature(self.creds['secret_key'],result));return json.loads(result)
 def packet(self,i=1,**kw):
  d={'Pump':1,'Nozzle':2,'Transaction':15,'DateTime':'2025-08-17T12:00:00','Volume':1.125,'Price':2.123,'Amount':2.388,'Tag':'ABC123'};d.update(kw)
  return {'Id':i,'Type':'UploadPumpTransaction','Data':d}
 def test_credentials_and_profile(self):
  self.assertEqual(len(self.creds['password']),10);self.assertEqual(len(self.creds['secret_key']),20);self.assertEqual(self.creds['profile']['Port'],443)
 def test_signed_status_without_data(self):
  self.assertFalse(self.send([{'Id':1,'Type':'UploadStatus'}])['Packets'][0]['Error'])
  with app.conn() as c:self.assertEqual(app.state(c)['controllers'][0]['connection'],'Recent upload')
 def test_bad_signature(self):
  self.assertRaises(PermissionError,self.send,[self.packet()],bad=True)
 def test_unknown_controller(self):
  self.assertRaises(PermissionError,self.send,[self.packet()],device='ABCDEF')
 def test_retry_different_packet_id(self):
  self.send([self.packet(1)]);self.send([self.packet(2)])
  with app.conn() as c:self.assertEqual(len(app.state(c)['controller_transactions']),1)
 def test_conflicting_transaction(self):
  self.send([self.packet(1)]);self.send([self.packet(2,Amount=3.0)])
  with app.conn() as c:self.assertEqual(app.state(c)['controller_transactions'][0]['conflict'],1)
 def test_refresh_and_redaction(self):
  import pts2
  with app.conn() as c:pts2.act(c,'controller_refresh',{'device':self.device})
  self.assertTrue(self.send([{'Id':1,'Type':'UploadStatus'}])['Packets'][0]['GetConfiguration'])
  self.send([{'Id':2,'Type':'UploadConfiguration','Data':{'Users':[{'Password':'do-not-store'}]}},{'Id':3,'Type':'UploadStatus','Data':{'Pumps':{}}}])
  with app.conn() as c:
   s=app.state(c);self.assertNotIn('do-not-store',s['controller_configurations'][0]['payload']);self.assertFalse(s['controllers'][0]['want_config'])
 def test_disable(self):
  import pts2
  with app.conn() as c:pts2.act(c,'controller_toggle',{'device':self.device})
  self.assertRaises(PermissionError,self.send,[self.packet()])
 def test_second_controller(self):
  import pts2
  first=self.creds;other='ABCDEF0123456789'
  with app.conn() as c:self.creds=pts2.act(c,'controller_register',{'device':other,'station':1,'label':'Second','zone':'Asia/Riyadh','period':30,'timeout':30,'user_id':2})
  self.send([self.packet()],device=other);self.creds=first;self.send([self.packet()])
  with app.conn() as c:self.assertEqual(len(app.state(c)['controller_transactions']),2)
class OperationsTests(SyncTests):
 def test_live_and_missing_measurements(self):
  import operations
  self.send([{'Id':3,'Type':'UploadStatus','Data':{'Pumps':{'FillingStatus':{'Ids':[2],'Volumes':[4.25]},'OfflineStatus':{'Ids':[3]}},'Probes':{'OnlineStatus':{'Ids':[1,2],'Errors':[2],'HighWaterAlarms':[1],'Measurements':[[1,1000,10,20,20000,100,15000,19900,None,None,57],[2,100,0,None,1000,None,None,None,None,None,None]]}}}}])
  with app.conn() as c:
   s=operations.snapshots(c);self.assertEqual(s['inventory'],20000);self.assertEqual(s['pumps'][0]['status'],'Dispensing');self.assertIsNone(s['pumps'][0]['amount']);self.assertEqual(s['tanks'][0]['alarms'],['HighWater']);self.assertEqual(s['tanks'][1]['status'],'Error');self.assertIsNone(s['tanks'][1]['Temperature'])
 def test_stale_not_live(self):
  import operations
  from datetime import datetime,timezone,timedelta
  self.send([{'Id':3,'Type':'UploadStatus','Data':{'Probes':{'OnlineStatus':{'Ids':[1],'Measurements':[[1,1,0,20,500]]}}}}])
  with app.conn() as c:
   s=operations.snapshots(c,now=datetime.now(timezone.utc)+timedelta(minutes=10));self.assertIsNone(s['inventory']);self.assertEqual(s['tanks'][0]['freshness'],'Stale')
 def test_historical_not_live(self):
  import operations
  self.send([{'Id':3,'Type':'UploadTankMeasurement','Data':{'Tank':1,'ProductVolume':900,'Status':'OK'}}])
  with app.conn() as c:
   s=operations.snapshots(c);self.assertIsNone(s['inventory']);self.assertEqual(s['measurements'][0]['ProductVolume'],900)
 def test_calendar_reports(self):
  import operations
  self.send([self.packet(1),self.packet(2,Transaction=16,DateTime='2025-08-18T12:00:00',IsPaid=True)])
  with app.conn() as c:
   s=operations.reports(c,0,'daily','2025-08-17');self.assertEqual(s['total']['amount'],'2.388');self.assertEqual(s['total']['count'],1);self.assertEqual(s['groups']['paid'][0]['label'],'Unknown')
   s=operations.reports(c,0,'monthly','2025-08-17');self.assertEqual(s['total']['amount'],'4.776');self.assertEqual(s['total']['count'],2);self.assertIn('4.776',operations.csv_report(s))
   self.assertEqual(operations.reports(c,999,'annual','2025-08-17')['total']['count'],0)
 def test_conflicts_excluded(self):
  import operations
  self.send([self.packet(1)]);self.send([self.packet(2,Amount=3)])
  with app.conn() as c:
   s=operations.reports(c,0,'quarterly','2025-08-17');self.assertEqual(s['conflicts'],1);self.assertIsNone(s['total']['amount'])
class PollTests(SyncTests):
 def settings(self,auto=False):
  import polling
  with app.conn() as c:return polling.save(c,{'device':self.device,'host':'pts.example.com','port':443,'protocol':'https','auth':'digest','username':'monitor','auto':auto})
 def fake(self,r):
  class Fake:
   def call(self,typ,d=None):
    responses={'GetUniqueIdentifier':('UniqueIdentifier',{'Id':r['device']}),'GetControllerType':('ControllerType',{'Type':'PTS-2 PRO'}),'GetFirmwareInformation':('FirmwareInformation',{'Version':'test'}),'GetDateTime':('DateTime',{'DateTime':'2025-08-17T13:00:00','UTCOffset':180}),'GetPumpsConfiguration':('PumpsConfiguration',{'Pumps':[{'Id':1}]}),'GetProbesConfiguration':('ProbesConfiguration',{'Probes':[{'Id':1}]}),'GetFuelGradesConfiguration':('FuelGradesConfiguration',{}),'GetFuelGradesPrices':('FuelGradesPrices',{}),'PumpGetStatus':('PumpFillingStatus',{'Pump':1,'Nozzle':1,'Volume':2.5}),'ProbeGetMeasurements':('ProbeMeasurements',{'Probe':1,'Status':'OK','ProductVolume':1500,'Temperature':27}),'ReportGetPumpTransactions':('ReportPumpTransactions',[{'Pump':1,'Nozzle':2,'Transaction':15,'DateTime':'2025-08-17T12:00:00','Volume':1.125,'Price':2.123,'Amount':2.388,'Tag':'ABC123'}])}
    return responses[typ]
  return Fake()
 def test_poll_approval(self):
  import polling
  self.settings()
  with app.conn() as c:r=c.execute('select * from pts_poll').fetchone()
  self.assertRaises(ValueError,polling.approved,r)
  self.assertRaises(ValueError,polling.host_value,'https://evil.example/path')
  self.assertRaises(ValueError,polling.host_value,'169.254.169.254')
 def test_poll_auto_requires_identity(self):
  self.assertRaises(ValueError,self.settings,True)
 def test_poll_verify_and_sync(self):
  import polling,operations
  self.settings();polling.execute(app.conn,self.device,'test',self.fake);self.settings(True)
  polling.execute(app.conn,self.device,'manual',self.fake);polling.execute(app.conn,self.device,'auto',self.fake)
  with app.conn() as c:
   self.assertEqual(c.execute('select count(*) from pts_transactions').fetchone()[0],1)
   self.assertEqual(operations.snapshots(c)['inventory'],1500)
   self.assertEqual(c.execute('select count(*) from pts_sync_history').fetchone()[0],3)
 def test_poll_identity_mismatch(self):
  import polling
  self.settings()
  def wrong(r):return self.fake({**r,'device':'ABCD'})
  self.assertRaises(ValueError,polling.execute,app.conn,self.device,'test',wrong)
  with app.conn() as c:self.assertFalse(c.execute('select verified from pts_poll').fetchone()[0])
class DebugTests(PollTests):
 def test_cross_transport_optional_fields(self):
  import polling
  self.settings();polling.execute(app.conn,self.device,'manual',self.fake)
  self.send([self.packet(12,ConfigurationId='ABCD',IsPaid=True,TotalVolume=100)])
  with app.conn() as c:
   s=app.state(c)['controller_transactions'];self.assertEqual(len(s),1);self.assertEqual(s[0]['conflict'],0);self.assertIn('"IsPaid":true',s[0]['payload'])
 def test_snapshot_out_of_order(self):
  p={'Id':10,'Type':'UploadStatus','Data':{'DateTime':'2026-12-06T12:00:00','Pumps':{'IdleStatus':{'Ids':[1]}}}}
  self.send([p]);self.send([{'Id':11,'Type':'UploadStatus','Data':{'DateTime':'2026-12-06T11:00:00','Pumps':{'OfflineStatus':{'Ids':[1]}}}}])
  with app.conn() as c:self.assertIn('IdleStatus',c.execute('select payload from status').fetchone()[0])
 def test_identity_failure_revokes_auto(self):
  import polling
  self.settings();polling.execute(app.conn,self.device,'test',self.fake);self.settings(True)
  def wrong(r):return self.fake({**r,'device':'ABCD'})
  self.assertRaises(ValueError,polling.execute,app.conn,self.device,'auto',wrong)
  with app.conn() as c:
   r=c.execute('select verified,auto from pts_poll').fetchone();self.assertEqual(tuple(r),(0,0))
 def test_reconfigure_clears_previous_verification(self):
  import polling
  self.settings();polling.execute(app.conn,self.device,'test',self.fake)
  with app.conn() as c:polling.save(c,{'device':self.device,'host':'other.example.com','port':443,'protocol':'https','auth':'digest','username':'monitor','auto':False})
  with app.conn() as c:
   r=c.execute('select verified,model,last_test from pts_poll').fetchone();self.assertEqual(tuple(r),(0,None,None))
 def test_http_routes(self):
  import threading,urllib.request,urllib.error,base64,json
  old=app.PASSWORD;app.PASSWORD='local-test-password'
  srv=app.ThreadingHTTPServer(('127.0.0.1',0),app.Handler)
  t=threading.Thread(target=srv.serve_forever,daemon=True);t.start()
  url='http://127.0.0.1:'+str(srv.server_port)
  token='Basic '+base64.b64encode((app.ADMIN+':'+app.PASSWORD).encode()).decode()
  try:
   with urllib.request.urlopen(url+'/health',timeout=5) as r:self.assertEqual(json.load(r)['sync_version'],8)
   for path in ('/','/app.js','/style.css','/api/state','/api/operations','/api/analytics?date=2025-08-17','/api/analytics.csv?date=2025-08-17'):
    with urllib.request.urlopen(urllib.request.Request(url+path,headers={'Authorization':token}),timeout=5) as r:self.assertEqual(r.status,200)
   with self.assertRaises(urllib.error.HTTPError) as e:urllib.request.urlopen(url+'/api/state',timeout=5)
   self.assertEqual(e.exception.code,401)
   with self.assertRaises(urllib.error.HTTPError) as e:urllib.request.urlopen(urllib.request.Request(url+'/api/poll_save',data=b'{}',headers={'Authorization':token,'Content-Type':'application/json'}),timeout=5)
   self.assertEqual(e.exception.code,400)
  finally:srv.shutdown();srv.server_close();app.PASSWORD=old
class AccessTests(unittest.TestCase):
 def setUp(self):
  import access
  with access.LOCK:access.ATTEMPTS.clear()
  self.tmp=tempfile.TemporaryDirectory();app.DB=self.tmp.name+'/access.db';app.init()
  self.old=app.PASSWORD;app.PASSWORD='admin-test-password'
  import threading
  self.srv=app.ThreadingHTTPServer(('127.0.0.1',0),app.Handler);threading.Thread(target=self.srv.serve_forever,daemon=True).start()
  self.url='http://127.0.0.1:'+str(self.srv.server_port)
 def tearDown(self):
  self.srv.shutdown();self.srv.server_close();app.PASSWORD=self.old;self.tmp.cleanup()
 def request(self,path,body=None,cookie=None):
  import urllib.request,urllib.error,json
  headers={'X-FuelPass-UI':'1'}
  if cookie:headers['Cookie']=cookie
  if body is not None:headers.update({'Content-Type':'application/json','X-FuelPass-Request':'1'})
  req=urllib.request.Request(self.url+path,data=json.dumps(body).encode() if body is not None else None,headers=headers)
  try:
   with urllib.request.urlopen(req,timeout=10) as r:
    raw=r.read();return r.status,json.loads(raw) if r.headers.get_content_type()=='application/json' else raw,r.headers
  except urllib.error.HTTPError as e:
   with e:return e.code,json.loads(e.read()),e.headers
 def login(self,u,p):
  status,_,h=self.request('/api/login',{'username':u,'password':p});self.assertEqual(status,200);self.assertIn('HttpOnly',h['Set-Cookie']);return h['Set-Cookie'].split(';')[0]
 def test_feature_access_and_revocation(self):
  admin=self.login(app.ADMIN,app.PASSWORD)
  self.assertEqual(self.request('/api/user_create',{'username':'analyst','display_name':'Analyst','password':'analyst-password-123','permissions':{'Reports & analytics':'view','Stations':'view'}},admin)[0],200)
  u=self.login('analyst','analyst-password-123')
  self.assertEqual(self.request('/api/analytics?date=2025-08-17',cookie=u)[0],200)
  self.assertEqual(self.request('/api/operations',cookie=u)[0],403)
  self.assertEqual(self.request('/api/users',cookie=u)[0],403)
  self.assertEqual(self.request('/api/user_toggle',{'username':'analyst'},u)[0],403)
  self.assertEqual(self.request('/api/station',{'name':'Unauthorized','device':'x'},u)[0],403)
  self.assertEqual(self.request('/api/user_update',{'username':'analyst','display_name':'Analyst','permissions':{'Stations':'manage'}},admin)[0],200)
  self.assertEqual(self.request('/api/station',{'name':'Authorized','device':'x'},u)[0],200)
  self.assertEqual(self.request('/api/analytics',cookie=u)[0],403)
  self.assertEqual(self.request('/api/user_toggle',{'username':'analyst'},admin)[0],200)
  self.assertEqual(self.request('/api/state',cookie=u)[0],401)
 def test_filtered_state_and_logout(self):
  admin=self.login(app.ADMIN,app.PASSWORD)
  self.request('/api/customer',{'name':'Private account','kind':'Corporate'},admin)
  self.request('/api/user_create',{'username':'tankreader','display_name':'Tank reader','password':'tank-reader-password','permissions':{'Tank monitoring':'view'}},admin)
  u=self.login('tankreader','tank-reader-password')
  status,s,_=self.request('/api/state',cookie=u);self.assertEqual(status,200);self.assertEqual(s['customers'],[]);self.assertEqual(s['poll_settings'],[]);self.assertFalse(s['user']['admin'])
  self.assertEqual(self.request('/api/operations?view=tanks',cookie=u)[0],200)
  self.assertEqual(self.request('/api/operations?view=forecourt',cookie=u)[0],403)
  self.assertEqual(self.request('/api/controller-report.csv',cookie=u)[0],403)
  self.assertEqual(self.request('/api/logout',{},u)[0],200);self.assertEqual(self.request('/api/state',cookie=u)[0],401)
 def test_password_reset_revokes_session(self):
  a=self.login(app.ADMIN,app.PASSWORD)
  self.request('/api/user_create',{'username':'operator','display_name':'Operator','password':'operator-password','permissions':{}},a)
  u=self.login('operator','operator-password')
  self.assertEqual(self.request('/api/user_password',{'username':'operator','password':'replacement-password'},a)[0],200)
  self.assertEqual(self.request('/api/state',cookie=u)[0],401)
  self.assertEqual(self.request('/api/login',{'username':'operator','password':'operator-password'})[0],401)
  self.login('operator','replacement-password')
class WorkflowTests(AccessTests):
 def test_delivery_and_permission(self):
  a=self.login(app.ADMIN,app.PASSWORD)
  self.request('/api/station',{'name':'Site','device':'site-1'},a)
  body={'operation':'create','station':1,'reference':'D1','tank':'Tank 1','product':'Diesel','supplier':'Supplier','ordered':'1000'}
  status,r,_=self.request('/api/workflow_deliveries',body,a);self.assertEqual(status,200);rid=r['id']
  self.assertEqual(self.request('/api/workflow_deliveries',{'operation':'transition','id':rid,'status':'Received','received':'950'},a)[0],400)
  self.assertEqual(self.request('/api/workflow_deliveries',{'operation':'transition','id':rid,'status':'In transit'},a)[0],200)
  self.assertEqual(self.request('/api/workflow_deliveries',{'operation':'transition','id':rid,'status':'Received','received':'950'},a)[0],200)
  self.assertEqual(self.request('/api/workflow/deliveries',cookie=a)[1]['records'][0]['payload']['order_variance'],'-50')
  self.request('/api/user_create',{'username':'deliveryreader','display_name':'Reader','password':'delivery-reader-123','permissions':{'Fuel deliveries':'view'}},a)
  u=self.login('deliveryreader','delivery-reader-123')
  self.assertEqual(self.request('/api/workflow/deliveries',cookie=u)[0],200)
  self.assertEqual(self.request('/api/workflow_deliveries',body,u)[0],403)
  self.assertEqual(self.request('/api/workflow/tickets',cookie=u)[0],403)
  self.assertEqual(self.request('/api/workflow/deliveries.csv',cookie=u)[0],200)
 def test_shift_and_variance(self):
  a=self.login(app.ADMIN,app.PASSWORD);self.request('/api/station',{'name':'Site','device':'site-1'},a)
  b={'operation':'create','station':1,'reference':'S1','shift':'Morning','attendant':'Operator','opening_cash':'20'}
  r=self.request('/api/workflow_shifts',b,a);self.assertEqual(r[0],200)
  self.assertEqual(self.request('/api/workflow_shifts',{**b,'reference':'S2'},a)[0],400)
  self.assertEqual(self.request('/api/workflow_shifts',{'operation':'transition','id':r[1]['id'],'status':'Closed','expected_cash':'200','cash_handover':'195'},a)[0],200)
  self.assertEqual(self.request('/api/workflow/shifts',cookie=a)[1]['records'][0]['payload']['cash_variance'],'-5')
  b={'operation':'create','station':1,'reference':'V1','tank':'Tank 1','product':'Diesel','date':'2026-12-06','opening':'1000','deliveries':'200','dispensed':'400','closing':'790'}
  self.assertEqual(self.request('/api/workflow_variance',b,a)[0],200)
  self.assertEqual(self.request('/api/workflow/variance',cookie=a)[1]['records'][0]['payload']['variance'],'-10')
 def test_ticket_and_fleet(self):
  a=self.login(app.ADMIN,app.PASSWORD);self.request('/api/station',{'name':'Site','device':'site-1'},a)
  self.request('/api/customer',{'name':'Customer','kind':'Corporate'},a)
  self.assertEqual(self.request('/api/vehicle',{'customer':1,'plate':'TEST123','tag':'ABCDEF','product':'Diesel','daily_limit':'100'},a)[0],200)
  for kind,b in [('tickets',{'station':1,'reference':'T1','title':'Probe offline','description':'Check probe','priority':'High','category':'Tank'}),('maintenance',{'vehicle':1,'reference':'M1','task':'Oil service','due':'2020-01-01'}),('compliance',{'vehicle':1,'reference':'C1','document':'Insurance','issued':'2019-01-01','expires':'2020-01-01'})]:
   self.assertEqual(self.request('/api/workflow_'+kind,{'operation':'create',**b},a)[0],200)
  self.assertEqual(self.request('/api/workflow/maintenance',cookie=a)[1]['records'][0]['advisory'],'Overdue')
  self.assertEqual(self.request('/api/workflow/compliance',cookie=a)[1]['records'][0]['advisory'],'Overdue')
class MonitorTests(SyncTests):
 def test_alarm_ack_and_equipment(self):
  import monitoring
  self.send([{'Id':22,'Type':'UploadStatus','Data':{'Probes':{'OnlineStatus':{'Ids':[1],'HighWaterAlarms':[1],'Measurements':[[1,100,3,25,900]]}}}}])
  with app.conn() as c:
   rows=monitoring.alarms(c)['alarms'];r=next(x for x in rows if x['code']=='HighWater');self.assertIsNone(r['ack']);key=r['id']
  with app.conn() as c:monitoring.acknowledge(c,{'id':key,'note':'Reviewed'},'operator')
  with app.conn() as c:
   r=next(x for x in monitoring.alarms(c)['alarms'] if x['id']==key);self.assertEqual(r['ack']['actor'],'operator')
  with app.conn() as c:monitoring.save_equipment(c,{'device':self.device,'kind':'probe','logical_id':1,'label':'Diesel 1','capacity':'1000'},'admin')
  with app.conn() as c:
   r=monitoring.equipment(c)['equipment'][0];self.assertEqual(r['label'],'Diesel 1');self.assertEqual(r['volume'],900)
 def test_operational_report(self):
  import monitoring
  from datetime import datetime,timezone
  self.send([{'Id':23,'Type':'UploadTankMeasurement','Data':{'Tank':1,'ProductVolume':900}}])
  today=datetime.now(timezone.utc).date().isoformat()
  with app.conn() as c:
   report=monitoring.telemetry(c,0,'levels',today,today);self.assertEqual(len(report['records']),1);self.assertIn('900',monitoring.export(report));self.assertEqual(monitoring.telemetry(c,999,'levels',today,today)['records'],[])
class MonitorAccessTests(AccessTests):
 def test_monitor_permissions(self):
  a=self.login(app.ADMIN,app.PASSWORD)
  self.request('/api/user_create',{'username':'alarmreader','display_name':'Alarm reader','password':'alarm-reader-123','permissions':{'Alarm monitoring':'view'}},a)
  u=self.login('alarmreader','alarm-reader-123')
  self.assertEqual(self.request('/api/monitor/alarms',cookie=u)[0],200)
  self.assertEqual(self.request('/api/monitor/equipment',cookie=u)[0],403)
  self.assertEqual(self.request('/api/monitor/telemetry.csv',cookie=u)[0],403)
  self.assertEqual(self.request('/api/alarm_ack',{'id':'fake'},u)[0],403)
if __name__=='__main__': unittest.main()







