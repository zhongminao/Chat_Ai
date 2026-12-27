"""Offline OIDC smoke: browser redirects/cookies, local IdP, real account routes/SQLite."""

import asyncio
import importlib.util
import json
import warnings
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import monotonic, sleep, time
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode
from uuid import uuid4

import httpx
import jwt
from mcp import types
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.testclient import TestClient
from oauthlib.oauth2 import WebApplicationClient

from agent.agentsessionstate.config import load
from agent.core.session_registry import SessionRegistry
from agent.enterprise.settings import EnterpriseSettings, SandboxSettings
from agent.enterprise.sandbox import NAMESPACE, RUNTIME, Sandbox
from agent.model.protocol import ModelChunk, ToolCallDelta
from agent.tools.result import ToolResult
from deploy.enterprise.oidc.gateway import FLOW_COOKIE, GUEST_COOKIE, SESSION_COOKIE, OIDCIngress, create_app
from deploy.enterprise.oidc.provider import CALLBACK, Provider


ORIGIN = 'https://chat.example.test'
ISSUER = 'https://id.example.test/realm'
CLIENT = 'enterprise:client'
CLIENT_SECRET = '+ synthetic : secret /'
ADMIN = 'opaque.Admin~Subject'
MEMBER = 'case-sensitive.Member'
SETTINGS = EnterpriseSettings(ISSUER, ORIGIN, ADMIN, 'synthetic-secret-' * 3)


class FakeIdP:
    """An isolated ASGI test provider; only synthetic keypair and settings."""

    def __init__(self):
        self.app = FastAPI()
        self.signing_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.other_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.codes = {}
        self.claims = {}
        self.wrong_signature = False
        self.wrong_discovery_issuer = False
        self.insecure_metadata = False
        self.wrong_header = {}
        self.custom_jwks = None
        self.token_count = 0
        self.auth_method = 'client_secret_basic'
        self.token_redirect = None
        self.expected_redirect = ORIGIN + CALLBACK
        self.token_barrier = None
        for path, handler, method in (
            ('/.well-known/openid-configuration', self.discovery, 'GET'),
            ('/authorize', self.authorize, 'GET'),
            ('/token', self.token, 'POST'),
            ('/keys', self.keys, 'GET'),
        ):
            self.app.add_api_route('/realm' + path, handler, methods=[method])

    def discovery(self):
        return {'issuer': ISSUER if not self.wrong_discovery_issuer else ISSUER + '-wrong',
                'authorization_endpoint': ISSUER + '/authorize',
                'token_endpoint': (ISSUER.replace('https:', 'http:') if self.insecure_metadata else ISSUER) + '/token',
                'jwks_uri': ISSUER + '/keys', 'response_types_supported': ['code'],
                'id_token_signing_alg_values_supported': ['RS256'], 'code_challenge_methods_supported': ['S256'],
                'authorization_response_iss_parameter_supported': True,
                'token_endpoint_auth_methods_supported': [self.auth_method]}

    def authorize(self, req: Request):
        params = req.query_params
        assert params['client_id'] == CLIENT
        assert params['redirect_uri'] == self.expected_redirect
        assert params['response_type'] == 'code'
        assert params['scope'] == 'openid'
        assert params['code_challenge_method'] == 'S256'
        assert params['prompt'] == 'select_account'
        assert params['state'] and params['nonce'] and params['code_challenge']
        code = f'one-use-{len(self.codes)}'
        self.codes[code] = dict(params)
        return RedirectResponse(self.expected_redirect + '?' + urlencode(
            {'code': code, 'state': params['state'], 'iss': ISSUER}), status_code=303)

    async def token(self, req: Request):
        self.token_count += 1
        body = parse_qs((await req.body()).decode())
        if self.auth_method == 'client_secret_basic':
            assert req.headers['authorization'] == 'Basic ZW50ZXJwcmlzZSUzQWNsaWVudDolMkIrc3ludGhldGljKyUzQStzZWNyZXQrJTJG'
            assert 'client_id' not in body and 'client_secret' not in body
        else:
            assert 'authorization' not in req.headers
            assert body['client_id'] == [CLIENT] and body['client_secret'] == [CLIENT_SECRET]
        assert req.headers['content-type'] == 'application/x-www-form-urlencoded'
        assert body['grant_type'] == ['authorization_code']
        assert body['redirect_uri'] == [self.expected_redirect]
        params = self.codes[body['code'][0]]
        assert params is not None
        self.codes[body['code'][0]] = None
        assert WebApplicationClient(CLIENT).create_code_challenge(body['code_verifier'][0], 'S256') == params['code_challenge']
        if self.token_barrier:
            started, release = self.token_barrier
            started.set()
            await release.wait()
        if self.token_redirect:
            return RedirectResponse(self.token_redirect, 307)
        now = int(time())
        claims = {'iss': ISSUER, 'sub': ADMIN, 'aud': CLIENT, 'iat': now, 'exp': now + 600,
                  'nonce': params['nonce'], 'email': 'not-an-account@example.test', 'preferred_username': 'not-admin'}
        claims.update(self.claims)
        token = jwt.encode(claims, self.other_key if self.wrong_signature else self.signing_key,
                           algorithm='RS256', headers={'kid': 'fake-signing-key', **self.wrong_header})
        return JSONResponse({'id_token': token, 'token_type': 'Bearer', 'access_token': 'synthetic-access-token'})

    def keys(self):
        if self.custom_jwks is not None:
            return self.custom_jwks
        public = jwt.algorithms.RSAAlgorithm.to_jwk(self.signing_key.public_key(), as_dict=True)
        return {'keys': [{**public, 'kid': 'fake-signing-key', 'alg': 'RS256', 'use': 'sig'}]}

    def http_client(self):
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), trust_env=False, follow_redirects=False)


class OIDCFixture(TestCase):
    settings = SETTINGS

    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory(prefix='chat-ai-oidc-test-')))
        project = Path(__file__).resolve().parents[3]
        config_path = root / 'test.yml'
        config_path.write_text(json.dumps({
            'storage_dir': str(root / 'storage'),
            'providers_file': str(project / 'tests/fixtures/providers.yaml'),
            'system_prompt_file': str(project / 'prompts/main_agent.md'),
            'child_system_prompt_file': str(project / 'prompts/child_agent.md'),
            'skill_search': {'embed_url': '', 'rerank_url': ''},
            'enterprise': {'issuer': ISSUER, 'origin': ORIGIN, 'bootstrap_subject': ADMIN,
                           'guests': self.settings.guests, 'file_uploads': self.settings.file_uploads,
                           'mcp': self.settings.mcp, 'web_rerank_url': self.settings.web_rerank_url,
                           **({'sandbox': vars(self.settings.sandbox)} if self.settings.sandbox else {})},
        }))
        self.env = self.enterContext(patch.dict('os.environ', {
            'CHAT_AI_CONFIG': str(config_path), 'CHAT_AI_ENTERPRISE_PROXY_SECRET': SETTINGS.proxy_secret,
            'CHAT_AI_OIDC_CLIENT_ID': CLIENT, 'CHAT_AI_OIDC_CLIENT_SECRET': CLIENT_SECRET,
            'CHAT_AI_OIDC_TOKEN_AUTH_METHOD': 'client_secret_basic', 'CHAT_AI_OIDC_PROMPT': 'select_account',
        }))
        self.idp = FakeIdP()
        self.browser_idp = TestClient(self.idp.app, base_url=ISSUER, follow_redirects=False)
        self.enterContext(self.browser_idp)
        self.registry = SessionRegistry(load())
        self.addCleanup(self.registry.store.database.close)
        spec = importlib.util.spec_from_file_location('agent.web._oidc_test_app', project / 'agent/web/app.py')
        backend = importlib.util.module_from_spec(spec)
        with patch('agent.core.session_registry.SessionRegistry', return_value=self.registry):
            spec.loader.exec_module(backend)
        self.backend = backend
        self.trace = []

        async def target(scope, receive, send):
            if scope['type'] == 'http':
                self.trace.append(scope['headers'])
            await backend.app(scope, receive, send)

        self.provider = Provider(ISSUER, ORIGIN, CLIENT, CLIENT_SECRET)
        # Mirror public_app:create_app on the VM: pass the backend without callback keywords.
        self.gateway = OIDCIngress(backend.app if self.settings.guests else target, self.settings,
                                   self.provider, client_factory=self.idp.http_client)
        self.browser = self.enterContext(TestClient(self.gateway, base_url=ORIGIN, follow_redirects=False))

    def start(self, browser=None):
        browser = self.browser if browser is None else browser
        start = browser.get('/oauth2/start?rd=%2F', headers={'sec-fetch-site': 'same-origin'})
        self.assertEqual(start.status_code, 303, start.text)
        self.assertTrue(start.headers['location'].startswith(ISSUER + '/authorize?'))
        cookie = start.headers['set-cookie']
        for flag in ('HttpOnly', 'SameSite=lax', 'Secure', 'Path=/'):
            self.assertIn(flag, cookie)
        self.assertIn(FLOW_COOKIE, cookie)
        self.assertNotIn('Domain=', cookie)
        auth = self.browser_idp.get(start.headers['location'])
        self.assertEqual(auth.status_code, 303)
        self.assertTrue(auth.headers['location'].startswith(ORIGIN + CALLBACK + '?'))
        return auth.headers['location']

    def login(self, browser=None):
        browser = self.browser if browser is None else browser
        destination = self.start(browser)
        completed_flow = browser.cookies[FLOW_COOKIE]
        callback = browser.get(destination, headers={'sec-fetch-site': 'cross-site'})
        self.assertNotIn(completed_flow, self.gateway.flows)
        self.assertEqual(callback.status_code, 303, callback.text)
        self.assertEqual(callback.headers['location'], '/')
        cookies = callback.headers.get_list('set-cookie')
        self.assertTrue(any(SESSION_COOKIE in line and 'HttpOnly' in line and 'Secure' in line for line in cookies))
        self.assertTrue(any(FLOW_COOKIE in line and 'Max-Age=0' in line for line in cookies))
        return browser.get('/api/account')

class OIDCIntegrationTests(OIDCFixture):
    def test_real_redirect_cookies_headers_origin_and_logout(self):
        raw = [(b'x-chat-ai-proxy-secret', SETTINGS.proxy_secret.encode()), (b'X-Chat-Ai-Proxy-Secret', b'spoofed'),
               (b'x-chat-ai-oidc-subject', ADMIN.encode()), (b'X-Chat-Ai-Oidc-Subject', b'counterfeit'),
               (b'authorization', b'Bearer synthetic-forged'), (b'origin', ORIGIN.encode())]
        status = self.browser.get('/api/account', headers=raw)
        self.assertEqual(status.status_code, 401)
        self.assertEqual(status.headers['cache-control'], 'no-store')
        self.assertTrue({k.lower() for k, _ in self.trace[-1]}.isdisjoint(
            {b'x-chat-ai-proxy-secret', b'x-chat-ai-oidc-subject', b'authorization'}))
        self.assertEqual(self.login().json()['role'], 'admin')
        signed_in = self.browser.get('/api/account', headers=raw)
        self.assertEqual(signed_in.status_code, 200)
        self.assertEqual([v for k, v in self.trace[-1] if k.lower() == b'x-chat-ai-oidc-subject'], [ADMIN.encode()])
        self.assertEqual([v for k, v in self.trace[-1] if k.lower() == b'x-chat-ai-proxy-secret'], [SETTINGS.proxy_secret.encode()])
        self.assertNotIn(b'cookie', [k for k, _ in self.trace[-1]])
        invalid_origin = self.browser.post('/api/accounts', headers={'origin': 'https://bad.example'},
                                           json={'subject': MEMBER, 'name': 'New Member', 'role': 'member'})
        self.assertEqual(invalid_origin.status_code, 403)
        valid_origin = self.browser.post('/api/accounts', headers={'origin': ORIGIN},
                                         json={'subject': MEMBER, 'name': 'New Member', 'role': 'member'})
        self.assertEqual(valid_origin.status_code, 200, valid_origin.text)
        prior = self.browser.cookies[SESSION_COOKIE]
        self.assertEqual(self.browser.get('/oauth2/sign_out', headers={'sec-fetch-site': 'cross-site'}).status_code, 403)
        self.assertEqual(self.browser.get('/api/account').status_code, 200)
        logout = self.browser.get('/oauth2/sign_out?rd=https://bad.example')
        self.assertEqual(logout.headers['location'], '/')
        self.assertEqual(logout.headers['clear-site-data'], '"storage"')
        self.assertEqual(self.browser.get('/api/account').status_code, 401)
        self.assertEqual(self.browser.get('/api/account', headers={'Cookie': f'{SESSION_COOKIE}={prior}'}).status_code, 401)

    def test_exact_sub_allowlist_not_email_case_or_username(self):
        for subject in ('not-allowlisted', ADMIN.lower()):
            with self.subTest(subject=subject):
                self.idp.claims = {'sub': subject, 'email': ADMIN, 'preferred_username': ADMIN}
                self.assertEqual(self.login().status_code, 403)
        self.idp.claims = {}
        self.assertEqual(self.login().status_code, 200)

    def test_one_time_state_nonce_and_signature_issuer_audience_expiration_checks(self):
        callback = self.start()
        flow_cookie = self.browser.cookies[FLOW_COOKIE]
        tampered = callback.replace('state=', 'state=bogus&unused=')
        self.assertEqual(self.browser.get(tampered).status_code, 401)
        self.assertEqual(self.idp.token_count, 0)
        self.assertEqual(self.browser.get(callback, headers={'cookie': f'{FLOW_COOKIE}={flow_cookie}'}).status_code, 401)
        for claims in ({'iss': ISSUER + '/another'}, {'aud': 'other-client'}, {'aud': [CLIENT, 'untrusted-audience']},
                       {'azp': 'other-client'}, {'nonce': 'incorrect'}, {'exp': int(time()) - 60},
                       {'iat': int(time()) + 60}, {'sub': None}, {'sub': 'subject with spaces'}, {'sub': 'é'}):
            with self.subTest(claims=claims):
                self.idp.claims = claims
                self.assertEqual(self.browser.get(self.start()).status_code, 401)
                self.assertEqual(self.browser.get('/api/account').status_code, 401)
        self.idp.claims = {}
        self.idp.wrong_signature = True
        self.assertEqual(self.browser.get(self.start()).status_code, 401)
        self.assertEqual(self.browser.get('/api/account').status_code, 401)
        self.idp.wrong_signature = False
        self.idp.wrong_header = {'kid': 'unrecognized-key'}
        self.assertEqual(self.browser.get(self.start()).status_code, 401)
        self.idp.wrong_header = {}
        self.idp.custom_jwks = self.idp.keys()
        self.idp.custom_jwks['keys'] *= 2
        self.assertEqual(self.browser.get(self.start()).status_code, 401)

    def test_duplicate_cookie_host_and_callback_issuer(self):
        self.assertEqual(self.browser.get('/api/account', headers={'Host': 'wrong.example'}).status_code, 400)
        self.assertEqual(self.browser.get('http://chat.example.test/api/account').status_code, 400)
        callback = self.start()
        no_issuer = callback.split('&iss=')[0]
        self.assertEqual(self.browser.get(no_issuer).status_code, 401)
        callback = self.start()
        self.assertEqual(self.browser.get(callback + '&state=duplicate').status_code, 401)
        self.assertEqual(self.idp.token_count, 0)
        self.assertEqual(self.login().status_code, 200)
        session = self.browser.cookies[SESSION_COOKIE]
        self.assertEqual(self.browser.get('/api/account', headers=[('cookie', f'{SESSION_COOKIE}={session}'),
                                                                  ('cookie', f'{SESSION_COOKIE}={session}')]).status_code, 401)
        self.gateway.sessions[session] = replace(self.gateway.sessions[session], deadline=monotonic() - 1)
        self.assertEqual(self.browser.get('/api/account').status_code, 401)

    def test_bad_discovery_and_provider_redirect_fail_closed(self):
        self.idp.wrong_discovery_issuer = True
        self.assertEqual(self.browser.get('/oauth2/start').status_code, 503)
        self.idp.wrong_discovery_issuer = False
        self.idp.insecure_metadata = True
        self.assertEqual(self.browser.get('/oauth2/start').status_code, 503)
        self.idp.insecure_metadata = False
        self.idp.token_redirect = 'https://no-redirect-test.example/token'
        self.assertEqual(self.browser.get(self.start()).status_code, 401)
        self.assertEqual(self.browser.get('/api/account').status_code, 401)

    def test_factory_and_post_client_auth(self):
        with patch.dict('sys.modules', {'agent.web.app': SimpleNamespace(app=self.backend.app)}):
            entrypoint = create_app()
            self.assertIs(entrypoint.app, self.backend.app)
            self.assertEqual(entrypoint.provider.issuer, ISSUER)
            with patch.dict('os.environ', {'CHAT_AI_OIDC_CLIENT_SECRET': ''}):
                with self.assertRaisesRegex(ValueError, 'client secret'):
                    create_app()
        self.idp.auth_method = 'client_secret_post'
        self.gateway.provider = replace(self.provider, auth_method='client_secret_post')
        self.assertEqual(self.login().status_code, 200)

    def test_logout_revokes_existing_sse_before_the_next_frame(self):
        self.assertEqual(self.login().status_code, 200)
        session = self.registry.store.create(owner_id=self.browser.get('/api/account').json()['id'])
        cookie_value = self.browser.cookies[SESSION_COOKIE]

        async def verify():
            sent, incoming = asyncio.Queue(), asyncio.Queue()
            await incoming.put({'type': 'http.request', 'body': b''})
            scope = {'type': 'http', 'http_version': '1.1', 'method': 'GET', 'path': '/api/session-stream',
                     'scheme': 'https', 'query_string': f'cursor={session.id}:0'.encode(), 'asgi': {'spec_version': '2.3'},
                     'headers': [(b'host', b'chat.example.test'), (b'cookie', f'{SESSION_COOKIE}={cookie_value}'.encode())]}
            stream = asyncio.create_task(self.gateway(scope, incoming.get, sent.put))
            try:
                self.assertEqual((await asyncio.wait_for(sent.get(), 3))['status'], 200)
                self.assertIn(b'session.init', (await asyncio.wait_for(sent.get(), 3))['body'])
                self.assertIn(b'session.ready', (await asyncio.wait_for(sent.get(), 3))['body'])
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.gateway), base_url=ORIGIN) as client:
                    response = await client.get('/oauth2/sign_out', headers={'cookie': f'{SESSION_COOKIE}={cookie_value}'})
                    self.assertEqual(response.status_code, 303)
                self.registry.get(session.id).session.events.append('session.test', content='must not leak')
                last = await asyncio.wait_for(sent.get(), 3)
                self.assertEqual(last, {'type': 'http.response.body', 'body': b'', 'more_body': False})
            finally:
                await incoming.put({'type': 'http.disconnect'})
                await asyncio.wait_for(stream, 3)

        asyncio.run(verify())

    def test_logout_cancels_inflight_callback_and_parallel_replays(self):
        callback = self.start()
        value = self.browser.cookies[FLOW_COOKIE]

        async def verify():
            started, release = asyncio.Event(), asyncio.Event()
            self.idp.token_barrier = (started, release)
            headers = {'cookie': f'{FLOW_COOKIE}={value}'}
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.gateway), base_url=ORIGIN) as client:
                in_flight = asyncio.create_task(client.get(callback, headers=headers))
                try:
                    await asyncio.wait_for(started.wait(), 3)
                    self.assertEqual((await client.get(callback, headers=headers)).status_code, 401)
                    self.assertEqual((await client.get('/oauth2/sign_out', headers=headers)).status_code, 303)
                finally:
                    release.set()
                    result = await asyncio.wait_for(in_flight, 3)
                self.assertEqual(result.status_code, 401)
                self.assertNotIn(SESSION_COOKIE, result.headers.get('set-cookie', ''))
                self.assertEqual(self.idp.token_count, 1)

        asyncio.run(verify())

    def test_minimum_signing_key_length(self):
        self.idp.signing_key = rsa.generate_private_key(public_exponent=65537, key_size=1024)
        # The fake provider deliberately issues a token from a below-policy RSA key.
        with warnings.catch_warnings():
            warnings.filterwarnings('ignore', category=jwt.InsecureKeyLengthWarning)
            response = self.browser.get(self.start())
        self.assertEqual(response.status_code, 401)
        self.assertEqual(self.browser.get('/api/account').status_code, 401)


class OIDCGuestSandboxTests(OIDCFixture):
    settings = replace(SETTINGS, guests=True, file_uploads=True, mcp={
        'web': {'url': 'https://mcp.example.invalid/web', 'tools': ['search', 'fetch_search_pages']},
    }, web_rerank_url='http://127.0.0.1:8779/rerank', sandbox=SandboxSettings(
        'local.example/sandbox@sha256:' + 'a' * 64, '/test/broker'))

    def setUp(self):
        self.enterContext(patch('deploy.enterprise.oidc.gateway.GUEST_SWEEP_SECONDS', .02))
        self.discovery = self.enterContext(patch('agent.tools.mcp.client.McpClient._list', return_value=[]))
        super().setUp()

    def test_guest_gateway_fails_closed_without_cleanup_binding(self):
        with self.assertRaisesRegex(ValueError, 'sandbox cleanup callback'):
            OIDCIngress(FastAPI(), self.settings, self.provider, client_factory=self.idp.http_client)

    def wait_retired(self, session):
        until = monotonic() + 2
        while session in self.registry.items and monotonic() < until:
            sleep(.01)
        self.assertNotIn(session, self.registry.items)
        self.assertFalse((self.registry.store.root / session).exists(), 'Guest files and journal must be erased')
        with self.assertRaises(FileNotFoundError):
            self.registry.store.metadata(session)

    def test_guest_isolation_admin_login_and_fresh_guest_after_logout(self):
        c = self.browser
        origin = {'origin': ORIGIN}
        forged = {'x-chat-ai-oidc-subject': ADMIN, 'x-chat-ai-proxy-secret': SETTINGS.proxy_secret}
        self.assertEqual(c.get('/api/sessions', headers=forged).status_code, 401)
        response = c.get('/api/account', headers=forged)
        guest = response.json()
        self.assertEqual(guest['role'], 'guest')
        self.assertIs(guest['tools_enabled'], True)
        self.assertIs(guest['files_enabled'], True)
        self.assertIn('HttpOnly', response.headers['set-cookie'])
        token = c.cookies[GUEST_COOKIE]
        self.assertEqual(c.get('/api/accounts').status_code, 403)
        self.assertEqual(c.post('/api/sessions', headers={'origin': 'https://other.test'}).status_code, 401)
        response = c.post('/api/sessions', headers=origin)
        self.assertEqual(response.status_code, 200, response.text)
        session = response.json()['id']
        self.assertEqual(c.post(f'/api/sessions/{session}/access', headers=origin, json={'mode': 'full_access'}).status_code, 200)
        self.assertEqual(c.post(f'/api/sessions/{session}/images', headers=origin, content=b'fake').status_code, 403)
        self.assertEqual(c.post(f'/api/sessions/{session}/messages', headers=origin, content=b'x'*17000).status_code, 413)
        self.assertEqual(c.get('/api/models').status_code, 200)
        with TestClient(self.gateway, base_url=ORIGIN, follow_redirects=False) as other:
            self.assertNotEqual(other.get('/api/account').json()['id'], guest['id'])
            self.assertEqual(other.get(f'/api/sessions/{session}/history').status_code, 404)
        (self.registry.store.path(session) / 'guest-artifact.txt').write_text('ephemeral')
        self.assertEqual(self.login().json()['role'], 'admin')
        self.wait_retired(session)
        self.assertEqual(c.get(f'/api/sessions/{session}/history').status_code, 404)
        self.assertEqual(c.get('/oauth2/sign_out').status_code, 303)
        self.assertEqual(c.get('/api/sessions', headers={'cookie': f'{GUEST_COOKIE}={token}'}).status_code, 401)
        self.assertNotEqual(c.get('/api/account').json()['id'], guest['id'])

    def test_guest_ordinary_upload_and_artifact_are_owned_and_narrowly_enabled(self):
        c = self.browser
        origin = {'origin': ORIGIN}
        c.get('/api/account')
        session = c.post('/api/sessions', headers=origin).json()['id']
        base = f'/api/sessions/{session}'
        files = {'file': ('blob.bin', b'\xff' * 20_000)}
        reply = c.post(base + '/files', files=files, headers=origin)
        self.assertEqual(reply.status_code, 200, reply.text)
        self.assertEqual(reply.json()['file']['size'], 20_000)
        identifier = reply.json()['file']['id']
        for path in ('/files/', '/files/folder', '/files/artifact', '/images', '/workspace/x'):
            with self.subTest(path=path):
                self.assertEqual(c.post(base + path, files=files, headers=origin).status_code, 403)
        self.assertEqual(c.patch(base + '/files', files=files, headers=origin).status_code, 403)
        self.assertEqual(c.post('/api/sessions/bad-id/files', files=files, headers=origin).status_code, 403)
        self.assertEqual(c.post(base + '/messages', headers=origin, content=b'x'*20_000).status_code, 413)
        self.assertEqual(c.post(base + '/files', headers={**origin, 'transfer-encoding': 'chunked'},
                                files=files).status_code, 411)
        self.assertEqual(c.post(base + '/files', headers={**origin, 'content-length': '3'}, files=files).status_code, 413)
        self.assertEqual(c.post(base + '/files', headers={**origin, 'content-length': '4300000'}, files=files).status_code, 413)
        with patch.object(self.gateway, 'file_uploads', False):
            self.assertEqual(c.post(base + '/files', files=files, headers=origin).status_code, 403)

        with (patch.object(Sandbox, 'import_attachment', autospec=True, return_value='/workspace/.uploads/file') as relay,
              patch('agent.model.catalog.ModelCatalog.get_binding', return_value=(object(), object())),
              patch('agent.workflows.turn.nodes.stream', return_value=iter([ModelChunk(content='ok', finish_reason='stop')]))):
            reply = c.post(base + '/messages', headers=origin, json={'client_message_id': str(uuid4()),
                           'files': [identifier], 'content': 'read file'})
            self.assertEqual(reply.status_code, 200, reply.text)
            self.registry.wait()
            relay.assert_called_once_with(self.registry.items[session].sandbox, identifier + '.bin', b'\xff' * 20_000)

        artifact = base + '/files/artifact'
        with (patch.object(Sandbox, 'export_artifact', autospec=True, return_value=b'<svg onload="doNotRun()">') as export,
              TestClient(self.gateway, base_url=ORIGIN, follow_redirects=False) as other):
            other.get('/api/account')
            self.assertEqual(other.post(base + '/files', files=files, headers=origin).status_code, 404)
            self.assertEqual(other.get(artifact, params={'path': 'render.svg'}).status_code, 404)
            self.assertEqual(c.get(artifact, params={'path': 'render.svg'},
                                   headers={'sec-fetch-site': 'cross-site'}).status_code, 403)
            export.assert_not_called()
            reply = c.get(artifact, params={'path': 'render.svg'}, headers={'sec-fetch-site': 'same-origin'})
            self.assertEqual(reply.status_code, 200, reply.text)
            self.assertEqual(reply.headers['content-type'], 'application/octet-stream')
            self.assertEqual(reply.headers['cache-control'], 'no-store')
            self.assertIn('attachment;', reply.headers['content-disposition'])

    def test_guest_expiry_during_multipart_cannot_recreate_storage(self):
        c = self.browser
        c.get('/api/account')
        guest = self.gateway.guests[c.cookies[GUEST_COOKIE]]
        session = c.post('/api/sessions', headers={'origin': ORIGIN}).json()['id']
        started, release = Event(), Event()
        body = b'--abc\r\nContent-Disposition: form-data; name="file"; filename="a.txt"\r\n\r\nhello\r\n--abc--\r\n'
        responses = []

        def partial_body():
            started.set()
            if release.wait(3):
                yield body

        def upload():
            # Async HTTPX ASGI transport preserves chunked request delivery; TestClient buffers generators.
            async def request():
                async def chunks():
                    for chunk in await asyncio.to_thread(list, partial_body()):
                        yield chunk

                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.gateway), base_url=ORIGIN) as client:
                    responses.append(await client.post(f'/api/sessions/{session}/files', content=chunks(), headers={
                        'cookie': f'{GUEST_COOKIE}={c.cookies[GUEST_COOKIE]}', 'origin': ORIGIN,
                        'content-type': 'multipart/form-data; boundary=abc', 'content-length': str(len(body)),
                    }))

            asyncio.run(request())

        thread = Thread(target=upload)
        thread.start()
        try:
            self.assertTrue(started.wait(2), responses)
            guest.deadline = 0
            self.wait_retired(session)
        finally:
            release.set()
            thread.join(3)
        self.assertFalse(thread.is_alive())
        self.assertEqual([reply.status_code for reply in responses], [403])
        self.assertFalse((self.registry.store.root / session).exists())

    def test_public_web_results_rerank_for_guest_member_and_admin(self):
        browser = self.browser
        origin = {'origin': ORIGIN}
        pages = [f'https://public.example/{i}' for i in range(3)]
        body = dict(zip(pages, ('First public document.', 'More relevant public document.', 'Other evidence.')))
        self.discovery.return_value = [types.Tool(name=name, inputSchema={'type': 'object'})
                                       for name in ('search', 'fetch_search_pages', 'not_allowed')]

        def call(name, params, context):
            if name == 'mcp_web_search':
                self.assertEqual(params, {'query': 'public evidence', 'limit': 50})
                data = {'backend': 'searxng', 'results': [{'url': link} for link in pages]}
            else:
                self.assertEqual((name, params), ('mcp_web_fetch_search_pages', {'urls': pages}))
                data = {'contents': body}
            return types.CallToolResult(content=[], structuredContent=data)

        for role in ('guest', 'admin', 'member'):
            with self.subTest(role=role):
                if role == 'admin':
                    self.assertEqual(self.login().json()['role'], role)
                    add = browser.post('/api/accounts', headers=origin,
                                       json={'subject': MEMBER, 'name': 'Member', 'role': 'member'})
                    self.assertEqual(add.status_code, 200, add.text)
                elif role == 'member':
                    browser.get('/oauth2/sign_out')
                    self.idp.claims = {'sub': MEMBER}
                    self.assertEqual(self.login().json()['role'], role)
                else:
                    self.assertEqual(browser.get('/api/account').json()['role'], role)
                created = browser.post('/api/sessions', headers=origin)
                self.assertEqual(created.status_code, 200, created.text)
                tools = self.registry.get(created.json()['id']).agent.tools
                names = {entry['function']['name'] for entry in tools.schemas}
                self.assertTrue({'mcp_web_search', 'mcp_web_fetch_search_pages'} <= names)
                self.assertFalse({'search_skills', 'enable_mcp', 'mcp_web_not_allowed'} & names)
                with (patch.object(tools, 'approval', None), patch.object(tools.mcp, 'call', side_effect=call) as mcp,
                      patch('agent.workflows.web_search.nodes.httpx.post') as post):
                    post.return_value.json.return_value = {'results': [
                        {'index': i, 'score': score, 'start': 0, 'end': len(body[pages[i]])}
                        for i, score in enumerate((0, 2, 1))
                    ]}
                    output = tools.call('mcp_web_search', {'query': 'public evidence', 'limit': 1})
                    data = json.loads(output.text)
                    self.assertEqual(data['reranker'], 'bge-reranker-v2-m3')
                    self.assertEqual(data['results'][0]['url'], pages[1])
                    self.assertEqual(data['results'][0]['bge_score'], 2)
                    post.assert_called_once()
                    self.assertEqual(post.call_args.args, (self.settings.web_rerank_url,))
                    self.assertIs(post.call_args.kwargs['trust_env'], False)
                    self.assertEqual(post.call_args.kwargs['json'], {'query': 'public evidence', 'documents': [
                        {'title': '', 'text': body[link]} for link in pages
                    ]})
                    self.assertEqual(mcp.call_count, 2)
        self.assertEqual(self.discovery.call_count, 3)

    def test_restart_retries_orphan_erasure_without_touching_member_data(self):
        cfg = self.registry.config
        guest = 'guest:simulated-crash'
        orphan = self.registry.store.create(owner_id=guest)
        already_removed = self.registry.store.create(owner_id=guest)
        member = self.registry.store.create(owner_id='retained-member')
        already_removed.events.path.unlink()  # crash partway through erasure
        (orphan.directory / '.enterprise-sandbox').touch()
        (orphan.directory / 'file.txt').write_text('temporary data')
        restarted = SessionRegistry(cfg)
        self.addCleanup(restarted.store.database.close)
        self.assertEqual(restarted.orphaned_guest_owners(), {guest})
        pod = {'metadata': {'uid': 'orphan-id', 'name': f'agent-{orphan.id}', 'namespace': NAMESPACE,
                            'labels': {'app': 'chat-ai-runner'}}, 'spec': {'runtimeClassName': RUNTIME}}
        with (patch.object(Sandbox, '_get', side_effect=[RuntimeError('offline'), pod, None]),
              patch.object(Sandbox, '_delete') as delete):
            with self.assertLogs('agent.core.session_registry', 'WARNING'):
                self.assertFalse(restarted.erase_guest_sessions(guest))
            self.assertTrue(orphan.directory.is_dir())
            self.assertTrue(restarted.erase_guest_sessions(guest))
            delete.assert_called_once_with('orphan-id')
        self.assertEqual(restarted.orphaned_guest_owners(), set())
        self.assertFalse(orphan.directory.exists())
        self.assertFalse(already_removed.directory.exists())
        self.assertTrue(restarted.store.owns(member.id, 'retained-member'))
        self.assertTrue(member.events.path.exists())

    def test_guest_expiry_cancels_an_active_turn(self):
        c = self.browser
        c.get('/api/account')
        token = c.cookies[GUEST_COOKIE]
        origin = {'origin': ORIGIN}
        session = c.post('/api/sessions', headers=origin).json()['id']
        rt = self.registry.get(session)

        def model(*args, **kwargs):
            yield ModelChunk(tool_deltas=(ToolCallDelta(id='bash', name='bash',
                                                       arguments='{"command":"sleep 10"}'),))

        with (patch('agent.model.catalog.ModelCatalog.get_binding', return_value=(object(), object())),
              patch('agent.workflows.turn.nodes.stream', side_effect=model)):
            base = f'/api/sessions/{session}'
            self.assertEqual(c.post(base + '/access', headers=origin, json={'mode': 'audit'}).status_code, 200)
            sent = c.post(base + '/messages', headers=origin,
                          json={'content': 'wait for approval', 'client_message_id': str(uuid4())})
            self.assertEqual(sent.status_code, 200, sent.text)
            until = monotonic() + 2
            while not rt.approvals.snapshot()['pending'] and monotonic() < until:
                sleep(.01)
            self.assertEqual(rt.approvals.snapshot()['pending'][0]['workspace'], '/workspace')
            self.gateway.guests[token].deadline = 0
            self.wait_retired(session)
            rt.worker.join(2)
        self.assertFalse(rt.worker.is_alive())
        self.assertFalse(rt.approvals.snapshot()['pending'])
        with self.assertRaises(FileNotFoundError):
            rt.session.events.read()

    def test_guest_tools_stay_in_own_sandbox_and_logout_or_expiry_retires_it(self):
        c = self.browser
        base = '/api/sessions'
        origin = {'origin': ORIGIN}
        commands = [
            ('write_file', {'path': 'note.txt', 'content': 'old'}),
            ('edit_file', {'path': 'note.txt', 'old': 'old', 'new': 'new'}),
            ('read_file', {'path': 'note.txt'}),
            ('bash', {'command': 'cat note.txt'}),
            ('write_stdin', {'session_id': '0' * 32, 'chars': ''}),
        ]
        c.get('/api/account')
        token = c.cookies[GUEST_COOKIE]
        session = c.post(base, headers=origin).json()['id']
        rt = self.registry.get(session)
        self.assertEqual(rt.tool_workspace, '/workspace')
        self.assertEqual({item['function']['name'] for item in rt.agent.tools.schemas}, {name for name, _ in commands})
        self.assertIn('不可用', rt.agent.tools.call('search_skills', {'query': 'test'}))
        self.discovery.assert_called_once_with(self.settings.mcp['web']['url'])
        self.assertIsNone(rt.sandbox.uid, 'guest sandbox is allocated only when first used')
        self.assertEqual(c.post(f'{base}/{session}/access', headers=origin, json={'mode': 'full_access'}).status_code, 200)
        rounds = iter(commands)

        def model(*args, **kwargs):
            for name, arguments in rounds:
                yield ModelChunk(tool_deltas=(ToolCallDelta(id=name, name=name, arguments=json.dumps(arguments)),))
                return
            yield ModelChunk(content='done', finish_reason='stop')

        with (patch.object(Sandbox, 'call', autospec=True, return_value=ToolResult('inside sandbox')) as sandbox_call,
              patch('agent.tools.router.execute', side_effect=AssertionError('No host tool access')),
              patch('agent.model.catalog.ModelCatalog.get_binding', return_value=(object(), object())),
              patch('agent.workflows.turn.nodes.stream', side_effect=model)):
            response = c.post(f'{base}/{session}/messages', headers=origin,
                              json={'content': 'guest workspace test', 'client_message_id': str(uuid4())})
            self.assertEqual(response.status_code, 200, response.text)
            self.registry.wait()
            self.assertEqual([call.args[:3] for call in sandbox_call.call_args_list],
                             [(rt.sandbox, name, args) for name, args in commands])
        self.assertFalse((rt.session.workspace / 'note.txt').exists())
        admin = self.registry.create(owner_id=self.registry.accounts.find(ADMIN)['id'])
        rt.sandbox.uid = 'guest-pod'
        with patch.object(rt.sandbox, '_delete') as remove, patch.object(admin.sandbox, 'close') as admin_close:
            self.assertEqual(c.get('/oauth2/sign_out').status_code, 303)
            self.assertEqual(c.get(base, headers={'cookie': f'{GUEST_COOKIE}={token}'}).status_code, 401)
            self.wait_retired(session)
            remove.assert_called_once_with('guest-pod')
            admin_close.assert_not_called()
        self.assertTrue(rt.closed)
        rt.worker.join(1)
        self.assertFalse(rt.worker.is_alive())

        c.get('/api/account')
        token = c.cookies[GUEST_COOKIE]
        session = c.post(base, headers=origin).json()['id']
        rt = self.registry.get(session)
        rt.sandbox.uid = 'expired-pod'
        with patch.object(rt.sandbox, '_delete', side_effect=[RuntimeError('broker unavailable'), None]) as remove:
            self.gateway.guests[token].deadline = monotonic() - 1
            self.wait_retired(session)  # No API traffic is needed for expiry or the retry.
            self.assertEqual(remove.call_count, 2)
            self.assertIsNone(rt.sandbox.uid)
