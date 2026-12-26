# Enterprise OIDC sign-in ingress

This is the opt-in entry point for **enterprise pilot sign-in**. It wraps the existing Web app in the same ASGI process; do not also expose or run `agent.web.app:app` as an enterprise listener. By itself it does not enable Agent execution; see the [isolated runner](../runner/README.md) for the independent execution opt-in. No real tenant login has been verified.

## Register a tenant client

1. In the organization’s IdP, register a confidential **Web** OIDC application in **one named tenant/realm**. Enable Authorization Code, `openid`, and PKCE `S256` with a query-mode callback. Register **exactly** `https://chat.example.com/oauth2/callback` for the actual public origin. Do not configure implicit grant, password grant, or wildcard redirect URIs. Configure signed ID tokens (`RS256`), a single audience equal to this Web application’s client ID, and either `client_secret_basic` (default) or `client_secret_post` as supported by the tenant. The RP needs no email/profile scopes, UserInfo, refresh tokens, or IdP admin API access. Use valid TLS for the issuer and its discovered authorization, token and JWKS endpoints; their redirects are not followed on server-side requests.
2. In an independent configuration and storage directory, add the following to a copy of the project config. Keep other required settings; when moving the config, make the prompt/provider paths absolute or adjust them relative to the new file. The issuer must match discovery and the signed `iss` claim **exactly**, including any tenant path and trailing slash. Do not use a generic multitenant issuer or derive the issuer from inbound requests. Use a lowercase canonical origin with no path, and omit the standard `:443`.

   ```yaml
   storage_dir: /path/to/empty/enterprise-data
   enterprise:
     issuer: https://id.example.com/realms/engineering
     origin: https://chat.example.com
     bootstrap_subject: exact-sub-from-this-oidc-client
   ```

   Use the initial administrator’s verified ID-token `sub` for **this issuer and client**, obtained by a trusted tenant administrator. Some providers issue pairwise or app-specific values; email, username, display name, and a directory object ID are not substitutes. Provision other accounts in the Web admin UI with their exact `sub`; no case folding or normalization. Changing the issuer is not an in-place migration. Changing the client may change `sub` and therefore also requires a separate identity migration plan.
3. Provide secrets using the deployment's secret injection mechanism, never in Git, shell history, or logs:

   | Variable | Purpose |
   |---|---|
   | `CHAT_AI_CONFIG` | Path to the isolated application config. |
   | `CHAT_AI_OIDC_CLIENT_ID` | Registered Web OIDC client ID. |
   | `CHAT_AI_OIDC_CLIENT_SECRET` | Registered client secret, sent only to the discovered HTTPS token endpoint. |
   | `CHAT_AI_OIDC_TOKEN_AUTH_METHOD` | Optional; `client_secret_basic` (default) or `client_secret_post`. |
   | `CHAT_AI_OIDC_PROMPT` | Optional; `select_account` (default), `login`, or empty to omit `prompt` if the provider does not support these values. |
   | `CHAT_AI_ENTERPRISE_PROXY_SECRET` | Independent random secret, ≥32 visible ASCII characters. The ingress sends it only through a private in-process ASGI header. |

## Run the isolated pilot

Install the base project dependencies and `deploy/enterprise/oidc/requirements.txt` in a dedicated environment and build the frontend normally. The example runs from the project root and assumes a trusted TLS terminator on the same host; adapt the exact private socket or address to the isolated pilot, never expose it directly. Use **one worker, one replica**, no hot reload:

```bash
python -m uvicorn deploy.enterprise.oidc.gateway:create_app --factory \
  --workers 1 --host 127.0.0.1 --port 8080 \
  --proxy-headers --forwarded-allow-ips=127.0.0.1 --no-access-log
```

- At the TLS terminator, serve only the configured public host over HTTPS (redirect or reject HTTP). Forward the public `Host` as-is, overwrite `X-Forwarded-Proto` with `https`, and scrub any inbound forwarding headers before setting trusted ones. Uvicorn should trust forwarded fields only from the terminator; the gateway rejects a mismatched Host or non-HTTPS ASGI scheme. Keep the listener private or use an equivalent private Unix socket. Do not allow any alternate route around the gateway. The terminator does **not** supply the proxy secret or identity; the gateway strips every inbound copy regardless of case, then adds exactly one secret and one **verified ID-token `sub`** for an active local session. Browser `Origin` passes through unchanged for existing write authorization.
- Disable shared caching of API/auth traffic and proxy response buffering for SSE. Use a proxy idle timeout longer than the application heartbeat. Apply request limits and rate limits at the trusted edge, especially `/oauth2/start`, `/oauth2/callback`, and file uploads. Do not log auth endpoint query strings, cookies, token request/response bodies or raw authorization headers at the terminator, app, or tracing layer. Callback codes and transaction state appear in the callback URL. The implementation does not log them and emits `Cache-Control: no-store` and `Referrer-Policy: no-referrer` on auth responses.
- The application shell remains public to show the existing sign-in screen. `/api/account` returns 401 without a valid local session, or 403 for a valid IdP login that is unlisted or disabled. Verify this using authorized test users before any rollout. Both UI links return only to `/`; `rd` is ignored. The login transaction lasts five minutes; the opaque host-only Secure/HttpOnly/SameSite=Lax cookie references a server-side session valid for at most one hour and never beyond the ID-token expiry. Restart clears all sessions and pending logins. Multiple ASGI workers/replicas and IdP-initiated logout are not supported. `/oauth2/sign_out` invalidates the local session immediately and asks the browser to clear all storage on the application origin (`Clear-Site-Data: "storage"`); use a dedicated origin because supported browsers also clear unrelated origin-scoped drafts/preferences. The IdP browser session may remain, so the provider might reuse it on a subsequent login depending on its `prompt` support. IdP-side revocation is not observed before local expiry; deactivate the application allowlist account for immediate denial of subsequent API requests. Already-running ordinary HTTP responses are not revoked; open SSE is checked again at the next frame/heartbeat.

## Offline test

From the project root, after installing the dependencies above:

```bash
python -m unittest -v deploy.enterprise.oidc.test_oidc
```

The fake HTTPS IdP and Web clients use in-process ASGI transports. The test follows real HTTP redirect responses with a browser-style cookie jar and exercises OAuth code exchange, PKCE, provider-signed ID-token/JWKS verification, the real account routes with temporary storage, and logout. It requires no network sockets, tenant secrets, or production state. It does not test browser-specific enforcement, a real TLS terminator, or a real tenant.
