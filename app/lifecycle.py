import asyncio
import inspect
from contextlib import asynccontextmanager

startup_functions = []
shutdown_functions = []
# Run after every other shutdown hook, including the ones registered while the app is starting.
last_shutdown_functions = []


def on_startup(func, *, first: bool = False):
    if func not in startup_functions:
        if first:
            startup_functions.insert(0, func)
        else:
            startup_functions.append(func)
    return func


def on_shutdown(func, *, last: bool = False):
    functions = last_shutdown_functions if last else shutdown_functions
    if func not in functions:
        functions.append(func)
    return func


def _accepts_app(func) -> bool:
    try:
        return "app" in inspect.signature(func).parameters
    except TypeError, ValueError:
        return False


async def _invoke(func, app):
    if not callable(func):
        return
    accepts_app = _accepts_app(func)
    if asyncio.iscoroutinefunction(func):
        if accepts_app:
            await func(app=app)
        else:
            await func()
    else:
        if accepts_app:
            func(app=app)
        else:
            func()


@asynccontextmanager
async def lifespan(app):
    # The last hooks also run after a failed startup, so they must not depend on a complete one.
    try:
        for func in startup_functions:
            await _invoke(func, app)
        yield

        for func in shutdown_functions:
            await _invoke(func, app)
    finally:
        for func in last_shutdown_functions:
            await _invoke(func, app)
