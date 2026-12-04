"""New live start requires a one-use waiting proof; existing tick is separate.

PLATE BILL FEE_INCLUSIVE_TOTAL TAB --wait-id ID
PLATE --bills-json '["BILL1","BILL2"]' FEE_INCLUSIVE_TOTAL TAB --wait-id ID
The positional binding is an assertion only; persisted fresh binding/tab wins.
"""
import argparse
import json
import sys
from fetc_payment_bridge import Blocked
from fetc_waiting_runtime import FRESH_SECONDS


def build_live_runtime(tab,policy):
    # Lazy: rejected proofs never load channel credentials or construct executor.
    from dotenv import dotenv_values
    from pathlib import Path
    import os
    from fetc_payment_io import LinePush
    from fetc_live_runtime import LiveRuntime
    token=os.environ.get('LINE_CHANNEL_ACCESS_TOKEN') or dotenv_values(Path.home()/'.hermes/.env').get('LINE_CHANNEL_ACCESS_TOKEN')
    if not token: raise Blocked('line_channel_unavailable')
    return LiveRuntime(LinePush(token,policy.user),tab_id=tab)


def main(argv=None,*,waiting=None,runtime_factory=None,mode=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('plate'); parser.add_argument('bill',nargs='?')
    parser.add_argument('--bills-json')
    parser.add_argument('amount',type=int,help='actual site fee-inclusive total')
    parser.add_argument('tab'); parser.add_argument('--wait-id',required=True)
    args=parser.parse_args(argv)
    if mode is None and waiting is None and runtime_factory is None:
        from fetc_mode import load_mode
        mode=load_mode()
    if mode=='query':
        print(json.dumps({'error':'query_only_mode'})); return 2
    try:
        from fetc_waiting_runtime import binding
        if args.bills_json is not None and args.bill is not None:
            raise Blocked('ambiguous_bill_scope')
        bills=binding(args.plate,json.loads(args.bills_json) if args.bills_json is not None else [args.bill],1)['bill_ids']
        from fetc_waiting import build_runtime
        wait=waiting if waiting is not None else build_runtime()
        r=wait.inspect(args.wait_id)
        if r['state']!='verified': raise Blocked('waiting_proof_not_verified')
        fresh=r['fresh']
        if (args.plate!=fresh['plate'] or bills!=fresh['bill_ids'] or args.tab!=fresh['tab']):
            raise Blocked('waiting_binding_mismatch')
        if wait.clock()>=r['expires_at'] or not 0<=wait.clock()-fresh['observed_at']<=FRESH_SECONDS:
            raise Blocked('stale_waiting_proof')
        if wait.blocked(): raise Blocked('payment_blocked')
        if runtime_factory is None:
            # Only the fresh re-query tab may stay; the worker needs it unique.
            from fetc_tabs import cleanup_quietly
            cleanup_quietly(keep=[fresh['tab']])
        rt=(runtime_factory(fresh['tab']) if runtime_factory is not None
            else build_live_runtime(fresh['tab'],wait.policy))
        actual=rt.inspect_preparation()
        if ('bill_ref' in actual)==('bill_refs' in actual):
            raise Blocked('checkout_query_binding_mismatch')
        actual_bills=binding(actual.get('plate'),actual.get('bill_refs',[actual.get('bill_ref')]),1)['bill_ids']
        if (actual.get('plate')!=fresh['plate'] or actual_bills!=fresh['bill_ids']
                or type(actual.get('arrears_twd')) is not int or actual['arrears_twd']!=fresh['total']
                or type(actual.get('amount_twd')) is not int or actual['amount_twd']!=args.amount
                or not actual['arrears_twd']<=actual['amount_twd']<=100000):
            raise Blocked('checkout_query_binding_mismatch')
        # Last check and durable one-use transition, after all read-only browser
        # inspection, immediately before native stage/activate. Never roll back
        # a claim after any downstream failure; uncertain work stays preparing.
        claimed=wait.consume(args.wait_id,fresh['plate'],fresh['bill_ids'],actual['arrears_twd'],fresh['tab'])
        scope=claimed['bill_ids'][0] if len(claimed['bill_ids'])==1 else claimed['bill_ids']
        staged=rt.stage(claimed['plate'],scope,actual['amount_twd'])
        rt.activate(staged['id'],scope)
        wait.payment_handoff(args.wait_id,staged['id'],actual['amount_twd'])
        result=rt.send_prompt(staged['id'])
        print(json.dumps(result,ensure_ascii=False)); return 0
    except Exception as error:
        code=str(error) if isinstance(error,Blocked) else 'live_start_failed'
        print(json.dumps({'error':code})); return 2


if __name__=='__main__': sys.exit(main())
