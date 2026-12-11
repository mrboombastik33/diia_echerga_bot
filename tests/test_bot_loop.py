"""send_periodic_data з підміненими API/БД/Telegram: перевіряємо логіку алертів."""
import asyncio

import pytest

import bot as botmod

USER = 42
KPP_A = {"id": 1, "country_id": 10, "title": "Ягодин", "wait_time": 7200,
         "is_paused": False, "vehicle_in_active_queues_counts": 15}
KPP_B = {"id": 2, "country_id": 10, "title": "Краківець", "wait_time": 60}


class Env:
    def __init__(self):
        self.thresholds = []
        self.rows_by_country = {}     # country_id -> rows | None (збій)
        self.fetch_calls = []
        self.sent = []                # (user_id, text) від send_long_message
        self.bot_msgs = []            # bot.send_message
        self.burst_sleep = 0.005      # реальна тривалість "5 с" між повідомленнями серії


@pytest.fixture
def env(monkeypatch):
    e = Env()
    real_sleep = asyncio.sleep

    async def fast_sleep(d):
        # sleep(5) із серії стискаємо; інтервал циклу (<1 с) лишаємо як є
        await real_sleep(e.burst_sleep if d >= 1 else d)

    async def get_thresholds(user_id):
        return list(e.thresholds)

    async def fetch_workload(country_id):
        e.fetch_calls.append(country_id)
        return e.rows_by_country.get(country_id)

    async def send_long_message(user_id, text, reply_markup=None):
        e.sent.append((user_id, text))

    async def bot_send_message(user_id, text, **kw):
        e.bot_msgs.append((user_id, text))

    monkeypatch.setattr(botmod.asyncio, "sleep", fast_sleep)
    monkeypatch.setattr(botmod, "get_user_thresholds_database", get_thresholds)
    monkeypatch.setattr(botmod, "fetch_workload", fetch_workload)
    monkeypatch.setattr(botmod, "send_long_message", send_long_message)
    monkeypatch.setattr(botmod.bot, "send_message", bot_send_message)
    monkeypatch.setattr(botmod, "task_manager", botmod.TaskManager())
    botmod.active_alerts.clear()
    yield e
    botmod.task_manager.stop_tasks(USER)
    botmod.active_alerts.clear()


def th(kpp_id, threshold, country_id=10):
    return {"kpp_id": kpp_id, "country_id": country_id, "threshold": threshold}


def start(interval=0.02):
    botmod.task_manager.start_task(USER, botmod.send_periodic_data(USER, interval))


async def wait_for(cond, timeout=2.0):
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while loop.time() < end:
        if cond():
            return True
        await asyncio.sleep(0.005)
    return cond()


async def test_alert_burst_of_five_when_above_threshold(env):
    env.thresholds = [th(1, 3600)]
    env.rows_by_country = {10: [KPP_A]}
    start()

    assert await wait_for(lambda: len(env.sent) >= 5)
    text = env.sent[0][1]
    assert "Ягодин" in text and "2 годин" in text and "15" in text
    assert "Черга обслуговується" in text
    assert env.sent[0][0] == USER


async def test_paused_queue_text(env):
    env.thresholds = [th(1, 0)]
    env.rows_by_country = {10: [{**KPP_A, "is_paused": True}]}
    start()
    assert await wait_for(lambda: env.sent)
    assert "Черга не обслуговується" in env.sent[0][1]


async def test_no_alert_below_or_equal_threshold(env):
    env.thresholds = [th(1, 7200), th(2, 3600)]  # A == поріг, B нижче порогу
    env.rows_by_country = {10: [KPP_A, KPP_B]}
    start()

    assert await wait_for(lambda: len(env.fetch_calls) >= 3)
    assert env.sent == []


async def test_one_fetch_per_country_per_cycle(env):
    env.thresholds = [th(1, 99999), th(2, 99999), th(3, 99999, country_id=20)]
    env.rows_by_country = {10: [KPP_A, KPP_B], 20: [{"id": 3, "wait_time": 1}]}
    start(interval=0.5)

    assert await wait_for(lambda: len(env.fetch_calls) >= 2)
    await asyncio.sleep(0.05)
    assert sorted(env.fetch_calls) == [10, 20]  # перший цикл: по одному разу


async def test_missing_kpp_or_wait_time_is_ignored(env):
    env.thresholds = [th(999, 0), th(2, 0)]
    env.rows_by_country = {10: [{"id": 2, "title": "без wait_time"}]}
    start()
    assert await wait_for(lambda: len(env.fetch_calls) >= 3)
    assert env.sent == []


async def test_no_overlapping_bursts_for_same_kpp(env):
    env.burst_sleep = 0.3          # серія повільна, цикл швидкий (кожні 10 мс)
    env.thresholds = [th(1, 0)]
    env.rows_by_country = {10: [KPP_A]}
    start(interval=0.01)

    assert await wait_for(lambda: env.sent)
    await asyncio.sleep(0.15)      # ~15 циклів перевірки за цей час
    assert len(env.sent) == 1      # нова серія не стартувала, поки йде перша
    assert botmod.active_alerts == {(USER, 1)}


async def test_loop_is_not_blocked_by_burst(env):
    """Серія для КПП 1 повільна (0.4 с між повідомленнями), але КПП 2 не чекає."""
    env.burst_sleep = 0.4
    env.thresholds = [th(1, 0)]
    env.rows_by_country = {10: [KPP_A, {**KPP_B, "wait_time": 500}]}
    start(interval=0.01)
    assert await wait_for(lambda: any("Ягодин" in t for _, t in env.sent))

    # додаємо другий КПП, поки перша серія ще йде
    env.thresholds = [th(1, 0), th(2, 0)]
    assert await wait_for(lambda: any("Краківець" in t for _, t in env.sent), timeout=0.3)
    a_msgs = [t for _, t in env.sent if "Ягодин" in t]
    assert len(a_msgs) < 5  # перша серія ще не закінчилась


async def test_stop_cancels_burst_and_frees_key(env):
    env.thresholds = [th(1, 0)]
    env.rows_by_country = {10: [KPP_A]}
    start()
    assert await wait_for(lambda: env.sent)

    botmod.task_manager.stop_tasks(USER)
    await asyncio.sleep(0.05)

    assert botmod.active_alerts == set()
    n = len(env.sent)
    await asyncio.sleep(0.1)
    assert len(env.sent) == n  # більше нічого не надсилається
    assert not botmod.task_manager.is_active(USER)


async def test_alert_resumes_after_burst_finishes_if_still_above(env):
    env.thresholds = [th(1, 0)]
    env.rows_by_country = {10: [KPP_A]}
    start(interval=0.01)
    assert await wait_for(lambda: len(env.sent) >= 10)  # друга серія стартувала


async def test_blind_warning_sent_once_and_recovery_once(env, monkeypatch):
    monkeypatch.setattr(botmod, "BLIND_AFTER", 0.05)
    env.thresholds = [th(1, 99999)]
    env.rows_by_country = {10: None}  # API недоступне
    start(interval=0.01)

    assert await wait_for(lambda: any("⚠️" in t for _, t in env.bot_msgs))
    await asyncio.sleep(0.1)
    assert sum("⚠️" in t for _, t in env.bot_msgs) == 1   # не спамить

    env.rows_by_country = {10: [KPP_A]}
    assert await wait_for(lambda: any("✅" in t for _, t in env.bot_msgs))
    await asyncio.sleep(0.1)
    assert sum("✅" in t for _, t in env.bot_msgs) == 1

    # і знову можна попередити при новому збої
    env.rows_by_country = {10: None}
    assert await wait_for(lambda: sum("⚠️" in t for _, t in env.bot_msgs) == 2)


async def test_no_blind_warning_for_short_outage(env, monkeypatch):
    monkeypatch.setattr(botmod, "BLIND_AFTER", 10)
    env.thresholds = [th(1, 99999)]
    env.rows_by_country = {10: None}
    start(interval=0.01)
    assert await wait_for(lambda: len(env.fetch_calls) >= 5)
    assert env.bot_msgs == []


async def test_partial_failure_is_not_blind(env, monkeypatch):
    """Одна країна відповідає — моніторинг не «сліпий»."""
    monkeypatch.setattr(botmod, "BLIND_AFTER", 0.03)
    env.thresholds = [th(1, 99999), th(3, 99999, country_id=20)]
    env.rows_by_country = {10: [KPP_A], 20: None}
    start(interval=0.01)
    assert await wait_for(lambda: len(env.fetch_calls) >= 10)
    assert env.bot_msgs == []


async def test_no_thresholds_means_no_requests(env):
    env.thresholds = []
    start(interval=0.01)
    await asyncio.sleep(0.1)
    assert env.fetch_calls == []


async def test_loop_survives_unexpected_exception(env, monkeypatch):
    calls = {"n": 0}

    async def flaky(user_id):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("db hiccup")
        return [th(1, 0)]

    monkeypatch.setattr(botmod, "get_user_thresholds_database", flaky)
    env.rows_by_country = {10: [KPP_A]}
    start(interval=0.01)
    assert await wait_for(lambda: env.sent)  # після помилки цикл живий


async def test_cancel_stops_loop_cleanly(env):
    env.thresholds = [th(1, 99999)]
    env.rows_by_country = {10: [KPP_A]}
    start(interval=0.01)
    await wait_for(lambda: env.fetch_calls)
    botmod.task_manager.stop_tasks(USER)
    await asyncio.sleep(0.05)
    assert not botmod.task_manager.is_active(USER)


# ---- кнопки: дані з кешу, без блокувань ----

class Msg:
    def __init__(self):
        self.from_user = type("U", (), {"id": USER})()
        self.answers = []

    async def answer(self, text, **kw):
        self.answers.append(text)


class FakeState:
    async def clear(self):
        pass


@pytest.fixture
def buttons(env, monkeypatch):
    async def show_user_data(user_id):
        return [{"id": 1, "country_id": 10, "threshold": 3600}, {"id": 2, "country_id": 10, "threshold": 600}]
    monkeypatch.setattr(botmod, "show_user_data", show_user_data)
    return env


async def test_show_data_uses_get_entry_and_marks_stale(buttons, monkeypatch):
    async def get_entry(country_id, kpp_id):
        return (KPP_A, 200.0) if kpp_id == 1 else (None, None)
    monkeypatch.setattr(botmod, "get_entry", get_entry)

    await botmod.show_data(Msg(), FakeState())

    text = buttons.sent[-1][1]
    assert "Ягодин" in text and "(дані 200 с тому)" in text
    assert "КПП 2: дані тимчасово недоступні" in text   # не зникає мовчки


async def test_show_data_fresh_has_no_stale_note(buttons, monkeypatch):
    async def get_entry(country_id, kpp_id):
        return KPP_A, 5.0
    monkeypatch.setattr(botmod, "get_entry", get_entry)
    await botmod.show_data(Msg(), FakeState())
    assert "с тому" not in buttons.sent[-1][1]


async def test_settings_show_thresholds_even_if_api_down(buttons, monkeypatch):
    async def get_entry(country_id, kpp_id):
        return None, None
    monkeypatch.setattr(botmod, "get_entry", get_entry)

    await botmod.show_kpp_settings(Msg(), FakeState())

    text = buttons.sent[-1][1]
    assert "Поріг очікування: 1 годин" in text and "КПП 1" in text and "КПП 2" in text


async def test_buttons_do_not_call_fetch_workload(buttons, monkeypatch):
    async def get_entry(country_id, kpp_id):
        return KPP_A, 1.0
    monkeypatch.setattr(botmod, "get_entry", get_entry)
    await botmod.show_data(Msg(), FakeState())
    await botmod.show_kpp_settings(Msg(), FakeState())
    assert buttons.fetch_calls == []


# ---- реальний формат API v5: немає wait_time, лише timing.header.text ----

def api_row(kpp_id, text, **extra):
    return {"id": kpp_id, "country_id": 10, "title": f"КПП {kpp_id}", "is_paused": True,
            "vehicle_in_active_queues_counts": 871,
            "timing": {"header": {"text": text, "label": "Час очікування"}, "additional": None, "notice": None},
            **extra}


async def test_alert_fires_for_real_api_shape_without_wait_time(env):
    """Регресія: API перестав віддавати wait_time, і бот мовчки не слав алертів."""
    env.thresholds = [th(14, 3600)]
    env.rows_by_country = {10: [api_row(14, "7 дн 2 год")]}
    start()

    assert await wait_for(lambda: len(env.sent) >= 5)
    assert "7 днів 2 годин" in env.sent[0][1]


async def test_no_alert_when_timing_text_below_threshold(env):
    env.thresholds = [th(14, 3600)]
    env.rows_by_country = {10: [api_row(14, "18 хв")]}
    start()
    assert await wait_for(lambda: len(env.fetch_calls) >= 3)
    assert env.sent == []


async def test_unparseable_timing_triggers_blind_warning(env, monkeypatch, caplog):
    """Формат змінився → не мовчимо: лог + попередження користувачу."""
    monkeypatch.setattr(botmod, "BLIND_AFTER", 0.05)
    env.thresholds = [th(14, 0)]
    env.rows_by_country = {10: [api_row(14, "щось нове")]}
    start(interval=0.01)

    assert await wait_for(lambda: any("⚠️" in t for _, t in env.bot_msgs))
    assert "не вдалося визначити час очікування" in caplog.text
    assert env.sent == []


async def test_alert_and_cycle_are_logged(env, caplog):
    import logging
    caplog.set_level(logging.INFO)
    env.thresholds = [th(14, 3600)]
    env.rows_by_country = {10: [api_row(14, "7 дн 2 год")]}
    start()
    assert await wait_for(lambda: env.sent)
    assert "Алерт для юзера" in caplog.text
    assert "Результат перевірки" in caplog.text and "14=" in caplog.text


async def test_show_data_with_real_api_shape(buttons, monkeypatch):
    async def get_entry(country_id, kpp_id):
        return api_row(kpp_id, "7 дн 2 год"), 1.0
    monkeypatch.setattr(botmod, "get_entry", get_entry)
    await botmod.show_data(Msg(), FakeState())
    text = buttons.sent[-1][1]
    assert "7 днів 2 годин" in text and "0 хвилин" not in text


async def test_show_data_unparseable_shows_na_not_zero(buttons, monkeypatch):
    async def get_entry(country_id, kpp_id):
        return api_row(kpp_id, "???"), 1.0
    monkeypatch.setattr(botmod, "get_entry", get_entry)
    await botmod.show_data(Msg(), FakeState())
    assert "Час очікування: н/д" in buttons.sent[-1][1]


# ---- відновлення моніторингу після рестарту ----

from aiogram.exceptions import TelegramForbiddenError
from aiogram.methods import SendMessage


@pytest.fixture
def restore(env, monkeypatch):
    """env + підмінені стан моніторингу в БД і закріплене повідомлення."""
    env.active = set()
    env.status = []

    async def get_active_monitoring_users():
        return sorted(env.active)

    async def set_monitoring_active(user_id, active):
        (env.active.add if active else env.active.discard)(user_id)

    async def update_status_message(user_id, text):
        env.status.append((user_id, text))

    monkeypatch.setattr(botmod, "get_active_monitoring_users", get_active_monitoring_users)
    monkeypatch.setattr(botmod, "set_monitoring_active", set_monitoring_active)
    monkeypatch.setattr(botmod, "update_status_message", update_status_message)
    return env


async def test_restore_starts_monitoring_and_notifies(restore):
    restore.active = {USER}
    restore.thresholds = [th(1, 99999)]
    restore.rows_by_country = {10: [KPP_A]}

    await botmod.restore_monitoring()

    assert botmod.task_manager.is_active(USER)
    assert await wait_for(lambda: restore.fetch_calls)        # цикл справді працює
    assert restore.status == [(USER, "🟢 Моніторинг активний")]
    assert any("відновлено" in text for _, text in restore.bot_msgs)


async def test_restore_skips_and_clears_user_without_kpp(restore):
    restore.active = {USER}
    restore.thresholds = []

    await botmod.restore_monitoring()

    assert not botmod.task_manager.is_active(USER)
    assert restore.active == set()
    assert restore.bot_msgs == []


async def test_restore_does_not_duplicate_running_task(restore):
    restore.active = {USER}
    restore.thresholds = [th(1, 99999)]
    start(interval=0.5)
    before = list(botmod.task_manager.user_tasks[USER])

    await botmod.restore_monitoring()

    assert botmod.task_manager.user_tasks[USER] == before
    assert restore.bot_msgs == []


async def test_restore_user_who_blocked_bot_is_stopped_and_cleared(restore, monkeypatch):
    restore.active = {USER}
    restore.thresholds = [th(1, 99999)]

    async def blocked(user_id, text, **kw):
        raise TelegramForbiddenError(method=SendMessage(chat_id=user_id, text=text),
                                     message="Forbidden: bot was blocked by the user")
    monkeypatch.setattr(botmod.bot, "send_message", blocked)

    await botmod.restore_monitoring()
    await asyncio.sleep(0.01)

    assert not botmod.task_manager.is_active(USER)
    assert restore.active == set()


async def test_restore_survives_db_failure(restore, monkeypatch):
    async def broken():
        raise RuntimeError("БД недоступна")
    monkeypatch.setattr(botmod, "get_active_monitoring_users", broken)

    await botmod.restore_monitoring()   # не падає — бот має стартувати й без відновлення

    assert not botmod.task_manager.is_active(USER)


async def test_start_and_stop_buttons_persist_flag(restore):
    restore.thresholds = [th(1, 99999)]
    restore.rows_by_country = {10: [KPP_A]}

    await botmod.start_checking(Msg(), FakeState())
    assert restore.active == {USER}

    await botmod.stop_checking(Msg(), FakeState())
    assert restore.active == set()
    assert not botmod.task_manager.is_active(USER)


async def test_stop_clears_flag_even_if_task_already_gone(restore):
    restore.active = {USER}   # напр. таска впала, а прапорець лишився
    msg = Msg()
    await botmod.stop_checking(msg, FakeState())
    assert restore.active == set()
    assert "неактивна" in msg.answers[-1]


async def test_start_button_survives_db_failure(restore, monkeypatch):
    restore.thresholds = [th(1, 99999)]

    async def broken(user_id, active):
        raise RuntimeError("БД недоступна")
    monkeypatch.setattr(botmod, "set_monitoring_active", broken)
    msg = Msg()

    await botmod.start_checking(msg, FakeState())

    assert botmod.task_manager.is_active(USER)
    assert "Запустив" in msg.answers[-1]


async def test_main_restores_before_polling(monkeypatch):
    calls = []

    async def init_db():
        calls.append("init_db")

    async def restore_monitoring():
        calls.append("restore")

    async def start_polling(bot):
        calls.append("polling")

    async def noop():
        pass

    monkeypatch.setattr(botmod, "init_db", init_db)
    monkeypatch.setattr(botmod, "restore_monitoring", restore_monitoring)
    monkeypatch.setattr(botmod.dp, "start_polling", start_polling)
    monkeypatch.setattr(botmod, "close_session", noop)
    monkeypatch.setattr(botmod.bot.session, "close", noop)

    await botmod.main()

    assert calls == ["init_db", "restore", "polling"]


# ---- вибір КПП за назвою ----

LUZH_S = {"id": 86, "country_id": 167, "title": "Лужанка – Берегшурань (для вантажівок ≤ 7,5 тонн)"}
LUZH_L = {"id": 79, "country_id": 167, "title": "Лужанка – Берегшурань (для порожніх вантажівок ≥ 7,5 тонн)"}


class KppMsg(Msg):
    def __init__(self, text):
        super().__init__()
        self.text = text
        self.markups = []

    async def answer(self, text, reply_markup=None, **kw):
        self.answers.append(text)
        self.markups.append(reply_markup)


class RecState:
    def __init__(self):
        self.data, self.state = {}, None

    async def update_data(self, **kw):
        self.data.update(kw)

    async def set_state(self, st):
        self.state = st


@pytest.fixture
def kpp_search(monkeypatch):
    """Справжній search_kpps, підмінений лише список КПП від API."""
    from additional_functionality import slow_parsing
    rows = {"value": [LUZH_S, LUZH_L, KPP_A]}

    async def fetch_workload():
        return rows["value"]
    monkeypatch.setattr(slow_parsing, "fetch_workload", fetch_workload)
    return rows


def _buttons(markup):
    return [row[0].text for row in markup.keyboard]


async def test_several_matches_offer_choice_and_keep_waiting(kpp_search):
    msg, st = KppMsg("лужанка"), RecState()

    await botmod.save_kpp(msg, st)

    assert "оберіть" in msg.answers[-1]
    assert _buttons(msg.markups[-1]) == [LUZH_S["title"], LUZH_L["title"], "❌ Скасувати"]
    assert st.data == {} and st.state is None     # нічого не збережено, лишаємось у waiting_kpp


async def test_choice_button_saves_exact_kpp(kpp_search):
    """Натискання кнопки «≥ 7,5 т» — зберігається саме 79, а не перший збіг 86."""
    msg, st = KppMsg(LUZH_L["title"]), RecState()

    await botmod.save_kpp(msg, st)

    assert st.data == {"kpp_id": 79, "country_id": 167}
    assert st.state == botmod.Cfg.waiting_threshold
    assert LUZH_L["title"] in msg.answers[-1]     # користувач бачить, що саме збережено


async def test_single_match_saved_directly(kpp_search):
    msg, st = KppMsg("ягод"), RecState()
    await botmod.save_kpp(msg, st)
    assert st.data == {"kpp_id": 1, "country_id": 10}
    assert st.state == botmod.Cfg.waiting_threshold


async def test_not_found_and_api_down_are_different(kpp_search):
    msg, st = KppMsg("немає такого"), RecState()
    await botmod.save_kpp(msg, st)
    assert "не знайдено" in msg.answers[-1]

    kpp_search["value"] = None
    msg = KppMsg("лужанка")
    await botmod.save_kpp(msg, st)
    assert "Не вдалося отримати" in msg.answers[-1]
    assert st.data == {} and st.state is None


async def test_too_many_matches_ask_to_refine(kpp_search):
    kpp_search["value"] = [{"id": i, "country_id": 1, "title": f"КПП {i}"} for i in range(botmod.MAX_KPP_CHOICES + 1)]
    msg, st = KppMsg("кпп"), RecState()
    await botmod.save_kpp(msg, st)
    assert "Уточніть" in msg.answers[-1]
    assert st.state is None


# ---- рівні логів для Railway ----

def test_info_goes_to_stdout_errors_to_stderr(capsys):
    import logging
    log = logging.getLogger("test_log_routing")
    log.propagate = False
    log.setLevel(logging.INFO)
    handlers = botmod._log_handlers()          # створюємо після capsys — пишуть у перехоплені потоки
    for h in handlers:
        log.addHandler(h)
    try:
        log.info("інфо-рядок")
        log.warning("попередження")
        log.error("помилка")
    finally:
        for h in handlers:
            log.removeHandler(h)

    out, err = capsys.readouterr()
    assert "INFO:test_log_routing:інфо-рядок" in out and "попередження" in out
    assert "помилка" not in out
    assert "ERROR:test_log_routing:помилка" in err
    assert "інфо-рядок" not in err and "попередження" not in err
