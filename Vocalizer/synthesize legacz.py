import argparse
import asyncio
from datetime import datetime
import hashlib
import json
from pathlib import Path
import random
import re
import sys
import edge_tts

# ==============================================================================
# НАСТРОЙКИ ГОЛОСОВ И СЕТЕВОГО РЕЖИМА
# ==============================================================================
VOICE_DE = "de-DE-KatjaNeural"
VOICE_RU = "ru-RU-SvetlanaNeural"

DE_PROFILE = (VOICE_DE, "+0%", "+0Hz")
RU_PROFILE = (VOICE_RU, "+0%", "+0Hz")  # Одинаковый стабильный профиль для ru_lit и ru_nat

TTS_CONCURRENCY = 1                  # 1 = строго по одному соединению по очереди
MAX_RETRIES = 7                      # Максимум попыток на одну фразу при сбоях сервера MS
REQUEST_PAUSE_RANGE = (0.8, 1.5)     # Случайная пауза (сек) после каждого предложения
LAYER_SWITCH_PAUSE = 2.0             # Пауза (сек) при переходе между слоями (de -> ru_lit -> ru_nat)

DEFAULT_CONFIG = {
    "raw_root": str(Path.home() / "Downloads" / "TTS_Projects"),
    "default_template": "learn as a kid",
    "templates": {
        "learn as a kid": [
            "ru_lit",
            "pause:0.5",
            "ru_nat",
            "pause:0.4",
            "de",
            "pause:10",
            "de",
            "pause:10",
        ],
        "classic": [
            "de",
            "pause:0.4",
            "ru_lit",
            "pause:0.4",
            "de",
            "pause:0.4",
            "ru_nat",
            "pause:1.0",
            "de",
            "pause:0.4",
        ],
    },
    "projects": {},
}


def get_base_dir() -> Path:
    return Path(__file__).resolve().parent


def load_or_create_config(config_path: Path) -> dict:
    if not config_path.exists():
        config_path.write_text(
            json.dumps(DEFAULT_CONFIG, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return json.loads(json.dumps(DEFAULT_CONFIG))
    return json.loads(config_path.read_text(encoding="utf-8"))


def save_config(config_path: Path, config: dict) -> None:
    config_path.write_text(
        json.dumps(config, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def sanitize_name(name: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|]+', "_", name).strip().strip(".")
    return cleaned or "Project_01"


def prepare_tts_text(sentence: str, prefix: str) -> str:
    """
    Мягко нормализует юридические и структурные маркеры перед отправкой в TTS:
    - '§ 12' -> 'Параграф 12.' (для RU) / 'Paragraf 12.' (для DE)
    - '(3a)' или '(5)' в начале строки -> '3a. ' / '5. '
    Исходный текст в source.txt при этом не затрагивается.
    """
    text = " ".join(sentence.strip().split())
    if prefix.startswith("ru"):
        text = re.sub(r"^§\s*(\d+[a-zA-Zа-яА-Я]?)\b", r"Параграф \1.", text)
        text = re.sub(r"^\((\d+[a-zA-Zа-яА-Я]?)\)\s*", r"\1. ", text)
    else:
        text = re.sub(r"^§\s*(\d+[a-zA-Z]?)\b", r"Paragraf \1.", text)
        text = re.sub(r"^\((\d+[a-zA-Z]?)\)\s*", r"\1. ", text)
    return text


async def synthesize_single_sentence(sentence: str, voice: str, rate: str, pitch: str) -> bytes:
    """Синтезирует одно предложение как отдельный целый MP3 без нарезки фреймов посередине."""
    communicate = edge_tts.Communicate(sentence, voice, rate=rate, pitch=pitch)
    audio_data = bytearray()
    async for chunk in communicate.stream():
        if chunk["type"] == "audio":
            audio_data.extend(chunk["data"])
    if len(audio_data) < 200:
        raise RuntimeError(f"Пустой или слишком короткий аудиопоток (<200 байт) для фразы: {sentence[:40]}")
    return bytes(audio_data)


async def synthesize_with_retries(
    tts_sentence: str,
    profile: tuple[str, str, str],
) -> bytes:
    last_error = None

    for attempt in range(1, MAX_RETRIES + 1):
        try:
            return await synthesize_single_sentence(tts_sentence, *profile)
        except Exception as err:
            last_error = err
            if attempt < MAX_RETRIES:
                backoff = min(25.0, (1.6 ** attempt) + random.uniform(0.5, 1.5))
                print(
                    f"   [Попытка {attempt}/{MAX_RETRIES} | {profile[0]}] "
                    f"{type(err).__name__} — жду {backoff:.1f}с..."
                )
                await asyncio.sleep(backoff)

    raise RuntimeError(
        f"Не удалось синтезировать после {MAX_RETRIES} попыток "
        f"({type(last_error).__name__}): {tts_sentence[:60]}"
    )


async def synthesize_layer(
    sentences: list[str],
    prefix: str,
    raw_dir: Path,
    profile: tuple[str, str, str],
    concurrency: int = TTS_CONCURRENCY,
) -> tuple[str, list[str]]:
    semaphore = asyncio.Semaphore(concurrency)
    total = len(sentences)
    completed = 0
    cached_count = 0
    failed_items: list[str] = []

    async def process_one(idx: int, sentence: str) -> None:
        nonlocal completed, cached_count
        out_path = raw_dir / f"{prefix}_{idx:04d}.mp3"

        # Если валидный файл уже есть на диске — пропускаем без сетевого запроса
        if out_path.exists() and out_path.stat().st_size > 200:
            completed += 1
            cached_count += 1
            if completed % 10 == 0 or completed == total:
                print(f"  {prefix}: {completed}/{total} (готово из кэша: {cached_count})")
            return

        tts_text = prepare_tts_text(sentence, prefix)

        async with semaphore:
            try:
                audio_bytes = await synthesize_with_retries(tts_text, profile)
                out_path.write_bytes(audio_bytes)
            except RuntimeError as err:
                # Не роняем весь скрипт: фиксируем пропуск и продолжаем остальные фразы
                print(f"  [Пропуск] {out_path.name}: {err}")
                failed_items.append(f"{out_path.name} -> {sentence[:60]}")

            completed += 1
            if completed % 10 == 0 or completed == total:
                print(f"  {prefix}: {completed}/{total} ({profile[0]})")

            await asyncio.sleep(random.uniform(*REQUEST_PAUSE_RANGE))

    tasks = [process_one(idx, sent) for idx, sent in enumerate(sentences, 1)]
    await asyncio.gather(*tasks)

    if cached_count:
        print(f"  [Кэш] {prefix}: пропущено уже готовых файлов — {cached_count} из {total}.")

    return profile[0], failed_items


def prepare_project_folder(
    project_dir: Path,
    project_name: str,
    lines: list[str],
    count: int,
    text_hash: str,
) -> Path:
    """
    Сразу после чтения text.txt сверяет text_hash:
    - Если хеш новый: очищает raw/ и НЕМЕДЛЕННО сохраняет новый text_hash в manifest.json.
    - Если хеш совпал: оставляет готовые файлы нетронутыми и удаляет только битые (<200 байт).
    """
    raw_dir = project_dir / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = project_dir / "manifest.json"

    old_hash = None
    if manifest_path.exists():
        try:
            old_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            old_hash = old_manifest.get("text_hash")
        except Exception:
            old_hash = None

    if old_hash != text_hash:
        if old_hash is not None:
            print("Текст проекта изменился — очищаю старое сырье в raw/...")
        for old_mp3 in raw_dir.glob("*.mp3"):
            old_mp3.unlink(missing_ok=True)

        (project_dir / "source.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
        draft_manifest = {
            "project": project_name,
            "sentences_count": count,
            "status": "in_progress",
            "updated_at": datetime.now().isoformat(timespec="seconds"),
            "text_hash": text_hash,
        }
        manifest_path.write_text(
            json.dumps(draft_manifest, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    else:
        print("Текст проекта не изменился — синтезирую только отсутствующие файлы...")
        for mp3_file in raw_dir.glob("*.mp3"):
            if mp3_file.stat().st_size <= 200:
                mp3_file.unlink(missing_ok=True)

    return raw_dir


async def main():
    base_dir = get_base_dir()
    config_path = base_dir / "tts_config.json"
    config = load_or_create_config(config_path)

    parser = argparse.ArgumentParser(description="Синтез сырых аудиофрагментов для языковых проектов.")
    parser.add_argument("-i", "--input", default=str(base_dir / "text.txt"), help="Путь к исходному text.txt")
    parser.add_argument("-p", "--project", help="Название проекта")
    parser.add_argument("-t", "--template", help="Шаблон для последующей сборки")
    parser.add_argument("--assemble", action="store_true", help="Сразу запустить сборку без вопроса")
    args = parser.parse_args()

    input_path = Path(args.input)
    if not input_path.exists():
        raise FileNotFoundError(f"Не найден входной файл: {input_path}")

    lines = [line.strip() for line in input_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    if not lines or len(lines) % 3 != 0:
        raise ValueError(f"Количество непустых строк ({len(lines)}) должно делиться на 3!")

    if args.project:
        project_name = sanitize_name(args.project)
    else:
        default_proj = f"Project_{datetime.now().strftime('%Y%m%d_%H%M')}"
        entered = input(f"Введите название проекта [{default_proj}]: ").strip()
        project_name = sanitize_name(entered or default_proj)

    de_lines = lines[0::3]
    ru_lit_lines = lines[1::3]
    ru_nat_lines = lines[2::3]
    count = len(de_lines)

    raw_root = Path(config.get("raw_root") or (Path.home() / "Downloads" / "TTS_Projects"))
    project_dir = raw_root / project_name
    text_hash = hashlib.md5("\n".join(lines).encode("utf-8")).hexdigest()

    raw_dir = prepare_project_folder(project_dir, project_name, lines, count, text_hash)

    print(f"\nПроект: {project_name} ({count} предложений) -> {project_dir}\n")

    print("[1/3] Немецкий оригинал (de):")
    voice_de, failed_de = await synthesize_layer(de_lines, "de", raw_dir, DE_PROFILE)
    await asyncio.sleep(LAYER_SWITCH_PAUSE)

    print("[2/3] Буквальный перевод (ru_lit):")
    voice_lit, failed_lit = await synthesize_layer(ru_lit_lines, "ru_lit", raw_dir, RU_PROFILE)
    await asyncio.sleep(LAYER_SWITCH_PAUSE)

    print("[3/3] Литературный перевод (ru_nat):")
    voice_nat, failed_nat = await synthesize_layer(ru_nat_lines, "ru_nat", raw_dir, RU_PROFILE)

    all_failed = failed_de + failed_lit + failed_nat
    if all_failed:
        print(f"\n[Внимание] Не удалось скачать {len(all_failed)} файл(ов):")
        for item in all_failed:
            print(f"  - {item}")
        print("\nПросто запустите synthesize.py ещё раз с тем же именем проекта — докачаются только они.")
        return

    manifest = {
        "project": project_name,
        "sentences_count": count,
        "status": "completed",
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "text_hash": text_hash,
        "voices": {
            "de": voice_de,
            "ru_lit": voice_lit,
            "ru_nat": voice_nat,
        },
    }
    (project_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    projects_map = config.setdefault("projects", {})
    default_tpl = config.get("default_template", "learn as a kid")
    if project_name not in projects_map:
        projects_map[project_name] = {
            "path": str(project_dir),
            "template": args.template or default_tpl,
        }
        save_config(config_path, config)

    print(f"\nСырье сохранено в: {raw_dir}")

    proj_cfg = projects_map.get(project_name)
    configured_tpl = proj_cfg.get("template") if isinstance(proj_cfg, dict) else proj_cfg
    target_template = args.template or configured_tpl or default_tpl

    should_assemble = args.assemble
    if not should_assemble:
        answer = input(f"Запустить сборку по шаблону '{target_template}'? [Y/n]: ").strip().lower()
        should_assemble = answer in ("", "y", "yes", "д", "да")

    if should_assemble:
        if str(base_dir) not in sys.path:
            sys.path.insert(0, str(base_dir))
        import assemble
        assemble.assemble_project(project_dir, target_template, config)


if __name__ == "__main__":
    asyncio.run(main())