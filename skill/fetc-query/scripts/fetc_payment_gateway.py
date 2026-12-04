"""Default-profile LINE routing using the original signed bytes.
Ordinary requests stay with the core handler; reserved payment postbacks never
reach it, even if a stale button is tapped when no payment is pending.
"""
import asyncio
import json
import uuid

# 'pe:v1:' is the retired simulation prefix: still reserved so an old button
# can never reach the ordinary (agent) handler.
PAYMENT_PREFIXES=('pe:v1:','pe:live:v1:','fetc:cancel:','fetc:wait:v1:')


def adapter_eligible(adapter,policy):
    return (getattr(adapter,'_hermes_profile_name','default') in {'','default',None}
            and getattr(adapter,'_bot_user_id',None)==policy.bot
            and policy.user in getattr(adapter,'allowed_users',set()))


def payment_middleware(adapter,runtime,verify,respond=None,*,run_payment=asyncio.to_thread):
    def response(data,status=200):
        if respond:return respond(data,status=status)
        from aiohttp import web
        return web.json_response(data,status=status,headers={'Cache-Control':'no-store'})

    async def middleware(request,handler):
        if request.method!='POST' or request.path!=adapter.webhook_path:
            return await handler(request)
        try:
            raw=await request.read()
            envelope=json.loads(raw)
            events=envelope.get('events',[])
            if not isinstance(events,list):raise ValueError()
        except Exception:
            return await handler(request)
        policy=runtime.policy
        reserved=[]; ok=[]
        for index,event in enumerate(events):
            if not isinstance(event,dict):continue
            postback=event.get('postback')
            data=postback.get('data') if isinstance(postback,dict) else None
            if (event.get('type')=='postback' and isinstance(data,str)
                    and data.startswith(PAYMENT_PREFIXES)):
                reserved.append(index)
            elif (event.get('type')=='message'
                    and event.get('source')=={'type':'user','userId':policy.user}):
                message=event.get('message')
                if (isinstance(message,dict) and message.get('type')=='text'
                        and isinstance(message.get('text'),str) and message['text'].strip().upper()=='OK'):
                    ok.append((index,message.get('quotedMessageId')))
        if not reserved and not ok:return await handler(request)
        if envelope.get('destination')!=policy.bot:
            if not reserved:return await handler(request)
            return response({'error':'unexpected_line_destination'},400)

        # An OK candidate can require simulator storage to classify. Authenticate
        # the original envelope before consulting either routing lookup.
        signature=request.headers.get('X-Line-Signature','')
        if not verify(raw,signature):return response({'error':'invalid_signature'},401)

        # Read-only routing stays available during shutdown so ordinary quotes
        # still pass through and historical payment quotes stay private.
        scoped_ok=[]; plain=[]; unavailable=False
        if ok:
            try:
                pending,prompt_id=await asyncio.to_thread(runtime.approval_target)
            except Exception:
                pending,prompt_id=False,None
                unavailable=True
            if pending:
                for index,quote in ok:
                    if not quote or quote==prompt_id:
                        scoped_ok.append(index)
                        # A typed OK never approves (only the button does), quoted or not: say so.
                        if events[index].get('mode')=='active':plain.append(events[index])
        # Historical prompt replies are reserved traffic, not new approvals.
        # Consult durable delivery history even with no current pending fixture.
        scoped=set(scoped_ok)
        other_quotes={i:quote for i,quote in ok
                      if i not in scoped and isinstance(quote,str) and quote}
        historical=[]; unclassified=set()
        if other_quotes:
            try:
                recorded=await asyncio.to_thread(runtime.recorded_prompt_ids,set(other_quotes.values()))
                historical=[i for i,quote in other_quotes.items() if quote in recorded]
            except Exception:
                unavailable=True
                unclassified=set(other_quotes)
        consumed=set(reserved+scoped_ok+historical) | unclassified
        if not consumed:return await handler(request)

        # Dispatch only the ordinary events from the verified envelope. Keep
        # them independent of fixture, Executor, and LINE delivery failures.
        dispatch_failed=False
        for index,event in enumerate(events):
            if index not in consumed and isinstance(event,dict):
                try:await adapter._dispatch_event(event)
                except Exception:dispatch_failed=True

        owner_postback=any(events[i].get('source')=={'type':'user','userId':policy.user} for i in reserved)
        error=None
        # The Executor receives the whole signed envelope; do not pass it an
        # envelope with quotes we could not classify. Ordinary dispatch above
        # uses the adapter's own redelivery deduplication.
        if not unclassified and (scoped_ok or owner_postback):
            try:
                armed=bool(scoped_ok) or await run_payment(runtime.is_armed)
            except Exception:
                armed=False
                unavailable=True
            if armed and len(raw)>256*1024:
                error=('payment_body_too_large',413)
            elif armed:
                try:
                    await run_payment(runtime.receive,raw,signature,verify)
                    for event in plain:
                        event_id=event.get('webhookEventId','')
                        if not isinstance(event_id,str) or not event_id:continue
                        payload={'to':policy.user,'notificationDisabled':False,'messages':[{'type':'text',
                            'text':'打字不算，請按卡片上的按鈕。'}]}
                        key=str(uuid.uuid5(uuid.NAMESPACE_URL,'fetc:ok-guidance:'+event_id))
                        await run_payment(runtime.send,payload,key)
                except Exception:error=('payment_processing_retry_required',503)
        if dispatch_failed:return response({'error':'ordinary_dispatch_retry_required'},503)
        if unavailable:return response({'error':'payment_unavailable'},503)
        if error:return response({'error':error[0]},error[1])
        return response({'status':'ok'})
    middleware.__middleware_version__=2
    return middleware
