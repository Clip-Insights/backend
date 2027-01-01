import os

from django.core.asgi import get_asgi_application

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'core.settings')

django_application = get_asgi_application()

# Cloud Run caps request bodies at 32 MiB over HTTP/1 and not at all over HTTP/2.
# Django stores the whole body, in memory on Cloud Run, before it checks who sent it.
MAX_REQUEST_BODY_BYTES = 32 * 1024 * 1024


class RequestBodyTooLarge(Exception):
    pass


async def application(scope, receive, send):
    headers = list(scope.get('headers', ()))
    has_length = any(name == b'content-length' for name, _ in headers)
    received = 0

    async def receive_body():
        nonlocal received
        message = await receive()
        received += len(message.get('body', b''))
        if received > MAX_REQUEST_BODY_BYTES:
            raise RequestBodyTooLarge
        if message['type'] == 'http.request' and not message.get('more_body') and received and not has_length:
            # Optional in HTTP/2, but Django and DRF read a missing length as an empty body.
            # Django looks at the headers only after this last message.
            headers.append((b'content-length', str(received).encode()))
        return message

    try:
        await django_application({**scope, 'headers': headers}, receive_body, send)
    except RequestBodyTooLarge:
        # Django reads the full body before it responds, so nothing has been sent yet.
        await send({'type': 'http.response.start', 'status': 413, 'headers': [(b'content-type', b'text/plain')]})
        await send({'type': 'http.response.body', 'body': b'Request body too large'})
