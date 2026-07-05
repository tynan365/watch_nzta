from __future__ import annotations

import argparse
import asyncio
import fcntl
import json
import os
import random
import re
import sys
import uuid
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse, urlunparse

import httpx
from dotenv import load_dotenv
from playwright.async_api import Browser, Page, async_playwright


NZTA_PAGE_URL = "https://transact.nzta.govt.nz/dlv2/practical-test"
NZTA_API_BASE = "https://transact.nzta.govt.nz/dlv2/api"
DEFAULT_CURL_PATH = "cURL.txt"
DEFAULT_STATE_PATH = "state.json"
DEFAULT_LOCK_PATH = "watcher.lock"
NZTA_WARNING_PHRASES = (
    "We're sorry, something went wrong. Please try again later.",
    "Web page timeout",
    "Sorry, the page timed out. You'll need to start again.",
    "something went wrong",
    "page timed out",
    "please try again later",
)
RECOVERABLE_NZTA_WARNING_PARTS = (
    "web page timeout",
    "page timed out",
    "start again",
)


class ConfigError(RuntimeError):
    pass


class ManualActionRequired(RuntimeError):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class TransientNztaWarning(RuntimeError):
    pass


@dataclass(frozen=True)
class CurlDefaults:
    api_key: str | None = None
    api_version: str | None = None
    recaptcha_site_key: str | None = None
    class_code: str | None = None
    test_type: int | None = None
    date_from: str | None = None
    date_to: str | None = None
    location_id: str | None = None
    site_id: str | None = None


@dataclass(frozen=True)
class Config:
    roxy_base_url: str
    roxy_token: str
    roxy_workspace_id: int
    roxy_dir_id: str
    roxy_window_name: str
    cdp_host_override: str | None
    telegram_bot_token: str
    telegram_chat_id: str
    nzta_page_url: str
    nzta_api_base: str
    nzta_api_key: str
    nzta_api_version: str
    nzta_class_code: str
    nzta_test_type: int
    nzta_location_id: str
    nzta_site_id: str
    target_date_from: str
    target_date_to: str
    recaptcha_site_key: str
    recaptcha_action: str
    recaptcha_slot_action: str
    recaptcha_login_action: str
    nzta_driver_licence_number: str | None
    nzta_driver_licence_version: str | None
    nzta_last_name: str | None
    nzta_date_of_birth: str | None
    nzta_extract_is_opted_out: bool
    poll_interval_seconds: int
    jitter_seconds: int
    transient_backoff_seconds: int
    transient_jitter_seconds: int
    slot_detail_delay_min_seconds: int
    slot_detail_delay_max_seconds: int
    state_path: Path
    lock_path: Path
    curl_path: Path

    @classmethod
    def from_env(cls, curl_path: Path) -> "Config":
        defaults = parse_curl_defaults(curl_path)

        def required(name: str, fallback: str | None = None) -> str:
            value = os.getenv(name) or fallback
            if not value:
                raise ConfigError(f"Missing required config: {name}")
            return value

        def optional(name: str, fallback: str | None = None) -> str | None:
            value = os.getenv(name)
            return value if value not in (None, "") else fallback

        return cls(
            roxy_base_url=required("ROXY_BASE_URL", "http://10.244.226.217:50000").rstrip("/"),
            roxy_token=required("ROXY_TOKEN"),
            roxy_workspace_id=int(required("ROXY_WORKSPACE_ID", "52078")),
            roxy_dir_id=required("ROXY_DIR_ID", "65685c5955157a78491bc994791ed258"),
            roxy_window_name=required("ROXY_WINDOW_NAME", "vtnz"),
            cdp_host_override=optional("CDP_HOST_OVERRIDE"),
            telegram_bot_token=required("TELEGRAM_BOT_TOKEN"),
            telegram_chat_id=required("TELEGRAM_CHAT_ID"),
            nzta_page_url=required("NZTA_PAGE_URL", NZTA_PAGE_URL),
            nzta_api_base=required("NZTA_API_BASE", NZTA_API_BASE).rstrip("/"),
            nzta_api_key=required("NZTA_API_KEY", defaults.api_key),
            nzta_api_version=required("NZTA_API_VERSION", defaults.api_version or "1.0"),
            nzta_class_code=required("NZTA_CLASS_CODE", defaults.class_code or "Class1F"),
            nzta_test_type=int(required("NZTA_TEST_TYPE", str(defaults.test_type or 31))),
            nzta_location_id=required("NZTA_LOCATION_ID", defaults.location_id),
            nzta_site_id=required("NZTA_SITE_ID", defaults.site_id),
            target_date_from=required("NZTA_TARGET_DATE_FROM", defaults.date_from or "01/07/2026"),
            target_date_to=required("NZTA_TARGET_DATE_TO", defaults.date_to or "31/07/2026"),
            recaptcha_site_key=required("RECAPTCHA_SITE_KEY", defaults.recaptcha_site_key),
            recaptcha_action=required("RECAPTCHA_ACTION", "TestDater"),
            recaptcha_slot_action=required("RECAPTCHA_SLOT_ACTION", "TestSlot"),
            recaptcha_login_action=required("RECAPTCHA_LOGIN_ACTION", "DriverLicenceLoginDetails"),
            nzta_driver_licence_number=optional("NZTA_DRIVER_LICENCE_NUMBER"),
            nzta_driver_licence_version=optional("NZTA_DRIVER_LICENCE_VERSION"),
            nzta_last_name=optional("NZTA_LAST_NAME"),
            nzta_date_of_birth=normalize_nzta_date(optional("NZTA_DATE_OF_BIRTH")),
            nzta_extract_is_opted_out=parse_bool(required("NZTA_EXTRACT_IS_OPTED_OUT", "false")),
            poll_interval_seconds=int(required("NZTA_POLL_INTERVAL_SECONDS", "900")),
            jitter_seconds=int(required("NZTA_JITTER_SECONDS", "180")),
            transient_backoff_seconds=int(required("NZTA_TRANSIENT_BACKOFF_SECONDS", "1800")),
            transient_jitter_seconds=int(required("NZTA_TRANSIENT_JITTER_SECONDS", "600")),
            slot_detail_delay_min_seconds=int(required("NZTA_SLOT_DETAIL_DELAY_MIN_SECONDS", "2")),
            slot_detail_delay_max_seconds=int(required("NZTA_SLOT_DETAIL_DELAY_MAX_SECONDS", "6")),
            state_path=Path(required("STATE_PATH", DEFAULT_STATE_PATH)),
            lock_path=Path(required("LOCK_PATH", DEFAULT_LOCK_PATH)),
            curl_path=curl_path,
        )

    @property
    def availability_endpoint(self) -> str:
        return f"{self.nzta_api_base}/PracticalTests/Slots/Availability/{self.nzta_class_code}"

    @property
    def slots_endpoint(self) -> str:
        return f"{self.nzta_api_base}/PracticalTests/Slots/{self.nzta_class_code}"

    @property
    def authentication_endpoint(self) -> str:
        return f"{self.nzta_api_base}/Authentication"

    @property
    def has_nzta_credentials(self) -> bool:
        return all(
            [
                self.nzta_driver_licence_number,
                self.nzta_driver_licence_version,
                self.nzta_last_name,
                self.nzta_date_of_birth,
            ]
        )


@dataclass(frozen=True)
class Slot:
    date: str
    time: str | None
    site_id: str
    site_name: str | None = None
    slot_id: str | None = None
    source: str = "nzta"

    @property
    def key(self) -> str:
        identity = self.slot_id or self.time or "date"
        return f"{self.site_id}|{self.date}|{identity}"

    @property
    def sort_key(self) -> tuple[datetime, str]:
        return parse_nz_date(self.date), self.time or ""


def parse_curl_defaults(path: Path) -> CurlDefaults:
    if not path.exists():
        return CurlDefaults()

    text = path.read_text(errors="ignore")
    api_key = first_match(r"-H 'api-key:\s*([^']+)'", text)
    api_version = first_match(r"-H 'api-version:\s*([^']+)'", text)
    recaptcha_site_key = first_match(r"[?&]k=([A-Za-z0-9_-]{30,})", text)

    availability_payloads: list[tuple[str, dict[str, Any]]] = []
    for match in re.finditer(
        r"curl 'https://transact\.nzta\.govt\.nz/dlv2/api/([^']+)'([\s\S]*?)(?=\ncurl '|\Z)",
        text,
    ):
        endpoint = match.group(1)
        block = match.group(2)
        body = first_match(r"--data-raw '(\{[\s\S]*?\})'", block)
        if not body:
            continue
        try:
            payload = json.loads(body)
        except json.JSONDecodeError:
            continue
        if "PracticalTests/Slots/Availability/" in endpoint:
            availability_payloads.append((endpoint, payload))

    chosen_endpoint: str | None = None
    chosen_payload: dict[str, Any] = {}
    for endpoint, payload in availability_payloads:
        if str(payload.get("dateFrom", "")).endswith("/2026") and "/07/" in str(payload.get("dateFrom", "")):
            chosen_endpoint, chosen_payload = endpoint, payload
            break
    if not chosen_payload and availability_payloads:
        chosen_endpoint, chosen_payload = availability_payloads[0]

    class_code = None
    if chosen_endpoint:
        class_code = chosen_endpoint.rsplit("/", 1)[-1]

    return CurlDefaults(
        api_key=api_key,
        api_version=api_version,
        recaptcha_site_key=recaptcha_site_key,
        class_code=class_code,
        test_type=int(chosen_payload["testType"]) if "testType" in chosen_payload else None,
        date_from=chosen_payload.get("dateFrom"),
        date_to=chosen_payload.get("dateTo"),
        location_id=chosen_payload.get("locationId"),
        site_id=chosen_payload.get("siteId"),
    )


def first_match(pattern: str, text: str) -> str | None:
    match = re.search(pattern, text)
    return match.group(1) if match else None


def normalize_nzta_date(value: str | None) -> str | None:
    if not value:
        return None
    normalized = value.strip().replace("-", "/")
    try:
        return datetime.strptime(normalized, "%d/%m/%Y").strftime("%d/%m/%Y")
    except ValueError as exc:
        raise ConfigError("NZTA_DATE_OF_BIRTH must use dd-mm-yyyy or dd/mm/yyyy format.") from exc


def parse_bool(value: str) -> bool:
    return value.strip().lower() in {"1", "true", "yes", "y", "on"}


class StateStore:
    def __init__(self, path: Path):
        self.path = path
        self.data = self._load()

    def _load(self) -> dict[str, Any]:
        if not self.path.exists():
            return {"notified": [], "manual_action_notified": False}
        try:
            data = json.loads(self.path.read_text())
        except (json.JSONDecodeError, OSError):
            return {"notified": [], "manual_action_notified": False}
        data.setdefault("notified", [])
        data.setdefault("manual_action_notified", False)
        return data

    def save(self) -> None:
        self.path.write_text(json.dumps(self.data, indent=2, sort_keys=True) + "\n")

    def new_slots(self, slots: list[Slot]) -> list[Slot]:
        notified = set(self.data.get("notified", []))
        return [slot for slot in slots if slot.key not in notified]

    def mark_slots(self, slots: list[Slot]) -> None:
        notified = set(self.data.get("notified", []))
        notified.update(slot.key for slot in slots)
        self.data["notified"] = sorted(notified)
        self.save()

    def should_notify_manual_action(self) -> bool:
        return not bool(self.data.get("manual_action_notified"))

    def mark_manual_action(self, value: bool) -> None:
        self.data["manual_action_notified"] = value
        self.save()


class SingleInstanceLock:
    def __init__(self, path: Path):
        self.path = path
        self.file: Any = None

    def __enter__(self) -> "SingleInstanceLock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.file = self.path.open("a+")
        try:
            fcntl.flock(self.file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ConfigError(f"Another watcher process already holds {self.path}.") from exc
        self.file.seek(0)
        self.file.truncate()
        self.file.write(f"{os.getpid()}\n")
        self.file.flush()
        return self

    def __exit__(self, *_args: Any) -> None:
        if not self.file:
            return
        try:
            fcntl.flock(self.file.fileno(), fcntl.LOCK_UN)
        finally:
            self.file.close()
            try:
                self.path.unlink()
            except FileNotFoundError:
                pass


class RoxyClient:
    def __init__(self, config: Config):
        self.config = config
        self.client = httpx.AsyncClient(
            base_url=config.roxy_base_url,
            headers={"token": config.roxy_token, "content-type": "application/json"},
            timeout=30,
        )

    async def close(self) -> None:
        await self.client.aclose()

    async def connection_info(self) -> dict[str, Any] | None:
        response = await self.client.get("/browser/connection_info", params={"dirIds": self.config.roxy_dir_id})
        data = checked_roxy_json(response)
        rows = data.get("data") or []
        for row in rows:
            if row.get("dirId") == self.config.roxy_dir_id or row.get("windowName") == self.config.roxy_window_name:
                return row
        return rows[0] if rows else None

    async def open_window(self) -> dict[str, Any]:
        payload = {
            "workspaceId": self.config.roxy_workspace_id,
            "dirId": self.config.roxy_dir_id,
            "args": ["--remote-allow-origins=*", "--remote-debugging-address=0.0.0.0"],
            "forceOpen": False,
            "headless": False,
        }
        response = await self.client.post("/browser/open", json=payload)
        data = checked_roxy_json(response)
        connection = data.get("data")
        if not isinstance(connection, dict) or not connection.get("ws"):
            raise RuntimeError("Roxy opened the window but did not return a CDP ws URL.")
        return connection

    async def ensure_connection(self) -> dict[str, Any]:
        connection = await self.connection_info()
        if connection and connection.get("ws"):
            return connection
        return await self.open_window()

    async def close_window(self) -> None:
        response = await self.client.post("/browser/close", json={"dirId": self.config.roxy_dir_id})
        checked_roxy_json(response)


def checked_roxy_json(response: httpx.Response) -> dict[str, Any]:
    response.raise_for_status()
    data = response.json()
    if data.get("code") != 0:
        raise RuntimeError(f"Roxy API error: code={data.get('code')} msg={data.get('msg')}")
    return data


def rewrite_cdp_ws_url(ws_url: str, roxy_base_url: str, override_host: str | None) -> str:
    parsed = urlparse(ws_url)
    host = parsed.hostname
    if host not in {"127.0.0.1", "localhost", "::1"}:
        return ws_url

    replacement = override_host or urlparse(roxy_base_url).hostname
    if not replacement:
        return ws_url

    netloc = replacement
    if parsed.port:
        netloc = f"{replacement}:{parsed.port}"
    return urlunparse(parsed._replace(netloc=netloc))


async def cdp_is_reachable(ws_url: str) -> bool:
    parsed = urlparse(ws_url)
    if not parsed.hostname or not parsed.port:
        return False
    version_url = urlunparse(("http", f"{parsed.hostname}:{parsed.port}", "/json/version", "", "", ""))
    try:
        async with httpx.AsyncClient(timeout=5) as client:
            response = await client.get(version_url)
            return response.status_code == 200
    except httpx.HTTPError:
        return False


async def send_telegram(config: Config, text: str) -> None:
    url = f"https://api.telegram.org/bot{config.telegram_bot_token}/sendMessage"
    payload = {
        "chat_id": config.telegram_chat_id,
        "text": text,
        "disable_web_page_preview": True,
    }
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.post(url, json=payload)
            response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        raise RuntimeError(f"Telegram send failed with HTTP {exc.response.status_code}.") from None
    except httpx.HTTPError:
        raise RuntimeError("Telegram send failed.") from None


async def connect_roxy_browser(config: Config) -> tuple[Browser, Page]:
    roxy = RoxyClient(config)
    try:
        connection = await roxy.ensure_connection()
        ws_url = rewrite_cdp_ws_url(connection["ws"], config.roxy_base_url, config.cdp_host_override)
        if not await cdp_is_reachable(ws_url):
            log_line("CDP endpoint is not reachable; reopening Roxy window with external debugging enabled.", error=True)
            await roxy.close_window()
            await asyncio.sleep(2)
            connection = await roxy.open_window()
            ws_url = rewrite_cdp_ws_url(connection["ws"], config.roxy_base_url, config.cdp_host_override)
            if not await cdp_is_reachable(ws_url):
                raise RuntimeError(
                    "CDP endpoint is still unreachable. Run this script on the Roxy host, "
                    "or make the returned Chrome debugging port reachable from this machine."
                )
    finally:
        await roxy.close()

    playwright = await async_playwright().start()
    try:
        browser = await playwright.chromium.connect_over_cdp(ws_url)
    except Exception:
        await playwright.stop()
        raise
    setattr(browser, "_nzta_playwright", playwright)
    page = await ensure_nzta_page(browser, config)
    return browser, page


async def close_browser_connection(browser: Browser) -> None:
    playwright = getattr(browser, "_nzta_playwright", None)
    try:
        await browser.close()
    finally:
        if playwright:
            await playwright.stop()


async def ensure_nzta_page(browser: Browser, config: Config) -> Page:
    for context in browser.contexts:
        for page in context.pages:
            if page.url.startswith(config.nzta_page_url) or page.url.startswith("https://transact.nzta.govt.nz/dlv2"):
                await page.bring_to_front()
                return page

    context = browser.contexts[0] if browser.contexts else await browser.new_context()
    page = await context.new_page()
    await page.goto(config.nzta_page_url, wait_until="domcontentloaded", timeout=60_000)
    return page


async def get_recaptcha_token(page: Page, site_key: str, action: str) -> str:
    token = await page.evaluate(
        """
        async ({ siteKey, action }) => {
          const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
          for (let i = 0; i < 80; i++) {
            const grecaptcha = window.grecaptcha &&
              (window.grecaptcha.enterprise || window.grecaptcha);
            if (grecaptcha && typeof grecaptcha.execute === "function") {
              await new Promise((resolve) => {
                if (typeof grecaptcha.ready === "function") {
                  grecaptcha.ready(resolve);
                } else {
                  resolve();
                }
              });
              return await grecaptcha.execute(siteKey, { action });
            }
            await sleep(250);
          }
          throw new Error("grecaptcha is not available on the NZTA page");
        }
        """,
        {"siteKey": site_key, "action": action},
    )
    if not isinstance(token, str) or not token:
        raise ManualActionRequired("Could not obtain a reCAPTCHA token in the Roxy browser.")
    return token


async def nzta_post(
    page: Page,
    config: Config,
    endpoint: str,
    payload: dict[str, Any],
    recaptcha_action: str | None = None,
) -> dict[str, Any]:
    token = await get_recaptcha_token(page, config.recaptcha_site_key, recaptcha_action or config.recaptcha_action)
    request_payload = {**payload, "recaptchaToken": token}
    result = await page.evaluate(
        """
        async ({ endpoint, payload, apiKey, apiVersion, correlationId }) => {
          const response = await fetch(endpoint, {
            method: "POST",
            credentials: "include",
            headers: {
              "accept": "*/*",
              "api-key": apiKey,
              "api-version": apiVersion,
              "content-type": "application/json; charset=utf-8",
              "x-correlation-id": correlationId
            },
            body: JSON.stringify(payload)
          });
          const text = await response.text();
          let data = null;
          try {
            data = JSON.parse(text);
          } catch (_error) {}
          return {
            ok: response.ok,
            status: response.status,
            contentType: response.headers.get("content-type"),
            data,
            textPrefix: data ? "" : text.slice(0, 500)
          };
        }
        """,
        {
            "endpoint": endpoint,
            "payload": request_payload,
            "apiKey": config.nzta_api_key,
            "apiVersion": config.nzta_api_version,
            "correlationId": str(uuid.uuid4()),
        },
    )
    if not isinstance(result, dict):
        raise ManualActionRequired("NZTA returned an unexpected response.")
    response_warning = extract_nzta_page_warning(result.get("textPrefix") or "")
    if response_warning:
        log_line(f"NZTA response warning: {response_warning}", error=True)
        raise nzta_page_warning_exception(response_warning)
    if result.get("status") == 429:
        raise TransientNztaWarning("NZTA returned HTTP 429; backing off before the next poll.")
    if result.get("status") in {401, 403}:
        raise ManualActionRequired(
            f"NZTA requires manual attention, HTTP {result.get('status')}.",
            status=result.get("status"),
        )
    if not result.get("ok"):
        raise ManualActionRequired(f"NZTA request failed, HTTP {result.get('status')}.", status=result.get("status"))
    if result.get("data") is None:
        raise ManualActionRequired("NZTA returned non-JSON content. The browser session may need manual login.")
    return result["data"]


async def authenticate_nzta(page: Page, config: Config, debug: bool = False) -> dict[str, Any]:
    if not config.has_nzta_credentials:
        raise ManualActionRequired(
            "NZTA returned HTTP 401 and .env licence fields are not configured.",
            status=401,
        )

    log_line("attempting NZTA authentication using .env licence details")
    payload = {
        "driverLicenceNumber": config.nzta_driver_licence_number,
        "driverLicenceVersion": config.nzta_driver_licence_version,
        "lastName": config.nzta_last_name,
        "dateOfBirth": config.nzta_date_of_birth,
        "extractIsOptedOut": config.nzta_extract_is_opted_out,
    }
    data = await nzta_post(
        page,
        config,
        config.authentication_endpoint,
        payload,
        recaptcha_action=config.recaptcha_login_action,
    )
    if debug:
        log_line(f"Authentication response keys: {describe_json_shape(data)}")
    log_line("NZTA authentication request completed")
    return data


def extract_nzta_page_warning(text: str | None) -> str | None:
    if not text:
        return None
    normalized = " ".join(text.split())
    lowered = normalized.lower()
    if "web page timeout" in lowered and "page timed out" in lowered:
        return "Web page timeout: Sorry, the page timed out. You'll need to start again."
    if "page timed out" in lowered and "start again" in lowered:
        return "Web page timeout: Sorry, the page timed out. You'll need to start again."
    if all(part in lowered for part in ("something went wrong", "try again later")):
        return "We're sorry, something went wrong. Please try again later."
    for phrase in NZTA_WARNING_PHRASES:
        if phrase.lower() in lowered:
            return phrase
    return None


def is_recoverable_nzta_page_warning(warning: str | None) -> bool:
    if not warning:
        return False
    lowered = warning.lower()
    return any(part in lowered for part in RECOVERABLE_NZTA_WARNING_PARTS)


def is_transient_nzta_page_warning(warning: str | None) -> bool:
    if not warning:
        return False
    lowered = warning.lower()
    return "try again later" in lowered or "something went wrong" in lowered


def nzta_page_warning_exception(warning: str) -> RuntimeError:
    message = f"NZTA page warning visible: {warning}"
    if is_transient_nzta_page_warning(warning):
        return TransientNztaWarning(message)
    return ManualActionRequired(message)


async def get_nzta_page_warning(page: Page) -> str | None:
    try:
        body_text = await page.evaluate("() => document.body ? document.body.innerText : ''")
    except Exception:
        return None
    return extract_nzta_page_warning(body_text)


async def raise_if_nzta_page_warning(page: Page, context: str) -> None:
    warning = await get_nzta_page_warning(page)
    if warning:
        log_line(f"NZTA page warning visible during {context}: {warning}", error=True)
        raise nzta_page_warning_exception(warning)


async def click_nzta_start_again_control(page: Page, debug: bool = False) -> None:
    controls = [
        page.get_by_role("link", name=re.compile(r"return to online services|start again", re.I)),
        page.get_by_role("button", name=re.compile(r"return to online services|start again", re.I)),
        page.locator(
            "a:has-text('Return to online services'), "
            "button:has-text('Return to online services'), "
            "a:has-text('Start again'), "
            "button:has-text('Start again')"
        ),
    ]
    for control in controls:
        try:
            if await control.count() == 0:
                continue
            await control.first.click(timeout=5_000)
            try:
                await page.wait_for_load_state("domcontentloaded", timeout=10_000)
            except Exception:
                pass
            await page.wait_for_timeout(1_000)
            log_line("clicked NZTA start-again control after page warning")
            return
        except Exception as exc:
            if debug:
                log_line(f"NZTA start-again control click skipped: {exc}", error=True)


async def recover_nzta_page_warning(page: Page, config: Config, warning: str, debug: bool = False) -> None:
    if not is_recoverable_nzta_page_warning(warning):
        raise nzta_page_warning_exception(warning)

    log_line(f"attempting NZTA page recovery after warning: {warning}", error=True)
    await click_nzta_start_again_control(page, debug=debug)
    try:
        await submit_nzta_login_form(page, config, debug=debug)
        log_line("NZTA page recovery completed")
        return
    except ManualActionRequired as exc:
        if not is_recoverable_nzta_page_warning(str(exc)):
            raise
        log_line(f"NZTA page recovery retrying after clearing cookies: {exc}", error=True)

    await page.context.clear_cookies()
    await submit_nzta_login_form(page, config, debug=debug)
    log_line("NZTA page recovery completed after clearing cookies")


async def ensure_nzta_page_ready(page: Page, config: Config, debug: bool = False) -> None:
    if not page.url.startswith("https://transact.nzta.govt.nz/dlv2"):
        await page.goto(config.nzta_page_url, wait_until="domcontentloaded", timeout=60_000)

    warning = await get_nzta_page_warning(page)
    if not warning:
        return

    log_line(f"NZTA page warning visible during poll start: {warning}", error=True)
    await recover_nzta_page_warning(page, config, warning, debug=debug)


async def submit_nzta_login_form(page: Page, config: Config, debug: bool = False) -> None:
    if not config.has_nzta_credentials:
        raise ManualActionRequired(
            "NZTA returned HTTP 401 and .env licence fields are not configured.",
            status=401,
        )

    log_line("attempting NZTA login form using .env licence details")
    await page.goto(config.nzta_page_url, wait_until="domcontentloaded", timeout=60_000)
    await page.wait_for_timeout(1_000)
    await raise_if_nzta_page_warning(page, "login page load")

    get_started = page.get_by_role("button", name=re.compile(r"get started", re.I))
    if await get_started.count():
        try:
            await get_started.first.click(timeout=10_000)
            await page.wait_for_timeout(1_000)
        except Exception as exc:
            if debug:
                log_line(f"Get started click skipped: {exc}", error=True)
    await raise_if_nzta_page_warning(page, "login form load")

    await page.locator("#driverLicenceNumber").fill(config.nzta_driver_licence_number or "")
    await page.locator("#driverLicenceVersion").fill(config.nzta_driver_licence_version or "")
    await page.locator("#lastName").fill(config.nzta_last_name or "")
    await page.locator("#dateOfBirth").fill(config.nzta_date_of_birth or "")

    submit = page.locator('input[type="submit"][value="Login"], button:has-text("Login")')
    await submit.first.click(timeout=10_000)
    await page.wait_for_timeout(5_000)
    await raise_if_nzta_page_warning(page, "login form submit")

    if debug:
        still_on_login = await page.locator("#driverLicenceNumber").count() > 0
        alert_text = await page.evaluate(
            """
            () => Array.from(document.querySelectorAll('[role="alert"], .validation-summary-errors, .error, .field-validation-error'))
              .map((el) => el.innerText || el.textContent || '')
              .filter(Boolean)
              .join(' | ')
              .slice(0, 500)
            """
        )
        log_line(f"NZTA login form submitted; still_on_login={still_on_login}; messages={alert_text or 'none'}")


async def poll_nzta_slots(page: Page, config: Config, debug: bool = False) -> list[Slot]:
    await ensure_nzta_page_ready(page, config, debug=debug)
    login_retry_used = False

    async def post_with_one_login_retry(
        endpoint: str,
        payload: dict[str, Any],
        recaptcha_action: str,
    ) -> dict[str, Any]:
        nonlocal login_retry_used
        try:
            return await nzta_post(page, config, endpoint, payload, recaptcha_action=recaptcha_action)
        except ManualActionRequired as exc:
            if exc.status != 401 or login_retry_used:
                raise
            login_retry_used = True
            await submit_nzta_login_form(page, config, debug=debug)
            return await nzta_post(page, config, endpoint, payload, recaptcha_action=recaptcha_action)

    availability_payload = {
        "testType": config.nzta_test_type,
        "dateFrom": config.target_date_from,
        "dateTo": config.target_date_to,
        "locationId": config.nzta_location_id,
        "siteId": config.nzta_site_id,
    }
    availability = await post_with_one_login_retry(
        config.availability_endpoint,
        availability_payload,
        config.recaptcha_action,
    )
    dates = sorted(extract_target_dates(availability, config.target_date_from, config.target_date_to), key=parse_nz_date)
    slots: list[Slot] = []

    if debug:
        log_line(f"Availability response keys: {describe_json_shape(availability)}")
        log_line(f"Availability dates in target range: {dates}")

    for index, slot_date in enumerate(dates):
        details_payload = {
            "testType": config.nzta_test_type,
            "siteId": config.nzta_site_id,
            "slotDate": slot_date,
        }
        details = await post_with_one_login_retry(
            config.slots_endpoint,
            details_payload,
            config.recaptcha_slot_action,
        )
        detail_slots = normalize_slots(details, config, default_date=slot_date, source="slots")
        if detail_slots:
            slots.extend(detail_slots)
        elif debug:
            log_line(f"Availability listed {slot_date}, but the slots endpoint returned no session times.")
        if debug:
            log_line(f"Slot response {slot_date} keys: {describe_json_shape(details)}")
        if index < len(dates) - 1:
            delay = random.randint(
                min(config.slot_detail_delay_min_seconds, config.slot_detail_delay_max_seconds),
                max(config.slot_detail_delay_min_seconds, config.slot_detail_delay_max_seconds),
            )
            if delay > 0:
                if debug:
                    log_line(f"sleeping {delay}s before next slot detail request")
                await asyncio.sleep(delay)

    deduped = {slot.key: slot for slot in slots if in_date_range(slot.date, config.target_date_from, config.target_date_to)}
    return sorted(deduped.values(), key=lambda slot: slot.sort_key)


DATE_PATTERNS = [
    re.compile(r"\b([0-3]?\d/[01]?\d/\d{4})\b"),
    re.compile(r"\b(\d{4}-[01]\d-[0-3]\d)(?:[T\s][0-2]\d:[0-5]\d(?::[0-5]\d)?)?\b"),
]
ISO_TIME_PATTERN = re.compile(r"(?:T|\s)([0-2]\d:[0-5]\d)(?::[0-5]\d)?")
TIME_PATTERN = re.compile(
    r"(?<![:\d])(?:[01]?\d|2[0-3])[:.][0-5]\d(?![:\d])(?:\s?(?:am|pm|AM|PM))?\b"
    r"|\b(?:[1-9]|1[0-2])\s?(?:am|pm|AM|PM)\b"
)
DATE_KEY_PARTS = ("date", "day")
TIME_KEY_PARTS = ("time", "start", "end")


def extract_target_dates(value: Any, date_from: str, date_to: str) -> set[str]:
    dates: set[str] = set()
    for text in walk_strings(value):
        date = extract_date(text)
        if date and in_date_range(date, date_from, date_to):
            dates.add(date)
    return dates


def normalize_slots(value: Any, config: Config, default_date: str | None = None, source: str = "nzta") -> list[Slot]:
    slots: list[Slot] = []

    def walk(node: Any) -> None:
        if isinstance(node, list):
            for item in node:
                walk(item)
            return
        if not isinstance(node, dict):
            return

        if dict_explicitly_unavailable(node):
            for child in node.values():
                walk(child)
            return

        date = find_value_by_key(node, DATE_KEY_PARTS, extract_date) or default_date
        time = find_time_in_node(node)
        slot_id = find_slot_id(node)
        site_name = find_named_field(node, ("siteName", "locationName", "name"))
        site_id = find_named_field(node, ("siteId",)) or config.nzta_site_id

        has_slot_signal = any(
            str(key).lower() in {"available", "isavailable", "hasavailability", "capacity"}
            for key in node.keys()
        )
        if date and in_date_range(date, config.target_date_from, config.target_date_to) and (time or has_slot_signal):
            slots.append(Slot(date=date, time=time, site_id=site_id, site_name=site_name, slot_id=slot_id, source=source))

        for child in node.values():
            walk(child)

    walk(value)
    return slots


def dict_explicitly_unavailable(node: dict[str, Any]) -> bool:
    for key, value in node.items():
        lowered = str(key).lower()
        if lowered in {"available", "isavailable", "hasavailability"} and value is False:
            return True
        if lowered in {"fullybooked", "isfullybooked", "disabled"} and value is True:
            return True
    return False


def find_value_by_key(node: dict[str, Any], key_parts: tuple[str, ...], converter: Any) -> str | None:
    lowered_parts = tuple(part.lower() for part in key_parts)
    for key, value in node.items():
        key_lower = str(key).lower()
        if any(part in key_lower for part in lowered_parts):
            converted = converter(value)
            if converted:
                return converted
    for value in node.values():
        converted = converter(value)
        if converted:
            return converted
    return None


def find_time_in_node(node: dict[str, Any]) -> str | None:
    for key in ("startDateTime", "startTime", "displayTime", "time"):
        if key in node:
            converted = extract_time(node[key])
            if converted:
                return converted
    for key, value in node.items():
        key_lower = str(key).lower()
        if any(part in key_lower for part in TIME_KEY_PARTS):
            converted = extract_time(value)
            if converted:
                return converted
    for key, value in node.items():
        key_lower = str(key).lower()
        if any(part in key_lower for part in DATE_KEY_PARTS):
            continue
        converted = extract_time(value)
        if converted:
            return converted
    return None


def find_named_field(node: dict[str, Any], names: tuple[str, ...]) -> str | None:
    lowered = {name.lower() for name in names}
    for key, value in node.items():
        if str(key).lower() in lowered and value not in (None, ""):
            return str(value)
    return None


def find_slot_id(node: dict[str, Any]) -> str | None:
    exact_names = {"slotid", "appointmentid", "bookingid", "id"}
    excluded = ("site", "location", "date", "time")
    for key, value in node.items():
        key_lower = str(key).lower()
        if key_lower in exact_names or (key_lower.endswith("id") and not any(part in key_lower for part in excluded)):
            if value not in (None, ""):
                return str(value)
    return None


def walk_strings(value: Any) -> list[str]:
    found: list[str] = []
    if isinstance(value, str):
        found.append(value)
    elif isinstance(value, dict):
        for key, child in value.items():
            found.extend(walk_strings(key))
            found.extend(walk_strings(child))
    elif isinstance(value, list):
        for child in value:
            found.extend(walk_strings(child))
    return found


def extract_date(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    for pattern in DATE_PATTERNS:
        match = pattern.search(value)
        if not match:
            continue
        raw = match.group(1)
        if "-" in raw:
            parsed = datetime.strptime(raw, "%Y-%m-%d")
        else:
            parsed = parse_nz_date(raw)
        return parsed.strftime("%d/%m/%Y")
    return None


def extract_time(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    iso_match = ISO_TIME_PATTERN.search(value)
    if iso_match:
        return iso_match.group(1)
    match = TIME_PATTERN.search(value)
    if not match:
        return None
    return match.group(0).replace(".", ":").upper()


def parse_nz_date(value: str) -> datetime:
    return datetime.strptime(value, "%d/%m/%Y")


def in_date_range(date: str, date_from: str, date_to: str) -> bool:
    parsed = parse_nz_date(date)
    return parse_nz_date(date_from) <= parsed <= parse_nz_date(date_to)


def describe_json_shape(value: Any) -> str:
    if isinstance(value, dict):
        return "dict(" + ",".join(str(key) for key in list(value.keys())[:12]) + ")"
    if isinstance(value, list):
        return f"list(len={len(value)})"
    return type(value).__name__


def log_line(message: str, *, error: bool = False) -> None:
    stream = sys.stderr if error else sys.stdout
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{timestamp}] {message}", file=stream, flush=True)


def summarize_slots_for_log(slots: list[Slot]) -> str:
    if not slots:
        return "dates=none"
    grouped: dict[str, int] = {}
    for slot in slots:
        grouped[slot.date] = grouped.get(slot.date, 0) + 1
    parts = [f"{date}({grouped[date]})" for date in sorted(grouped, key=parse_nz_date)]
    if len(parts) > 8:
        parts = parts[:8] + [f"...+{len(parts) - 8} dates"]
    return "dates=" + ", ".join(parts)


def format_slot_message(slots: list[Slot], config: Config) -> str:
    lines = [
        "NZTA practical test slots found",
        f"Class: {config.nzta_class_code}",
        f"Site ID: {config.nzta_site_id}",
        "",
    ]
    for slot in slots:
        site = f" ({slot.site_name})" if slot.site_name else ""
        when = slot.date if not slot.time else f"{slot.date} {slot.time}"
        lines.append(f"- {when}{site}")
    lines.extend(["", config.nzta_page_url])
    return "\n".join(lines)


def format_debug_slots(slots: list[Slot], config: Config, title: str) -> str:
    lines = [
        title,
        f"Class: {config.nzta_class_code}",
        f"Site ID: {config.nzta_site_id}",
        f"Date range: {config.target_date_from} - {config.target_date_to}",
        "",
    ]
    if not slots:
        lines.append("No available slots found in this range.")
        return "\n".join(lines)

    grouped: dict[str, set[str]] = {}
    for slot in slots:
        grouped.setdefault(slot.date, set()).add(slot.time or "(date available; no session times returned)")

    for date in sorted(grouped, key=parse_nz_date):
        lines.append(date)
        for time in sorted(grouped[date]):
            lines.append(f"  - {time}")
    return "\n".join(lines)


async def run_debug_august(config: Config) -> list[Slot]:
    august_config = replace(config, target_date_from="01/08/2026", target_date_to="31/08/2026")
    browser: Browser | None = None
    try:
        browser, page = await connect_roxy_browser(august_config)
        await page.goto(august_config.nzta_page_url, wait_until="domcontentloaded", timeout=60_000)
        await page.wait_for_timeout(2_000)
        slots = await poll_nzta_slots(page, august_config, debug=True)
        print(format_debug_slots(slots, august_config, "August 2026 available NZTA slots"), flush=True)
        return slots
    except ManualActionRequired as exc:
        log_line(f"August debug failed: {exc}", error=True)
        log_line(
            "Open the Roxy vtnz window, refresh the NZTA page, complete any login/CAPTCHA step, then run -debug_aug again.",
            error=True,
        )
        return []
    except TransientNztaWarning as exc:
        log_line(f"August debug paused by NZTA page warning: {exc}", error=True)
        return []
    finally:
        if browser:
            await close_browser_connection(browser)


async def poll_and_notify(
    page: Page,
    config: Config,
    state: StateStore,
    debug: bool = False,
    dry_run: bool = False,
    propagate_transient: bool = False,
) -> list[Slot]:
    started_at = datetime.now()
    log_line(
        "poll start "
        f"range={config.target_date_from}-{config.target_date_to} "
        f"class={config.nzta_class_code} site={config.nzta_site_id}"
    )
    try:
        slots = await poll_nzta_slots(page, config, debug=debug)
        state.mark_manual_action(False)
        new_slots = state.new_slots(slots)
        elapsed = (datetime.now() - started_at).total_seconds()
        log_line(
            "poll complete "
            f"slots={len(slots)} new={len(new_slots)} elapsed={elapsed:.1f}s "
            f"{summarize_slots_for_log(slots)}"
        )
        if debug:
            log_line(f"debug total target slots={len(slots)} new slots={len(new_slots)}")
        if new_slots:
            message = format_slot_message(new_slots, config)
            if dry_run:
                print(message, flush=True)
                log_line(f"dry-run notification generated new_slots={len(new_slots)}")
            else:
                await send_telegram(config, message)
                log_line(f"telegram notification sent new_slots={len(new_slots)}")
            state.mark_slots(new_slots)
        return slots
    except TransientNztaWarning as exc:
        elapsed = (datetime.now() - started_at).total_seconds()
        log_line(f"poll paused by NZTA page warning: {exc} elapsed={elapsed:.1f}s", error=True)
        state.mark_manual_action(False)
        if propagate_transient:
            raise
        return []
    except ManualActionRequired as exc:
        log_line(f"poll needs manual action: {exc}", error=True)
        if state.should_notify_manual_action():
            message = (
                "NZTA watcher needs manual action in the Roxy vtnz window.\n"
                f"Reason: {exc}\n"
                f"{config.nzta_page_url}"
            )
            if dry_run:
                print(message, flush=True)
                log_line("dry-run manual-action notification generated")
            else:
                await send_telegram(config, message)
                log_line("manual-action telegram notification sent")
            state.mark_manual_action(True)
        raise


async def run_once(config: Config, debug: bool = False, dry_run: bool = False) -> list[Slot]:
    state = StateStore(config.state_path)
    browser: Browser | None = None
    try:
        browser, page = await connect_roxy_browser(config)
        return await poll_and_notify(page, config, state, debug=debug, dry_run=dry_run)
    finally:
        if browser:
            await close_browser_connection(browser)


def next_delay(base_seconds: int, jitter_seconds: int) -> int:
    return base_seconds + random.randint(0, max(jitter_seconds, 0))


async def run_loop(config: Config, debug: bool = False, dry_run: bool = False) -> None:
    state = StateStore(config.state_path)
    browser: Browser | None = None
    page: Page | None = None
    log_line(
        "watcher started "
        f"range={config.target_date_from}-{config.target_date_to} "
        f"interval={config.poll_interval_seconds}s jitter={config.jitter_seconds}s "
        f"transient_backoff={config.transient_backoff_seconds}s+{config.transient_jitter_seconds}s"
    )
    while True:
        delay = next_delay(config.poll_interval_seconds, config.jitter_seconds)
        try:
            if browser is None or page is None or page.is_closed():
                log_line("connecting to Roxy browser")
                browser, page = await connect_roxy_browser(config)
                log_line("connected to Roxy browser")
            await poll_and_notify(
                page,
                config,
                state,
                debug=debug,
                dry_run=dry_run,
                propagate_transient=True,
            )
        except TransientNztaWarning as exc:
            delay = next_delay(config.transient_backoff_seconds, config.transient_jitter_seconds)
            log_line(f"transient NZTA warning; backing off {delay}s: {exc}", error=True)
        except ManualActionRequired as exc:
            log_line(f"manual action required: {exc}", error=True)
        except Exception as exc:
            log_line(f"polling failed: {exc}", error=True)
            if browser:
                await close_browser_connection(browser)
            browser = None
            page = None
        log_line(f"sleeping {delay}s before next poll")
        await asyncio.sleep(delay)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Watch NZTA practical test slots and notify Telegram.")
    parser.add_argument("--curl-path", default=DEFAULT_CURL_PATH, help="Path to the captured cURL.txt file.")
    parser.add_argument("--once", action="store_true", help="Run one polling cycle and exit.")
    parser.add_argument("--debug", action="store_true", help="Print sanitized debug information.")
    parser.add_argument(
        "--debug-aug",
        "--debug_aug",
        "-debug_aug",
        action="store_true",
        help="Fetch August 2026 availability and print all available dates/times without Telegram.",
    )
    parser.add_argument("--dry-run", action="store_true", help="Print notifications instead of sending Telegram messages.")
    parser.add_argument("--test-telegram", action="store_true", help="Send a Telegram test message and exit.")
    parser.add_argument("--reset-state", action="store_true", help="Delete the local notification state and exit.")
    return parser


async def async_main() -> int:
    load_dotenv()
    parser = build_parser()
    args = parser.parse_args()
    config = Config.from_env(Path(args.curl_path))

    if args.reset_state:
        config.state_path.unlink(missing_ok=True)
        print(f"Deleted {config.state_path}", flush=True)
        return 0

    if args.test_telegram:
        await send_telegram(config, "NZTA watcher Telegram test message.")
        print("Telegram test message sent.", flush=True)
        return 0

    if args.debug_aug:
        await run_debug_august(config)
        return 0

    if args.once:
        try:
            await run_once(config, debug=args.debug, dry_run=args.dry_run)
            return 0
        except ManualActionRequired as exc:
            log_line(f"manual action required: {exc}", error=True)
            return 2

    with SingleInstanceLock(config.lock_path):
        await run_loop(config, debug=args.debug, dry_run=args.dry_run)
    return 0


def main() -> None:
    try:
        raise SystemExit(asyncio.run(async_main()))
    except ConfigError as exc:
        print(f"Config error: {exc}", file=sys.stderr, flush=True)
        raise SystemExit(2)


if __name__ == "__main__":
    main()
