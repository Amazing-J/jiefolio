import base64,tempfile,unittest,json
from pathlib import Path
from app import Store,today
from collection_workflow import load,update,upload,image

class CollectionTests(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory();self.s=Store(Path(self.tmp.name)/'a.db',seed=False)
  with self.s.db() as db:db.execute('INSERT INTO fx VALUES(?,?,?,?,?)',('CNY',1,today(),'基准',''))
  self.pid=self.s.save_position(dict(account='公积金',name='公积金',currency='CNY',quantity=1,price=1000,asset_class='restricted',strategy='other',provider='manual',quote_date=today()))
  self.month=today()[:7]
 def tearDown(self):self.tmp.cleanup()
 def confirm(self):
  st=load(self.s)
  for a in st['accounts']:update(self.s,dict(action='account',account_id=a['id'],signature=a['signature'],confirmed=True,method='unchanged'))
  st=load(self.s);return update(self.s,dict(action='flows',signature=st['flow_signature'],confirmed=True))
 def test_incomplete_cannot_freeze_and_unchanged_explicit(self):
  self.assertEqual(load(self.s)['completed'],0)
  with self.assertRaises(ValueError):update(self.s,dict(action='freeze',confirmed=True))
  self.assertTrue(self.confirm()['ready']);before=self.s.overview()['total']
  result=update(self.s,dict(action='freeze',confirmed=True));self.assertTrue(result['saves']);self.assertEqual(self.s.overview()['total'],before)
  with self.s.db() as db:self.assertEqual(db.execute('select count(*) from monthly_archives').fetchone()[0],1)
 def test_manual_change_invalidates_confirmation(self):
  self.confirm()
  with self.s.db() as db:db.execute('update positions set price=1100 where id=?',(self.pid,))
  self.assertFalse(load(self.s)['accounts'][0]['confirmed']);self.assertFalse(load(self.s)['ready'])
 def test_mark_current_month_purchase_closed_without_fabricating_a_sale(self):
  fund=self.s.save_position(dict(account='基金账户',name='测试基金',currency='CNY',quantity=25,price=2,asset_class='bond',provider='fund_nav',symbol='012345'))
  cash=self.s.save_position(dict(account='基金账户',name='账户现金',currency='CNY',quantity=1,price=50,asset_class='cash'))
  self.confirm()
  previous=update(self.s,dict(action='freeze',confirmed=True))['saves'][0]['id']
  account=next(a for a in load(self.s)['accounts'] if a['name']=='基金账户')
  close=dict(action='close_position',account_id=account['id'],position_id=fund,signature=account['signature'],confirmed=True)
  with self.assertRaises(ValueError):update(self.s,{**close,'position_id':cash})
  with self.assertRaises(ValueError):update(self.s,{**close,'signature':'out-of-date'})
  result=update(self.s,close)
  account=next(a for a in result['accounts'] if a['id']==account['id'])
  self.assertEqual([(p['id'],p['native_value']) for p in account['positions']],[(cash,50)])
  self.assertEqual([(p['id'],bool(p['closed_at'])) for p in account['removed']],[(fund,True)])
  self.assertFalse(account['confirmed']);self.assertFalse(result['flow_checked'])
  self.assertFalse(any(row['kind']=='sell' for row in result['ledger']))
  old=self.s.tools.monthly_report(self.month,previous)
  self.assertTrue(any(p['id']==fund for p in old['end_details']['positions']))
  with self.assertRaises(ValueError):update(self.s,close)
 def test_legacy_amount_products_can_close_but_unsplit_balances_cannot(self):
  shared=dict(account='测试银行',currency='CNY',quantity=1,price=50,provider='manual',is_snapshot=True)
  wealth=self.s.save_position(dict(shared,name='按金额统计的银行理财',asset_class='wealth',amount_only=True))
  fund=self.s.save_position(dict(shared,name='按金额统计的债券基金',asset_class='other',amount_only=True))
  summary=self.s.save_position(dict(shared,name='待拆分总余额',asset_class='other'))
  def bank(state):return next(a for a in state['accounts'] if a['name']=='测试银行')
  account=bank(load(self.s))
  self.assertEqual({p['id'] for p in account['positions'] if p['can_close']},{wealth,fund})
  action=dict(action='close_position',account_id=account['id'],confirmed=True)
  with self.assertRaises(ValueError):update(self.s,dict(action,position_id=summary,signature=account['signature']))
  for ident in (wealth,fund):
   account=bank(update(self.s,dict(action,position_id=ident,signature=account['signature'])))
  self.assertEqual([p['id'] for p in account['positions']],[summary])
  self.assertEqual({p['id'] for p in account['removed'] if p.get('closed_at')},{wealth,fund})
 def test_flow_record_does_not_duplicate_balance(self):
  self.confirm();before=self.s.overview()['total'];a=load(self.s)['accounts'][0]
  ident=self.s.transaction(dict(kind='income',date=today(),account_id=a['id'],currency='CNY',amount=90000,record_only=True,request_id='payroll'))
  self.assertEqual(self.s.overview()['total'],before);self.assertFalse(load(self.s)['flow_checked'])
  self.s.transaction(dict(kind='income',date=today(),account_id=a['id'],currency='CNY',amount=90000,record_only=True,request_id='payroll'))
  with self.s.db() as db:self.assertEqual(db.execute('select count(*) from ledger where id=?',(ident,)).fetchone()[0],1)
 def test_stale_signature_and_old_month_rejected(self):
  a=load(self.s)['accounts'][0]
  with self.assertRaises(ValueError):update(self.s,dict(action='account',account_id=a['id'],signature='stale',confirmed=True,method='unchanged'))
  with self.assertRaises(ValueError):update(self.s,dict(month='2020-01',action='notes',notes='x'))
 def test_upload_does_not_confirm_or_change_money(self):
  a=load(self.s)['accounts'][0];before=self.s.overview()['total'];raw=b'\x89PNG\r\n\x1a\n'+b'example'
  ident=upload(self.s,dict(account_id=a['id'],image='data:image/png;base64,'+base64.b64encode(raw).decode()))['id']
  self.assertEqual(image(self.s,ident),(raw,'image/png'));self.assertFalse(load(self.s)['accounts'][0]['confirmed']);self.assertEqual(self.s.overview()['total'],before)
  with self.assertRaises(ValueError):upload(self.s,dict(account_id=a['id'],image='data:image/png;base64,'+base64.b64encode(b'<svg/>').decode()))
  with self.assertRaises(ValueError):image(self.s,'../../x')

 def test_first_user_stays_in_setup_until_confirmed_node(self):
  self.assertTrue(self.s.overview()['collection_status']['onboarding'])
  self.confirm();update(self.s,dict(action='freeze',confirmed=True))
  self.assertFalse(self.s.overview()['collection_status']['onboarding'])
 def test_immutable_node_next_month_template_and_historical_read(self):
  from unittest.mock import patch
  self.confirm();result=update(self.s,dict(action='freeze',confirmed=True))
  ident=result['saves'][-1]['id']
  with self.s.db() as db:old=db.execute('select payload from monthly_archives where id=?',(ident,)).fetchone()[0]
  self.assertIn('confirmation',json.loads(old))
  with self.s.db() as db:db.execute('update positions set price=1200 where id=?',(self.pid,))
  # Move the workflow clock forward, not the actual ledger or its history.
  from datetime import date,timedelta
  next_month=(date.fromisoformat(self.month+'-01')+timedelta(days=32)).strftime('%Y-%m')
  with patch('collection_workflow.today',return_value=next_month+'-05'):
   upcoming=load(self.s);self.assertEqual(upcoming['baseline']['source'],'已确认月度节点')
   self.assertEqual(upcoming['accounts'][0]['positions'][0]['previous']['price'],1000)
   self.assertEqual(upcoming['completed'],0);self.assertFalse(upcoming['flow_checked'])
   historical=load(self.s,self.month);self.assertFalse(historical['editable']);self.assertEqual(historical['total'],1000)
   self.assertEqual(historical['accounts'][0]['positions'][0]['price'],1000)
  with self.s.db() as db:self.assertEqual(db.execute('select payload from monthly_archives where id=?',(ident,)).fetchone()[0],old)
 def test_formal_freeze_idempotent_and_retains_versions(self):
  self.confirm();a=update(self.s,dict(action='freeze',confirmed=True));b=update(self.s,dict(action='freeze',confirmed=True))
  self.assertEqual(len(a['saves']),len(b['saves']))
  with self.s.db() as db:db.execute('update positions set price=1200 where id=?',(self.pid,))
  self.confirm();c=update(self.s,dict(action='freeze',confirmed=True));self.assertEqual(len(c['saves']),2)
  with self.s.db() as db:self.assertEqual(db.execute('select count(*) from monthly_archives').fetchone()[0],2)
 def test_empty_account_and_new_positions_must_be_confirmed(self):
  self.confirm()
  with self.s.db() as db:empty=self.s.account(db,'余额为零账户','CNY')
  self.assertFalse(load(self.s)['ready']);self.assertIn(empty,[a['id'] for a in load(self.s)['accounts']])
  self.confirm()
  self.s.save_position(dict(account='新增账户',name='现金',currency='CNY',quantity=1,price=100,asset_class='cash',strategy='other',provider='manual',quote_date=today()))
  with self.assertRaises(ValueError):update(self.s,dict(action='freeze',confirmed=True))
 def test_busy_sync_and_invalid_fx_cannot_freeze(self):
  self.confirm();self.s.sync_lock.acquire()
  try:
   with self.assertRaisesRegex(ValueError,'自动更新'):update(self.s,dict(action='freeze',confirmed=True))
  finally:self.s.sync_lock.release()
  with self.s.db() as db:db.execute("update fx set as_of='2999-01-01'")
  self.assertTrue(load(self.s)['validation'])
  with self.assertRaises(ValueError):update(self.s,dict(action='freeze',confirmed=True))
 def test_legacy_archive_does_not_supply_today_as_history(self):
  historical=load(self.s,'2020-01');self.assertEqual(historical['accounts'],[]);self.assertIsNone(historical['total'])
 def test_automatic_quotes_never_confirm_new_month(self):
  self.assertEqual(load(self.s)['completed'],0)
  update(self.s,dict(action='start'));self.assertFalse(load(self.s)['ready'])

 def test_excel_summary_is_not_a_sold_position_and_history_is_readable(self):
  from unittest.mock import patch
  from datetime import date,timedelta
  previous=(date.fromisoformat(self.month+'-01')-timedelta(days=1)).strftime('%Y-%m')
  a=load(self.s)['accounts'][0]
  report=dict(month=previous,snapshot_date=previous+'-01',end_total=900,end_details=dict(positions=[dict(id='xlsx-example',account_id=a['id'],name='账户汇总',currency='CNY',quantity=1,price=900,base_value=900,asset_class='restricted',source_cell='F')]))
  with self.s.db() as db:db.execute('INSERT INTO monthly_archives VALUES(?,?,?,?,?,?,?,?)',('legacy',previous,1,previous+'-01',json.dumps(report),'旧Excel',today(),'legacy'))
  state=load(self.s);account=state['accounts'][0]
  self.assertEqual(account['previous_value'],900);self.assertTrue(account['summary_only'])
  self.assertEqual(account['removed'],[]);self.assertEqual(account['positions'][0]['change'],'unknown')
  historical=load(self.s,previous);self.assertEqual(historical['total'],900)
  self.assertEqual(historical['accounts'][0]['positions'][0]['native_value'],900)
  self.assertFalse(historical['editable'])

 def test_payroll_included_cash_is_not_added_twice_or_posted(self):
  self.confirm();before=self.s.overview()['total'];ledger_count=len(self.s.overview()['ledger'])
  result=update(self.s,dict(action='payroll',payroll=dict(gross_salary=45000,net_salary=90000,long_cash=50000,net_scope='combined',long_cash_basis='gross',payment_date=today(),stock_grants=[dict(symbol='ORBT',quantity=25,date=today(),currency='USD',vested_value=5000)])))
  self.assertEqual(result['payroll_summary']['cash_received'],90000)
  self.assertFalse(result['flow_checked']);self.assertEqual(result['completed'],0);self.assertEqual(self.s.overview()['total'],before)
  self.assertEqual(len(self.s.overview()['positions']),1)
  self.assertEqual(len(self.s.overview()['ledger']),ledger_count)
 def test_payroll_separate_net_and_unknown_amounts(self):
  from collection_workflow import payroll_summary,payroll_input
  p=payroll_input(dict(net_salary=40000,long_cash=50000,net_scope='salary_only',long_cash_basis='net'),self.month)
  self.assertEqual(payroll_summary(p)['cash_received'],90000)
  p['long_cash_basis']='gross';self.assertIsNone(payroll_summary(p)['cash_received'])
  p=payroll_input(dict(net_salary=40000,long_cash=0,net_scope='salary_only'),self.month)
  self.assertEqual(payroll_summary(p)['cash_received'],40000)
  self.assertIsNone(payroll_input({},self.month)['gross_salary'])
 def test_payroll_validation_and_snapshot_history(self):
  from collection_workflow import payroll_input
  for p in (dict(net_salary=-1),dict(gross_salary='NaN'),dict(long_cash=True),dict(payment_date='2999-01-01'),dict(net_scope='wrong'),dict(net_salary=100,long_cash=101,long_cash_basis='net'),dict(stock_grants=[dict(symbol='ORBT',quantity=1)])):
   with self.assertRaises(ValueError):payroll_input(p,self.month)
  before=self.s.overview()['total']
  p=dict(gross_salary=45000,net_salary=90000,long_cash=50000,net_scope='combined',long_cash_basis='gross',payment_date=today())
  update(self.s,dict(action='payroll',payroll=p));self.confirm()
  result=update(self.s,dict(action='freeze',confirmed=True))
  with self.s.db() as db:snapshot=json.loads(db.execute('select payload from monthly_archives where id=?',(result['saves'][-1]['id'],)).fetchone()[0])
  self.assertEqual(snapshot['confirmation']['payroll']['net_salary'],90000)
  from unittest.mock import patch
  from datetime import date,timedelta
  next_month=(date.fromisoformat(self.month+'-01')+timedelta(days=32)).strftime('%Y-%m')
  with patch('collection_workflow.today',return_value=next_month+'-05'):
   self.assertEqual(load(self.s)['payroll'],{})
   self.assertEqual(load(self.s,self.month)['payroll']['net_salary'],90000)
  self.assertEqual(self.s.overview()['total'],before)
