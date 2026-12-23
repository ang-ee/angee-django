"""ACP mappings and delivery; the SDK owns requests, schemas and version routing.

A v1 prompt waits for its own retained turn. Both protocols observe committed
settlement, including expiry, even when the terminal notification is lost.
"""

from __future__ import annotations

import asyncio
import logging
import traceback
from abc import ABC, abstractmethod
from collections import Counter
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from functools import wraps
from importlib import metadata
from typing import TYPE_CHECKING, Any

from acp import schema as v1
from acp.connection import StreamDirection, StreamEvent
from acp.exceptions import RequestError
from acp.experimental.v2 import schema as v2
from channels.db import database_sync_to_async
from django.apps import apps
from django.core.exceptions import PermissionDenied
from django.db.models import Q, Subquery
from rebac import evaluator_scope, permission_expression

from angee.agents.models import ACTIVE_TURN_STATUSES, TurnStatus
from angee.agents.protocol import (
    ANGEE_META_KEY,
    TURN_FAILED_STOP_REASON,
    TURN_FAILURE_CODE,
    message_id,
)
from angee.base.exceptions import classify_error
from angee.base.models.identity import instance_from_public_id
from angee.base.pagination import InvalidKeysetCursor, KeysetOrder
from angee.graphql.subscriptions import subscribe

if TYPE_CHECKING:
    from angee.agents.consumers import WebsocketTransport

logger = logging.getLogger(__name__)
SESSION_PAGE_SIZE = 50
ACP_PENDING_RECONCILE_SECONDS = 30
_TRANSCRIPT_BATCH_SIZE = 100
_CURSOR_SALT = "agents.acp.sessions"
_AGENT_DEFAULT = "_agent_default"
_TOOL_PREFIX = "tool:"
STOP_REASONS = {
    str(TurnStatus.COMPLETED): "end_turn",
    str(TurnStatus.CANCELED): "cancelled",
    str(TurnStatus.FAILED): TURN_FAILED_STOP_REASON,
}


def rpc_operation(operation: Callable[..., Any]) -> Any:
    """Keep transport-independent refusals and internal details behind the boundary."""

    @wraps(operation)
    async def guarded(*args: Any, **kwargs: Any) -> Any:
        try:
            with evaluator_scope():
                return await operation(*args, **kwargs)
        except RequestError:
            raise
        except Exception as error:
            refusal = classify_error(error)
            if not refusal.expected:
                logger.error(
                    "Unexpected ACP operation error (%s).\n%s",
                    type(error).__name__,
                    "".join(traceback.format_tb(error.__traceback__)),
                )
                raise RequestError(-32603, refusal.message) from None
            code = -32602 if refusal.code in ("VALIDATION", "BAD_USER_INPUT") else -32000
            raise RequestError(code, refusal.message, {"code": refusal.code}) from None

    return guarded


@dataclass
class _Delivery:
    updates: int = 0
    prompt_sent: bool = False
    status: str = ""
    started: bool = False
    stopping: bool = False
    historical: bool = False
    failure_streamed: bool = False


@dataclass
class _Attachment:
    session: Any
    inspection: bool
    turns: dict[str, _Delivery] = field(default_factory=dict)
    pending: dict[str, Any] = field(default_factory=dict)
    state: tuple[str, str | None] | None = None
    foreground_pk: int | None = None
    config_options: list[dict[str, Any]] | None = None

    def update_inspection(self, inspection: bool) -> bool:
        changed = self.inspection != inspection
        self.inspection = inspection
        return changed

    def observe(self, turn: Any, *, historical: bool = False) -> _Delivery:
        turn_id = str(turn.sqid)
        delivery = self.turns.setdefault(turn_id, _Delivery(historical=historical))
        if delivery.status not in STOP_REASONS:
            self.pending[turn_id] = turn
        return delivery


class SessionAgent(ABC):
    """Shared mapping and per-connection delivery, without session policy."""

    schema: Any
    notification_schema: Any
    config_id_key: str
    boolean_config = True

    def __init__(self, connection: Any, user: Any, agent: Any, transport: WebsocketTransport) -> None:
        self.connection = connection
        self.user = user
        self.agent = agent
        self.transport = transport
        self.session_model = apps.get_model("agents", "AgentSession")
        self.turn_model = apps.get_model("agents", "AgentTurn")
        self.group_model = apps.get_model("iam", "Group")
        self.attachments: dict[str, _Attachment] = {}
        self.lock = asyncio.Lock()
        self.ready = asyncio.Event()
        self.session_ready = asyncio.Event()
        self.group_ready = asyncio.Event()
        self.follower: asyncio.Task[None] | None = None

    @staticmethod
    def _envelope(kwargs: dict[str, Any]) -> Mapping[str, Any]:
        """The SDK expands request metadata into keyword arguments."""
        envelope = kwargs.get(ANGEE_META_KEY, {})
        if not isinstance(envelope, Mapping):
            raise RequestError(-32602, f"_meta.{ANGEE_META_KEY} must be an object.")
        return envelope

    @staticmethod
    def _view_context(envelope: Mapping[str, Any], *, label: str) -> dict[str, Any]:
        context = envelope.get("context", {})
        if not isinstance(context, dict):
            raise RequestError(-32602, f"{label} context must be an object.")
        return context

    @staticmethod
    def _optional_string(envelope: Mapping[str, Any], name: str) -> str | None:
        if name not in envelope:
            return None
        value = envelope[name]
        if not isinstance(value, str):
            raise RequestError(-32602, f"{name} must be a string.")
        return value

    @rpc_operation
    async def new_session(self, cwd: str, **kwargs: Any) -> Any:
        context = self._view_context(self._envelope(kwargs), label="Session")
        session = await self._db(
            self.session_model.objects.start,
            self.agent,
            user=self.user,
            context=context,
            actor=self.user,
        )
        return self.schema.NewSessionResponse.model_validate(
            {
                "sessionId": str(session.sqid),
                "configOptions": await self._attach_with_config(session),
            }
        )

    def _sessions(self) -> Any:
        return self.session_model.objects.with_actor(self.user).filter(agent=self.agent)

    def _session(self, session_id: str) -> Any:
        session = instance_from_public_id(self.session_model, session_id, queryset=self._sessions())
        if session is None:
            raise RequestError.resource_not_found(session_id)
        return session

    @rpc_operation
    async def list_sessions(self, cwd: str | None = None, cursor: str | None = None, **kwargs: Any) -> Any:
        def listing() -> dict[str, Any]:
            try:
                page = self._sessions().keyset_page(
                    order=KeysetOrder("created_at"),
                    cursor_scope=(self.agent.pk, self.user.pk),
                    cursor_salt=_CURSOR_SALT,
                    before_cursor=cursor,
                    limit=SESSION_PAGE_SIZE,
                )
            except InvalidKeysetCursor:
                raise RequestError(-32602, "Invalid session cursor.") from None
            result: dict[str, Any] = {
                "sessions": [
                    {
                        "sessionId": str(session.sqid),
                        "cwd": "/",
                        "title": session.title,
                        "updatedAt": session.updated_at.isoformat(),
                    }
                    for session in page.rows
                ],
            }
            if page.has_older:
                result["nextCursor"] = page.older_cursor
            return result

        return self.schema.ListSessionsResponse.model_validate(await self._db(listing, thread_sensitive=False))

    @rpc_operation
    async def load_session(self, session_id: str, cwd: str, **kwargs: Any) -> Any:
        return await self._resume(session_id, replay=True, response=v1.LoadSessionResponse)

    @rpc_operation
    async def resume_session(self, session_id: str, cwd: str, replay_from: Any = None, **kwargs: Any) -> Any:
        if replay_from is not None and replay_from.type != "start":
            raise RequestError.invalid_params({"details": "Only replayFrom start is supported."})
        return await self._resume(session_id, replay=replay_from is not None, response=v2.ResumeSessionResponse)

    async def _resume(self, session_id: str, *, replay: bool, response: Any) -> Any:
        session = await self._db(self._session, session_id)
        return response.model_validate({"configOptions": await self._attach_with_config(session, replay=replay)})

    @rpc_operation
    async def prompt(self, session_id: str, prompt: list[Any], **kwargs: Any) -> Any:
        envelope = self._envelope(kwargs)
        context = self._view_context(envelope, label="Message")
        key = self._optional_string(envelope, "idempotencyKey")
        blocks: list[str] = []
        for block in prompt:
            if block.type == "text":
                blocks.append(block.text)
            elif block.type == "resource_link":
                blocks.append(f"{block.name}: {block.uri}")
            else:
                raise RequestError(-32602, "Only text and resource links are supported.")
        session = await self._db(self._session, session_id)
        async with self._attached(session):
            turn = await self._db(
                session.post,
                "\n".join(blocks),
                context=context,
                actor=self.user,
                idempotency_key=key,
            )
            async with self._delivery_boundary(session_id):
                await self._observe(session_id, turn)
                acknowledgment = await self._accepted(session_id, turn)
        return await self._acknowledge(turn, acknowledgment)

    @abstractmethod
    async def _accepted(self, session_id: str, turn: Any) -> Any:
        raise NotImplementedError

    @abstractmethod
    async def _acknowledge(self, turn: Any, acknowledgment: Any) -> Any:
        raise NotImplementedError

    @rpc_operation
    async def cancel(self, session_id: str, **kwargs: Any) -> None:
        await self.cancel_session(session_id, **kwargs)

    @abstractmethod
    async def cancel_session(self, session_id: str, **kwargs: Any) -> None:
        raise NotImplementedError

    @rpc_operation
    async def close_session(self, session_id: str, **kwargs: Any) -> Any:
        session = await self._db(self._session, session_id)
        await self._db(session.close, actor=self.user)
        return self.schema.CloseSessionResponse.model_validate({})

    def _config_options(self, session: Any) -> list[dict[str, Any]]:
        actor = self.user
        model = session.readable_model(actor)
        model_options: list[dict[str, str]] = []
        current_model: str | None = None
        if session.may_select_model(actor):
            available = {str(choice.sqid): choice for choice in session.selectable_models(actor)}
            default = session.readable_model(actor, inherited=True)
            if default is not None and str(default.sqid) in available:
                model_options.append({
                    "value": _AGENT_DEFAULT,
                    "name": f"Agent default ({default})",
                })
            model_options.extend(
                {"value": public_id, "name": str(choice)} for public_id, choice in available.items()
            )
            if model_options:
                current_model = str(model.sqid) if model is not None and session.model_override_id else _AGENT_DEFAULT
        if current_model is None and model is not None:
            current_model = session.agent.runtime_backend.model_handle(model)
            model_options = [{"value": current_model, "name": current_model}]
        options: list[dict[str, Any]] = []
        if current_model is not None:
            options.append({
                "type": "select",
                self.config_id_key: "model",
                "name": "Model",
                "category": "model",
                "currentValue": current_model,
                "options": model_options,
            })
        if self.boolean_config:
            options.extend({
                "type": "boolean",
                self.config_id_key: f"{_TOOL_PREFIX}{tool.sqid}",
                "name": tool.name,
                "category": "_angee_tools",
                "currentValue": enabled,
            } for tool, enabled in session.tool_choices(actor))
        return options

    @rpc_operation
    async def set_config_option(self, session_id: str, config_id: str, value: Any, **kwargs: Any) -> Any:
        def apply() -> list[dict[str, Any]]:
            session = self._session(session_id)
            if config_id == "model" and isinstance(value, str):
                session.select_model(None if value == _AGENT_DEFAULT else value, actor=self.user)
            elif self.boolean_config and config_id.startswith(_TOOL_PREFIX) and isinstance(value, bool):
                session.set_tool_enabled(config_id.removeprefix(_TOOL_PREFIX), value, actor=self.user)
            else:
                raise RequestError.invalid_params({"details": "Unknown configuration option or invalid value."})
            return self._config_options(self._session(session_id))

        async with self.lock:
            options = await self._db(apply)
            if attachment := self.attachments.get(session_id):
                attachment.config_options = options
        return self.schema.SetSessionConfigOptionResponse.model_validate({"configOptions": options})

    async def _db(
        self,
        operation: Callable[..., Any],
        *args: Any,
        thread_sensitive: bool = True,
        **kwargs: Any,
    ) -> Any:
        def scoped() -> Any:
            with evaluator_scope():
                return operation(*args, **kwargs)

        return await database_sync_to_async(scoped, thread_sensitive=thread_sensitive)()

    @asynccontextmanager
    async def _delivery_boundary(self, session_id: str, *, observer: bool = False) -> AsyncIterator[None]:
        """Abandon a partially delivered stream before the SDK can send another reply."""
        try:
            yield
        except Exception as error:
            # Only a request can return a classified refusal to the client.
            if not observer and isinstance(error, (PermissionDenied, RequestError)):
                raise
            logger.warning("ACP delivery failed; closing 1011 (session %s, %s)", session_id, type(error).__name__)
            logger.debug(
                "ACP delivery traceback (session %s)\n%s", session_id, "".join(traceback.format_tb(error.__traceback__))
            )
            await self.transport.close(code=1011)
            raise asyncio.CancelledError from error

    @asynccontextmanager
    async def _attached(self, session: Any, *, replay: bool | None = None) -> AsyncIterator[str]:
        """Keep restoration and the request's registration atomic with respect to the follower."""
        if self.follower is None:
            self.follower = asyncio.create_task(self._follow(), name="angee-acp-changes")
        ready = asyncio.gather(self.ready.wait(), self.session_ready.wait(), self.group_ready.wait())
        try:
            await asyncio.wait((ready, self.follower), return_when=asyncio.FIRST_COMPLETED)
            if self.follower.done():
                await self.follower
        finally:
            ready.cancel()
            await asyncio.gather(ready, return_exceptions=True)
        async with self.lock:
            if self.transport.closed:
                raise asyncio.CancelledError
            session_id = str(session.sqid)
            is_new = session_id not in self.attachments
            if is_new:
                inspection = await self._db(
                    lambda: session.with_actor(self.user).has_access('manage'), thread_sensitive=False,
                )
                self.attachments[session_id] = _Attachment(session, inspection)
            async with self._delivery_boundary(session_id):
                if is_new or replay is not None:
                    await self._restore(session_id, self._turn_batches(session_id), replay=replay)
                if replay is not None and session_id in self.attachments:
                    await self._report_state(session_id)
            yield session_id

    async def _observe(self, session_id: str, turn: Any) -> None:
        self.attachments[session_id].observe(turn)

    async def _turn_batches(
        self,
        session_id: str,
        *,
        after_id: str | None = None,
        through: int | None = None,
    ) -> AsyncIterator[list[Any]]:
        """Read a bounded range of visible session indices without retaining past journals."""

        def turns() -> Any:
            return self._session(session_id).turns.with_actor(self.user).order_by("index")

        after = -1
        if after_id is not None:
            # Deleting a suffix permits index reuse. Only a surviving turn
            # proves which prefix has already been seen on this attachment.
            after = await self._db(
                lambda: turns().filter(sqid=after_id).values_list("index", flat=True).first() or 0,
                thread_sensitive=False,
            )
        if through is None:
            through = await self._db(
                lambda: turns().values_list("index", flat=True).last(),
                thread_sensitive=False,
            )
        while through is not None and after < through:
            batch = await self._db(
                lambda: list(turns().filter(index__gt=after, index__lte=through)[:_TRANSCRIPT_BATCH_SIZE]),
                thread_sensitive=False,
            )
            if not batch:
                break
            yield batch
            after = batch[-1].index

    async def _restore(
        self,
        session_id: str,
        batches: AsyncIterator[list[Any]],
        *,
        replay: bool | None,
    ) -> None:
        attachment = self.attachments[session_id]
        if replay:
            missing = self._waiting(attachment.session.pk)
            attachment.turns.clear()
            attachment.pending.clear()
            async for batch in batches:
                for turn in batch:
                    missing.pop(str(turn.sqid), None)
                    attachment.observe(turn)
                    await self._deliver(session_id, turn)
                    if session_id not in self.attachments:
                        return
            if missing:
                await self._refresh_pending(session_id, missing)
        elif not attachment.turns:
            async for batch in batches:
                for turn in batch:
                    attachment.turns[str(turn.sqid)] = _Delivery(historical=turn.status in STOP_REASONS)

    def _waiting(self, session_pk: int) -> dict[str, int]:
        """V1 can have outstanding prompt responses even during a reload."""
        return {}

    async def _classify(self, session_id: str, turn_ids: dict[str, int]) -> dict[str, Any] | None:
        """Refresh under the connection lock. Use unscoped existence only to distinguish revocation from deletion."""
        if not turn_ids:
            return {}

        def read() -> tuple[dict[str, Any], bool]:
            visible = self.turn_model.objects.with_actor(self.user).filter(pk__in=turn_ids.values())
            rows = {str(turn.sqid): turn for turn in visible}
            missing = [turn_ids[key] for key in turn_ids.keys() - rows.keys()]
            return rows, bool(missing) and self.turn_model._base_manager.filter(pk__in=missing).exists()

        fresh, revoked = await self._db(read, thread_sensitive=False)
        if revoked:
            await self._revoke_attachment(session_id)
            return None
        for turn_id in turn_ids:
            if turn_id not in fresh:
                await self._pending_deleted(session_id, turn_id)
        return fresh

    async def _pending_deleted(self, session_id: str, turn_id: str) -> None:
        self.attachments[session_id].pending.pop(turn_id, None)

    async def _refresh_pending(self, session_id: str, turn_ids: dict[str, int]) -> None:
        fresh = await self._classify(session_id, turn_ids)
        if fresh is None:
            return
        self.attachments[session_id].pending.update(fresh)
        for turn in fresh.values():
            await self._deliver(session_id, turn)
            if session_id not in self.attachments:
                return

    def _newest_turn_id(self, session: Any) -> str | None:
        """A scoped session with no visible turns returns NULL. An unreadable session returns no row."""
        newest = session.turns.with_actor(self.user).scoped().order_by("-index").values("sqid")[:1]
        # Django infers the backing PK for a subquery. Keep the public field's converter.
        public_id = Subquery(newest, output_field=self.turn_model._meta.get_field("sqid"))
        return self._sessions().values_list(public_id, flat=True).get(pk=session.pk)

    async def _reconcile_pending(self) -> None:
        """Recover missed admissions as well as missed updates to already open turns."""
        while True:
            await asyncio.sleep(ACP_PENDING_RECONCILE_SECONDS)
            async with self.lock:
                for session_id, attachment in list(self.attachments.items()):
                    ids = self._waiting(attachment.session.pk)
                    ids.update((key, turn.pk) for key, turn in attachment.pending.items())
                    try:
                        newest = await self._db(self._newest_turn_id, attachment.session, thread_sensitive=False)
                    except self.session_model.DoesNotExist:
                        # Like the follower, distinguish a missed cascade from loss of read access.
                        if await self._db(
                            self.session_model.system_queryset().filter(pk=attachment.session.pk).exists,
                            thread_sensitive=False,
                        ):
                            await self._revoke_attachment(session_id)
                        else:
                            for turn_id in ids:
                                await self._pending_deleted(session_id, turn_id)
                            self.attachments.pop(session_id)
                        continue
                    if ids:
                        await self._refresh_pending(session_id, ids)
                    if session_id in self.attachments and newest is not None and newest not in attachment.turns:
                        turn = await self._db(
                            attachment.session.turns.with_actor(self.user).from_public_id,
                            newest,
                            thread_sensitive=False,
                        )
                        if turn is not None:
                            await self._turn_changed(session_id, turn)

    async def _follow(self) -> None:
        try:
            async with asyncio.TaskGroup() as group:
                group.create_task(self._follow_turns())
                group.create_task(self._reconcile_pending())
                group.create_task(self._follow_sessions())
                group.create_task(self._follow_group_membership())
        except asyncio.CancelledError:
            raise
        except Exception as error:
            logger.error(
                "ACP change follower failed (%s).\n%s",
                type(error).__name__,
                "".join(traceback.format_tb(error.__traceback__)),
            )
            self._fail_waiters(RequestError(-32603, "The session change feed failed."))
            await self.transport.close(code=1011)
            raise

    async def _follow_turns(self) -> None:
        async for payload in subscribe(self.turn_model, ready=self.ready):
            related = {
                record.id for record in payload.related_records if record.model == self.session_model._meta.label
            }
            async with self.lock:
                if self.transport.closed:
                    return
                session_ids = related.intersection(self.attachments)
                if not session_ids:
                    continue
                # Copy on the loop: database threads never iterate mutable attachments.
                attached = {self.attachments[sid].session.pk: sid for sid in session_ids}

                def changed_turn() -> tuple[Any, set[Any]]:
                    visible = set(self._sessions().filter(pk__in=attached).values_list("pk", flat=True))
                    turn = instance_from_public_id(
                        self.turn_model,
                        payload.id,
                        queryset=self.turn_model.objects.with_actor(self.user).filter(session_id__in=visible),
                    )
                    revoked = attached.keys() - visible if payload.action != "delete" else set()
                    if revoked:
                        # An older update can arrive after deletion. Keep the
                        # attachment until its deletion event resolves the waiters.
                        revoked.intersection_update(
                            self.session_model.system_queryset().filter(pk__in=revoked).values_list("pk", flat=True)
                        )
                    return turn, revoked

                turn, revoked = await self._db(changed_turn, thread_sensitive=False)
                for pk in revoked:
                    await self._revoke_attachment(attached[pk])
                if turn is None:
                    if payload.action == "delete":
                        for sid in session_ids:
                            attachment = self.attachments[sid]
                            if payload.id in attachment.pending or payload.id in self._waiting(attachment.session.pk):
                                await self._pending_deleted(sid, payload.id)
                    continue
                await self._turn_changed(attached[turn.session_id], turn)

    async def _turn_changed(self, session_id: str, turn: Any) -> None:
        attachment = self.attachments[session_id]
        turn_id = str(turn.sqid)
        delivery = attachment.turns.get(turn_id)
        if delivery and turn_id not in attachment.pending and (delivery.historical or delivery.status in STOP_REASONS):
            # Delayed publication cannot opt into skipped history or reopen a settled stream.
            return
        try:
            await self._observe(session_id, turn)
        except PermissionDenied:
            await self._revoke_attachment(session_id)
            return
        await self._deliver(session_id, turn)

    async def _follow_sessions(self) -> None:
        async for payload in subscribe(self.session_model, ready=self.session_ready):
            if payload.action != "update":
                continue
            if payload.changed_fields == ():
                await self._reevaluate_access(payload.id)
            elif {"model_override", "disabled_tools", "status"}.intersection(payload.changed_fields or ()):
                async with self.lock:
                    await self._report_configuration(payload.id)

    async def _attach_with_config(self, session: Any, *, replay: bool | None = None) -> list[dict[str, Any]]:
        async with self._attached(session, replay=replay) as session_id:
            options = await self._db(lambda: self._config_options(self._session(session_id)))
            if attachment := self.attachments.get(session_id):
                attachment.config_options = options
            return options

    async def _report_configuration(self, session_id: str) -> None:
        attachment = self.attachments.get(session_id)
        if attachment is None:
            return

        def read_options() -> list[dict[str, Any]] | None:
            session = instance_from_public_id(self.session_model, session_id, queryset=self._sessions())
            return self._config_options(session) if session is not None else None

        options = await self._db(read_options, thread_sensitive=False)
        if options is not None and options != attachment.config_options:
            attachment.config_options = options
            await self._update(session_id, {"sessionUpdate": "config_option_update", "configOptions": options})

    async def _follow_group_membership(self) -> None:
        async for payload in subscribe(self.group_model, ready=self.group_ready):
            if (payload.action == "update" and payload.changed_fields == ()) or payload.action == "delete":
                await self._reevaluate_access()

    async def _reevaluate_access(self, session_id: str | None = None) -> None:
        """Recheck attached sessions affected by a direct grant or group membership."""

        async with self.lock:
            candidates = {
                sid: attachment.session.pk
                for sid, attachment in self.attachments.items()
                if session_id is None or sid == session_id
            }
            if not candidates:
                return
            visible = await self._db(
                lambda: dict(
                    self._sessions().filter(pk__in=candidates.values()).annotate(
                        inspection=permission_expression(self.session_model, 'manage', actor=self.user),
                    ).values_list("pk", "inspection")
                ),
                thread_sensitive=False,
            )
            for sid, pk in candidates.items():
                if pk in visible:
                    changed = self.attachments[sid].update_inspection(visible[pk])
                    await self._notify_access(sid, "changed" if changed else None)
                    await self._report_configuration(sid)
                else:
                    await self._revoke_attachment(sid)

    async def _notify_access(self, session_id: str, access: str | None) -> None:
        """Refresh session access, marking changes that invalidate the transcript."""

        update: dict[str, Any] = {"sessionUpdate": "session_info_update"}
        if access is not None:
            update["_meta"] = {ANGEE_META_KEY: {"access": access}}
        await self._update(session_id, update)

    async def _revoke_attachment(self, session_id: str) -> None:
        attachment = self.attachments.pop(session_id, None)
        if attachment is None:
            return
        await self._notify_access(session_id, "revoked")
        refusal = classify_error(PermissionDenied())
        self._fail_waiters(RequestError(-32000, refusal.message, {"code": refusal.code}), attachment.session.pk)
        if not self.attachments:
            await self.transport.close(code=4403)

    async def _read_projection(
        self, session_id: str, turn: Any, *, after: int,
    ) -> tuple[list[tuple[int, int, dict[str, Any]]], str | None, str | None] | None:
        """Check fresh participation before projecting a turn's activity or settlement."""

        try:
            inspection, updates, failure, notice = await self._db(
                turn.acp_projection, self.user, after=after, thread_sensitive=False,
            )
        except PermissionDenied, self.turn_model.DoesNotExist:
            # A deletion may race the journal read even after a successful access check.
            await self._classify(session_id, {str(turn.sqid): turn.pk})
            return None
        if self.attachments[session_id].update_inspection(inspection):
            await self._notify_access(session_id, "changed")
        return updates, failure, notice

    async def _deliver(self, session_id: str, turn: Any) -> None:
        turn_id = str(turn.sqid)
        delivery = self.attachments[session_id].turns.setdefault(turn_id, _Delivery())
        projected = await self._read_projection(session_id, turn, after=delivery.updates)
        if projected is None:
            return
        if not delivery.prompt_sent:
            await self._user_message(session_id, turn)
            delivery.prompt_sent = True
        updates, failure, notice = projected
        for _, end, update in updates:
            await self._update(session_id, update)
            delivery.updates = end + 1
        if delivery.status != turn.status:
            if notice:
                await self._update(
                    session_id,
                    {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "\n\n" + notice}},
                )
            await self._status_changed(session_id, turn, failure)
        delivery.status = turn.status
        if turn.status in STOP_REASONS:
            self.attachments[session_id].pending.pop(turn_id, None)

    @abstractmethod
    async def _user_message(self, session_id: str, turn: Any) -> None:
        raise NotImplementedError

    async def _update(self, session_id: str, update: dict[str, Any]) -> None:
        note = self.notification_schema.model_validate({"sessionId": session_id, "update": update})
        await self.connection.session_update(session_id=session_id, update=note.update)

    async def _status_changed(self, session_id: str, turn: Any, failure: str | None) -> None:
        pass

    @abstractmethod
    async def _report_state(self, session_id: str) -> None:
        raise NotImplementedError

    async def observe_stream(self, event: StreamEvent) -> None:
        """Receive SDK-owned wire events; v1 needs no post-response delivery."""

    def _fail_waiters(self, error: RequestError, session_pk: Any = None) -> None:
        pass

    async def disconnect(self) -> None:
        if self.follower is not None:
            self.follower.cancel()
            await asyncio.gather(self.follower, return_exceptions=True)


@dataclass
class _Waiter:
    turn: Any
    future: asyncio.Future[tuple[Any, str | None]]
    count: int = 0


class V1SessionAgent(SessionAgent):
    """Native v1 prompt completion; router advertises load, not unstable resume/close."""

    schema = v1
    notification_schema = v1.SessionNotification
    config_id_key = "id"
    boolean_config = False

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.waiters: dict[str, _Waiter] = {}

    @rpc_operation
    async def initialize(
        self, protocol_version: int, client_capabilities: v1.ClientCapabilities | None = None, **kwargs: Any,
    ) -> Any:
        self.boolean_config = bool(
            client_capabilities is not None
            and client_capabilities.session is not None
            and client_capabilities.session.config_options is not None
            and client_capabilities.session.config_options.boolean is not None
        )
        return v1.InitializeResponse.model_validate(
            {
                "protocolVersion": 1,
                "agentInfo": {"name": "angee", "version": metadata.version("angee-agents")},
                "agentCapabilities": {"loadSession": True, "sessionCapabilities": {"list": {}}},
            }
        )

    async def _accepted(self, session_id: str, turn: Any) -> _Waiter:
        turn_id = str(turn.sqid)
        delivery = self.attachments[session_id].turns.setdefault(turn_id, _Delivery())
        delivery.prompt_sent = True
        waiter = self.waiters.get(turn_id)
        if waiter is None:
            waiter = self.waiters[turn_id] = _Waiter(turn, asyncio.get_running_loop().create_future())
        waiter.count += 1
        try:
            if turn.status in STOP_REASONS and not waiter.future.done():
                if delivery.status != turn.status:
                    await self._deliver(session_id, turn)
                elif turn.status != TurnStatus.FAILED or delivery.failure_streamed:
                    failure = "See the failure in the transcript." if delivery.failure_streamed else None
                    waiter.future.set_result((turn, failure))
                else:
                    # A prior RPC error was not streamed. Reauthorize its detail for this reply.
                    projected = await self._read_projection(session_id, turn, after=delivery.updates)
                    if projected is not None:
                        await self._status_changed(session_id, turn, projected[1])
            return waiter
        except BaseException:
            self._release(waiter)
            raise

    def _release(self, waiter: _Waiter) -> None:
        waiter.count -= 1
        turn_id = str(waiter.turn.sqid)
        if waiter.count == 0 and self.waiters.get(turn_id) is waiter:
            del self.waiters[turn_id]

    async def _acknowledge(self, turn: Any, acknowledgment: _Waiter) -> Any:
        try:
            settled, failure = await asyncio.shield(acknowledgment.future)
        finally:
            self._release(acknowledgment)
        if failure is not None:
            raise RequestError(-32603, failure, {"code": TURN_FAILURE_CODE})
        return v1.PromptResponse.model_validate({"stopReason": STOP_REASONS[settled.status]})

    @rpc_operation
    async def cancel_session(self, session_id: str, **kwargs: Any) -> None:
        session = await self._db(self._session, session_id)
        pending = tuple(self._waiting(session.pk).values())

        def stop() -> None:
            visible = session.turns.with_actor(self.user).filter(
                Q(pk__in=pending, status=TurnStatus.PENDING) | Q(status__in=ACTIVE_TURN_STATUSES),
            )
            session.stop_turns(list(visible.values_list("pk", flat=True)), actor=self.user)

        await self._db(stop)

    def _waiting(self, session_pk: int) -> dict[str, int]:
        return {
            key: waiter.turn.pk
            for key, waiter in self.waiters.items()
            if waiter.turn.session_id == session_pk and not waiter.future.done()
        }

    async def _user_message(self, session_id: str, turn: Any) -> None:
        await self._update(
            session_id, {"sessionUpdate": "user_message_chunk", "content": {"type": "text", "text": turn.prompt}}
        )

    async def _status_changed(self, session_id: str, turn: Any, failure: str | None) -> None:
        waiter = self.waiters.get(str(turn.sqid))
        if turn.status not in STOP_REASONS:
            return
        if waiter is not None and not waiter.future.done():
            waiter.future.set_result((turn, failure))
        elif waiter is None and failure is not None:
            await self._update(
                session_id, {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": failure}},
            )
            self.attachments[session_id].turns[str(turn.sqid)].failure_streamed = True

    async def _pending_deleted(self, session_id: str, turn_id: str) -> None:
        await super()._pending_deleted(session_id, turn_id)
        waiter = self.waiters.get(turn_id)
        if waiter is not None and not waiter.future.done():
            waiter.future.set_exception(RequestError.resource_not_found(turn_id))

    def _fail_waiters(self, error: RequestError, session_pk: Any = None) -> None:
        for waiter in self.waiters.values():
            if (session_pk is None or waiter.turn.session_id == session_pk) and not waiter.future.done():
                waiter.future.set_exception(error)

    async def _report_state(self, session_id: str) -> None:
        """V1 exposes settlement through its prompt response, without session state."""


class V2SessionAgent(SessionAgent):
    """Bracket each foreground turn in session order, for live delivery and replay."""

    schema = v2
    notification_schema = v2.UpdateSessionNotification
    config_id_key = "configId"

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        # Revocation drops the attachment, but the socket still owes its replies
        # and an unnamed Stop still refers to the first live turn.
        self.first_live_pk: dict[str, int] = {}
        self.responses: Counter[str] = Counter()

    @rpc_operation
    async def initialize(self, protocol_version: int, **kwargs: Any) -> Any:
        return v2.InitializeResponse.model_validate(
            {
                "protocolVersion": 2,
                "info": {"name": "angee", "version": metadata.version("angee-agents")},
                "capabilities": {"session": {}},
            }
        )

    @rpc_operation
    async def cancel_session(self, session_id: str, **kwargs: Any) -> None:
        """Snapshot the target before any await. Never retarget Stop at a successor."""
        turn_id = self._optional_string(self._envelope(kwargs), "turnId")
        target = None
        if turn_id is None:
            attachment = self.attachments.get(session_id)
            target = self.first_live_pk.get(session_id)
            if target is None or attachment is None or attachment.foreground_pk != target:
                logger.info("ambiguous Stop ignored for session %s", session_id)
                return
        session = await self._db(self._session, session_id)

        def stop() -> None:
            if turn_id is not None:
                turn = session.turns.with_actor(self.user).from_public_id(turn_id)
                if turn is not None:
                    session.stop_turns([turn.pk], actor=self.user)
            else:
                session.stop_turns([target], actor=self.user)

        await self._db(stop)

    async def _observe(self, session_id: str, turn: Any) -> None:
        """Fill missed admissions before echoing a later prompt on any surface."""
        attachment = self.attachments[session_id]
        if turn.index > 1 and str(turn.sqid) not in attachment.turns:
            cursor = next(reversed(attachment.turns), None)
            async for batch in self._turn_batches(session_id, after_id=cursor, through=turn.index - 1):
                for earlier in batch:
                    if str(earlier.sqid) in attachment.turns:
                        continue
                    attachment.observe(earlier)
                    if not await self._echo_pending(session_id, earlier):
                        raise PermissionDenied
        attachment.observe(turn)

    async def _accepted(self, session_id: str, turn: Any) -> Any:
        turn_id = str(turn.sqid)
        delivery = self.attachments[session_id].turns[turn_id]
        result: dict[str, Any] = {"messageId": message_id(turn_id, "user")}
        if delivery.status in STOP_REASONS:
            result["_meta"] = {ANGEE_META_KEY: {"settled": STOP_REASONS[delivery.status]}}
        else:
            if not delivery.prompt_sent:
                await self._user_message(session_id, turn)
                delivery.prompt_sent = True
            self.responses[result["messageId"]] += 1
        return v2.PromptResponse.model_validate(result)

    async def _acknowledge(self, turn: Any, acknowledgment: Any) -> Any:
        return acknowledgment

    async def observe_stream(self, event: StreamEvent) -> None:
        """Release accepted output only after the SDK sends its insertion response."""

        result = event.message.get("result")
        if event.direction != StreamDirection.OUTGOING or not isinstance(result, dict):
            return
        accepted_id = result.get("messageId")
        if not isinstance(accepted_id, str) or "_meta" in result or accepted_id not in self.responses:
            return
        async with self.lock:
            self.responses[accepted_id] -= 1
            if self.responses[accepted_id]:
                return
            del self.responses[accepted_id]
            for session_id, attachment in self.attachments.items():
                if any(message_id(turn_id, "user") == accepted_id for turn_id in attachment.pending):
                    async with self._delivery_boundary(session_id, observer=True):
                        await self._drain(session_id)
                    return

    async def _restore(
        self,
        session_id: str,
        batches: AsyncIterator[list[Any]],
        *,
        replay: bool | None,
    ) -> None:
        attachment = self.attachments[session_id]
        prior = {key: turn.pk for key, turn in attachment.pending.items()}
        previous = attachment.turns
        if replay:
            attachment.pending.clear()
            attachment.turns = {}
            attachment.state = None
        historical = not replay
        # Implicit attachment for a prompt must wait for its transport response too.
        blocked = replay is None
        async for batch in batches:
            for turn in batch:
                turn_id = str(turn.sqid)
                was_pending = prior.pop(turn_id, None) is not None
                # A retry opts in only its own turn. Full replay clears turns above.
                if not was_pending and turn_id in attachment.turns:
                    continue
                ended = turn.status in STOP_REASONS
                historical = historical and ended and not was_pending
                if historical:
                    attachment.turns[turn_id] = _Delivery(historical=True)
                    continue
                delivery = attachment.observe(turn, historical=ended)
                if replay and was_pending:
                    delivery.historical = previous[turn_id].historical
            # Without full replay, reconcile missing echoes before opening a successor.
            if not blocked and (replay or not prior):
                await self._drain(session_id, snapshot=not replay, fresh=True)
                if session_id not in self.attachments:
                    return
                blocked = bool(attachment.pending)
        if prior:
            await self._refresh_pending(session_id, prior)
            if session_id not in self.attachments:
                return
        for turn in tuple(attachment.pending.values()):
            if not await self._echo_pending(session_id, turn):
                return

    async def _deliver(self, session_id: str, turn: Any) -> None:
        if await self._echo_pending(session_id, turn):
            await self._drain(session_id, event_id=str(turn.sqid))

    async def _pending_deleted(self, session_id: str, turn_id: str) -> None:
        await super()._pending_deleted(session_id, turn_id)
        delivery = self.attachments[session_id].turns.pop(turn_id, None)
        if delivery is not None and delivery.prompt_sent:
            # Only replay can remove an unsettled echo, even a queued one.
            await self.transport.close(code=1011)
            # Cancel this delivery or resume so the SDK won't send a reply on the closed socket.
            raise asyncio.CancelledError

    async def _refresh_pending(self, session_id: str, turn_ids: dict[str, int]) -> None:
        fresh = await self._classify(session_id, turn_ids)
        if fresh is not None:
            self.attachments[session_id].pending.update(fresh)
            await self._drain(session_id, fresh=True)

    async def _echo_pending(self, session_id: str, turn: Any) -> bool:
        delivery = self.attachments[session_id].turns[str(turn.sqid)]
        if not delivery.prompt_sent:
            try:
                await self._db(turn.require_access, "read", self.user, thread_sensitive=False)
            except PermissionDenied:
                await self._revoke_attachment(session_id)
                return False
            await self._user_message(session_id, turn)
            delivery.prompt_sent = True
        return True

    async def _drain(
        self,
        session_id: str,
        *,
        snapshot: bool = False,
        fresh: bool = False,
        event_id: str | None = None,
    ) -> None:
        """Settle a bracket before opening the next, even before its worker claim.

        Later turns may be echoed at insertion, but their output waits for every
        earlier bracket. Retain only unclosed rows; delivered cursors also fence
        off output appended after cancellation.
        """

        attachment = self.attachments[session_id]
        if not fresh:
            ids = {key: turn.pk for key, turn in attachment.pending.items() if key != event_id}
            rows = await self._classify(session_id, ids)
            if rows is None:
                return
            attachment.pending.update(rows)
        # Pending order is echo order. A retry of skipped history joins behind
        # any already open bracket and must never steal its output.
        for turn in tuple(attachment.pending.values()):
            turn_id = str(turn.sqid)
            delivery = attachment.turns[turn_id]
            if message_id(turn_id, "user") in self.responses:
                break
            projected = await self._read_projection(session_id, turn, after=delivery.updates)
            if projected is None:
                if session_id not in self.attachments or turn_id in attachment.pending:
                    return
                continue
            if not delivery.prompt_sent:
                await self._user_message(session_id, turn)
                delivery.prompt_sent = True
            opening = not delivery.started
            if opening or (turn.status == TurnStatus.STOPPING and not delivery.stopping):
                await self._state(session_id, "running", None, foreground=turn)
            if opening:
                delivery.started = True
                if not delivery.historical:
                    self.first_live_pk.setdefault(session_id, turn.pk)
            journal, failure, notice = projected
            updates = [self._v2_update(turn, start, update) for start, _, update in journal]
            for update in self._snapshot_updates(updates) if snapshot and opening else updates:
                await self._update(session_id, update)
            if journal:
                delivery.updates = journal[-1][1] + 1
            if turn.status not in STOP_REASONS:
                break
            if failure is not None or notice is not None:
                await self._update(
                    session_id,
                    {
                        "sessionUpdate": "agent_message",
                        "messageId": message_id(turn.sqid, "error" if failure is not None else "notice"),
                        "content": [{"type": "text", "text": failure or notice}],
                    },
                )
            await self._state(session_id, "idle", turn)
            delivery.status = turn.status
            attachment.pending.pop(turn_id)

    async def _user_message(self, session_id: str, turn: Any) -> None:
        await self._update(
            session_id,
            {
                "sessionUpdate": "user_message",
                "messageId": message_id(turn.sqid, "user"),
                "content": [{"type": "text", "text": turn.prompt}],
            },
        )

    @staticmethod
    def _v2_update(turn: Any, start: int, update: dict[str, Any]) -> dict[str, Any]:
        """Adapt the journal's original offsets to stable v2 message IDs."""

        match update["sessionUpdate"]:
            case "agent_message_chunk" | "agent_thought_chunk":
                return {**update, "messageId": message_id(turn.sqid, f"agent:{start}")}
            case "tool_call" | "tool_call_update":
                return {**update, "sessionUpdate": "tool_call_update"}
            case _:
                return update

    async def _report_state(self, session_id: str) -> None:
        attachment = self.attachments[session_id]
        # Replay already reported its newest bracket. Never settle a queued row
        # from a newest-turn snapshot or repeat a historical settlement.
        if attachment.state is None and not attachment.pending:
            await self._state(session_id, "idle", None)
        elif any(turn.status == TurnStatus.AWAITING_APPROVAL for turn in attachment.pending.values()):
            await self._state(session_id, "idle", None)

    async def _state(self, session_id: str, state: str, settled: Any, *, foreground: Any = None) -> None:
        stop = STOP_REASONS[settled.status] if settled is not None else None
        attachment = self.attachments[session_id]
        update: dict[str, Any] = {"sessionUpdate": "state_update", "state": state}
        if stop:
            update["stopReason"] = stop
        if foreground is not None:
            turn_id = str(foreground.sqid)
            meta: dict[str, Any] = {"turnId": turn_id}
            if foreground.status == TurnStatus.STOPPING:
                meta["stopping"] = True
                attachment.turns[turn_id].stopping = True
            update["_meta"] = {ANGEE_META_KEY: meta}
        await self._update(session_id, update)
        attachment.state = state, stop
        attachment.foreground_pk = foreground.pk if foreground is not None else None

    def _snapshot_updates(self, updates: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Upsert each projected part in its original arrival order."""

        parts: dict[tuple[str, str], dict[str, Any]] = {}
        for update in updates:
            kind = update["sessionUpdate"]
            if kind in ("agent_message_chunk", "agent_thought_chunk"):
                part = parts.setdefault(
                    (kind, update["messageId"]),
                    {
                        "sessionUpdate": kind.removesuffix("_chunk"),
                        "messageId": update["messageId"],
                        "content": [{"type": "text", "text": ""}],
                    },
                )
                part["content"][0]["text"] += update["content"]["text"]
            elif kind == "tool_call_update":
                parts.setdefault((kind, update["toolCallId"]), {}).update(update)
        return list(parts.values())
