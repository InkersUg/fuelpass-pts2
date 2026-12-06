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
if __name__=='__main__': unittest.main()

