import Foundation
import SQLite3
import JavaScriptCore

func chromeBindingSelfTest() throws {
    let context = JSContext()!
    let fixture = #"""
    globalThis.window={};globalThis.top=window;
    globalThis.location={origin:'https://www.fetc.net.tw',pathname:'/Member'};
    globalThis.getComputedStyle=()=>({visibility:'visible'});
    const vis={getClientRects:()=>[1]};
    let ids=['0000000004N','0000000003N'];
    let duplicates=[];
    const fields={cln:'ABC-1234',amount:'17',totalAmount:'17',creditCardBank:'812'};
    let writes=0;globalThis.Event=function(){};
    const secret=()=>({...vis,disabled:false,readOnly:false,maxLength:4,options:[{value:'12'},{value:'30'}],
      focus(){},blur(){},dispatchEvent(){},set value(v){writes++},get value(){throw Error('secret value read')}});
    const form={...vis,method:'post',action:'https://www.fetc.net.tw/UX0604Repay/UX060402RepayConfirm',
      querySelectorAll:s=>{
        if(s.includes('billNumber')) return ids.map(value=>({name:'billNumber[0].billNo',value,type:'hidden',disabled:false}));
        if(s.includes('tempcardNo')) return Array.from({length:4},()=>Object.assign(secret(),{form}));
        if(s.includes('expireMonth')||s.includes('expireYear')||s.includes('checkCode'))return [Object.assign(secret(),{form})];
        const name=s.match(/input\[name="([^"]+)"\]/)?.[1];
        if(name in fields)return [{value:fields[name]},...duplicates.filter(n=>n.name===name)];
        return []; // A genuinely absent input is distinct from a present empty value.
      },
      querySelector:s=>{
        const name=s.match(/input\[name="([^"]+)"\]/)?.[1];
        return name in fields ? {value:fields[name]}:null;
      }};
    globalThis.document={forms:[form],querySelectorAll:()=>[]};
    """#
    context.evaluateScript(fixture)
    guard context.exception == nil else { throw Failure.unavailable }
    let program=chromeVerifyJS(bill:"",plate:"",total:0,bank:"")
    guard let raw=context.evaluateScript(program)?.toString(),
          let fields=try JSONSerialization.jsonObject(with:Data(raw.utf8)) as? [String:Any],
          fields["ok"] as? Bool == true,
          fields["bill_refs"] as? [String] == ["0000000003N","0000000004N"] else {
        print("native_multibill_page_failed")
        throw Failure.unavailable
    }
    print("native_multibill_page_ok")
    let directory=URL(fileURLWithPath:ProcessInfo.processInfo.environment["TMPDIR"]!).resolvingSymlinksInPath().appendingPathComponent(UUID().uuidString)
    try FileManager.default.createDirectory(at:directory,withIntermediateDirectories:false)
    defer {try? FileManager.default.removeItem(at:directory)}
    var db:OpaquePointer?
    guard sqlite3_open(directory.appendingPathComponent("live-bills.sqlite3").path,&db)==SQLITE_OK else {throw Failure.unavailable}
    let setup="""
    CREATE TABLE payments(id TEXT PRIMARY KEY,merchant TEXT,amount_twd INTEGER,state TEXT,deadline INTEGER);
    CREATE TABLE live_bindings(id TEXT PRIMARY KEY,bill_ref TEXT,plate TEXT,provider_ref TEXT,bill_refs TEXT);
    INSERT INTO payments VALUES('00000000-0000-0000-0000-000000000001','fetc',17,'starting',9999999999999);
    INSERT INTO live_bindings VALUES('00000000-0000-0000-0000-000000000001','A','ABC-1234',NULL,'["A","B"]');
    """
    guard sqlite3_exec(db,setup,nil,nil,nil)==SQLITE_OK else {throw Failure.unavailable}
    sqlite3_close(db)
    guard (try? claimChromeFill(directory:directory,paymentID:"00000000-0000-0000-0000-000000000001",bill:"A",plate:"ABC-1234",total:17)) == nil else {
        print("native_partial_claim_accepted");throw Failure.unavailable
    }
    print("native_partial_claim_denied")
    let rawRequest=Data(#"{"mode":"fill","bill_refs":["B","A"],"tab_id":"123"}"#.utf8)
    let request=try JSONDecoder().decode(ChromeFillRequest.self,from:rawRequest)
    guard Mirror(reflecting:request).children.contains(where:{$0.label == "bill_refs"}) else {
        print("native_multibill_request_failed"); throw Failure.unavailable
    }
    print("native_multibill_request_ok")
    guard (try? canonicalChromeBills(["A\n"])) == nil else {
        print("native_nonliteral_bill_accepted");throw Failure.unavailable
    }
    guard try chromeRequestBills(request)==["A","B"] else {throw Failure.unavailable}
    for text in [#"{"mode":"fill","bill_refs":["A","A"],"tab_id":"123"}"#,
                 #"{"mode":"fill","bill":"A","bill_refs":["A","B"],"tab_id":"123"}"#,
                 #"{"mode":"fill","bill_refs":[],"tab_id":"123"}"#] {
        let r=try JSONDecoder().decode(ChromeFillRequest.self,from:Data(text.utf8))
        guard (try? chromeRequestBills(r)) == nil else {throw Failure.unavailable}
    }
    guard sqlite3_open(directory.appendingPathComponent("live-bills.sqlite3").path,&db)==SQLITE_OK,
          sqlite3_exec(db,"UPDATE live_bindings SET bill_ref=''",nil,nil,nil)==SQLITE_OK else {throw Failure.unavailable}
    sqlite3_close(db)
    for refs in [["A"],["B","C"],["A","A"],["A","B","C"]] {
        guard (try? claimChromeFill(directory:directory,paymentID:"00000000-0000-0000-0000-000000000001",bills:refs,plate:"ABC-1234",total:17)) == nil else {throw Failure.unavailable}
    }
    print("native_claim_negative_ok")
    do {
        _ = try claimChromeFill(directory:directory,paymentID:"00000000-0000-0000-0000-000000000001",bills:["B","A"],plate:"ABC-1234",total:17)
    } catch {print("native_claim_exact_failed",error);throw error}
    guard (try? claimChromeFill(directory:directory,paymentID:"00000000-0000-0000-0000-000000000001",bills:["A","B"],plate:"ABC-1234",total:17)) == nil else {throw Failure.unavailable}
    print("native_multibill_claim_exact_once_ok")
    func sql(_ text:String) throws {
        var handle:OpaquePointer?
        guard sqlite3_open(directory.appendingPathComponent("live-bills.sqlite3").path,&handle)==SQLITE_OK else {throw Failure.unavailable}
        defer {sqlite3_close(handle)}
        guard sqlite3_exec(handle,text,nil,nil,nil)==SQLITE_OK else {throw Failure.unavailable}
    }
    try sql("DELETE FROM card_form_claims")
    let lock=NSLock();var successes=0
    DispatchQueue.concurrentPerform(iterations:8) { _ in
        if (try? claimChromeFill(directory:directory,paymentID:"00000000-0000-0000-0000-000000000001",bills:["B","A"],plate:"ABC-1234",total:17)) != nil {
            lock.lock();successes+=1;lock.unlock()
        }
    }
    guard successes==1 else {print("native_concurrent_claim_failed");throw Failure.unavailable}
    print("native_concurrent_claim_once_ok")
    for mutation in ["UPDATE payments SET state='paid'","UPDATE payments SET deadline=1","UPDATE payments SET amount_twd=18",
                     "UPDATE live_bindings SET provider_ref='fixture-provider'","UPDATE live_bindings SET plate='OTHER-CAR'",
                     "UPDATE live_bindings SET bill_refs='[\"A\",\"A\"]'","UPDATE live_bindings SET bill_refs='[\"B\",\"A\"]'"] {
        try sql("DELETE FROM card_form_claims;UPDATE payments SET state='starting',deadline=9999999999999,amount_twd=17;UPDATE live_bindings SET provider_ref=NULL,plate='ABC-1234',bill_ref='',bill_refs='[\"A\",\"B\"]';"+mutation)
        guard (try? claimChromeFill(directory:directory,paymentID:"00000000-0000-0000-0000-000000000001",bills:["A","B"],plate:"ABC-1234",total:17)) == nil else {throw Failure.unavailable}
    }
    try sql("DELETE FROM card_form_claims;UPDATE live_bindings SET bill_ref='A',bill_refs=NULL")
    _ = try claimChromeFill(directory:directory,paymentID:"00000000-0000-0000-0000-000000000001",bill:"A",plate:"ABC-1234",total:17)
    print("native_legacy_singleton_claim_ok")
    let expectedProgram=chromeVerifyJS(bills:["0000000003N","0000000004N"],plate:"ABC-1234",total:17,bank:"812")
    func pageOK() -> Bool {
        guard let value=context.evaluateScript(expectedProgram),context.exception==nil else {return false}
        if value.isString, let data=value.toString()?.data(using:.utf8),
           let fields=(try? JSONSerialization.jsonObject(with:data)) as? [String:Any] {
            return fields["ok"] as? Bool == true
        }
        return value.toDictionary()?["ok"] as? Bool == true
    }
    guard pageOK() else {print("native_exact_page_failed");throw Failure.unavailable}
    // Both inspect and the actual shared pre-write guard run in JavaScriptCore.
    func resultOK(_ script:String, _ key:String) -> Bool {
        context.exception=nil
        guard let value=context.evaluateScript(script),context.exception==nil else {return false}
        if value.isString, let data=value.toString()?.data(using:.utf8),
           let fields=(try? JSONSerialization.jsonObject(with:data)) as? [String:Any] {return fields[key] as? Bool == true}
        return value.toDictionary()?[key] as? Bool == true
    }
    let offlineCard=Card(pan:"OFFLINE-NOT-A-CARD",expiry:"12/30",name:"Offline Fixture",nickname:nil)
    for scope in [["0000000003N"],["0000000003N","0000000004N"]] {
        context.evaluateScript("ids="+String(decoding:try JSONEncoder().encode(scope),as:UTF8.self)+";document.querySelectorAll=()=>[];writes=0")
        let inspect=chromeVerifyJS(bill:"",plate:"",total:0,bank:"")
        let write=chromeWriteJS(bills:scope,plate:"ABC-1234",total:17,bank:"812",card:offlineCard,cvv:"OFFLINE",submit:false)
        guard resultOK(inspect,"ok"),resultOK(write,"filled"),context.evaluateScript("writes")!.toInt32()>0 else {
            print("native_fixture_write_positive_failed");throw Failure.unavailable
        }
        for evidence in [
            "[{...vis,textContent:'交易車輛',nextElementSibling:{...vis,textContent:'OTHER-CAR'}},{...vis,textContent:'交易車輛',nextElementSibling:{...vis,textContent:'ABC-1234'}}]",
            "[{...vis,textContent:'刷卡總額',nextElementSibling:{...vis,textContent:'999元'}},{...vis,textContent:'刷卡總額',nextElementSibling:{...vis,textContent:'17元'}}]",
            "[{...vis,textContent:'交易車輛',nextElementSibling:null}]",
            "[{...vis,textContent:'刷卡總額',nextElementSibling:{...vis,textContent:''}}]"
        ] {
            context.evaluateScript("document.querySelectorAll=()=>"+evidence+";writes=0")
            guard !resultOK(inspect,"ok"),!resultOK(write,"filled"),context.evaluateScript("writes")!.toInt32()==0 else {
                print("native_ambiguous_visible_evidence_accepted");throw Failure.unavailable
            }
        }
    }
    context.evaluateScript("ids=['0000000004N','0000000003N'];document.querySelectorAll=()=>[]")
    print("native_visible_evidence_inspect_write_ok")
    for scope in [["0000000003N"],["0000000003N","0000000004N"]] {
        context.evaluateScript("ids="+String(decoding:try JSONEncoder().encode(scope),as:UTF8.self))
        let inspect=chromeVerifyJS(bill:"",plate:"",total:0,bank:"")
        let write=chromeWriteJS(bills:scope,plate:"ABC-1234",total:17,bank:"812",card:offlineCard,cvv:"OFFLINE",submit:false)
        for value in ["garbage","0",""," 17","17.0","1e1","-1","1000001","9007199254740993","17\n","17\r"] {
            context.evaluateScript("fields.amount='17';fields.totalAmount="+String(decoding:try JSONEncoder().encode(value),as:UTF8.self)+";document.querySelectorAll=()=>[{...vis,textContent:'刷卡總額',nextElementSibling:{...vis,textContent:'17元'}}];writes=0")
            guard !resultOK(inspect,"ok"),!resultOK(write,"filled"),context.evaluateScript("writes")!.toInt32()==0 else {
                print("native_invalid_hidden_total_accepted",value);throw Failure.unavailable
            }
        }
        // A fee-inclusive total is NOT required to equal the base toll amount.
        context.evaluateScript("fields.amount='17';fields.totalAmount='19';document.querySelectorAll=()=>[{...vis,textContent:'刷卡總額',nextElementSibling:{...vis,textContent:'19元'}},{...vis,textContent:'交易金額',nextElementSibling:{...vis,textContent:'17元'}}]")
        let feeWrite=chromeWriteJS(bills:scope,plate:"ABC-1234",total:19,bank:"812",card:offlineCard,cvv:"OFFLINE",submit:false)
        guard resultOK(inspect,"ok"),resultOK(feeWrite,"filled") else {print("native_fee_total_precedence_failed");throw Failure.unavailable}
        for mutation in ["fields.amount='18'", "fields.amount='garbage'", "duplicates=[{name:'amount',value:'17'}]", "duplicates=[{name:'totalAmount',value:'19'}]"] {
            context.evaluateScript("fields.amount='17';fields.totalAmount='19';duplicates=[];writes=0;"+mutation)
            guard !resultOK(inspect,"ok"),!resultOK(feeWrite,"filled"),context.evaluateScript("writes")!.toInt32()==0 else {
                print("native_hidden_base_conflict_accepted");throw Failure.unavailable
            }
        }
        context.evaluateScript("duplicates=[];fields.amount='17';delete fields.totalAmount")
        guard resultOK(inspect,"ok"),resultOK(feeWrite,"filled") else {print("native_absent_total_visible_fallback_failed");throw Failure.unavailable}
        context.evaluateScript("delete fields.amount;document.querySelectorAll=()=>[]")
        guard !resultOK(inspect,"ok") else {print("native_missing_all_totals_accepted");throw Failure.unavailable}
        context.evaluateScript("fields.amount='17';fields.totalAmount='17';document.querySelectorAll=()=>[]")
        guard resultOK(inspect,"ok"),resultOK(write,"filled") else {throw Failure.unavailable}
    }
    context.evaluateScript("ids=['0000000004N','0000000003N'];document.querySelectorAll=()=>[]")
    print("native_strict_hidden_fee_total_inspect_write_ok")

    // Optional native submit must not bypass the worker's effective-target guard.
    context.evaluateScript("let clicks=0;let overrideAction=null,overrideMethod=null;let wrongForm=false;let buttonCount=1;const submitButton={...vis,tagName:'BUTTON',type:'submit',disabled:false,innerText:'確定',get form(){return wrongForm?{}:form},get formAction(){return overrideAction},get formMethod(){return overrideMethod},getAttribute(n){return n==='formaction'?overrideAction:n==='formmethod'?overrideMethod:null},click(){clicks++}};document.querySelectorAll=s=>s==='a,button,input[type=submit]'?Array(buttonCount).fill(submitButton):[]")
    let submit=chromeWriteJS(bills:["0000000003N","0000000004N"],plate:"ABC-1234",total:17,bank:"812",card:offlineCard,cvv:"OFFLINE",submit:true)
    guard resultOK(submit,"filled"),context.evaluateScript("clicks")!.toInt32()==1 else {print("native_submit_fixture_failed");throw Failure.unavailable}
    for mutation in ["wrongForm=true", "overrideAction='https://www.fetc.net.tw/WRONG'", "overrideMethod='get'", "buttonCount=0", "buttonCount=2", "form.action='https://www.fetc.net.tw/WRONG'"] {
        context.evaluateScript("wrongForm=false;overrideAction=null;overrideMethod=null;buttonCount=1;clicks=0;form.action='https://www.fetc.net.tw/UX0604Repay/UX060402RepayConfirm';"+mutation)
        guard !resultOK(submit,"filled"),context.evaluateScript("clicks")!.toInt32()==0 else {print("native_effective_submit_target_accepted");throw Failure.unavailable}
    }
    context.evaluateScript("form.action='https://www.fetc.net.tw/UX0604Repay/UX060402RepayConfirm';document.querySelectorAll=()=>[]")
    print("native_effective_submit_target_ok")
    context.evaluateScript("document.querySelectorAll=()=>[{...vis,textContent:'刷卡總額',nextElementSibling:{...vis,textContent:'unreadable'}}]")
    guard !pageOK() else {print("native_unreadable_visible_total_accepted");throw Failure.unavailable}
    context.evaluateScript("document.querySelectorAll=()=>[]")
    context.evaluateScript("duplicates.push({name:'cln',value:'OTHER-CAR'})")
    guard !pageOK() else {print("native_hidden_duplicate_accepted");throw Failure.unavailable}
    context.evaluateScript("duplicates.length=0")
    for mutation in ["ids=['0000000003N']","ids=['0000000003N','0000000004N','OTHER']","ids=['0000000003N','0000000004N','0000000003N']",
                     "fields.cln='OTHER-CAR'","fields.totalAmount='18'","fields.creditCardBank='000'", "location.pathname='/MemberFake'","location.origin='https://www.fetc.net.tw.evil'"] {
        context.evaluateScript("ids=['0000000004N','0000000003N'];fields.cln='ABC-1234';fields.totalAmount='17';fields.creditCardBank='812';location.pathname='/Member';location.origin='https://www.fetc.net.tw';"+mutation)
        guard !pageOK() else {print("native_page_mutation_accepted");throw Failure.unavailable}
    }
    print("native_page_exact_set_mutations_ok")
}
