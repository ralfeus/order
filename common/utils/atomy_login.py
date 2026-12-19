"""Client for the Atomy Login service (POST /sessions).

The service logs in to Atomy in its own browser, solving the Cloudflare
Turnstile challenge, and returns the session cookies. The cookies can be
injected into the caller's browser context, which then skips the login form.

The Cloudflare clearance cookie is bound to the IP and User-Agent it was
obtained with, so the caller should pass the User-Agent of the browser
context the cookies will be used in and the SOCKS5 proxy that context uses.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional
from urllib.parse import quote
import logging
import os
import tempfile

import requests

from common.exceptions import AtomyLoginError

#: The login includes solving the Turnstile challenge, which may take a while
REQUEST_TIMEOUT = 180
#: Error codes meaning the credentials can't be used. No point retrying.
FATAL_ERROR_CODES = ('invalid_credentials', 'registration_required')
#: Error codes meaning the service (or its browser) was unavailable
RETRYABLE_ERROR_CODES = ('browser_unavailable', 'login_timeout', 'internal_error')


class AtomyLoginServiceError(Exception):
    """The login service failed for a reason unrelated to the credentials
    (browser unavailable, captcha not solved, timeout, invalid response, ...)"""

    def __init__(self, message: str, code: Optional[str] = None,
                 status: Optional[int] = None, retryable: bool = False):
        super().__init__(message)
        self.message = message
        self.code = code
        self.status = status
        self.retryable = retryable

    def __str__(self):
        details = ' '.join(str(part) for part in (self.status, self.code) if part)
        if details:
            return f"Atomy login service error ({details}): {self.message}"
        return f"Atomy login service error: {self.message}"


@dataclass
class AtomySession:
    """A logged-in Atomy session returned by the login service"""

    #: Cookies in the Playwright format, ready for `context.add_cookies()`
    cookies: list[dict[str, Any]]
    #: The User-Agent the cookies were obtained with
    user_agent: str
    #: The Atomy cookies as a `Cookie:` header value
    cookie_header: str = ''
    #: Playwright storage state (cookies and origins)
    storage_state: dict[str, Any] = field(default_factory=dict)
    #: Non-blocking notices: `inactive`, `visa_expired`
    warnings: list[str] = field(default_factory=list)
    #: Whether the service reused a session it had obtained earlier
    reused: bool = False
    #: When the session was obtained (ISO 8601, UTC)
    obtained_at: Optional[str] = None
    #: Name of the login video the service saved (see `download_video`)
    video: Optional[str] = None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> 'AtomySession':
        """Builds the session from the API response body.

        Raises AtomyLoginServiceError when the response is unusable."""
        cookies = data.get('cookies')
        if not isinstance(cookies, list) or not cookies:
            raise AtomyLoginServiceError(
                'The login service returned no cookies', code='invalid_response')
        user_agent = data.get('userAgent')
        if not isinstance(user_agent, str) or not user_agent:
            raise AtomyLoginServiceError(
                'The login service returned no User-Agent', code='invalid_response')
        warnings = data.get('warnings')
        storage_state = data.get('storageState')
        return cls(
            cookies=cookies,
            user_agent=user_agent,
            cookie_header=str(data.get('cookieHeader') or ''),
            storage_state=storage_state if isinstance(storage_state, dict) else {},
            warnings=[str(warning) for warning in warnings]
            if isinstance(warnings, list) else [],
            reused=bool(data.get('reused')),
            obtained_at=data.get('obtainedAt'),
            video=data.get('video') or None,
        )


def _normalize_socks5_proxy(proxy: Optional[str]) -> Optional[str]:
    """Returns the proxy as a URL (`socks5://` by default) or None if blank"""
    proxy = (proxy or '').strip()
    if not proxy:
        return None
    return proxy if '://' in proxy else f'socks5://{proxy}'


class AtomyLoginClient:
    """Calls the Atomy Login service (POST /sessions)"""

    def __init__(self, base_url: str, timeout: float = REQUEST_TIMEOUT,
                 logger: logging.Logger = logging.root):
        self._base_url = base_url.rstrip('/')
        self._timeout = timeout
        self._logger = logger

    def login(self, username: str, password: str,
              user_agent: Optional[str] = None,
              socks5_proxy: Optional[str] = None,
              reuse: bool = True,
              video_name: Optional[str] = None) -> AtomySession:
        """Logs in as the user and returns the session.

        `socks5_proxy` may be given as `host:port` or as a URL; `socks5://`
        is added when no scheme is given. `None` or a blank value is sent
        explicitly as null so the service uses a direct connection even if it
        has a default SOCKS5 proxy configured.
        The caller must use the same proxy for the browser that consumes the
        returned cookies.

        With `video_name` the service records the login and saves the video
        under that name, also when the login fails. Fetch it with
        `download_video`.

        The credentials are never logged by this client.

        Raises:
            AtomyLoginError: the credentials were rejected or the account
                needs additional registration
            AtomyLoginServiceError: the service couldn't log in"""
        payload: dict[str, Any] = {
            'username': username, 'password': password, 'reuse': reuse,
            # Send null rather than omitting the key: omitting it lets the
            # service fall back to its own SOCKS5_PROXY, which would not match
            # the exit IP of a direct caller browser context.
            'socks5Proxy': _normalize_socks5_proxy(socks5_proxy),
        }
        if user_agent:
            payload['userAgent'] = user_agent
        if video_name:
            payload['videoName'] = video_name
        url = f"{self._base_url}/sessions"
        self._logger.debug("Requesting an Atomy session from %s", url)
        try:
            response = requests.post(url, json=payload, timeout=self._timeout)
        except requests.RequestException as ex:
            raise AtomyLoginServiceError(
                f"Couldn't reach the login service at {url}: {ex}",
                retryable=True) from ex
        try:
            body = response.json()
        except ValueError:
            body = None
        if response.status_code != 200:
            error = body if isinstance(body, dict) else {}
            code = error.get('error')
            message = error.get('message') or f"HTTP {response.status_code}"
            if code in FATAL_ERROR_CODES:
                raise AtomyLoginError(username=username, message=message)
            raise AtomyLoginServiceError(
                message, code=code, status=response.status_code,
                retryable=code in RETRYABLE_ERROR_CODES
                or response.status_code >= 500)
        if not isinstance(body, dict):
            raise AtomyLoginServiceError(
                'The login service returned an invalid response',
                code='invalid_response', status=response.status_code)
        session = AtomySession.from_dict(body)
        self._logger.info(
            "Got the Atomy session (reused=%s, warnings=%s)",
            session.reused, session.warnings)
        return session

    def download_video(self, name: str, target: str) -> bool:
        """Saves the login video `name` to the `target` file.

        The file is written to a temporary file next to the target first, so
        an interrupted download never leaves a truncated video behind.

        Returns False when the service has no video under the name.
        Raises AtomyLoginServiceError when the download fails."""
        url = f"{self._base_url}/videos/{quote(name, safe='')}"
        target_dir = os.path.dirname(target) or '.'
        os.makedirs(target_dir, exist_ok=True)
        tmp_path = None
        try:
            with requests.get(url, stream=True, timeout=self._timeout) \
                    as response:
                if response.status_code == 404:
                    return False
                if response.status_code != 200:
                    raise AtomyLoginServiceError(
                        f"Couldn't download the video {name}",
                        status=response.status_code)
                fd, tmp_path = tempfile.mkstemp(
                    dir=target_dir, prefix='.download-', suffix='.webm')
                with os.fdopen(fd, 'wb') as file:
                    for chunk in response.iter_content(chunk_size=64 * 1024):
                        if chunk:
                            file.write(chunk)
            os.replace(tmp_path, target)
            tmp_path = None
            return True
        except requests.RequestException as ex:
            raise AtomyLoginServiceError(
                f"Couldn't download the video {name} from {url}: {ex}") from ex
        finally:
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except FileNotFoundError:
                    pass


def validate_credentials(login_url: Optional[str], username: str, password: str,
                         socks5_proxy: Optional[str] = None,
                         logger: logging.Logger = logging.root) -> Optional[str]:
    """Checks Atomy credentials by logging in via the login service.

    The credentials are valid only if the login succeeds (HTTP 200); any other
    outcome, including a service failure, means they couldn't be validated.

    :returns: None if the credentials are valid, otherwise the reason"""
    login_url = (login_url or '').strip()
    if not login_url:
        return "The Atomy login service isn't configured"
    try:
        AtomyLoginClient(login_url, logger=logger).login(
            username, password, socks5_proxy=socks5_proxy, reuse=True)
        return None
    except (AtomyLoginError, AtomyLoginServiceError) as ex:
        return ex.message or str(ex)
