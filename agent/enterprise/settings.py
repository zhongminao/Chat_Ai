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


def load_enterprise(value) -> EnterpriseSettings | None:
    if value is None:
        return None
    required = {'issuer', 'origin', 'bootstrap_subject'}
    # Accept the retired key in existing VM configurations, but never enable it.
    optional = {'sandbox', 'model_discovery', 'guests', 'private_mcp'}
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
    flags = {name: value.get(name, False) for name in ('model_discovery', 'guests')}
    for name, enabled in flags.items():
        if type(enabled) is not bool:
            raise ValueError(f'enterprise.{name} must be boolean')
    return EnterpriseSettings(value['issuer'], value['origin'], subject, secret, load_sandbox(value.get('sandbox')), **flags)


def is_guest_owner(owner_id) -> bool:
    return isinstance(owner_id, str) and owner_id.startswith('guest:')


def valid_subject(value) -> bool:
    return isinstance(value, str) and 1 <= len(value) <= 255 and all(33 <= ord(c) <= 126 for c in value)
