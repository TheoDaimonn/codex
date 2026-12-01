"""Desktop Google sign-in using PKCE and a single-use loopback callback."""

import asyncio
import base64
import hashlib
import hmac
import secrets
import time
from urllib.parse import urlencode

import jwt
import keyring
from aiohttp import ClientError, ClientTimeout, web

GOOGLE = "https://accounts.google.com"
TOKEN = "https://oauth2.googleapis.com/token"
CERTS = "https://www.googleapis.com/oauth2/v3/certs"
DRIVE_SCOPE = "https://www.googleapis.com/auth/drive.appdata"


def b64url(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


class Identity:
    def __init__(self, store, session, service, changed, vault=keyring):
        self.store = store
        self.session = session
        self.service = service
        self.changed = changed
        self.vault = vault
        self.flow = None
        self.access = None
        self.error = ""
        self.guard = asyncio.Lock()

    async def secret(self, name, value=None):
        fn = self.vault.get_password if value is None else self.vault.set_password
        args = (self.service, name) if value is None else (self.service, name, value)
        try:
            return await asyncio.to_thread(fn, *args)
        except keyring.errors.KeyringError:
            raise ValueError("Системное хранилище ключей недоступно.") from None

    def status(self):
        return {
            "owner": self.store.setting("owner_sub"),
            "email": self.store.setting("owner_email"),
            "client": self.store.setting("oidc_client"),
            "drive": self.store.setting("drive_access") == "1",
            "pending": self.flow is not None,
            "error": self.error,
        }

    async def begin(self, client_id, client_secret, redirect, now=None):
        client_id = client_id.strip()
        if (
            not client_id.endswith(".apps.googleusercontent.com")
            or len(client_id) > 400
        ):
            raise ValueError("Нужен Google OAuth client ID типа Desktop.")
        if not client_secret:
            client_secret = await self.secret("oauth-client/" + client_id) or ""
        self.error = ""
        flow = {
            "state": secrets.token_urlsafe(32),
            "nonce": secrets.token_urlsafe(32),
            "verifier": secrets.token_urlsafe(64),
            "client": client_id,
            "client_secret": client_secret,
            "redirect": redirect,
            "until": (time.monotonic() if now is None else now) + 600,
        }
        self.flow = flow
        values = {
            "client_id": client_id,
            "redirect_uri": redirect,
            "response_type": "code",
            "scope": "openid email " + DRIVE_SCOPE,
            "access_type": "offline",
            "prompt": "consent",
            "state": flow["state"],
            "nonce": flow["nonce"],
            "code_challenge": b64url(
                hashlib.sha256(flow["verifier"].encode()).digest()
            ),
            "code_challenge_method": "S256",
        }
        return GOOGLE + "/o/oauth2/v2/auth?" + urlencode(values)

    async def exchange(self, fields):
        try:
            async with self.session.post(
                TOKEN,
                data=fields,
                timeout=ClientTimeout(total=25),
                allow_redirects=False,
            ) as response:
                reply = await response.json()
                if response.status != 200:
                    raise ValueError(
                        "Google отклонил запрос авторизации: "
                        + str(reply.get("error", "ошибка"))[:90]
                    )
                return reply
        except (ClientError, TimeoutError):
            raise ValueError("Сервер авторизации Google недоступен.") from None

    async def finish(self, state, code, denied=False):
        flow = self.flow
        if (
            not flow
            or not isinstance(state, str)
            or not hmac.compare_digest(state.encode(), flow["state"].encode())
        ):
            raise ValueError("Ссылка входа устарела или относится к другой попытке.")
        self.flow = None
        if time.monotonic() > flow["until"] or denied or not code:
            raise ValueError("Вход отменён или время входа истекло.")
        fields = {
            "grant_type": "authorization_code",
            "client_id": flow["client"],
            "code": code,
            "redirect_uri": flow["redirect"],
            "code_verifier": flow["verifier"],
        }
        if flow["client_secret"]:
            fields["client_secret"] = flow["client_secret"]
        async with self.guard:
            tokens = await self.exchange(fields)
            claims = await self.verify(tokens.get("id_token", ""), flow)
            owner = GOOGLE + "/" + claims["sub"]
            bound = self.store.setting("owner_sub")
            if bound and bound != owner:
                raise ValueError(
                    "Этот каталог данных принадлежит другому аккаунту Google. Для второго аккаунта нужен отдельный профиль."
                )
            previous = await self.secret("refresh/" + owner + "/" + flow["client"])
            refresh = tokens.get("refresh_token") or previous
            if refresh:
                await self.secret("refresh/" + owner + "/" + flow["client"], refresh)
            if flow["client_secret"]:
                await self.secret(
                    "oauth-client/" + flow["client"], flow["client_secret"]
                )
            self.store.settings(
                {
                    "owner_sub": owner,
                    "owner_email": claims.get("email", "")
                    if claims.get("email_verified")
                    else "",
                    "oidc_client": flow["client"],
                    "drive_access": "1"
                    if DRIVE_SCOPE in tokens.get("scope", "").split()
                    else "0",
                }
            )
            self.cache(tokens)
        self.changed()

    async def verify(self, token, flow):
        try:
            header = jwt.get_unverified_header(token)
            if header.get("alg") != "RS256":
                raise ValueError("Недопустимый алгоритм подписи Google.")
            async with self.session.get(
                CERTS, timeout=ClientTimeout(total=20), allow_redirects=False
            ) as response:
                response.raise_for_status()
                keys = (await response.json())["keys"]
            key = next(k for k in keys if k["kid"] == header["kid"])
            claims = jwt.decode(
                token,
                jwt.PyJWK.from_dict(key).key,
                algorithms=["RS256"],
                audience=flow["client"],
                issuer=[GOOGLE, "accounts.google.com"],
                options={"require": ["exp", "iat", "aud", "iss", "sub", "nonce"]},
            )
            if (
                not isinstance(claims["sub"], str)
                or not claims["sub"]
                or claims.get("azp", flow["client"]) != flow["client"]
                or not hmac.compare_digest(claims["nonce"], flow["nonce"])
            ):
                raise ValueError("Ответ Google относится к другой попытке входа.")
            return claims
        except (
            jwt.PyJWTError,
            KeyError,
            StopIteration,
            TypeError,
            ClientError,
            TimeoutError,
        ) as exc:
            raise ValueError("Не удалось проверить удостоверение Google.") from exc

    def cache(self, tokens):
        self.access = (
            tokens["access_token"],
            time.monotonic() + max(0, int(tokens["expires_in"]) - 60),
        )

    async def bearer(self):
        owner = self.store.setting("owner_sub")
        client = self.store.setting("oidc_client")
        if not owner or self.store.setting("drive_access") != "1":
            raise ValueError(
                "Войдите в Google и разрешите синхронизацию данных приложения."
            )
        async with self.guard:
            if self.access and self.access[1] > time.monotonic():
                return self.access[0]
            refresh = await self.secret("refresh/" + owner + "/" + client)
            if not refresh:
                raise ValueError("Войдите в Google ещё раз для доступа к Drive.")
            fields = {
                "grant_type": "refresh_token",
                "client_id": client,
                "refresh_token": refresh,
            }
            secret = await self.secret("oauth-client/" + client)
            if secret:
                fields["client_secret"] = secret
            tokens = await self.exchange(fields)
            if tokens.get("refresh_token"):
                await self.secret(
                    "refresh/" + owner + "/" + client, tokens["refresh_token"]
                )
            self.cache(tokens)
            return self.access[0]

    async def callback(self, request):
        try:
            await self.finish(
                request.query.get("state"),
                request.query.get("code"),
                "error" in request.query,
            )
            message = "Вы вошли в sofia. Эту вкладку можно закрыть."
            status = 200
        except ValueError as exc:
            self.error = str(exc)
            message = self.error
            status = 400
        self.changed()
        return web.Response(
            text=message,
            status=status,
            headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
        )
