#!/usr/bin/env python3
"""One-time Home Assistant side of the usage mirror (see docs/REFERENCE.md).

Needs a Home Assistant administrator token in the HASS_TOKEN environment
variable for the run only (inject it with a secret manager rather than typing
it on a command line, and revoke it afterwards), and HASS_URL when Home
Assistant is not on this host:

    python3 -I scripts/setup-home-assistant.py inspect | broker-login | automation SERVICE

  inspect       HA version, MQTT integration, mobile_app notify services and devices
  broker-login  add the broker-only `cliproxy-usage` login to the Mosquitto app
                (password generated into $CLIPROXY_MQTT_PASSWORD_FILE, default
                ~/.secrets/cliproxy/mqtt-password, 0600)
                and restart the app; other logins and options are kept as they are
  automation    create or update the automation forwarding cliproxy/usage/event
                to the given notify service, e.g. notify.mobile_app_my_phone,
                and the one sending a tapped Undo back on cliproxy/usage/command

Never prints tokens, passwords or app options.
"""
import json
import os
import secrets
import sys
from pathlib import Path

import requests
import websocket

HA = os.environ.get("HASS_URL", "http://127.0.0.1:8123")
USER = "cliproxy-usage"
SECRET = Path(os.environ.get("CLIPROXY_MQTT_PASSWORD_FILE", Path.home() / ".secrets/cliproxy/mqtt-password"))
ADDON = "core_mosquitto"
AUTOMATION_ID = "cliproxy_usage_notifications"
UNDO_AUTOMATION_ID = "cliproxy_usage_undo"
UNDO_PREFIX = "CLIPROXY_UNDO_"
# Optional tap target for notifications: the Usage routing page as the phone reaches it.
STATUS_URL = os.environ.get("CLIPROXY_STATUS_URL", "")


class WS:
    def __init__(self, token):
        self.ws = websocket.create_connection(HA.replace("http", "ws", 1) + "/api/websocket", timeout=60)
        self.ws.recv()
        self.ws.send(json.dumps({"type": "auth", "access_token": token}))
        if json.loads(self.ws.recv())["type"] != "auth_ok":
            sys.exit("Home Assistant rejected the token")
        self.id = 0

    def call(self, **message):
        self.id += 1
        self.ws.send(json.dumps({"id": self.id, **message}))
        while True:
            reply = json.loads(self.ws.recv())
            if reply.get("id") == self.id:
                if not reply.get("success"):
                    sys.exit(f"{message.get('type')} failed: {reply.get('error', {}).get('message', 'unknown error')}")
                return reply.get("result")

    def supervisor(self, endpoint, method="get", data=None):
        message = {"type": "supervisor/api", "endpoint": endpoint, "method": method}
        if data is not None:
            message["data"] = data
        return self.call(**message)


def inspect(ws):
    config = ws.call(type="get_config")
    print("Home Assistant", config["version"], "| MQTT loaded:", "mqtt" in config["components"])
    services = ws.call(type="get_services").get("notify", {})
    print("notify services:", ", ".join(sorted(f"notify.{s}" for s in services if s.startswith("mobile_app_"))) or "none")
    devices = ws.call(type="config/device_registry/list")
    entries = {e["entry_id"]: e for e in ws.call(type="config_entries/get", domain="mobile_app")}
    for device in devices:
        if any(e in entries for e in device["config_entries"]):
            print(f"mobile_app device: {device.get('name_by_user') or device['name']} "
                  f"({device.get('manufacturer')} {device.get('model')}, {device.get('sw_version') or ''})")
    info = ws.supervisor(f"/addons/{ADDON}/info")
    logins = [login.get("username") for login in info.get("options", {}).get("logins", [])]
    print(f"Mosquitto {info.get('version')} {info.get('state')}; broker logins: {', '.join(logins) or 'none'}")


def broker_login(ws):
    if not SECRET.exists():
        SECRET.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(SECRET, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as stream:
            stream.write(secrets.token_urlsafe(32))
        print(f"generated {SECRET} (0600)")
    password = SECRET.read_text().strip()
    options = ws.supervisor(f"/addons/{ADDON}/info")["options"]
    logins = options.setdefault("logins", [])
    mine = next((login for login in logins if login.get("username") == USER), None)
    if mine and mine.get("password") == password:
        print(f"broker login {USER} already present")
        return
    if mine:
        mine["password"] = password
    else:
        logins.append({"username": USER, "password": password})
    ws.supervisor(f"/addons/{ADDON}/options", "post", {"options": options})
    print(f"broker login {USER} {'updated' if mine else 'added'}; restarting Mosquitto")
    ws.supervisor(f"/addons/{ADDON}/restart", "post")
    print("Mosquitto", ws.supervisor(f"/addons/{ADDON}/info").get("state"))


def automation(service):
    if not service.startswith("notify.mobile_app_"):
        sys.exit("expected a notify.mobile_app_* service (see inspect)")
    config = {
        "alias": "CLIProxy usage notifications",
        "description": "Forwards cliproxy-usage events (cliproxy-usage-routing, home_assistant.py) to the phone.",
        "mode": "queued",
        "triggers": [{"trigger": "mqtt", "topic": "cliproxy/usage/event"}],
        "conditions": [],
        "actions": [{"action": service, "data": {
            "title": "{{ trigger.payload_json.title }}",
            "message": "{{ trigger.payload_json.message }}",
            "data": {
                "tag": "{{ trigger.payload_json.tag }}",
                "group": "cliproxy-usage",
                "channel": "{{ trigger.payload_json.channel }}",
                "importance": "{{ trigger.payload_json.importance }}",
                # Deliver at once: without these Android holds the message
                # while the phone is idle (the Companion app's docs).
                "priority": "high",
                "ttl": 0,
                "notification_icon": "mdi:gauge",
                **({"clickAction": STATUS_URL} if STATUS_URL else {}),
                # Agent changes carry undo_id: an Undo button (see the automation below).
                "actions": "{{ [{'action': '" + UNDO_PREFIX + "' ~ trigger.payload_json.undo_id, "
                           "'title': 'Undo'}] if trigger.payload_json.undo_id is defined else [] }}",
            },
        }}],
    }
    undo = {
        "alias": "CLIProxy usage undo",
        "description": "Sends a tapped Undo on an agent-change notification back to cliproxy-usage "
                       "(ha-listen, home_assistant.py).",
        "mode": "queued",
        "triggers": [{"trigger": "event", "event_type": "mobile_app_notification_action"}],
        "conditions": [{"condition": "template", "value_template":
                        "{{ (trigger.event.data.action | default('')).startswith('" + UNDO_PREFIX + "') }}"}],
        "actions": [{"action": "mqtt.publish", "data": {
            "topic": "cliproxy/usage/command",
            "payload": "{{ {'undo': trigger.event.data.action[" + str(len(UNDO_PREFIX)) + ":]} | to_json }}",
        }}],
    }
    for key, body in ((AUTOMATION_ID, config), (UNDO_AUTOMATION_ID, undo)):
        reply = requests.post(f"{HA}/api/config/automation/config/{key}", json=body, timeout=30,
                              headers={"Authorization": f"Bearer {os.environ['HASS_TOKEN']}"})
        reply.raise_for_status()
        print(f"automation {key} saved ({reply.json().get('result')})")


def main():
    if len(sys.argv) < 2 or "HASS_TOKEN" not in os.environ:
        sys.exit(__doc__)
    command = sys.argv[1]
    if command == "automation":
        if len(sys.argv) != 3:
            sys.exit("usage: automation notify.mobile_app_NAME")
        automation(sys.argv[2])
        return
    ws = WS(os.environ["HASS_TOKEN"])
    {"inspect": inspect, "broker-login": broker_login}.get(command, lambda _: sys.exit(__doc__))(ws)


if __name__ == "__main__":
    main()
