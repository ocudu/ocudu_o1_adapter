# SPDX-FileCopyrightText: Copyright (C) 2021-2026 Software Radio Systems Limited
# SPDX-FileCopyrightText: Copyright (C) 2026 OCUDU contributors
# SPDX-License-Identifier: BSD-3-Clause-Open-MPI

"""
This module provides the VesMessages class, which is responsible for sending various types of
messages to the VES (Virtual Event Streaming) collector.
"""

import datetime
import json
import socket
from typing import Optional

import requests
from jinja2 import Environment, exceptions, FileSystemLoader


class VesMessages:  # pylint: disable=too-many-instance-attributes
    """
    VesMessages class is responsible for sending various types of messages
    to the VES (Virtual Event Streaming) collector.

    Attributes:
        host (str): The hostname of the VES collector.
        port (str): The port number of the VES collector.
        username (str): The username for authentication with the VES collector.
        password (str): The password for authentication with the VES collector.
        oam_ipv4_address (str): The OAM IPv4 address.
        oam_port (int): The port of the NETCONF server the PNF registration announces.
        source_name (str): The sourceName of the PNF registration, alarm and state change events. Without
            one they are named after the ManagedElement id (set_managed_element_id), "ocududu" until it is known.
        verify (bool | str): requests' verify: True checks the collector's certificate against the
            system CA store, a path against that CA bundle, False not at all.
    """

    _HEADERS = {"Content-Type": "application/json"}
    _NF_VENDOR = "Software Radio Systems"
    _REPORTING_ENTITY = "ocududu"
    _NF_NAMING_CODE = "123"
    _POST_TIMEOUT = 10
    # alarm_manager.AlarmType names -> 3GPP TS 28.532 eventType literals
    _ALARM_TYPES = {
        "COMMUNICATIONS": "COMMUNICATIONS_ALARM",
        "PROCESSING": "PROCESSING_ERROR_ALARM",
        "ENVIRONMENTAL": "ENVIRONMENTAL_ALARM",
        "QUALITY_OF_SERVICE": "QUALITY_OF_SERVICE_ALARM",
        "EQUIPMENT": "EQUIPMENT_ALARM",
        "SECURITY": "SECURITY_SERVICE_OR_MECHANISM_VIOLATION",
        "INTEGRITY_VIOLATION": "INTEGRITY_VIOLATION",
        "OPERATIONAL_VIOLATION": "OPERATIONAL_VIOLATION",
        "PHYSICAL_VIOLATION": "PHYSICAL_VIOLATION",
        "TIME_DOMAIN_VIOLATION": "TIME_DOMAIN_VIOLATION",
    }

    # pylint: disable=too-many-arguments,too-many-positional-arguments
    def __init__(
        self,
        scheme,
        host="localhost",
        port="8443",
        username=None,
        password=None,
        oam_ipv4_address="11.22.33.44",
        oam_port=830,
        source_name=None,
        logging=None,
        verify=True,
    ):
        self.url_ves = f"{scheme}://{host}:{port}/eventListener/v7"
        self.username = username
        self.password = password
        self.verify = verify

        self.oam_ipv4_address = oam_ipv4_address
        self.oam_port = oam_port
        self._source_name_pinned = bool(source_name)
        self.source_name = source_name or "ocududu"
        self.managed_element_id = None
        # the gNB's version and build hash, as its version remote command reports them
        self.software_version = "unknown"
        self.build_hash = None
        # the NETCONF login of a requested registration, sent once the source name is known
        self._registration: Optional[tuple[str, str]] = None

        self.sequence = 0
        self.logging = logging

    def set_managed_element_id(self, me_id):
        """
        Names the events after the ManagedElement id, unless source_name pinned their name. Sends the
        requested PNF registration under the new name, so the SMO mounts the node the events name.
        """
        if me_id == self.managed_element_id:
            return
        self.managed_element_id = me_id
        if self._source_name_pinned:
            return
        self.source_name = me_id
        if self._registration:
            self._send_pnf_registration(*self._registration)

    def set_software_version(self, software_version, build_hash):
        """
        Announces the gNB's version and build hash in the PNF registration: sends a requested registration again
        when they change, so the SMO learns the version of a gNB that started, or was upgraded, after it.
        """
        if (software_version, build_hash) == (self.software_version, self.build_hash):
            return
        self.software_version = software_version
        self.build_hash = build_hash
        if self._registration and (self._source_name_pinned or self.managed_element_id is not None):
            self._send_pnf_registration(*self._registration)

    def send_pnf_registration(self, netconf_username, netconf_password):
        """
        Requests the PNF registration: sends it now if the source name is known (pinned or the ManagedElement
        id), else on the first set_managed_element_id.
        """
        self._registration = (netconf_username, netconf_password)
        if self._source_name_pinned or self.managed_element_id is not None:
            self._send_pnf_registration(netconf_username, netconf_password)
        else:
            self.logging.info("PNF registration waits for the ManagedElement id of the first config read")

    def _send_pnf_registration(self, netconf_username, netconf_password):
        """
        Sends a PNF (Physical Network Function) registration message to the VES (Virtual Event Streaming) collector.
        The SMO mounts the NETCONF server at the OAM address and port with the given login, under the same source
        name the alarms carry.

        References:
        - https://docs.onap.org/projects/onap-dcaegen2/en/latest/sections/apis/ves.html#sample-request-and-response
        - https://docs.onap.org/projects/onap-integration/en/latest/docs_5g_pnf_pnp.html
        """
        current_time = datetime.datetime.now(tz=datetime.timezone.utc)
        environment = Environment(loader=FileSystemLoader("templates/ves"))
        template = environment.get_template("pnf_registration.json")
        msg = template.render(
            nfVendorName=self._NF_VENDOR,
            reportingEntityName=self._REPORTING_ENTITY,
            sourceName=self.source_name,
            nfNamingCode=self._NF_NAMING_CODE,
            username=netconf_username,
            password=netconf_password,
            softwareVersion=self.software_version,
            buildHash=self.build_hash,
            oamV4IpAddress=self.oam_ipv4_address,
            oamPort=self.oam_port,
            timeStamp=int(current_time.timestamp() * 1000000),
            eventTime=current_time.isoformat() + "Z",
            eventId=socket.getfqdn() + "_" + current_time.isoformat() + "Z",
        )
        self._send_ves_message(msg)

    def send_alarm(  # pylint: disable=too-many-arguments,too-many-locals
        self,
        alarm_id=1001,
        alarm="internalConnectionLoss",
        alarm_type="EQUIPMENT_ALARM",
        severity="CRITICAL",
        trend="NO_CHANGE",
        *,
        message=None,
        details=None,
        event_time=None,
        cleared=False,
        proposed_repair_actions=None,
        probable_cause=None,
    ):
        """
        Sends an alarm (3GPP TS 28.532 notifyNewAlarm, or notifyClearedAlarm when
        cleared, as a VES stndDefined event) to the VES collector.

        alarm_type is an alarm_manager.AlarmType or a TS 28.532 eventType literal.
        message becomes additionalText; details — key/value context such as the
        o-ran-fm leaves of an O-RU fault — becomes additionalInformation, and what
        the device itself reported wins where it did: its alarm-type (hyphenated
        o-ran-fm literal) over alarm_type, probable-cause over probable_cause over the alarm name,
        specific-problem over fault-text over the alarm name, and
        proposed-repair-actions over proposed_repair_actions (omitted when neither
        is given). event_time (ISO 8601) is the notification's eventTime, else the
        send time; notificationId is this sender's per-event sequence.

        References:
        - https://forge.3gpp.org/rep/sa5/MnS/-/blob/Tag_Rel17_SA106/OpenAPI/TS28532_FaultMnS.yaml
        """
        current_time = datetime.datetime.now(tz=datetime.timezone.utc)
        type_name = getattr(alarm_type, "name", str(alarm_type))
        details = dict(details or {})
        reported_type = (details.get("alarm-type") or "").replace("-", "_")
        environment = Environment(loader=FileSystemLoader("templates/ves"))
        try:
            template = environment.get_template("alarm.json")
        except exceptions.TemplateNotFound as e:
            self.logging.error(f"Template not found: {e}")
            return

        node_id = self.managed_element_id or self.source_name
        notification_type = "notifyClearedAlarm" if cleared else "notifyNewAlarm"
        msg = template.render(
            domain="stndDefined",
            eventId=f"ManagedElement={node_id}_{notification_type}_{self.sequence}",
            nodeId=node_id,
            eventType="ocudu_Alarm",
            priority="High",
            nfNamingCode=self._NF_NAMING_CODE,
            nfVendorName=self._NF_VENDOR,
            reportingEntityName=self._REPORTING_ENTITY,
            sourceName=self.source_name,
            sourceId="noIdea",
            sequence=self.sequence,
            oamV4IpAddress=self.oam_ipv4_address,
            timeStamp=int(current_time.timestamp() * 1000000),
            eventTime=event_time or current_time.isoformat().replace("+00:00", "Z"),
            stateInterface="urn:ietf:params:xml:ns:yang:ietf-interfaces:interfaces/interface/name='O-RAN-SC-OAM'",
            alarmId=alarm_id,
            alarm=alarm,
            alarmType=reported_type or self._ALARM_TYPES.get(type_name, type_name),
            severity=severity,  # CRITICAL, MAJOR, MINOR, WARNING, INDETERMINATE, CLEARED
            notificationId=self.sequence,
            notificationType=notification_type,
            trendIndication=trend,  # NO_CHANGE, MORE_SEVERE, LESS_SEVERE
            probableCause=details.get("probable-cause") or probable_cause or alarm,
            specificProblem=details.get("specific-problem") or details.get("fault-text") or alarm,
            additionalText=message or "ocudu",
            additionalInformation=details,
            proposedRepairActions=details.get("proposed-repair-actions") or proposed_repair_actions,
        )

        self._send_ves_message(msg)

    def send_alarm_event(self, event):
        """
        Sends an alarm_manager.AlarmEvent: the alarm's registry identity plus what
        its raiser attached (message, details); no canned repair action is invented.
        """
        details = dict(event.details or {})
        self.send_alarm(
            alarm_id=event.alarm_id,
            alarm=event.name,
            alarm_type=event.alarm_type,
            severity=event.new_severity.name,
            trend=event.trend.name,
            message=event.message,
            details=details,
            event_time=details.get("event-time"),
            cleared=not event.became_active,
            probable_cause=event.probable_cause,
        )

    def send_state_change(self, old_state="maintenance", new_state="inService"):
        """
        Sends a state change message to the VES (Virtual Event Streaming) collector.

        Args:
            old_state (str): The previous state of the component. Defaults to "maintenance".
            new_state (str): The new state of the component. Defaults to "inService".
        """
        current_time = datetime.datetime.now(tz=datetime.timezone.utc)
        environment = Environment(loader=FileSystemLoader("templates/ves"))
        template = environment.get_template("state_change.json")
        msg = template.render(
            domain="stateChange",
            newState=new_state,
            oldState=old_state,
            eventType="O_RAN_COMPONENT",
            nfNamingCode=self._NF_NAMING_CODE,
            nfVendorName=self._NF_VENDOR,
            reportingEntityName=self._REPORTING_ENTITY,
            sourceName=self.source_name,
            sequence=self.sequence,
            oamV4IpAddress=self.oam_ipv4_address,
            timeStamp=int(current_time.timestamp() * 1000000),
            eventTime=current_time.isoformat() + "Z",
            eventId=socket.getfqdn() + "_" + current_time.isoformat() + "Z",
            stateInterface="urn:ietf:params:xml:ns:yang:ietf-interfaces:interfaces/interface/name='O-RAN-SC-OAM'",
        )
        self._send_ves_message(msg)

    def send_file_ready(self, me_id, file_location, file_size, ready_time, expiration_time):
        """Sends a stndDefined notifyFileReady (TS 28.532 FileDataReportingMnS) for one PM file."""
        current_time = datetime.datetime.now(tz=datetime.timezone.utc)
        environment = Environment(loader=FileSystemLoader("templates/ves"))
        template = environment.get_template("file_ready.json")
        msg = template.render(
            eventId=f"{me_id}_notifyFileReady_{self.sequence}",
            sequence=self.sequence,
            reportingEntityName=f"ManagedElement={me_id}",
            sourceName=me_id,
            timeStamp=int(current_time.timestamp() * 1000000),
            nfNamingCode=self._NF_NAMING_CODE,
            nfVendorName=self._NF_VENDOR,
            href=f"http://{self.oam_ipv4_address}/ManagedElement={me_id}",
            notificationId=self.sequence,
            eventTime=current_time.isoformat(timespec="seconds"),
            systemDN=f"ManagedElement={me_id}",
            fileLocation=file_location,
            fileSize=file_size,
            fileReadyTime=ready_time,
            fileExpirationTime=expiration_time,
        )
        self._send_ves_message(msg)

    def send_moi_attribute_value_changes(self, dn, new_values, old_values):
        """Sends a stndDefined notifyMOIAttributeValueChanges (TS 28.532 ProvMnS) for the MOI at dn."""
        me_dn = dn.split(",")[0]
        current_time = datetime.datetime.now(tz=datetime.timezone.utc)
        environment = Environment(loader=FileSystemLoader("templates/ves"))
        template = environment.get_template("moi_attribute_value_changes.json")
        msg = template.render(
            eventId=f"{dn}_notifyMOIAttributeValueChanges_{self.sequence}",
            sequence=self.sequence,
            reportingEntityName=me_dn,
            sourceName=me_dn.split("=", 1)[1],
            timeStamp=int(current_time.timestamp() * 1000000),
            nfNamingCode=self._NF_NAMING_CODE,
            nfVendorName=self._NF_VENDOR,
            href=f"http://{self.oam_ipv4_address}/{dn.replace(',', '/')}",
            notificationId=self.sequence,
            eventTime=current_time.isoformat(timespec="seconds"),
            systemDN=me_dn,
            newValues=new_values,
            oldValues=old_values,
        )
        self._send_ves_message(msg)

    def _send_ves_message(self, msg):
        # one sequence number per event, delivered or not: the collector must
        # be able to tell events apart even across an outage on its side
        self.sequence = self.sequence + 1
        # Format and send request
        formatted = json.loads(msg)
        # the PNF registration carries the NETCONF password: keep it out of the log
        logged = json.loads(msg)
        login = logged["event"].get("pnfRegistrationFields", {}).get("additionalFields", {})
        if "password" in login:
            login["password"] = "***"
        self.logging.debug("Request: %s", json.dumps(logged, indent=4))

        try:
            response = requests.post(
                self.url_ves,
                json=formatted,
                headers=self._HEADERS,
                auth=(self.username, self.password),
                verify=self.verify,
                timeout=self._POST_TIMEOUT,
            )
        except (
            requests.exceptions.Timeout,
            requests.exceptions.TooManyRedirects,
            requests.exceptions.ConnectionError,
            requests.exceptions.RequestException,
        ) as e:
            self.logging.error(f"VES HTTP request failed: {e}")
            return None

        if 200 <= response.status_code < 300:
            self.logging.debug("Alarm delivered successfully")
        else:
            self.logging.warning(f"Alarm delivery failed (status code: {response.status_code})")

        return response
