"""Display names and locally bundled issuer logos. Never infer a security from a similar name."""
import re


def clean_name(name):
 name=str(name or '')
 name=re.sub(r'（2款，按总金额统计）','',name)
 name=re.sub(r'底层待穿透|待穿透|待确认份额|份额待确认|在途(?:状态)?|待拆分','',name)
 name=re.sub(r'[（(【\[]\s*[）)】\]]','',name)
 name=re.sub(r'\s*[·•]\s*',' · ',name)
 return re.sub(r'\s+',' ',name).strip(' ·—-，,;；')


def identity(p):
 name=p.get("name","")
 display=clean_name(name)
 cls=p.get("asset_class")
 fallback="restricted" if cls=="restricted" else "liability" if cls=="liability" else "cash" if cls in ("cash","money_market") else "bank" if cls=="wealth" else "stock" if cls=="equity" and p.get("strategy")=="direct" else "fund"
 logo='/logos/generic-'+fallback+'.svg'
 return dict(display_name=display,full_name=clean_name(name),brand=None,brand_name='',logo=logo,logo_role='产品类型图标',logo_source=None,logo_homepage=None,fallback=logo)
