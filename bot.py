import asyncio
import os
import sys
import time
import logging
from dotenv import load_dotenv

from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart
from aiogram.types import Message
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.fsm.state import StatesGroup, State
from aiogram.fsm.context import FSMContext

from additional_functionality.fetch import fetch_workload, get_entry, close_session
from additional_functionality.additional import calc_time, parse_duration, get_wait_seconds
from keyboard_markup import keyboard, cancel_keyboard, kpp_choice_keyboard

from db.db_interaction import (init_db, get_user_thresholds_database, set_user_threshold_database,
                               add_user_if_not_exists_simple, show_user_data,
                               get_status_message_id, set_status_message_id,
                               set_monitoring_active, get_active_monitoring_users)
from additional_functionality.slow_parsing import search_kpps
from additional_functionality.task_manager import TaskManager


load_dotenv()
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")


INTERVAL = 30
STALE_NOTE_AFTER = 60  # секунд; старші дані в кнопках позначаємо
BLIND_AFTER = 180  # секунд без успішних запитів до попередження
MAX_KPP_CHOICES = 10  # більше збігів — просимо уточнити назву


def _log_handlers() -> list[logging.Handler]:
    """INFO/WARNING → stdout, ERROR і вище → stderr.

    Railway позначає як error усе, що йде в stderr, а logging за замовчуванням пише саме туди —
    через це звичайні INFO-рядки світилися в Deploy Logs червоним.
    """
    fmt = logging.Formatter("%(levelname)s:%(name)s:%(message)s")
    out = logging.StreamHandler(sys.stdout)
    out.addFilter(lambda record: record.levelno < logging.ERROR)
    err = logging.StreamHandler(sys.stderr)
    err.setLevel(logging.ERROR)
    for handler in (out, err):
        handler.setFormatter(fmt)
    return [out, err]


logging.basicConfig(level=logging.INFO, handlers=_log_handlers())
bot = Bot(TELEGRAM_BOT_TOKEN)
dp = Dispatcher()

task_manager = TaskManager()
active_alerts: set[tuple[int, int]] = set()

class Cfg(StatesGroup):
    waiting_kpp = State()
    waiting_threshold = State()


async def send_long_message(user_id: int, text: str, reply_markup=None):
    MAX_LEN = 4000
    chunks = [text[i:i+MAX_LEN] for i in range(0, len(text), MAX_LEN)]
    for i, chunk in enumerate(chunks):
        markup = reply_markup if i == len(chunks) - 1 else None
        await bot.send_message(user_id, chunk, reply_markup=markup)


def _age_note(age: float | None) -> str:
    if age is not None and age > STALE_NOTE_AFTER:
        return f" (дані {int(age)} с тому)"
    return ""


async def update_status_message(user_id: int, text: str):
    message_id = await get_status_message_id(user_id)
    if message_id:
        try:
            await bot.edit_message_text(text, chat_id=user_id, message_id=message_id)
            return
        except TelegramBadRequest as e:
            if "message is not modified" in str(e).lower():
                return
            pass
    msg = await bot.send_message(user_id, text)
    await set_status_message_id(user_id, msg.message_id)
    try:
        await bot.pin_chat_message(user_id, msg.message_id)
    except TelegramBadRequest as e:
        logging.warning("Не вдалося закріпити повідомлення для %s: %s", user_id, e)


async def _send_alert_burst(user_id: int, text: str):
    for _ in range(5):
        await send_long_message(user_id, text)
        await asyncio.sleep(5)


def _start_alert_burst(user_id: int, kpp_id: int, text: str) -> bool:
    key = (user_id, kpp_id)
    if key in active_alerts:
        return False
    active_alerts.add(key)
    task = task_manager.start_task(user_id, _send_alert_burst(user_id, text))
    task.add_done_callback(lambda _t: active_alerts.discard(key))
    return True


async def send_periodic_data(user_id: int, interval: int):
    last_success = time.monotonic()
    blind_notified = False

    while True:
        try:
            thresholds = await get_user_thresholds_database(user_id)

            logging.info("Перевірка запущена для юзера %s", user_id)

            if not thresholds:
                await asyncio.sleep(interval)
                continue

            by_country: dict[int, list[dict]] = {}
            for threshold_data in thresholds:
                by_country.setdefault(threshold_data["country_id"], []).append(threshold_data)

            any_ok = False   # чи отримали хоч одне придатне значення часу очікування
            seen: list[str] = []
            for country_id, items in by_country.items():
                rows = await fetch_workload(country_id)
                if rows is None:
                    continue
                by_id = {row.get("id"): row for row in rows}

                for threshold_data in items:
                    kpp_id = threshold_data["kpp_id"]
                    threshold = threshold_data["threshold"]

                    entry = by_id.get(kpp_id)
                    if not entry:
                        logging.warning("КПП %s відсутній у відповіді API (country_id=%s)", kpp_id, country_id)
                        continue

                    wait_time = get_wait_seconds(entry)
                    if wait_time is None:
                        logging.warning("КПП %s: не вдалося визначити час очікування (timing=%r)",
                                        kpp_id, entry.get("timing"))
                        continue
                    any_ok = True
                    seen.append(f"{kpp_id}={calc_time(wait_time)} (поріг {calc_time(threshold) if threshold is not None else 'н/д'})")

                    if threshold is not None and wait_time > threshold:
                        title = entry.get("title", "Невідомо")
                        is_paused = entry.get("is_paused", False)
                        vehicle_count = entry.get("vehicle_in_active_queues_counts", "н/д")
                        text = (
                            "Знайдено:\n"
                            f"{title}\n"
                            f"Черга {'не ' if is_paused else ''}обслуговується\n"
                            f"Час очікування: {calc_time(wait_time)}\n"
                            f"Черга авто: {vehicle_count}"
                        )
                        if _start_alert_burst(user_id, kpp_id, text):
                            logging.info("Алерт для юзера %s: КПП %s, очікування %s > поріг %s",
                                         user_id, kpp_id, calc_time(wait_time), calc_time(threshold))

            logging.info("Результат перевірки юзера %s: %s", user_id, "; ".join(seen) or "немає даних")

            now = time.monotonic()
            if any_ok:
                last_success = now
                if blind_notified:
                    blind_notified = False
                    await bot.send_message(user_id, "✅ Дані від єЧерги відновлено.")
            elif not blind_notified and now - last_success > BLIND_AFTER:
                blind_notified = True
                await bot.send_message(
                    user_id, "⚠️ Дані від єЧерги недоступні, моніторинг тимчасово не працює."
                )

            await asyncio.sleep(interval)

        except asyncio.CancelledError:
            logging.info(f"Таска для юзера {user_id} відмінена.")
            break
        except Exception as exc:
            logging.exception("Помилка під час надсилання: %s", exc)
            await asyncio.sleep(interval)  # не падаємо, а чекаємо



async def _remember_monitoring(user_id: int, active: bool):
    """Зберігає в БД, чи увімкнений моніторинг (для відновлення після рестарту).

    Збій БД не має ламати саму кнопку: моніторинг у памʼяті вже запущено/зупинено.
    """
    try:
        await set_monitoring_active(user_id, active)
    except Exception:
        logging.exception("Не вдалося зберегти стан моніторингу для юзера %s", user_id)


async def restore_monitoring():
    """При старті бота відновлює моніторинг тим, у кого він був увімкнений до рестарту."""
    try:
        user_ids = await get_active_monitoring_users()
    except Exception:
        logging.exception("Не вдалося прочитати, у кого був увімкнений моніторинг")
        return

    for user_id in user_ids:
        if task_manager.is_active(user_id):
            continue
        try:
            if not await get_user_thresholds_database(user_id):
                await set_monitoring_active(user_id, False)
                continue
            task_manager.start_task(user_id, send_periodic_data(user_id, INTERVAL))
            logging.info("Моніторинг відновлено після рестарту для юзера %s", user_id)
            await update_status_message(user_id, "🟢 Моніторинг активний")
            await bot.send_message(
                user_id, "🔄 Бот перезапустився, моніторинг відновлено автоматично.", reply_markup=keyboard
            )
        except TelegramForbiddenError:
            # Користувач заблокував бота — стежити й слати алерти нікому
            logging.warning("Юзер %s заблокував бота, моніторинг не відновлюю", user_id)
            task_manager.stop_tasks(user_id)
            await _remember_monitoring(user_id, False)
        except Exception:
            logging.exception("Помилка при відновленні моніторингу для юзера %s", user_id)


@dp.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext):
    await state.clear()
    user_id = message.from_user.id
    await add_user_if_not_exists_simple(user_id)
    await message.answer("Бот запущено. Використовуйте кнопки для керування роботою бота", reply_markup=keyboard)


@dp.message(F.text == "🟢 Почати перевірку")
async def start_checking(message: Message, state: FSMContext):
    await state.clear()
    user_id = message.from_user.id
    if task_manager.is_active(user_id):
        await message.answer("Перевірка вже запущена", reply_markup=keyboard)
        return

    thresholds = await get_user_thresholds_database(user_id)
    if not thresholds:
        await message.answer("⚠️ У вас ще немає збережених КПП.", reply_markup=keyboard)
        return

    # Запускаємо одну задачу, яка перевіряє всі КПП цього юзера
    task_manager.start_task(
        user_id,
        send_periodic_data(user_id, INTERVAL)
    )
    await _remember_monitoring(user_id, True)
    await update_status_message(user_id, "🟢 Моніторинг активний")
    await message.answer(f"✅ Запустив перевірку. Дані приходитимуть кожні {INTERVAL} секунд.", reply_markup=keyboard)



@dp.message(F.text == "🔴 Зупинити перевірку")
async def stop_checking(message: Message, state: FSMContext):
    await state.clear()
    user_id = message.from_user.id
    await _remember_monitoring(user_id, False)
    if task_manager.is_active(user_id):
        task_manager.stop_tasks(user_id)
        await update_status_message(user_id, "🔴 Моніторинг зупинено")
        await message.answer("Перевірку зупинено.", reply_markup=keyboard)
    else:
        await message.answer("ℹ️ Перевірка вже неактивна.", reply_markup=keyboard)


# Вибір КПП
@dp.message(F.text == "🟡 Вибрати час та КПП для перевірки")
async def set_kpp(message: Message, state: FSMContext):
    await message.answer("Введіть назву пропускного пункту", reply_markup=cancel_keyboard)
    await state.set_state(Cfg.waiting_kpp)


@dp.message(Cfg.waiting_kpp, F.text == "❌ Скасувати")
async def cancel_kpp_input(message: Message, state: FSMContext):
    await state.clear()
    await message.answer("Скасовано.", reply_markup=keyboard)


@dp.message(Cfg.waiting_kpp, F.text)
async def save_kpp(message: Message, state: FSMContext):
    matches = await search_kpps(message.text)

    if matches is None:
        await message.answer("⚠️ Не вдалося отримати список КПП від єЧерги. Спробуйте трохи пізніше.")
        return
    if not matches:
        await message.answer("КПП не знайдено. Спробуйте ще раз.")
        return
    if len(matches) > MAX_KPP_CHOICES:
        await message.answer(f"Знайдено {len(matches)} КПП. Уточніть назву.")
        return
    if len(matches) > 1:
        # Лишаємось у waiting_kpp: кнопка шле повну назву, а точний збіг — рівно один КПП
        await message.answer(
            "Знайдено кілька КПП, оберіть потрібний:",
            reply_markup=kpp_choice_keyboard([m["title"] for m in matches]),
        )
        return

    kpp = matches[0]
    await state.update_data(kpp_id=kpp["id"], country_id=kpp["country_id"])
    await message.answer(
        f"КПП «{kpp['title']}» збережено. Тепер введіть час перевірки "
        "(наприклад: 10 7 5 - 10 днів 7 годин 5 хвилин)",
        reply_markup=cancel_keyboard,
    )
    await state.set_state(Cfg.waiting_threshold)


# Встановлюємо час
@dp.message(Cfg.waiting_threshold, F.text == "❌ Скасувати")
async def cancel_threshold_input(message: Message, state: FSMContext):
    await state.clear()
    await message.answer("Скасовано.", reply_markup=keyboard)


@dp.message(Cfg.waiting_threshold, F.text)
async def save_threshold(message: Message, state: FSMContext):
    user_id = message.from_user.id
    await add_user_if_not_exists_simple(user_id)

    data = await state.get_data()
    if "kpp_id" not in data or "country_id" not in data:
        await message.answer("⚠️ Сесія закінчилася. Почніть спочатку: 🟡 Вибрати час та КПП")
        await state.clear()
        return

    kpp_id = data["kpp_id"]
    country_id = data["country_id"]
    try:
        wait_threshold = parse_duration(message.text)
    except ValueError as e:
        await message.answer(f"❌ Неправильний формат: {e}")
        return

    await set_user_threshold_database(user_id, wait_threshold, kpp_id, country_id)

    was_active = task_manager.is_active(user_id)
    if was_active:
        task_manager.stop_tasks(user_id)
        task_manager.start_task(
            user_id,
            send_periodic_data(user_id, INTERVAL)
        )
        await update_status_message(user_id, "🟢 Моніторинг активний")

    await state.clear()
    await message.answer("✅ Поріг збережено.", reply_markup=keyboard)


@dp.message(F.text == "🔵 Показати дані про КПП")
async def show_data(message: Message, state: FSMContext):
    await state.clear()
    user_id = message.from_user.id
    kpps = await show_user_data(user_id)
    if not kpps:
        await message.answer("⚠️ У вас ще немає збережених КПП.")
        return
    text = "Ваші сессії:\n"
    for data in kpps:
        kpp, age = await get_entry(data["country_id"], data["id"])
        if not kpp:
            text += f"\nКПП {data['id']}: дані тимчасово недоступні\n"
            continue
        title = kpp.get("title", "Невідомо")
        wait_time = get_wait_seconds(kpp)
        wait_text = calc_time(wait_time) if wait_time is not None else "н/д"
        text += f"\nНазва: {title} \nЧас очікування: {wait_text}{_age_note(age)}\n"
    await send_long_message(user_id, text, reply_markup=keyboard)


@dp.message(F.text == "⚙️ Мої налаштування КПП")
async def show_kpp_settings(message: Message, state: FSMContext):
    await state.clear()
    user_id = message.from_user.id
    kpps = await show_user_data(user_id)
    if not kpps:
        await message.answer("⚠️ У вас ще немає збережених КПП.")
        return

    text = "Ваші налаштування:\n"
    for data in kpps:
        kpp, _age = await get_entry(data["country_id"], data["id"])
        title = kpp.get("title", "Невідомо") if kpp else f"КПП {data['id']}"
        text += f"\nНазва: {title}\nПоріг очікування: {calc_time(data['threshold'])}\n"
    await send_long_message(user_id, text, reply_markup=keyboard)


async def main():
    await init_db()
    await restore_monitoring()
    try:
        await dp.start_polling(bot)
    finally:
        await close_session()
    await bot.session.close()
    logging.info("Бот зупинено.")


if __name__ == "__main__":
    asyncio.run(main())
