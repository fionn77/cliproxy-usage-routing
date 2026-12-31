import copy
import json
import socket
import struct
import threading
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from usage_controller import home_assistant as ha, mqtt

NOW = datetime(2026, 10, 17, 9, 0, tzinfo=timezone.utc)


def acct(name, five=80.0, week=70.0, stopped=False, enabled=True, klass="ok", preferred=False, **extra):
    return {"account": name, "enabled": enabled, "stopped": stopped, "class": klass, "preferred": preferred,
            "five_pct": five, "week_pct": week, "rank": "1", "limit": "", "reasons": [],
            "five_reset_iso": "2026-10-17T11:20:00+00:00", "week_reset_iso": "2026-10-22T16:00:00+00:00",
            "stopped_until": "", "five_pace": {"label": "On pace"}, "week_pace": {"label": "Under pace"}, **extra}


def status(*providers):
    return {"usage_checked_at": NOW.isoformat(),
            "providers": [{"name": name, "accounts": list(accounts)} for name, accounts in providers]}


def base():
    return status(("claude", [acct("claude-work", preferred=True), acct("claude-gmail", 100.0, 100.0)]),
                  ("codex", [acct("codex-plus", 97.0, 40.0, preferred=True)]))


class Packets(unittest.TestCase):
    def test_remaining_length_and_connect(self):
        self.assertEqual(mqtt._varint(0), b"\x00")
        self.assertEqual(mqtt._varint(321), b"\xc1\x02")
        self.assertEqual(mqtt._varint(16384), b"\x80\x80\x01")
        p = mqtt.connect_packet("id", "user", "pw")
        self.assertEqual(p[0], 0x10)
        self.assertEqual(p[2:10], b"\x00\x04MQTT\x04\xc2")  # level 4; user, password, clean session

    def test_publish_flags(self):
        self.assertEqual(mqtt.publish_packet("t", b"x", retain=True)[0], 0x31)
        p = mqtt.publish_packet("t", b"x", qos=1, packet_id=7)
        self.assertEqual(p[0], 0x32)
        self.assertEqual(p[5:7], b"\x00\x07")


class FakeBroker(threading.Thread):
    """Accepts one client; records publishes; refuses a wrong password."""

    def __init__(self, password="pw"):
        super().__init__(daemon=True)
        self.server = socket.socket()
        self.server.bind(("127.0.0.1", 0))
        self.server.listen(1)
        self.port = self.server.getsockname()[1]
        self.password, self.published = password, []
        self.start()

    def run(self):
        conn, _ = self.server.accept()
        client = mqtt.Client("x")
        client.sock = conn
        kind, body = client._packet()
        _, rest = body[:10], body[10:]
        fields = []
        while rest:
            n = struct.unpack("!H", rest[:2])[0]
            fields.append(rest[2:2 + n].decode())
            rest = rest[2 + n:]
        conn.sendall(b"\x20\x02\x00" + (b"\x00" if fields[-1] == self.password else b"\x04"))
        while True:
            try:
                kind, body = client._packet()
            except mqtt.MQTTError:
                break
            if kind >> 4 == 14:
                break
            n = struct.unpack("!H", body[:2])[0]
            topic, rest = body[2:2 + n].decode(), body[2 + n:]
            qos = (kind >> 1) & 3
            if qos:
                conn.sendall(b"\x40\x02" + rest[:2])
                rest = rest[2:]
            self.published.append((topic, rest.decode(), bool(kind & 1), qos))
        conn.close()


class ClientRoundTrip(unittest.TestCase):
    def test_publish_retained_and_qos1(self):
        broker = FakeBroker()
        client = mqtt.Client("127.0.0.1", broker.port, timeout=5)
        client.connect("cid", "user", "pw")
        client.publish("a/b", "{}", retain=True)
        client.publish("a/event", "hi", qos=1)
        client.close()
        broker.join(5)
        self.assertEqual(broker.published, [("a/b", "{}", True, 0), ("a/event", "hi", False, 1)])

    def test_bad_password_is_reported(self):
        broker = FakeBroker()
        client = mqtt.Client("127.0.0.1", broker.port, timeout=5)
        with self.assertRaisesRegex(mqtt.MQTTError, "bad user name or password"):
            client.connect("cid", "user", "wrong")
        client.close()


class Subscribe(unittest.TestCase):
    def test_subscribe_receives_and_acknowledges(self):
        server = socket.socket()
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        seen = {}

        def broker():
            conn, _ = server.accept()
            peer = mqtt.Client("x")
            peer.sock = conn
            peer._packet()                                         # CONNECT
            conn.sendall(b"\x20\x02\x00\x00")
            kind, body = peer._packet()                            # SUBSCRIBE
            seen["subscribe"] = (kind, body[4:4 + struct.unpack("!H", body[2:4])[0]].decode())
            conn.sendall(b"\x90\x03" + body[:2] + b"\x01")
            topic = b"cliproxy/usage/command"
            payload = b'{"undo": "abc"}'
            conn.sendall(mqtt.packet(0x32, struct.pack("!H", len(topic)) + topic + b"\x00\x07" + payload))
            seen["puback"] = peer._packet()
            conn.close()

        thread = threading.Thread(target=broker, daemon=True)
        thread.start()
        client = mqtt.Client("127.0.0.1", server.getsockname()[1], timeout=5)
        client.connect("cid", "user", "pw")
        client.subscribe("cliproxy/usage/command")
        messages = client.messages(ping_seconds=5)
        self.assertEqual(next(messages), ("cliproxy/usage/command", b'{"undo": "abc"}'))
        with self.assertRaises(mqtt.MQTTError):
            next(messages)                                     # the broker closed the connection
        client.close()
        thread.join(5)
        server.close()
        self.assertEqual(seen["subscribe"], (0x82, "cliproxy/usage/command"))
        self.assertEqual(seen["puback"], (0x40, b"\x00\x07"))


class Model(unittest.TestCase):
    def test_statuses_and_summary(self):
        s = status(("codex", [acct("codex-plus", 97.0, 0.0, klass="exhausted"),
                              acct("codex-team", stopped=True, enabled=False, reasons=["limit: 5h left 9% < 10%"],
                                   stopped_until="2026-10-17T11:20:00+00:00"),
                              acct("codex-old", enabled=False), acct("codex-pro", 55.0, 30.0)]))
        p = ha.model(s)["codex"]
        self.assertEqual([a["status"] for a in p["accounts"].values()], ["used_up", "paused", "off", "available"])
        self.assertEqual(p["accounts"]["codex-plus"]["back_at"], "2026-10-22T16:00:00+00:00")  # the spent week
        self.assertEqual(p["accounts"]["codex-team"]["back_at"], "2026-10-17T11:20:00+00:00")
        self.assertEqual(p["accounts"]["codex-pro"]["left"], 30.0)
        self.assertEqual((p["available"], p["routing"], p["next_back_account"]), (1, "codex-pro", "codex-team"))
        self.assertEqual(p["summary"], "plus used up · team paused · old off · pro 30%")

    def test_signed_out_and_ended_accounts_read_differently_from_switched_off(self):
        s = status(("claude", [acct("claude-gmail", None, None, enabled=False, access="refresh-revoked"),
                               acct("claude-team", None, None, enabled=False, access="access-ended"),
                               acct("claude-old", enabled=False), acct("claude-work", 55.0, 30.0)]))
        p = ha.model(s)["claude"]
        self.assertEqual([(a["status"], a["access"]) for a in p["accounts"].values()],
                         [("off", "signed_out"), ("off", "access_ended"), ("off", "ok"), ("available", "ok")])
        self.assertEqual(p["summary"], "gmail signed out · team no access · old off · work 30%")
        self.assertEqual(ha.states(ha.model(s))["cliproxy/usage/account/claude_gmail"]["access"], "signed_out")

    def test_routing_falls_back_to_the_first_tier_and_resets_round_to_minutes(self):
        s = status(("claude", [acct("claude-gmail", None, None, rank="2"),
                               acct("claude-work", rank="1", five_reset_iso="2026-10-17T11:19:59.6+00:00")]))
        p = ha.model(s)["claude"]
        self.assertEqual(p["routing"], "claude-work")
        self.assertFalse(p["accounts"]["claude-work"]["routing"])  # no fresh decision to highlight
        self.assertEqual(p["accounts"]["claude-work"]["five_reset"], "2026-10-17T11:20:00+00:00")

    def test_card_fields(self):
        a = acct("claude-work", five_limit={"on": True, "value": 10}, week_limit={"on": False, "value": 15},
                 five_pace={"state": "ahead", "label": "Over pace", "time_left": 79.9}, position=2)
        row = ha.model(status(("claude", [a])))["claude"]["accounts"]["claude-work"]
        self.assertEqual((row["five_limit"], row["week_limit"], row["five_even"], row["five_pace_state"], row["position"]),
                         (10, None, 79.9, "ahead", 2))

    @mock.patch.object(ha, "can_draw", return_value=True)
    def test_discovery_names_and_expiry(self, _):
        configs = ha.discovery(ha.model(base()))
        c = configs["homeassistant/sensor/cliproxy_claude_work/five_left/config"]
        self.assertEqual((c["name"], c["device"]["name"], c["unit_of_measurement"]), ("5h left", "CLIProxy claude-work", "%"))
        self.assertEqual(c["state_topic"], "cliproxy/usage/account/claude_work")
        self.assertEqual(c["expire_after"], ha.EXPIRE)
        self.assertEqual(configs["homeassistant/sensor/cliproxy_codex/summary/config"]["device"]["name"], "CLIProxy Codex")
        self.assertEqual(len(configs), 2 * 6 + 3 * 7)
        access = configs["homeassistant/sensor/cliproxy_claude_work/access/config"]
        self.assertEqual((access["name"], access["options"]), ("Access", ["ok", "signed_out", "access_ended"]))
        self.assertEqual(ha.image_discovery()["homeassistant/image/cliproxy_usage/cards/config"]["content_type"], "image/png")


class Events(unittest.TestCase):
    def after(self, change):
        s = base()
        change(s)
        return ha.model(s)

    def kinds(self, change):
        return [(e["kind"], e.get("account") or e.get("provider")) for e in ha.events(ha.model(base()), self.after(change), NOW)]

    def test_quiet_when_nothing_changes_or_usage_moves(self):
        def drift(s):
            s["providers"][0]["accounts"][0]["five_pct"] = 12.0
        self.assertEqual(self.kinds(lambda s: None), [])
        self.assertEqual(self.kinds(drift), [])

    def test_account_paused_and_used_up(self):
        def pause(s):
            s["providers"][0]["accounts"][0].update(stopped=True, enabled=False, five_pct=9.0,
                                                     reasons=["limit: 5h left 9% < 10%"],
                                                     stopped_until="2026-10-17T11:20:00+00:00")
        events = ha.events(ha.model(base()), self.after(pause), NOW)
        self.assertEqual([e["kind"] for e in events], ["account_paused"])
        self.assertEqual(events[0]["message"], "5h left 9% < 10%. Back 13:20.")  # Berlin time, today
        self.assertEqual(events[0]["tag"], "cliproxy-claude_work")

        def spend(s):
            s["providers"][0]["accounts"][1].update(klass="exhausted", week_pct=0.0)
            s["providers"][0]["accounts"][1]["class"] = "exhausted"
        events = ha.events(ha.model(base()), self.after(spend), NOW)
        self.assertEqual(events[0]["message"], "Weekly allowance used up. Resets Thu 18:00.")

    def test_account_back(self):
        def paused(s):
            s["providers"][0]["accounts"][0].update(stopped=True, enabled=False)
        before = self.after(paused)
        events = ha.events(before, ha.model(base()), NOW)
        self.assertEqual([(e["kind"], e["message"]) for e in events], [("account_back", "5h 80% left, week 70% left.")])

    def test_back_only_when_both_windows_have_room(self):
        def gmail(**fields):
            def change(s):
                s["providers"][0]["accounts"][1].update(**fields)
            return self.after(change)
        used_up = gmail(**{"class": "exhausted", "five_pct": 0.0, "week_pct": 0.0})
        # The 5-hour window resets, the week is still used up; the proxy calls it cooling.
        cooling = gmail(**{"class": "cooling", "five_pct": 100.0, "week_pct": 0.0})
        self.assertEqual(ha.events(used_up, cooling, NOW), [])
        self.assertFalse(cooling["claude"]["accounts"]["claude-gmail"]["routing"])
        unknown = gmail(**{"five_pct": None, "week_pct": None})
        self.assertEqual(ha.events(cooling, unknown, NOW), [])  # a failed usage check keeps waiting
        again = gmail(**{"class": "exhausted", "five_pct": 100.0, "week_pct": 0.0})
        self.assertEqual(ha.events(unknown, again, NOW), [])     # and is not "used up" a second time
        back = ha.model(base())
        events = ha.events(again, back, NOW)
        self.assertEqual([(e["kind"], e["message"]) for e in events],
                         [("account_back", "5h 100% left, week 100% left.")])

    def test_provider_stays_down_while_its_only_account_is_spent(self):
        def codex(**fields):
            def change(s):
                s["providers"][1]["accounts"][0].update(**fields)
            return self.after(change)
        down = codex(**{"class": "exhausted", "five_pct": 0.0})
        cooling = codex(**{"class": "cooling", "five_pct": 0.0})
        self.assertEqual(cooling["codex"]["available"], 0)
        self.assertEqual(cooling["codex"]["next_back"], "2026-10-17T11:20:00+00:00")
        self.assertEqual(ha.events(down, cooling, NOW), [])

    def test_provider_down_replaces_account_events_and_comes_back(self):
        def down(s):
            s["providers"][1]["accounts"][0].update(klass="exhausted", five_pct=0.0)
            s["providers"][1]["accounts"][0]["class"] = "exhausted"
        after = self.after(down)
        events = ha.events(ha.model(base()), after, NOW)
        self.assertEqual([(e["kind"], e["importance"]) for e in events], [("provider_down", "high")])
        self.assertEqual(events[0]["message"], "Requests stop until 13:20 (codex-plus).")
        events = ha.events(after, ha.model(base()), NOW)
        self.assertEqual([e["kind"] for e in events], ["provider_up"])
        self.assertEqual(events[0]["message"], "Routing to codex-plus: 40% left.")

    def test_accounts_switched_off_by_hand_stay_quiet(self):
        def off(s):
            for a in s["providers"][1]["accounts"]:
                a["enabled"] = False
        self.assertEqual(self.kinds(off), [])


class FakeClient:
    def __init__(self, fail=False):
        self.fail, self.published, self.connects = fail, [], 0

    def connect(self, *args):
        self.connects += 1
        if self.fail:
            raise mqtt.MQTTError("down")

    def publish(self, topic, payload, retain=False, qos=0):
        self.published.append((topic, payload, retain, qos))

    def close(self):
        pass


class Publishing(unittest.TestCase):
    def test_without_pillow_everything_but_the_image_is_sent(self):
        with mock.patch.object(ha, "can_draw", return_value=False):
            client = FakeClient()
            state = ha.run(base(), {}, NOW, client, ("u", "p"))
            topics = [t for t, *_ in client.published]
            self.assertIn("cliproxy/usage/account/claude_work", topics)
            self.assertFalse([t for t in topics if "/image/" in t or t == ha.IMAGE_TOPIC])
            client = FakeClient()
            ha.run(base(), state, NOW + timedelta(seconds=15), client, ("u", "p"))
            self.assertEqual((client.connects, client.published), (0, []))

    @unittest.skipUnless(ha.can_draw(), "the widget image needs Pillow and the DejaVu fonts")
    def test_first_run_sends_everything_without_events_then_only_changes(self):
        client = FakeClient()
        state = ha.run(base(), {}, NOW, client, ("u", "p"))
        topics = [t for t, *_ in client.published]
        self.assertEqual(len(topics), 34 + 5 + 1)
        self.assertTrue(all(t.startswith("homeassistant/") for t in topics[:32]))  # discovery first
        self.assertNotIn(ha.EVENT_TOPIC, topics)
        image = next(p for t, p, *_ in client.published if t == ha.IMAGE_TOPIC)
        self.assertTrue(image.startswith(b"\x89PNG"))

        client = FakeClient()
        state = ha.run(base(), state, NOW + timedelta(seconds=15), client, ("u", "p"))
        self.assertEqual((client.connects, client.published), (0, []))

        changed = base()
        changed["providers"][0]["accounts"][0]["five_pct"] = 50.0
        client = FakeClient()
        state = ha.run(changed, state, NOW + timedelta(seconds=30), client, ("u", "p"))
        # The account, its provider's summary ("work 50% · gmail 100%") and the redrawn cards.
        self.assertEqual([t for t, *_ in client.published],
                         ["cliproxy/usage/provider/claude", "cliproxy/usage/account/claude_work", ha.IMAGE_TOPIC])

        later = copy.deepcopy(changed)
        later["usage_checked_at"] = (NOW + timedelta(minutes=5)).isoformat()  # only the check time moved
        client = FakeClient()
        state = ha.run(later, state, NOW + timedelta(minutes=5), client, ("u", "p"))
        self.assertNotIn(ha.IMAGE_TOPIC, [t for t, *_ in client.published])
        client = FakeClient()
        ha.run(later, state, NOW + timedelta(seconds=30 + ha.IMAGE_REFRESH), client, ("u", "p"))
        self.assertIn(ha.IMAGE_TOPIC, [t for t, *_ in client.published])

    def test_heartbeat_event_and_removed_account(self):
        state = ha.run(base(), {}, NOW, FakeClient(), ("u", "p"))
        later = base()
        later["providers"][0]["accounts"].pop(1)  # claude-gmail removed
        later["providers"][0]["accounts"][0].update(stopped=True, enabled=False)
        client = FakeClient()
        ha.run(later, state, NOW + timedelta(seconds=ha.HEARTBEAT), client, ("u", "p"))
        sent = {t: (p, r, q) for t, p, r, q in client.published}
        self.assertEqual(sent["homeassistant/sensor/cliproxy_claude_gmail/five_left/config"], ("", True, 0))
        self.assertIn("cliproxy/usage/account/codex_plus", sent)  # unchanged, re-sent as heartbeat
        self.assertEqual(json.loads(sent[ha.EVENT_TOPIC][0])["kind"], "provider_down")  # work was the last one
        self.assertEqual(sent[ha.EVENT_TOPIC][1:], (False, 1))

    def test_failure_keeps_the_previous_state(self):
        state = ha.run(base(), {}, NOW, FakeClient(), ("u", "p"))
        changed = copy.deepcopy(base())
        changed["providers"][0]["accounts"][0].update(stopped=True, enabled=False)
        with self.assertRaises(mqtt.MQTTError):
            ha.run(changed, state, NOW, FakeClient(fail=True), ("u", "p"))
        client = FakeClient()
        ha.run(changed, state, NOW, client, ("u", "p"))  # the event is retried
        self.assertIn(ha.EVENT_TOPIC, [t for t, *_ in client.published])


if __name__ == "__main__":
    unittest.main()


class Places(unittest.TestCase):
    def test_places_pass_through(self):
        status = {"providers": [{"name": "claude", "accounts": [
            {"account": "claude-gmail", "stopped": False, "enabled": True, "class": "ok", "five_place": 1, "week_place": 2}]}]}
        a = ha.model(status)["claude"]["accounts"]["claude-gmail"]
        self.assertEqual((a["five_place"], a["week_place"]), (1, 2))
