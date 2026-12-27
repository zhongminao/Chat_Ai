"""Web authorization for requests from a separately authenticated OIDC proxy."""
import asyncio
from hmac import compare_digest
from time import monotonic
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool

from ..enterprise.accounts import AccountConflict, Guest
from ..enterprise.settings import valid_subject


class NewAccount(BaseModel):
    model_config = ConfigDict(extra='forbid')
    subject: str = Field(min_length=1, max_length=255)
    name: str = Field(min_length=1, max_length=80)
    role: Literal['admin', 'member']


class AccountStatus(BaseModel):
    model_config = ConfigDict(extra='forbid')
    active: StrictBool


def _account_service(request):
    return request.app.state.accounts


def _single_header(request, key):
    values = request.headers.getlist(key)
    return values[0] if len(values) == 1 else ''


def current_account(request: Request):
    accounts = _account_service(request)
    if accounts is None:
        return None
    secret = _single_header(request, 'x-chat-ai-proxy-secret')
    subject = _single_header(request, 'x-chat-ai-oidc-subject')
    guest = request.scope.get('state', {}).get('enterprise_guest') if accounts.settings.guests else None
    trusted_subject = (secret.isascii() and compare_digest(secret, accounts.settings.proxy_secret)
                       and valid_subject(subject))
    if not trusted_subject and not (isinstance(guest, Guest) and guest.active()):
        raise HTTPException(401, 'Sign-in required')
    if request.method not in {'GET', 'HEAD', 'OPTIONS'}:
        if _single_header(request, 'origin') != accounts.settings.origin:
            raise HTTPException(403, 'Origin not allowed')
    if not trusted_subject:
        return {'id': guest.id, 'name': '游客', 'role': 'guest', 'guest': guest}
    account = accounts.find(subject)
    if not account or not account['active']:
        raise HTTPException(403, 'Account access denied')
    return account


Account = Annotated[dict | None, Depends(current_account)]


def stream_authorizer(request: Request, account: Account):
    if account is None:
        return None
    accounts = _account_service(request)

    async def allowed():
        return await asyncio.to_thread(accounts.authorized, account)

    return allowed


def guard_session(request: Request, account: Account):
    if account and (identifier := request.path_params.get('session_id')) is not None:
        if not request.app.state.session_store.owns(identifier, account['id']):
            raise HTTPException(404, 'Session not found')


def forbid_guest(account: Account):
    if account and account['role'] == 'guest':
        raise HTTPException(403, 'Not available to guests')


def admin_account(account: Account):
    if account is None:
        raise HTTPException(404, 'Not found')
    if account['role'] != 'admin':
        raise HTTPException(403, 'Administrator required')


router = APIRouter()


@router.get('/api/account')
def account_info(request: Request, response: Response, account: Account):
    response.headers['Cache-Control'] = 'no-store'
    if account is None:
        return {'mode': 'local'}
    return {'mode': 'enterprise', 'files_enabled': request.app.state.file_uploads,
            'tools_enabled': _account_service(request).settings.sandbox is not None,
            **({'guest_expires_in': max(0, account['guest'].deadline - monotonic())} if 'guest' in account else {}),
            **{key: account[key] for key in ('id', 'name', 'role')}}


@router.get('/api/accounts', dependencies=[Depends(admin_account)])
def list_accounts(request: Request, response: Response):
    response.headers['Cache-Control'] = 'no-store'
    return {'accounts': _account_service(request).list()}


@router.post('/api/accounts', dependencies=[Depends(admin_account)])
def create_account(request: Request, data: NewAccount, account: Account):
    try:
        return _account_service(request).create(account['id'], data.subject, data.name, data.role)
    except AccountConflict as exc:
        raise HTTPException(409, str(exc)) from exc


@router.patch('/api/accounts/{identifier}', dependencies=[Depends(admin_account)])
def set_active(request: Request, identifier: str, data: AccountStatus, account: Account):
    try:
        result = _account_service(request).set_active(account['id'], identifier, data.active)
    except AccountConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    if not data.active:
        request.app.state.revoke_account(identifier)
    return result
