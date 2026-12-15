"""Async API client for mobilelk.oko-nn.ru."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from urllib.parse import unquote_plus

import aiohttp
from yarl import URL

from .const import BASE_URL, METER_TYPE_GVS, METER_TYPE_OTOP, WEB_BASE_URL
from .exceptions import TeploenergoAuthError, TeploenergoConnectionError

_LOGGER = logging.getLogger(__name__)

_HEADERS = {
    "User-Agent": "okhttp/4.9.0",
    "Accept-Encoding": "gzip",
}


@dataclass
class AccountInfo:
    ls: str
    account_id: str
    address: str
    owner: str
    debt: float
    postal_index: str


@dataclass
class AccrualRecord:
    period: str
    period_time: int
    balance: float
    sum_tariff: float
    sum_recalculation: float
    sum_fine: float
    sum_itog: float
    sum_pay: float


@dataclass
class MeterInfo:
    uid: str
    meter_id: int
    number: str
    meter_type: str  # "otop" or "gvs"
    type_label: str  # human-readable e.g. "ИТП Отопление"
    a_type: str  # "Отопление" / "ГВС"
    value1: float
    value2: float | None
    measure_date: str
    verify_date: str
    verify_datetime: int


class TeploenergoApi:
    def __init__(self, login: str, password: str) -> None:
        self._login = login
        self._password = password
        self._sessid: str = ""
        self._phpsessid: str = ""
        self._session: aiohttp.ClientSession | None = None
        self._auth_lock = asyncio.Lock()
        self._accruals_ls_broken_warned = False

    # ── Session management ────────────────────────────────────────────────────

    def _ensure_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            connector = aiohttp.TCPConnector(ssl=False)
            self._session = aiohttp.ClientSession(
                headers=_HEADERS,
                cookie_jar=aiohttp.CookieJar(),
                connector=connector,
            )
        return self._session

    def _extract_phpsessid(self, resp: aiohttp.ClientResponse | None = None) -> str:
        """Return PHPSESSID from a response or the mobilelk cookie jar."""
        if resp is not None:
            resp_cookies = getattr(resp, "cookies", None)
            if isinstance(resp_cookies, Mapping) and "PHPSESSID" in resp_cookies:
                morsel = resp_cookies["PHPSESSID"]
                return getattr(morsel, "value", str(morsel))

        if self._session is not None and hasattr(self._session, "cookie_jar"):
            jar_cookies = self._session.cookie_jar.filter_cookies(URL(BASE_URL))
            if isinstance(jar_cookies, Mapping) and "PHPSESSID" in jar_cookies:
                morsel = jar_cookies["PHPSESSID"]
                return getattr(morsel, "value", str(morsel))

        return self._phpsessid

    async def authenticate(self) -> None:
        async with self._auth_lock:
            session = self._ensure_session()
            # Clear stale cookies (including any guest PHPSESSID from zhitel.oko-nn.ru).
            cookie_jar = getattr(session, "cookie_jar", None)
            if cookie_jar is not None and hasattr(cookie_jar, "clear"):
                cookie_jar.clear()
            try:
                async with session.post(
                    f"{BASE_URL}/users/auth/",
                    data={"LOGIN": self._login, "PASSWORD": self._password},
                ) as resp:
                    data = await self._parse_json(resp)
            except aiohttp.ClientError as exc:
                raise TeploenergoConnectionError(str(exc)) from exc

            if not data.get("Status"):
                raise TeploenergoAuthError(data.get("Text") or "auth_failed")

            self._sessid = data["Result"]
            self._phpsessid = self._extract_phpsessid(resp) or self._phpsessid
            _LOGGER.debug("Authenticated, sessid=%s…", self._sessid[:8])

    @property
    def is_authenticated(self) -> bool:
        return bool(self._sessid)

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()

    # ── Low-level request ─────────────────────────────────────────────────────

    @staticmethod
    async def _parse_json(resp: aiohttp.ClientResponse) -> dict:
        """Decode a JSON body.

        Bitrix serves JSON as text/html; on PHP fatals it answers an HTML error
        page instead. Raise a clean error instead of a raw JSONDecodeError.
        """
        try:
            return await resp.json(content_type=None)
        except ValueError as exc:  # json.JSONDecodeError / UnicodeDecodeError
            body = await resp.text(errors="replace")
            raise TeploenergoConnectionError(
                f"HTTP {resp.status}: non-JSON response: {body[:200]!r}"
            ) from exc

    async def _get(self, path: str, params: dict | None = None, *, _retried: bool = False):
        session = self._ensure_session()
        full_params = {"sessid": self._sessid, **(params or {})}
        try:
            async with session.get(f"{BASE_URL}{path}", params=full_params) as resp:
                data = await self._parse_json(resp)
        except aiohttp.ClientError as exc:
            raise TeploenergoConnectionError(str(exc)) from exc

        if not data.get("Status"):
            text = data.get("Text", "")
            if text == "SESSION_EXPIRED" and not _retried:
                _LOGGER.debug("Session expired, re-authenticating")
                self._sessid = ""
                self._phpsessid = ""
                await self.authenticate()
                return await self._get(path, params, _retried=True)
            if text == "SESSION_EXPIRED":
                raise TeploenergoAuthError("Session expired after re-auth")
            raise TeploenergoConnectionError(f"{path}: {text}")

        return data["Result"]

    # ── Public API ────────────────────────────────────────────────────────────

    async def get_accounts(self) -> list[AccountInfo]:
        raw: list[dict] = await self._get("/bills/list/")
        result = []
        for item in raw:
            result.append(
                AccountInfo(
                    ls=str(item.get("number") or item.get("UF_LS", "")),
                    account_id=str(item.get("ID", "")),
                    address=item.get("address", ""),
                    owner=unquote_plus(item.get("owner", "")),
                    debt=float(item.get("debt") or 0),
                    postal_index=str(item.get("postalIndex", "")),
                )
            )
        return result

    async def get_debt(self, ls: str) -> float:
        raw = await self._get("/bills/getDebt/", {"ls": ls})
        return float(raw) if raw else 0.0

    async def get_accruals(self, ls: str) -> list[AccrualRecord]:
        try:
            raw: list[dict] = await self._get("/accruals/listSixMonth/", {"ls": ls})
        except TeploenergoConnectionError as exc:
            # Since ~Nov 2026 oko-nn.ru fatals (HTTP 500, PHP "Class not found"
            # in AccrualController) on a non-empty ls. The Android app always
            # sends ls="" and gets the default account — do the same as a
            # fallback, so single-account setups keep working.
            if not ls:
                raise
            if not self._accruals_ls_broken_warned:
                _LOGGER.warning(
                    "Accruals request with ls=%s failed (%s); "
                    'retrying with ls="" (default account) — the per-account '
                    "accruals path is broken server-side on oko-nn.ru",
                    ls,
                    exc,
                )
                self._accruals_ls_broken_warned = True
            raw = await self._get("/accruals/listSixMonth/", {"ls": ""})
        return [
            AccrualRecord(
                period=item.get("period", ""),
                period_time=item.get("periodTime", 0),
                balance=float(item.get("balance") or 0),
                sum_tariff=float(item.get("sumTariff") or 0),
                sum_recalculation=float(item.get("sumRecalculation") or 0),
                sum_fine=float(item.get("sumFine") or 0),
                sum_itog=float(item.get("sumItog") or 0),
                sum_pay=float(item.get("sumPay") or 0),
            )
            for item in raw
        ]

    async def send_meter_reading(self, ls: str, meter_id: int, value: float) -> None:
        """Submit a meter reading. sessid goes in POST body per Bitrix convention."""
        session = self._ensure_session()
        body = {
            "sessid": self._sessid,
            "meterId": str(meter_id),
            "value": str(value),
            "ls": ls,
        }
        try:
            async with session.post(
                f"{BASE_URL}/apartmentPu/sendPuValue/",
                data=body,
            ) as resp:
                data = await self._parse_json(resp)
        except aiohttp.ClientError as exc:
            raise TeploenergoConnectionError(str(exc)) from exc

        if not data.get("Status"):
            text = data.get("Text", "")
            if text == "SESSION_EXPIRED":
                await self.authenticate()
                await self.send_meter_reading(ls, meter_id, value)
                return
            raise TeploenergoConnectionError(f"sendPuValue: {text}")

        _LOGGER.debug("Reading submitted: meterId=%s value=%s", meter_id, value)

    async def download_bill(self, ls: str, *, _retried: bool = False) -> bytes:
        """Download the current bill PDF via zhitel.oko-nn.ru using shared PHPSESSID."""
        session = self._ensure_session()
        if not self._sessid or not self._extract_phpsessid():
            await self.authenticate()

        phpsessid = self._extract_phpsessid()
        # Pass PHPSESSID explicitly because CookieJar scopes it to mobilelk.oko-nn.ru.
        headers = {"Cookie": f"PHPSESSID={phpsessid}"} if phpsessid else {}
        invoice_url = f"{WEB_BASE_URL}/invoice/"

        try:
            async with session.post(
                invoice_url,
                params={"LIC": ls, "action": "getImg", "sessid": self._sessid},
                headers=headers,
                allow_redirects=False,
            ) as resp:
                if resp.status in (301, 302, 303, 307, 308):
                    if not _retried:
                        self._sessid = ""
                        self._phpsessid = ""
                        await self.authenticate()
                        return await self.download_bill(ls, _retried=True)
                    raise TeploenergoAuthError("Session expired while downloading bill")
                if resp.status != 200:
                    raise TeploenergoConnectionError(
                        f"Invoice preparation failed: HTTP {resp.status}"
                    )
                meta = await self._parse_json(resp)
                if isinstance(meta, dict) and not (meta.get("IMAGE") or meta.get("PDF")):
                    raise TeploenergoConnectionError(f"Bill is not available for LS {ls}")

            async with session.get(
                invoice_url,
                params={"action": "getInvoiceFile", "ls": ls},
                headers=headers,
                allow_redirects=False,
            ) as resp:
                if resp.status in (301, 302, 303, 307, 308):
                    if not _retried:
                        self._sessid = ""
                        self._phpsessid = ""
                        await self.authenticate()
                        return await self.download_bill(ls, _retried=True)
                    raise TeploenergoAuthError("Session expired while downloading bill")
                if resp.status != 200:
                    raise TeploenergoConnectionError(f"Bill download failed: HTTP {resp.status}")
                pdf_bytes = await resp.read()
        except aiohttp.ClientError as exc:
            raise TeploenergoConnectionError(str(exc)) from exc

        if not pdf_bytes.startswith(b"%PDF"):
            raise TeploenergoConnectionError(
                f"Bill download returned non-PDF response: {pdf_bytes[:100]!r}"
            )
        return pdf_bytes

    async def get_meters(self) -> list[MeterInfo]:
        raw: dict = await self._get("/apartmentPu/list/")
        meters: list[MeterInfo] = []
        for meter_type in (METER_TYPE_OTOP, METER_TYPE_GVS):
            for item in raw.get(meter_type, []):
                meters.append(
                    MeterInfo(
                        uid=item.get("id", ""),
                        meter_id=int(item.get("meterId", 0)),
                        number=item.get("number", ""),
                        meter_type=meter_type,
                        type_label=item.get("type", ""),
                        a_type=item.get("aType", ""),
                        value1=float(item.get("value1") or 0),
                        value2=float(item["value2"]) if item.get("value2") is not None else None,
                        measure_date=item.get("measureDate", ""),
                        verify_date=item.get("verifyDate", ""),
                        verify_datetime=int(item.get("verifyDateTime") or 0),
                    )
                )
        return meters
