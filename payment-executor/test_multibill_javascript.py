"""Execute actual probe and submit JavaScript offline, no real DOM/browser."""
import json, subprocess, unittest
from urllib.parse import urljoin
import sys
from pathlib import Path
from unittest.mock import patch
import chrome_worker as cw
from fetc_live_runtime import QUERY_BASE_JS
BILLS=['0000000003N','0000000004N']
HARNESS=r'''
const spec=JSON.parse(process.argv[1]);
global.window={};global.top=window;
global.location={origin:spec.origin||'https://www.fetc.net.tw',pathname:spec.path||'/Member',href:'https://www.fetc.net.tw/Member'};
global.getComputedStyle=()=>({visibility:'visible'});
const vis={getClientRects:()=>[1]};
const fields={cln:'ABC-1234',amount:'17',totalAmount:'17',creditCardBank:'812',...(spec.fields||{})};
const inputs=(spec.ids||['0000000004N','0000000003N']).map((value,i)=>({name:'billNumber['+i+'].billNo',value,type:'hidden'}));
if(spec.metadata)inputs.push({name:'billNumber[0].validDate',value:'2099/12/31',type:'hidden'});
for(const [name,value]of Object.entries(fields))inputs.push({name,value,type:'hidden'});
inputs.push({name:'tempcardNo',get value(){throw Error('secret read')},type:'text'});
const rawAction=spec.rawAction??spec.action??'https://www.fetc.net.tw/UX0604Repay/UX060402RepayConfirm';
const form={...vis,id:spec.formId??'confirmform',method:'post',action:spec.action||'https://www.fetc.net.tw/UX0604Repay/UX060402RepayConfirm',
 getAttribute:n=>n==='action'?(spec.noActionAttr?null:rawAction):n==='method'?(spec.noMethodAttr?null:(spec.methodAttr??'post')):null,
 contains:n=>!n.outside,
 querySelectorAll:s=>{
 if(s==='input')return inputs;
 if(s.includes('billNumber'))return inputs.filter(n=>n.name.startsWith('billNumber'));
 if(s.startsWith('button,input[type=submit]'))return spec.extraSubmit?[{...vis,type:'submit',id:'other'}]:[];
 const name=/input\[name="([^"]+)"\]/.exec(s)?.[1];
 if(name)return inputs.filter(n=>n.name===name);
 return [];
}};
const clickedIds=[];let clicks=0;
const mk=(id,text,extra)=>({...vis,tagName:'BUTTON',type:'submit',disabled:false,id,innerText:text,form:spec.otherForm?{}:form,
 getAttribute:n=>n==='formaction'?(spec.formaction??null):n==='formmethod'?(spec.formmethod??null):null,
 click:()=>{clicks++;clickedIds.push(id)},...extra});
const button=mk(spec.buttonId??'submitbtn',spec.btnText??'確定',spec.tag==='A'?{tagName:'A',type:undefined,form:undefined,outside:!!spec.outside}:{outside:!!spec.outside});
const cancel=mk('cancelbtn','取消',{tagName:'A',type:undefined,form:undefined});
const forms=[form,...(spec.extraForms||[]).map(f=>({...form,id:f.id??'confirmform',getClientRects:()=>f.hidden?[]:[1]}))];
if(spec.hiddenForm)form.getClientRects=()=>[];
global.document={baseURI:'https://www.fetc.net.tw/Member',forms,body:{innerText:spec.text||''},querySelectorAll:s=>s==='a,button,input[type=submit]'?(spec.noButton?[]:spec.twoButtons?[button,button]:spec.withCancel?[button,cancel]:[button]):
 s.includes('td,th')?[...(spec.shownPlate?[{...vis,textContent:'交易車輛',nextElementSibling:{...vis,textContent:spec.shownPlate}}]:[]),
 ...(spec.shownTotal?[{...vis,textContent:'刷卡總額',nextElementSibling:{...vis,textContent:spec.shownTotal}}]:[]),
 ...(spec.shownAmount?[{...vis,textContent:'交易金額',nextElementSibling:{...vis,textContent:spec.shownAmount}}]:[])]:[]};
const result=eval(process.argv[2]);
console.log(JSON.stringify({result:typeof result==='string'?JSON.parse(result):result,clicks,clickedIds}));
'''
def run(js,**spec):
    r=subprocess.run(['/opt/homebrew/bin/node','-e',HARNESS,json.dumps(spec),js],capture_output=True,text=True,check=True)
    return json.loads(r.stdout)
class MultiJavascriptTests(unittest.TestCase):
    def test_loader_works_without_app_directory_on_gateway_sys_path(self):
        # Repo layout: skill scripts in skill/fetc-query/scripts, worker in
        # payment-executor/. Build a throwaway home whose private app dir is a
        # symlink to payment-executor/, and give the isolated child interpreter
        # only the skill scripts dir on sys.path (no app dir), like the gateway.
        import tempfile
        repo=Path(__file__).resolve().parents[1]
        scripts=repo/'skill'/'fetc-query'/'scripts'
        project=repo/'payment-executor'
        code='''
import sys
sys.dont_write_bytecode=True
from pathlib import Path
from unittest.mock import patch
scripts,project,home=map(Path,sys.argv[1:4])
sys.path.insert(0,str(scripts))
assert str(project) not in sys.path and '' not in sys.path
assert 'executor' not in sys.modules
with patch.object(Path,'home',return_value=home):
 import fetc_live_worker
assert Path(fetc_live_worker.load_worker_module().__file__).resolve()==project/'chrome_worker.py'
assert 'executor' not in sys.modules and 'chrome_worker' not in sys.modules
print('isolated_loader_ok')
'''
        with tempfile.TemporaryDirectory() as tmp:
            home=Path(tmp)/'code-home'
            private=home/'Library'/'Application Support'/'PaymentExecutor'
            private.mkdir(parents=True)
            (private/'app').symlink_to(project,target_is_directory=True)
            p=subprocess.run([sys.executable,'-I','-c',code,str(scripts),str(project),str(home)],
                             text=True,capture_output=True,cwd=tmp)
        self.assertEqual(p.returncode,0,p.stderr)
        self.assertIn('isolated_loader_ok',p.stdout)

    def test_query_excludes_validdate_metadata_preserves_all_real_ids(self):
        out=run(QUERY_BASE_JS,metadata=True)['result']
        self.assertEqual(out['bill_refs'],BILLS);self.assertEqual(out['arrears_twd'],17)
    def test_query_duplicate_ids_rejected_not_deduped(self):
        self.assertEqual(run(QUERY_BASE_JS,ids=['A','A'])['result'],{})
    def test_bound_confirm_executes_with_exact_scope_and_blocks_all_scope_mutations(self):
        worker=cw.ChromeWorker(tab_id='123');scripts=[]
        with patch.object(cw,'_chrome_script',side_effect=lambda script,t:scripts.append(script) or {'clicked':True}):
            worker._click_confirm(dict(plate='ABC-1234',bill_refs=BILLS,amount_twd=17),card_form=True)
        js=scripts[0]
        self.assertEqual(run(js,metadata=True)['clicks'],1,run(cw.SUBMIT_SCOPE_PROBE,metadata=True))
        for spec in ({'ids':[BILLS[0]]},{'ids':BILLS+['OTHER']},{'ids':BILLS+[BILLS[0]]},
                     {'fields':{'cln':'OTHER-CAR'}},{'fields':{'totalAmount':'18'}},{'fields':{'creditCardBank':'000'}},
                     {'origin':'https://www.fetc.net.tw.evil'},{'path':'/MemberFake'},
                     {'action':'https://other.example/collect'},{'action':'https://www.fetc.net.tw/other'}):
            with self.subTest(spec=spec):self.assertEqual(run(js,**spec)['clicks'],0)
    def test_bound_confirm_checks_visible_hidden_conflicts_at_click_time(self):
        worker=cw.ChromeWorker(tab_id='123');scripts=[]
        with patch.object(cw,'_chrome_script',side_effect=lambda script,t:scripts.append(script) or {'clicked':True}):
            worker._click_confirm(dict(plate='ABC-1234',bill_refs=BILLS,amount_twd=17),card_form=True)
        self.assertEqual(run(scripts[0],shownPlate='ABC-1234',shownTotal='17元')['clicks'],1)
        for spec in ({'shownPlate':'OTHER-CAR'},{'shownTotal':'18元'}):
            with self.subTest(spec=spec):self.assertEqual(run(scripts[0],**spec)['clicks'],0)

    def test_actual_bank_probe_extracts_provider_and_bank_references_not_dates(self):
        script=cw.BANK_PROBE
        harness=r'''
        global.location={href:'https://webauthen.nccc.com.tw/acsn2',origin:'https://webauthen.nccc.com.tw'};
        global.document={body:{innerText:'交易編號：fixture-provider\n授權碼：fixture-bank\n交易日期：2026/11/24 10:00:00'},querySelectorAll:()=>[]};
        console.log(eval(process.argv[1]));
        '''
        p=subprocess.run(['/opt/homebrew/bin/node','-e',harness,script],capture_output=True,text=True,check=True)
        fields=json.loads(p.stdout)
        self.assertEqual(fields.get('sequence'),'fixture-provider');self.assertEqual(fields.get('authcode'),'fixture-bank')

    def test_site_probe_reads_real_scope_and_receipt_not_result_token(self):
        harness=r'''
        global.location={href:'https://www.fetc.net.tw/UX0604Repay/UX060403RepayResult?s=token-not-a-reference',origin:'https://www.fetc.net.tw',pathname:'/UX0604Repay/UX060403RepayResult',search:'?s=token-not-a-reference'};
        global.document={body:{innerText:'交易成功\n交易車輛 ABC-1234\n交易金額 17元\n刷卡總額 17元\n收據編號：page-label-is-not-used\n交易編號：fixture-provider\n授權碼：fixture-bank'},querySelectorAll:s=>s.includes('input')?[{name:'billNumber[0].billNo',value:'0000000004N'},{name:'billNumber[1].billNo',value:'0000000003N'}]:[]};
        console.log(eval(process.argv[1]));
        '''
        p=subprocess.run(['/opt/homebrew/bin/node','-e',harness,cw.SITE_PROBE],capture_output=True,text=True,check=True)
        fields=json.loads(p.stdout)
        self.assertEqual(fields.get('bill_refs'),BILLS)
        self.assertNotIn('receipt',fields)  # receipt is derived from paid history, never read from the result page
        self.assertEqual(fields.get('sequence'),'fixture-provider')

    def test_result_probe_rejects_duplicate_reference_labels(self):
        harness="global.location={href:'',origin:'https://www.fetc.net.tw',pathname:'',search:''};global.document={body:{innerText:process.argv[1]},querySelectorAll:()=>[]};console.log(eval(process.argv[2]));"
        for label,field in [('交易編號','sequence'),('授權碼','authcode')]:
            with self.subTest(field=field):
                text=label+'：FIRST\n'+label+'：SECOND'
                p=subprocess.run(['/opt/homebrew/bin/node','-e',harness,text,cw.SITE_PROBE],capture_output=True,text=True,check=True)
                self.assertEqual(json.loads(p.stdout)[field],'')

    def test_card_confirm_clicks_real_site_anchor_outside_form(self):
        worker=cw.ChromeWorker(tab_id='123');scripts=[]
        with patch.object(cw,'_chrome_script',side_effect=lambda script,t:scripts.append(script) or {'clicked':True}):
            worker._click_confirm(dict(plate='ABC-1234',bill_refs=BILLS,amount_twd=17),card_form=True)
        real=dict(tag='A',outside=True,withCancel=True)
        out=run(scripts[0],**real)
        self.assertEqual(out['clicks'],1);self.assertEqual(out['clickedIds'],['submitbtn'])
        for spec in ({'ids':[BILLS[0]]},{'fields':{'totalAmount':'18'}},{'fields':{'cln':'OTHER-CAR'}},
                     {'action':'https://www.fetc.net.tw/other'},{'buttonId':'other'},{'twoButtons':True},
                     {'formaction':cw.FETC_ORIGIN+'/X'},{'btnText':'取消'}):
            with self.subTest(spec=spec):self.assertEqual(run(scripts[0],**real,**spec)['clicks'],0)
    def test_effective_submit_target_must_be_exact_and_associated(self):
        scripts=[]
        with patch.object(cw,'_chrome_script',side_effect=lambda js,t:scripts.append(js) or {'clicked':True}):
            cw.ChromeWorker('123')._click_confirm(dict(plate='ABC-1234',bill_refs=BILLS,amount_twd=17),card_form=True)
        for change in ({'otherForm':True},{'formaction':cw.FETC_ORIGIN+'/WRONG'},
                       {'formmethod':'get'},{'noButton':True},{'twoButtons':True}):
            with self.subTest(change=change):self.assertEqual(run(scripts[0],**change)['clicks'],0)

    # ---- approved change 1: rule-based final submit (inferred, not live-proven) ----
    def final_script(self):
        scripts=[]
        def capture(js,tab):
            scripts.append(js);return {'clicked':False}
        with patch.object(cw,'_chrome_script',side_effect=capture):
            with self.assertRaises(cw.WorkerError):
                cw.ChromeWorker('123')._click_confirm(dict(plate='ABC-1234',bill_refs=BILLS,amount_twd=17,payment_id='p'))
        return scripts[0]
    def valid(self,**change):
        base=dict(action=cw.FETC_ORIGIN+'/UX0604Repay/UX060499RepayFinal',shownPlate='ABC-1234',shownTotal='17元',shownAmount='17元',text='4111-11**-****-1234')
        base.update(change)
        raw=base.pop('rawAction',base['action'])
        # form.action as a browser reports it is already resolved; the raw attribute is what the rule must read.
        base['rawAction']=raw;base['action']=urljoin('https://www.fetc.net.tw/Member',raw.strip()) if raw else cw.FETC_ORIGIN+'/UX0604Repay/UX060402RepayConfirm'
        return base
    def test_final_rule_accepts_confirmform_with_repay_prefix_and_clicks_only_submitbtn(self):
        js=self.final_script()
        for action in (cw.FETC_ORIGIN+'/UX0604Repay/UX060499RepayFinal','/UX0604Repay/UX060499RepayFinal'):
            for extra in ({},{'withCancel':True},{'tag':'A'},{'tag':'A','outside':True,'withCancel':True}):
                with self.subTest(action=action,extra=extra):
                    out=run(js,**self.valid(action=action,rawAction=action,**extra))
                    self.assertEqual(out['clicks'],1);self.assertEqual(out['clickedIds'],['submitbtn'])
                    self.assertTrue(out['result']['clicked'])
                    evidence=out['result']['evidence']
                    self.assertEqual(evidence['action'],cw.FETC_ORIGIN+'/UX0604Repay/UX060499RepayFinal')
                    self.assertEqual(evidence['action_attr'],action);self.assertEqual(evidence['form_id'],'confirmform')
                    self.assertEqual(evidence['method'],'post');self.assertEqual(evidence['button_id'],'submitbtn')
                    self.assertEqual(evidence['rule'],'inferred_from_form_id_and_namespace_not_live_proven')
    def test_final_rule_rejects_every_unsafe_form_action_with_zero_clicks(self):
        js=self.final_script()
        F=cw.FETC_ORIGIN
        bad_actions=[
            'https://other.example/UX0604Repay/X','https://www.fetc.net.tw.evil/UX0604Repay/X','https://www.fetc.net.tw:8443/UX0604Repay/X',
            'http://www.fetc.net.tw/UX0604Repay/X',F+'/Other/UX060499',F+'/UX0604Repay',F+'/UX0604Repay/',F+'/UX0604RepayX/Final',
            F+'/UX0604Repay/X?next=https://evil.example',F+'/UX0604Repay/X#frag',F+'/UX0604Repay/../Member',F+'/UX0604Repay/%2e%2e/Member',
            F+'/UX0604Repay/a//b','UX0604Repay/X','../UX0604Repay/X','./X','//evil.example/UX0604Repay/X','javascript:void(0)','JavaScript:alert(1)',
            'data:text/html,x','https://user:pw@www.fetc.net.tw/UX0604Repay/X',F+'\\UX0604Repay\\X',' '+F+'/UX0604Repay/X',
            F+cw.RESULT_PATH,F+'/UX0604Repay/UX060402RepayConfirm',F+'/ux0604repay/ux060402repayconfirm','/UX0604Repay/UX060403RepayResult','']
        for action in bad_actions:
            with self.subTest(action=action):
                out=run(js,**self.valid(action=action,rawAction=action))
                self.assertEqual(out['clicks'],0);self.assertFalse(out['result']['clicked'])
    def test_final_rule_rejects_wrong_method_form_identity_and_origin_context(self):
        js=self.final_script()
        cases=[{'methodAttr':'get'},{'noMethodAttr':True},{'formId':'rechargeform'},{'formId':''},{'hiddenForm':True},
               {'extraForms':[{'id':'confirmform'}]},{'extraForms':[{'id':'confirmform','hidden':True}]},{'extraForms':[{'id':'other'}]},
               {'origin':'https://www.fetc.net.tw.evil'},{'path':'/MemberFake'},{'path':'/UX0604Repay/UX060402RepayConfirm'},
               {'noActionAttr':True}]
        for change in cases:
            with self.subTest(change=change):
                out=run(js,**self.valid(**change));self.assertEqual(out['clicks'],0)
    def test_final_rule_rejects_wrong_submit_control(self):
        js=self.final_script()
        cases=[{'formaction':cw.FETC_ORIGIN+'/UX0604Repay/Elsewhere'},{'formaction':'javascript:void(0)'},{'formmethod':'get'},{'formmethod':'post'},
               {'otherForm':True},{'outside':True},{'tag':'A','outside':True,'formaction':cw.FETC_ORIGIN+'/X'},{'buttonId':'cancelbtn'},{'buttonId':'other'},
               {'btnText':'取消'},{'noButton':True},{'twoButtons':True},{'extraSubmit':True}]
        for change in cases:
            with self.subTest(change=change):
                out=run(js,**self.valid(**change));self.assertEqual(out['clicks'],0)
    def test_final_rule_keeps_all_scope_amount_card_rechecks(self):
        js=self.final_script()
        for change in ({'ids':[BILLS[0]]},{'ids':BILLS+['OTHER']},{'ids':BILLS+[BILLS[0]]},{'fields':{'cln':'OTHER-CAR'}},{'fields':{'totalAmount':'18'}},
                       {'fields':{'creditCardBank':'000'}},{'shownAmount':'18元'},{'shownTotal':'18元'},{'shownPlate':'OTHER-CAR'},{'text':'4111-11**-****-1111'}):
            with self.subTest(change=change):self.assertEqual(run(js,**self.valid(**change))['clicks'],0)
    def test_final_rejection_reports_observed_action_for_audit_and_never_clicks(self):
        js=self.final_script()
        bad=cw.FETC_ORIGIN+'/Other/Path'
        out=run(js,**self.valid(action=bad,rawAction=bad))['result']
        self.assertFalse(out['clicked']);self.assertEqual(out['reason'],'final_action_rejected')
        self.assertEqual(out['evidence']['action'],bad)

    # ---- supplemental probes for paid-history receipt evidence (written after the code; not a RED slice) ----
    def test_paid_rows_probe_reads_only_visible_dated_rows(self):
        harness=r"""
        global.getComputedStyle=()=>({visibility:'visible'});
        const cell=t=>({innerText:t});
        const tr=(cells,show)=>({getClientRects:()=>show?[1]:[],querySelectorAll:()=>cells.map(cell)});
        global.document={querySelectorAll:s=>s==='tr'?[
          tr(['繳費日期','繳費總額','帳單編號','繳費方式'],true),
          tr(['2026/11/24','4元','0000000003N','信用卡'],true),
          tr(['2026/11/24','9元','HIDDENBILL','信用卡'],false),
          tr(['2026/11/24','3元'],true)]:[]};
        console.log(eval(process.argv[1]));
        """
        out=json.loads(subprocess.run(['/opt/homebrew/bin/node','-e',harness,cw.PAID_ROWS],capture_output=True,text=True,check=True).stdout)
        self.assertEqual(out,[['2026/11/24','4元','0000000003N','信用卡']])

    def test_unpaid_probe_reads_bill_inputs_and_visible_cells_only(self):
        harness=r"""
        global.location={origin:'https://www.fetc.net.tw',pathname:'/Member'};
        global.getComputedStyle=()=>({visibility:'visible'});
        const cell=(t,show)=>({innerText:t,getClientRects:()=>show?[1]:[]});
        global.document={querySelectorAll:s=>s==='input'?[
          {name:'billNumber[0].billNo',value:'0000000003N',disabled:false},{name:'billNumberchk',value:'0000000004N',disabled:false},
          {name:'billNumber[1].billNo',value:'DISABLED',disabled:true},{name:'validDate',value:'2099',disabled:false}]:
          s==='td,th'?[cell('0000000002N',true),cell('HIDDEN',false),cell('',true)]:[]};
        console.log(eval(process.argv[1]));
        """
        out=json.loads(subprocess.run(['/opt/homebrew/bin/node','-e',harness,cw.UNPAID_PROBE],capture_output=True,text=True,check=True).stdout)
        self.assertEqual(out,{'origin':'https://www.fetc.net.tw','path':'/Member','refs':['0000000003N','0000000004N'],'cells':['0000000002N'],'rows':[],'none':False})

    def run_unpaid_probe(self,body_text,rows,tabs):
        harness=r"""
        const spec=JSON.parse(process.argv[2]);
        global.location={origin:'https://www.fetc.net.tw',pathname:'/Member'};
        global.getComputedStyle=()=>({visibility:'visible'});
        global.clicks=0;
        const el=(attrs,show)=>({getAttribute:k=>attrs[k],getClientRects:()=>show?[1]:[],textContent:attrs.text||'',innerText:attrs.text||'',click:()=>{global.clicks++;}});
        global.document={body:{innerText:spec.text},querySelectorAll:s=>s==='[data-billnumber]'?spec.rows.map(r=>el({'data-billnumber':r[0]},r[1])):
          s==='a,li,span,button'?spec.tabs.map(t=>el({text:t},true)):[]};
        const first=JSON.parse(eval(process.argv[1]));const second=JSON.parse(eval(process.argv[1]));
        console.log(JSON.stringify({first,second,clicks:global.clicks}));
        """
        spec=json.dumps({'text':body_text,'rows':rows,'tabs':tabs})
        return json.loads(subprocess.run(['/opt/homebrew/bin/node','-e',harness,cw.UNPAID_PROBE,spec],capture_output=True,text=True,check=True).stdout)

    def test_unpaid_probe_reports_real_no_arrears_page_as_loaded_without_clicking(self):
        # Shape read from the real member page after a paid bill.
        out=self.run_unpaid_probe('應繳 通行費 0元 欠費未繳 停車費紀錄 查無近期通行欠費 通行後第三天方可查詢',[],['欠費未繳'])
        self.assertTrue(out['first']['none']);self.assertEqual(out['first']['rows'],[]);self.assertEqual(out['clicks'],0)

    def test_unpaid_probe_reads_visible_data_billnumber_rows_only(self):
        out=self.run_unpaid_probe('應繳 通行費 17元',[['0000000006N',True],['HIDDEN0000N',False]],['欠費未繳'])
        self.assertEqual(out['first']['rows'],['0000000006N']);self.assertFalse(out['first']['none']);self.assertEqual(out['clicks'],0)

    def test_unpaid_probe_clicks_unpaid_tab_once_while_list_not_loaded(self):
        out=self.run_unpaid_probe('應繳 通行費 0元',[],['欠費未繳'])
        self.assertEqual(out['clicks'],1)
        self.assertEqual((out['second']['rows'],out['second']['none']),([],False))
        self.assertEqual(self.run_unpaid_probe('應繳 通行費 0元',[],['欠費未繳','欠費未繳'])['clicks'],0)
