from additional_functionality.fetch import fetch_workload


async def search_kpps(kpp_name: str) -> list[dict] | None:
    """Усі КПП, у назві яких є kpp_name (без урахування регістру): [{id, country_id, title}].

    Точний збіг усієї назви повертається сам, без решти (щоб вибір кнопкою був однозначним).
    [] — нічого не знайдено; None — API недоступне.
    Один КПП буває в кількох варіантах (напр. «Лужанка» ≤ 7,5 т і ≥ 7,5 т), тож перший збіг брати не можна.
    """
    rows = await fetch_workload()
    if rows is None:
        return None
    query = kpp_name.strip().lower()
    if not query:
        return []
    matches = [
        {"id": kpp["id"], "country_id": kpp["country_id"], "title": kpp.get("title", "")}
        for kpp in rows
        if query in kpp.get("title", "").lower()
    ]
    exact = [m for m in matches if m["title"].lower() == query]
    return exact or matches
