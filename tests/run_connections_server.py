"""Local demo with entirely simulated connections."""
import secrets
SYNTHETIC_VALUE_1=secrets.token_urlsafe(24)
SYNTHETIC_VALUE_2=secrets.token_urlsafe(24)
import json
import runpy
import sys
from pathlib import Path

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import connectors



def fake_request(url,body=None,headers=None,form=False):
    if url.endswith('/oauth/token'):
        return {'access_token':SYNTHETIC_VALUE_1,'refresh_token':'SIMULATED_REFRESH','expires_in':1800}
    if '/accounts/accountNumbers' in url:
        return [{'accountNumber':'SIMULATED1234','hashValue':'SIMULATED_HASH'}]
    if '/transactions?' in url:
        return [{'activityId':'SIMULATED_DIVIDEND','tradeDate':connectors.today(),'type':'DIVIDEND_OR_INTEREST','netAmount':5,'description':'模拟分红凭证','transferItems':[]}]
    if '/accounts?fields=positions' in url:
        return [{'securitiesAccount':{'accountNumber':'SIMULATED1234','positions':[{'instrument':{'symbol':'VOO','assetType':'EQUITY','description':'模拟标普ETF'},'longQuantity':10,'shortQuantity':0,'averagePrice':90,'marketValue':1000}], 'currentBalances':{'cashBalance':500,'liquidationValue':1500}}}]
    if 'api.tushare.pro' in url:
        return {'code':0,'data':{'fields':['ts_code','nav_date','unit_nav'],'items':[['110011.OF',connectors.today().replace('-',''),1.2]]}}
    if url.endswith('get_access_token'):
        return {'errorcode':0,'data':{'access_token':SYNTHETIC_VALUE_2}}
    if url.endswith('real_time_quotation'):
        return {'errorcode':0,'tables':[{'thscode':body['codes'],'table':{'latest':[30],'tradeDate':[connectors.today()]}}]}
    raise ValueError('No simulated response for this endpoint; network calls are disabled.')


connectors.request_json=fake_request
runpy.run_path(str(Path(__file__).with_name('run_browser_server.py')),run_name='__main__')
