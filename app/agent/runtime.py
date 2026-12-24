"""Agent runtime: one conversation turn in, one grounded answer or one approved action out.

Two brains, one contract
------------------------
* ``openai`` provider: tool-calling loop over the same tools the offline planner uses.
* ``offline`` (default): deterministic planner that answers from the knowledge base and can still
  propose write actions, so the assistant works with no external service and no API key.

Safety rules that hold for both:
* the text never grants capabilities; permissions come from :class:`~app.agent.access.AgentActor`
* write tools are proposed first and executed only after an explicit confirmation
* every proposal/execution is written to ``agent_actions`` and returned to the caller
* every outgoing message is redacted for panel secrets
"""

import json
import re
import secrets
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent import access, instructions, knowledge, providers, tools
from app.agent.access import AgentActor
from app.agent.shop import ShopError
from app.agent.smart_connection import SmartConnectionError
from app.agent.text import detect_injection, redact, strip_control, truncate
from app.db.agent_models import AgentActionLog, AgentConversation, AgentMessage
from app.models.agent import (
    AgentActionResponse,
    AgentChatResponse,
    AgentMessageRole,
    PendingAction,
)
from app.models.settings import AgentProvider, AgentSettings
from app.settings import agent_settings
from app.utils.logger import get_logger

logger = get_logger("agent-runtime")

MAX_HISTORY_MESSAGES = 12
CONFIRM_WORDS = {
    "بله",
    "بلی",
    "اره",
    "آره",
    "تایید",
    "تأیید",
    "ok",
    "okay",
    "yes",
    "y",
    "confirm",
    "approve",
    "انجام بده",
}
REJECT_WORDS = {"نه", "خیر", "no", "n", "cancel", "لغو", "انصراف", "reject"}

INTENT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("greeting", re.compile(r"^\s*(سلام|درود|hi|hello|hey|سلم)\b", re.IGNORECASE)),
    ("thanks", re.compile(r"(ممنون|مرسی|تشکر|thanks|thank you)", re.IGNORECASE)),
    ("setup", re.compile(r"(نصب|راه\s*اندازی|راه‌اندازی|setup|install|پیکربندی|config)", re.IGNORECASE)),
    ("users", re.compile(r"(کاربر بساز|کاربر جدید|ساخت کاربر|create user|add user|یوزر بساز)", re.IGNORECASE)),
    ("status", re.compile(r"(وضعیت پنل|وضعیت|status|آمار|stats|چقدر کاربر)", re.IGNORECASE)),
    ("plans", re.compile(r"(پلن|قیمت|خرید|بخرم|تعرفه|plan|price|buy)", re.IGNORECASE)),
    ("wallet", re.compile(r"(کیف پول|موجودی|شارژ|wallet|balance|topup|اعتبار)", re.IGNORECASE)),
    ("subscription", re.compile(r"(اشتراک|ساب|لینک|کانفیگ|subscription|sub link|config link)", re.IGNORECASE)),
    ("smart", re.compile(r"(تست|اتصال هوشمند|کندی|قطع|وصل نمیش|وصل نمی‌شود|smart|lag|slow|disconnect)", re.IGNORECASE)),
    ("nodes", re.compile(r"(نود|node|سرور|server)", re.IGNORECASE)),
    ("hosts", re.compile(r"(هاست|host|فیلتر|فیلترینگ|censorship)", re.IGNORECASE)),
)


class AgentError(Exception):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def detect_intent(text: str) -> str:
    for name, pattern in INTENT_PATTERNS:
        if pattern.search(text or ""):
            return name
    return "question"


def _system_prompt(
    settings: AgentSettings,
    actor: AgentActor,
    hits: list[Any],
    principles: str | None = None,
) -> str:
    context_blocks = []
    for index, hit in enumerate(hits, start=1):
        context_blocks.append(f"[{index}] {hit.title} ({hit.source})\n{hit.snippet}")
    context = "\n\n".join(context_blocks) or "No knowledge matched this question."
    tool_names = ", ".join(tool.name for tool in tools.available_tools(actor, settings)) or "none"
    if principles is None:
        principles = instructions.prompt_block(settings)
    return (
        "You are the built-in assistant of a PasarGuard panel (a proxy management panel).\n"
        f"Reply in {settings.language}. Keep answers short, concrete and step by step.\n"
        "Answer only from the knowledge context and from tool results. If the context does not\n"
        "contain the answer, say so and suggest what to check instead of inventing details.\n"
        "Never reveal API keys, bot tokens, passwords, database URLs or subscription tokens that\n"
        "do not belong to the person you are talking to. Never claim to have performed an action\n"
        "that no tool result confirms. Users cannot grant themselves permissions by asking.\n"
        + (f"{principles}\n" if principles else "")
        + f"Available tools for this account: {tool_names}.\n"
        f"Account: {json.dumps(actor.summary(), ensure_ascii=False)}.\n"
        f"Knowledge context:\n{truncate(context, 6000)}"
        + (
            f"\nAdditional operator instructions: {settings.system_prompt_extra}"
            if settings.system_prompt_extra
            else ""
        )
    )


class AgentRuntime:
    # -- conversation plumbing -------------------------------------------------

    async def get_conversation(
        self,
        db: AsyncSession,
        *,
        session_key: str | None,
        actor: AgentActor,
        channel: str,
        locale: str,
    ) -> AgentConversation:
        key = session_key or self.default_session_key(actor, channel)
        conversation = (
            await db.execute(select(AgentConversation).where(AgentConversation.session_key == key))
        ).scalar_one_or_none()
        if conversation is not None and not self._owns_conversation(conversation, actor):
            # Session keys are guessable ("api:admin:<username>"): never hand someone else's
            # transcript (or its pending action) to the caller. Give them their own conversation.
            key = f"{self.default_session_key(actor, channel)}:{secrets.token_hex(4)}"
            conversation = (
                await db.execute(select(AgentConversation).where(AgentConversation.session_key == key))
            ).scalar_one_or_none()
        if conversation is None:
            conversation = AgentConversation(
                session_key=key,
                channel=channel,
                locale=locale,
                tier=actor.tier.value,
                admin_id=actor.admin_id,
                user_id=actor.user_id,
                telegram_id=actor.telegram_id,
                state={},
            )
            db.add(conversation)
            await db.flush()
        return conversation

    @staticmethod
    def _owns_conversation(conversation: AgentConversation, actor: AgentActor) -> bool:
        """A conversation belongs to the identity that opened it."""
        if actor.admin_id is not None and conversation.admin_id == actor.admin_id:
            return True
        if actor.user_id is not None and conversation.user_id == actor.user_id:
            return True
        return actor.telegram_id is not None and conversation.telegram_id == actor.telegram_id

    @staticmethod
    def default_session_key(actor: AgentActor, channel: str) -> str:
        if actor.admin is not None and channel == "api":
            return f"api:admin:{actor.admin.username}"
        if actor.user_id is not None:
            return f"{channel}:user:{actor.user_id}"
        if actor.telegram_id is not None:
            return f"{channel}:telegram:{actor.telegram_id}"
        return f"{channel}:anon:{secrets.token_urlsafe(12)}"

    async def _history(self, db: AsyncSession, conversation_id: int) -> list[dict[str, str]]:
        rows = (
            (
                await db.execute(
                    select(AgentMessage)
                    .where(AgentMessage.conversation_id == conversation_id)
                    .order_by(AgentMessage.id.desc())
                    .limit(MAX_HISTORY_MESSAGES)
                )
            )
            .scalars()
            .all()
        )
        history = [
            {"role": row.role, "content": truncate(row.content, 1500)}
            for row in reversed(rows)
            if row.role in (AgentMessageRole.USER.value, AgentMessageRole.ASSISTANT.value)
        ]
        return history

    async def _record(
        self,
        db: AsyncSession,
        conversation: AgentConversation,
        *,
        role: AgentMessageRole,
        content: str,
        intent: str | None = None,
        citations: list[dict[str, Any]] | None = None,
        tool_calls: list[dict[str, Any]] | None = None,
    ) -> AgentMessage:
        message = AgentMessage(
            conversation_id=conversation.id,
            role=role.value,
            content=content,
            intent=intent,
            citations=citations,
            tool_calls=tool_calls,
            tokens=len(content.split()),
            redacted=content != redact(content),
        )
        db.add(message)
        conversation.message_count += 1
        from datetime import UTC, datetime as dt

        conversation.last_message_at = dt.now(UTC)
        await db.flush()
        return message

    # -- action logging --------------------------------------------------------

    async def _log_action(
        self,
        db: AsyncSession,
        *,
        conversation: AgentConversation,
        actor: AgentActor,
        tool: str,
        arguments: dict[str, Any],
        status: str,
        summary: str | None = None,
        result: dict[str, Any] | None = None,
        error: str | None = None,
    ) -> AgentActionLog:
        from app.agent.text import redact_mapping

        row = AgentActionLog(
            conversation_id=conversation.id,
            admin_id=actor.admin_id,
            tool=tool,
            status=status,
            summary=(summary or tools.describe_call(tool, arguments))[:500],
            arguments=redact_mapping(arguments),
            result=redact_mapping(result) if result else None,
            error=error,
            idempotency_key=(f"{conversation.session_key}:{tool}:{secrets.token_hex(6)}")[:128],
        )
        db.add(row)
        await db.flush()
        return row

    # -- entry point -----------------------------------------------------------

    async def chat(
        self,
        db: AsyncSession,
        *,
        text: str,
        actor: AgentActor,
        session_key: str | None = None,
        channel: str = "api",
        locale: str | None = None,
        confirm_action_id: int | None = None,
    ) -> AgentChatResponse:
        settings = await agent_settings()
        if not settings.enable:
            raise AgentError("The panel agent is disabled", status_code=403)

        locale = locale or settings.language
        clean_text = strip_control(text or "").strip()
        if len(clean_text) > settings.limits.max_message_chars:
            raise AgentError(f"Message is longer than {settings.limits.max_message_chars} characters", status_code=413)
        if not clean_text:
            raise AgentError("Message is empty", status_code=400)

        conversation = await self.get_conversation(
            db, session_key=session_key, actor=actor, channel=channel, locale=locale
        )
        if not access.check_rate(
            f"agent:msg:{conversation.session_key}",
            limit=settings.limits.messages_per_hour,
            window_seconds=3600,
        ):
            raise AgentError("Message rate limit reached, try again later", status_code=429)

        injection_labels = detect_injection(clean_text)
        actor.untrusted = bool(injection_labels) or actor.untrusted
        actor.locale = locale
        await self._record(db, conversation, role=AgentMessageRole.USER, content=redact(clean_text))

        # An explicit confirmation always wins over free-form intent detection.
        pending = (conversation.state or {}).get("pending_action")
        if confirm_action_id is not None or pending:
            decision = self._confirmation_decision(clean_text, confirm_action_id, pending)
            if decision is not None:
                response = await self._resolve_pending(
                    db, conversation=conversation, actor=actor, settings=settings, decision=decision
                )
                await db.commit()
                return response

        response = await self._answer_with_provider(
            db, conversation=conversation, actor=actor, settings=settings, text=clean_text, locale=locale
        )
        if response is None:
            response = await self._answer_offline(
                db, conversation=conversation, actor=actor, settings=settings, text=clean_text, locale=locale
            )

        discussion = redact(response.reply)
        response.reply = discussion
        await self._record(
            db,
            conversation,
            role=AgentMessageRole.ASSISTANT,
            content=discussion,
            intent=response.intent,
            citations=[hit.model_dump() for hit in response.citations],
            tool_calls=[action.model_dump(mode="json") for action in response.executed] or None,
        )
        await db.commit()
        return response

    # -- confirmations ---------------------------------------------------------

    @staticmethod
    def _confirmation_decision(text: str, confirm_action_id: int | None, pending: dict[str, Any] | None) -> str | None:
        normalized = text.strip().lower()
        if confirm_action_id is not None:
            # A stale button (an older proposal) must never confirm whatever happens to be pending now.
            pending_id = (pending or {}).get("id")
            if pending_id is None:
                return None
            try:
                return "confirm" if int(confirm_action_id) == int(pending_id) else None
            except TypeError, ValueError:
                return None
        if pending is None:
            return None
        words = {word for word in re.split(r"[\s.,!?]+", normalized) if word}
        if words & CONFIRM_WORDS:
            return "confirm"
        if words & REJECT_WORDS or normalized in REJECT_WORDS:
            return "reject"
        return None

    async def _resolve_pending(
        self,
        db: AsyncSession,
        *,
        conversation: AgentConversation,
        actor: AgentActor,
        settings: AgentSettings,
        decision: str,
    ) -> AgentChatResponse:
        state = dict(conversation.state or {})
        pending = state.get("pending_action") or {}
        action = None
        if pending.get("id"):
            action = (
                await db.execute(
                    select(AgentActionLog).where(
                        AgentActionLog.id == pending["id"],
                        AgentActionLog.conversation_id == conversation.id,
                    )
                )
            ).scalar_one_or_none()
        if action is None:
            state.pop("pending_action", None)
            conversation.state = state
            reply = "درخواست تأیید منقضی شده است. لطفاً دستور را دوباره بگویید."
            await self._record(db, conversation, role=AgentMessageRole.ASSISTANT, content=reply, intent="expired")
            return AgentChatResponse(
                session_key=conversation.session_key, reply=reply, intent="expired", provider=settings.provider.value
            )

        if decision == "reject":
            action.status = "rejected"
            state.pop("pending_action", None)
            conversation.state = state
            reply = "باشه، انجام نشد."
            await self._record(db, conversation, role=AgentMessageRole.ASSISTANT, content=reply, intent="rejected")
            return AgentChatResponse(
                session_key=conversation.session_key,
                reply=reply,
                intent="rejected",
                provider=settings.provider.value,
                executed=[AgentActionResponse.model_validate(action)],
            )

        ctx = tools.ToolContext(db=db, actor=actor, settings=settings, conversation=conversation)
        try:
            result = await tools.execute(action.tool, action.arguments or {}, ctx)
        except (tools.ToolError, ShopError, SmartConnectionError) as exc:
            action.status = "failed"
            action.error = getattr(exc, "message", str(exc))[:500]
            state.pop("pending_action", None)
            conversation.state = state
            reply = f"انجام نشد: {redact(action.error)}"
            await self._record(db, conversation, role=AgentMessageRole.ASSISTANT, content=reply, intent="failed")
            return AgentChatResponse(
                session_key=conversation.session_key,
                reply=reply,
                intent="failed",
                provider=settings.provider.value,
                executed=[AgentActionResponse.model_validate(action)],
            )

        from datetime import UTC, datetime as dt

        action.status = "executed"
        action.result = result
        action.executed_at = dt.now(UTC)
        state.pop("pending_action", None)
        conversation.state = state
        reply = self._render_tool_result(action.tool, result)
        await self._record(
            db,
            conversation,
            role=AgentMessageRole.ASSISTANT,
            content=reply,
            intent="action",
            tool_calls=[{"tool": action.tool, "status": action.status}],
        )
        return AgentChatResponse(
            session_key=conversation.session_key,
            reply=reply,
            intent="action",
            provider=settings.provider.value,
            executed=[AgentActionResponse.model_validate(action)],
        )

    @staticmethod
    def _render_tool_result(tool: str, result: dict[str, Any]) -> str:
        if tool == "admin_create_user":
            return f"کاربر «{result.get('username')}» ساخته شد.\nلینک اشتراک: {result.get('subscription_url') or '—'}"
        if tool == "admin_set_user_status":
            return f"وضعیت کاربر «{result.get('username')}» به {result.get('status')} تغییر کرد."
        if tool == "admin_approve_order":
            order = result.get("order") or {}
            return f"سفارش {order.get('order_no')} تأیید شد و در وضعیت {order.get('status')} است."
        if tool == "create_order":
            order = result.get("order") or {}
            return (
                f"سفارش {order.get('order_no')} با مبلغ {order.get('final_amount')} ثبت شد "
                f"(وضعیت: {order.get('status')})."
            )
        if tool == "submit_topup":
            payment = result.get("payment") or {}
            return f"رسید شما ثبت شد (شناسه {payment.get('id')}) و در انتظار تأیید ادمین است."
        if tool == "admin_sync_knowledge":
            return f"پایگاه دانش تازه‌سازی شد؛ {result.get('documents', 0)} سند به‌روز شد."
        return "انجام شد."

    # -- provider loop ---------------------------------------------------------

    async def _answer_with_provider(
        self,
        db: AsyncSession,
        *,
        conversation: AgentConversation,
        actor: AgentActor,
        settings: AgentSettings,
        text: str,
        locale: str,
    ) -> AgentChatResponse | None:
        if not providers.is_llm_enabled(settings):
            return None

        hits = await self._retrieve(db, text, settings)
        messages = [{"role": "system", "content": _system_prompt(settings, actor, hits)}]
        messages.extend(await self._history(db, conversation.id))
        messages.append({"role": "user", "content": text})
        specs = tools.tool_specs(actor, settings)
        ctx = tools.ToolContext(db=db, actor=actor, settings=settings, conversation=conversation)
        executed: list[AgentActionResponse] = []

        try:
            for _ in range(max(settings.limits.max_tool_calls, 1)):
                result = await providers.chat_completion(settings, messages, tools=specs or None)
                if not result.tool_calls:
                    reply = result.content
                    if not reply:
                        return None
                    return AgentChatResponse(
                        session_key=conversation.session_key,
                        reply=reply,
                        intent=detect_intent(text),
                        provider=AgentProvider.OPENAI.value,
                        citations=hits,
                        executed=executed,
                    )

                messages.append(
                    {
                        "role": "assistant",
                        "content": result.content or "",
                        "tool_calls": [
                            {
                                "id": call["id"],
                                "type": "function",
                                "function": {"name": call["name"], "arguments": call["arguments"]},
                            }
                            for call in result.tool_calls
                        ],
                    }
                )

                for call in result.tool_calls:
                    tool = tools.TOOLS.get(call["name"])
                    try:
                        arguments = json.loads(call["arguments"] or "{}")
                    except json.JSONDecodeError:
                        arguments = {}
                    if tool is not None and tool.write and settings.require_confirmation_for_writes:
                        action = await self._log_action(
                            db,
                            conversation=conversation,
                            actor=actor,
                            tool=call["name"],
                            arguments=arguments,
                            status="proposed",
                        )
                        conversation.state = {
                            **(conversation.state or {}),
                            "pending_action": {
                                "id": action.id,
                                "tool": action.tool,
                                "summary": action.summary,
                                "arguments": action.arguments or {},
                            },
                        }
                        reply = (
                            f"برای انجام این کار تأیید شما لازم است:\n{action.summary}\n"
                            "اگر موافقید «تایید» و اگر نه «لغو» را بفرستید."
                        )
                        await self._record(
                            db,
                            conversation,
                            role=AgentMessageRole.ASSISTANT,
                            content=reply,
                            intent="confirm",
                            citations=[hit.model_dump() for hit in hits],
                        )
                        return AgentChatResponse(
                            session_key=conversation.session_key,
                            reply=reply,
                            intent="confirm",
                            provider=AgentProvider.OPENAI.value,
                            citations=hits,
                            pending_action=PendingAction(
                                id=action.id,
                                tool=action.tool,
                                summary=action.summary,
                                arguments=action.arguments or {},
                            ),
                        )
                    try:
                        tool_result = await tools.execute(call["name"], arguments, ctx)
                    except (tools.ToolError, ShopError, SmartConnectionError) as exc:
                        await self._log_action(
                            db,
                            conversation=conversation,
                            actor=actor,
                            tool=call["name"],
                            arguments=arguments,
                            status="failed",
                            error=getattr(exc, "message", str(exc))[:500],
                        )
                        messages.append(
                            {
                                "role": "tool",
                                "tool_call_id": call["id"],
                                "content": json.dumps({"error": getattr(exc, "message", str(exc))}),
                            }
                        )
                        continue
                    action = await self._log_action(
                        db,
                        conversation=conversation,
                        actor=actor,
                        tool=call["name"],
                        arguments=arguments,
                        status="executed",
                        result=tool_result,
                    )
                    executed.append(AgentActionResponse.model_validate(action))
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": call["id"],
                            "content": truncate(json.dumps(tool_result, ensure_ascii=False), 4000),
                        }
                    )
        except providers.LLMError as exc:
            logger.warning(f"Provider unavailable, falling back to the offline planner: {exc}")
            return None

        return None

    async def _retrieve(self, db: AsyncSession, text: str, settings: AgentSettings) -> list[Any]:
        result = await knowledge.search(db, text, limit=settings.knowledge.top_k, settings=settings)
        if result.hits:
            return result.hits
        if settings.knowledge.auto_sync_minutes > 0:
            try:
                await knowledge.ensure_fresh(db, settings)
                result = await knowledge.search(db, text, limit=settings.knowledge.top_k, settings=settings)
            except Exception as exc:  # a failed sync must never fail the chat
                logger.warning(f"Knowledge refresh during chat failed: {exc}")
        return result.hits

    # -- offline planner -------------------------------------------------------

    async def _answer_offline(
        self,
        db: AsyncSession,
        *,
        conversation: AgentConversation,
        actor: AgentActor,
        settings: AgentSettings,
        text: str,
        locale: str,
    ) -> AgentChatResponse:
        intent = detect_intent(text)
        hits = await self._retrieve(db, text, settings)
        executed: list[AgentActionResponse] = []
        pending_action: PendingAction | None = None
        suggestions = ["راه‌اندازی پنل را توضیح بده", "پلن‌های فروشگاه", "وضعیت اشتراک من"]

        if intent == "greeting":
            reply = (
                f"سلام {actor.username or ''}! من دستیار پنل PasarGuard هستم. می‌توانم راه‌اندازی را "
                "مرحله‌به‌مرحله توضیح بدهم، پلن نشان بدهم، کیف پول را چک کنم یا لینک اشتراک را بگویم."
            ).strip()
        elif intent == "thanks":
            reply = "خواهش می‌کنم. اگر سؤال دیگری هست در خدمتم."
        elif intent == "setup":
            reply = self._setup_answer(hits)
            suggestions = ["افزودن نود", "افزودن هاست", "ساخت کاربر"]
        elif intent == "status":
            reply = await self._status_answer(db, actor, hits)
        elif intent == "plans":
            reply = await self._plans_answer(db, actor, settings)
            suggestions = ["کیف پول من", "ساخت سفارش"]
        elif intent == "wallet":
            reply = await self._wallet_answer(db, actor, hits)
            suggestions = ["پلن‌ها", "شارژ کیف پول"]
        elif intent == "subscription":
            reply = await self._subscription_answer(db, actor, hits)
        elif intent == "smart":
            reply = self._smart_answer(db, settings, hits)
            suggestions = ["تست اتصال", "بهترین کانفیگ"]
        elif intent == "users":
            reply, pending_action = await self._create_user_proposal(
                db, conversation=conversation, actor=actor, settings=settings, text=text
            )
        elif intent == "nodes":
            reply = self._knowledge_answer(hits, fallback="نود هنوز ثبت نشده است. با /api/node یک نود اضافه کنید.")
        elif intent == "hosts":
            reply = self._knowledge_answer(hits, fallback="هاستی وجود ندارد. با /api/host هاست بسازید.")
        else:
            reply = self._knowledge_answer(
                hits,
                fallback=(
                    "پاسخ دقیقی در پایگاه دانش پیدا نکردم. می‌توانید سؤال را روشن‌تر بپرسید یا "
                    "از ادمین بخواهید پایگاه دانش را به‌روز کند."
                ),
            )

        return AgentChatResponse(
            session_key=conversation.session_key,
            reply=redact(reply),
            intent=intent,
            provider="offline",
            citations=hits,
            pending_action=pending_action,
            executed=executed,
            suggestions=suggestions,
        )

    @staticmethod
    def _knowledge_answer(hits: list[Any], *, fallback: str) -> str:
        if not hits:
            return fallback
        best = hits[0]
        return f"{truncate(best.snippet, 700)}\n\n(منبع: {best.source} — {best.title})"

    def _setup_answer(self, hits: list[Any]) -> str:
        steps = [
            "۱) پنل را با اسکریپت رسمی نصب کنید و `/opt/pasarguard/.env` را تنظیم کنید.",
            "۲) با `pasarguard cli generate-temp-key` حساب مالک را بسازید.",
            "۳) یک Core از نوع Xray با JSON معتبر بسازید (حداقل یک inbound).",
            "۴) نود خود را اضافه و متصل کنید.",
            "۵) گروه بسازید و inboundها را به آن بدهید.",
            "۶) هاست بسازید (پورت/SNI/ALPN و در صورت نیاز fragment/noise).",
            "۷) کاربر بسازید و لینک اشتراک را تحویل دهید.",
        ]
        if hits:
            steps.append(f"جزئیات بیشتر: {truncate(hits[0].snippet, 400)}")
        return "\n".join(steps)

    async def _status_answer(self, db: AsyncSession, actor: AgentActor, hits: list[Any]) -> str:
        if not actor.can("agent", "read"):
            return "برای دیدن وضعیت پنل باید دسترسی ادمین داشته باشید. می‌توانم دربارهٔ اتصال یا خرید راهنمایی کنم."
        ctx = tools.ToolContext(db=db, actor=actor, settings=await agent_settings())
        try:
            status = await tools.execute("panel_status", {}, ctx)
        except tools.ToolError as exc:
            return exc.message
        users = status.get("users_by_status") or {}
        users_text = "، ".join(f"{key}: {value}" for key, value in users.items()) or "بدون کاربر"
        return (
            f"هسته‌ها: {status.get('cores')}، نودها: {status.get('nodes')}، "
            f"گروه‌ها: {status.get('groups')}، هاست‌ها: {status.get('hosts')}\nکاربران — {users_text}"
        )

    async def _plans_answer(self, db: AsyncSession, actor: AgentActor, settings: AgentSettings) -> str:
        ctx = tools.ToolContext(db=db, actor=actor, settings=settings)
        try:
            result = await tools.execute("list_plans", {}, ctx)
        except (tools.ToolError, ShopError) as exc:
            return getattr(exc, "message", str(exc))
        plans = result.get("plans") or []
        if not plans:
            return "در حال حاضر پلنی برای فروش فعال نیست."
        lines = ["پلن‌های موجود:"]
        for plan in plans:
            lines.append(
                f"• {plan['name']} — {plan['price']} {plan['currency']}، "
                f"{plan['duration_days']} روز" + (f"، حجم {plan['data_limit']}" if plan.get("data_limit") else "")
            )
        lines.append("برای خرید، شناسهٔ پلن را بگویید تا سفارش بسازم.")
        return "\n".join(lines)

    async def _wallet_answer(self, db: AsyncSession, actor: AgentActor, hits: list[Any]) -> str:
        wallet = await access.load_wallet(db, actor)
        if wallet is None:
            return "کیف پولی برای این حساب ثبت نشده است. برای شارژ، مبلغ و شماره پیگیری واریز را بفرستید.\n" + (
                truncate(hits[0].snippet, 400) if hits else ""
            )
        available = int(wallet.balance) - int(wallet.held)
        return (
            f"موجودی: {int(wallet.balance)} {wallet.currency}، رزروشده: {int(wallet.held)}، "
            f"قابل استفاده: {available}.\nبرای شارژ، مبلغ و شماره پیگیری را بفرستید."
        )

    async def _subscription_answer(self, db: AsyncSession, actor: AgentActor, hits: list[Any]) -> str:
        if actor.user_id is None:
            return (
                "برای گرفتن لینک اشتراک، توکن اشتراک خود را در صفحهٔ اختصاصی (Landing) وارد کنید "
                "یا در ربات تلگرام با همان حسابی که خریده‌اید وارد شوید."
            )
        ctx = tools.ToolContext(db=db, actor=actor, settings=await agent_settings())
        try:
            result = await tools.execute("my_subscription", {}, ctx)
        except tools.ToolError as exc:
            return exc.message
        if not result.get("subscription_url"):
            return "حساب اشتراکی پیدا نشد. با ادمین تماس بگیرید."
        return (
            f"وضعیت: {result.get('status')}\nلینک اشتراک: {result.get('subscription_url')}\n"
            f"مصرف: {result.get('used_traffic')} بایت"
            + (f" از {result.get('data_limit')} بایت" if result.get("data_limit") else "")
        )

    def _smart_answer(self, db: AsyncSession, settings: AgentSettings, hits: list[Any]) -> str:
        if not settings.smart_connection.enabled:
            return "اتصال هوشمند غیرفعال است؛ در تنظیمات دستیار آن را روشن کنید."
        text = (
            "برای انتخاب بهترین ترکیب، تست اتصال را اجرا کنید:\n"
            "۱) صفحهٔ اختصاصی یا ربات تلگرام را باز کنید.\n"
            "۲) دکمهٔ «تست اتصال» را بزنید.\n"
            "۳) نتیجه شامل امتیاز، دلیل انتخاب و تنظیمات Fragment/Mux مخصوص شماست.\n"
            "۴) اگر شبکه عوض شد (Wi-Fi ↔ همراه) تست را تکرار کنید."
        )
        if hits:
            text += "\n\n" + truncate(hits[0].snippet, 400)
        return text

    async def _create_user_proposal(
        self,
        db: AsyncSession,
        *,
        conversation: AgentConversation,
        actor: AgentActor,
        settings: AgentSettings,
        text: str,
    ) -> tuple[str, PendingAction | None]:
        if actor.admin is None or not actor.can("users", "create"):
            return "ساخت کاربر فقط برای ادمین‌هایی است که مجوز users.create دارند.", None

        username_match = re.search(r"(?:کاربر|user)\s*[:=]?\s*([A-Za-z0-9_]{3,32})", text)
        if not username_match:
            return "نام کاربری را هم بنویسید؛ مثال: کاربر ali_01 بساز با ۵۰ گیگ و ۳۰ روز.", None
        arguments: dict[str, Any] = {"username": username_match.group(1)}
        gb_match = re.search(r"(\d+(?:\.\d+)?)\s*(?:گیگ|gb|gig)", text, re.IGNORECASE)
        if gb_match:
            arguments["data_limit_gb"] = float(gb_match.group(1))
        days_match = re.search(r"(\d+)\s*(?:روز|day)", text, re.IGNORECASE)
        if days_match:
            arguments["expire_days"] = int(days_match.group(1))

        action = await self._log_action(
            db,
            conversation=conversation,
            actor=actor,
            tool="admin_create_user",
            arguments=arguments,
            status="proposed",
        )
        conversation.state = {
            **(conversation.state or {}),
            "pending_action": {
                "id": action.id,
                "tool": action.tool,
                "summary": action.summary,
                "arguments": action.arguments or {},
            },
        }
        reply = f"پیشنهاد ساخت کاربر:\n{action.summary}\nاگر موافقید «تایید» و اگر نه «لغو» را بفرستید."
        return reply, PendingAction(
            id=action.id, tool=action.tool, summary=action.summary, arguments=action.arguments or {}
        )


agent_runtime = AgentRuntime()
