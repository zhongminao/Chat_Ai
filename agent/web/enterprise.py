"""Web authorization for requests from a separately authenticated OIDC proxy."""
import asyncio
from hmac import compare_digest
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool

from ..enterprise.accounts import AccountConflict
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
    if (not secret.isascii() or not compare_digest(secret, accounts.settings.proxy_secret)
            or not valid_subject(subject)):
        raise HTTPException(401, 'Sign-in required')
    if request.method not in {'GET', 'HEAD', 'OPTIONS'}:
        if _single_header(request, 'origin') != accounts.settings.origin:
            raise HTTPException(403, 'Origin not allowed')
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
        return await asyncio.to_thread(accounts.still_active, account['id'], account['generation'])

    return allowed


def guard_session(request: Request, account: Account):
    if account and (identifier := request.path_params.get('session_id')) is not None:
        if not request.app.state.session_store.owns(identifier, account['id']):
            raise HTTPException(404, 'Session not found')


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
    return {'mode': 'enterprise', 'execution_enabled': _account_service(request).settings.sandbox is not None,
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
