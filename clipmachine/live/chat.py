"""Read-only Twitch chat over IRC (anonymous: no account, no API key).

Twitch allows anonymous read-only connections with a `justinfan<number>` nick.
"""
from __future__ import annotations

import logging
import random
import re
import socket
import ssl
import threading
import time
from typing import Callable, Optional

log = logging.getLogger(__name__)

HOST, PORT = "irc.chat.twitch.tv", 6697
_PRIVMSG = re.compile(r"^:(?P<user>[^!\s]+)!\S+ PRIVMSG #\S+ :(?P<text>.*)$")


def parse_privmsg(line: str) -> Optional[tuple[str, str]]:
    """IRC line -> (user, message) for chat messages, else None. Handles optional IRCv3 tags."""
    if line.startswith("@"):
        _, _, line = line.partition(" ")
    m = _PRIVMSG.match(line)
    return (m.group("user"), m.group("text")) if m else None


class TwitchChat(threading.Thread):
    def __init__(self, channel: str, on_message: Callable[[float, str], None], stop: threading.Event):
        super().__init__(name=f"twitch-chat-{channel}", daemon=True)
        self.channel = channel.lower().lstrip("#")
        self.on_message = on_message
        self.stop_event = stop
        self.connected = False
        self.messages = 0

    def run(self) -> None:
        backoff = 2.0
        while not self.stop_event.is_set():
            sock = None
            try:
                raw = socket.create_connection((HOST, PORT), timeout=20)
                sock = ssl.create_default_context().wrap_socket(raw, server_hostname=HOST)
                nick = f"justinfan{random.randint(10000, 99999)}"
                sock.sendall(f"PASS SCHMOOPIIE\r\nNICK {nick}\r\nJOIN #{self.channel}\r\n".encode())
                sock.settimeout(1.0)
                buf, last = b"", time.time()
                while not self.stop_event.is_set():
                    try:
                        data = sock.recv(8192)
                    except socket.timeout:
                        if time.time() - last > 400:  # Twitch PINGs every ~5 min
                            raise ConnectionError("chat went silent")
                        continue
                    if not data:
                        raise ConnectionError("chat connection closed")
                    last = time.time()
                    buf += data
                    while b"\r\n" in buf:
                        line, buf = buf.split(b"\r\n", 1)
                        text = line.decode("utf-8", "replace")
                        if text.startswith("PING"):
                            sock.sendall(b"PONG :tmi.twitch.tv\r\n")
                            continue
                        if " 366 " in text:  # end of NAMES list: we're in the channel
                            self.connected = True
                        msg = parse_privmsg(text)
                        if msg:
                            self.messages += 1
                            self.on_message(time.time(), msg[1])
                backoff = 2.0
            except Exception as e:
                self.connected = False
                log.warning("twitch chat #%s: %s (reconnecting in %.0fs)", self.channel, e, backoff)
                self.stop_event.wait(backoff)
                backoff = min(60.0, backoff * 2)
            finally:
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass
        self.connected = False
