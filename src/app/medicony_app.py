"""
Main application module that orchestrates Medicover and Medicine functionalities.
"""

import asyncio
import sys
from argparse import Namespace

from src.app.medicine_app import MedicineApp
from src.app.medicover_app import MedicoverApp
from src.bot.interactive_bot import TelegramBot
from src.config import MediConyConfig
from src.database import MedicoverDbClient, PharmaDbClient
from src.logger import log

# Refresh tokens obtained by refreshing expire after ~15 min; max gap = interval + one search cycle
SESSION_KEEPALIVE_INTERVAL_S = 300


class MediCony:
    """
    Main application class that orchestrates Medicover and Medicine functionalities.
    """

    def __init__(self, config: MediConyConfig, args: Namespace):
        self.config = config
        self.args = args

        # Determine command from args
        self.command = self.args.command

        # Lazy initialization for MedicoverApp
        if self.command and ("medicine" not in self.command or "start" in self.command):
            self.medicover_app = MedicoverApp(config, MedicoverDbClient(), args)
        else:
            self.medicover_app = None

        # Lazy initialization for MedicineApp
        if self.command and ("medicine" in self.command or "start" in self.command):
            self.medicine_app = MedicineApp(config, PharmaDbClient(), args)
        else:
            self.medicine_app = None

        # Early check for impossible authentication
        if self.medicover_app:
            from src.medicover.stdin_mfa_provider import is_interactive

            if not self.config.is_telegram_enabled and not is_interactive():
                log.error(
                    "MediCony was started in a non-interactive environment (no TTY) and no Telegram bot is configured."
                )
                log.error("This means MFA verification will NOT be possible. Authentication will fail.")
                log.error("To fix this, please either:")
                log.error(" - Configure a Telegram bot (MEDICONY_TELEGRAM_TOKEN and MEDICONY_TELEGRAM_CHAT_ID)")
                log.error(" - Run MediCony in an interactive terminal")
                log.error(" - Set MEDICONY_INTERACTIVE=true (if you strictly know stdin is available via pipe)")
                sys.exit(1)

    def __getattr__(self, name: str):
        """Delegate attribute lookups to medicover_app or medicine_app."""
        for app in (self.medicover_app, self.medicine_app):
            if app is not None and hasattr(app, name):
                return getattr(app, name)
        raise AttributeError(f"'{type(self).__name__}' object has no attribute '{name}'")

    async def authenticate(self):
        """Authenticate with Medicover API."""
        if self.medicover_app:
            await self.medicover_app.authenticate()
        else:
            log.info("MedicoverApp not initialized (command contains 'medicine' and is not 'start')")

    async def daemon_mode(
        self,
        sleep_period_s: int,
        shutdown_event: asyncio.Event,
        wake_event: asyncio.Event | None = None,
    ):
        log.info(f"Daemon mode. Sleep period: {sleep_period_s}s")

        if self.config.persist_login_sessions and not self.config.encryption_key:
            log.warning(
                "MEDICONY_ENCRYPTION_KEY is not set! The authentication session refresh tokens will be stored in plain text in the database. "
                "It is highly recommended to set this variable in your .env file to enable encryption."
            )

        if not self.medicover_app and not self.medicine_app:
            log.info("Neither MedicoverApp nor MedicineApp initialized, exiting daemon mode")
            return

        from src.medicover.auth import LoginError, MfaLimitExceededError

        try:
            log.info("Authenticating apps in daemon mode...")
            await self.authenticate()
        except (LoginError, MfaLimitExceededError) as e:
            log.warning(
                f"Initial authentication failed due to MFA limit/cooldown: {e}. Daemon will proceed and retry in later cycles."
            )
        except Exception as e:
            log.error(f"Authentication failed during daemon startup: {e}")
            return

        while not shutdown_event.is_set():
            try:
                if self.medicover_app:
                    log.info("=== Starting Medicover appointment search")
                    await self.medicover_app.search_appointments()

                if self.medicine_app:
                    log.info("=== Starting Medicine search")
                    await self.medicine_app.search_medicines()
            except Exception as e:
                log.error(f"Error in daemon cycle: {str(e)}")

            # Check for shutdown before sleeping
            if shutdown_event.is_set():
                log.info("Shutdown requested, exiting daemon mode")
                break

            log.info(f"=== Sleeping for {sleep_period_s}s")

            sleep_task = asyncio.create_task(self._sleep_keeping_sessions_alive(sleep_period_s))
            shutdown_task = asyncio.create_task(shutdown_event.wait())
            wake_task = asyncio.create_task(wake_event.wait()) if wake_event else None
            wait_tasks = {sleep_task, shutdown_task}
            if wake_task is not None:
                wait_tasks.add(wake_task)

            try:
                done, _ = await asyncio.wait(wait_tasks, return_when=asyncio.FIRST_COMPLETED)
            except asyncio.CancelledError:
                log.info("Sleep cancelled, shutting down")
                for t in wait_tasks:
                    t.cancel()
                break
            finally:
                for t in wait_tasks:
                    if not t.done():
                        t.cancel()

            if shutdown_task in done:
                log.info("Shutdown requested during sleep, exiting daemon mode")
                break

            if wake_task and wake_task in done:
                log.info("Wake event received. Skipping remaining sleep and running next cycle now.")
                wake_event.clear()

        log.info("Daemon mode stopped")

    async def _sleep_keeping_sessions_alive(self, sleep_period_s: int):
        remaining = sleep_period_s
        while remaining > 0:
            chunk = min(remaining, SESSION_KEEPALIVE_INTERVAL_S)
            await asyncio.sleep(chunk)
            remaining -= chunk
            if self.medicover_app:
                await self.medicover_app.keep_sessions_alive()

    # Enhanced version of daemon_worker that uses a singleton TelegramBot
    async def daemon_worker(self, sleep_period_s: int, shutdown_event: asyncio.Event):
        if not self.medicover_app or not self.medicine_app:
            log.info("MedicoverApp and MedicineApp must be both initialized, exiting daemon worker")
            return

        # Wake event to allow external triggers (e.g., Telegram command) to skip sleep
        wake_event = asyncio.Event()

        telegram_bot = TelegramBot(
            self.medicover_app.watch_service,
            self.medicine_app.medicine_service,
            wake_event,
        )

        from src.bot.mfa_provider import TelegramMfaProvider
        from src.medicover.stdin_mfa_provider import stdin_mfa_provider

        mfa_provider = TelegramMfaProvider(telegram_bot.bot, telegram_bot.dp)

        async def dual_mfa_provider(channel: str):
            tasks = set()

            # Send Telegram prompt first so its logs appear before stdin prompt
            if await mfa_provider.send_prompt(channel):
                t1 = asyncio.create_task(mfa_provider.wait_for_reply())
                tasks.add(t1)
            else:
                t1 = None

            from src.medicover.stdin_mfa_provider import is_interactive

            if is_interactive():
                t2 = asyncio.create_task(stdin_mfa_provider(channel))
                tasks.add(t2)
            else:
                t2 = None

            while tasks:
                done, tasks = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                result_task = done.pop()
                try:
                    res = result_task.result()
                except Exception as e:
                    log.error(f"MFA provider resulted in error: {e}")
                    res = None

                if res is not None:
                    # Got a valid code — cancel the remaining provider(s) and return
                    for p in tasks:
                        p.cancel()
                    for p in tasks:
                        try:
                            await p
                        except (asyncio.CancelledError, Exception):
                            pass

                    # Visual cue if CLI lost the race
                    if t1 and result_task == t1:
                        print("\n[MFA code provided via Telegram]")

                    return res

                # The first provider returned None (e.g., stdin EOFError in Docker).
                # Fall through to wait for the remaining provider(s).
                if tasks:
                    log.info("First MFA provider returned no code, waiting for the other provider...")

            # All providers exhausted without a valid code
            log.error("All MFA providers failed to return a code")
            return None

        self.medicover_app.set_mfa_code_provider(dual_mfa_provider)

        async def report_mfa_result(success: bool, message: str):
            # Only report to Telegram if it's initialized and was part of the process
            if mfa_provider:
                await mfa_provider.send_verification_result(success, message)

        self.medicover_app.set_mfa_result_callback(report_mfa_result)

        # Run bot and main loop as cancellable tasks; cancel on shutdown for fast exit
        bot_task = asyncio.create_task(telegram_bot.dispatch_interactive_bot(shutdown_event))
        loop_task = asyncio.create_task(self.daemon_mode(sleep_period_s, shutdown_event, wake_event))

        shutdown_wait = asyncio.create_task(shutdown_event.wait())
        try:
            # Wait until either shutdown is requested or any task finishes
            done, pending = await asyncio.wait(
                {bot_task, loop_task, shutdown_wait},
                return_when=asyncio.FIRST_COMPLETED,
            )

            # If shutdown requested, cancel running tasks
            if shutdown_wait in done:
                for t in (bot_task, loop_task):
                    if not t.done():
                        t.cancel()
            else:
                # If any of the tasks finished (error or normal), cancel the other and stop
                for t in (bot_task, loop_task):
                    if not t.done():
                        t.cancel()

            # Await cancellations to settle
            for t in (bot_task, loop_task):
                try:
                    await t
                except asyncio.CancelledError:
                    pass
        finally:
            for t in (shutdown_wait,):
                if not t.done():
                    t.cancel()
            log.info("Daemon worker stopped. Cleaning up resources...")
