"""Default-profile FETC payment integration (live payments + waiting flow).
Uses the native LINE adapter's authenticated raw-body boundary. It does not
register agent tools, read CVV/PAN, modify the shared adapter, or touch family.
"""
from pathlib import Path
import sys


def public_live_error(live):
    error=getattr(live,'last_error',None)
    if error is None:return None
    if error=='approval_expired_requires_fresh_query':return error
    return 'live_operation_blocked'


def register(ctx):
    from hermes_constants import get_hermes_home
    home=Path(get_hermes_home()).resolve()
    if home!=(Path.home()/'.hermes').resolve():return
    scripts=home/'skills/fetc-query/scripts'

    def wire(native,adapter):
        if getattr(adapter,'_hermes_profile_name','default') not in {'','default',None}:return
        if not getattr(adapter,'_bot_user_id',None):return
        if native is None or native.frozen:
            raise RuntimeError('external_gateway_restart_required')
        import asyncio
        from aiohttp import web
        sys.path.insert(0,str(scripts)) if str(scripts) not in sys.path else None
        from fetc_payment_bridge import PRIVATE, load_executor_module
        from fetc_payment_gateway import adapter_eligible, payment_middleware
        from fetc_payment_io import LinePush
        from fetc_live_runtime import CombinedRuntime, LiveRuntime
        from fetc_waiting_runtime import WaitingRuntime, ClearingProbe, CronHandoff
        e=load_executor_module()
        policy=e.Policy(e.private_json(PRIVATE/'policy.json'))
        if not adapter_eligible(adapter,policy):
            raise RuntimeError('payment_line_identity_mismatch')
        # Real cryptographic verifier from this native adapter module and this
        # adapter's scoped channel credential; not a model-provided approval.
        line_module=sys.modules[adapter.__class__.__module__]
        signature_check=getattr(line_module,'verify_line_signature')
        def verify(body,signature):
            return signature_check(body,signature,adapter.channel_secret)
        sender=LinePush(adapter.channel_access_token,policy.user)
        # The live runtime drives real transactions through the controlled
        # browser worker. If it cannot be built (e.g. config.json missing),
        # the waiting flow still serves and no live payment is accepted.
        try:
            live=LiveRuntime(sender)
        except Exception:
            live=None
        waiting=WaitingRuntime(PRIVATE/'hermes-bridge/waiting.sqlite3',policy,sender,
            ClearingProbe(PRIVATE/'live-bills.sqlite3'),CronHandoff(home,policy))
        runtime=CombinedRuntime(live,sender,policy,waiting=waiting)

        state={'started':False,'last_tick':'idle'}
        task=None
        stopping=asyncio.Event()
        webhook_workers=set()

        def worker_done(worker):
            webhook_workers.discard(worker)
            # Retrieve errors even if the request that awaited this worker left.
            if not worker.cancelled():worker.exception()

        def accepting_payment():
            # LINE marks the adapter disconnected before awaiting runner teardown.
            return state['started'] and not stopping.is_set() and adapter.is_connected

        async def run_payment(operation,*args):
            if not accepting_payment():
                raise RuntimeError('payment_stopping')
            worker=asyncio.create_task(asyncio.to_thread(operation,*args))
            webhook_workers.add(worker)
            worker.add_done_callback(worker_done)
            return await asyncio.shield(worker)

        native.middlewares.append(web.middleware(payment_middleware(adapter,runtime,verify,run_payment=run_payment)))
        async def poll():
            while not stopping.is_set():
                if accepting_payment():
                    try:
                        result=await asyncio.to_thread(runtime.tick)
                        state['last_tick']=result['state']
                    except Exception:
                        state['last_tick']='blocked'
                try:await asyncio.wait_for(stopping.wait(),timeout=3)
                except asyncio.TimeoutError:pass
        async def startup(app):
            nonlocal task
            stopping.clear()
            task=asyncio.create_task(poll(),name='fetc-payment-poll')
            state['started']=True
        async def shutdown(app):
            state['started']=False
            stopping.set()
        async def cleanup(app):
            await shutdown(app)
            # Cancelling to_thread only cancels its awaiter, not the worker.
            if task is not None:await asyncio.shield(task)
            if webhook_workers:
                await asyncio.gather(*(asyncio.shield(worker) for worker in webhook_workers),return_exceptions=True)
        async def health(request):
            return web.json_response({'plugin':'fetc-payment',
                'started':accepting_payment(),'last_tick':state['last_tick'],
                'live_available':live is not None,'waiting_flow_version':1,
                'multi_bill_flow_version':getattr(live,'multi_bill_flow_version',0),
                'live_error':public_live_error(live),
                'live_error_at':getattr(live,'last_error_at',None),
                'armed':await asyncio.to_thread(runtime.is_armed)},headers={'Cache-Control':'no-store'})
        native.on_startup.append(startup)
        native.on_shutdown.append(shutdown)
        native.on_cleanup.append(cleanup)
        native.router.add_get('/line/fetc-payment/health',health)
    ctx.register_platform_handler('line',wire)
