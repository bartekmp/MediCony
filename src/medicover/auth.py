import asyncio
import base64
import hashlib
import random
import re
import string
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from urllib.parse import parse_qs, urljoin, urlparse

import requests
from bs4 import BeautifulSoup
from fake_useragent import UserAgent

from src.http_session import TimeoutSession
from src.logger import log


@dataclass
class Userdata:
    username: str
    password: str


class LoginError(requests.RequestException):
    pass


class TokenExchangeError(requests.RequestException):
    pass


class MfaGateError(Exception):
    """Raised when the MFA gate cannot be skipped and MFA setup is required by Medicover."""

    pass


class MfaVerificationError(Exception):
    """Raised when MFA 2FA code verification fails (timeout, wrong code, or no provider)."""

    pass


class MfaLimitExceededError(Exception):
    """Raised when Medicover prevents sending more MFA codes due to rate limiting."""

    pass


def parse_userdata(userdata: str) -> Userdata:
    # Userdata format: "username:password"
    if ":" not in userdata:
        log.error(f"Invalid userdata format: {userdata}")
        raise ValueError(f"Invalid userdata format: {userdata}")
    return Userdata(userdata.split(":")[0], userdata.split(":")[1])


class Authenticator:
    def __init__(
        self,
        userdata: str,
        mfa_code_provider: Callable[[str], Awaitable[str | None]] | None = None,
        mfa_result_callback: Callable[[bool, str], Awaitable[None]] | None = None,
        device_id: str | None = None,
        refresh_token: str | None = None,
        session_save_callback: Callable[[str, str], None] | None = None,
    ):
        self.userdata = parse_userdata(userdata)
        self.session = None
        # Default headers for the requests, with a randomized real user agent
        self.headers = {
            "User-Agent": UserAgent(platforms="desktop").random,
            "Accept": "application/json,text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Authorization": None,
        }
        self.bearerToken = None
        # Signature: async (channel: str) -> str | None — returns the 6-digit code or None on timeout/abort.
        self.mfa_code_provider = mfa_code_provider
        # Optional async callback called after MFA code is verified.
        # Signature: async (success: bool, message: str) -> None
        self.mfa_result_callback = mfa_result_callback

        self.user_agent = self.headers["User-Agent"]
        self.browser_name = self._get_browser_name(self.user_agent)

        self.device_id = device_id or str(uuid.uuid4())
        self.refresh_token = refresh_token
        self.session_save_callback = session_save_callback
        self.mfa_cooldown_until = 0.0
        # If we generated a new device_id and have a callback, save it
        if not device_id and self.session_save_callback:
            self.session_save_callback(self.device_id, self.refresh_token or "")

    def _get_browser_name(self, ua: str) -> str:
        """Extract a readable browser name from a User-Agent string."""
        if "Firefox" in ua:
            return "Firefox"
        if "Edg" in ua:
            return "Edge"
        if "Chrome" in ua:
            return "Chrome"
        if "Safari" in ua:
            return "Safari"
        return "Firefox"

    async def slack_get(self, url: str, **kwargs) -> requests.Response:
        """
        Wrapper for session.get() with randomized sleep time to simulate real user behavior.
        """
        if self.session is None:
            raise ValueError("Session is not initialized, call login() first")
        await asyncio.sleep(random.randint(0, 2))
        return await asyncio.to_thread(self.session.get, url, headers=self.headers, **kwargs)

    def generate_code_challenge(self, uuid_input: str) -> str:
        # Generate a code challenge from the given UUID input using SHA-256 and base64 URL encoding
        sha256 = hashlib.sha256(uuid_input.encode("utf-8")).digest()
        return base64.urlsafe_b64encode(sha256).decode("utf-8").rstrip("=")

    async def retrieve_app_version(self) -> str:
        version_url = "https://online24.medicover.pl/env-config.js"
        response = await self.slack_get(version_url)
        if response.status_code != 200:
            log.error(f"Failed to retrieve app version, status code: {response.status_code}")
            raise requests.RequestException(f"Failed to retrieve app version, status code: {response.status_code}")

        content = response.text
        if "VITE_VERSION" not in content:
            log.error("Version not found in the response content")
            raise ValueError("Version not found in the response content")

        match = re.search(r'VITE_VERSION:\s*"([^"]+)"', content)
        if not match:
            log.error("VITE_VERSION not found in env-config.js")
            raise ValueError("VITE_VERSION not found in env-config.js")
        return match.group(1)

    async def handle_mfa_verification(self, mfa_redirect_url: str) -> str:
        """
        Handle the MFA 2FA code verification page (/Account/Mfa).
        Fetches the verification page, requests a code from the user via the mfa_code_provider,
        submits the code with the device marked as trusted, and returns the post-verification redirect URL.
        """
        if self.session is None:
            raise ValueError("Session is not initialized, call login() first")
        if not self.mfa_code_provider:
            raise MfaVerificationError(
                "MFA verification is required but no code provider is configured. "
                "Run MediCony in daemon mode with the Telegram bot, or configure an MFA code provider."
            )

        login_url = "https://login-online24.medicover.pl"

        # Fetch the MFA verification page
        mfa_page = await self.slack_get(f"{login_url}{mfa_redirect_url}", allow_redirects=True)

        if (
            "Przekroczyłeś limit wysyłki kodów jednorazowych" in mfa_page.text
            or "You have exceeded the verification code number limit" in mfa_page.text
        ):
            raise MfaLimitExceededError(
                "Medicover MFA code limit exceeded. You must wait at least 1 hour before next login attempt."
            )

        soup = BeautifulSoup(mfa_page.text, "html.parser")

        # Extract form fields
        form = soup.find("form")
        if not form:
            log.log_to_file("ERROR", f"No form found on MFA verification page: {mfa_page.text}")
            raise MfaVerificationError("MFA verification page did not contain a form")

        form_action = form.get("action", "")
        csrf_input = soup.find("input", {"name": "__RequestVerificationToken"})
        return_url_input = soup.find("input", {"name": "Input.ReturnUrl"})
        mfa_code_id_input = soup.find("input", {"name": "Input.MfaCodeId"})
        channel_input = soup.find("input", {"name": "Input.Channel"})
        operation_input = soup.find("input", {"name": "Input.Operation"})
        device_name_input = soup.find("input", {"name": "Input.DeviceName"})

        if not csrf_input or not return_url_input or not mfa_code_id_input:
            log.log_to_file("ERROR", f"Missing MFA form fields: {mfa_page.text}")
            raise MfaVerificationError("Failed to extract required MFA verification form fields")

        csrf_token = csrf_input.get("value", "")
        return_url = return_url_input.get("value", "")
        mfa_code_id = mfa_code_id_input.get("value", "")
        channel = channel_input.get("value") or "Email" if channel_input else "Email"
        operation = operation_input.get("value") or "SIGN_IN" if operation_input else "SIGN_IN"
        device_name = device_name_input.get("value") or self.browser_name if device_name_input else self.browser_name

        log.info(f"MFA verification required, code sent to you via {channel}")

        # Request the code from the user via the provider
        mfa_code = await self.mfa_code_provider(channel)
        if not mfa_code:
            raise MfaVerificationError("MFA verification aborted: no code was provided (timeout or user cancelled)")

        # Strip whitespace and validate format
        mfa_code = mfa_code.strip()
        if not re.match(r"^\d{6}$", mfa_code):
            raise MfaVerificationError(f"Invalid MFA code format: expected 6 digits, got '{mfa_code}'")

        # Submit the verification form
        mfa_submit_data = {
            "Input.MfaCodeId": mfa_code_id,
            "Input.ReturnUrl": return_url,
            "Input.DeviceName": device_name,
            "Input.MfaCode": mfa_code,
            "Input.IsTrustedDevice": "True",
            "Input.Channel": channel,
            "Input.Operation": operation,
            "Input.Button": "confirm",
            "__RequestVerificationToken": csrf_token,
        }
        mfa_submit_headers = {
            **self.headers,
            "Content-Type": "application/x-www-form-urlencoded",
            "Origin": login_url,
            "Referer": (mfa_page.url if hasattr(mfa_page, "url") else f"{login_url}{mfa_redirect_url}"),
        }
        form_endpoint = urljoin(login_url, form_action)
        response = await asyncio.to_thread(
            self.session.post,
            form_endpoint,
            data=mfa_submit_data,
            headers=mfa_submit_headers,
            allow_redirects=False,
        )

        if response.status_code == 302:
            redirect_url = response.headers.get("Location")
            if not redirect_url:
                raise MfaVerificationError("MFA verification succeeded but no redirect URL was provided")
            log.info("MFA verification successful (302 redirect), device marked as trusted")
            if self.mfa_result_callback:
                await self.mfa_result_callback(True, "Device marked as trusted")
            return redirect_url

        # A 200 OK means the server rejected the code and re-rendered the MFA form w/ validation errors
        log.error(f"MFA code verification failed, status code: {response.status_code}")
        log.log_to_file("ERROR", f"MFA verification response: {response.text}")
        error_msg = f"MFA code verification failed (status {response.status_code}). Likely incorrect or expired code."
        if self.mfa_result_callback:
            await self.mfa_result_callback(False, error_msg)
        raise MfaVerificationError(
            f"MFA code verification failed (status {response.status_code}). "
            "The code was rejected by the server (likely incorrect or expired). "
            "Note: Medicover uses 302 for success and 200 to re-render the form on validation errors."
        )

    async def login(self):
        if self.mfa_cooldown_until > time.time():
            remaining_min = int((self.mfa_cooldown_until - time.time()) / 60)
            raise LoginError(
                f"MFA cooldown is active. Too many verification codes were requested. "
                f"Authentication will be possible in approximately {remaining_min} minutes."
            )

        self.session = TimeoutSession()
        # Generate random state, code_verifier and code_challenge for the login request
        state = "".join(random.choices(string.ascii_lowercase + string.digits, k=32))
        code_verifier = "".join(uuid.uuid4().hex for _ in range(3))
        code_challenge = self.generate_code_challenge(code_verifier)

        app_version = await self.retrieve_app_version()

        login_url = "https://login-online24.medicover.pl"
        oidc_redirect = "https://online24.medicover.pl/signin-oidc"
        # Current authorization parameters for the login request
        auth_params = (
            f"?client_id=web&redirect_uri={oidc_redirect}&response_type=code"
            f"&scope=openid+offline_access+profile&state={state}&code_challenge={code_challenge}"
            f"&code_challenge_method=S256&response_mode=query&ui_locales=pl&app_version={app_version}"
            f"&previous_app_version={app_version}&device_id={self.device_id}&device_name={self.browser_name}"
        )

        # Initialize login by redirecting to authorization page
        response = await self.slack_get(
            f"{login_url}/connect/authorize{auth_params}",
            allow_redirects=False,
        )

        # Retrieve the redirection target from the response
        redirection_url = response.headers.get("Location")
        if not redirection_url or response.status_code != 302:
            log.log_to_file("ERROR", f"Invalid response: {response.text}")
            raise requests.URLRequired(
                f"Failed to initialize login, authorization redirect target was empty or the request was unsuccessful, status code: {response.status_code}",
                response=response,
            )

        # Construct the redirection URL to acces the authorization form
        next_url = (
            # Attach the timestamp in ISO format to the redirection URL
            f"{response.headers.get('Location')}%26ts%3D{int(time.time_ns() / 1000000)}"
        )

        # Get the authorization form page
        response = await self.slack_get(next_url, allow_redirects=False)

        # Parse the HTML response to get the verification token
        soup = BeautifulSoup(response.content, "html.parser")
        if (csrf_input := soup.find("input", {"name": "__RequestVerificationToken"})) is not None:
            csrf_token = csrf_input.get("value")  # type: ignore
        else:
            log.log_to_file("ERROR", f"Invalid response: {response.text}")
            raise ValueError("Failed to find the CSRF token in the response, see the log for more details")

        # Submit login form with auth data and get the redirection URL
        login_data = {
            "Input.ReturnUrl": f"/connect/authorize/callback{auth_params}",
            "Input.LoginType": "FullLogin",
            "Input.Username": self.userdata.username,
            "Input.Password": self.userdata.password,
            "Input.Button": "login",
            "Input.IsSimpleAccessRegulationAccepted": "true",
            "__RequestVerificationToken": csrf_token,
        }
        response = await asyncio.to_thread(
            self.session.post, next_url, data=login_data, headers=self.headers, allow_redirects=False
        )
        # Check if the login failed due to invalid credentials
        if "INVALID_CREDENTIALS" in response.text:
            log.error("Invalid login credentials provided")
            raise LoginError("Invalid login credentials provided")

        # Anything else but a redirect is an unexpected page, e.g. terms to accept after login
        if response.status_code != 302:
            log.log_to_file("ERROR", f"Unexpected login response ({response.status_code}): {response.text}")
            log.error(
                f"Login returned an unexpected page (status {response.status_code}), "
                "possibly terms to accept on the Medicover website, see the log file"
            )
            raise LoginError(f"Login returned an unexpected page (status {response.status_code})")

        # Check if the login was successful and get the redirection URL
        next_url = response.headers.get("Location")
        if not next_url:
            log.error("'Location' header was empty after submitting the login form")
            raise requests.URLRequired("'Location' header was empty after submitting the login form")

        if "mfagate" in next_url.lower():
            log.error(
                "MFA gate was encountered but Medicover no longer allows skipping MFA setup. "
                "Please enable MFA on your Medicover account at https://online24.medicover.pl"
            )
            raise MfaGateError(
                "MFA gate cannot be skipped — Medicover requires MFA to be enabled. "
                "Please set up MFA on your Medicover account to continue using MediCony."
            )
        # Handle MFA 2FA code verification (/Account/Mfa — distinct from /Account/MfaGate)
        if "mfa" in next_url.lower() and "mfagate" not in next_url.lower():
            try:
                next_url = await self.handle_mfa_verification(next_url)
            except MfaLimitExceededError as e:
                if self.mfa_result_callback:
                    await self.mfa_result_callback(False, str(e))
                self.mfa_cooldown_until = time.time() + 3600
                raise

        # Fetch authorization code by parsing query string from the next redirection URL
        log.info("Fetching authorization code...")
        response = await self.slack_get(f"{login_url}{next_url}", allow_redirects=False)
        next_url_header = response.headers.get("Location")

        if not next_url_header:
            log.error(f"Failed to get authorization code redirect. Status code: {response.status_code}")
            log.error(f"Response text (first 500 chars): {response.text[:500]}")
            raise ValueError(f"No 'Location' header found. Expected a redirect but got status {response.status_code}.")

        query = urlparse(next_url_header).query

        # Ensure query is a str for parse_qs
        if not isinstance(query, str):
            query = str(query)
        code_dict = parse_qs(query, keep_blank_values=True, strict_parsing=False)

        # parse_qs returns dict[str, list[str]]
        code_list = code_dict.get("code")
        if not code_list:
            log.error(f"No 'code' found in query: {query}")
            raise ValueError("No 'code' found in authorization redirect URL")
        code = code_list[0]

        # Exchange the auth code for bearer tokens
        token_data = {
            "grant_type": "authorization_code",
            "redirect_uri": oidc_redirect,
            "code": code,
            "code_verifier": code_verifier,
            "client_id": "web",
        }
        response = await asyncio.to_thread(
            self.session.post, f"{login_url}/connect/token", data=token_data, headers=self.headers
        )
        if response.status_code != 200:
            log.error(f"Failed to exchange authorization code for tokens: {response.text}")
            raise TokenExchangeError(
                f"Failed to exchange authorization code for tokens, status code: {response.status_code}",
                response=response,
            )
        # Save the token and add it to the headers
        resp_json = response.json()
        self.bearerToken = resp_json["access_token"]
        if "refresh_token" in resp_json:
            self.refresh_token = resp_json["refresh_token"]
            if self.session_save_callback:
                self.session_save_callback(self.device_id, self.refresh_token)

        self.headers["Authorization"] = f"Bearer {self.bearerToken}"
        return self.session

    async def refresh_access_token(self) -> bool:
        """
        Attempt to refresh the access token silently using the stored refresh_token.
        Returns True if successful, False if the refresh token is missing or invalid.
        """
        if not self.refresh_token:
            return False

        log.info("Attempting silent token refresh using refresh_token")

        if self.session is None:
            self.session = TimeoutSession()

        login_url = "https://login-online24.medicover.pl"
        token_data = {
            "grant_type": "refresh_token",
            "refresh_token": self.refresh_token,
            "client_id": "web",
        }

        try:
            await asyncio.sleep(random.randint(0, 1))
            response = await asyncio.to_thread(
                self.session.post, f"{login_url}/connect/token", data=token_data, headers=self.headers
            )
            if response.status_code == 200:
                resp_json = response.json()
                self.bearerToken = resp_json["access_token"]
                if "refresh_token" in resp_json:
                    self.refresh_token = resp_json["refresh_token"]
                    if self.session_save_callback:
                        self.session_save_callback(self.device_id, self.refresh_token)

                self.headers["Authorization"] = f"Bearer {self.bearerToken}"
                log.info("Token refreshed successfully")
                return True
            else:
                log.warning(f"Token refresh failed, status code: {response.status_code}")
                self.refresh_token = None
                return False
        except Exception as e:
            log.error(f"Error during refresh token exchange: {e}")
            return False
