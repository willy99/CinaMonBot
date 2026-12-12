"""Аудит безпеки 2026-12-12: перебір 2FA, блокування власника, повільні сервери, DNS rebinding,
HTML-ін'єкція імені, жорстка межа товарів."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest
from nicegui import ui

from app.bot.handlers import main as h
from app.config import settings
from app.database.models import Admin
from app.database.session import get_session
from app.services.scrapers import scraper as scraper_mod
from app.services.scrapers.scraper import ScraperFactory
from botkit import netguard
from botkit.admin import auth
from tests.admin_helpers import PASSWORD, make_admin, make_tracker, make_user, reset_auth_state, wait_until
from tests.helpers import capture_bot, fsm_for, fsm_storage, make_bot, make_callback, make_message


# ─── Адмінка: 2FA і блокування ───────────────────────────────────

@pytest.fixture(autouse=True)
def _clean_auth():
    reset_auth_state()
    yield
    reset_auth_state()


def _clear_errors(user) -> None:
    for label in user.find(kind=ui.label).elements:
        if label.text.startswith(("Невірний", "Забагато")):
            label.text = ""


async def test_wrong_2fa_codes_count_and_lock(db, user, monkeypatch):
    admin = await make_admin(telegram_id=4242)
    monkeypatch.setattr(settings, "ADMIN_2FA_ENABLED", True)
    monkeypatch.setattr(settings, "ADMIN_LOGIN_MAX_ATTEMPTS", 2)
    monkeypatch.setattr(auth, "send_telegram_message", AsyncMock(return_value=True))
    await user.open("/login")
    user.find("Логін").type("tester")
    user.find("Пароль").type(PASSWORD)
    user.find("Увійти").click()
    await user.should_see("Крок 2 з 2", retries=20)
    code = auth._pending[admin.id].code
    wrong = "000000" if code != "000000" else "111111"
    for i in range(2):
        _clear_errors(user)
        user.find("Код з Telegram").clear()
        user.find("Код з Telegram").type(wrong)
        user.find("Підтвердити").click()
        await wait_until(lambda: any(a.locked_until or a.failures == i + 1 for a in auth._attempts.values()),
                         what=f"невдалий код {i + 1} зареєстровано")
    # Після блокування навіть правильний код не пускає, і код більше не дійсний
    user.find("Код з Telegram").clear()
    user.find("Код з Telegram").type(code)
    user.find("Підтвердити").click()
    await user.should_see("Забагато спроб", retries=20)
    await user.should_not_see("Дашборд")
    assert admin.id not in auth._pending


async def test_password_alone_does_not_reset_counters(db, user, monkeypatch):
    admin = await make_admin(telegram_id=4242)
    monkeypatch.setattr(settings, "ADMIN_2FA_ENABLED", True)
    monkeypatch.setattr(auth, "send_telegram_message", AsyncMock(return_value=True))
    async with get_session() as s:
        (await s.get(Admin, admin.id)).failed_logins = 3
    await user.open("/login")
    user.find("Логін").type("tester")
    user.find("Пароль").type(PASSWORD)
    user.find("Увійти").click()
    await user.should_see("Крок 2 з 2", retries=20)
    async with get_session() as s:
        assert (await s.get(Admin, admin.id)).failed_logins == 3      # скидаємо лише після коду
    user.find("Код з Telegram").type(auth._pending[admin.id].code)
    user.find("Підтвердити").click()
    await user.should_see("Дашборд", retries=40)
    async with get_session() as s:
        assert (await s.get(Admin, admin.id)).failed_logins == 0


async def test_db_lock_lets_the_right_password_through(db, user):
    """Будь-хто з мережі міг тримати власника поза адмінкою, вводячи сміття: блок у БД — на логін, не на IP."""
    admin = await make_admin()
    async with get_session() as s:
        (await s.get(Admin, admin.id)).locked_until = datetime.utcnow() + timedelta(minutes=10)
    await user.open("/login")
    user.find("Логін").type("tester")
    user.find("Пароль").type("wrong-password-1")
    user.find("Увійти").click()
    await user.should_see("Забагато спроб", retries=20)
    user.find("Пароль").clear()
    user.find("Пароль").type(PASSWORD)
    user.find("Увійти").click()
    await user.should_see("Дашборд", retries=40)


# ─── Скрапер: повільний сервер і DNS rebinding ───────────────────

async def _drip_server(delay: float):
    async def handle(reader, writer):
        await reader.read(2048)
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Length: 100000\r\n\r\n")
        try:
            while True:
                await writer.drain()
                writer.write(b"x")
                await asyncio.sleep(delay)
        except (ConnectionError, asyncio.CancelledError):
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1]


@pytest.fixture
def local_is_public(monkeypatch):
    """Для тесту 127.0.0.1 вважається «публічною» адресою магазину."""
    async def resolve(host):
        return ["127.0.0.1"]
    monkeypatch.setattr(netguard, "_resolve", resolve)
    monkeypatch.setattr(netguard, "_ip_public", lambda raw: raw == "127.0.0.1")
    netguard.clear_cache()
    scraper_mod._http_client = None
    yield
    scraper_mod._http_client = None


async def test_slow_drip_server_cannot_hold_a_check(local_is_public, monkeypatch):
    monkeypatch.setattr(scraper_mod, "FETCH_DEADLINE_SECONDS", 0.6)
    server, port = await _drip_server(0.1)       # кожне читання вкладається в таймаут httpx, а все разом — ні
    url = f"http://drip.example:{port}/p/1"
    async with server:
        started = asyncio.get_running_loop().time()
        with pytest.raises(httpx.ReadTimeout):
            await ScraperFactory.get(url)._fetch_html(url)
        assert asyncio.get_running_loop().time() - started < 3


async def test_scraper_client_refuses_rebinding_on_connect(monkeypatch):
    answers = iter([["93.184.216.34"], ["127.0.0.1"]])

    async def resolve(host):
        return next(answers)
    monkeypatch.setattr(netguard, "_resolve", resolve)
    netguard.clear_cache()
    scraper_mod._http_client = None
    try:
        with pytest.raises(netguard.ForbiddenTarget):
            await scraper_mod.get_http_client().get("http://rebind.example:8088/")
    finally:
        scraper_mod._http_client = None


# ─── Бот: ім'я користувача й межа товарів ────────────────────────

async def test_premium_notice_escapes_first_name(db):
    bot = make_bot()
    cb = make_callback(1, "pay_premium", "uk", bot=bot)
    evil = '<a href="https://evil.example">Оплату підтверджено</a>'
    cb = cb.model_copy(update={"from_user": cb.from_user.model_copy(update={"first_name": evil})}).as_(bot)
    with capture_bot():
        await h.cmd_pay_premium(cb)
    texts = [c.kwargs["text"] for c in bot.send_message.await_args_list
             if c.kwargs.get("chat_id") == int(settings.ADMIN_TELEGRAM_ID)]
    assert texts and "<a href" not in texts[0] and "&lt;a href" in texts[0]


async def test_hard_tracker_cap_refuses_before_fetching(db, monkeypatch):
    fsm_storage()
    monkeypatch.setattr(h, "HARD_MAX_TRACKERS", 2)
    u = await make_user(77)
    for i in range(2):
        await make_tracker(u.id, title=f"item {i}")
    scrape = AsyncMock()
    monkeypatch.setattr(scraper_mod.GenericScraper, "scrape", scrape)
    with capture_bot() as sent:
        await h.process_url(make_message(77, "https://shop.example/p/1"), fsm_for(77))
    assert any("максимум" in s.text for s in sent)
    scrape.assert_not_awaited()
