#!/usr/bin/env python3
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from dataclasses import asdict, dataclass, field

import slixmpp


@dataclass
class ProbeResult:
    auth_failed: bool = False
    sent: bool = False
    received: list[dict[str, str]] = field(default_factory=list)


class ProbeClient(slixmpp.ClientXMPP):
    def __init__(
        self,
        *,
        jid: str,
        password: str,
        target: str,
        body: str,
        wait_seconds: float,
        result: ProbeResult,
        send_message: bool,
    ) -> None:
        super().__init__(jid, password)
        self.target = target
        self.body = body
        self.wait_seconds = wait_seconds
        self.result = result
        self.send_message_enabled = bool(send_message)
        self.register_plugin("xep_0030")
        self.register_plugin("xep_0280")
        self.register_plugin("xep_0199")
        self.use_ipv6 = False
        self.add_event_handler("session_start", self.session_start)
        self.add_event_handler("message", self.on_message)
        self.add_event_handler("carbon_received", self.on_carbon_received)
        self.add_event_handler("carbon_sent", self.on_carbon_sent)
        self.add_event_handler("failed_all_auth", self.on_auth_fail)

    async def session_start(self, _event) -> None:
        self.send_presence()
        await self.get_roster()
        try:
            await self["xep_0280"].enable()
        except Exception:
            pass
        if self.send_message_enabled:
            self.send_message(mto=self.target, mbody=self.body, mtype="chat")
            self.result.sent = True
        await asyncio.sleep(self.wait_seconds)
        self.disconnect()

    def _record_message(self, msg, *, event_kind: str) -> None:
        body = str(msg.get("body") or "")
        reply = msg.xml.find(".//{urn:xmpp:reply:0}reply")
        fallback = msg.xml.find(".//{urn:xmpp:fallback:0}fallback")
        reactions = msg.xml.find(".//{urn:xmpp:reactions:0}reactions")
        attachment = msg.xml.find(".//{urn:xmpp:attachments}attachment")
        if not body and reply is None and reactions is None and attachment is None:
            return
        entry = {
            "event": event_kind,
            "from": str(msg.get("from") or ""),
            "id": str(msg.get("id") or ""),
            "body": body,
        }
        if reply is not None:
            entry["reply_id"] = str(reply.attrib.get("id") or "")
            entry["reply_to"] = str(reply.attrib.get("to") or "")
        if fallback is not None:
            body_range = fallback.find("{urn:xmpp:fallback:0}body")
            entry["fallback_for"] = str(fallback.attrib.get("for") or "")
            entry["fallback_start"] = str(
                (body_range.attrib.get("start") if body_range is not None else "") or ""
            )
            entry["fallback_end"] = str(
                (body_range.attrib.get("end") if body_range is not None else "") or ""
            )
        if reactions is not None:
            entry["reaction_target_id"] = str(reactions.attrib.get("id") or "")
            entry["reaction_emojis"] = [
                str(child.text or "")
                for child in reactions.findall("{urn:xmpp:reactions:0}reaction")
            ]
        if attachment is not None:
            entry["attachment_url"] = str(attachment.attrib.get("url") or "")
            entry["attachment_filename"] = str(attachment.attrib.get("filename") or "")
        self.result.received.append(
            entry
        )

    def on_message(self, msg) -> None:
        self._record_message(msg, event_kind="message")

    def on_carbon_received(self, msg) -> None:
        self._record_message(msg, event_kind="carbon_received")

    def on_carbon_sent(self, msg) -> None:
        self._record_message(msg, event_kind="carbon_sent")

    def on_auth_fail(self, _event) -> None:
        self.result.auth_failed = True


async def run_probe(args: argparse.Namespace) -> ProbeResult:
    result = ProbeResult()
    client = ProbeClient(
        jid=args.jid,
        password=args.password,
        target=args.to,
        body=args.body,
        wait_seconds=args.wait,
        result=result,
        send_message=not bool(args.listen_only),
    )
    connect_task = client.connect(args.host, args.port)
    await asyncio.wait_for(connect_task, timeout=args.connect_timeout)
    await asyncio.wait_for(
        client.disconnected, timeout=args.connect_timeout + args.wait + 5
    )
    return result


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Minimal async XMPP probe for sending one message and collecting replies."
    )
    parser.add_argument("--jid", required=True, help="Full XMPP JID, optionally with resource")
    parser.add_argument("--password", required=True, help="Password for the XMPP account")
    parser.add_argument("--to", required=True, help="Recipient JID")
    parser.add_argument("--body", default="", help="Message body to send")
    parser.add_argument(
        "--listen-only",
        action="store_true",
        help="Connect and collect inbound messages without sending anything",
    )
    parser.add_argument("--host", default="localhost", help="XMPP c2s host")
    parser.add_argument("--port", type=int, default=5222, help="XMPP c2s port")
    parser.add_argument(
        "--wait",
        type=float,
        default=6.0,
        help="Seconds to wait for replies before disconnecting",
    )
    parser.add_argument(
        "--connect-timeout",
        type=float,
        default=10.0,
        help="Seconds to allow for connect/auth",
    )
    args = parser.parse_args()
    try:
        result = asyncio.run(run_probe(args))
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}))
        return 1

    print(json.dumps({"ok": True, **asdict(result)}, ensure_ascii=True))
    if result.auth_failed:
        return 2
    if not result.sent and not args.listen_only:
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
