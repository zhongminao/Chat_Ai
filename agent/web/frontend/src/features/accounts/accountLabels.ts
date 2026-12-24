import type { AccountRole } from '../../api/types';

export const roleLabel: Record<AccountRole, string> = { admin: '管理员', member: '成员' };
export const SIGN_IN = '/oauth2/start?rd=%2F';
export const SIGN_OUT = '/oauth2/sign_out?rd=%2F';
