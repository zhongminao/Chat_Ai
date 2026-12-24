"""The fixed-issuer OIDC relying party. OAuthlib handles OAuth/PKCE; PyJWT handles JOSE."""

import math
from dataclasses import dataclass, field
from urllib.parse import quote_plus, urlsplit

import httpx
import jwt
from oauthlib.oauth2 import WebApplicationClient

from agent.enterprise.settings import valid_subject


CALLBACK = '/oauth2/callback'
ID_TOKEN_ALGORITHM = 'RS256'


class InvalidOIDC(ValueError):
    """An invalid provider response or authentication attempt."""


def https_endpoint(url):
    if not isinstance(url, str) or not url.isascii() or any(not 33 <= ord(c) <= 126 for c in url):
        raise InvalidOIDC('Expected an HTTPS endpoint')
    parts = urlsplit(url)
    _ = parts.port  # Reject malformed/out-of-range ports.
    if (parts.scheme != 'https' or not parts.hostname or parts.username is not None
            or '#' in url or '\\' in url):
        raise InvalidOIDC('Expected an HTTPS endpoint')
    return url


@dataclass(frozen=True)
class Metadata:
    authorization: str
    token: str
    jwks: str
    require_callback_issuer: bool


@dataclass(frozen=True)
class Provider:
    issuer: str
    origin: str
    client_id: str
    client_secret: str = field(repr=False)
    auth_method: str = 'client_secret_basic'
    prompt: str = 'select_account'

    def __post_init__(self):
        for url in (self.issuer, self.origin):
            https_endpoint(url)
            if '?' in url:
                raise ValueError('Issuer and origin cannot contain a query')
        origin = urlsplit(self.origin)
        if origin.path or origin.netloc != origin.netloc.lower() or origin.port == 443:
            raise ValueError('Origin must be canonical (lowercase host, no explicit :443 or path)')
        if not self.client_id or not self.client_secret:
            raise ValueError('Both OIDC client ID and client secret are required')
        if self.auth_method not in {'client_secret_basic', 'client_secret_post'}:
            raise ValueError('OIDC client auth must be client_secret_basic or client_secret_post')
        if self.prompt not in {'', 'select_account', 'login'}:
            raise ValueError('OIDC prompt must be empty, select_account, or login')

    @property
    def callback(self):
        return self.origin + CALLBACK

    async def discover(self, client):
        response = await client.get(self.issuer.rstrip('/') + '/.well-known/openid-configuration')
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict) or data.get('issuer') != self.issuer:
            raise InvalidOIDC('Discovery issuer mismatch')
        for field_name, supported, default in (
            ('response_types_supported', 'code', ()),
            ('id_token_signing_alg_values_supported', ID_TOKEN_ALGORITHM, ()),
            ('token_endpoint_auth_methods_supported', self.auth_method, ('client_secret_basic',)),
            ('code_challenge_methods_supported', 'S256', ('S256',)),
        ):
            values = data.get(field_name, default)
            if not isinstance(values, (list, tuple)) or supported not in values:
                raise InvalidOIDC(f'Provider does not support {supported}')
        return Metadata(authorization=https_endpoint(data.get('authorization_endpoint')),
                        token=https_endpoint(data.get('token_endpoint')),
                        jwks=https_endpoint(data.get('jwks_uri')),
                        require_callback_issuer=data.get('authorization_response_iss_parameter_supported') is True)

    def authorize_url(self, metadata, state, nonce, verifier):
        client = WebApplicationClient(self.client_id)
        challenge = client.create_code_challenge(verifier, 'S256')
        return client.prepare_request_uri(metadata.authorization, redirect_uri=self.callback, scope=['openid'],
                                          state=state, nonce=nonce, code_challenge=challenge,
                                          code_challenge_method='S256', **({'prompt': self.prompt} if self.prompt else {}))

    async def exchange(self, client, metadata, code, verifier, nonce):
        oauth = WebApplicationClient(self.client_id)
        basic = self.auth_method == 'client_secret_basic'
        body = oauth.prepare_request_body(code=code, redirect_uri=self.callback, code_verifier=verifier,
                                         include_client_id=not basic,
                                         **({} if basic else {'client_secret': self.client_secret}))
        # RFC 6749 §2.3.1 applies form encoding to each credential before Basic auth.
        auth = httpx.BasicAuth(quote_plus(self.client_id), quote_plus(self.client_secret)) if basic else None
        response = await client.post(metadata.token, content=body, auth=auth,
                                     headers={'Content-Type': 'application/x-www-form-urlencoded'})
        response.raise_for_status()
        tokens = response.json()
        if (not isinstance(tokens, dict) or any(not isinstance(tokens.get(key), str) or not tokens[key]
                                                for key in ('id_token', 'access_token', 'token_type'))):
            raise InvalidOIDC('Malformed token response')
        if 'error' in tokens:
            raise InvalidOIDC('Token response contained an error')
        jwks = await client.get(metadata.jwks)
        jwks.raise_for_status()
        return self.verify_id_token(tokens['id_token'], jwks.json(), nonce)

    def verify_id_token(self, token, jwks, nonce):
        header = jwt.get_unverified_header(token)  # Only a key selector, never an identity.
        if header.get('alg') != ID_TOKEN_ALGORITHM or 'crit' in header:
            raise InvalidOIDC('Unsupported ID token signing parameters')
        kid = header.get('kid')
        if 'kid' in header and (not isinstance(kid, str) or not kid):
            raise InvalidOIDC('Invalid ID token key selector')
        candidates = jwks.get('keys') if isinstance(jwks, dict) else None
        if not isinstance(candidates, list):
            raise InvalidOIDC('Malformed provider JWKS')
        signing_keys = [key for key in candidates if isinstance(key, dict)
                        and key.get('kty') == 'RSA' and 'd' not in key
                        and key.get('use', 'sig') == 'sig' and key.get('alg', ID_TOKEN_ALGORITHM) == ID_TOKEN_ALGORITHM
                        and key.get('key_ops', ['verify']) == ['verify']
                        and (kid is None or key.get('kid') == kid)]
        if len(signing_keys) != 1:
            raise InvalidOIDC('Could not uniquely select a provider signing key')
        key = jwt.PyJWK.from_dict(signing_keys[0], algorithm=ID_TOKEN_ALGORITHM)
        claims = jwt.decode(token, key, algorithms=[ID_TOKEN_ALGORITHM], issuer=self.issuer, audience=self.client_id,
                            options={'require': ['iss', 'sub', 'aud', 'exp', 'iat', 'nonce'],
                                     'enforce_minimum_key_length': True})
        if claims['aud'] not in (self.client_id, [self.client_id]) or claims.get('azp', self.client_id) != self.client_id:
            raise InvalidOIDC('Unexpected additional audience or authorized party')
        for name in ('exp', 'iat', 'nbf'):
            if name in claims and (type(claims[name]) not in (int, float) or not math.isfinite(claims[name])):
                raise InvalidOIDC('Invalid ID token timestamps')
        if claims['nonce'] != nonce or not valid_subject(claims['sub']):
            raise InvalidOIDC('Invalid ID token nonce or subject')
        return claims['sub'], claims['exp']
