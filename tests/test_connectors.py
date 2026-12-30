import secrets
SYNTHETIC_VALUE_1=secrets.token_urlsafe(24)
SYNTHETIC_VALUE_2=secrets.token_urlsafe(24)
SYNTHETIC_VALUE_3=secrets.token_urlsafe(24)
SYNTHETIC_VALUE_4=secrets.token_urlsafe(24)
SYNTHETIC_VALUE_5=secrets.token_urlsafe(24)
from tests import support
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from datetime import date,datetime,timedelta,timezone
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs,urlparse,urlencode

from app import Store,sync_quotes
from connectors import ConnectorError,canonical,futu_code,position,cash_position,request_json,today,now


class Frame:
    def __init__(self,rows): self.rows=rows
    def to_dict(self,orient): return self.rows


class ConnectorTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(prefix='jiefolio-connectors-')
        self.store=support.ScheduledStore(Path(self.temp.name)/'assets.sqlite3',seed=False)
        self.manager=self.store.integrations
        with self.store.db() as db:
            for curr,rate in [('CNY',1),('HKD',.85),('USD',6.68)]:
                db.execute('INSERT INTO fx VALUES(?,?,?,?,?)',(curr,rate,today(),'fixture',''))
            self.aid=self.store.account(db,'测试账户','USD')
        self.store.capture()

    def tearDown(self): self.temp.cleanup()

    def payload(self,qty=10,price=100,cash=1000,**extras):
        return {'external_id':'account-1234','label':'测试券商 1234','as_of':now(),
            'positions':[position('VOO',qty,price,'USD',today()),position('',1,cash,'USD',today(),cls='cash')],
            'complete':True,'activity':[],'reported_total':qty*price+cash,'report_currency':'USD',**extras}

    def stage_apply(self,payload=None,**kwargs):
        ident=self.manager.stage('schwab',payload or self.payload())
        return ident,self.manager.apply(ident,self.aid,confirmed=True,**kwargs)

    def test_symbol_mapping_does_not_confuse_market(self):
        self.assertEqual(canonical('HK.00941'),'0941.HK')
        self.assertEqual(futu_code('9990.HK'),'HK.09990')
        self.assertEqual(canonical('600036.SH'),'600036.SS')
        self.assertEqual(futu_code('VOO'),'US.VOO')

    def test_unconfigured_connections_do_not_touch_vault_or_positions(self):
        with patch.dict(os.environ, {'HITHINK_FINANCE_API_KEY': ''}, clear=False):
            state=self.manager.state()
        self.assertEqual({p['id'] for p in state['providers']}, {'futu','schwab','tushare','ifind','tos','ths_ledger','hithink'})
        self.assertTrue(all(not p['configured'] for p in state['providers']))
        self.assertFalse((Path(self.temp.name)/'private').exists())
        self.assertEqual(self.store.overview()['positions'],[])

    def test_secret_is_encrypted_masked_and_blank_keeps_value(self):
        self.manager.save('tushare',{'token':'TEST_PRIVATE_TOKEN'})
        self.manager.save('tushare',{'token':''})
        self.assertEqual(self.manager.required('tushare','token'),'TEST_PRIVATE_TOKEN')
        state=json.dumps(self.manager.state())
        self.assertNotIn('TEST_PRIVATE_TOKEN',state)
        self.assertTrue(self.manager.state()['providers'][2]['secret_saved']['token'])
        private=Path(self.temp.name)/'private'
        self.assertNotIn(b'TEST_PRIVATE_TOKEN',(private/'connectors.enc').read_bytes())
        for name in ('connector.key','connectors.enc'):
            self.assertEqual(os.stat(private/name).st_mode&0o777,0o600)
        with self.store.db() as db:
            self.assertNotIn('TEST_PRIVATE_TOKEN',json.dumps([dict(r) for r in db.execute('SELECT * FROM connections')]))

    def test_invalid_callback_and_gateway_config_rejected(self):
        for uri in ('http://127.0.0.1:8182','https://evil.example.invalid/callback','https' + chr(58) + '//user' + chr(64) + '127.0.0.1:8182'):
            with self.assertRaises(ConnectorError): self.manager.save('schwab',{'redirect_uri':uri})
        with self.assertRaises(ConnectorError): self.manager.save('futu',{'port':'80'})

    def test_https_and_official_hosts_only(self):
        for url in ('http://api.tushare.pro','https://evil.example.invalid','https://api.schwabapi.com.evil.example.invalid'):
            with self.assertRaises(ConnectorError): request_json(url)

    def test_schwab_oauth_state_replay_and_refresh(self):
        self.manager.save('schwab',{'client_id':'key','client_secret':'secret'})
        result=self.manager.schwab_start()
        nonce=parse_qs(urlparse(result['url']).query)['state'][0]
        with self.assertRaises(ConnectorError): self.manager.schwab_finish(result['redirect_uri']+'?code=abc&state=wrong')
        callback=result['redirect_uri']+'?'+urlencode({'code':'a/code','state':nonce})
        with patch('connectors.request_json',return_value={'access_token':'at','refresh_token':'rt','expires_in':1800}) as send:
            self.manager.schwab_finish(callback)
            self.assertEqual(send.call_args.args[1]['code'],'a/code')
        with self.assertRaises(ConnectorError): self.manager.schwab_finish(callback)
        self.manager.vault.update('schwab',{'expires_at':0})
        with patch('connectors.request_json',side_effect=[{'access_token':'at2','refresh_token':'rt2','expires_in':1800},[]]) as send:
            self.manager.schwab_request('/trader/v1/accounts/accountNumbers')
            self.assertEqual(send.call_args_list[0].args[1]['grant_type'],'refresh_token')
            self.assertEqual(send.call_args_list[1].kwargs['headers']['Authorization'],'Bearer at2')

    def test_changing_app_invalidates_old_authorization(self):
        self.manager.save('schwab',{'client_id':'key','client_secret':'secret'})
        self.manager.vault.update('schwab',{'refresh_token':'old','access_token':'old'})
        self.manager.save('schwab',{'client_id':'different'})
        self.assertFalse(self.manager.vault.read('schwab')['refresh_token'])

    def test_preview_never_mutates_ledger_or_asset_values(self):
        before=self.store.overview()
        ident=self.manager.stage('schwab',self.payload())
        preview=self.manager.preview(ident,self.aid)
        self.assertFalse(preview['blocked'])
        self.assertEqual(preview['total_cny'],2000*6.68)
        self.assertEqual(self.store.overview()['total'],before['total'])
        self.assertEqual(self.store.overview()['ledger'],before['ledger'])

    def test_initial_takeover_replaces_snapshot_preserves_history_and_is_idempotent(self):
        self.store.save_position({'account_id':self.aid,'name':'旧汇总','currency':'USD','quantity':1,'price':1800,'is_snapshot':True,'quote_date':today()})
        self.store.capture()
        with self.store.db() as db:
            baseline=db.execute('SELECT details FROM portfolio_baseline').fetchone()[0]
        ident,_=self.stage_apply()
        self.assertAlmostEqual(self.store.overview()['total'],2000*6.68)
        count=len(self.store.overview()['ledger'])
        self.manager.apply(ident,self.aid,confirmed=True)
        self.assertEqual(len(self.store.overview()['ledger']),count)
        with self.store.db() as db:
            self.assertEqual(db.execute('SELECT details FROM portfolio_baseline').fetchone()[0],baseline)
            self.assertEqual(db.execute("SELECT active FROM positions WHERE name='旧汇总'").fetchone()[0],0)

    def test_confirmation_is_required_before_first_takeover(self):
        ident=self.manager.stage('schwab',self.payload())
        with self.assertRaises(ConnectorError): self.manager.apply(ident,self.aid)
        self.assertEqual(self.store.overview()['positions'],[])

    def test_partial_or_mismatched_snapshot_cannot_overwrite(self):
        for payload in (self.payload(complete=False),self.payload(reported_total=99999,report_currency='USD')):
            ident=self.manager.stage('schwab',payload)
            self.assertTrue(self.manager.preview(ident)['blocked'])
            with self.assertRaises(ConnectorError): self.manager.apply(ident,self.aid,confirmed=True)

    def test_pure_price_change_preserves_flow_check_but_does_not_reclassify_import(self):
        self.stage_apply()
        self.store.settings({'cashflows_verified':True})
        payload=self.payload(price=110)
        payload['as_of']=now()
        ident=self.manager.stage('schwab',payload)
        self.manager.apply(ident,self.aid,confirmed=True)
        s=self.store.overview()
        self.assertAlmostEqual(s['performance']['estimated_profit'],100*6.68)
        self.assertTrue(s['settings']['cashflows_verified'])
        self.assertFalse(s['performance']['verified'])
        self.assertIsNone(s['performance']['period_return'])
        self.assertTrue(any('未归因' in reason for reason in s['performance']['rate_reasons']))

    def test_unknown_quantity_and_cash_changes_do_not_become_wage_or_profit(self):
        self.stage_apply()
        ident=self.manager.stage('schwab',self.payload(qty=15,cash=1500))
        self.manager.apply(ident,self.aid,confirmed=True)
        s=self.store.overview()
        self.assertAlmostEqual(s['performance']['estimated_profit'],0,places=7)
        self.assertFalse(s['performance']['verified'])
        self.assertEqual(s['performance']['income'],0)

    def test_classification_and_tags_survive_sync(self):
        self.stage_apply()
        p=next(p for p in self.store.overview()['positions'] if p['symbol']=='VOO')
        self.store.save_position({**p,'strategy':'index','investment_style':'core','issuer':'美国宽基'},p['id'])
        ident=self.manager.stage('schwab',self.payload(price=105))
        self.manager.apply(ident,self.aid,confirmed=True)
        p=next(p for p in self.store.overview()['positions'] if p['symbol']=='VOO')
        self.assertEqual((p['strategy'],p['investment_style'],p['issuer']),('index','core','美国宽基'))

    def test_empty_and_old_automatic_snapshots_do_not_erase_holdings(self):
        self.stage_apply(auto_apply=True)
        ident=self.manager.stage('schwab',self.payload(qty=0))
        with self.assertRaises(ConnectorError): self.manager.apply(ident,self.aid,automatic=True,auto_apply=True)
        self.assertEqual(next(p for p in self.store.overview()['positions'] if p['symbol']=='VOO')['quantity'],10)
        payload=self.payload();payload['as_of']=(date.fromisoformat(today())-timedelta(days=1)).isoformat()+'T09:00:00+08:00'
        ident=self.manager.stage('schwab',payload)
        with self.assertRaises(ConnectorError): self.manager.apply(ident,self.aid,confirmed=True)

    def test_futu_and_schwab_cannot_use_tos_cash_only_flag(self):
        for provider in ('futu','schwab'):
            with self.subTest(provider=provider):
                with self.store.db() as db:
                    aid=self.store.account(db,provider,'USD')
                first=self.manager.stage(provider,self.payload())
                self.manager.apply(first,aid,confirmed=True,auto_apply=True)
                empty=self.payload(positions=[cash_position(2000,'USD',today())],
                                   verified_cash_only=True,broker_valuation_total=2000)
                ident=self.manager.stage(provider,empty)
                with self.assertRaisesRegex(ConnectorError,'外部持仓变为空仓，需手动预览确认后才清空现仓'):
                    self.manager.apply(ident,aid,automatic=True,auto_apply=True)
                stock=next(p for p in self.store.overview()['positions'] if p['account_id']==aid and p['symbol'])
                self.assertEqual(stock['quantity'],10)

    def test_automatic_tos_clear_requires_verified_balances_and_matching_cash_row(self):
        from desktop_observations import TOS_PRICE_SOURCE
        original=self.payload(broker_valuation_total=2000)
        original['positions'][0]['quote_source']=TOS_PRICE_SOURCE
        first=self.manager.stage('tos',original)
        self.manager.apply(first,self.aid,confirmed=True,auto_apply=True)
        before=self.store.overview()
        cash=self.payload(positions=[cash_position(2000,'USD',today())],broker_valuation_total=2000)
        verified=dict(cash,verified_cash_only=True)
        for candidate in (cash,dict(verified,verified_cash_only=False),dict(verified,verified_cash_only=1),
                          dict(verified,complete=1),dict(verified,reported_total=2000.051),
                          dict(verified,positions=[]),dict(verified,positions=[cash_position(10,'USD',today())]),
                          dict(verified,positions=[cash_position(-2000,'USD',today())]),
                          dict(verified,positions=[cash_position(0,'USD',today())],reported_total=0,broker_valuation_total=0)):
            with self.subTest(candidate=candidate):
                ident=self.manager.stage('tos',candidate)
                self.assertTrue(self.manager.preview(ident)['blocked'])
                with self.assertRaises(ConnectorError):
                    self.manager.apply(ident,self.aid,confirmed=True)
                with self.assertRaises(ConnectorError):
                    self.manager.apply(ident,self.aid,automatic=True,auto_apply=True)
        for changes in (dict(complete=False),dict(reported_total=None),dict(broker_valuation_total=None)):
            with self.subTest(changes=changes):
                ident=self.manager.stage('tos',dict(verified,**changes))
                with self.assertRaises(ConnectorError):
                    self.manager.apply(ident,self.aid,automatic=True,auto_apply=True)
        yesterday=(date.fromisoformat(today())-timedelta(days=1)).isoformat()
        ident=self.manager.stage('tos',dict(verified,as_of=yesterday+'T09:00:00+08:00'))
        with self.assertRaisesRegex(ConnectorError,'只允许接管今天采集的账户快照'):
            self.manager.apply(ident,self.aid,automatic=True,auto_apply=True)
        after=self.store.overview()
        self.assertEqual(before['positions'],after['positions'])
        self.assertEqual(before['ledger'],after['ledger'])
        self.assertTrue(self.manager.preview(first)['applied'])

    def test_different_external_accounts_cannot_double_manage_local_account(self):
        self.stage_apply()
        ident=self.manager.stage('futu',self.payload(external_id='other'))
        with self.assertRaises(ConnectorError): self.manager.apply(ident,self.aid,confirmed=True)

    def test_unlink_preserves_current_and_historical_assets(self):
        self.stage_apply(auto_apply=True)
        before=self.store.overview()
        self.manager.unlink('schwab','account-1234')
        self.assertEqual(self.manager.state()['links'],[])
        self.assertEqual(self.store.overview()['total'],before['total'])
        self.assertEqual(self.store.overview()['ledger'],before['ledger'])

    def test_duplicate_and_nonfinite_incoming_positions_fail_atomically(self):
        p=self.payload();p['positions'].append(p['positions'][0].copy())
        with self.assertRaises(ConnectorError): self.manager.stage('schwab',p)
        p=self.payload();p['positions'][0]['quantity']=float('nan')
        with self.assertRaises(ConnectorError): self.manager.stage('schwab',p)
        with self.store.db() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM external_snapshots').fetchone()[0],0)

    def test_chinese_fund_file_retains_share_code_and_nav_source(self):
        r=self.manager.import_file('ant','基金代码,基金名称,持有份额,单位净值,币种\n110011,测试基金,100,1.25,CNY\n',today(),kind='fund')
        row=r['snapshots'][0]['positions'][0]
        self.assertEqual((row['symbol'],row['provider']),('110011','fund_nav'))
        self.assertEqual(row['asset_class'],'other')
        ident=r['snapshots'][0]['id'];self.manager.apply(ident,self.aid,confirmed=True)
        self.assertEqual(self.store.overview()['positions'][0]['quote_symbol'],'110011')

    def test_schwab_file_handles_preamble_dollars_cash_and_total(self):
        text='Positions for account xxxx\nSymbol,Description,Qty (Quantity),Price,Market Value,Cost Basis\nVOO,Vanguard,10,$100,"$1,000",$900\nCash & Cash Investments,Cash,--,--,$500,--\nAccount Total,,,,"$1,500",\n'
        r=self.manager.import_file('schwab_file',text,today(),'USD')
        rows=r['snapshots'][0]['positions']
        self.assertEqual(len(rows),2)
        self.assertEqual(rows[1]['asset_class'],'cash')
        self.assertEqual(rows[1]['price'],500)
        self.assertEqual(rows[0]['cost_basis'],900)

    def test_incomplete_statement_and_transaction_csv_are_rejected(self):
        for text in ('Date,Action,Symbol,Quantity,Price\n2026-01-01,Buy,VOO,10,100','代码,份额,市值\n110011,,1000','代码,份额,净值\n,100,1.2'):
            with self.assertRaises(ConnectorError): self.manager.import_file('ant',text,today(),kind='fund')

    def test_wealth_file_does_not_invent_public_quote_provider(self):
        r=self.manager.import_file('cmb','产品代码,产品名称,持有份额,单位净值\n123456,理财产品,100,1.05',today(),kind='wealth')
        p=r['snapshots'][0]['positions'][0]
        self.assertEqual((p['symbol'],p['provider'],p['asset_class']),('123456','manual','wealth'))

    def test_file_classification_is_preserved(self):
        r=self.manager.import_file('ant','symbol,quantity,price,asset_class,strategy\n110011,100,1.25,equity,index',today(),kind='fund')
        p=r['snapshots'][0]['positions'][0]
        self.assertEqual((p['asset_class'],p['strategy']),('equity','index'))

    def test_tushare_fund_quote_uses_unit_nav_and_permission_errors_surface(self):
        self.manager.save('tushare',{'token':'test'})
        self.manager.sources({'fund_source':'tushare'})
        response={'code':0,'data':{'fields':['ts_code','nav_date','unit_nav'],'items':[['110011.OF',today().replace('-',''),1.2]]}}
        with patch('connectors.request_json',return_value=response) as send:
            q=self.manager.quote('fund','110011',lambda _:None)
            self.assertEqual(q[:3],(1.2,today(),'CNY'))
            self.assertEqual(send.call_args.args[1]['api_name'],'fund_nav')
        self.manager.cache.clear()
        with patch('connectors.request_json',return_value={'code':2002,'msg':'token TEST_PRIVATE'}) as send:
            with self.assertRaises(ConnectorError) as error:self.manager.quote('fund','110011',lambda _:None)
            self.assertNotIn('TEST_PRIVATE',str(error.exception))

    def test_narrow_stock_feed_keeps_other_markets_on_public_source(self):
        self.manager.save('schwab',{})
        self.manager.sources({'stock_source':'schwab'})
        self.assertEqual(self.manager.quote('stock','0941.HK',lambda _:('public',)),('public',))

    def test_ifind_token_and_quote_contract(self):
        self.manager.save('ifind',{'refresh_token':'test'})
        self.manager.sources({'stock_source':'ifind'})
        responses=[{'errorcode':0,'data':{'access_token':'short'}},{'errorcode':0,'tables':[{'thscode':'600036.SH','table':{'latest':[30.5],'tradeDate':[today()]}}]}]
        with patch('connectors.request_json',side_effect=responses) as send:
            q=self.manager.quote('stock','600036.SS',lambda _:None)
            self.assertEqual(q[:3],(30.5,today(),'CNY'))
            self.assertEqual(send.call_args.args[1]['codes'],'600036.SH')

    def test_schwab_account_and_cash_are_not_buying_power(self):
        data=[{'securitiesAccount':{'accountNumber':'1234','positions':[{'instrument':{'assetType':'EQUITY','symbol':'VOO'},'longQuantity':10,'shortQuantity':0,'marketValue':1000,'averagePrice':90}], 'currentBalances':{'cashBalance':500,'cashAvailableForTrading':10000,'liquidationValue':1500}}}]
        with patch.object(self.manager,'schwab_request',return_value=data):
            result=self.manager.fetch_schwab()
        self.assertEqual(result[0]['positions'][-1]['price'],500)
        ident=self.manager.stage('schwab',result[0])
        self.assertFalse(self.manager.preview(ident)['blocked'])

    def test_futu_full_account_separates_currency_cash_without_orders(self):
        sdk=SimpleNamespace(TrdEnv=SimpleNamespace(REAL='REAL'),Currency=SimpleNamespace(HKD='HKD'))
        class Context:
            closed=False
            def get_acc_list(self):return 0,Frame([{'acc_id':1,'trd_env':'REAL','acc_type':'CASH','trdmarket_auth':['HK']}])
            def accinfo_query(self,**kw):return 0,Frame([{'currency':'HKD','total_assets':900,'hk_cash':100,'us_cash':0,'cn_cash':0}])
            def position_list_query(self,**kw):return 0,Frame([{'code':'HK.00941','qty':10,'nominal_price':80,'currency':'HKD','average_cost':70,'position_side':'LONG'}])
            def close(self):self.closed=True
        ctx=Context()
        with patch.object(self.manager,'futu',return_value=sdk),patch.object(self.manager,'futu_context',return_value=ctx):
            result=self.manager.fetch_futu()
        self.assertTrue(ctx.closed)
        self.assertEqual(result[0]['positions'][0]['symbol'],'0941.HK')
        ident=self.manager.stage('futu',result[0])
        self.assertFalse(self.manager.preview(ident)['blocked'])

    def test_automatic_mode_does_nothing_until_user_opts_in(self):
        self.stage_apply(auto_apply=False)
        with patch.object(self.manager,'fetch') as fetch:
            self.manager.automatic()
            fetch.assert_not_called()

    def test_broker_valuation_is_not_replaced_by_older_or_same_day_public_quote(self):
        self.manager.save('schwab',{})
        self.stage_apply(auto_apply=True)
        with self.store.db() as db:
            db.execute("UPDATE positions SET sync_error='行情日期早于已有估值' WHERE asset_class='equity'")
        before=self.store.overview()['total']
        for dt in (today(),(date.fromisoformat(today())-timedelta(days=1)).isoformat()):
            with patch.object(self.store.tools,'refresh_market',return_value=[]),patch('app.fetch_json',side_effect=OSError('offline')),patch('app.yahoo_quote',return_value=(999,dt,'USD','public')) as quote:
                sync_quotes(self.store)
                quote.assert_not_called()
            state=self.store.overview()
            self.assertEqual(state['total'],before)
            self.assertTrue(all(p['quote_status']=='broker' for p in state['positions']))
            self.assertEqual(state['health']['errors'],0)

    def test_broker_failure_is_visible_and_preserves_positions(self):
        self.manager.save('schwab',{})
        self.stage_apply(auto_apply=True)
        before=self.store.overview()['total']
        with patch.object(self.store.tools,'refresh_market',return_value=[]),patch.object(self.manager,'fetch_schwab',side_effect=ConnectorError('授权已过期')),patch('app.fetch_json',side_effect=OSError('offline')),patch('app.yahoo_quote') as quote:
            sync_quotes(self.store,refresh_accounts=True)
            quote.assert_not_called()
        state=self.store.overview()
        self.assertEqual(state['total'],before)
        self.assertTrue(all(p['quote_status']=='error' and p['sync_error']=='授权已过期' for p in state['positions']))
        with patch.object(self.store.tools,'refresh_market',return_value=[]),patch.object(self.manager,'fetch_schwab',return_value=[self.payload(price=101)]),patch('app.fetch_json',side_effect=OSError('offline')):
            sync_quotes(self.store,refresh_accounts=True)
        self.assertEqual(self.store.overview()['health']['errors'],0)
        self.assertGreater(self.store.overview()['total'],before)

    def test_disabling_broker_sync_restores_public_quotes(self):
        self.manager.save('schwab',{})
        self.stage_apply(auto_apply=False)
        with patch.object(self.store.tools,'refresh_market',return_value=[]),patch('app.fetch_json',side_effect=OSError('offline')),patch('app.yahoo_quote',return_value=(120,today(),'USD','public')) as quote:
            sync_quotes(self.store)
            quote.assert_called_once_with('VOO')
        holding=next(p for p in self.store.overview()['positions'] if p['symbol']=='VOO')
        self.assertEqual(holding['price'],120)

    def test_missing_broker_total_cannot_pass_completeness_check(self):
        ident=self.manager.stage('schwab',self.payload(reported_total=None))
        self.assertTrue(self.manager.preview(ident)['blocked'])

    def test_futu_profile_uses_api_dividend_dates_without_guessing_amount(self):
        self.manager.save('futu',{})
        self.manager.sources({'stock_source':'futu'})
        class Context:
            def get_market_snapshot(self,codes):
                return 0,Frame([{'code':codes[0],'last_price':80,'update_time':today()+' 15:30:00','dividend_ttm':5,'equity_valid':True,'pe_ttm_ratio':10,'pb_ratio':float('nan')}])
            def get_corporate_actions_dividends(self,code):
                return 0,{'dividend_list':[{'pub_date':today(),'ex_date':today(),'record_date':None,'dividend_payable_date':None,'statement':'特别股息待核对','process':'预案'}]}
            def get_research_analyst_consensus(self,code):
                return 0,{'average':90,'highest':100,'lowest':70,'total':5,'update_time_str':today()}
            def close(self):pass
        with patch.object(self.manager,'futu_context',return_value=Context()):
            p=self.manager.profile('0941.HK',lambda _:None)
        self.assertEqual(p['ttm_dividend'],5)
        self.assertEqual(p['analyst_target']['average'],90)
        self.assertIsNone(p['pb'])
        self.assertEqual(p['dividends'],[],'unparsed statements must not fabricate numeric dividends')
        self.assertIsNone(p['dividend_calendar'][0]['pay_date'])
        json.dumps(p,allow_nan=False)

    def test_missing_vault_key_does_not_overwrite_existing_ciphertext(self):
        self.manager.save('tushare',{'token':'test'})
        private=Path(self.temp.name)/'private'
        before=(private/'connectors.enc').read_bytes()
        (private/'connector.key').unlink()
        with self.assertRaises(ConnectorError):self.manager.vault.read('tushare')
        self.assertEqual((private/'connectors.enc').read_bytes(),before)
        self.assertFalse((private/'connector.key').exists())

    def test_negative_cash_is_a_deducted_liability_in_preview_and_account(self):
        p=self.payload(cash=0,reported_total=800)
        p['positions'][-1]=cash_position(-200,'USD',today())
        ident=self.manager.stage('futu',p)
        preview=self.manager.preview(ident)
        self.assertFalse(preview['blocked'])
        self.assertAlmostEqual(preview['total_cny'],800*6.68)
        self.manager.apply(ident,self.aid,confirmed=True)
        state=self.store.overview()
        debt=next(p for p in state['positions'] if p['asset_class']=='liability')
        self.assertEqual(debt['price'],200)
        self.assertFalse(debt['include_allocation'])
        self.assertEqual(debt['provider'],'manual')
        self.assertAlmostEqual(state['total'],800*6.68)

    def test_cash_can_cross_zero_and_repay_without_duplicate_positions_or_profit(self):
        self.stage_apply()
        cash_id=next(p['id'] for p in self.store.overview()['positions'] if p['asset_class']=='cash')
        for amount in (-200,-100,0,300):
            p=self.payload(cash=0,reported_total=1000+amount)
            p['positions'][-1]=cash_position(amount,'USD',today())
            ident=self.manager.stage('schwab',p)
            self.manager.apply(ident,self.aid,confirmed=True)
            state=self.store.overview()
            self.assertEqual(len(state['positions']),2)
            current=next(p for p in state['positions'] if p['id']==cash_id)
            self.assertEqual(current['asset_class'],'liability' if amount<0 else 'cash')
            self.assertAlmostEqual(state['total'],(1000+amount)*6.68)
            self.assertAlmostEqual(state['performance']['estimated_profit'],0,places=7)

    def test_futu_negative_cash_does_not_hide_readable_holdings(self):
        sdk=SimpleNamespace(TrdEnv=SimpleNamespace(REAL='REAL'),Currency=SimpleNamespace(HKD='HKD'))
        class Context:
            def get_acc_list(self):return 0,Frame([{'acc_id':1,'trd_env':'REAL','acc_type':'MARGIN','acc_status':'ACTIVE','acc_role':'NORMAL'}])
            def accinfo_query(self,**kw):return 0,Frame([{'currency':'HKD','total_assets':700,'hk_cash':-100,'us_cash':0,'cn_cash':0}])
            def position_list_query(self,**kw):return 0,Frame([{'code':'HK.00941','qty':10,'nominal_price':80,'currency':'HKD','average_cost':70,'position_side':'LONG'}])
            def close(self):pass
        with patch.object(self.manager,'futu',return_value=sdk),patch.object(self.manager,'futu_context',return_value=Context()):
            result=self.manager.fetch_futu()
        self.assertEqual(sum(p['asset_class']=='liability' for p in result[0]['positions']),1)
        ident=self.manager.stage('futu',result[0])
        self.assertFalse(self.manager.preview(ident)['blocked'])

    def test_unknown_cash_is_not_invented_as_zero(self):
        for value in ('N/A',None,float('nan')):
            with self.assertRaises(ConnectorError):cash_position(value,'USD',today())

    def test_ths_ledger_oauth_pkce_mcp_sync_preserves_hk_connect_positions(self):
        import hashlib, base64
        from connectors import ConnectorHTTPError
        with self.store.db() as db:
            haitong_id = self.store.account(db, '国泰海通', 'CNY')
            # Pre-existing A-share, CNY cash, and HKD Southbound Stock Connect holding
            self.store.insert_position(db, {
                'account_id': haitong_id, 'name': '旧A股', 'symbol': '600036.SS', 'quote_symbol': '600036.SS',
                'quantity': 100, 'price': 35.0, 'currency': 'CNY', 'cost_basis': 3200.0,
                'provider': 'yahoo', 'quote_date': today(), 'quote_source': 'fixture',
                'is_snapshot': False, 'asset_class': 'equity', 'strategy': 'direct',
                'region': 'CN', 'investment_style': 'dividend', 'issuer': '', 'include_allocation': True,
            })
            self.store.insert_position(db, {
                'account_id': haitong_id, 'name': '人民币现金', 'symbol': '', 'quote_symbol': '',
                'quantity': 1, 'price': 5000.0, 'currency': 'CNY', 'cost_basis': None,
                'provider': 'manual', 'quote_date': today(), 'quote_source': 'fixture',
                'is_snapshot': False, 'asset_class': 'cash', 'strategy': 'other',
                'region': 'CN', 'investment_style': 'other', 'issuer': '', 'include_allocation': True,
            })
            self.store.insert_position(db, {
                'account_id': haitong_id, 'name': '中国移动（港股通）', 'symbol': '0941.HK', 'quote_symbol': '0941.HK',
                'quantity': 500, 'price': 72.0, 'currency': 'HKD', 'cost_basis': 31000.0,
                'provider': 'yahoo', 'quote_date': today(), 'quote_source': 'fixture',
                'is_snapshot': False, 'asset_class': 'equity', 'strategy': 'direct',
                'region': 'CN', 'investment_style': 'dividend', 'issuer': '中国移动', 'include_allocation': True,
            })
        self.store.capture()
        before_profit = self.store.overview()['performance']['estimated_profit']

        with patch('connectors.request_json', return_value={'client_id': 'dyn-ths-client'}) as reg_mock:
            started = self.manager.ths_ledger_start('https://ledger.example.invalid')
        self.assertEqual(started['redirect_uri'], 'https://ledger.example.invalid/ths-oauth-callback')
        q = parse_qs(urlparse(started['url']).query)
        self.assertEqual(q['scope'], ['tools.read'])
        self.assertEqual(q['code_challenge_method'], ['S256'])
        verifier = self.manager.vault.read('ths_ledger')['code_verifier']
        expected_challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b'=').decode()
        self.assertEqual(q['code_challenge'], [expected_challenge])

        with self.assertRaises(ConnectorError):
            self.manager.ths_ledger_finish(started['redirect_uri'] + '?code=ok&state=wrong')

        cb = started['redirect_uri'] + '?' + urlencode({'code': 'auth-code-1', 'state': q['state'][0]})
        with patch('connectors.request_json', return_value={'access_token': SYNTHETIC_VALUE_1, 'refresh_token': 'ths-rt-1', 'expires_in': 1800, 'scope': 'tools.read'}):
            self.manager.ths_ledger_finish(cb)
        # Replay must be rejected
        with self.assertRaises(ConnectorError):
            self.manager.ths_ledger_finish(cb)

        # Force 401 on first MCP call to verify refresh_token rotation
        calls = []
        def fake_mcp_rpc(token, rpc_body, headers_extra=None, method='POST'):
            calls.append((token, method, None if rpc_body is None else rpc_body.get('method'), None if rpc_body is None else rpc_body.get('params')))
            if token == SYNTHETIC_VALUE_1:
                raise ConnectorHTTPError('401', 401)
            if method == 'DELETE' or rpc_body is None or 'id' not in rpc_body:
                return {}, 'sess-1'
            if rpc_body['method'] == 'initialize':
                return {'protocolVersion': '2025-11-25'}, 'sess-1'
            tool_name = rpc_body['params']['name']
            if tool_name == 'promptAccountSelection':
                return {'structuredContent': {'fund_key': [{'id': 'ht-888', 'name': '海通证券', 'lastSyncTime': now()}]}}, 'sess-1'
            if tool_name == 'queryStockPosition':
                return {'content': [{'type': 'text', 'text': json.dumps({
                    'currency': 'CNY',
                    'holdings': [
                        # Dividend-diluted negative costPrice + valid A-share
                        {'stockCode': '601088', 'stockName': '中国神华', 'holdQuantity': '1000', 'costPrice': '-1.25', 'currentPrice': '40.00', 'marketValue': '40000'},
                        # On-exchange ETF -> index strategy
                        {'stockCode': '510880', 'stockName': '红利ETF', 'holdQuantity': '2000', 'costPrice': '3.00', 'currentPrice': '3.20', 'marketValue': '6400'},
                        # Closed 0-share row -> skipped cleanly
                        {'stockCode': '600900', 'stockName': '长江电力', 'holdQuantity': '0', 'costPrice': '25.00', 'currentPrice': '28.00', 'marketValue': '0'},
                    ],
                    'availableFunds': '12600.50',
                    'totalMarketValue': '46400.00',
                    'totalAsset': '59000.50',
                    'totalLiability': '0',
                })}]}, 'sess-1'
            raise AssertionError(tool_name)

        with patch('connectors.ths_mcp_rpc', side_effect=fake_mcp_rpc), \
             patch('connectors.request_json', return_value={'access_token': SYNTHETIC_VALUE_2, 'refresh_token': 'ths-rt-2', 'expires_in': 1800, 'scope': 'tools.read'}):
            fetched = self.manager.fetch('ths_ledger')

        self.assertEqual(len(fetched['snapshots']), 1)
        snap = fetched['snapshots'][0]
        self.assertFalse(snap['blocked'], snap['error'])
        preview_with_acc = self.manager.preview(snap['id'], haitong_id)
        self.assertEqual(preview_with_acc['existing_count'], 2)  # Only 2 CNY rows counted for replacement
        self.assertEqual(preview_with_acc['preserved_non_cny_count'], 1)  # HKD row preserved

        self.manager.apply(snap['id'], haitong_id, confirmed=True, auto_apply=True)
        ov = self.store.overview()
        ht_positions = [p for p in ov['positions'] if p['account_id'] == haitong_id]
        symbols = {p['symbol']: p for p in ht_positions}
        self.assertIn('0941.HK', symbols, 'HKD Southbound Stock Connect position must remain intact')
        self.assertIsNone(symbols['0941.HK']['account_sync_provider'], 'HKD position keeps independent quote refresh')
        self.assertIn('601088.SS', symbols)
        self.assertIsNone(symbols['601088.SS']['cost_basis'], 'negative diluted cost must not crash or invent positive cost')
        self.assertEqual(symbols['601088.SS']['account_sync_provider'], 'ths_ledger')
        self.assertEqual(symbols['510880.SS']['strategy'], 'index')
        self.assertNotIn('600036.SS', symbols, 'old CNY A-share replaced cleanly')
        self.assertNotIn('600900.SS', symbols, '0-share closed row skipped')
        cny_cash = next(p for p in ht_positions if p['asset_class'] == 'cash' and p['currency'] == 'CNY')
        self.assertAlmostEqual(cny_cash['native_value'], 12600.50)
        # Net worth equals USD test account (0) + CNY 59000.50 + HKD (500 * 72 * 0.85 = 30600) = 89600.50, and estimated_profit == 0!
        self.assertAlmostEqual(ov['total'], 59000.50 + 500 * 72.0 * 0.85)
        self.assertAlmostEqual(ov['performance']['estimated_profit'], before_profit, places=6)

        self.assertEqual(self.manager.managed_accounts()[haitong_id]['provider'],'ths_ledger')

    def test_ths_ledger_syncs_hk_stock_connect_in_hkd_and_reconciles_cny_total(self):
        with self.store.db() as db:
            haitong_id = self.store.account(db, '国泰海通（同花顺）', 'CNY')
            self.store.insert_position(db, {
                'account_id': haitong_id, 'name': '美团-W', 'symbol': '3690.HK', 'quote_symbol': '3690.HK',
                'quantity': 400, 'price': 70.0, 'currency': 'HKD', 'cost_basis': None,
                'provider': 'yahoo', 'quote_date': today(), 'quote_source': 'fixture',
                'is_snapshot': False, 'asset_class': 'equity', 'strategy': 'direct',
                'region': 'CN', 'investment_style': 'growth', 'issuer': '美团', 'include_allocation': True,
            })
            self.store.insert_position(db, {
                'account_id': haitong_id, 'name': '国泰海通 · 现金', 'symbol': '', 'quote_symbol': '',
                'quantity': 1, 'price': 20000.0, 'currency': 'CNY', 'cost_basis': None,
                'provider': 'manual', 'quote_date': '2026-11-07', 'quote_source': 'fixture',
                'is_snapshot': False, 'asset_class': 'cash', 'strategy': 'other',
                'region': 'CN', 'investment_style': 'other', 'issuer': '', 'include_allocation': True,
            })
        self.store.capture()
        before_profit = self.store.overview()['performance']['estimated_profit']
        self.manager.save('ths_ledger', {})
        self.manager.vault.update('ths_ledger', {'client_id': 'cid', 'access_token': SYNTHETIC_VALUE_3, 'refresh_token': 'rt', 'expires_at': time.time() + 3600})

        def fake_mcp_rpc(token, rpc_body, headers_extra=None, method='POST'):
            if method == 'DELETE' or rpc_body is None or 'id' not in rpc_body:
                return {}, 'sess-hk'
            if rpc_body['method'] == 'initialize':
                return {'protocolVersion': '2025-11-25'}, 'sess-hk'
            name = rpc_body['params']['name']
            if name == 'promptAccountSelection':
                return {'structuredContent': {'fund_key': [{'id': '121', 'name': '股票账户', 'lastSyncTime': now()}]}}, 'sess-hk'
            return {'structuredContent': {
                'availableFunds': '27335.7200',
                'totalMarketValue': '24435.0900',
                'totalAsset': '51770.8100',
                'totalLiability': '0',
                'holdings': [{
                    'stockCode': '03690', 'stockName': '美团-W', 'holdQuantity': '400',
                    'currentPrice': '71.3500', 'costPrice': '112.1785', 'holdRate': '-0.3639',
                    'marketValue': '24435.0900',
                }],
            }}, 'sess-hk'

        with patch('connectors.ths_mcp_rpc', side_effect=fake_mcp_rpc):
            fetched = self.manager.fetch('ths_ledger')
        snap = fetched['snapshots'][0]
        self.assertFalse(snap['blocked'], snap['error'])
        self.assertAlmostEqual(snap['reconciliation_difference_native'], 0.0, places=4)
        self.manager.apply(snap['id'], haitong_id, confirmed=True, auto_apply=True)
        ov = self.store.overview()
        rows = [p for p in ov['positions'] if p['account_id'] == haitong_id]
        hk = next(p for p in rows if p['symbol'] == '3690.HK')
        self.assertEqual(hk['currency'], 'HKD')
        self.assertEqual(hk['quantity'],400)
        self.assertAlmostEqual(hk['price'], 71.35)
        self.assertAlmostEqual(hk['unit_cost'], 112.1785)
        self.assertEqual(hk['issuer'], '美团', 'existing custom issuer metadata preserved')
        self.assertEqual(hk['account_sync_provider'], 'ths_ledger')
        cash = next(p for p in rows if p['asset_class'] == 'cash')
        self.assertAlmostEqual(cash['price'], 27335.72)
        self.assertAlmostEqual(ov['performance']['estimated_profit'], before_profit, places=6)

    def test_ths_mixed_account_survives_retry_and_invalid_snapshots_without_duplicate_assets(self):
        from app import daily_update, TZ
        with self.store.db() as db:
            aid = self.store.account(db, '模拟国泰海通', 'CNY')
            self.store.put_setting(db, 'legacy_binding_richeasy', dict(
                account_id=aid, enabled=True, request_id='queued', last_error='旧缓存不可用',
                last_observation={'positions':[{'symbol':'00941.HK','quantity':900}]}))
        self.manager.save('ths_ledger', {})
        self.manager.vault.update('ths_ledger', {'access_token':SYNTHETIC_VALUE_4})
        ashare = dict(stockCode='600000', holdQuantity=100, currentPrice=10, costPrice=9, marketValue=1000)
        etf = dict(stockCode='510300', holdQuantity=200, currentPrice=3, costPrice=2, marketValue=600)
        hk = dict(stockCode='00941', holdQuantity=100, currentPrice=12.5, costPrice=10, holdRate=.25, marketValue=1000)
        data = dict(currency='CNY', holdings=[ashare,etf,hk], availableFunds=500,
                    totalAsset=3100, totalMarketValue=2600, totalLiability=0)
        upload = (datetime.fromisoformat(now())-timedelta(minutes=1)).isoformat()

        def call_tool(name, args):
            if name=='promptAccountSelection':
                return {'fund_key':[{'id':'test-book', 'name':'测试账本', 'lastSyncTime':upload}]}
            self.assertEqual(name,'queryStockPosition')
            self.assertEqual(args['fundKey'],'test-book')
            return data

        def digest():
            ov = self.store.overview()
            self.assertEqual(len(ov['positions']),4)
            self.assertEqual({p['account_sync_provider'] for p in ov['positions']},{'ths_ledger'})
            self.assertEqual(ov['total'],500+1000+600+100*12.5*.85)
            self.assertNotIn('richeasy',json.dumps(ov))
            return {p['symbol']:(p['id'],p['currency'],p['quantity'],p['price'],p['cost_basis'])
                    for p in ov['positions']}

        at = datetime(2026,11,6,9,5,tzinfo=TZ)
        with patch.object(self.manager,'ths_mcp_call',side_effect=lambda load:load(call_tool)) as mcp, \
             patch.object(self.manager,'quote') as quote, \
             patch.object(self.manager,'prime_stock_quotes'), patch.object(self.store.tools,'refresh_market',return_value=[]), \
             patch('app.fetch_fx_rates',return_value=(today(),{'USD':6.68,'HKD':.85},'fixture')), \
             patch('app.market_radar.refresh',return_value=[]):
            snap = self.manager.fetch('ths_ledger')['snapshots'][0]
            self.assertFalse(snap['blocked'])
            self.assertEqual(snap['reconciliation_difference_native'],0)
            self.assertEqual(snap['valuation_difference_cny'],62.5)
            self.manager.apply(snap['id'],aid,confirmed=True,auto_apply=True)
            before = digest()
            self.assertEqual(before['600000.SS'][1:],('CNY',100,10,900))
            self.assertEqual(before['510300.SS'][1:],('CNY',200,3,400))
            self.assertEqual(before['0941.HK'][1:],('HKD',100,12.5,1000))
            self.assertEqual(before[''][1:4],('CNY',1,500))
            ledger = self.store.overview()['ledger']
            # Failed scheduled read and its one retry must use the official source alone.
            mcp.side_effect = ConnectorError('模拟官方连接失败')
            self.assertTrue(daily_update(self.store,at))
            self.assertEqual(digest(),before)
            self.assertEqual(self.store.overview()['health']['errors'],4)
            mcp.side_effect = lambda load:load(call_tool)
            self.assertTrue(daily_update(self.store,at+timedelta(hours=1)))
            self.assertFalse(daily_update(self.store,at+timedelta(hours=2)))
            self.assertEqual(mcp.call_count,3)
            self.assertEqual(self.store.overview()['health']['errors'],0)
            self.assertEqual(digest(),before)
            for invalid in (dict(totalAsset=9000),dict(availableFunds=None),
                            dict(holdings=[ashare,etf,dict(hk,currentPrice=None)]),
                            dict(holdings=[ashare,etf,hk,dict(hk,stockCode='0941.HK')])):
                with self.subTest(invalid=invalid), patch.dict(data,invalid):
                    self.manager.automatic()
                    self.assertEqual(self.store.overview()['health']['errors'],4)
                    self.assertEqual(digest(),before)
            self.manager.automatic()
            self.assertEqual(digest(),before)
            self.assertEqual(self.store.overview()['ledger'],ledger)
            self.assertEqual(self.manager.vault.read('ths_ledger')['access_token'],SYNTHETIC_VALUE_4)
            self.assertEqual(self.store.overview()['health']['errors'],0)
            # A valid changed snapshot updates the original rows, including the HKD cost.
            upload = now()
            hk.update(holdQuantity=200, currentPrice=15, costPrice=12, marketValue=2400)
            data.update(availableFunds=300, totalAsset=4300, totalMarketValue=4000)
            self.manager.automatic()
            changed = self.store.overview()
            self.assertEqual(changed['total'],300+1000+600+200*15*.85)
            self.assertEqual(len(changed['positions']),4)
            self.assertEqual({p['symbol']:p['id'] for p in changed['positions']},
                             {symbol:row[0] for symbol,row in before.items()})
            holding = next(p for p in changed['positions'] if p['currency']=='HKD')
            self.assertEqual((holding['quantity'],holding['price'],holding['unit_cost']),(200,15,12))
            self.assertEqual(next(p['native_value'] for p in changed['positions'] if p['asset_class']=='cash'),300)
            quote.assert_not_called()

    def test_retired_desktop_settings_do_not_interfere_with_other_automatic_connections(self):
        with self.store.db() as db:
            self.store.put_setting(db,'legacy_binding_richeasy',{'enabled':True,'request_id':'old'})
            for provider in ('futu','tos','schwab','ths_ledger'):
                aid=self.store.account(db,provider,'CNY' if provider=='ths_ledger' else 'USD')
                db.execute('INSERT INTO account_links VALUES(?,?,?,1,NULL)',(provider,'fixture',aid))
        with patch.object(self.manager,'fetch',return_value={'snapshots':[]}) as fetch:
            self.manager.automatic()
        self.assertCountEqual([c.args[0] for c in fetch.call_args_list],['futu','schwab','ths_ledger'])

    def test_hithink_financial_api_stock_etf_fund_and_valuation_profile(self):
        self.manager.save('hithink', {'api_key': SYNTHETIC_VALUE_5})
        self.manager.sources({'stock_source': 'hithink', 'fund_source': 'hithink'})
        ts_ms = int(datetime.now(timezone.utc).timestamp() * 1000)

        def fake_request(url, body=None, headers=None, form=False, method=None):
            self.assertEqual(headers.get('X-api-key'), SYNTHETIC_VALUE_5)
            if '/api/a-share/prices/snapshot' in url:
                return {'code': 0, 'message': 'success', 'data': {'timestamp': ts_ms, 'total': 1, 'item': [{'thscode': '600519.SH', 'last_price': 1520.5}]}}
            if '/api/fund/market/snapshot' in url:
                return {'code': 0, 'message': 'success', 'data': {'timestamp': ts_ms, 'item': [{'thscode': '510300.SH', 'last_price': 4.125}]}}
            if '/api/fund/performance/nav-snapshot' in url:
                return {'code': 0, 'message': 'success', 'data': {'item': [{'thscode': '110011.OF', 'unit_nav': 5.4321, 'nav_date': ts_ms}]}}
            if '/api/a-share/valuations/snapshot' in url:
                return {'code': 0, 'message': 'success', 'data': {'timestamp': ts_ms, 'total': 1, 'item': [{'thscode': '600519.SH', 'pe_ttm': 21.4, 'pb_mrq': 7.8}]}}
            raise AssertionError(url)

        with patch('connectors.request_json', side_effect=fake_request):
            self.assertIn('连接正常', self.manager.test('hithink')['message'])
            primed = self.manager.prime_stock_quotes(['600519.SS', '510300.SS', 'VOO'])
            self.assertEqual(primed['cached'], 2)
            sq = self.manager.quote('stock', '600519.SS', lambda _: (_ for _ in ()).throw(AssertionError('should use hithink')))
            self.assertEqual(sq[0], 1520.5)
            self.assertEqual(sq[2], 'CNY')
            eq = self.manager.quote('stock', '510300.SS', lambda _: (_ for _ in ()).throw(AssertionError('should use hithink etf')))
            self.assertEqual(eq[0], 4.125)
            # Non-CNY markets transparently fall back to public quote source
            uq = self.manager.quote('stock', 'VOO', lambda s: (510.0, today(), 'USD', 'Yahoo'))
            self.assertEqual(uq[0], 510.0)
            fq = self.manager.quote('fund', '110011', lambda _: (_ for _ in ()).throw(AssertionError('should use hithink fund')))
            self.assertEqual(fq[0], 5.4321)
            prof = self.manager.profile('600519.SS', lambda _: {'ttm_dividend': 51.0, 'ttm_as_of': today(), 'history_complete': True, 'split_warning': False, 'dividends': [], 'dividend_calendar': [], 'history_error': '', 'calendar_error': '', 'analyst_target': {}})
            self.assertEqual(prof['price'], 1520.5)
            self.assertEqual(prof['pe_ttm'], 21.4)
            self.assertEqual(prof['pb'], 7.8)


if __name__=='__main__':unittest.main()
