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
if __name__=='__main__': unittest.main()
