from aiogram import Router

from . import agent, show_info

router = Router(name="client")

# The token handler must stay first; it skips anything that is not a subscription token so the
# agent can answer free-form questions.
router.include_router(show_info.router)
router.include_router(agent.router)
