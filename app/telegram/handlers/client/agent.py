"""Telegram side of the panel assistant.

Customers and admins chat with the same runtime the API uses. A plain message (or ``/agent``)
goes to the agent; the runtime decides what the identity may do, proposes write actions and waits
for an explicit confirmation button.
"""

from html import escape

from aiogram import F, Router
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.access import AgentActor
from app.agent.runtime import AgentError, agent_runtime
from app.agent.shop import ShopError
from app.agent.smart_connection import SmartConnectionError
from app.agent.text import truncate
from app.agent.tools import ToolError
from app.models.admin import AdminDetails
from app.settings import agent_settings

router = Router(name="agent")

QUICK_ACTIONS = (
    ("🩺 راه‌اندازی", "راه‌اندازی پنل را مرحله به مرحله بگو"),
    ("🛒 پلن‌ها", "پلن‌های فروشگاه را نشان بده"),
    ("👛 کیف پول", "موجودی کیف پول من چقدر است؟"),
    ("📶 تست اتصال", "تست اتصال هوشمند را چطور اجرا کنم؟"),
)


def _keyboard(pending_action_id: int | None = None) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if pending_action_id is not None:
        rows.append(
            [
                InlineKeyboardButton(text="✅ تایید", callback_data=f"agent:confirm:{pending_action_id}"),
                InlineKeyboardButton(text="🚫 لغو", callback_data=f"agent:cancel:{pending_action_id}"),
            ]
        )
    quick_row: list[InlineKeyboardButton] = []
    for index, (label, prompt) in enumerate(QUICK_ACTIONS):
        quick_row.append(InlineKeyboardButton(text=label, callback_data=f"agent:ask:{index}"))
        if len(quick_row) == 2:
            rows.append(quick_row)
            quick_row = []
    if quick_row:
        rows.append(quick_row)
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _run(
    *,
    db: AsyncSession,
    text: str,
    admin: AdminDetails | None,
    chat_id: int,
    confirm_action_id: int | None = None,
):
    settings = await agent_settings()
    if admin is not None:
        actor = AgentActor.from_admin(admin, locale=settings.language)
        if not actor.can("agent", "chat"):
            return None
    else:
        if not settings.telegram_allow_clients:
            return None
        actor = AgentActor.anonymous(telegram_id=chat_id, locale=settings.language)
    return await agent_runtime.chat(
        db,
        text=text,
        actor=actor,
        session_key=f"telegram:{chat_id}",
        channel="telegram",
        locale=settings.language,
        confirm_action_id=confirm_action_id,
    )


def _answer_text(reply: str) -> str:
    text = truncate(reply.strip() or "…", 3800)
    return escape(text)


@router.message(Command("agent", "ask"))
async def agent_command(
    message: Message,
    command: CommandObject,
    db: AsyncSession,
    admin: AdminDetails | None = None,
    state: FSMContext | None = None,
):
    settings = await agent_settings()
    if not settings.enable or not settings.telegram_enable:
        return
    if state is not None and await state.get_state() is not None:
        return

    prompt = (command.args or "").strip()
    if not prompt:
        await message.answer(
            "دستیار پنل آماده است. سؤال یا دستورت را بنویس یا یکی از گزینه‌ها را انتخاب کن.",
            reply_markup=_keyboard(),
        )
        return

    try:
        response = await _run(db=db, text=prompt, admin=admin, chat_id=message.chat.id)
    except (AgentError, ToolError, ShopError, SmartConnectionError) as exc:
        await message.answer(escape(getattr(exc, "message", str(exc))))
        return
    if response is None:
        await message.answer("دستیار برای این حساب فعال نیست.")
        return

    pending_id = response.pending_action.id if response.pending_action else None
    await message.answer(_answer_text(response.reply), reply_markup=_keyboard(pending_id))


@router.callback_query(F.data.startswith("agent:"))
async def agent_callback(
    callback: CallbackQuery,
    db: AsyncSession,
    admin: AdminDetails | None = None,
):
    if callback.data is None or callback.message is None:
        return
    parts = callback.data.split(":")
    if len(parts) < 3:
        return
    action, value = parts[1], parts[2]

    if action == "ask":
        try:
            index = int(value)
            prompt = QUICK_ACTIONS[index][1]
        except ValueError, IndexError:
            await callback.answer("گزینه نامعتبر است", show_alert=True)
            return
        await callback.answer()
        response = await _run(db=db, text=prompt, admin=admin, chat_id=callback.message.chat.id)
        if response is None:
            return
        pending_id = response.pending_action.id if response.pending_action else None
        await callback.message.answer(_answer_text(response.reply), reply_markup=_keyboard(pending_id))
        return

    if action in {"confirm", "cancel"}:
        try:
            action_id = int(value)
        except ValueError:
            await callback.answer("شناسه نامعتبر", show_alert=True)
            return
        await callback.answer()
        text = "تایید" if action == "confirm" else "لغو"
        try:
            response = await _run(
                db=db,
                text=text,
                admin=admin,
                chat_id=callback.message.chat.id,
                confirm_action_id=action_id if action == "confirm" else None,
            )
        except (AgentError, ToolError, ShopError, SmartConnectionError) as exc:
            await callback.message.answer(escape(getattr(exc, "message", str(exc))))
            return
        if response is None:
            return
        pending_id = response.pending_action.id if response.pending_action else None
        await callback.message.answer(_answer_text(response.reply), reply_markup=_keyboard(pending_id))


@router.message(F.text & ~F.text.startswith("/"))
async def agent_free_text(
    message: Message,
    db: AsyncSession,
    admin: AdminDetails | None = None,
    state: FSMContext | None = None,
):
    """Free-form chat. Registered after the subscription-token handler, so tokens still work."""
    settings = await agent_settings()
    if not settings.enable or not settings.telegram_enable:
        return
    if state is not None and await state.get_state() is not None:
        return

    text = (message.text or "").strip()
    if not text:
        return

    try:
        response = await _run(db=db, text=text, admin=admin, chat_id=message.chat.id)
    except (AgentError, ToolError, ShopError, SmartConnectionError) as exc:
        await message.answer(escape(getattr(exc, "message", str(exc))))
        return
    if response is None:
        return

    pending_id = response.pending_action.id if response.pending_action else None
    await message.answer(_answer_text(response.reply), reply_markup=_keyboard(pending_id))
