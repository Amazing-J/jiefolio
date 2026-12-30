"""Local reminder outbox. Delivery uses the authorized Gmail connector, never stored SMTP credentials."""
import argparse,hashlib,json,uuid
from datetime import date
from portfolio_tools import cash_dividend_evidence,finite_number,market_quote_evidence,now,today


def init_schema(db):
 db.execute('CREATE TABLE IF NOT EXISTS email_events(id TEXT PRIMARY KEY,dedupe_key TEXT NOT NULL UNIQUE,kind TEXT NOT NULL,status TEXT NOT NULL,payload TEXT NOT NULL,created_at TEXT NOT NULL,sent_at TEXT,message_id TEXT,error TEXT NOT NULL DEFAULT "")')
 db.execute('CREATE TABLE IF NOT EXISTS email_conditions(watch_id TEXT PRIMARY KEY,fingerprint TEXT NOT NULL,active INTEGER NOT NULL,cycle INTEGER NOT NULL,last_seen TEXT NOT NULL)')


def config(store):
 with store.db() as db:return store.get_settings(db).get('email_notifications',{})


def status(store):
 with store.db() as db:
  cfg=store.get_settings(db).get('email_notifications',{})
  cfg={**cfg,'stock_schedule':'工作日19:30按后台已保存报价检查一次'}
  events=[dict(r) for r in db.execute('SELECT id,kind,status,created_at,sent_at,message_id,error FROM email_events ORDER BY created_at DESC,rowid DESC LIMIT 20')]
  count=db.execute('SELECT COUNT(*) FROM email_events WHERE status="queued"').fetchone()[0]
 return dict(config=cfg,events=events,pending=count)


def enqueue(db,key,kind,payload):
 row=db.execute('SELECT id FROM email_events WHERE dedupe_key=?',(key,)).fetchone()
 if row:return row[0]
 ident=uuid.uuid4().hex
 db.execute('INSERT INTO email_events(id,dedupe_key,kind,status,payload,created_at) VALUES(?,?,?,?,?,?)',(ident,key,kind,'queued',json.dumps(payload,ensure_ascii=False),now()))
 return ident


def pending(store,kind=None):
 with store.db() as db:
  rows=db.execute('SELECT * FROM email_events WHERE status="queued"'+(' AND kind=?' if kind else '')+' ORDER BY created_at,rowid',((kind,) if kind else ())).fetchall()
 return [{**dict(r),'payload':json.loads(r['payload'])} for r in rows]


def stock_checks(w,cfg):
 """Separate near/reached cycles for each confirmed price level."""
 if not w['active']:return []
 primary=finite_number(w.get('target_price'),.000000001)
 required_yield=finite_number(w.get('target_yield'),.000001)
 levels=[(i+1,x.get('price')) for i,x in enumerate(w.get('target_prices',[])) if isinstance(x,dict) and x.get('confirmed') is True]
 if (any(not isinstance(target,(int,float)) or finite_number(target,.000000001) is None for _,target in levels)
     or (w.get('target_price') not in (None,'') and primary is None)
     or (w.get('target_yield') not in (None,'') and (required_yield is None or required_yield>100))):return None
 if primary is None and required_yield is None and not levels:return []
 profile=w['profile']
 quote=market_quote_evidence(profile,w['symbol'],w['currency'],'watch_profile',provider=w.get('provider'))
 if not quote['available'] or quote['date']!=today():return None
 px=quote['price']
 cash=cash_dividend_evidence(profile,quote)
 yield_entry=finite_number(cash['annual']/(required_yield/100)) if cash and required_yield else None
 if required_yield is not None and yield_entry is None:return None
 evidence=dict(price=px,quote_date=quote['date'],source=quote['source'],
               ttm_yield=finite_number(cash['annual']/px) if cash else None,
               ttm_as_of=cash['as_of'] if cash else None)
 # Preserve legacy single-target edits and the original highest-level dedupe key.
 if not levels or (primary is not None and primary!=max(target for _,target in levels)):levels=[(1,primary)]
 try:near=float(cfg.get('near_target_percent',0))
 except (TypeError,ValueError):near=0
 if not 0<near<=20:near=0
 result=[]
 for index,target in levels:
  entry=min(x for x in (target,yield_entry) if x is not None)
  for stage in ('reached','near'):
   if stage=='near' and (not near or target is None):continue
   fingerprint=hashlib.sha256(json.dumps([w['symbol'],w['currency'],target,w['target_yield']]+(['near',near] if stage=='near' else [])).encode()).hexdigest()
   key=w['id'] if stage=='reached' and target==primary else w['id']+':'+stage+':'+str(target)
   ceiling=entry if stage=='reached' else target*(1+near/100)
   result.append(dict(key=key,stage=stage,fingerprint=fingerprint,target_price=target,target_index=index if target is not None else None,near_percent=near if stage=='near' else None,triggered=(px<=entry if stage=='reached' else target<px<=ceiling),reset_above=ceiling*1.02,evidence=evidence))
 return result


def _red_line_events(store,cfg):
 """Persist the last observed color per rule. A first red or yellow→red is silent."""
 state=store.overview()
 lines=state['steward']['red_lines']
 if not lines.get('valuation_complete') or not lines.get('investable_total'):return []
 with store.db() as db:
  db.execute('BEGIN IMMEDIATE')
  for row in lines['rows']:
   key='red_line:'+row['id'];color=row['status']
   old=db.execute('SELECT fingerprint,cycle FROM email_conditions WHERE watch_id=?',(key,)).fetchone()
   cycle=old['cycle'] if old else 0
   if color!='red':
    db.execute('UPDATE email_events SET status="cancelled" WHERE status="queued" AND kind="red_line_breach" AND dedupe_key=?',(key+':'+str(cycle),))
   elif old and old['fingerprint']=='green':
    cycle+=1
    payload=dict(subject='财富管家｜'+row['label']+'触及红线',to=cfg['recipient'],checked_at=state['as_of'],
                 rule=row,note=f"{row['label']} {row['current_display']}，范围 {row['threshold_display']}。{row['action_hint']}。",
                 link=cfg.get('app_url','http://127.0.0.1:8765')+'/#allocation')
    enqueue(db,key+':'+str(cycle),'red_line_breach',payload)
   db.execute('INSERT OR REPLACE INTO email_conditions VALUES(?,?,?,?,?)',(key,color,int(color=='red'),cycle,now()))
 return pending(store,'red_line_breach')


def plan(store,kind,calendar_confirmed=False):
 cfg=config(store)
 if not cfg.get('enabled') or (kind in ('stock','monthly') and not cfg.get(kind+'_enabled')):return dict(enabled=False,events=[])
 if kind=='red_line_breach':
  if cfg.get('red_line_breach_enabled') is False:return dict(enabled=False,events=[])
  with store.lock:return dict(enabled=True,recipient=cfg['recipient'],events=_red_line_events(store,cfg))
 if kind=='stock':
  watches=store.tools.watches();eligible=set()
  with store.db() as db:
   db.execute('BEGIN IMMEDIATE')
   for w in watches:
    checks=stock_checks(w,cfg)
    if checks is None:continue
    valid={c['fingerprint']:c for c in checks if c['triggered']}
    queued_keys=set()
    for event in db.execute('SELECT id,dedupe_key,payload FROM email_events WHERE kind="stock" AND status="queued"').fetchall():
     previous=json.loads(event['payload'])
     if previous.get('watch_id')!=w['id']:continue
     if previous.get('condition_fingerprint') not in valid:
      db.execute('UPDATE email_events SET status="cancelled" WHERE id=?',(event['id'],))
     else:queued_keys.add(event['dedupe_key'])
    for check in checks:
     fingerprint=check['fingerprint'];old=db.execute('SELECT * FROM email_conditions WHERE watch_id=?',(check['key'],)).fetchone()
     same=old and old['fingerprint']==fingerprint;active=bool(same and old['active']);cycle=old['cycle'] if same else 0
     evidence=check['evidence']
     if check['triggered']:
      eligible.add((w['id'],fingerprint))
      if not active:cycle+=1
      dedupe_key=f'stock:{check["key"]}:{fingerprint}:{cycle}'
      if not active or dedupe_key in queued_keys:
       payload=dict(subject='JieFolio｜股票'+('接近目标价' if check['stage']=='near' else '达到你的观察条件'),to=cfg['recipient'],watch_id=w['id'],condition_fingerprint=fingerprint,stage=check['stage'],target_index=check['target_index'],near_target_percent=check['near_percent'],distance_percent=(evidence['price']/check['target_price']-1)*100 if check['target_price'] else None,checked_at=now(),name=w['name'],symbol=w['symbol'],currency=w['currency'],**evidence,target_price=check['target_price'],target_yield=w['target_yield'],link=cfg.get('app_url','http://127.0.0.1:8765')+'/#products',note='仅提示已确认的个人观察条件，不自动买入；接近目标价不表示已满足全部条件，历史TTM股息不代表未来派息。')
       if not active:enqueue(db,dedupe_key,'stock',payload)
       if dedupe_key in queued_keys:
        db.execute('UPDATE email_events SET payload=? WHERE dedupe_key=? AND status="queued"',
                   (json.dumps(payload,ensure_ascii=False),dedupe_key))
      active=True
     elif evidence['price']>check['reset_above']:active=False
     db.execute('INSERT OR REPLACE INTO email_conditions VALUES(?,?,?,?,?)',(check['key'],fingerprint,int(active),cycle,now()))
 elif kind=='monthly':
  if not calendar_confirmed:raise ValueError('须先依官方节假日/调休安排核实今天是当月最后一个工作日')
  import collection_workflow
  c=collection_workflow.load(store)
  if c['ready'] and c['saves']:return dict(enabled=True,events=[],reason='本月已完成收集和保存')
  with store.db() as db:
   payload=dict(subject=f'财富管家｜{c["month"]}发薪后，请更新资产资料',to=cfg['recipient'],month=c['month'],missing=c['missing'],completed=c['completed'],required=c['required'],link=cfg.get('app_url','http://127.0.0.1:8765')+'/#collection',note='请补本月实发工资、现金激励、股票归属及重大收支；逐账户更新或明确沿用，收齐后保存快照。已含在余额里的工资使用“仅登记资金流”，避免重复加钱。可通过已配置入口登录补录，也可以在当前聊天发送截图。')
   upcoming=c.get('upcoming_events',[])
   payload['upcoming_events']=upcoming
   if upcoming:
    payload['note']+=' 未来 30 天：'+'、'.join(e['date']+' '+e['name']+('到期' if e['kind']=='maturity' else '归属') for e in upcoming)+'。'
   enqueue(db,'monthly:'+c['month'],'monthly',payload)
   db.execute('UPDATE email_events SET payload=? WHERE dedupe_key=? AND status="queued"',
              (json.dumps(payload,ensure_ascii=False),'monthly:'+c['month']))
 elif kind=='test':
  with store.db() as db:enqueue(db,'email-setup-test-v1','test',dict(subject='财富管家｜邮件提醒已启用',to=cfg['recipient'],note='股票条件和每月发薪后的资料补录将通过此邮箱提醒。这是连接验证邮件，不包含资产明细，也不代表股票已达到条件。'))
 else:raise ValueError('无效提醒类型')
 events=pending(store,kind)
 if kind=='stock':
  events=[e for e in events if (e['payload'].get('watch_id'),e['payload'].get('condition_fingerprint')) in eligible]
 return dict(enabled=True,recipient=cfg['recipient'],events=events)


def transition(store,action,ids,message_id=None,error=None):
 if not isinstance(ids,list) or not ids or any(not isinstance(i,str) or len(i)!=32 for i in ids):raise ValueError('无效提醒编号')
 with store.db() as db:
  db.execute('BEGIN IMMEDIATE')
  rows=[db.execute('SELECT * FROM email_events WHERE id=?',(i,)).fetchone() for i in dict.fromkeys(ids)]
  if any(r is None for r in rows):raise ValueError('提醒不存在')
  if action=='claim':
   if any(r['status']!='queued' for r in rows):raise ValueError('提醒已领取或处理，不能重复发送')
   for r in rows:db.execute('UPDATE email_events SET status="sending" WHERE id=?',(r['id'],))
   return dict(events=[{**dict(r),'status':'sending','payload':json.loads(r['payload'])} for r in rows])
  if action=='ack':
   if not message_id or len(str(message_id))>250:raise ValueError('须提供Gmail实际发送成功返回的邮件ID')
   if any(r['status'] not in ('sending','sent') for r in rows):raise ValueError('只能确认已领取的邮件')
   for r in rows:
    if r['status']=='sent' and r['message_id']!=message_id:raise ValueError('已确认邮件ID不同')
    db.execute('UPDATE email_events SET status="sent",sent_at=COALESCE(sent_at,?),message_id=?,error="" WHERE id=?',(now(),str(message_id),r['id']))
   return dict(ok=True)
  if action=='uncertain':
   if any(r['status']!='sending' for r in rows):raise ValueError('状态不支持标为待核对')
   for r in rows:db.execute('UPDATE email_events SET status="uncertain",error=? WHERE id=?',(str(error or '发送结果未知，先查已发邮件，不能自动重发')[:500],r['id']))
   return dict(ok=True)
  raise ValueError('无效状态操作')
