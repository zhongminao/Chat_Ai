"""Single-worker, same-origin OIDC ingress for the existing enterprise ASGI app."""

import asyncio
from dataclasses import dataclass, field
from hmac import compare_digest
import os
import re
from secrets import token_urlsafe
from time import monotonic, time
from urllib.parse import urlsplit

import anyio
import httpx
import jwt
from oauthlib.oauth2 import OAuth2Error, WebApplicationClient
from starlette.requests import Request
from starlette.responses import PlainTextResponse, RedirectResponse

from agent.enterprise.accounts import Guest
from agent.enterprise.attachments import FileTooLarge, upload_content_length

from .provider import CALLBACK, InvalidOIDC, Metadata, Provider


START = '/oauth2/start'
SIGN_OUT = '/oauth2/sign_out'
FLOW_COOKIE = '__Host-chat-ai-oidc-flow'
SESSION_COOKIE = '__Host-chat-ai-oidc-session'
GUEST_COOKIE = '__Host-chat-ai-guest'
GUEST_SECONDS = 3600
GUEST_LIMIT = 256
GUEST_SWEEP_SECONDS = 2
GUEST_MAX_BODY = 16384
FLOW_SECONDS = 300
SESSION_SECONDS = 3600
FLOW_LIMIT = 1024
SESSION_LIMIT = 4096
UPSTREAM_HEADERS = {b'x-chat-ai-proxy-secret', b'x-chat-ai-oidc-subject', b'cookie', b'authorization'}
CONTROL_HEADERS = {'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer'}
OPAQUE = re.compile(r'[A-Za-z0-9_-]{43}\Z')
SESSION_FILES = re.compile(r'/api/sessions/[a-f0-9]{32}/files\Z')
ARTIFACT = re.compile(r'/api/sessions/[a-f0-9]{32}/files/artifact\Z')


@dataclass
class Flow:
    deadline: float
    state: str = field(repr=False)
    nonce: str = field(repr=False)
    verifier: str = field(repr=False)
    metadata: Metadata
    claimed: bool = False


@dataclass(frozen=True)
class Session:
    subject: str
    deadline: float


def cookie(request, name):
    # Inspect all Cookie fields, not Request.cookies' last-wins dictionary.
    values = [v.strip() for header in request.headers.getlist('cookie') for part in header.split(';')
              for k, _, v in [part.strip().partition('=')] if k.strip() == name]
    return values[0] if len(values) == 1 and OPAQUE.fullmatch(values[0]) else ''


def set_cookie(response, name, value='', expiry=0):
    response.set_cookie(name, value, max_age=expiry, secure=True, httponly=True, samesite='lax', path='/')


def prune(store, now):
    for key in [key for key, value in store.items() if value.deadline <= now]:
        del store[key]


def new_http_client():
    # Never put any tenant credentials in redirects or follow provider redirects.
    return httpx.AsyncClient(follow_redirects=False, trust_env=False, timeout=httpx.Timeout(10),
                             headers={'Accept': 'application/json'})


class OIDCIngress:
    def __init__(self, app, settings, provider, *, client_factory=None, revoke_guest=None):
        if settings is None or (settings.issuer, settings.origin) != (provider.issuer, provider.origin):
            raise ValueError('Enterprise account config and OIDC issuer/origin must match')
        self.app = app
        self.provider = provider
        self.secret = settings.proxy_secret.encode('ascii')
        self.file_uploads = bool(settings.sandbox and settings.file_uploads)
        self.host = urlsplit(settings.origin).netloc.lower()
        self.client_factory = client_factory or new_http_client
        self.flows: dict[str, Flow] = {}
        self.sessions: dict[str, Session] = {}
        self.guests = {} if settings.guests else None
        # The VM's embedded IdP passes the FastAPI app directly, without extra callbacks.
        if revoke_guest is None and settings.guests:
            revoke_guest = getattr(getattr(app, 'state', None), 'revoke_guest', None)
        self.revoke_guest = revoke_guest
        if settings.guests and not callable(self.revoke_guest):
            raise ValueError('Guest mode requires a sandbox cleanup callback')
        self._discovery = None
        self._discovery_until = 0
        self._discovery_lock = asyncio.Lock()

    async def discover(self, client):
        async with self._discovery_lock:
            if monotonic() >= self._discovery_until:
                self._discovery = await self.provider.discover(client)
                self._discovery_until = monotonic() + 300
            return self._discovery

    async def start(self, request):
        with anyio.fail_after(15):
            async with self.client_factory() as client:
                metadata = await self.discover(client)
        now = monotonic()
        prune(self.flows, now)
        self.flows.pop(cookie(request, FLOW_COOKIE), None)
        if len(self.flows) >= FLOW_LIMIT:
            return PlainTextResponse('Too many sign-in attempts; try again later', 503, headers=CONTROL_HEADERS)
        key = token_urlsafe(32)
        flow = Flow(now + FLOW_SECONDS, token_urlsafe(32), token_urlsafe(32), token_urlsafe(48), metadata)
        url = self.provider.authorize_url(metadata, flow.state, flow.nonce, flow.verifier)
        self.flows[key] = flow
        response = RedirectResponse(url, 303, headers=CONTROL_HEADERS)
        set_cookie(response, FLOW_COOKIE, key, FLOW_SECONDS)
        return response

    async def callback(self, request):
        flow_key = cookie(request, FLOW_COOKIE)
        flow = self.flows.get(flow_key)
        if flow is None or flow.claimed or flow.deadline <= monotonic():
            response = PlainTextResponse('Sign-in failed; return to / and try again', 401, headers=CONTROL_HEADERS)
            set_cookie(response, FLOW_COOKIE)
            return response
        flow.claimed = True  # One use, claimed before the first await.
        try:
            query = request.query_params
            for field_name in ('state', 'code', 'error', 'iss'):
                if len(query.getlist(field_name)) > 1:
                    raise InvalidOIDC('Duplicate authorization response parameter')
            state = query.get('state', '')
            if not OPAQUE.fullmatch(state) or not compare_digest(state, flow.state):
                raise InvalidOIDC('Authorization state mismatch')
            uri = self.provider.callback + '?' + str(query)
            code = WebApplicationClient(self.provider.client_id).parse_request_uri_response(uri, state=flow.state)['code']
            callback_issuer = query.get('iss')
            if (callback_issuer is not None or flow.metadata.require_callback_issuer) and callback_issuer != self.provider.issuer:
                raise InvalidOIDC('Authorization response issuer mismatch')
            with anyio.fail_after(15):
                async with self.client_factory() as client:
                    subject, expiry = await self.provider.exchange(client, flow.metadata, code, flow.verifier, flow.nonce)
            lifetime = min(int(expiry - time()), SESSION_SECONDS)
            now = monotonic()
            if lifetime <= 0 or flow.deadline <= now or self.flows.get(flow_key) is not flow:
                raise InvalidOIDC('Expired or cancelled sign-in transaction')
            prune(self.sessions, now)
            self.sessions.pop(cookie(request, SESSION_COOKIE), None)
            if len(self.sessions) >= SESSION_LIMIT:
                response = PlainTextResponse('Too many signed-in sessions; try again later', 503, headers=CONTROL_HEADERS)
            else:
                session_key = token_urlsafe(32)
                self.sessions[session_key] = Session(subject, now + lifetime)
                response = RedirectResponse('/', 303, headers=CONTROL_HEADERS)
                set_cookie(response, SESSION_COOKIE, session_key, lifetime)
                self.clear_guest(request, response)
        except (httpx.HTTPError, httpx.InvalidURL, jwt.PyJWTError, OAuth2Error, TimeoutError, ValueError, TypeError, OverflowError):
            # Never expose provider errors: they may contain token claims or credentials.
            response = PlainTextResponse('Sign-in failed; return to / and try again', 401, headers=CONTROL_HEADERS)
        finally:
            self.flows.pop(flow_key, None)
        set_cookie(response, FLOW_COOKIE)
        return response

    def clear_guest(self, request, response):
        if self.guests is not None:
            if guest := self.guests.get(cookie(request, GUEST_COOKIE)):
                guest.deadline = 0
                response.headers['Clear-Site-Data'] = '"storage"'
            set_cookie(response, GUEST_COOKIE)

    def sign_out(self, request):
        self.flows.pop(cookie(request, FLOW_COOKIE), None)
        self.sessions.pop(cookie(request, SESSION_COOKIE), None)
        response = RedirectResponse('/', 303, headers={**CONTROL_HEADERS, 'Clear-Site-Data': '"storage"'})
        set_cookie(response, FLOW_COOKIE)
        set_cookie(response, SESSION_COOKIE)
        self.clear_guest(request, response)
        return response

    def local_navigation(self, request):
        # The existing UI uses GET links. Block cross-origin start/logout from modern browsers.
        fetch_site, origins = (request.headers.getlist(h) for h in ('sec-fetch-site', 'origin'))
        return (not fetch_site or fetch_site in (['same-origin'], ['none'])) and (not origins or origins == [self.provider.origin])

    def live_session(self, key):
        session = self.sessions.get(key)
        if session is not None and session.deadline <= monotonic():
            del self.sessions[key]
            return None
        return session

    async def reap_guests(self):
        async def retire(key, guest):
            if await anyio.to_thread.run_sync(self.revoke_guest, guest.id):
                self.guests.pop(key, None)

        while True:
            await anyio.sleep(GUEST_SWEEP_SECONDS)
            async with anyio.create_task_group() as tasks:
                for key, guest in tuple(self.guests.items()):
                    if not guest.active():
                        tasks.start_soon(retire, key, guest)

    async def __call__(self, scope, receive, send):
        if scope['type'] == 'lifespan':
            async with anyio.create_task_group() as tasks:
                if self.guests is not None:
                    tasks.start_soon(self.reap_guests)
                await self.app(scope, receive, send)
                tasks.cancel_scope.cancel()
            return
        if scope['type'] == 'websocket':
            await send({'type': 'websocket.close', 'code': 1008})
            return
        request = Request(scope)
        hosts = request.headers.getlist('host')
        if scope['scheme'] != 'https' or len(hosts) != 1 or hosts[0].lower() != self.host:
            await PlainTextResponse('Invalid HTTPS origin', 400, headers=CONTROL_HEADERS)(scope, receive, send)
            return
        path = scope['path']
        if path in (START, CALLBACK, SIGN_OUT):
            if request.method != 'GET':
                response = PlainTextResponse('Method not allowed', 405, headers={**CONTROL_HEADERS, 'Allow': 'GET'})
            elif path != CALLBACK and not self.local_navigation(request):
                response = PlainTextResponse('Cross-origin authentication navigation denied', 403, headers=CONTROL_HEADERS)
            elif path == SIGN_OUT:
                response = self.sign_out(request)
            elif path == CALLBACK:
                response = await self.callback(request)
            else:
                try:
                    response = await self.start(request)
                except (httpx.HTTPError, httpx.InvalidURL, OAuth2Error, TimeoutError, ValueError, TypeError):
                    response = PlainTextResponse('Sign-in provider unavailable', 503, headers=CONTROL_HEADERS)
            await response(scope, receive, send)
            return

        # Edit the raw ASGI header list: this drops every copy, including duplicates/case variants.
        # Do not synthesize Origin; account authorization needs the browser's actual value(s).
        headers = [(k, v) for k, v in scope['headers'] if k.lower() not in UPSTREAM_HEADERS]
        key = cookie(request, SESSION_COOKIE)
        session = self.live_session(key)
        if session:
            headers.extend(((b'x-chat-ai-proxy-secret', self.secret),
                            (b'x-chat-ai-oidc-subject', session.subject.encode('ascii'))))
        guest_cookie = []
        guest = None
        upload = request.method == 'POST' and SESSION_FILES.fullmatch(path)
        download = request.method == 'GET' and ARTIFACT.fullmatch(path)
        if not session and self.guests is not None and path.startswith('/api/') and self.local_navigation(request):
            now = monotonic()
            guest = self.guests.get(cookie(request, GUEST_COOKIE))
            if guest and not guest.active():
                guest = None
            if guest is None and path == '/api/account' and request.method == 'GET':
                if len(self.guests) >= GUEST_LIMIT:
                    response = PlainTextResponse('Guest capacity reached; try again later', 503, headers=CONTROL_HEADERS)
                    await response(scope, receive, send)
                    return
                guest_key = token_urlsafe(32)
                guest = self.guests[guest_key] = Guest('guest:' + token_urlsafe(18), now + GUEST_SECONDS)
                response = PlainTextResponse('')
                set_cookie(response, GUEST_COOKIE, guest_key, GUEST_SECONDS)
                guest_cookie = [pair for pair in response.raw_headers if pair[0] == b'set-cookie']
            if guest:
                if request.method in {'POST', 'PATCH'}:
                    size = request.headers.getlist('content-length')
                    if upload and self.file_uploads:
                        try:
                            upload_content_length(request.headers)
                        except ValueError as exc:
                            status = 413 if isinstance(exc, FileTooLarge) else 411
                            await PlainTextResponse(str(exc), status, headers=CONTROL_HEADERS)(scope, receive, send)
                            return
                    elif any(part in path.split('/') for part in ('files', 'images', 'workspace')):
                        await PlainTextResponse('Not available to guests', 403, headers=CONTROL_HEADERS)(scope, receive, send)
                        return
                    else:
                        if size and (len(size) != 1 or not size[0].isascii() or not size[0].isdecimal()
                                     or len(size[0]) > 5 or int(size[0]) > GUEST_MAX_BODY):
                            await PlainTextResponse('Guest request too large', 413, headers=CONTROL_HEADERS)(scope, receive, send)
                            return
                        if 'transfer-encoding' in request.headers or (not size and path != '/api/sessions'):
                            await PlainTextResponse('Content-Length required', 411, headers=CONTROL_HEADERS)(scope, receive, send)
                            return
                scope = {**scope, 'state': {**scope.get('state', {}), 'enterprise_guest': guest}}
        def file_session_active():
            # Called by the admission worker: avoid a lookup that mutates the gateway's dictionaries.
            if session:
                return self.sessions.get(key) is session and session.deadline > monotonic()
            return guest is not None and guest.active()

        if (upload or download) and (session or guest):
            scope = {**scope, 'state': {**scope.get('state', {}), 'enterprise_file_session_active': file_session_active}}
        if download and not self.local_navigation(request):
            await PlainTextResponse('Cross-origin artifact download denied', 403, headers=CONTROL_HEADERS)(scope, receive, send)
            return
        # Wrap send only; do not buffer SSE, uploads or downloads. Stop future SSE frames if this
        # exact browser session expires or is signed out; the backend independently checks allowlist status.
        stream = False
        with anyio.CancelScope() as stream_scope:
            async def forward(message):
                nonlocal stream
                if message['type'] == 'http.response.start':
                    if download and message['status'] == 200 and not file_session_active():
                        await PlainTextResponse('Sign-in required', 401, headers=CONTROL_HEADERS)(scope, receive, send)
                        stream_scope.cancel()
                        await anyio.lowlevel.checkpoint()
                    outgoing = message.get('headers', [])
                    stream = any(k.lower() == b'content-type' and v.startswith(b'text/event-stream') for k, v in outgoing)
                    if path == '/api' or path.startswith('/api/'):
                        message = {**message, 'headers': [
                            (k, v) for k, v in outgoing if k.lower() != b'cache-control'
                        ] + [(b'cache-control', b'no-store')] + guest_cookie}
                elif stream and session and self.live_session(key) is not session:
                    await send({'type': 'http.response.body', 'body': b'', 'more_body': False})
                    stream_scope.cancel()
                    await anyio.lowlevel.checkpoint()
                await send(message)

            await self.app({**scope, 'headers': headers}, receive, forward)


def create_app():
    """Uvicorn factory; backend is an in-process target, never an additional listener."""
    from agent.agentsessionstate.config import load

    enterprise = load().enterprise
    if enterprise is None:
        raise RuntimeError('OIDC ingress requires enterprise mode in CHAT_AI_CONFIG')
    provider = Provider(enterprise.issuer, enterprise.origin,
                        os.environ.get('CHAT_AI_OIDC_CLIENT_ID', ''), os.environ.get('CHAT_AI_OIDC_CLIENT_SECRET', ''),
                        os.environ.get('CHAT_AI_OIDC_TOKEN_AUTH_METHOD', 'client_secret_basic'),
                        os.environ.get('CHAT_AI_OIDC_PROMPT', 'select_account'))
    from agent.web.app import app

    accounts = app.state.accounts
    return OIDCIngress(app, accounts.settings if accounts is not None else None, provider)
