#!/usr/bin/env python3
"""Forward MAX and VK desktop notifications to one private Telegram chat."""

import argparse
import base64
import html
import http.client
import json
import os
import queue
import re
import secrets
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import closing
from pathlib import Path

RULE = "type='method_call',interface='org.freedesktop.Notifications',member='Notify'"
ORIGIN_LINK = re.compile(r'^<a href="([^"]+)">[^<]*</a>$', re.IGNORECASE)
DUPLICATE_WINDOW = 2.0
TELEGRAM_HOST = "api.telegram.org"
PROXY_CONNECT_TIMEOUT = 5
REQUEST_TIMEOUT = 15
SOURCE_BY_DOMAIN = {
    "web.max.ru": "MAX",
    "vk.ru": "VK",
    "m.vk.ru": "VK",
    "web.vk.me": "VK",
    "vk.com": "VK",
    "m.vk.com": "VK",
}


def notification_source(text):
    text = html.unescape(text).strip()
    link = ORIGIN_LINK.fullmatch(text)
    if link:
        text = link.group(1)
    return SOURCE_BY_DOMAIN.get(text.lower().removeprefix("https://").rstrip("/"))


def notification_text(args):
    if len(args) != 8:
        return None
    summary, body, hints = str(args[3]), str(args[4]), args[6]
    origin_line, separator, remainder = body.strip().partition("\n\n")
    source = notification_source(str(hints.get("x-kde-origin-name", "")))
    body_source = notification_source(origin_line)
    if body_source and (source is None or source == body_source):
        body = remainder if separator else ""
        source = body_source
    if source is None:
        return None

    contents = "\n".join(part for part in (summary.strip(), html.unescape(body.strip())) if part)
    return f"{source}\n{contents}" if contents else None


class RecentNotifications:
    def __init__(self):
        self.last_forwarded = {}

    def accept(self, text, now):
        cutoff = now - DUPLICATE_WINDOW
        self.last_forwarded = {
            key: timestamp for key, timestamp in self.last_forwarded.items()
            if timestamp > cutoff
        }
        if text in self.last_forwarded:
            return False
        self.last_forwarded[text] = now
        return True


class TelegramError(Exception):
    def __init__(self, message, retry_after=None):
        super().__init__(message)
        self.retry_after = retry_after


class ProxyUnavailable(Exception):
    pass


def network_error(reason):
    if isinstance(reason, TimeoutError):
        return "Истекло время ожидания соединения."
    if isinstance(reason, socket.gaierror):
        return "Не удалось разрешить сетевой адрес."
    if isinstance(reason, ssl.SSLCertVerificationError):
        return "Не удалось проверить сертификат TLS."
    if isinstance(reason, OSError) and reason.errno is not None:
        return f"{os.strerror(reason.errno)} (errno {reason.errno})."
    return "Соединение прервано или прокси отклонил CONNECT."


def read_proxies(config_dir):
    proxies = []
    for name in ("telegram_proxy", "proxies.txt"):
        try:
            entries = (config_dir / name).read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            continue
        except (OSError, UnicodeError):
            raise TelegramError(f"Не удалось прочитать {name}.", 5) from None
        for line_number, entry in enumerate(entries, 1):
            entry = entry.strip()
            if not entry or entry.startswith("#"):
                continue
            try:
                proxy = urllib.parse.urlsplit(entry)
                if (proxy.scheme != "http" or not proxy.hostname or not proxy.port
                        or proxy.path not in ("", "/") or proxy.query or proxy.fragment
                        or any(character.isspace() or ord(character) < 32 for character in entry)):
                    raise ValueError
            except ValueError:
                raise TelegramError(
                    f"{name}, строка {line_number}. Ожидается адрес HTTP CONNECT вида http://хост:порт."
                ) from None
            proxies.append(proxy)
    return list(dict.fromkeys(proxies))


def proxy_request(proxy, path, data):
    tunnel_headers = {}
    if proxy.username is not None:
        username = urllib.parse.unquote(proxy.username)
        password = urllib.parse.unquote(proxy.password or "")
        credentials = base64.b64encode(f"{username}:{password}".encode()).decode("ascii")
        tunnel_headers["Proxy-Authorization"] = f"Basic {credentials}"

    with closing(http.client.HTTPSConnection(
        proxy.hostname, proxy.port, timeout=PROXY_CONNECT_TIMEOUT
    )) as connection:
        connection.set_tunnel(TELEGRAM_HOST, 443, headers=tunnel_headers)
        try:
            connection.connect()
        except (OSError, http.client.HTTPException) as error:
            raise ProxyUnavailable(network_error(error)) from None

        connection.sock.settimeout(REQUEST_TIMEOUT)
        connection.request("POST", path, body=data, headers={"Content-Type": "application/json"})
        with connection.getresponse() as response:
            return response.status, response.read()


def direct_request(path, data):
    request = urllib.request.Request(
        f"https://{TELEGRAM_HOST}{path}", data=data, headers={"Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        with error:
            return error.code, error.read()


def telegram_result(status, body, method):
    if status == 429:
        try:
            delay = max(1, int(json.loads(body)["parameters"]["retry_after"]))
        except (KeyError, TypeError, ValueError):
            delay = 5
        raise TelegramError(f"Telegram вернул HTTP {status}.", delay)
    if not 200 <= status < 300:
        raise TelegramError(f"Telegram вернул HTTP {status}.", 5 if status >= 500 else None)
    try:
        return json.loads(body)["result"]
    except (KeyError, TypeError, ValueError):
        delay = None if method == "sendMessage" else 5
        raise TelegramError(f"Telegram Bot API — {method}. Неожиданный ответ сервера.", delay) from None


class TelegramClient:
    def __init__(self, token, config_dir):
        self.token = token
        self.config_dir = config_dir
        self.preferred_proxy = None

    def request(self, method, **params):
        path = f"/bot{self.token}/{method}"
        data = json.dumps(params).encode()
        proxies = read_proxies(self.config_dir)
        if proxies:
            status, body = self.request_with_proxies(proxies, method, path, data)
        else:
            try:
                status, body = direct_request(path, data)
            except (OSError, http.client.HTTPException) as error:
                reason = error.reason if isinstance(error, urllib.error.URLError) else error
                raise TelegramError(f"Telegram Bot API — {method}. {network_error(reason)}", 5) from None
        return telegram_result(status, body, method)

    def request_with_proxies(self, proxies, method, path, data):
        if self.preferred_proxy in proxies:
            start = proxies.index(self.preferred_proxy)
            proxies = proxies[start:] + proxies[:start]
        for index, proxy in enumerate(proxies):
            try:
                result = proxy_request(proxy, path, data)
            except ProxyUnavailable as error:
                reason = str(error)
            except (OSError, http.client.HTTPException) as error:
                reason = network_error(error)
                if method == "sendMessage":
                    self.preferred_proxy = proxies[(index + 1) % len(proxies)]
                    # Telegram may have accepted the message before the connection failed.
                    raise TelegramError(
                        f"Сбой после подключения к {proxy.hostname}:{proxy.port}. {reason} "
                        "Статус доставки неизвестен. Следующее уведомление пойдёт через резервный прокси."
                    ) from None
            else:
                self.preferred_proxy = proxy
                return result
            print(f"Прокси {proxy.hostname}:{proxy.port} недоступен. {reason}", flush=True)
        self.preferred_proxy = None
        raise TelegramError("Ни один прокси из настроек не подключился к Telegram Bot API.", 5)


def bind_chat(telegram):
    code = "MAX-" + secrets.token_hex(6)
    input(f"Отправь боту в личном чате код {code}, затем нажми Enter здесь. ")
    updates = telegram.request("getUpdates", allowed_updates=["message"])
    for update in updates:
        message = update.get("message", {})
        chat = message.get("chat", {})
        if chat.get("type") == "private" and message.get("text") == code:
            return chat["id"]
    raise TelegramError("Код не найден. Проверь, что он отправлен боту, и запусти скрипт снова.")


def deliver(pending, telegram, chat_id):
    while True:
        message = pending.get()
        for attempt in range(3):
            try:
                telegram.request("sendMessage", chat_id=chat_id, text=message[:4000])
                print("Уведомление отправлено.", flush=True)
                break
            except TelegramError as error:
                print(error, flush=True)
                if error.retry_after is None or attempt == 2:
                    print("Доставка уведомления не подтверждена.", flush=True)
                    break
                time.sleep(error.retry_after)


def monitor(accept):
    try:
        import dbus
        from dbus.mainloop.glib import DBusGMainLoop
        from gi.repository import GLib
    except ImportError:
        raise TelegramError("Для чтения уведомлений установи python3-dbus и python3-gi.") from None

    recent = RecentNotifications()

    def receive(_connection, message):
        if (message.get_interface(), message.get_member()) == (
            "org.freedesktop.Notifications", "Notify"
        ):
            text = notification_text(message.get_args_list())
            if text and recent.accept(text, time.monotonic()):
                accept(text)
            return dbus.lowlevel.HANDLER_RESULT_HANDLED
        return dbus.lowlevel.HANDLER_RESULT_NOT_YET_HANDLED

    try:
        DBusGMainLoop(set_as_default=True)
        connection = dbus.bus.BusConnection(dbus.bus.BUS_SESSION)
        connection.add_message_filter(receive)
        connection.call_blocking(
            "org.freedesktop.DBus", "/org/freedesktop/DBus",
            "org.freedesktop.DBus.Monitoring", "BecomeMonitor", "asu", ([RULE], 0),
        )
        print("Жду уведомления MAX и VK. Для остановки нажми Ctrl+C.", flush=True)
        GLib.MainLoop().run()
    except dbus.DBusException as error:
        raise TelegramError(str(error)) from None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--observe", action="store_true", help="показать MAX и VK в терминале без Telegram")
    mode.add_argument("--bind", action="store_true", help="один раз привязать свой чат")
    mode.add_argument("--check", action="store_true", help="проверить доступ к Telegram и привязанный чат")
    parser.add_argument(
        "--config-dir", type=Path, default=Path(__file__).resolve().parent,
        help="каталог файлов token, chat_id и proxies.txt (по умолчанию рядом со скриптом)",
    )
    options = parser.parse_args()
    try:
        if options.observe:
            monitor(lambda text: print(text, flush=True))
            return
        token = (options.config_dir / "token").read_text(encoding="utf-8").strip()
        if not re.fullmatch(r"\d+:[A-Za-z0-9_-]+", token):
            raise TelegramError("В файле token должна быть одна строка с токеном от BotFather.")
        telegram = TelegramClient(token, options.config_dir)
        chat_path = options.config_dir / "chat_id"
        if options.bind:
            chat_id = bind_chat(telegram)
            with open(chat_path, "w", encoding="utf-8", opener=lambda path, flags: os.open(path, flags, 0o600)) as output:
                output.write(f"{chat_id}\n")
            print("Личный чат сохранён. Теперь запусти скрипт без --bind.")
            return
        if not chat_path.is_file():
            raise TelegramError("Сначала один раз запусти скрипт с параметром --bind.")
        stored_chat = chat_path.read_text(encoding="utf-8").strip()
        if not re.fullmatch(r"[1-9][0-9]*", stored_chat):
            raise TelegramError("Файл chat_id повреждён. Повтори запуск с --bind.")
        chat_id = int(stored_chat)
        if options.check:
            telegram.request("getMe")
            chat = telegram.request("getChat", chat_id=chat_id)
            if chat.get("id") != chat_id or chat.get("type") != "private":
                raise TelegramError("Telegram не подтвердил привязанный личный чат.")
            print("Telegram Bot API доступен. Личный чат подтверждён.")
            return
        pending = queue.Queue()
        threading.Thread(target=deliver, args=(pending, telegram, chat_id), daemon=True).start()
        monitor(pending.put_nowait)
    except (TelegramError, OSError) as error:
        parser.exit(1, f"{error}\n")
    except (KeyboardInterrupt, EOFError):
        print("\nОстановлено.")


if __name__ == "__main__":
    main()
