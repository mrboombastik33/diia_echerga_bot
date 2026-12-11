from aiogram.types import KeyboardButton, ReplyKeyboardMarkup


keyboard = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="🟢 Почати перевірку")],
        [KeyboardButton(text="🔴 Зупинити перевірку")],
        [KeyboardButton(text="🟡 Вибрати час та КПП для перевірки")],
        [KeyboardButton(text="🔵 Показати дані про КПП")],
        [KeyboardButton(text="⚙️ Мої налаштування КПП")]
    ],
        resize_keyboard=True
)

cancel_keyboard = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="❌ Скасувати")]
    ],
    resize_keyboard=True
)


def kpp_choice_keyboard(titles: list[str]) -> ReplyKeyboardMarkup:
    """Кнопка на кожну повну назву КПП + «Скасувати»: натискання шле точну назву."""
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=title)] for title in titles]
        + [[KeyboardButton(text="❌ Скасувати")]],
        resize_keyboard=True,
    )
