"""Gateway-generation proxy for the hub-owned Matrix transport."""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from typing import Any, Dict, Optional

from gateway.overlap_restart import overlap_attachment
from gateway.platforms.base import SendResult
from hermes_constants import get_hermes_home
from plugins.platforms.discord.hub_client import HubSocketClientMixin
from plugins.platforms.matrix.adapter import MatrixAdapter

logger = logging.getLogger(__name__)

_MATRIX_SCOPE_KEYS = (
    "MATRIX_HOMESERVER", "MATRIX_ACCESS_TOKEN", "MATRIX_USER_ID", "MATRIX_PASSWORD",
    "MATRIX_DEVICE_ID", "MATRIX_E2EE_MODE", "MATRIX_ENCRYPTION",
    "MATRIX_RECOVERY_KEY", "MATRIX_RECOVERY_KEY_OUTPUT_FILE", "MATRIX_PROXY",
    "MATRIX_MAX_MESSAGE_LENGTH", "MATRIX_ROOM_IDENTITY_TTL_SECONDS",
    "MATRIX_ALLOW_ROOM_MENTIONS", "MATRIX_AUTO_THREAD", "MATRIX_DM_AUTO_THREAD",
    "MATRIX_DM_MENTION_THREADS", "MATRIX_SESSION_SCOPE", "MATRIX_PROCESS_NOTICES",
    "MATRIX_REACTIONS", "MATRIX_ALLOWED_USERS", "MATRIX_ALLOWED_ROOMS",
    "MATRIX_FREE_RESPONSE_ROOMS", "MATRIX_IGNORE_USER_PATTERNS",
    "MATRIX_REQUIRE_MENTION", "MATRIX_THREAD_REQUIRE_MENTION",
    "MATRIX_MAX_MEDIA_BYTES", "MATRIX_ALLOW_PUBLIC_ROOMS",
    "MATRIX_ALLOW_ALL_USERS", "GATEWAY_ALLOW_ALL_USERS",
)


class MatrixHubClientAdapter(HubSocketClientMixin, MatrixAdapter):
    """Keep prompt/session state locally; never open Matrix sync or crypto locally."""

    _hub_label = "Matrix hub"
    _hub_version_field = "_matrix_hub_version"
    _hub_version_handoff_field = "_matrix_hub_version_handoffs"

    @staticmethod
    def _attach_secret_scope() -> Dict[str, str]:
        from agent.secret_scope import (
            build_profile_secret_scope,
            reset_secret_scope,
            set_secret_scope,
        )
        from gateway.platforms._shared import get_scoped_secret
        from hermes_constants import get_process_hermes_home

        secrets = build_profile_secret_scope(get_hermes_home())
        scope_token = None
        if get_hermes_home().resolve() != get_process_hermes_home().resolve():
            scope_token = set_secret_scope(secrets)
        try:
            # Explicit empty values are meaningful: they prevent a hub-side scoped
            # miss from borrowing the hub process's default-profile environment.
            for name in _MATRIX_SCOPE_KEYS:
                existing = secrets.get(name) or ""
                secrets[name] = str(get_scoped_secret(name, existing) or existing or "")
            return secrets
        finally:
            if scope_token is not None:
                reset_secret_scope(scope_token)

    def _resolved_hub_config(self) -> Dict[str, Any]:
        data = self.config.to_dict()
        extra = dict(data.get("extra") or {})
        extra.update({
            "homeserver": self._homeserver,
            "user_id": self._user_id,
            "password": self._password,
            "device_id": self._device_id,
            "e2ee_mode": self._e2ee_mode,
        })
        data["extra"] = extra
        data["token"] = self._access_token
        return data

    async def connect(self, *, is_reconnect: bool = False) -> bool:
        self._overlap_successor_ready = False
        if self._writer is not None:
            await self._close_socket()
        try:
            await self._open_socket()
            self._read_task = asyncio.create_task(self._read_loop())
            from hermes_cli.config_effective import load_user_config_effective

            profile_routes = (load_user_config_effective().get("gateway") or {}).get("profile_routes") or []
            result = await self._call("attach", {
                "platform": "matrix",
                "generation_id": self._generation_id,
                "profile": self._owner_profile or "default",
                "profile_routes": profile_routes,
                "config": self._resolved_hub_config(),
                "hermes_home": str(get_hermes_home()),
                "secret_scope": self._attach_secret_scope(),
                **overlap_attachment(),
            })
            self.hub_pid = int(result["pid"])
            self._token_key = str(result.get("token_key") or "")
            prompt_event_ids = set(self._model_picker_prompts_by_event)
            prompt_event_ids.update(self._choice_picker_prompts_by_event)
            for event_id in prompt_event_ids:
                await self._call("register_matrix_prompt", {"event_id": event_id})
            if self._read_task is None or self._read_task.done():
                raise ConnectionError("Matrix hub connection closed during attach")
            self._client = object()  # public prompt methods require a connected sentinel
            self._closing = False
            self._mark_connected()
            logger.info(
                "[%s] Attached generation %s to Matrix hub pid %s",
                self.name, self._generation_id, self.hub_pid,
            )
            return True
        except Exception as exc:
            self._client = None
            self._set_fatal_error(
                "matrix_hub_unavailable",
                f"Matrix hub unavailable at {self._socket_path}: {exc}",
                retryable=True,
            )
            logger.error("[%s] Matrix hub attach failed: %s", self.name, exc)
            await self._close_socket()
            return False

    async def disconnect(self) -> None:
        await super().disconnect()
        await MatrixAdapter.disconnect(self)

    def _on_hub_connection_lost(self) -> None:
        self._client = None

    async def _platform_control(self, method: Any, params: Dict[str, Any]) -> Any:
        if method != "matrix_reaction":
            return await super()._platform_control(method, params)
        event = SimpleNamespace(**(params.get("event") or {}))
        await MatrixAdapter._on_reaction(self, event)
        content = getattr(event, "content", {})
        relates_to = (content.get("m.relates_to", {}) if isinstance(content, dict)
                      else getattr(content, "relates_to", {}))
        prompt_event_id = (relates_to.get("event_id", "") if isinstance(relates_to, dict)
                           else str(getattr(relates_to, "event_id", "") or ""))
        registries = (self._model_picker_prompts_by_event, self._choice_picker_prompts_by_event)
        return {"prompt_pending": any(prompt_event_id in registry for registry in registries)}

    def get_diagnostics(self) -> Dict[str, Any]:
        if self._writer is None or not self._running:
            return MatrixAdapter.get_diagnostics(self)
        value = self._sync_rpc("get_diagnostics")
        return dict(self._value(value) or {})

    async def send(self, chat_id: str, content: str, reply_to: Optional[str] = None,
                   metadata: Optional[Dict[str, Any]] = None) -> SendResult:
        try:
            return self._send_result(await self._rpc(
                "send", chat_id, content, reply_to=reply_to, metadata=metadata))
        except Exception as exc:
            return SendResult(success=False, error=str(exc), retryable=True)

    async def create_handoff_thread(self, parent_chat_id: str, name: str) -> Optional[str]:
        return self._value(await self._rpc("create_handoff_thread", parent_chat_id, name))

    async def get_chat_info(self, chat_id: str) -> Dict[str, Any]:
        return dict(self._value(await self._rpc("get_chat_info", chat_id)) or {})

    async def send_typing(self, chat_id: str, metadata: Optional[Dict[str, Any]] = None) -> None:
        await self._rpc("send_typing", chat_id, metadata=metadata)

    async def stop_typing(self, chat_id: str) -> None:
        await self._rpc("stop_typing", chat_id)

    async def edit_message(self, chat_id: str, message_id: str, content: str, *,
                           finalize: bool = False) -> SendResult:
        return self._send_result(await self._rpc(
            "edit_message", chat_id, message_id, content, finalize=finalize))

    async def send_image(self, chat_id: str, image_url: str, caption: Optional[str] = None,
                         reply_to: Optional[str] = None, metadata: Optional[Dict[str, Any]] = None) -> SendResult:
        return self._send_result(await self._rpc(
            "send_image", chat_id, image_url, caption=caption, reply_to=reply_to, metadata=metadata))

    async def send_image_file(self, chat_id: str, image_path: str, caption: Optional[str] = None,
                              reply_to: Optional[str] = None, metadata: Optional[Dict[str, Any]] = None) -> SendResult:
        return self._send_result(await self._rpc(
            "send_image_file", chat_id, image_path, caption=caption, reply_to=reply_to, metadata=metadata))

    async def send_multiple_images(self, chat_id: str, images: list, metadata: Optional[dict] = None,
    ) -> SendResult:
        return self._send_result(await self._rpc(
            "send_multiple_images", chat_id, images, metadata=metadata))

    async def send_document(self, chat_id: str, file_path: str, caption: Optional[str] = None,
                            file_name: Optional[str] = None, reply_to: Optional[str] = None,
                            metadata: Optional[dict] = None) -> SendResult:
        return self._send_result(await self._rpc(
            "send_document", chat_id, file_path, caption=caption, file_name=file_name,
            reply_to=reply_to, metadata=metadata))

    async def send_video(self, chat_id: str, video_path: str, caption: Optional[str] = None,
                         reply_to: Optional[str] = None, metadata: Optional[dict] = None) -> SendResult:
        return self._send_result(await self._rpc(
            "send_video", chat_id, video_path, caption=caption, reply_to=reply_to, metadata=metadata))

    async def send_read_receipt(self, room_id: str, event_id: str) -> bool:
        return bool(self._value(await self._rpc("send_read_receipt", room_id, event_id)))

    async def redact_message(self, room_id: str, event_id: str, reason: str = "") -> bool:
        return bool(self._value(await self._rpc("redact_message", room_id, event_id, reason)))

    async def create_room(self, name: str = "", topic: str = "", invite: Optional[list] = None,
                          is_direct: bool = False, preset: str = "private_chat",
                          initial_state: Optional[list[dict]] = None) -> Optional[str]:
        return self._value(await self._rpc(
            "create_room", name=name, topic=topic, invite=invite, is_direct=is_direct,
            preset=preset, initial_state=initial_state))

    async def invite_user(self, room_id: str, user_id: str) -> bool:
        return bool(self._value(await self._rpc("invite_user", room_id, user_id)))

    async def rename_room(self, room_id: str, name: str, *,
                          only_if_current_name: Optional[str] = None) -> bool:
        return bool(self._value(await self._rpc(
            "rename_room", room_id, name, only_if_current_name=only_if_current_name)))

    async def set_presence(self, state: str = "online", status_msg: str = "") -> bool:
        return bool(self._value(await self._rpc("set_presence", state, status_msg)))

    async def _send_reaction(self, room_id: str, event_id: str, emoji: str) -> Optional[str]:
        registries = (
            self._model_picker_prompts_by_event,
            self._choice_picker_prompts_by_event,
        )
        if any(event_id in registry for registry in registries):
            await self._call("register_matrix_prompt", {"event_id": event_id})
        return self._value(await self._rpc("_send_reaction", room_id, event_id, emoji))
