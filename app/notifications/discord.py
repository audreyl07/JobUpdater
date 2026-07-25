"""Discord notification provider."""

from __future__ import annotations

import json
from dataclasses import dataclass, field 
from logging import Logger, getLogger
from typing import Any, Callable
from urllib import error as urllib_error
from urllib import request as urllib_request
import time 

from app.notifications.exceptions import DiscordNotificationError
from app.notifications.interfaces import NotificationProvider
from app.notifications.models import Notification

Transport = Callable[[str, bytes, float], tuple[int, float | None]]

MAX_EMBEDS_PER_MESSAGE = 10
MAX_RETRIES = 3
DEFAULT_RETRY_WAIT = 1.0


@dataclass(slots=True)
class DiscordProvider(NotificationProvider):
    webhook_url: str
    username: str = "Job Updater"
    avatar_url: str | None = None
    timeout: float = 10.0
    transport: Transport = field(default=None)
    logger: Logger = field(default=None)

    def __post_init__(self) -> None:
        if self.transport is None:
            self.transport = self._default_transport
        if self.logger is None:
            self.logger = getLogger(__name__)

    def send(self, notification: Notification) -> None:
        """Send a single notification (convenience wrapper around send_batch)."""
        self.send_batch([notification])

    def send_batch(self, notifications: list[Notification]) -> None:
        """Send multiple notifications, grouped into as few messages as possible."""
        for chunk in self._chunk(notifications, MAX_EMBEDS_PER_MESSAGE):
            self._send_embeds([self._build_embed(n) for n in chunk])

    def _chunk(self, items: list[Notification], size: int) -> list[list[Notification]]:
        return [items[i:i + size] for i in range(0, len(items), size)]

    def _build_embed(self, notification: Notification) -> dict[str, Any]:
        embed: dict[str, Any] = {"title": notification.title, "description": notification.message}
        if notification.url:
            embed["url"] = notification.url
        if notification.metadata:
            embed["fields"] = [
                {"name": k, "value": v, "inline": False} for k, v in notification.metadata.items()
            ]
        return embed

    def _send_embeds(self, embeds: list[dict[str, Any]]) -> None:
        payload: dict[str, Any] = {"username": self.username, "embeds": embeds}
        if self.avatar_url:
            payload["avatar_url"] = self.avatar_url
        body = json.dumps(payload).encode("utf-8")

        for attempt in range(1, MAX_RETRIES + 2):  # +1 initial try, then retries
            try:
                status_code, retry_after = self.transport(self.webhook_url, body, self.timeout)
            except Exception as exc:  # noqa: BLE001
                self.logger.exception("notification_error", extra={"provider": "discord"})
                raise DiscordNotificationError("Failed to send Discord notification") from exc

            if status_code == 429 and attempt <= MAX_RETRIES:
                wait = retry_after if retry_after is not None else DEFAULT_RETRY_WAIT
                self.logger.warning(
                    "notification_rate_limited",
                    extra={"provider": "discord", "retry_after": wait, "attempt": attempt},
                )
                time.sleep(wait)
                continue

            if status_code < 200 or status_code >= 300:
                self.logger.error(
                    "notification_error",
                    extra={"provider": "discord", "status_code": status_code},
                )
                raise DiscordNotificationError(
                    f"Discord webhook returned unexpected status code: {status_code}"
                )

            self.logger.info(
                "notification_sent", extra={"provider": "discord", "embed_count": len(embeds)}
            )
            return

    def _default_transport(self, url: str, body: bytes, timeout: float) -> tuple[int, float | None]:
        request = urllib_request.Request(
            url=url,
            data=body,
            headers={
                "Content-Type": "application/json",
                "User-Agent": "JobUpdater/1.0 (career site monitor)",
            },
            method="POST",
        )
        try:
            with urllib_request.urlopen(request, timeout=timeout) as response:
                return int(getattr(response, "status", response.getcode())), None
        except urllib_error.HTTPError as exc:
            retry_after = None
            header_value = exc.headers.get("Retry-After") if exc.headers else None
            if header_value is not None:
                try:
                    retry_after = float(header_value)
                except ValueError:
                    retry_after = None
            return int(exc.code), retry_after