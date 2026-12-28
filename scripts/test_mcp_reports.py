import json
import unittest
from app.services.tally.tally_connector import TallyError
from app.services.tally.tally_mcp_reports import dates,display,report_catalog,LABELS
from app.services.tally.tally_mcp import CONTRACTS

def reply(value):return {'content':[{'type':'text','text':json.dumps(value)}]}

class Reports(unittest.TestCase):
    def purchase(self,period='October',debit='-5950',credit='',net='-5950'):
        return {'ENVELOPE':{'DSPPERIOD':period,'DSPACCINFO':{'DSPDRAMT':{'DSPDRAMTA':debit},'DSPCRAMT':{'DSPCRAMTA':credit},'DSPCLAMT':{'DSPCLAMTA':net}}}}
    def test_native_purchase_monthly_summary_readable(self):
        view=display(reply(self.purchase()),'get_purchase_register')
        self.assertEqual(view['rows'],[['October','₹5,950.00','','₹5,950.00 Dr']])
        self.assertEqual(view['columns'],['Month','Debit amount','Credit amount','Closing balance (Tally cumulative)'])
        self.assertIn('not individual vouchers',view['note'])
    def test_purchase_precision_zero_and_credit_are_preserved(self):
        view=display(reply(self.purchase(debit='-123456789012345.1234',credit='0',net='0')),'get_purchase_register')
        self.assertEqual(view['rows'][0][1:],['₹12,34,56,78,90,12,345.1234','₹0.00','₹0.00'])
    def test_purchase_multiple_months_require_matching_columns(self):
        value=self.purchase();entry=value['ENVELOPE']['DSPACCINFO']
        value['ENVELOPE']['DSPPERIOD']=['October','November']
        with self.assertRaises(TallyError):display(reply(value),'get_purchase_register')
        value['ENVELOPE']['DSPACCINFO']=[entry,entry]
        self.assertEqual(display(reply(value),'get_purchase_register')['total_rows'],2)
    def test_purchase_invalid_amount_or_missing_column_blocks(self):
        for value in (self.purchase(debit='NaN'),self.purchase(debit='1e9'),{'ENVELOPE':{'DSPPERIOD':'October'}}):
            with self.assertRaises(TallyError):display(reply(value),'get_purchase_register')
    def test_every_read_has_a_label_and_form_contract(self):
        expected={k for k,v in CONTRACTS.items() if v['category']=='read'}
        self.assertEqual(expected,set(LABELS));self.assertEqual(len(report_catalog()),26)
    def test_dates_explicit_and_ordered(self):
        self.assertEqual(dates({'from':'2026-04-01','to':'09-10-2026'}),{'from':'01-04-2026','to':'09-10-2026'})
        self.assertEqual(dates({}),{})
        for args in ({'asOf':'31-02-2026'},{'asOf':'today'},{'from':'2026-10-10','to':'2026-10-09'}):
            with self.assertRaises(TallyError):dates(args)
    def test_native_master_rows_and_financial_strings(self):
        result=display(reply({'DATA':{'ROW':[{'NAME':'Cash','CLOSINGBALANCE':'123456789012345.12'},{'NAME':'Supplier','CLOSINGBALANCE':0}]}}),'get_ledgers')
        self.assertEqual(result['total_rows'],2);self.assertEqual(result['rows'][0][1],'123456789012345.12')
    def test_empty_rows_do_not_claim_zero_balances(self):
        result=display(reply({'rows':[]}),'get_stock_summary');self.assertEqual(result['rows'],[])
    def test_balance_sheet_never_pairs_mismatching_arrays(self):
        with self.assertRaises(TallyError):display(reply({'ENVELOPE':{'BSNAME':[{},{}],'BSAMT':[{}]}}),'get_balance_sheet')
    def test_tally_zero_amount_is_preserved(self):
        result=display(reply({'ENVELOPE':{'BSNAME':[{'DSPACCNAME':{'DSPDISPNAME':'Cash'}}],'BSAMT':[{'BSMAINAMT':0,'BSSUBAMT':99}]}}),'get_balance_sheet')
        self.assertEqual(result['rows'][0][1],'₹0.00')
    def test_error_payload_not_report(self):
        for value in ({'ENVELOPE':{'LINEERROR':'invalid'}},{'ERROR':'rejected'}):
            with self.assertRaises(TallyError):display(reply(value),'get_ledgers')
    def test_unstructured_reply_rejected(self):
        with self.assertRaises(TallyError):display({'content':[{'type':'text','text':'not a report'}]},'get_ledgers')
    def test_unknown_nested_shape_keeps_source_values(self):
        result=display(reply({'ENVELOPE':{'DATA':{'Amounts':[10,20]}}}),'get_cash_flow')
        self.assertEqual(result['rows'],[['["10", "20"]']])
    def test_pr2_all_nine_formatters_empty_envelope_and_csv_safety(self):
        from app.services.tally.tally_mcp_reports import _fmt_inr_indian, FORMAT_VERSION
        self.assertEqual(FORMAT_VERSION,'v3')
        with self.assertRaises(ValueError):_fmt_inr_indian('-100',show_sign='minus')
        self.assertEqual(_fmt_inr_indian('(-)385270',show_sign='drcr'),'₹3,85,270.00 Dr')
        # Empty ENVELOPE: null -> 0 rows
        empty=display(reply({'ENVELOPE':None}),'get_bills_receivable')
        self.assertEqual(empty['rows'],[]);self.assertEqual(empty['total_rows'],0)
        # Bills payable
        bills=display(reply({'ENVELOPE':{'BILLFIXED':[{'BILLDATE':'2-Nov-26','BILLREF':'INV-1','BILLPARTY':'TimeNet'}],
            'BILLCL':['384798.00'],'BILLDUE':['2-Dec-26'],'BILLOVERDUE':['25']}}),'get_bills_payable')
        self.assertEqual(bills['rows'][0],['2-Nov-26','INV-1','TimeNet','₹3,84,798.00 Cr','2-Dec-26','25 days'])
        # Cash flow with null entry
        cf=display(reply({'ENVELOPE':{'DSPPERIOD':['October','November'],
            'DSPACCINFO':[None,{'DSPDRAMT':{'DSPDRAMTA':'-500'},'DSPCRAMT':{'DSPCRAMTA':'200'},'DSPCLAMT':{'DSPCLAMTA':'-300'}}]}}),'get_cash_flow')
        self.assertEqual(cf['rows'][0],['October','','',''])
        self.assertEqual(cf['rows'][1],['November','₹500.00','₹200.00','₹300.00 Dr'])
        # Ratio analysis bare unit -> no activity
        rat=display(reply({'ENVELOPE':{'RATIONAME':['Recv. Turnover in days','Current Ratio'],
            'RATIOVALUE':['days','1.50 : 1']}}),'get_ratio_analysis')
        self.assertEqual(rat['rows'],[['Recv. Turnover in days','— (no activity)'],['Current Ratio','1.50 : 1']])
        # GST liability summary
        gst=display(reply({'rows':[{'ledgerName':'Input CGST','category':'input','matchMethod':'structural','closingBalance':'-900.8'}],
            'netTotal':'-900.8'}),'get_gst_liability_summary')
        self.assertEqual(gst['rows'],[['Input CGST','Input (ITC)','Tally tax tag','₹900.80 Dr']])
        self.assertIn('₹900.80 Dr',gst['note'])
        # Trial balance dict shape
        tb=display(reply({'ENVELOPE':{'DSPACCNAME':[{'DSPDISPNAME':'Cash'}],
            'DSPACCINFO':[{'DSPCLDRAMT':{'DSPCLDRAMTA':'-1000'},'DSPCLCRAMT':None}]}}),'get_trial_balance')
        self.assertEqual(tb['columns'],['Account','Debit (Dr)','Credit (Cr)'])
        self.assertEqual(tb['rows'],[['Cash','₹1,000.00','']])
        # Profit & loss flat shape
        pl=display(reply({'rows':[{'ledgerName':'Purchases','groupName':'Purchase Accounts','closingBalance':'-349865'}]}),'get_profit_and_loss')
        self.assertEqual(pl['rows'],[['Purchases','Purchase Accounts','₹3,49,865.00 Dr']])
        # Ledger vouchers
        lv=display(reply({'DATA':{'ROW':[{'date':'20261102','voucher_type':'Purchase','voucher_number':'1',
            'alternate_ledger':'TimeNet','amount':'384798','narration':'ok','guid':'g1'}]}}),'get_ledger_vouchers')
        self.assertEqual(lv['rows'][0],['02-11-2026','Purchase','1','TimeNet','₹3,84,798.00 Cr','ok','g1'])
        # Register null-safe DSPACCINFO + conditional out-of-range omission ONLY with from+to
        reg_payload={'ENVELOPE':{'DSPPERIOD':['April','May','June'],
            'DSPACCINFO':[None,{'DSPDRAMT':{'DSPDRAMTA':'-100'},'DSPCRAMT':None,'DSPCLAMT':{'DSPCLAMTA':'-100'}},None]}}
        reg_no_args=display(reply(reg_payload),'get_journal_register')
        self.assertEqual(len(reg_no_args['rows']),3)
        reg_bounded=display(reply(reg_payload),'get_journal_register',arguments={'from':'01-04-2026','to':'31-05-2026'})
        self.assertEqual(len(reg_bounded['rows']),2)
        self.assertIn('1 blank out-of-range months omitted',reg_bounded['note'])
        # Receipts and payments ledger summary shape
        rp=display(reply({'ENVELOPE':{'DSPACCNAME':['HDFC Bank'],'DSPACCINFO':['-2500']}}),'get_receipts_and_payments')
        self.assertEqual(rp['rows'],[['HDFC Bank','₹2,500.00 Dr']])
        # No row value starts with ASCII '-'
        for rep in (bills,cf,rat,gst,tb,pl,lv,reg_bounded,rp):
            for row in rep['rows']:
                for cell in row:
                    self.assertFalse(str(cell).startswith('-'),f'Leading minus in {rep["title"]}: {cell}')

    def test_pr42_uppercase_ledger_vouchers_day_book_and_gst_rounding(self):
        # Actual live Tally UPPERCASE keys in get_ledger_vouchers + Opening row
        lv_live=display(reply({'DATA':{'ROW':[
            {'GUID':'g-1','DATE':'2-Nov-26','VOUCHER_TYPE':'Purchase','VOUCHER_NUMBER':'24',
             'ALTERNATE_LEDGER':'Philixa GST TEST Purchase','PARTY_LEDGER':'TimeNet','AMOUNT':'384798','NARRATION':'ok'},
            {'DATE':'1-Apr-26','VOUCHER_TYPE':'Opening','AMOUNT':'0'},
        ]}}),'get_ledger_vouchers')
        self.assertEqual(lv_live['columns'],['Date','Voucher type','Voucher no.','Particulars','Amount (Dr/Cr)','Narration','Ref GUID'])
        self.assertEqual(lv_live['rows'][0],['2-Nov-26','Purchase','24','Philixa GST TEST Purchase','₹3,84,798.00 Cr','ok','g-1'])
        self.assertEqual(lv_live['rows'][1],['1-Apr-26','Opening','','','₹0.00','',''])

        # Day Book omits GUID & null VAT columns, formats Amount in INR commas
        db=display(reply({'rows':[
            {'GUID':'bad1cd58-1','DATE':'2-Nov-26','VOUCHER_TYPE':'Purchase','VOUCHER_NUMBER':'24',
             'REFERENCE':'TVM/21-22/170','PARTY_LEDGER':'TimeNet','AMOUNT':'384798','NARRATION':'Philixa test',
             'BUYER_TRN':None,'PLACE_OF_SUPPLY_EMIRATE':None},
        ]}),'get_vouchers')
        self.assertEqual(db['columns'],['Date','Voucher type','Voucher no.','Reference','Party','Amount','Narration'])
        self.assertNotIn('GUID',db['columns'])
        self.assertEqual(db['rows'][0],['2-Nov-26','Purchase','24','TVM/21-22/170','TimeNet','₹3,84,798.00','Philixa test'])

        # IEEE-754 float artifact rounded cleanly to 2dp in GST liability summary
        gst_flt=display(reply({'rows':[
            {'ledgerName':'Input CGST','category':'input','matchMethod':'structural','closingBalance':'-900.8000000000001'},
        ],'netTotal':'-61134.200000000004'}),'get_gst_liability_summary')
        self.assertEqual(gst_flt['rows'][0][3],'₹900.80 Dr')
        self.assertIn('Tally net total: ₹61,134.20 Dr.',gst_flt['note'])
        self.assertNotIn('200000000004',gst_flt['note'])

    def test_cl2_b05_day_book_enforces_strict_date_range_cutoff(self):
        vouchers = {'rows': [
            {'DATE': '1-Oct-26', 'VOUCHER_TYPE': 'Purchase', 'VOUCHER_NUMBER': '1', 'PARTY_LEDGER': 'Vendor A', 'AMOUNT': '1000'},
            {'DATE': '2-Nov-26', 'VOUCHER_TYPE': 'Purchase', 'VOUCHER_NUMBER': '24', 'PARTY_LEDGER': 'TimeNet', 'AMOUNT': '384798'},
            {'DATE': '20261102', 'VOUCHER_TYPE': 'Receipt Note', 'VOUCHER_NUMBER': '3', 'PARTY_LEDGER': 'Sharma Traders', 'AMOUNT': '1750'},
        ]}
        # Audit #22a repro: today (28-12-2026) returns 0 rows instead of Oct-Nov vouchers
        today_view = display(reply(vouchers), 'get_vouchers', arguments={'from': '28-12-2026', 'to': '28-12-2026'})
        self.assertEqual(today_view['rows'], [])
        self.assertEqual(today_view['total_rows'], 0)
        self.assertIn('3 out-of-range Tally voucher(s) excluded', today_view['note'])
        self.assertIn('02-11-2026', today_view['note'])

        # Partial month cutoff excludes October rows cleanly
        nov_view = display(reply(vouchers), 'get_vouchers', arguments={'from': '01-11-2026', 'to': '30-11-2026'})
        self.assertEqual(nov_view['total_rows'], 2)
        self.assertEqual(len(nov_view['rows']), 2)
        self.assertTrue(all('Oct' not in r[0] for r in nov_view['rows']))
        self.assertIn('1 out-of-range Tally voucher(s) outside 01-11-2026 to 30-11-2026 excluded.', nov_view['note'])

    def test_cl2_b06_register_excludes_non_blank_out_of_range_months(self):
        # Audit #23 repro: September 2026 Purchase Register must not leak October/November rows
        reg_sep = {'ENVELOPE': {
            'DSPPERIOD': ['September', 'October', 'November'],
            'DSPACCINFO': [
                None,
                {'DSPDRAMT': {'DSPDRAMTA': '-25730.20'}, 'DSPCRAMT': None, 'DSPCLAMT': {'DSPCLAMTA': '-25730.20'}},
                {'DSPDRAMT': {'DSPDRAMTA': '-385270.00'}, 'DSPCRAMT': None, 'DSPCLAMT': {'DSPCLAMTA': '-411000.20'}},
            ],
        }}
        view_sep = display(reply(reg_sep), 'get_purchase_register', arguments={'from': '01-09-2026', 'to': '30-09-2026'})
        self.assertEqual(view_sep['rows'], [['September', '', '', '']])
        self.assertEqual(view_sep['total_rows'], 1)
        flat_rows = ' '.join(' '.join(r) for r in view_sep['rows'])
        self.assertNotIn('October', flat_rows)
        self.assertNotIn('November', flat_rows)
        self.assertNotIn('outside requested range', flat_rows)
        self.assertIn('2 non-empty out-of-range month(s) excluded from table (October, November)', view_sep['note'])

        # FY-leading rows (April..November) anchored cleanly so September is kept and Oct/Nov excluded
        reg_fy = {'ENVELOPE': {
            'DSPPERIOD': ['April', 'May', 'June', 'July', 'August', 'September', 'October', 'November'],
            'DSPACCINFO': [
                None, None, None, None, None,
                {'DSPDRAMT': {'DSPDRAMTA': '-500.00'}, 'DSPCRAMT': None, 'DSPCLAMT': {'DSPCLAMTA': '-500.00'}},
                {'DSPDRAMT': {'DSPDRAMTA': '-25730.20'}, 'DSPCRAMT': None, 'DSPCLAMT': {'DSPCLAMTA': '-26230.20'}},
                {'DSPDRAMT': {'DSPDRAMTA': '-385270.00'}, 'DSPCRAMT': None, 'DSPCLAMT': {'DSPCLAMTA': '-411500.20'}},
            ],
        }}
        view_fy = display(reply(reg_fy), 'get_purchase_register', arguments={'from': '01-09-2026', 'to': '30-09-2026'})
        self.assertEqual(view_fy['rows'], [['September', '₹500.00', '', '₹500.00 Dr']])
        self.assertEqual(view_fy['total_rows'], 1)
        self.assertIn('5 blank out-of-range months omitted.', view_fy['note'])
        self.assertIn('2 non-empty out-of-range month(s) excluded from table (October, November)', view_fy['note'])

    def test_cl3_b10_profit_and_loss_summary_and_receipt_note_disclosure(self):
        pl = display(reply({'rows': [
            {'ledgerName': 'Purchases', 'groupName': 'Purchase Accounts', 'closingBalance': '-349865.00'},
            {'ledgerName': 'Sales', 'groupName': 'Sales Accounts', 'closingBalance': '500000.00'},
            {'ledgerName': 'Rent', 'groupName': 'Indirect Expenses', 'closingBalance': '-25000.00'},
            {'ledgerName': 'Closing Stock', 'groupName': 'Stock-in-Hand', 'closingBalance': '10000.00'},
        ]}), 'get_profit_and_loss')
        # Raw Tally rows preserved verbatim
        self.assertEqual(len(pl['rows']), 4)
        self.assertEqual(pl['total_rows'], 4)
        self.assertEqual(pl['rows'][0], ['Purchases', 'Purchase Accounts', '₹3,49,865.00 Dr'])
        # Additive summary_rows compute exact Decimal Gross/Net Profit
        self.assertEqual(pl['summary_rows'], [
            ['Gross Profit / (Loss) — ledgers + stock', 'Trading Summary', '₹1,60,135.00 Cr'],
            ['Net Profit / (Loss) — ledgers + stock', 'P&L Summary', '₹1,35,135.00 Cr'],
        ])
        self.assertIn('Unbilled Receipt Notes', pl['note'])

    def test_cl3_b10_ledger_vouchers_closing_balance_summary(self):
        lv_with_open = display(reply({'DATA': {'ROW': [
            {'DATE': '1-Apr-26', 'VOUCHER_TYPE': 'Opening', 'AMOUNT': '-1000.00'},
            {'DATE': '2-Nov-26', 'VOUCHER_TYPE': 'Purchase', 'VOUCHER_NUMBER': '24',
             'ALTERNATE_LEDGER': 'Purchases', 'AMOUNT': '384798.00', 'NARRATION': 'ok', 'GUID': 'g-1'},
        ]}}), 'get_ledger_vouchers')
        # Existing columns/rows verbatim including Ref GUID
        self.assertEqual(lv_with_open['columns'], ['Date', 'Voucher type', 'Voucher no.', 'Particulars', 'Amount (Dr/Cr)', 'Narration', 'Ref GUID'])
        self.assertEqual(lv_with_open['rows'][1][-1], 'g-1')
        self.assertEqual(lv_with_open['summary_rows'], [['', '', '', 'Closing Balance', '₹3,83,798.00 Cr', '', '']])
        self.assertIn('Closing Balance: ₹3,83,798.00 Cr.', lv_with_open['note'])

        lv_no_open = display(reply({'DATA': {'ROW': [
            {'DATE': '2-Nov-26', 'VOUCHER_TYPE': 'Purchase', 'VOUCHER_NUMBER': '24',
             'ALTERNATE_LEDGER': 'Purchases', 'AMOUNT': '384798.00', 'NARRATION': 'ok', 'GUID': 'g-1'},
        ]}}), 'get_ledger_vouchers')
        self.assertEqual(lv_no_open['summary_rows'], [['', '', '', 'Net Period Movement', '₹3,84,798.00 Cr', '', '']])
        self.assertIn('excluding any opening balance', lv_no_open['note'])

    def test_cl3_b12_outstanding_bills_singular_day(self):
        bills = display(reply({'ENVELOPE': {
            'BILLFIXED': [
                {'BILLDATE': '1-Nov-26', 'BILLREF': 'B-1', 'BILLPARTY': 'Vendor A'},
                {'BILLDATE': '2-Nov-26', 'BILLREF': 'B-2', 'BILLPARTY': 'Vendor B'},
            ],
            'BILLCL': ['1000.00', '2000.00'],
            'BILLDUE': ['2-Nov-26', '2-Nov-26'],
            'BILLOVERDUE': ['1', '2'],
        }}), 'get_bills_payable')
        self.assertEqual(bills['rows'][0][5], '1 day')
        self.assertEqual(bills['rows'][1][5], '2 days')

if __name__=='__main__':unittest.main()
