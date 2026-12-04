"""Trusted local operator CLI for non-payment waiting records.

notice (alias register) sends once; inspect/list/check never send. resume claims
one fresh query, finish persists its observed result. No actor/destination flags.
Use the Hermes launcher interpreter; all imports are bootstrapped in this process.
"""
import argparse
import json
from pathlib import Path
import sys
from fetc_payment_bridge import Blocked, PRIVATE
from fetc_waiting_runtime import WaitingRuntime, ClearingProbe, CronHandoff


def build_runtime():
    source=Path.home()/'.local/share/hermes-agent'
    sys.path.insert(0,str(source))
    import hermes_bootstrap  # noqa: F401
    from hermes_constants import get_hermes_home
    home=Path(get_hermes_home()).resolve()
    if home!=(Path.home()/'.hermes').resolve(): raise Blocked('default_profile_only')
    # Do not construct either executor just to read policy or pending state.
    from types import SimpleNamespace
    import re
    import stat
    policy_file=PRIVATE/'policy.json'
    info=policy_file.lstat()
    import os
    if not stat.S_ISREG(info.st_mode) or info.st_uid!=os.getuid() or info.st_mode&0o077:
        raise Blocked('unsafe_policy')
    data=json.loads(policy_file.read_text())
    policy=SimpleNamespace(bot=data['line_bot_id'],user=data['line_user_id'])
    if not all(isinstance(v,str) and re.fullmatch(r'U[0-9a-f]{32}',v) for v in (policy.bot,policy.user)):
        raise Blocked('invalid_policy_actor')

    def sender(payload,key):
        # Lazy: list/check/finish never load a channel credential or use network.
        import os
        import urllib.request
        from dotenv import dotenv_values
        from fetc_payment_io import LinePush
        token=os.environ.get('LINE_CHANNEL_ACCESS_TOKEN') or dotenv_values(home/'.env').get('LINE_CHANNEL_ACCESS_TOKEN')
        if not token: raise Blocked('line_channel_unavailable')
        req=urllib.request.Request('https://api.line.me/v2/bot/info',headers={'Authorization':'Bearer '+token})
        try:
            with urllib.request.urlopen(req,timeout=10) as response:
                bot=json.loads(response.read(65536))['userId']
        except Exception: raise Blocked('line_identity_unverified') from None
        if bot!=policy.bot: raise Blocked('line_identity_mismatch')
        return LinePush(token,policy.user)(payload,key)

    return WaitingRuntime(PRIVATE/'hermes-bridge/waiting.sqlite3',policy,sender,
        ClearingProbe(PRIVATE/'live-bills.sqlite3'),CronHandoff(home,policy))


def main(argv=None,*,runtime=None,mode=None):
    parser=argparse.ArgumentParser(description=__doc__)
    commands=parser.add_subparsers(dest='command',required=True)
    notice=commands.add_parser('notice',aliases=['register'])
    notice.add_argument('plate'); notice.add_argument('--bills-json',required=True)
    notice.add_argument('--total','--amount',dest='total',required=True,type=int,
        help='query arrears TWD, NOT fee-inclusive total')
    notice.add_argument('--fee-inclusive-total',type=int,default=None)
    notice.add_argument('--supersede',action='store_true',help='explicitly replace changed/expired terminal notification')
    notice.add_argument('--summary',default='')
    commands.add_parser('list'); commands.add_parser('check'); commands.add_parser('recover')
    for command in ('inspect','resume','show-card'):
        commands.add_parser(command).add_argument('id')
    finish=commands.add_parser('finish'); finish.add_argument('id')
    finish.add_argument('--failed',action='store_true')
    finish.add_argument('--plate'); finish.add_argument('--bills-json'); finish.add_argument('--total',type=int)
    finish.add_argument('--session'); finish.add_argument('--tab'); finish.add_argument('--observed-at',type=int)
    args=parser.parse_args(argv)
    if mode is None and runtime is None:
        from fetc_mode import load_mode
        mode=load_mode()
    if mode=='query':
        # Query-only install: no payment storage exists and no card may be offered.
        if args.command=='check':
            print(json.dumps({'state':'clear','payment_allowed':False,'mode':'query'})); return 0
        print(json.dumps({'error':'query_only_mode'})); return 2
    try:
        rt=runtime if runtime is not None else build_runtime()
        if args.command in ('notice','register'):
            result=rt.notice(args.plate,json.loads(args.bills_json),args.total,args.summary,
                supersede=args.supersede,fee_inclusive_total=args.fee_inclusive_total)
            if runtime is None:
                # The initial-query tab is done once the notice is out.
                from fetc_tabs import cleanup_quietly
                cleanup_quietly()
        elif args.command=='list': result=rt.records()
        elif args.command=='inspect': result=rt.inspect(args.id)
        elif args.command=='resume': result=rt.resume(args.id)
        elif args.command=='show-card': result=rt.show_card(args.id)
        elif args.command=='recover': result=rt.tick()
        elif args.command=='check':
            blocked=rt.blocked() or any(r['state']=='preparing' for r in rt.records())
            result={'state':'held' if blocked else 'clear','payment_allowed':not blocked}
        else:
            result=rt.finish(args.id,args.plate,json.loads(args.bills_json) if args.bills_json else None,
                args.total,args.session,args.tab,args.observed_at,failed=args.failed)
        print(json.dumps(result,ensure_ascii=False)); return 0
    except Exception as error:
        # Only our fixed error codes, never arbitrary API/DB response strings.
        code=str(error) if isinstance(error,Blocked) else 'waiting_operation_failed'
        print(json.dumps({'error':code})); return 2


if __name__=='__main__': sys.exit(main())
