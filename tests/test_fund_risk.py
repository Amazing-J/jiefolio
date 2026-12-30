"""Risk disclosures retain report identity and never invent duration or leverage."""
from datetime import datetime,timezone,timedelta
import copy,unittest
import fund_risk as r
AT='2026-11-15T20:00:00+08:00'
def page(code='003358',rows=None,header=None):
 header=header or ['报告期','股票占净比','债券占净比','现金占净比','净资产（亿元）']
 rows=rows if rows is not None else [['2026-09-30','0.00%','123.45%','5.00%','1.2']]
 return '<html><title>合成债券('+code+')基金资产配置</title><table><tr>'+''.join('<th>'+x+'</th>' for x in header)+'</tr>'+''.join('<tr>'+''.join('<td>'+x+'</td>' for x in row)+'</tr>' for row in rows)+'</table></html>'
class RiskTests(unittest.TestCase):
 def test_real_zero_and_above_100_are_not_unknown_or_leverage(self):
  out=r.parse(page(),'003358',AT)
  self.assertEqual(out['status'],'available');self.assertEqual(out['as_of'],'2026-09-30')
  self.assertEqual(out['fields']['stock_percent']['value'],0)
  self.assertEqual(out['fields']['bond_percent']['value'],123.45)
  self.assertIsNone(out['duration']['value']);self.assertIsNone(out['credit_quality']['value']);self.assertIsNone(out['leverage']['value'])
  self.assertIn('不能由此反推',out['reason'])
 def test_missing_is_not_zero(self):
  out=r.parse(page(rows=[['2026-09-30','---','80.00%','--','1']]),'003358',AT)
  self.assertIsNone(out['fields']['stock_percent']['value']);self.assertIsNone(out['fields']['cash_percent']['value'])
 def test_wrong_identity_has_no_numbers(self):
  out=r.parse(page('000198'),'003358',AT);self.assertEqual(out['status'],'unavailable');self.assertTrue(all(v['value'] is None for v in out['fields'].values()))
 def test_title_required_not_an_unrelated_link(self):
  html=page('000198').replace('</html>','<a href="003358.html">003358</a></html>')
  self.assertEqual(r.parse(html,'003358',AT)['status'],'unavailable')
 def test_latest_report_never_uses_today_as_report_date(self):
  out=r.parse(page(rows=[['2026-06-30','1%','90%','5%','1'],['2026-09-30','2%','91%','6%','1']]),'003358',AT)
  self.assertEqual(out['as_of'],'2026-09-30');self.assertEqual(out['fields']['stock_percent']['value'],2);self.assertEqual(out['checked_at'],AT)
 def test_future_invalid_quarter_and_conflicting_duplicate_fail_closed(self):
  for rows in [[['2026-12-31','0%','90%','5%','1']],[['2026-09-29','0%','90%','5%','1']],[['2026-09-30','0%','90%','5%','1'],['2026-09-30','1%','90%','5%','1']]]:
   with self.subTest(rows=rows):self.assertEqual(r.parse(page(rows=rows),'003358',AT)['status'],'unavailable')
 def test_bad_units_nonfinite_negative_and_extreme_fail_closed(self):
  for value in ['90','NaN%','Infinity%','-1%','501%','<script>99%</script>']:
   out=r.parse(page(rows=[['2026-09-30','0%',value,'5%','1']]),'003358',AT)
   if value=='<script>99%</script>':self.assertIsNone(out['fields']['bond_percent']['value'])
   else:self.assertEqual(out['status'],'unavailable')
 def test_swapped_headers_use_labels_and_multiple_tables_fail(self):
  out=r.parse(page(rows=[['2026-09-30','90%','5%','1%','1']],header=['报告期','债券占净比','现金占净比','股票占净比','净资产（亿元）']),'003358',AT)
  self.assertEqual(out['fields']['stock_percent']['value'],1)
  self.assertEqual(r.parse(page()+page(),'003358',AT)['status'],'unavailable')
 def test_old_disclosure_is_marked_stale(self):
  self.assertEqual(r.parse(page(rows=[['2025-12-31','0%','90%','5%','1']]),'003358',AT)['status'],'stale')
 def test_latest_quarter_can_follow_old_nonstandard_initial_report(self):
  out=r.parse(page(rows=[['2026-09-30','0%','133.51%','0.03%','1'],['2020-07-23','0%','80%','5%','1']]),'003358',AT)
  self.assertEqual(out['status'],'available');self.assertEqual(out['fields']['bond_percent']['value'],133.51)
 def test_tooltip_text_and_incomplete_document_never_become_values(self):
  html=page().replace('<th>债券占净比</th>',"<th>债券占净比<img src='x'><div class='gzpmTips'><span>融资说明<div>更多文字</div></span></div></th>")
  self.assertEqual(r.parse(html,'003358',AT)['fields']['bond_percent']['value'],123.45)
  self.assertEqual(r.parse(page().replace('</html>',''),'003358',AT)['status'],'unavailable')
 def test_failure_and_regression_keep_original_clocks_and_do_not_mutate(self):
  old=r.parse(page(),'003358',AT);before=copy.deepcopy(old)
  failed=r.unavailable('003358','公开页暂不可读','2026-11-16T20:00:00+08:00');out=r.retain(old,failed)
  self.assertEqual(out['as_of'],old['as_of']);self.assertEqual(out['checked_at'],AT);self.assertEqual(out['last_error'],'公开页暂不可读');self.assertEqual(old,before)
  older=r.parse(page(rows=[['2026-06-30','0%','90%','5%','1']]),'003358','2026-11-16T20:00:00+08:00')
  self.assertEqual(r.retain(old,older)['as_of'],'2026-09-30')
 def test_weekly_reuse_and_identity_fence(self):
  old=r.parse(page(),'003358',AT)
  self.assertTrue(r.reusable(old,'003358','2026-11-21T20:00:00+08:00'))
  for code,at in [('003358','2026-11-22T20:00:00+08:00'),('000198',AT),('003358','2026-11-14T20:00:00+08:00')]:self.assertFalse(r.reusable(old,code,at))
if __name__=='__main__':unittest.main()
