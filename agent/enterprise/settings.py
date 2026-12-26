"""Configuration for an isolated, trusted OIDC proxy boundary."""
from dataclasses import dataclass, field
import os
import re
from pathlib import Path
from urllib.parse import urlsplit


@dataclass(frozen=True)
class SandboxSettings:
    image: str
    kubeconfig: str
    k3s: str = '/usr/local/bin/k3s'


def load_sandbox(value):
    if value is None:
        return None
    if not isinstance(value, dict) or not {'image', 'kubeconfig'} <= value.keys() <= {'image', 'kubeconfig', 'k3s'}:
        raise ValueError('enterprise.sandbox requires image and kubeconfig')
    image, kubeconfig, k3s = value['image'], value['kubeconfig'], value.get('k3s', '/usr/local/bin/k3s')
    if not isinstance(image, str) or not re.fullmatch(r'[a-z0-9][a-z0-9./:_-]*@sha256:[a-f0-9]{64}', image):
        raise ValueError('enterprise.sandbox.image must use a pinned sha256 digest')
    if any(not isinstance(path, str) or not Path(path).is_absolute() for path in (kubeconfig, k3s)):
        raise ValueError('enterprise.sandbox paths must be absolute')
    return SandboxSettings(image, kubeconfig, k3s)


@dataclass(frozen=True)
class EnterpriseSettings:
    issuer: str
    origin: str
    bootstrap_subject: str
    proxy_secret: str = field(repr=False)
    sandbox: SandboxSettings | None = None
    model_discovery: bool = False
    guests: bool = False
    file_uploads: bool = False
    mcp: dict = field(default_factory=dict)
    web_rerank_url: str = ''


def _trusted_tool_url(raw, field):
    error = f'{field} requires a trusted HTTPS or loopback HTTP endpoint'
    if (not isinstance(raw, str) or not raw.isascii() or any(ord(c) <= 32 or ord(c) == 127 for c in raw)
            or any(c in raw for c in ('?', '#', '\\'))):
        raise ValueError(error)
    url = urlsplit(raw)
    if (not url.hostname or url.username is not None
            or (url.scheme != 'https' and not (url.scheme == 'http' and url.hostname in {'127.0.0.1', '::1'}))):
        raise ValueError(error)
    return raw


def _load_mcp(value):
    if not isinstance(value, dict):
        raise ValueError('enterprise.mcp must map aliases to trusted endpoints and tools')
    for alias, server in value.items():
        if (not isinstance(alias, str) or not re.fullmatch(r'[a-z0-9_-]{1,24}', alias)
                or not isinstance(server, dict) or server.keys() != {'url', 'tools'}):
            raise ValueError('enterprise.mcp entries require an alias, url and tools')
        raw, tools = server['url'], server['tools']
        _trusted_tool_url(raw, 'enterprise.mcp')
        if (not isinstance(tools, list) or not tools or any(not isinstance(name, str)
                or not re.fullmatch(r'[a-zA-Z0-9_-]{1,32}', name) for name in tools)):
            raise ValueError('enterprise.mcp requires a non-empty tool allowlist')
    return value


def load_enterprise(value) -> EnterpriseSettings | None:
    if value is None:
        return None
    required = {'issuer', 'origin', 'bootstrap_subject'}
    # Accept the retired key in existing VM configurations, but never enable it.
    optional = {'sandbox', 'model_discovery', 'guests', 'private_mcp', 'file_uploads', 'mcp', 'web_rerank_url'}
    if not isinstance(value, dict) or not required <= value.keys() <= required | optional:
        raise ValueError('enterprise requires issuer, origin and bootstrap_subject')
    for name in ('issuer', 'origin'):
        raw = value[name]
        if not isinstance(raw, str) or any(ord(c) <= 32 or ord(c) >= 127 for c in raw):
            raise ValueError(f'enterprise.{name} must be a clean HTTPS URL')
        url = urlsplit(raw)
        if (url.scheme != 'https' or not url.hostname or url.username is not None or '?' in raw or '#' in raw
                or (name == 'origin' and url.path)):
            raise ValueError(f'enterprise.{name} must be an HTTPS URL (origin has no path)')
    subject = value['bootstrap_subject']
    if not valid_subject(subject):
        raise ValueError('enterprise.bootstrap_subject must be a valid OIDC subject')
    secret = os.environ.get('CHAT_AI_ENTERPRISE_PROXY_SECRET', '')
    if len(secret) < 32 or not secret.isascii() or any(not 33 <= ord(c) <= 126 for c in secret):
        raise ValueError('enterprise requires CHAT_AI_ENTERPRISE_PROXY_SECRET (at least 32 visible ASCII characters)')
    flags = {name: value.get(name, False) for name in ('model_discovery', 'guests', 'file_uploads')}
    for name, enabled in flags.items():
        if type(enabled) is not bool:
            raise ValueError(f'enterprise.{name} must be boolean')
    mcp = _load_mcp(value.get('mcp', {}))
    rerank_url = value.get('web_rerank_url', '')
    if rerank_url != '':
        _trusted_tool_url(rerank_url, 'enterprise.web_rerank_url')
        if 'search' not in mcp.get('web', {}).get('tools', ()):
            raise ValueError('enterprise.web_rerank_url requires the enterprise.mcp.web search tool')
    return EnterpriseSettings(value['issuer'], value['origin'], subject, secret, load_sandbox(value.get('sandbox')),
                              mcp=mcp, web_rerank_url=rerank_url, **flags)


def is_guest_owner(owner_id) -> bool:
    return isinstance(owner_id, str) and owner_id.startswith('guest:')


def valid_subject(value) -> bool:
    return isinstance(value, str) and 1 <= len(value) <= 255 and all(33 <= ord(c) <= 126 for c in value)
