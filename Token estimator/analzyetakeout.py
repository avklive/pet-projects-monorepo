import csv
import html
import json
import re
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path

# ================= НАСТРОЙКИ =================
INPUT_JSON: str | None = None
OUTPUT_CSV = Path.home() / "Downloads" / "gemini_tokens_report.csv"

# Тарифы Gemini 4 Hydrogen API (USD за 1 млн токенов)
PRICE_INPUT_PER_M = 1.50         # Свежие входные токены
PRICE_CACHED_INPUT_PER_M = 0.075 # Повторный контекст из кэша (скидка 95%)
PRICE_OUTPUT_PER_M = 7.50        # Выходные токены + скрытое мышление

# Минимальный размер префикса, с которого срабатывает Context Caching в Gemini
MIN_CACHEABLE_TOKENS = 1024

# Коэффициент для режима мышления "high":
# 1.0 (видимый ответ) + 3.0 (скрытые токены рассуждений) = 4.0
THINKING_MULTIPLIER = 4.0

# Пауза между сообщениями (в минутах), после которой считаем, что начался новый чат
SESSION_GAP_MINUTES = 30

# Пересчёт в EUR с учётом 19% НДС
USD_TO_EUR = 0.92
VAT_RATE = 0.19
# =============================================

TAG_RE = re.compile(r"<[^>]+>")
CYRILLIC_RE = re.compile(r"[а-яА-ЯёЁ]")
PREFIX_RE = re.compile(r"^(Prompted|Запрос:|Eingabe:)\s*", re.IGNORECASE)


def is_activity_filename(path: Path) -> bool:
    """Проверяет имя файла без учёта регистра и пробелов."""
    return path.name.replace(" ", "").lower() == "myactivity.json"


def resolve_json_path(configured_path: str | None) -> Path:
    """Возвращает путь из настроек или находит MyActivity.json в Downloads."""
    if configured_path:
        path = Path(configured_path).expanduser()
        if not path.exists():
            raise FileNotFoundError(f"Указанный файл не найден: {path.resolve()}")
        return path

    downloads_dir = Path.home() / "Downloads"
    if not downloads_dir.exists():
        raise FileNotFoundError(f"Папка загрузок не найдена: {downloads_dir}")

    direct_matches = [
        p for p in downloads_dir.iterdir()
        if p.is_file() and is_activity_filename(p)
    ]
    if direct_matches:
        return max(direct_matches, key=lambda p: p.stat().st_mtime)

    nested_matches = [
        p for p in downloads_dir.rglob("*.json")
        if p.is_file() and is_activity_filename(p)
    ]
    if nested_matches:
        gemini_matches = [p for p in nested_matches if "gemini" in str(p).lower()]
        pool = gemini_matches if gemini_matches else nested_matches
        return max(pool, key=lambda p: p.stat().st_mtime)

    raise FileNotFoundError(
        f"В папке {downloads_dir} и её подпапках не найден файл MyActivity.json"
    )


def estimate_tokens(text: str) -> int:
    """Оценивает количество токенов с учётом доли кириллицы и латиницы/кода."""
    if not text:
        return 0
    cyrillic_chars = len(CYRILLIC_RE.findall(text))
    other_chars = len(text) - cyrillic_chars
    return int(round((cyrillic_chars / 2.3) + (other_chars / 3.8)))


def clean_html_text(raw_html: str) -> str:
    """Убирает HTML-теги и декодирует спецсимволы из safeHtmlItem."""
    no_tags = TAG_RE.sub(" ", raw_html)
    return html.unescape(no_tags).strip()


def parse_timestamp(ts: str) -> datetime:
    """Парсит ISO-дату из Takeout в объект datetime."""
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


def load_gemini_activity(json_path: Path) -> list[dict]:
    """Загружает и парсит JSON-файл активности."""
    print(f"Открываю файл: {json_path.resolve()}")
    raw_text = json_path.read_text(encoding="utf-8", errors="replace")
    data = json.loads(raw_text)
    if not isinstance(data, list):
        raise ValueError("Ожидался JSON-массив записей, но структура файла отличается.")
    return data


def analyze_entries(entries: list[dict]) -> dict[str, dict]:
    """Группирует записи по месяцам и разделяет свежий вход, кэш и выход."""
    valid_entries = [e for e in entries if "time" in e]
    valid_entries.sort(key=lambda x: x["time"])

    monthly = defaultdict(lambda: {
        "turns_count": 0,
        "estimated_sessions": 0,
        "visible_input_tokens": 0,
        "visible_output_tokens": 0,
        "fresh_input_tokens": 0,   # Входные токены по полной ставке
        "cached_input_tokens": 0,  # Повторная история из кэша
        "billed_output_tokens": 0, # Видимый ответ + скрытое мышление
    })

    prev_time: datetime | None = None
    session_context_tokens = 0
    session_gap = timedelta(minutes=SESSION_GAP_MINUTES)

    for entry in valid_entries:
        dt = parse_timestamp(entry["time"])
        month_key = dt.strftime("%Y-%m")
        stats = monthly[month_key]

        is_new_session = (prev_time is None) or ((dt - prev_time) > session_gap)
        if is_new_session:
            session_context_tokens = 0
            stats["estimated_sessions"] += 1

        raw_title = entry.get("title", "")
        prompt_text = PREFIX_RE.sub("", raw_title).strip()
        in_tokens = estimate_tokens(prompt_text)

        html_items = entry.get("safeHtmlItem", [])
        response_parts = [
            clean_html_text(item.get("html", ""))
            for item in html_items
            if isinstance(item, dict)
        ]
        response_text = "\n".join(p for p in response_parts if p)
        out_tokens = estimate_tokens(response_text)

        # Разделяем входные токены на свежие и кэшированные
        new_turn_input = in_tokens + 300  # Новый вопрос + системный промпт
        if session_context_tokens >= MIN_CACHEABLE_TOKENS:
            cached_in = session_context_tokens
            fresh_in = new_turn_input
        else:
            # Пока история короче 1024 токенов, кэш не активируется
            cached_in = 0
            fresh_in = session_context_tokens + new_turn_input

        billed_out = int(round(out_tokens * THINKING_MULTIPLIER))

        stats["turns_count"] += 1
        stats["visible_input_tokens"] += in_tokens
        stats["visible_output_tokens"] += out_tokens
        stats["fresh_input_tokens"] += fresh_in
        stats["cached_input_tokens"] += cached_in
        stats["billed_output_tokens"] += billed_out

        session_context_tokens += in_tokens + out_tokens
        prev_time = dt

    return dict(sorted(monthly.items()))


def calculate_costs(stats: dict) -> tuple[float, float]:
    """Возвращает пару (цена_без_кэша_EUR, цена_с_кэшем_EUR) с учётом 19% НДС."""
    total_input = stats["fresh_input_tokens"] + stats["cached_input_tokens"]

    usd_no_cache = (
        (total_input / 1_000_000) * PRICE_INPUT_PER_M
        + (stats["billed_output_tokens"] / 1_000_000) * PRICE_OUTPUT_PER_M
    )
    usd_with_cache = (
        (stats["fresh_input_tokens"] / 1_000_000) * PRICE_INPUT_PER_M
        + (stats["cached_input_tokens"] / 1_000_000) * PRICE_CACHED_INPUT_PER_M
        + (stats["billed_output_tokens"] / 1_000_000) * PRICE_OUTPUT_PER_M
    )

    eur_no_cache = round(usd_no_cache * USD_TO_EUR * (1 + VAT_RATE), 2)
    eur_with_cache = round(usd_with_cache * USD_TO_EUR * (1 + VAT_RATE), 2)
    return eur_no_cache, eur_with_cache


def export_csv(monthly_data: dict[str, dict], output_path: Path) -> None:
    """Сохраняет помесячный отчёт с разбивкой по типу токенов и кэшу."""
    fieldnames = [
        "month",
        "turns_count",
        "estimated_sessions",
        "visible_input_tokens",
        "visible_output_tokens",
        "fresh_input_tokens",
        "cached_input_tokens",
        "billed_output_tokens",
        "eur_no_cache_gross",
        "eur_with_cache_gross",
    ]

    totals = defaultdict(int)

    with open(output_path, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames, delimiter=";")
        writer.writeheader()

        for month, st in monthly_data.items():
            no_cache_eur, cache_eur = calculate_costs(st)
            writer.writerow({
                "month": month,
                **st,
                "eur_no_cache_gross": f"{no_cache_eur:.2f}",
                "eur_with_cache_gross": f"{cache_eur:.2f}",
            })
            for k, v in st.items():
                totals[k] += v

        tot_no_cache, tot_cache = calculate_costs(totals)
        writer.writerow({
            "month": "TOTAL",
            **totals,
            "eur_no_cache_gross": f"{tot_no_cache:.2f}",
            "eur_with_cache_gross": f"{tot_cache:.2f}",
        })


if __name__ == "__main__":
    json_file = resolve_json_path(INPUT_JSON)
    records = load_gemini_activity(json_file)
    report = analyze_entries(records)
    export_csv(report, OUTPUT_CSV)

    print(f"\nОтчёт сохранён в: {OUTPUT_CSV.resolve()}\n")
    header = (
        f"{'Месяц':<8} | {'Вход нов.':<11} | {'Вход кэш':<12} | "
        f"{'Выход+мысли':<12} | {'Без кэша':<9} | {'С кэшем'}"
    )
    print(header)
    print("-" * len(header))
    for month, st in report.items():
        no_cache_eur, cache_eur = calculate_costs(st)
        print(
            f"{month:<8} | {st['fresh_input_tokens']:<11,} | "
            f"{st['cached_input_tokens']:<12,} | {st['billed_output_tokens']:<12,} | "
            f"{no_cache_eur:>7.2f} € | {cache_eur:>7.2f} €"
        )