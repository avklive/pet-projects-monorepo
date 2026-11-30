import argparse
import array
import asyncio
from datetime import datetime
import hashlib
import inspect
import json
import math
from pathlib import Path
import random
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
import zipfile

try:
    import edge_tts
except ImportError:
    edge_tts = None  # type: ignore

# ==============================================================================
# НАСТРОЙКИ EDGE TTS (WEB) И ПАКЕТНОЙ ГЕНЕРАЦИИ
# ==============================================================================
EDGE_VOICES = {
    "de": ("de-DE-KatjaNeural", "+0%", "+0Hz"),
    "ru_lit": ("ru-RU-SvetlanaNeural", "+0%", "+0Hz"),
    "ru_nat": ("ru-RU-SvetlanaNeural", "+0%", "+0Hz"),
}

EDGE_BATCH_SIZE = 10                 # Сколько фраз склеивать в один запрос к Edge TTS
EDGE_FORCE_RETRIES = 5               # Попыток на батч в режиме 'edge' до ухода в паузу
EDGE_MAX_COOLDOWNS_PER_BATCH = 3     # Макс. число длинных пауз на один и тот же батч в режиме 'edge'
DYNAMIC_EDGE_RETRIES = 2             # Быстрых попыток в режиме 'dynamic' перед переключением на Piper
DYNAMIC_EDGE_COOLDOWN_SEC = 400.0    # Пауза (сек) для Edge при сбое (в 'dynamic' работает Piper, в 'edge' — ожидание)

BATCH_PAUSE_RANGE = (3.5, 6.0)       # Базовая пауза (сек) между батчами (имитация живого чтения)
BATCH_DURATION_PAUSE_RATIO = 0.20    # Доп. пауза = доля от длительности скачанного аудио (макс. +5с)
BATCHES_PER_REST = 12                # Каждые N батчей делать длинный перерыв
LONG_REST_RANGE = (18.0, 28.0)       # Длительность периодического перерыва (сек)
LAYER_SWITCH_PAUSE = 3.0             # Пауза (сек) при переходе между слоями (de -> ru_lit -> ru_nat)

PCM_SAMPLE_RATE = 24000              # Частота дискретизации для нарезки батчей Edge

# ==============================================================================
# НАСТРОЙКИ PIPER TTS (LOCAL)
# ==============================================================================
PIPER_ZIP_URL = "https://github.com/rhasspy/piper/releases/download/2023.11.14-2/piper_windows_amd64.zip"
HF_VOICES_BASE = "https://huggingface.co/rhasspy/piper-voices/resolve/v1.0.0"

# В официальном репозитории piper-voices единственный женский русский голос — ru_RU-irina-medium
PIPER_MODELS = {
    "de": {
        "name": "de_DE-thorsten-high",
        "rel_path": "de/de_DE/thorsten/high/de_DE-thorsten-high",
        "length_scale": "1.0",
    },
    "ru_lit": {
        "name": "ru_RU-irina-medium",
        "rel_path": "ru/ru_RU/irina/medium/ru_RU-irina-medium",
        "length_scale": "0.95",
    },
    "ru_nat": {
        "name": "ru_RU-irina-medium",
        "rel_path": "ru/ru_RU/irina/medium/ru_RU-irina-medium",
        "length_scale": "1.0",
    },
}

VALID_GENERATORS = ("dynamic", "edge", "local")

DEFAULT_CONFIG = {
    "raw_root": str(Path.home() / "Downloads" / "TTS_Projects"),
    "default_generator": "dynamic",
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


# ==============================================================================
# КОНФИГУРАЦИЯ И РАЗБОР ИСХОДНЫХ ФАЙЛОВ
# ==============================================================================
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


def sanitize_name(name: str, fallback: str = "Project_01") -> str:
    cleaned = re.sub(r'[\\/:*?"<>|]+', "_", name).strip().strip(".")
    return cleaned or fallback


def natural_version_sort_key(path: Path) -> tuple:
    """
    Сортирует файлы по начальному номеру с поддержкой десятичных частей:
    '2 ...' < '10 ...' < '11 ...' < '11.1 ...' < '11.2 ...' < '11.10 ...'
    """
    stem = path.stem.strip()
    match = re.match(r"^(\d+(?:\.\d+)*)", stem)
    if match:
        version_tuple = tuple(int(part) for part in match.group(1).split("."))
        return (0, version_tuple, stem.lower())
    return (1, (), stem.lower())


def parse_triplet_file(file_path: Path) -> tuple[list[str], list[str], list[str]]:
    """Читает .txt файл и разбивает непустые строки на тройки (de, ru_lit, ru_nat)."""
    raw_text = file_path.read_text(encoding="utf-8")
    lines = [line.strip() for line in raw_text.splitlines() if line.strip()]
    if not lines:
        raise ValueError(f"Файл '{file_path.name}' пуст!")
    if len(lines) % 3 != 0:
        raise ValueError(
            f"В файле '{file_path.name}' количество непустых строк ({len(lines)}) не делится на 3! "
            "Каждое предложение должно состоять ровно из 3 строк (DE, RU_lit, RU_nat)."
        )
    return lines[0::3], lines[1::3], lines[2::3]


def discover_project_sources(
    project_dir: Path,
    project_name: str,
    fallback_text_path: Path,
) -> tuple[str, list[dict]]:
    """
    Проверяет наличие <project_dir>/text/*.txt.
    - Если папка text/ существует и содержит .txt файлы: возвращает режим 'multi_file'
      и список элементов, отсортированных по начальному номеру (включая 11.1, 11.2 и т.д.).
    - Иначе: использует fallback_text_path (text.txt) в режиме 'single_file'.
    """
    text_dir = project_dir / "text"
    source_files: list[Path] = []
    if text_dir.is_dir():
        source_files = sorted(
            (p for p in text_dir.iterdir() if p.is_file() and p.suffix.lower() == ".txt"),
            key=natural_version_sort_key,
        )

    if source_files:
        items: list[dict] = []
        used_filenames: set[str] = set()

        for idx, src_path in enumerate(source_files, start=1):
            de_lines, ru_lit_lines, ru_nat_lines = parse_triplet_file(src_path)
            safe_stem = sanitize_name(src_path.stem, fallback=f"Part_{idx:02d}")
            out_name = f"{safe_stem}_{project_name}.mp3"

            if out_name.lower() in used_filenames:
                out_name = f"{safe_stem}_{idx:02d}_{project_name}.mp3"
            used_filenames.add(out_name.lower())

            items.append(
                {
                    "index": idx,
                    "source_file": src_path.name,
                    "stem": safe_stem,
                    "output_filename": out_name,
                    "de_lines": de_lines,
                    "ru_lit_lines": ru_lit_lines,
                    "ru_nat_lines": ru_nat_lines,
                }
            )
        return "multi_file", items

    if not fallback_text_path.exists():
        raise FileNotFoundError(
            f"Не найдены исходные файлы ни в '{text_dir}', ни по пути '{fallback_text_path}'."
        )

    de_lines, ru_lit_lines, ru_nat_lines = parse_triplet_file(fallback_text_path)
    items = [
        {
            "index": 1,
            "source_file": fallback_text_path.name,
            "stem": project_name,
            "output_filename": None,  # assemble.py сформирует <project_name>_<template>.mp3
            "de_lines": de_lines,
            "ru_lit_lines": ru_lit_lines,
            "ru_nat_lines": ru_nat_lines,
        }
    ]
    return "single_file", items


def prepare_tts_text(sentence: str, layer: str) -> str:
    """
    Мягко нормализует юридические и структурные маркеры перед озвучкой:
    - '§ 12' -> 'Параграф 12.' (для RU) / 'Paragraf 12.' (для DE)
    - '(3a)' или '(5)' в начале строки -> '3a. ' / '5. '
    """
    text = " ".join(sentence.strip().split())
    if layer.startswith("ru"):
        text = re.sub(r"^§\s*(\d+[a-zA-Zа-яА-Я]?)\b", r"Параграф \1.", text)
        text = re.sub(r"^\((\d+[a-zA-Zа-яА-Я]?)\)\s*", r"\1. ", text)
    else:
        text = re.sub(r"^§\s*(\d+[a-zA-Z]?)\b", r"Paragraf \1.", text)
        text = re.sub(r"^\((\d+[a-zA-Z]?)\)\s*", r"\1. ", text)
    return text


def compute_clip_filename(layer: str, tts_text: str) -> str:
    """
    Content-addressed имя файла на основе слоя и нормализованного текста.
    Позволяет вставлять новые файлы (11.1) и переиспользовать клипы между edge и local.
    """
    signature = f"{layer}|{tts_text}"
    digest = hashlib.md5(signature.encode("utf-8")).hexdigest()[:12]
    return f"{layer}_{digest}.mp3"


# ==============================================================================
# ИНСТРУМЕНТЫ FFMPEG И LOCAL PIPER TTS
# ==============================================================================
def find_ffmpeg() -> str | None:
    ffmpeg_path = shutil.which("ffmpeg")
    if ffmpeg_path:
        return ffmpeg_path
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


def require_ffmpeg() -> str:
    ffmpeg_bin = find_ffmpeg()
    if not ffmpeg_bin:
        raise FileNotFoundError(
            "Не найден ffmpeg! Установите его ('winget install Gyan.FFmpeg') "
            "или добавьте ffmpeg.exe в PATH."
        )
    return ffmpeg_bin


def download_file(url: str, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp_dest = dest.with_suffix(dest.suffix + ".part")
    print(f"\n   [Piper Setup] Скачиваю: {dest.name} ...")
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=60) as resp, open(tmp_dest, "wb") as out:
        shutil.copyfileobj(resp, out)
    tmp_dest.replace(dest)


def ensure_piper_ready(base_dir: Path) -> tuple[Path, dict[str, Path]]:
    """Проверяет наличие piper/piper.exe и ONNX-моделей, при необходимости скачивает один раз."""
    piper_dir = base_dir / "piper"
    voices_dir = piper_dir / "voices"
    piper_exe = piper_dir / "piper.exe"

    if not piper_exe.exists():
        print("\n[Первичная настройка] Скачиваю Piper TTS для Windows...")
        zip_path = piper_dir / "piper_windows_amd64.zip"
        download_file(PIPER_ZIP_URL, zip_path)
        print("   Распаковываю архив Piper...")
        with zipfile.ZipFile(zip_path, "r") as zf:
            for member in zf.infolist():
                parts = Path(member.filename).parts
                rel = Path(*parts[1:]) if len(parts) > 1 and parts[0] == "piper" else Path(member.filename)
                if not str(rel) or str(rel) == ".":
                    continue
                target = piper_dir / rel
                if member.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with zf.open(member) as src, open(target, "wb") as dst:
                        shutil.copyfileobj(src, dst)
        zip_path.unlink(missing_ok=True)

    resolved_models: dict[str, Path] = {}
    for layer_key, meta in PIPER_MODELS.items():
        model_name = meta["name"]
        rel_path = meta["rel_path"]
        onnx_path = voices_dir / f"{model_name}.onnx"
        json_path = voices_dir / f"{model_name}.onnx.json"

        if not onnx_path.exists() or onnx_path.stat().st_size < 100_000:
            download_file(f"{HF_VOICES_BASE}/{rel_path}.onnx", onnx_path)
        if not json_path.exists() or json_path.stat().st_size < 100:
            download_file(f"{HF_VOICES_BASE}/{rel_path}.onnx.json", json_path)

        resolved_models[layer_key] = onnx_path

    return piper_exe, resolved_models


def synthesize_sentence_local(
    tts_text: str,
    piper_exe: Path,
    model_path: Path,
    length_scale: str,
    ffmpeg_bin: str,
    out_mp3_path: Path,
) -> None:
    """Генерирует WAV через локальный Piper и конвертирует его в MP3 через ffmpeg."""
    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp_wav:
        wav_path = Path(tmp_wav.name)

    try:
        piper_cmd = [
            str(piper_exe),
            "--model", str(model_path),
            "--output_file", str(wav_path),
            "--length_scale", str(length_scale),
            "--sentence_silence", "0.0",
        ]
        res_piper = subprocess.run(
            piper_cmd,
            input=tts_text.encode("utf-8"),
            cwd=str(piper_exe.parent),
            capture_output=True,
            check=False,
        )
        if res_piper.returncode != 0 or not wav_path.exists() or wav_path.stat().st_size < 200:
            err_msg = res_piper.stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"Ошибка Piper (код {res_piper.returncode}): {err_msg}")

        ffmpeg_cmd = [
            ffmpeg_bin,
            "-y",
            "-hide_banner",
            "-loglevel", "error",
            "-i", str(wav_path),
            "-codec:a", "libmp3lame",
            "-qscale:a", "2",
            str(out_mp3_path),
        ]
        res_ffmpeg = subprocess.run(ffmpeg_cmd, capture_output=True, check=False)
        if res_ffmpeg.returncode != 0 or not out_mp3_path.exists() or out_mp3_path.stat().st_size < 200:
            err_msg = res_ffmpeg.stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"Ошибка ffmpeg (код {res_ffmpeg.returncode}): {err_msg}")
    finally:
        wav_path.unlink(missing_ok=True)


# ==============================================================================
# ИНСТРУМЕНТЫ EDGE TTS (WEB) + НАРЕЗКА МИНИ-БАТЧЕЙ
# ==============================================================================
def _create_edge_communicate(text: str, voice: str, rate: str, pitch: str):
    """Создает Communicate с явным запросом SentenceBoundary, если версия edge-tts поддерживает."""
    kwargs: dict[str, str] = {"rate": rate, "pitch": pitch}
    try:
        sig = inspect.signature(edge_tts.Communicate.__init__)
        if "boundary" in sig.parameters:
            kwargs["boundary"] = "SentenceBoundary"
    except Exception:
        pass
    return edge_tts.Communicate(text, voice, **kwargs)


async def synthesize_edge_stream(
    text: str,
    voice: str,
    rate: str,
    pitch: str,
) -> tuple[bytes, list[dict]]:
    """
    Отправляет текст в Edge TTS и возвращает (mp3_bytes, sentence_boundaries).
    """
    if edge_tts is None:
        raise RuntimeError("Библиотека 'edge-tts' не установлена (pip install edge-tts).")

    communicate = _create_edge_communicate(text, voice, rate, pitch)
    audio_data = bytearray()
    boundaries: list[dict] = []

    async for chunk in communicate.stream():
        ctype = chunk.get("type")
        if ctype == "audio":
            audio_data.extend(chunk["data"])
        elif ctype == "SentenceBoundary":
            boundaries.append(
                {
                    "offset": int(chunk.get("offset", 0)),
                    "duration": int(chunk.get("duration", 0)),
                    "text": str(chunk.get("text", "")),
                }
            )

    if len(audio_data) < 200:
        raise RuntimeError(f"Пустой аудиопоток (<200 байт) для текста: {text[:40]}")
    return bytes(audio_data), boundaries


async def synthesize_edge_with_retries(
    tts_text: str,
    profile: tuple[str, str, str],
    max_retries: int,
    log_prefix: str = "",
) -> tuple[bytes, list[dict]]:
    last_error: Exception | None = None

    for attempt in range(1, max_retries + 1):
        try:
            return await synthesize_edge_stream(tts_text, *profile)
        except Exception as err:
            last_error = err
            if attempt < max_retries:
                backoff = min(20.0, (1.6 ** attempt) + random.uniform(0.5, 1.5))
                clear_progress_line()
                print(
                    f"   {log_prefix}[Edge попытка {attempt}/{max_retries} | {profile[0]}] "
                    f"{type(err).__name__} — жду {backoff:.1f}с..."
                )
                await asyncio.sleep(backoff)

    raise RuntimeError(
        f"Edge TTS сбой после {max_retries} попыток ({type(last_error).__name__}): {tts_text[:60]}"
    )


def _decode_mp3_bytes_to_pcm(ffmpeg_bin: str, mp3_bytes: bytes, sample_rate: int = PCM_SAMPLE_RATE) -> array.array:
    cmd = [
        ffmpeg_bin,
        "-hide_banner",
        "-loglevel", "error",
        "-i", "pipe:0",
        "-f", "s16le",
        "-acodec", "pcm_s16le",
        "-ac", "1",
        "-ar", str(sample_rate),
        "pipe:1",
    ]
    res = subprocess.run(cmd, input=mp3_bytes, capture_output=True, check=False)
    if res.returncode != 0 or not res.stdout:
        err_msg = res.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"Ошибка декодирования MP3 батча в PCM: {err_msg}")
    samples = array.array("h")
    samples.frombytes(res.stdout)
    return samples


def _encode_pcm_slice_to_mp3(
    ffmpeg_bin: str,
    pcm_slice: array.array,
    out_mp3_path: Path,
    sample_rate: int = PCM_SAMPLE_RATE,
) -> None:
    cmd = [
        ffmpeg_bin,
        "-y",
        "-hide_banner",
        "-loglevel", "error",
        "-f", "s16le",
        "-ar", str(sample_rate),
        "-ac", "1",
        "-i", "pipe:0",
        "-codec:a", "libmp3lame",
        "-qscale:a", "2",
        str(out_mp3_path),
    ]
    res = subprocess.run(cmd, input=pcm_slice.tobytes(), capture_output=True, check=False)
    if res.returncode != 0 or not out_mp3_path.exists() or out_mp3_path.stat().st_size < 200:
        err_msg = res.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"Ошибка кодирования нарезанного клипа в MP3: {err_msg}")


def _norm_alnum(text: str) -> str:
    return re.sub(r"[^\wа-яА-ЯёЁäöüÄÖÜß]+", "", text.lower())


def _align_sentence_boundaries(
    texts: list[str],
    boundaries: list[dict],
) -> list[tuple[float, float]] | None:
    """
    Сопоставляет список входных фраз с событиями SentenceBoundary от Edge TTS.
    Учитывает случай, когда одна фраза (например 'Paragraf 12. Halten...')
    делится сервером на 2+ события SentenceBoundary.
    Возвращает список (start_sec, end_sec) для каждой фразы или None при несовпадении.
    """
    k = len(texts)
    m = len(boundaries)
    if k == 0 or m < k:
        return None

    # Быстрый точный путь: количество меток 1-в-1 совпадает с числом фраз
    if m == k:
        spans: list[tuple[float, float]] = []
        for b in boundaries:
            start_s = b["offset"] / 10_000_000.0
            end_s = (b["offset"] + b["duration"]) / 10_000_000.0
            if end_s <= start_s:
                return None
            spans.append((start_s, end_s))
        return spans

    # Группировка нескольких SentenceBoundary на одну фразу по длине текста
    spans = []
    b_idx = 0
    for item_idx, expected_text in enumerate(texts):
        target_len = max(1, len(_norm_alnum(expected_text)))
        remaining_items = k - 1 - item_idx

        start_b = b_idx
        acc_len = 0
        while b_idx < m:
            if (m - b_idx) <= remaining_items and b_idx > start_b:
                break
            acc_len += len(_norm_alnum(boundaries[b_idx].get("text", "")))
            b_idx += 1
            if acc_len >= int(target_len * 0.85):
                break

        if b_idx == start_b:
            return None
        if acc_len > max(6, int(target_len * 1.40)):
            return None

        s_sec = boundaries[start_b]["offset"] / 10_000_000.0
        e_sec = (boundaries[b_idx - 1]["offset"] + boundaries[b_idx - 1]["duration"]) / 10_000_000.0
        if e_sec <= s_sec:
            return None
        spans.append((s_sec, e_sec))

    if b_idx != m or len(spans) != k:
        return None
    return spans


def _find_paragraph_silence_spans(
    samples: array.array,
    expected_count: int,
    sample_rate: int = PCM_SAMPLE_RATE,
) -> list[tuple[float, float]] | None:
    """
    Резервный способ нарезки батча: ищет ровно (expected_count - 1) пауз
    между абзацами длительностью >= 0.52 с.
    """
    n = len(samples)
    if n == 0 or expected_count <= 1:
        return None

    win = int(0.02 * sample_rate)  # окно 20 мс
    silence_thresh = 180
    min_gap_sec = 0.52

    silent_runs: list[tuple[int, int]] = []
    in_silence = False
    run_start = 0

    for pos in range(0, n, win):
        chunk = samples[pos: pos + win]
        if not chunk:
            break
        peak = max(abs(x) for x in chunk)
        if peak < silence_thresh:
            if not in_silence:
                in_silence = True
                run_start = pos
        else:
            if in_silence:
                in_silence = False
                silent_runs.append((run_start, pos))
    if in_silence:
        silent_runs.append((run_start, n))

    internal_gaps = [
        (s, e)
        for s, e in silent_runs
        if s > int(0.15 * sample_rate)
        and e < n - int(0.15 * sample_rate)
        and ((e - s) / sample_rate) >= min_gap_sec
    ]

    if len(internal_gaps) != expected_count - 1:
        return None

    spans: list[tuple[float, float]] = []
    cur_start = 0.0
    for gap_s, gap_e in internal_gaps:
        spans.append((cur_start, gap_s / sample_rate))
        cur_start = gap_e / sample_rate
    spans.append((cur_start, n / sample_rate))
    return spans


def slice_batch_audio_to_clips(
    ffmpeg_bin: str,
    mp3_bytes: bytes,
    boundaries: list[dict],
    batch_tasks: list[tuple[str, str]],
    raw_dir: Path,
) -> tuple[bool, float]:
    """
    Разрезает общий MP3 батча на отдельные клипы в raw_dir.
    Возвращает: (успех_нарезки, длительность_аудио_в_секундах).
    Если границы неоднозначны — возвращает (False, duration), чтобы батч был разделен пополам.
    """
    samples = _decode_mp3_bytes_to_pcm(ffmpeg_bin, mp3_bytes, PCM_SAMPLE_RATE)
    total_sec = len(samples) / PCM_SAMPLE_RATE
    k = len(batch_tasks)

    if k == 1:
        out_path = raw_dir / batch_tasks[0][0]
        out_path.write_bytes(mp3_bytes)
        return True, total_sec

    texts = [t[1] for t in batch_tasks]
    spans = _align_sentence_boundaries(texts, boundaries)
    if spans is None:
        spans = _find_paragraph_silence_spans(samples, k, PCM_SAMPLE_RATE)
    if spans is None or len(spans) != k:
        return False, total_sec

    total_samples = len(samples)
    pre_margin = int(0.035 * PCM_SAMPLE_RATE)   # 35 мс до начала речи
    post_margin = int(0.055 * PCM_SAMPLE_RATE)  # 55 мс после конца речи

    midpoints: list[int] = []
    for i in range(k - 1):
        end_i = int(spans[i][1] * PCM_SAMPLE_RATE)
        start_next = int(spans[i + 1][0] * PCM_SAMPLE_RATE)
        mid = max(end_i, (end_i + start_next) // 2)
        midpoints.append(min(total_samples, mid))

    for i, (clip_filename, _) in enumerate(batch_tasks):
        raw_s = int(spans[i][0] * PCM_SAMPLE_RATE)
        raw_e = int(spans[i][1] * PCM_SAMPLE_RATE)

        left_bound = 0 if i == 0 else midpoints[i - 1]
        right_bound = total_samples if i == k - 1 else midpoints[i]

        cut_s = max(left_bound, raw_s - pre_margin)
        cut_e = min(right_bound, raw_e + post_margin)
        if cut_e <= cut_s + int(0.05 * PCM_SAMPLE_RATE):
            return False, total_sec

        out_path = raw_dir / clip_filename
        _encode_pcm_slice_to_mp3(ffmpeg_bin, samples[cut_s:cut_e], out_path, PCM_SAMPLE_RATE)

    return True, total_sec


# ==============================================================================
# ОТОБРАЖЕНИЕ ПРОГРЕССА И ОРКЕСТРАЦИЯ СИНТЕЗА
# ==============================================================================
_LAST_LINE_LEN = 0


def print_progress_line(text: str, final: bool = False) -> None:
    """Обновляет строку прогресса в терминале в реальном времени без мерцания."""
    global _LAST_LINE_LEN
    padded = text.ljust(_LAST_LINE_LEN)
    if final:
        sys.stdout.write(f"\r{padded}\n")
        _LAST_LINE_LEN = 0
    else:
        sys.stdout.write(f"\r{padded}")
        _LAST_LINE_LEN = len(text)
    sys.stdout.flush()


def clear_progress_line() -> None:
    """Очищает текущую динамическую строку перед выводом предупреждения или ошибки."""
    global _LAST_LINE_LEN
    if _LAST_LINE_LEN > 0:
        sys.stdout.write("\r" + (" " * _LAST_LINE_LEN) + "\r")
        sys.stdout.flush()
        _LAST_LINE_LEN = 0


class HybridSynthesizer:
    """
    Управляет выбором генератора (dynamic / edge / local), пакетной генерацией Edge TTS
    и паузой cooldown (DYNAMIC_EDGE_COOLDOWN_SEC) при сбоях Edge в обоих сетевых режимах.
    """

    def __init__(
        self,
        base_dir: Path,
        raw_dir: Path,
        mode: str,
        batch_size: int = EDGE_BATCH_SIZE,
        overwrite: bool = False,
    ):
        self.base_dir = base_dir
        self.raw_dir = raw_dir
        self.mode = mode  # 'dynamic' | 'edge' | 'local'
        self.batch_size = max(1, batch_size)
        self.overwrite = overwrite

        self._piper_ready = False
        self._piper_exe: Path | None = None
        self._model_paths: dict[str, Path] = {}
        self._ffmpeg_bin: str | None = find_ffmpeg()

        self._edge_unavailable = False
        self._edge_cooldown_until = 0.0
        self._edge_batches_since_rest = 0

        self.stats = {
            "cache": 0,
            "edge": 0,
            "edge_requests": 0,
            "local": 0,
            "failed": 0,
        }

    def is_edge_in_cooldown(self) -> bool:
        return self._edge_cooldown_until > 0.0 and time.monotonic() < self._edge_cooldown_until

    def ensure_local_backend(self) -> None:
        if self._piper_ready:
            return
        clear_progress_line()
        self._ffmpeg_bin = require_ffmpeg()
        self._piper_exe, self._model_paths = ensure_piper_ready(self.base_dir)
        self._piper_ready = True

    def preflight(self) -> None:
        if self.mode == "edge" and edge_tts is None:
            raise RuntimeError("Режим 'edge' недоступен: не установлен пакет 'edge-tts' (pip install edge-tts).")
        if self.mode == "dynamic" and edge_tts is None:
            print("[Внимание] Библиотека 'edge-tts' не найдена — переключаю 'dynamic' на локальный Piper.")
            self._edge_unavailable = True
        if self.mode == "local" or self._edge_unavailable:
            self.ensure_local_backend()
        elif self.batch_size > 1 and not self._ffmpeg_bin:
            print("[Внимание] ffmpeg не найден — нарезка батчей недоступна, переключаю Edge на одиночные фразы.")
            self.batch_size = 1

    def _run_local_clip(self, layer: str, tts_text: str, out_path: Path) -> None:
        self.ensure_local_backend()
        assert self._piper_exe is not None
        assert self._ffmpeg_bin is not None
        meta = PIPER_MODELS[layer]
        synthesize_sentence_local(
            tts_text=tts_text,
            piper_exe=self._piper_exe,
            model_path=self._model_paths[layer],
            length_scale=meta["length_scale"],
            ffmpeg_bin=self._ffmpeg_bin,
            out_mp3_path=out_path,
        )

    async def _human_pace_after_edge_batch(
        self,
        audio_duration_sec: float,
        render_status_cb,
    ) -> None:
        """Выдерживает естественную паузу после сетевого батча, чтобы не триггерить антиспам MS."""
        self._edge_batches_since_rest += 1

        if self._edge_batches_since_rest >= BATCHES_PER_REST:
            self._edge_batches_since_rest = 0
            rest_sec = random.uniform(*LONG_REST_RANGE)
            render_status_cb(f"перерыв {rest_sec:.0f}с (антиспам)...")
            await asyncio.sleep(rest_sec)
            return

        base_pause = random.uniform(*BATCH_PAUSE_RANGE)
        extra_pause = min(5.0, audio_duration_sec * BATCH_DURATION_PAUSE_RATIO)
        total_pause = base_pause + extra_pause
        render_status_cb(f"пауза {total_pause:.1f}с...")
        await asyncio.sleep(total_pause)

    async def _process_edge_batch_recursive(
        self,
        batch: list[tuple[str, str]],
        layer: str,
        retries: int,
        render_status_cb,
        has_more_after: bool,
    ) -> tuple[int, list[str]]:
        """
        Отправляет батч в Edge TTS и нарезает его на отдельные клипы.
        Если батч из >1 фразы не удалось однозначно разрезать, делит его пополам.
        """
        edge_profile = EDGE_VOICES[layer]
        k = len(batch)

        if k == 1:
            clip_filename, tts_text = batch[0]
            render_status_cb(f"edge 1 фр. ({edge_profile[0]})...")
            mp3_bytes, _ = await synthesize_edge_with_retries(
                tts_text,
                edge_profile,
                max_retries=retries,
                log_prefix=f"[{layer}] ",
            )
            self.stats["edge_requests"] += 1
            (self.raw_dir / clip_filename).write_bytes(mp3_bytes)
            audio_sec = max(1.0, len(mp3_bytes) / 6000.0)
            if has_more_after:
                await self._human_pace_after_edge_batch(audio_sec, render_status_cb)
            return 1, []

        joined_text = "\n\n".join(t[1] for t in batch)
        render_status_cb(f"edge батч ({k} фр.)...")
        mp3_bytes, boundaries = await synthesize_edge_with_retries(
            joined_text,
            edge_profile,
            max_retries=retries,
            log_prefix=f"[{layer} батч {k} фр.] ",
        )
        self.stats["edge_requests"] += 1

        assert self._ffmpeg_bin is not None
        ok, audio_sec = slice_batch_audio_to_clips(
            self._ffmpeg_bin, mp3_bytes, boundaries, batch, self.raw_dir
        )
        if ok:
            if has_more_after:
                await self._human_pace_after_edge_batch(audio_sec, render_status_cb)
            return k, []

        clear_progress_line()
        print(f"  [Split] Границы в батче из {k} фр. неоднозначны — делю пополам...")
        if has_more_after:
            await self._human_pace_after_edge_batch(audio_sec, render_status_cb)

        mid = k // 2
        done_left, err_left = await self._process_edge_batch_recursive(
            batch[:mid], layer, retries, render_status_cb, has_more_after=True
        )
        done_right, err_right = await self._process_edge_batch_recursive(
            batch[mid:], layer, retries, render_status_cb, has_more_after=has_more_after
        )
        return done_left + done_right, err_left + err_right

    async def synthesize_layer(
        self,
        tasks: list[tuple[str, str]],
        layer: str,
    ) -> tuple[list[str], list[str]]:
        """
        Синтезирует уникальные клипы слоя.
        Возвращает: (список использованных голосов, список ошибок).
        """
        total = len(tasks)
        if total == 0:
            print_progress_line(f"  {layer}: 0/0 (нет фраз)", final=True)
            return [], []

        layer_cache = 0
        layer_edge = 0
        layer_local = 0
        used_voices: list[str] = []
        failed_items: list[str] = []

        edge_voice_name = EDGE_VOICES[layer][0]
        piper_voice_name = PIPER_MODELS[layer]["name"]

        def done_count() -> int:
            return layer_cache + layer_edge + layer_local + len(failed_items)

        def render_bar(status_tag: str, final: bool = False) -> None:
            done = done_count()
            pct = int(done * 100 / total)
            line = (
                f"  {layer}: {done}/{total} ({pct:3d}%) | "
                f"cache:{layer_cache} edge:{layer_edge} local:{layer_local} | {status_tag}"
            )
            print_progress_line(line, final=final)

        # 1. Отделяем закэшированные клипы от тех, что нужно сгенерировать
        pending: list[tuple[str, str]] = []
        for clip_filename, tts_text in tasks:
            out_path = self.raw_dir / clip_filename
            if not self.overwrite and out_path.exists() and out_path.stat().st_size > 200:
                layer_cache += 1
                self.stats["cache"] += 1
            else:
                pending.append((clip_filename, tts_text))

        if not pending:
            render_bar("готово из кэша", final=True)
            return [], []

        render_bar("старт...")

        # 2. Обрабатываем очередь незакэшированных фраз
        cursor = 0
        n_pending = len(pending)
        edge_batch_cooldowns = 0  # Сколько раз текущий батч уходил в cooldown в режиме 'edge'

        while cursor < n_pending:
            clip_filename, tts_text = pending[cursor]
            out_path = self.raw_dir / clip_filename

            # 2a. Режим LOCAL FORCE или отсутствующий edge_tts
            if self.mode == "local" or (self.mode == "dynamic" and self._edge_unavailable):
                render_bar(f"local ({piper_voice_name})...")
                self._run_local_clip(layer, tts_text, out_path)
                layer_local += 1
                self.stats["local"] += 1
                if piper_voice_name not in used_voices:
                    used_voices.append(piper_voice_name)
                cursor += 1
                render_bar("local ok", final=(cursor == n_pending))
                continue

            # 2b. Обработка активного cooldown для Edge
            if self._edge_cooldown_until > 0.0:
                if self.mode == "dynamic":
                    now = time.monotonic()
                    if now < self._edge_cooldown_until:
                        rem_sec = max(1, int(math.ceil(self._edge_cooldown_until - now)))
                        render_bar(f"local (пауза Edge {rem_sec}с)...")
                        self._run_local_clip(layer, tts_text, out_path)
                        layer_local += 1
                        self.stats["local"] += 1
                        if piper_voice_name not in used_voices:
                            used_voices.append(piper_voice_name)
                        cursor += 1
                        render_bar("local ok", final=(cursor == n_pending))
                        continue
                    else:
                        self._edge_cooldown_until = 0.0
                        self._edge_batches_since_rest = 0
                        clear_progress_line()
                        print(
                            f"  [Auto-Resume] Пауза ({int(DYNAMIC_EDGE_COOLDOWN_SEC)}с) истекла — "
                            "снова пробую Edge TTS..."
                        )
                else:
                    # Режим 'edge': просто ждём окончания паузы с обратным отсчётом и повторяем батч
                    while True:
                        rem = self._edge_cooldown_until - time.monotonic()
                        if rem <= 0:
                            break
                        rem_sec = max(1, int(math.ceil(rem)))
                        render_bar(f"edge (пауза {rem_sec}с)...")
                        await asyncio.sleep(min(1.0, rem))

                    self._edge_cooldown_until = 0.0
                    self._edge_batches_since_rest = 0
                    clear_progress_line()
                    print(
                        f"  [Auto-Resume] Пауза ({int(DYNAMIC_EDGE_COOLDOWN_SEC)}с) истекла — "
                        "повторяю батч в Edge TTS..."
                    )

            # 2c. Формируем мини-батч для Edge TTS ('edge' или 'dynamic')
            batch = pending[cursor: cursor + self.batch_size]
            has_more_after = (cursor + len(batch)) < n_pending
            retries = EDGE_FORCE_RETRIES if self.mode == "edge" else DYNAMIC_EDGE_RETRIES

            try:
                made_count, split_errors = await self._process_edge_batch_recursive(
                    batch=batch,
                    layer=layer,
                    retries=retries,
                    render_status_cb=lambda tag: render_bar(tag, final=False),
                    has_more_after=has_more_after,
                )
                layer_edge += made_count
                self.stats["edge"] += made_count
                failed_items.extend(split_errors)
                self.stats["failed"] += len(split_errors)
                if made_count > 0 and edge_voice_name not in used_voices:
                    used_voices.append(edge_voice_name)

                edge_batch_cooldowns = 0
                cursor += len(batch)
                render_bar("edge ok", final=(cursor == n_pending))

            except RuntimeError as err:
                if self.mode == "edge":
                    edge_batch_cooldowns += 1
                    if edge_batch_cooldowns <= EDGE_MAX_COOLDOWNS_PER_BATCH:
                        self._edge_cooldown_until = time.monotonic() + DYNAMIC_EDGE_COOLDOWN_SEC
                        clear_progress_line()
                        print(
                            f"  [Cooldown -> Edge] Edge сбоит — жду {int(DYNAMIC_EDGE_COOLDOWN_SEC)}с "
                            f"(цикл {edge_batch_cooldowns}/{EDGE_MAX_COOLDOWNS_PER_BATCH}) и повторю батч..."
                        )
                        continue

                    clear_progress_line()
                    print(f"  [Ошибка Edge батча] ({len(batch)} фр.) после {EDGE_MAX_COOLDOWNS_PER_BATCH} пауз: {err}")
                    for f_name, f_text in batch:
                        failed_items.append(f"{f_name} -> {f_text[:60]}")
                        self.stats["failed"] += 1
                    edge_batch_cooldowns = 0
                    cursor += len(batch)
                    render_bar("FAILED", final=(cursor == n_pending))
                    continue

                # Режим DYNAMIC: ставим Edge на cooldown и озвучиваем текущую фразу локально
                self._edge_cooldown_until = time.monotonic() + DYNAMIC_EDGE_COOLDOWN_SEC
                clear_progress_line()
                print(
                    f"  [Fallback -> local] Edge сбоит — перехожу на локальный Piper ({piper_voice_name}) "
                    f"на {int(DYNAMIC_EDGE_COOLDOWN_SEC)}с..."
                )
                self._run_local_clip(layer, tts_text, out_path)
                layer_local += 1
                self.stats["local"] += 1
                if piper_voice_name not in used_voices:
                    used_voices.append(piper_voice_name)
                cursor += 1
                render_bar("local fallback ok", final=(cursor == n_pending))

        return used_voices, failed_items


def prepare_raw_directory(project_dir: Path) -> Path:
    """Создает raw/ и удаляет только битые файлы (<= 200 байт), сохраняя весь валидный кэш."""
    raw_dir = project_dir / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)
    for mp3_file in raw_dir.glob("*.mp3"):
        if mp3_file.stat().st_size <= 200:
            mp3_file.unlink(missing_ok=True)
    return raw_dir


def prune_unused_raw_files(raw_dir: Path, active_filenames: set[str]) -> int:
    """Удаляет из raw/ файлы, которые больше не используются ни в одном тексте проекта."""
    removed = 0
    for mp3_file in raw_dir.glob("*.mp3"):
        if mp3_file.name not in active_filenames:
            mp3_file.unlink(missing_ok=True)
            removed += 1
    return removed


def select_generator_interactively(default_gen: str) -> str:
    print("\nВыберите генератор озвучки:")
    print(
        f"  1. dynamic — Edge TTS батчами; при сбое уходит на локальный Piper на "
        f"{int(DYNAMIC_EDGE_COOLDOWN_SEC)}с, затем снова пробует Edge"
    )
    print(
        f"  2. edge    — только Edge TTS батчами (при сбое ждёт {int(DYNAMIC_EDGE_COOLDOWN_SEC)}с и повторяет)"
    )
    print("  3. local   — только локальный Piper TTS (офлайн)")
    choice = input(f"Режим генератора [{default_gen}]: ").strip().lower()

    mapping = {
        "": default_gen,
        "1": "dynamic",
        "dynamic": "dynamic",
        "d": "dynamic",
        "2": "edge",
        "edge": "edge",
        "web": "edge",
        "e": "edge",
        "3": "local",
        "local": "local",
        "piper": "local",
        "l": "local",
    }
    if choice not in mapping:
        raise ValueError(f"Неизвестный режим генератора: '{choice}'. Допустимы: dynamic, edge, local.")
    return mapping[choice]


# ==============================================================================
# ТОЧКА ВХОДА
# ==============================================================================
async def main():
    base_dir = get_base_dir()
    config_path = base_dir / "tts_config.json"
    config = load_or_create_config(config_path)

    parser = argparse.ArgumentParser(description="Гибридный пакетный синтез аудиофрагментов (Edge TTS + Local Piper).")
    parser.add_argument("-i", "--input", default=str(base_dir / "text.txt"), help="Путь к text.txt (если нет <project_dir>/text/)")
    parser.add_argument("-p", "--project", help="Название проекта")
    parser.add_argument("-t", "--template", help="Шаблон для последующей сборки")
    parser.add_argument(
        "-g", "--generator",
        choices=VALID_GENERATORS,
        help="Режим генератора: dynamic, edge, local",
    )
    parser.add_argument(
        "-b", "--batch-size",
        type=int,
        default=EDGE_BATCH_SIZE,
        help=f"Размер мини-батча для Edge TTS (по умолчанию {EDGE_BATCH_SIZE})",
    )
    parser.add_argument("--overwrite", action="store_true", help="Перегенерировать даже уже закэшированные клипы")
    parser.add_argument("--prune", action="store_true", help="Удалить из raw/ неиспользуемые старые клипы")
    parser.add_argument("--assemble", action="store_true", help="Сразу запустить сборку без вопроса")
    args = parser.parse_args()

    if args.project:
        project_name = sanitize_name(args.project)
    else:
        default_proj = f"Project_{datetime.now().strftime('%Y%m%d_%H%M')}"
        entered = input(f"Введите название проекта [{default_proj}]: ").strip()
        project_name = sanitize_name(entered or default_proj)

    default_gen = config.get("default_generator", "dynamic")
    if default_gen not in VALID_GENERATORS:
        default_gen = "dynamic"

    generator_mode = args.generator or select_generator_interactively(default_gen)

    raw_root = Path(config.get("raw_root") or (Path.home() / "Downloads" / "TTS_Projects"))
    project_dir = raw_root / project_name

    # 1. Ищем файлы в <project_dir>/text/, при отсутствии — берем text.txt
    mode, raw_items = discover_project_sources(project_dir, project_name, Path(args.input))
    raw_dir = prepare_raw_directory(project_dir)

    if mode == "single_file":
        fallback_path = Path(args.input)
        (project_dir / "source.txt").write_text(
            fallback_path.read_text(encoding="utf-8").strip() + "\n",
            encoding="utf-8",
        )

    # 2. Строим карту клипов с content-addressed именами и собираем уникальные задачи
    tasks_by_layer: dict[str, list[tuple[str, str]]] = {"de": [], "ru_lit": [], "ru_nat": []}
    seen_clip_names: set[str] = set()
    manifest_items: list[dict] = []
    total_sentences = 0

    for item in raw_items:
        de_lines = item["de_lines"]
        ru_lit_lines = item["ru_lit_lines"]
        ru_nat_lines = item["ru_nat_lines"]
        item_count = len(de_lines)
        total_sentences += item_count

        clips: list[dict[str, str]] = []
        for s_idx in range(item_count):
            clip_entry: dict[str, str] = {}
            for layer, raw_sentence in (
                ("de", de_lines[s_idx]),
                ("ru_lit", ru_lit_lines[s_idx]),
                ("ru_nat", ru_nat_lines[s_idx]),
            ):
                tts_text = prepare_tts_text(raw_sentence, layer)
                clip_name = compute_clip_filename(layer, tts_text)
                clip_entry[layer] = clip_name
                if clip_name not in seen_clip_names:
                    seen_clip_names.add(clip_name)
                    tasks_by_layer[layer].append((clip_name, tts_text))
            clips.append(clip_entry)

        manifest_items.append(
            {
                "index": item["index"],
                "source_file": item["source_file"],
                "stem": item["stem"],
                "output_filename": item["output_filename"],
                "sentences_count": item_count,
                "clips": clips,
            }
        )

    synthesizer = HybridSynthesizer(
        base_dir=base_dir,
        raw_dir=raw_dir,
        mode=generator_mode,
        batch_size=args.batch_size,
        overwrite=args.overwrite,
    )
    synthesizer.preflight()

    if mode == "multi_file":
        print(
            f"\nПроект: {project_name} | Генератор: {generator_mode} (батч Edge: {synthesizer.batch_size}) | "
            f"Файлов в text/: {len(manifest_items)} ({total_sentences} предл.)"
        )
        for it in manifest_items:
            print(f"   • [{it['index']}] {it['source_file']} ({it['sentences_count']} предл.) -> {it['output_filename']}")
        print()
    else:
        print(
            f"\nПроект: {project_name} | Генератор: {generator_mode} (батч Edge: {synthesizer.batch_size}) | "
            f"Одиночный файл ({total_sentences} предл.) -> {project_dir}\n"
        )

    print("[1/3] Немецкий оригинал (de):")
    voices_de, failed_de = await synthesizer.synthesize_layer(tasks_by_layer["de"], "de")
    if (
        generator_mode != "local"
        and not synthesizer._edge_unavailable
        and not synthesizer.is_edge_in_cooldown()
        and tasks_by_layer["de"]
    ):
        await asyncio.sleep(LAYER_SWITCH_PAUSE)

    print("[2/3] Буквальный перевод (ru_lit):")
    voices_lit, failed_lit = await synthesizer.synthesize_layer(tasks_by_layer["ru_lit"], "ru_lit")
    if (
        generator_mode != "local"
        and not synthesizer._edge_unavailable
        and not synthesizer.is_edge_in_cooldown()
        and tasks_by_layer["ru_lit"]
    ):
        await asyncio.sleep(LAYER_SWITCH_PAUSE)

    print("[3/3] Литературный перевод (ru_nat):")
    voices_nat, failed_nat = await synthesizer.synthesize_layer(tasks_by_layer["ru_nat"], "ru_nat")

    if args.prune:
        removed = prune_unused_raw_files(raw_dir, seen_clip_names)
        if removed:
            print(f"\n[Очистка] Удалено неиспользуемых клипов из raw/: {removed}")

    st = synthesizer.stats
    print(
        f"\nИтог генерации: из кэша = {st['cache']}, Edge TTS = {st['edge']} "
        f"(запросов: {st['edge_requests']}), Local Piper = {st['local']}, ошибок = {st['failed']}"
    )

    all_failed = failed_de + failed_lit + failed_nat
    if all_failed:
        print(f"\n[Внимание] В режиме 'edge' не удалось скачать {len(all_failed)} файл(ов):")
        for item in all_failed:
            print(f"  - {item}")
        print("\nЗапустите снова с '-g dynamic' (докачает недостающее локально) или повторите '-g edge'.")
        return

    manifest = {
        "project": project_name,
        "mode": mode,
        "generator_mode": generator_mode,
        "sentences_count": total_sentences,
        "items_count": len(manifest_items),
        "items": manifest_items,
        "status": "completed",
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "voices": {
            "de": voices_de,
            "ru_lit": voices_lit,
            "ru_nat": voices_nat,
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

    print(f"Сырье сохранено в: {raw_dir}")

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