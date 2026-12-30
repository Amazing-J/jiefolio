"""Dated fund risk evidence; missing disclosures never become safety scores."""
from datetime import date,datetime,timezone,timedelta
from html import unescape
from html.parser import HTMLParser
import copy,json,math,re
from pathlib import Path
TZ=timezone(timedelta(hours=8))
SOURCE='天天基金资产配置页（转列基金定期报告，非基金公司授权接口）'
URL='https://fundf10.eastmoney.com/zcpz_{code}.html'
from storage import cache_path as public_cache_path
LABELS={'stock_percent':'股票占净资产','bond_percent':'债券占净资产','cash_percent':'现金占净资产'}
class Tables(HTMLParser):
 def __init__(self):super().__init__();self.tables=[];self.rows=None;self.row=None;self.cell=None;self.blocked=0;self.tooltip_depth=0
 def handle_starttag(self,tag,attrs):
  if self.tooltip_depth:
   if tag=='div':self.tooltip_depth+=1
   return
  if tag=='div' and 'gzpmTips' in (dict(attrs).get('class') or '').split():self.tooltip_depth=1;return
  if tag in ('script','style'):self.blocked+=1;return
  if self.blocked:return
  if tag=='table':self.rows=[]
  elif tag=='tr' and self.rows is not None:self.row=[]
  elif tag in ('td','th') and self.row is not None:self.cell=[]
 def handle_data(self,text):
  if self.cell is not None and not self.blocked and not self.tooltip_depth:self.cell.append(text)
 def handle_endtag(self,tag):
  if self.tooltip_depth:
   if tag=='div':self.tooltip_depth-=1
   return
  if tag in ('script','style'):self.blocked=max(0,self.blocked-1);return
  if self.blocked:return
  if tag in ('td','th') and self.cell is not None:self.row.append(' '.join(''.join(self.cell).split()));self.cell=None
  elif tag=='tr' and self.row is not None:self.rows.append(self.row);self.row=None
  elif tag=='table' and self.rows is not None:self.tables.append(self.rows);self.rows=None

def unavailable(code,reason='尚未读取实际资产配置披露',checked_at=None):
 return dict(version='fund-risk-evidence-v1',code=code,status='unavailable',as_of=None,checked_at=checked_at,source=SOURCE,source_url=URL.format(code=code),reason=reason,
  fields={k:dict(value=None,unit='percent',as_of=None,source_url=URL.format(code=code),checked_at=checked_at) for k in LABELS},
  duration=dict(value=None,unit='years',reason='未取得已核验实际久期；短债名称或历史低波动不等于实际久期。'),
  credit_quality=dict(value=None,reason='未取得完整债券信用评级分布；纯债不等于全部AAA或无信用风险。'),
  leverage=dict(value=None,reason='未取得可核资产负债表与回购融资；债券占净比不等于融资倍数。'))

def parse(html,code,checked_at=None):
 if not isinstance(code,str) or not re.fullmatch(r'\d{6}',code):raise ValueError('风险资料基金代码无效')
 stamp=checked_at or datetime.now(TZ).isoformat(timespec='seconds');result=unavailable(code,checked_at=stamp)
 try:
  at=datetime.fromisoformat(stamp.replace('Z','+00:00'))
  if at.tzinfo is None:raise ValueError('读取时刻缺少时区')
  if not re.search(r'</html\s*>',html,re.I):raise ValueError('资产配置页未完整取得，不能把截断响应当完整披露')
  title=re.search(r'<title\b[^>]*>(.*?)</title\s*>',html,re.S|re.I)
  if not title or set(re.findall(r'(?<!\d)\d{6}(?!\d)',unescape(re.sub('<[^>]*>',' ',title[1]))))!={code}:raise ValueError('资产配置页基金身份不匹配')
  parser=Tables();parser.feed(html);matches=[]
  headers=['报告期','股票占净比','债券占净比','现金占净比']
  for table in parser.tables:
   for i,row in enumerate(table):
    if all(row.count(label)==1 for label in headers):matches.append((row,table[i+1:]));break
  if len(matches)!=1:raise ValueError('未取得唯一的资产配置明细表')
  header,rows=matches[0];parsed={}
  dated=[row for row in rows if row and re.fullmatch(r'\d{4}-\d{2}-\d{2}',row[0])]
  if not dated:raise ValueError('尚无可读取报告期')
  latest=max(row[0] for row in dated)
  for row in dated:
   if row[0]!=latest:continue
   day=date.fromisoformat(row[0])
   if day>at.astimezone(TZ).date():raise ValueError('资产配置报告日在未来')
   if row[0][5:] not in ('03-31','06-30','09-30','12-31'):raise ValueError('资产配置报告期无法核验')
   values={}
   for key,label in zip(LABELS,headers[1:]):
    index=header.index(label)
    if index>=len(row):raise ValueError('资产配置表字段缺失')
    raw=row[index].strip()
    if raw in ('','--','---','—','-','暂无','不适用'):value=None
    else:
     if not re.fullmatch(r'\d+(?:\.\d+)?\s*%',raw):raise ValueError('资产比例单位或格式待核验')
     value=float(raw.rstrip('%').strip())
     if not math.isfinite(value) or not 0<=value<=500:raise ValueError('资产比例超出核验范围')
    values[key]=value
   if row[0] in parsed and parsed[row[0]]!=values:raise ValueError('同报告期资产比例冲突')
   parsed[row[0]]=values
  if not parsed:raise ValueError('尚无可读取报告期')
  day=max(parsed);values=parsed[day]
  if all(v is None for v in values.values()):raise ValueError('最新报告期未披露可核资产比例')
  result.update(status='stale' if (at.astimezone(TZ).date()-date.fromisoformat(day)).days>150 else 'available',as_of=day,reason='按基金定期报告所列占净资产比例；未披露项目不当作零。')
  for key,value in values.items():result['fields'][key].update(value=value,as_of=day)
  if (values['bond_percent'] or 0)>100:result['reason']+=' 债券占净比超过100%，需结合回购融资和资产负债表核验杠杆，不能由此反推精确倍数。'
 except (ValueError,TypeError,IndexError) as exc:result['reason']=str(exc)
 return result

def retain(previous,current):
 """Keep dated evidence after a failed or regressed fetch, without renewing clocks."""
 if not isinstance(previous,dict) or previous.get('code')!=current.get('code') or previous.get('status') not in ('available','stale'):return current
 if current.get('status') in ('available','stale') and (current.get('as_of') or '')>=(previous.get('as_of') or ''):return current
 old=copy.deepcopy(previous);old['last_attempt_at']=current.get('checked_at');old['last_error']=current.get('reason') if current.get('status')=='unavailable' else '新报告期早于已有资料，保留较新披露。';return old

def reusable(profile,code,at):
 if not isinstance(profile,dict) or profile.get('code')!=code or profile.get('status') not in ('available','stale') or profile.get('source_url')!=URL.format(code=code):return False
 try:
  checked=datetime.fromisoformat(profile['checked_at'].replace('Z','+00:00'));current=datetime.fromisoformat(at.replace('Z','+00:00'))
  return checked.tzinfo is not None and current.tzinfo is not None and timedelta(0)<=current-checked<timedelta(days=7) and date.fromisoformat(profile['as_of'])<=current.astimezone(TZ).date()
 except (ValueError,TypeError,KeyError):return False

def public_profiles(path=None):
 """Read the fixed public launch sample; no network, cache writes or user inputs."""
 path=Path(path) if path else public_cache_path('fund_risk_profiles.json')
 try:
  if path.is_symlink() or path.stat().st_size>4_000_000:return {}
  data=json.loads(path.read_text(),parse_constant=lambda v:(_ for _ in ()).throw(ValueError(v)))
  rows=data.get('profiles')
  if not isinstance(rows,dict) or len(rows)>500:return {}
  return rows
 except (OSError,ValueError,TypeError):return {}

def select_profile(fund,public):
 code=fund.get('code');own=fund.get('risk_profile');candidates=[]
 for p in (own,public.get(code)):
  if not isinstance(p,dict) or p.get('code')!=code or p.get('status') not in ('available','stale') or p.get('source_url')!=URL.format(code=code):continue
  try:
   if date.fromisoformat(p['as_of'])>datetime.now(TZ).date():continue
   checked=datetime.fromisoformat(p['checked_at'].replace('Z','+00:00'))
   if checked.tzinfo is None or checked>datetime.now(TZ):continue
   if any(v.get('value') is not None and (isinstance(v.get('value'),bool) or not math.isfinite(float(v['value'])) or not 0<=float(v['value'])<=500) for v in p['fields'].values()):continue
  except (ValueError,TypeError,KeyError,AttributeError):continue
  candidates.append(p)
 if not candidates:return own
 result=copy.deepcopy(max(candidates,key=lambda p:(p['as_of'],p['checked_at'])))
 if (datetime.now(TZ).date()-date.fromisoformat(result['as_of'])).days>150:result['status']='stale'
 return result
