import asyncio
import datetime
import time
from collections.abc import Callable
from typing import Dict, Tuple

import requests

from src.config import DEFAULT_ALIAS
from src.http_client import HTTPClient
from src.logger import log
from src.medicover.appointment import Appointment
from src.medicover.auth import Authenticator
from src.medicover.dependent_auth import DependentAuthenticator, list_available_profiles
from src.medicover.matchers import (
    is_excluded,
    match_single_appointment,
    match_single_appointment_to_be_canceled,
)
from src.medicover.watch import Watch, WatchExclusions, WatchType

HISTORY_CACHE_TTL_SECONDS = 7 * 24 * 3600

# The slots API returns only the first 2 days that have free slots, counting from StartTime
MAX_SEARCH_WINDOWS = 3
SEARCH_WINDOW_DELAY_SECONDS = 10

GATEWAY_URL = "https://api-gateway-online24.medicover.pl"
APPOINTMENTS_URL = f"{GATEWAY_URL}/appointments/api/v2/appointments"
VISIT_PRICES_URL = f"{GATEWAY_URL}/payment-gateway/api/v2/visit-prices"
BOOKING_URL = f"{GATEWAY_URL}/appointments/api/v2/search-appointments/book-appointment"

# Booking error titles (HTTP 409)
FUTURE_LIMIT_REACHED = "error.futureLimitReached"
RATE_LIMIT_REACHED = "error.rateLimitReached"


class MediAPI:
    """Medicover API client with optional multi-account support.

    By default behaves as single-account (pass an Authenticator).
    Additional accounts can be registered via add_account(); switch with use_account().
    """

    def __init__(self, authenticator: Authenticator, alias: str = DEFAULT_ALIAS, default_alias: str | None = None):
        self._accounts: Dict[str, Tuple[Authenticator, HTTPClient]] = {}
        self.current_alias: str = alias
        # May be a linked profile, registered after construction with add_dependent()
        self.default_alias: str = default_alias or alias
        # alias -> (time stored, visits)
        self._appointment_history: dict[str, tuple[float, list[dict]]] = {}
        self._add_account_internal(alias, authenticator)
        self.http_client = self._accounts[self.current_alias][1]
        self.last_booking_error: str | None = None

    # --- Account management ---
    def _add_account_internal(self, alias: str, authenticator: Authenticator):
        if alias not in self._accounts:
            self._accounts[alias] = (authenticator, HTTPClient(authenticator))

    def add_account(
        self,
        alias: str,
        username: str,
        password: str,
        mfa_code_provider=None,
        device_id=None,
        refresh_token=None,
        session_save_callback=None,
    ):
        self._add_account_internal(
            alias,
            Authenticator(
                f"{username}:{password}",
                mfa_code_provider=mfa_code_provider,
                device_id=device_id,
                refresh_token=refresh_token,
                session_save_callback=session_save_callback,
            ),
        )

    def add_dependent(self, alias: str, holder_alias: str, mrn: str | int):
        if holder_alias not in self._accounts:
            raise ValueError(f"Unknown holder account alias: {holder_alias}")
        holder_client = self._accounts[holder_alias][1]
        self._add_account_internal(alias, DependentAuthenticator(holder_client, mrn, alias=alias))

    async def list_profiles(self, holder_alias: str | None = None) -> list[dict]:
        alias = self.resolve_alias(holder_alias)
        authenticator, client = self._accounts[alias]
        if isinstance(authenticator, DependentAuthenticator):
            client = authenticator.holder_client
        return await list_available_profiles(client)

    def resolve_alias(self, alias: str | None) -> str:
        """Map None / persisted literal 'default' to the configured default alias."""
        if alias is None or (alias == DEFAULT_ALIAS and DEFAULT_ALIAS not in self._accounts):
            return self.default_alias
        return alias

    async def client_for(self, alias: str | None) -> HTTPClient:
        """Authenticated client for `alias`; the current account stays unchanged."""
        alias = self.resolve_alias(alias)
        if alias not in self._accounts:
            raise ValueError(f"Unknown account alias: {alias}")
        client = self._accounts[alias][1]
        if client.headers is None:
            await client.auth()
        return client

    async def _client(self, account: str | None) -> HTTPClient:
        """Client of `account`, or of the current account when `account` is None."""
        return self.http_client if account is None else await self.client_for(account)

    async def use_account(self, alias: str):
        alias = self.resolve_alias(alias)
        # Switch only after a successful login
        client = await self.client_for(alias)
        self.current_alias = alias
        self.http_client = client

    async def authenticate(self):
        if self.http_client.headers is None:
            await self.http_client.auth()

    async def find_appointments(
        self,
        region: int,
        city: str,
        specialty: int,
        clinic: int | None,
        start_date_time: datetime.date,
        doctor: int | None = None,
        appointment_type: WatchType = WatchType.STANDARD,
        exclusions: WatchExclusions = None,
        is_wanted: Callable[[Appointment], bool] | None = None,
        end_date: datetime.date | None = None,
    ) -> list[Appointment] | None:
        appointment_url = "https://api-gateway-online24.medicover.pl/appointments/api/v2/search-appointments/slots"

        params = {
            "RegionIds": region,
            "SpecialtyIds": specialty,
            "ClinicIds": clinic,
            "Page": 1,
            "PageSize": 5000,
            "SlotSearchType": appointment_type.value,
            "isOverbookingSearchDisabled": "false",
        }

        if doctor:
            params["DoctorIds"] = doctor

        appts: list[Appointment] = []
        start = start_date_time
        for window in range(MAX_SEARCH_WINDOWS):
            if window:
                await asyncio.sleep(SEARCH_WINDOW_DELAY_SECONDS)
            try:
                response = await self.http_client.get(appointment_url, {**params, "StartTime": str(start)})
            except requests.RequestException as e:
                if not window:
                    raise
                log.warning(f"Stopping at {start}, later days could not be fetched: {e}")
                break
            if not response:
                log.error(f"Error while fetching appointments, response: {response}")
                return appts or None
            response = response.json()
            if "items" not in response:
                return appts or None
            appointments = response["items"]
            if not appointments:
                break
            last_day = max(datetime.date.fromisoformat(x["appointmentDate"][:10]) for x in appointments)
            if city != "any":
                appointments = filter(lambda x: True if city in x["clinic"]["name"] else False, appointments)
            found = [Appointment(appointment) for appointment in appointments]
            found = [ap for ap in found if not is_excluded(ap, exclusions)]
            appts.extend(found)
            start = last_day + datetime.timedelta(days=1)
            if is_wanted is None or any(map(is_wanted, found)) or (end_date and start > end_date):
                break
        for ap in appts:
            ap.account = self.current_alias
        return appts

    async def is_free_of_charge(
        self, appointment: Appointment, appointment_type: WatchType = WatchType.STANDARD
    ) -> bool:
        params = {
            "visitDate": appointment.date_time.isoformat(),
            "visitDetails": [
                {
                    "clinicId": str(appointment.clinic.id),
                    "doctorId": str(appointment.doctor.id),
                    "specialtyId": str(appointment.specialty.id),
                }
            ],
            "visitVariant": appointment_type.value,
        }
        response = await self.http_client.post(VISIT_PRICES_URL, params)
        if not response:
            log.error("Error while fetching appointment prices details")
            return False
        price = response[0].get("price", "")
        if price != "0,00 zł":
            log.error(f"Appointment price is not free: {price}. Will not book")
            return False
        return True

    async def book_appointment(
        self,
        appointment_to_book: Appointment,
        appointment_type: WatchType = WatchType.STANDARD,
    ) -> Appointment | None:
        self.last_booking_error = None
        if not await self.is_free_of_charge(appointment_to_book, appointment_type):
            return None

        booking_params = {
            "bookingString": appointment_to_book.booking_string,
            "metadata": {"appointmentSource": "Direct"},
        }
        status, response = await self.http_client.post_with_status(BOOKING_URL, booking_params)
        if status != 200:
            self.last_booking_error = response.get("title")
            log.error("Unable to send booking request")
            return None

        appointment_to_book.booking_identifier = response.get("appointmentId", None)
        self.invalidate_appointment_history(self.current_alias)
        # Tag with current account alias for persistence
        try:
            appointment_to_book.account = self.current_alias
        except Exception:
            pass
        return appointment_to_book

    async def check_booking_limits(
        self, region: int, specialty: int, date_time: datetime.datetime, service_id: str = ""
    ) -> dict | None:
        """{isAllowedOnDayLimit, isAllowedOnFutureLimit, isAllowedToReschedule, ...}; None if the check failed."""
        params = {
            "regionId": region,
            "specialtyId": specialty,
            "appointmentDate": date_time.replace(tzinfo=None).isoformat(),
            "serviceId": service_id,
        }
        try:
            response = await self.http_client.get(f"{APPOINTMENTS_URL}/limits", params)
        except Exception as e:
            log.warning(f"Couldn't check booking limits: {e}")
            return None
        return response.json() if response else None

    async def list_planned_appointments(self, specialty: int | None = None) -> list[dict]:
        params = {"AppointmentState": "Planned", "Page": 1, "PageSize": 100}
        if specialty:
            params["specialtyIds"] = specialty
        response = await self.http_client.get(APPOINTMENTS_URL, params)
        return response.json().get("items", []) if response else []

    async def reschedule_appointment(self, appointment_id: str, new_slot: Appointment) -> bool:
        self.last_booking_error = None
        status, response = await self.http_client.post_with_status(
            f"{APPOINTMENTS_URL}/reschedule",
            {"appointmentId": appointment_id, "bookingString": new_slot.booking_string},
        )
        if status != 200:
            self.last_booking_error = response.get("title")
            return False
        self.invalidate_appointment_history(self.current_alias)
        new_slot.account = self.current_alias
        return True

    async def find_and_book_appointment(
        self,
        region: int,
        city: str,
        specialty: int,
        clinic: int,
        date: datetime.datetime,
        doctor: int,
        appointment_type: WatchType = WatchType.STANDARD,
        exact_time_match: bool = True,
        exact_date_match: bool = True,
    ) -> Appointment | None:
        found_appointments = await self.find_appointments(
            region, city, specialty, clinic, date, doctor, appointment_type
        )
        if not found_appointments:
            log.error("Error while fetching appointment details or appointment not found")
            return None

        appointment_to_book = match_single_appointment(
            specialty,
            clinic,
            doctor,
            date,
            found_appointments,
            exact_time_match,
            exact_date_match,
        )
        if not appointment_to_book:
            log.error(f"No appointment found matching criteria: {specialty}, {clinic}, {doctor}, {date}")
            return None

        return await self.book_appointment(appointment_to_book, appointment_type)

    async def update_appointment_metadata(self, appointment: Appointment, db_id: int):
        filters = await self.find_filters(specialty=appointment.specialty.id)
        clinics = filters.get("clinics", {})
        specialties = filters.get("specialties", {})
        doctors = filters.get("doctors", {})
        appointment.clinic.value = [c.get("value") for c in clinics if c.get("id") == str(appointment.clinic.id)].pop()
        appointment.specialty.value = [
            s.get("value") for s in specialties if s.get("id") == str(appointment.specialty.id)
        ].pop()
        appointment.doctor.value = [d.get("value") for d in doctors if d.get("id") == str(appointment.doctor.id)].pop()
        appointment.database_row_id = db_id

    async def update_watch_metadata(self, watch: Watch):
        for spec_item in watch.specialty:
            spec_item.value = "N/A"
            filters = await self.find_filters(
                specialty=spec_item.id,
                region=watch.region.id,
                search_type=watch.type,
                account=watch.account,
            )
            regions = filters.get("regions", {})
            specialties = filters.get("specialties", {})

            region_name = [r.get("value") for r in regions if r.get("id") == str(watch.region.id)]
            specialty_name = [r.get("value") for r in specialties if r.get("id") == str(spec_item.id)]

            spec_item.value = "N/A"
            watch.region.value = "N/A"

            if region_name:
                watch.region.value = region_name.pop()

            if not specialty_name:
                if watch.type == WatchType.EXAMINATION:
                    log.warning(
                        f"Couldn't read the details for watch: {watch.id} of type {watch.type}, your account needs an admission to be able to search for examinations"
                    )
                else:
                    log.warning(
                        f"Human-readable data not found for watch: {watch.id}, most likely a temporary problem with the API"
                    )
            else:
                spec_item.value = specialty_name.pop()

            if watch.doctor:
                doctors = filters.get("doctors", {})
                doctor = [d.get("value") for d in doctors if d.get("id") == str(watch.doctor.id)]
                if doctor:
                    watch.doctor.value = doctor.pop()

            if watch.clinic:
                clinics = filters.get("clinics", {})
                clinic = [c.get("value") for c in clinics if c.get("id") == str(watch.clinic.id)]
                if clinic:
                    watch.clinic.value = clinic.pop()

    async def cancel_appointment(self, appointment: Appointment) -> bool:
        # First find the appointment using /appointments?AppointmentState=Planned endpoint on the server side
        list_planned_appointments_url = "https://api-gateway-online24.medicover.pl/appointments/api/v2/appointments?AppointmentState=Planned&Page=1&PageSize=20"
        planned_appointments = await self.http_client.get(list_planned_appointments_url, {})
        if planned_appointments is not None and planned_appointments.status_code == 401:
            log.warning("Response 401. Re-authenticating")
            await self.http_client.re_auth()
            planned_appointments = await self.http_client.get(list_planned_appointments_url, {})

        if not planned_appointments:
            log.error("No such appointment found on the server side")
            return False

        planned_appointments_list = planned_appointments.json()["items"]
        cancel_string = match_single_appointment_to_be_canceled(appointment, planned_appointments_list)
        if not cancel_string:
            log.error("Couldn't extract the cancel ID from server for given appointment")
            return False

        # Now send a DELETE request with the cancel_string
        cancel_url = "https://api-gateway-online24.medicover.pl/appointments/api/v2/appointments/"
        response = await self.http_client.delete(f"{cancel_url}{cancel_string}")
        if response.get("status") == "Success":
            self.invalidate_appointment_history(self.current_alias)
            return True
        log.error(f"Couldn't cancel the appointment, error: {response.get('errorDetails')}")
        return False

    def invalidate_appointment_history(self, account: str | None = None):
        if account is None:
            self._appointment_history.clear()
        else:
            self._appointment_history.pop(self.resolve_alias(account), None)

    async def get_appointment_history(self, account: str | None = None) -> list[dict]:
        alias = self.resolve_alias(account) if account is not None else self.current_alias
        cached = self._appointment_history.get(alias)
        if cached:
            stored_at, visits = cached
            if time.monotonic() - stored_at < HISTORY_CACHE_TTL_SECONDS:
                return list(visits)

        client = await self._client(account)
        url = "https://api-gateway-online24.medicover.pl/appointments/api/v2/appointments"
        visits: list[dict] = []
        for state in ("Planned", "Past"):
            response = await client.get(url, {"AppointmentState": state, "Page": 1, "PageSize": 200})
            if response:
                visits.extend(response.json().get("items", []))
        self._appointment_history[alias] = (time.monotonic(), visits)
        return list(visits)

    async def find_filters(
        self,
        region: int | None = None,
        specialty: int | None = None,
        search_type: WatchType = WatchType.STANDARD,
        account: str | None = None,
    ) -> dict:
        """Filters depend on the patient in the token; `account=None` uses the current account."""
        filters_url = "https://api-gateway-online24.medicover.pl/appointments/api/v2/search-appointments/filters"
        params = {"SlotSearchType": search_type.value}
        if region:
            params["RegionIds"] = str(region)
        if specialty:
            params["SpecialtyIds"] = str(specialty)
        client = await self._client(account)
        response = await client.get(filters_url, params)
        if response is not None and response.status_code == 401:
            log.warning("Response 401. Re-authenticating")
            await client.re_auth()
            response = await client.get(filters_url, params)
        if not response:
            return {}
        return response.json()

    # NOTE: No extra delegation needed; methods above always act on self.http_client which switches with use_account().
