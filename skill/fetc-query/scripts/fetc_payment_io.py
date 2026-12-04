"""Non-logging LINE push transport (used by the live and waiting flows).
The caller must supply the executor policy's recipient and a trusted token.
Do not put raw webhook bytes or the CVV request URL into model context.
"""
import json
import urllib.error
import urllib.request
import uuid


class TransportError(Exception):
    pass


class LinePush:
    def __init__(self, token, user, opener=urllib.request.urlopen):
        self._token = token
        self._user = user
        self._opener = opener

    def __call__(self, payload, retry_key):
        if payload.get('to') != self._user:
            raise TransportError('recipient_mismatch')
        try:
            uuid.UUID(retry_key)
        except (ValueError,TypeError):
            raise TransportError('invalid_retry_key') from None
        if payload.get('notificationDisabled') is not False or not payload.get('messages'):
            raise TransportError('invalid_delivery')
        req=urllib.request.Request('https://api.line.me/v2/bot/message/push',
             data=json.dumps(payload,ensure_ascii=False).encode('utf-8'),method='POST',
             headers={'Authorization':'Bearer '+self._token,'Content-Type':'application/json',
                      'X-Line-Retry-Key':retry_key})
        try:
            with self._opener(req,timeout=15) as response:
                data=json.loads(response.read(65536))
        except urllib.error.HTTPError as error:
            if error.code != 409:
                raise TransportError('line_send_rejected') from None
            try:
                data=json.loads(error.read(65536))
            except Exception:
                raise TransportError('line_retry_receipt_missing') from None
        except Exception:
            raise TransportError('line_delivery_unknown') from None
        try:
            message_id=data['sentMessages'][0]['id']
            if not isinstance(message_id,str) or not message_id.isdecimal():
                raise ValueError()
            return {'message_id':message_id}
        except Exception:
            raise TransportError('line_receipt_invalid') from None
