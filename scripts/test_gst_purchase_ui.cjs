const assert=require('assert'),h=require('./test_purchase_drafts_ui.cjs');
(async()=>{
 h.reset();let p=h.page();p.get('businessDraftsBtn').listeners.click();await h.flush();
 p.get('billDraftCompany').value='company';p.inputs.party_name.value='Supplier';p.inputs.invoice_number.value='GST-1';p.inputs.entry_date.value='2026-10-01';
 p.inputs.tax_treatment.value='regular_domestic_goods';await p.inputs.tax_treatment.listeners.change();await h.flush();
 assert.equal(p.get('billDraftTaxFields').hidden,false);assert.equal(p.get('billDraftTaxLedgers').children.length,4);
 assert.equal(p.get('billDraftExpectedTaxes').children[0].children[0].disabled,false,'tax amount remains editable after ledger setup loads');
 p.inputs.supplier_gstin.value='06ABCDE1234F1ZQ';p.inputs.place_of_supply.value='06';p.inputs.invoice_total.value='1180';
 let box=p.get('billDraftLines').children[0];const keys=['item_name','quantity','unit','rate','discount_amount','discount_percent','gst_rate','hsn','taxable_amount'];
 const fields=Object.fromEntries(keys.map((key,i)=>[key,box.children[i+1].children[0]]));
 Object.assign(fields.item_name,{value:'Cement'});fields.quantity.value='10';fields.unit.value='bags';fields.rate.value='100';fields.gst_rate.value='18';fields.hsn.value='2523';fields.taxable_amount.value='1000';
 const taxInputs=p.get('billDraftExpectedTaxes').children.map(c=>c.children[0]);taxInputs[0].value='90';taxInputs[1].value='90';
 fields.rate.listeners.input();assert.match(p.get('billDraftTotal').textContent,/Taxable ₹1000.00.*Total ₹1180.00/);
 fields.discount_percent.value='5';fields.discount_percent.listeners.input();assert.match(p.get('billDraftTotal').textContent,/Discount ₹50.00.*Taxable ₹950.00/);fields.discount_percent.value='';
 await p.get('billDraftSaveTaxProfile').listeners.click();await h.flush();
 assert.ok(h.getRequests().some(r=>r.url.endsWith('/tax-profile')&&r.options.method==='PUT'));
 await p.get('billDraftForm').listeners.submit({preventDefault(){}});await h.flush();
 let saved=h.getRecord();assert.equal(saved.content.tax_treatment,'regular_domestic_goods');assert.deepEqual(saved.content.expected_taxes,{CGST:'90',SGST:'90'});assert.equal(saved.content.lines[0].gst_rate,'18');
 await p.get('billDraftTaxCheck').listeners.click();await h.flush();assert.match(p.get('billDraftTaxResult').textContent,/1180.00/);
 await p.get('billDraftMakePreview').listeners.click();await h.flush();
 assert.equal(h.getRecord().status,'preview');assert.ok(p.get('billDraftPreview').children.every(c=>c.textContent!=='Confirm & save to Tally'));
 assert.equal(h.getRequests().filter(r=>r.url.endsWith('/confirm')).length,0);
 p.get('businessDrafts').close();p=h.page();p.get('businessDraftsBtn').listeners.click();await h.flush();await p.get('billDraftList').children[0].listeners.click();await h.flush();
 assert.equal(p.inputs.supplier_gstin.value,'06ABCDE1234F1ZQ');assert.equal(p.inputs.tax_treatment.value,'regular_domestic_goods');
 assert.equal(p.get('billDraftExpectedTaxes').children[0].children[0].value,'90');
 // CL-2 B-07 repro: CGST edit 18 -> 25 -> 18 warns live and clears dirty state on revert
 h.reset();p=h.page();p.get('businessDraftsBtn').listeners.click();await h.flush();
 p.get('billDraftCompany').value='company';p.inputs.party_name.value='Supplier';p.inputs.invoice_number.value='PHX-LIVE-20261128-01';p.inputs.entry_date.value='2026-11-28';
 p.inputs.tax_treatment.value='regular_domestic_goods';await p.inputs.tax_treatment.listeners.change();await h.flush();
 p.inputs.invoice_total.value='236.00';
 box=p.get('billDraftLines').children[0];
 const fields2=Object.fromEntries(keys.map((key,i)=>[key,box.children[i+1].children[0]]));
 Object.assign(fields2.item_name,{value:'Goods18'});fields2.quantity.value='1';fields2.unit.value='bags';fields2.rate.value='200';fields2.gst_rate.value='18';fields2.taxable_amount.value='200';
 const cgstInput=p.get('billDraftExpectedTaxes').children[0].children[0];
 const sgstInput=p.get('billDraftExpectedTaxes').children[1].children[0];
 cgstInput.value='18.00';sgstInput.value='18.00';
 await p.get('billDraftForm').listeners.submit({preventDefault(){}});await h.flush();
 assert.equal(p.get('billDraftForm').dataset.dirty,'false');
 assert.equal(p.get('billDraftTotal').dataset.taxWarning,'false');
 // Edit CGST 18.00 -> 25.00
 cgstInput.value='25.00';cgstInput.listeners.input();p.get('billDraftForm').listeners.input();
 assert.equal(p.get('billDraftForm').dataset.dirty,'true');
 assert.equal(p.get('billDraftTotal').dataset.taxWarning,'true');
 assert.match(p.get('billDraftTotal').textContent,/CGST \(₹25\.00\) != SGST \(₹18\.00\)/);
 assert.match(p.get('billDraftTotal').textContent,/Total mismatch/);
 // Revert CGST 25.00 -> 18.00: dirty state and warning both clear
 cgstInput.value='18.00';cgstInput.listeners.input();p.get('billDraftForm').listeners.input();
 assert.equal(p.get('billDraftForm').dataset.dirty,'false','reverting input to saved value must clear dirty flag');
 assert.equal(p.get('billDraftTotal').dataset.taxWarning,'false');
 // Switching queue bill must NOT be blocked by stuck dirty latch
 await p.get('billDraftList').children[0].listeners.click();await h.flush();
 assert.doesNotMatch(p.get('billDraftStatus').textContent,/Save edits before changing bills/);
 // Invalid GST rate > 28% triggers warning (grab fresh input after reopen)
 const reopenedBox=p.get('billDraftLines').children[0];
 const reopenedGstRate=reopenedBox.children[keys.indexOf('gst_rate')+1].children[0];
 reopenedGstRate.value='35';reopenedGstRate.listeners.input();
 assert.equal(p.get('billDraftTotal').dataset.taxWarning,'true');
 assert.match(p.get('billDraftTotal').textContent,/Invalid GST rate \(35%\)/);
 console.log('PASS: GST fields persist/reopen, company ledger setup, saved tax calculation, and locked preview cannot confirm');
})().catch(error=>{console.error(error);process.exitCode=1;});
