from __future__ import annotations

import atexit
import base64
import collections
import datetime
import json
import logging
import signal
import sys
import threading
import time
from typing import Any

import arrow
import ayon_api
import requests

from .planner_api import PlannerAPI

# 10 minutes
SYNC_DELTA = 60 * 10
HIBOB_ID_KEY = "hibob_id"


class MissingInfoError(Exception):
    pass


class _GlobalContext:
    stop_event = threading.Event()
    process_cleaned_up = False


class HolidayItem:
    def __init__(
        self,
        start: str | arrow.arrow,
        end: str | arrow.arrow,
        name: str,
        hibob_id: str | None,
        ayon_id: str | None,
        scenario_id: str | None = None,
    ) -> None:
        if isinstance(start, str):
            start = arrow.get(start)

        if isinstance(end, str):
            end = arrow.get(end)
        self.start = start
        self.end = end
        self.name = name
        self.hibob_id = hibob_id
        self.ayon_id = ayon_id
        self.scenario_id = scenario_id
        self.processed = False

    def set_processed(self):
        self.processed = True

    @classmethod
    def from_hibob(
        cls, start: str, end: str, name: str, hibob_id: int
    ) -> "HolidayItem":
        end = arrow.get(end).shift(days=1, microseconds=-1)
        return cls(start, end, name, hibob_id=str(hibob_id), ayon_id=None)

    @classmethod
    def from_ayon(
        cls,
        start: str,
        end: str,
        name: str,
        ayon_id: str,
        hibob_id: str | None,
        scenario_id: str | None = None,
    ) -> "HolidayItem":
        return cls(
            start,
            end,
            name,
            hibob_id=hibob_id,
            ayon_id=ayon_id,
            scenario_id=scenario_id,
        )

    def __repr__(self) -> str:
        s = self.start.format("YYYY-MM-DD")
        e = self.end.format("YYYY-MM-DD")
        return f"{self.__class__.__name__} {s}/{e}"

    def __eq__(self, other: Any) -> bool:
        if not isinstance(other, HolidayItem):
            return False

        return (
            self.start == other.start
            and self.end == other.end
        )

    def intersects(self, other: Any) -> bool:
        if not isinstance(other, HolidayItem):
            return False

        if (
            self.start > other.end
            or self.end < other.start
        ):
            return False
        return True


def get_addon_versions() -> tuple[str, str | None]:
    """Find currently defined addon version in AYON server."""
    addon_name: str = ayon_api.get_service_addon_name()
    addon_version: str = ayon_api.get_service_addon_version()
    variant: str = ayon_api.get_default_settings_variant()

    bundles = ayon_api.get_bundles()
    if variant == "production":
        bundle_name = bundles.get("productionBundle")
        if not bundle_name:
            return addon_version, None
    elif variant == "staging":
        bundle_name = bundles.get("stagingBundle")
        if not bundle_name:
            return addon_version, None
    else:
        bundle_name = variant

    bundle = next(
        (
            bundle
            for bundle in bundles["bundles"]
            if bundle["name"] == bundle_name
        ),
        None
    )
    if bundle is None:
        return addon_version, None

    addons = bundle["addons"]
    version = addons.get(addon_name)
    planner_version = addons.get("planner")
    if version:
        return version, planner_version
    return addon_version, planner_version


def get_addon_settings(addon_version: str) -> dict[str, Any]:
    addon_name: str = ayon_api.get_service_addon_name()
    variant: str = ayon_api.get_default_settings_variant()
    return ayon_api.get_addon_settings(
        addon_name,
        addon_version,
        variant=variant,
    )


def get_hibob_credentials(
    addon_settings: dict[str, Any]
) -> tuple[str | None, str | None]:
    service_settings = addon_settings["service_credentials"]
    hibob_user = service_settings["hibob_user"]
    hibob_api = service_settings["hibob_api"]
    if not hibob_user or not hibob_api:
        return None, None
    secrets_by_name = {
        secret["name"]: secret["value"]
        for secret in ayon_api.get_secrets()
    }
    return secrets_by_name.get(hibob_user), secrets_by_name.get(hibob_api)


def get_hibob_holidays(
    hibob_user: str,
    hibob_api: str,
    ignored_policy_types: list[str],
) -> dict[str, list[HolidayItem]]:
    cred_str = f"{hibob_user}:{hibob_api}".encode("ascii")
    base64_auth = base64.b64encode(cred_str).decode("ascii")
    headers = {
        "Accept": "application/json",
        "Authorization": f"Basic {base64_auth}"
    }

    hibob_url = "https://api.hibob.com/v1"

    people_response = requests.post(
        f"{hibob_url}/people/search",
        headers=headers,
        json={
            "fields": [
                "root.id",
                "root.email"
            ]
        }
    )
    people_response.raise_for_status()

    people_data = people_response.json()
    empoyees_data = people_data.pop("employees", [])
    employee_email_by_id = {
        employee["id"]: employee["email"].lower()
        for employee in empoyees_data
        if employee["email"]
    }

    now_date = datetime.datetime.now()
    start_date = now_date - datetime.timedelta(days=7)
    end_date = now_date + datetime.timedelta(days=365)
    start_date_str = start_date.strftime("%Y-%m-%d")
    end_date_str = end_date.strftime("%Y-%m-%d")
    url = (
        f"{hibob_url}/timeoff/whosout"
        f"?from={start_date_str}&to={end_date_str}&includeHourly=false"
    )

    response = requests.get(url, headers=headers)
    response.raise_for_status()
    data = json.loads(response.text)
    outs = data.pop("outs", [])
    holiday_by_employee_email = collections.defaultdict(list)
    for item in outs:
        policy_type = item.get("policyType")
        if policy_type and policy_type.lower() in ignored_policy_types:
            continue
        employee_id = item["employeeId"]
        email = employee_email_by_id[employee_id]
        display_name = item.get("policyTypeDisplayName") or "Holiday"
        holiday_by_employee_email[email].append(
            HolidayItem.from_hibob(
                item["startDate"],
                item["endDate"],
                display_name,
                item["requestId"],
            ),
        )
    return holiday_by_employee_email


def get_ayon_holidays(
    resource_id_by_email: dict[str, str],
    live_scenario_id: str,
    planner_api: PlannerAPI,
) -> dict[str, list[HolidayItem]]:
    """Get HiBob holidays that should be synced into the live scenario.

    Events are searched in all scenarios because older versions of the
    service did not set a scenario, and planner can copy events between
    scenarios. For each HiBob id are used all events visible in the live
    scenario (live or without scenario), so duplicates there are removed.
    If there is none, one event from another scenario is used and moved
    to the live scenario during sync. Other events are left untouched.
    """
    email_by_resource_id = {
        resource_id: email
        for email, resource_id in resource_id_by_email.items()
    }
    resource_ids = set(email_by_resource_id)
    if not resource_ids:
        return {}

    # email -> hibob id -> holidays
    holidays_by_hibob_id: dict[str, dict[str, list[HolidayItem]]] = {
        email: collections.defaultdict(list)
        for email in resource_id_by_email
    }
    page = 1
    limit = 1000
    event_filter = {
        "operator": "and",
        "conditions": [
            {
                "key": f"data.{HIBOB_ID_KEY}",
                "operator": "notnull",
            },
            {
                "key": f"data.{HIBOB_ID_KEY}",
                "operator": "ne",
                "value": "",
            },
        ]
    }
    now_date = datetime.datetime.now()
    start_date = now_date - datetime.timedelta(days=7)
    end_date = now_date + datetime.timedelta(days=365)
    while True:
        events = planner_api.get_booking_events(
            start_time=start_date.isoformat(),
            end_time=end_date.isoformat(),
            event_types={"absence"},
            resource_ids=resource_ids,
            event_filter=event_filter,
            page=page,
            page_limit=limit,
        )
        page += 1

        if not events:
            break

        for event in events:
            # Skip events not created by HiBob sync
            hibob_id = (event.get("data") or {}).get(HIBOB_ID_KEY)
            if not hibob_id:
                continue
            for resource in event["resources"]:
                resource_id = resource["id"]
                email = email_by_resource_id.get(resource_id)
                if not email:
                    continue
                holidays_by_hibob_id[email][hibob_id].append(
                    HolidayItem.from_ayon(
                        start=event["startTime"],
                        end=event["endTime"],
                        name=event["label"],
                        ayon_id=event["id"],
                        hibob_id=hibob_id,
                        scenario_id=event.get("scenarioId"),
                    )
                )

        if len(events) < limit:
            break

    holidays_by_email: dict[str, list[HolidayItem]] = {}
    for email, holidays_by_id in holidays_by_hibob_id.items():
        email_holidays = holidays_by_email.setdefault(email, [])
        for holidays in holidays_by_id.values():
            visible_in_live = [
                holiday
                for holiday in holidays
                if holiday.scenario_id in (None, live_scenario_id)
            ]
            if visible_in_live:
                email_holidays.extend(visible_in_live)
            else:
                email_holidays.append(holidays[0])
    return holidays_by_email


def create_new_holiday(
    hibob_holiday: HolidayItem,
    resource_id: str,
    live_scenario_id: str,
    planner_api: PlannerAPI,
) -> HolidayItem:
    event_id = ayon_api.utils.create_entity_id()
    planner_api.create_booking_event(
        start_time=hibob_holiday.start.isoformat(),
        end_time=hibob_holiday.end.isoformat(),
        label=hibob_holiday.name,
        event_type="absence",
        scenario_id=live_scenario_id,
        data={
            HIBOB_ID_KEY: hibob_holiday.hibob_id
        },
        resources=[{"id": resource_id}],
        event_id=event_id,
    )
    ayon_holiday = HolidayItem(
        start=hibob_holiday.start,
        end=hibob_holiday.end,
        name=hibob_holiday.name,
        hibob_id=hibob_holiday.hibob_id,
        ayon_id=event_id,
        scenario_id=live_scenario_id,
    )
    return ayon_holiday


def update_holiday(
    hibob_holiday: HolidayItem,
    ayon_holiday: HolidayItem,
    live_scenario_id: str,
    planner_api: PlannerAPI,
) -> bool:
    """Update matched AYON holiday to match HiBob holiday.

    Holiday data (name, dates, HiBob id) and scenario are handled
    separately, only changed values are sent in one request.

    Returns:
        bool: True if the AYON event was changed.

    """
    changes: dict[str, Any] = {}
    if (
        hibob_holiday.name != ayon_holiday.name
        or hibob_holiday != ayon_holiday
        or hibob_holiday.hibob_id != ayon_holiday.hibob_id
    ):
        changes.update({
            "label": hibob_holiday.name,
            "start_time": hibob_holiday.start.isoformat(),
            "end_time": hibob_holiday.end.isoformat(),
            "data": {HIBOB_ID_KEY: hibob_holiday.hibob_id},
        })

    if ayon_holiday.scenario_id != live_scenario_id:
        changes["scenario_id"] = live_scenario_id

    if not changes:
        return False

    planner_api.update_booking_event(ayon_holiday.ayon_id, **changes)
    ayon_holiday.name = hibob_holiday.name
    ayon_holiday.start = hibob_holiday.start
    ayon_holiday.end = hibob_holiday.end
    ayon_holiday.hibob_id = hibob_holiday.hibob_id
    ayon_holiday.scenario_id = live_scenario_id
    return True


def remove_holiday(
    ayon_holiday: HolidayItem,
    planner_api: PlannerAPI,
) -> None:
    planner_api.delete_booking_event(ayon_holiday.ayon_id)


def sync_holidays():
    log = logging.getLogger("HiBobSync")

    addon_version, planner_version = get_addon_versions()
    if not planner_version:
        raise MissingInfoError(
            "Failed to get planner version from AYON server. "
            "Make sure that planner addon is defined in the bundle."
        )

    addon_settings = get_addon_settings(addon_version)
    hibob_user, hibob_api_key = get_hibob_credentials(addon_settings)
    if not hibob_user or not hibob_api_key:
        raise MissingInfoError(
            "Missing HiBob credentials. Please check your service"
            " credentials settings."
        )

    planner_api = PlannerAPI(planner_version)
    live_scenario_id = planner_api.get_live_scenario_id()
    if not live_scenario_id:
        raise MissingInfoError(
            "Failed to find live scenario in planner."
        )

    ignored_policy_types = (
        addon_settings["sync_config"]["ignored_policy_types"]
    )
    log.info("Preparing holidays from HiBob")

    hibob_holidays_by_email = get_hibob_holidays(
        hibob_user, hibob_api_key, ignored_policy_types
    )
    emails = set(hibob_holidays_by_email)

    ayon_email_by_username: dict[str, str] = {}
    for user in ayon_api.get_users(
        emails=emails,
        fields={"name", "attrib.email"},
    ):
        email = user["attrib"]["email"]
        if email:
            ayon_email_by_username[user["name"]] = email.lower()

    resource_id_by_email: dict[str, str] = {}

    for resource in planner_api.get_resources(
        resource_filter={
            "conditions": [
                {
                    "key": "resourceType",
                    "value": "person",
                    "operator": "eq",
                }
            ]
        }
    ):
        username = resource.get("ayonUserName")
        email = ayon_email_by_username.get(username)
        if email is not None:
            resource_id_by_email[email] = resource["id"]

    log.info("Preparing holidays from AYON")
    ayon_holidays: dict[str, list[HolidayItem]] = get_ayon_holidays(
        resource_id_by_email, live_scenario_id, planner_api
    )

    updated_counter = 0
    created_counter = 0
    removed_counter = 0
    for email, hibob_holidays in hibob_holidays_by_email.items():
        resource_id = resource_id_by_email.get(email)
        if not resource_id:
            continue

        ayon_user_holidays = ayon_holidays.get(email, [])

        hibob_holidays_queue = collections.deque(hibob_holidays)
        current_iter_len = len(hibob_holidays_queue)
        changed = False
        only_intersecting_with_multiple = False

        max_iter = 10000
        current_iter = 0
        while hibob_holidays_queue:
            # Making sure that the while loop does not stuck server
            # - developer can make mistakes and there is no reason to stuck
            #   server
            if current_iter > max_iter:
                raise Exception("BUG: Over iterated holidays")
            current_iter += 1

            # Get hibob holiday item
            hibob_holiday: HolidayItem = hibob_holidays_queue.popleft()
            # Find same or intersecting item
            same_ayon_holiday: HolidayItem | None = None
            intersecting: list[HolidayItem] = []
            for ayon_holiday in ayon_user_holidays:
                if ayon_holiday.processed:
                    continue

                if hibob_holiday == ayon_holiday:
                    same_ayon_holiday = ayon_holiday
                    break

                if hibob_holiday.intersects(ayon_holiday):
                    intersecting.append(ayon_holiday)

            # Mark matching AYON holiday item as processed
            if same_ayon_holiday is not None:
                changed = True
                log.debug(
                    f"Holiday {same_ayon_holiday} is already in AYON"
                )
                if update_holiday(
                    hibob_holiday,
                    same_ayon_holiday,
                    live_scenario_id,
                    planner_api,
                ):
                    log.debug(f"Updated holiday {same_ayon_holiday}")
                    updated_counter += 1
                same_ayon_holiday.set_processed()

            # Create new holiday item if none is intersecting
            elif not intersecting:
                changed = True
                log.debug(
                    f"Creating new holiday in AYON {hibob_holiday}"
                )
                ayon_holiday = create_new_holiday(
                    hibob_holiday, resource_id, live_scenario_id, planner_api
                )
                ayon_user_holidays.append(ayon_holiday)
                ayon_holiday.set_processed()
                created_counter += 1

            # Update AYON holiday if there is only one intersecting
            #   and use first of intersecting holidays if there are more
            #   if only multiintersection holidays are remaining
            elif len(intersecting) == 1 or only_intersecting_with_multiple:
                changed = True
                ayon_holiday = intersecting[0]
                log.debug(
                    "Updating holiday in AYON"
                    f" {ayon_holiday}->{hibob_holiday}"
                )
                if update_holiday(
                    hibob_holiday, ayon_holiday, live_scenario_id, planner_api
                ):
                    updated_counter += 1
                ayon_holiday.set_processed()

            # Just append multiintersection item to the end of queue
            elif not only_intersecting_with_multiple:
                hibob_holidays_queue.append(hibob_holiday)

            # Handle end of loop
            #   - enumeration of queue to know if already processed
            #       items are being processed
            #   - reset 'changed' nad length of current queue tp be
            #       able identify next end of loop
            current_iter_len -= 1
            if current_iter_len <= 0:
                if changed:
                    changed = False
                    current_iter_len = len(hibob_holidays_queue)
                else:
                    only_intersecting_with_multiple = True

        # Remove all not processed AYON events
        #   - they were not found in HiBob
        for ayon_holiday in ayon_user_holidays:
            if not ayon_holiday.processed:
                removed_counter += 1
                log.debug(f"Removing holiday {ayon_holiday}")
                remove_holiday(ayon_holiday, planner_api)

    parts = []
    if created_counter:
        parts.append(f"Created {created_counter}")
    if updated_counter:
        parts.append(f"Updated {updated_counter}")
    if removed_counter:
        parts.append(f"Removed {removed_counter}")
    ending = " | ".join(parts) if parts else "No changes"
    log.info(
        f"Sync from HiBob to AYON finished. {ending}"
    )


def _cleanup_process():
    """Cleanup timer threads on exit."""
    if _GlobalContext.process_cleaned_up:
        return
    _GlobalContext.process_cleaned_up = True
    logging.info("Process stop requested. Terminating process.")
    if not _GlobalContext.stop_event.is_set():
        _GlobalContext.stop_event.set()


def main():
    logging.basicConfig(
        format="%(asctime)s %(levelname)-8s %(message)s",
        level=logging.INFO,
        datefmt="%Y-%m-%d %H:%M:%S"
    )
    log = logging.getLogger("HiBobSync")

    try:
        ayon_api.init_service()
        connected = True
    except Exception:
        connected = False

    if not connected:
        log.warning("Failed to connect to AYON server.")
        # Sleep for 10 seconds, so it is possible to see the message in
        #   docker
        # NOTE: Becuase AYON connection failed, there's no way how to log it
        #   to AYON server (obviously)... So stdout is all we have.
        time.sleep(10)
        sys.exit(1)

    log.info("Connected to AYON server.")

    # Register interrupt signal
    def signal_handler(sig, frame):
        _cleanup_process()
        sys.exit(0)

    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)
    atexit.register(_cleanup_process)

    ayon_api.set_sender_type("hibob")
    last_sync = 0
    try:
        while not _GlobalContext.stop_event.is_set():
            delta = time.time() - last_sync
            if delta < SYNC_DELTA:
                time.sleep(5)
                continue

            try:
                sync_holidays()
            except MissingInfoError as exc:
                log.error(str(exc))

            last_sync = time.time()

    finally:
        _cleanup_process()


if __name__ == "__main__":
    main()
