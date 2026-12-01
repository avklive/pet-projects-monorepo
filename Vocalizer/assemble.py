import argparse
import array
from datetime import datetime, timezone
from html import escape
import json
from pathlib import Path
import random
import re
import shutil
import subprocess
import sys
import time
import uuid
import zipfile

SAMPLE_RATE = 24000
INITIAL_LEAD_IN_SEC = 0.35  # Буфер в начале файла, чтобы плеер/Bluetooth проснулись до первого слова
COMFORT_NOISE_AMP = 12      # ~ -68 dBFS: неслышимый фон, не дающий плееру и Bluetooth уходить в auto-mute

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

VALID_LAYERS = {"de", "ru_lit", "ru_nat"}


# ==============================================================================
# ОТОБРАЖЕНИЕ ПРОГРЕССА В ТЕРМИНАЛЕ
# ==============================================================================
_LAST_LINE_LEN = 0


def print_progress_line(text: str, final: bool = False) -> None:
    global _LAST_LINE_LEN
    padded = text.ljust(_LAST_LINE_LEN)
    if final:
        sys.stdout.write(f"\r{padded}\n")
        _LAST_LINE_LEN = 0
    else:
        sys.stdout.write(f"\r{padded}")
        _LAST_LINE_LEN = len(text)
    sys.stdout.flush()


def format_eta(seconds: float) -> str:
    sec = max(0, int(round(seconds)))
    if sec < 60:
        return f"{sec}с"
    mins, rem_sec = divmod(sec, 60)
    if mins < 60:
        return f"{mins}м {rem_sec:02d}с"
    hours, rem_min = divmod(mins, 60)
    return f"{hours}ч {rem_min:02d}м"


def format_smil_clock(seconds: float) -> str:
    """Форматирует секунды в стандартный таймкод SMIL / EPUB 3 (HH:MM:SS.mmm)."""
    total_ms = max(0, int(round(seconds * 1000.0)))
    hours, rem_ms = divmod(total_ms, 3_600_000)
    minutes, rem_ms = divmod(rem_ms, 60_000)
    secs = rem_ms / 1000.0
    return f"{hours:02d}:{minutes:02d}:{secs:06.3f}"


# ==============================================================================
# ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ И КОНФИГУРАЦИЯ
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


def sanitize_filename(name: str) -> str:
    return re.sub(r'[\\/:*?"<>|]+', "_", name).strip()


def find_ffmpeg() -> str | None:
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    try:
        import imageio_ffmpeg  # type: ignore
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


def make_comfort_silence_pcm(
    duration_sec: float,
    sample_rate: int = SAMPLE_RATE,
    amp: int = COMFORT_NOISE_AMP,
) -> bytes:
    """Генерирует паузу с микро-шумом (-68 dBFS), чтобы аудиодрайвер и Bluetooth не засыпали."""
    if duration_sec <= 0:
        return b""
    num_samples = max(1, round(duration_sec * sample_rate))
    rng = random.Random(42)
    buf = array.array("h", (rng.randint(-amp, amp) for _ in range(num_samples)))
    return buf.tobytes()


def decode_mp3_to_pcm(ffmpeg_exe: str, mp3_path: Path, sample_rate: int = SAMPLE_RATE) -> bytes:
    """Декодирует MP3 в 16-bit mono PCM и убирает только пустой padding кодека, оставляя 40 мс перед атакой."""
    cmd = [
        ffmpeg_exe,
        "-v", "error",
        "-i", str(mp3_path),
        "-f", "s16le",
        "-acodec", "pcm_s16le",
        "-ac", "1",
        "-ar", str(sample_rate),
        "pipe:1",
    ]
    res = subprocess.run(cmd, capture_output=True, check=True)
    samples = array.array("h")
    samples.frombytes(res.stdout)

    n = len(samples)
    if n == 0:
        return b""

    margin = int(0.04 * sample_rate)  # 40 мс запас до/после речи
    first = 0
    while first < n and samples[first] == 0:
        first += 1
    last = n - 1
    while last > first and samples[last] == 0:
        last -= 1

    start = max(0, first - margin)
    end = min(n, last + 1 + margin)
    return samples[start:end].tobytes()


def parse_template_steps(steps: list[str]) -> list[tuple[str, str | float]]:
    parsed: list[tuple[str, str | float]] = []
    for raw_step in steps:
        token = raw_step.strip()
        if token in VALID_LAYERS:
            parsed.append(("layer", token))
        elif token.lower().startswith("pause:"):
            val_str = token.split(":", 1)[1].strip()
            try:
                sec = float(val_str)
                if sec < 0:
                    raise ValueError
            except ValueError as exc:
                raise ValueError(f"Некорректная длительность паузы в шаблоне: '{raw_step}'") from exc
            parsed.append(("pause", sec))
        else:
            raise ValueError(
                f"Неизвестная команда '{raw_step}' в шаблоне. "
                f"Допустимы: de, ru_lit, ru_nat, pause:<секунды>"
            )
    return parsed


# ==============================================================================
# ЗАГРУЗКА МАНИФЕСТА И ИСХОДНОГО НЕМЕЦКОГО ТЕКСТА
# ==============================================================================
def _read_de_lines_from_source(project_dir: Path, source_file: str, expected_count: int) -> list[str]:
    """Извлекает исходные немецкие фразы (каждая 1-я из тройки) из текстового файла проекта."""
    candidates = [
        project_dir / "text" / source_file,
        project_dir / source_file,
        project_dir / "source.txt",
        get_base_dir() / source_file,
        get_base_dir() / "text.txt",
    ]
    for path in candidates:
        if path.is_file():
            raw_text = path.read_text(encoding="utf-8")
            lines = [line.strip() for line in raw_text.splitlines() if line.strip()]
            if len(lines) >= 3 and len(lines) % 3 == 0:
                de_lines = lines[0::3]
                if len(de_lines) == expected_count:
                    return de_lines
                if len(de_lines) > expected_count:
                    return de_lines[:expected_count]
                return de_lines + [f"Satz {i + 1}" for i in range(len(de_lines), expected_count)]

    return [f"Satz {i + 1}" for i in range(expected_count)]


def load_project_items(project_dir: Path, template_name: str) -> list[dict]:
    """
    Загружает список сборочных единиц из manifest.json и прикрепляет немецкий текст
    для генерации синхронизированного EPUB 3.
    """
    project_name = project_dir.name
    default_single_out = f"{sanitize_filename(project_name)}_{sanitize_filename(template_name)}.mp3"
    manifest_path = project_dir / "manifest.json"

    if manifest_path.exists():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if isinstance(manifest.get("items"), list) and manifest["items"]:
            resolved: list[dict] = []
            for idx, item in enumerate(manifest["items"], start=1):
                out_name = item.get("output_filename") or default_single_out
                source_file = item.get("source_file", f"item_{idx}")
                clips = item.get("clips", [])
                chapter_title = item.get("stem") or Path(source_file).stem or project_name

                if clips and all(isinstance(c, dict) and c.get("de_text") for c in clips):
                    de_lines = [str(c["de_text"]) for c in clips]
                else:
                    de_lines = _read_de_lines_from_source(project_dir, source_file, len(clips))

                resolved.append(
                    {
                        "index": item.get("index", idx),
                        "source_file": source_file,
                        "chapter_title": chapter_title,
                        "output_filename": sanitize_filename(out_name),
                        "sentences_count": len(clips),
                        "clips": clips,
                        "de_lines": de_lines,
                    }
                )
            return resolved

        if "sentences_count" in manifest:
            count = int(manifest["sentences_count"])
            legacy_clips = [
                {
                    "de": f"de_{i:04d}.mp3",
                    "ru_lit": f"ru_lit_{i:04d}.mp3",
                    "ru_nat": f"ru_nat_{i:04d}.mp3",
                }
                for i in range(1, count + 1)
            ]
            de_lines = _read_de_lines_from_source(project_dir, "source.txt", count)
            return [
                {
                    "index": 1,
                    "source_file": "source.txt",
                    "chapter_title": project_name,
                    "output_filename": default_single_out,
                    "sentences_count": count,
                    "clips": legacy_clips,
                    "de_lines": de_lines,
                }
            ]

    raw_dir = project_dir / "raw"
    de_files = sorted(raw_dir.glob("de_*.mp3"))
    if not de_files:
        raise FileNotFoundError(f"В папке {raw_dir} не найдены файлы de_*.mp3")
    count = len(de_files)
    legacy_clips = [
        {
            "de": f"de_{i:04d}.mp3",
            "ru_lit": f"ru_lit_{i:04d}.mp3",
            "ru_nat": f"ru_nat_{i:04d}.mp3",
        }
        for i in range(1, count + 1)
    ]
    de_lines = _read_de_lines_from_source(project_dir, "source.txt", count)
    return [
        {
            "index": 1,
            "source_file": "raw",
            "chapter_title": project_name,
            "output_filename": default_single_out,
            "sentences_count": count,
            "clips": legacy_clips,
            "de_lines": de_lines,
        }
    ]


# ==============================================================================
# РЕНДЕРИНГ АУДИО + РАСЧЁТ ТАЙМКОДОВ ДЛЯ EPUB 3
# ==============================================================================
def strip_mp3_headers_fallback(mp3_bytes: bytes) -> bytes:
    """Fallback без ffmpeg: убирает ID3 и Xing/Info VBR-фреймы при склейке."""
    pos = 0
    n = len(mp3_bytes)
    if n >= 10 and mp3_bytes[:3] == b"ID3":
        tag_size = (
            ((mp3_bytes[6] & 0x7F) << 21)
            | ((mp3_bytes[7] & 0x7F) << 14)
            | ((mp3_bytes[8] & 0x7F) << 7)
            | (mp3_bytes[9] & 0x7F)
        )
        pos = 10 + tag_size
    data = mp3_bytes[pos:]
    if len(data) > 144 and (b"Xing" in data[:144] or b"Info" in data[:144]):
        data = data[144:]
    return data


def _render_clip_sequence(
    raw_dir: Path,
    clips: list[dict[str, str]],
    compiled_steps: list[tuple[str, str | float]],
    output_path: Path,
    ffmpeg_exe: str | None,
    silence_cache: dict[float, bytes],
    lead_in_pcm: bytes,
    progress_cb=None,
) -> tuple[list[tuple[float, float]], float]:
    """
    Собирает один итоговый MP3-файл из списка клипов по шагам шаблона.
    Возвращает: (список (start_sec, end_sec) для каждого предложения, общая_длительность_в_сек).
    """
    spans: list[tuple[float, float]] = []

    if not ffmpeg_exe:
        current_sec = 0.0
        with open(output_path, "wb") as out:
            for idx, clip_map in enumerate(clips, start=1):
                sent_start = current_sec
                for kind, payload in compiled_steps:
                    if kind == "pause":
                        sec = float(payload)
                        if sec > 0:
                            num_frames = max(1, round(sec / (576 / 24000)))
                            out.write((b"\xff\xf3\x64\xc0" + b"\x00" * 140) * num_frames)
                            current_sec += num_frames * (576 / 24000)
                    else:
                        layer_path = raw_dir / clip_map[str(payload)]
                        chunk = strip_mp3_headers_fallback(layer_path.read_bytes())
                        out.write(chunk)
                        current_sec += max(0.2, len(chunk) / 8000.0)
                spans.append((sent_start, current_sec))
                if progress_cb:
                    progress_cb(idx)
        return spans, current_sec

    encode_cmd = [
        ffmpeg_exe,
        "-y",
        "-v", "error",
        "-f", "s16le",
        "-ar", str(SAMPLE_RATE),
        "-ac", "1",
        "-i", "pipe:0",
        "-c:a", "libmp3lame",
        "-b:a", "64k",
        str(output_path),
    ]

    proc = subprocess.Popen(encode_cmd, stdin=subprocess.PIPE)
    assert proc.stdin is not None
    total_samples = 0
    try:
        proc.stdin.write(lead_in_pcm)
        total_samples += len(lead_in_pcm) // 2

        for idx, clip_map in enumerate(clips, start=1):
            sent_start_sec = total_samples / SAMPLE_RATE
            pcm_cache: dict[str, bytes] = {}

            for kind, payload in compiled_steps:
                if kind == "pause":
                    sec = float(payload)
                    if sec not in silence_cache:
                        silence_cache[sec] = make_comfort_silence_pcm(sec)
                    sil_bytes = silence_cache[sec]
                    proc.stdin.write(sil_bytes)
                    total_samples += len(sil_bytes) // 2
                else:
                    layer = str(payload)
                    if layer not in pcm_cache:
                        layer_path = raw_dir / clip_map[layer]
                        pcm_cache[layer] = decode_mp3_to_pcm(ffmpeg_exe, layer_path)
                    pcm_bytes = pcm_cache[layer]
                    proc.stdin.write(pcm_bytes)
                    total_samples += len(pcm_bytes) // 2

            sent_end_sec = total_samples / SAMPLE_RATE
            spans.append((sent_start_sec, sent_end_sec))

            if progress_cb:
                progress_cb(idx)
    finally:
        proc.stdin.close()
        ret = proc.wait()
        if ret != 0:
            raise RuntimeError(f"ffmpeg завершился с ошибкой (код {ret})")

    return spans, total_samples / SAMPLE_RATE


# ==============================================================================
# СБОРКА EPUB 3 (MEDIA OVERLAYS: ТОЛЬКО НЕМЕЦКИЙ ТЕКСТ НА ЭКРАНЕ)
# ==============================================================================
EPUB_STYLESHEET = """\
@charset "UTF-8";

body {
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Georgia, serif;
  line-height: 1.65;
  margin: 1.1em 1.2em;
  padding: 0;
}

h1 {
  font-size: 1.35em;
  line-height: 1.3;
  margin: 0 0 0.9em 0;
  padding-bottom: 0.35em;
  border-bottom: 1px solid #cccccc;
}

p.sentence {
  margin: 0.55em 0;
  padding: 0.25em 0.45em;
  border-radius: 6px;
}

.-epub-media-overlay-active,
.active-sentence {
  background-color: #fff3a8;
  color: #111111;
}

@media (prefers-color-scheme: dark) {
  h1 {
    border-bottom-color: #444444;
  }
  .-epub-media-overlay-active,
  .active-sentence {
    background-color: #3e3512;
    color: #ffffff;
  }
}
"""


def build_epub3_book(
    epub_path: Path,
    book_title: str,
    chapters_data: list[dict],
) -> None:
    """
    Упаковывает собранные MP3 и немецкие тексты в стандартный EPUB 3.0 с Media Overlays.
    На протяжении всего шаблона (переводы + паузы) подсвечивается текущее немецкое предложение.
    """
    book_uuid = f"urn:uuid:{uuid.uuid4()}"
    modified_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    safe_book_title = escape(book_title)

    manifest_entries = [
        '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>',
        '<item id="css" href="style.css" media-type="text/css"/>',
    ]
    spine_entries: list[str] = []
    meta_duration_entries: list[str] = []
    nav_li_entries: list[str] = []

    total_book_duration_sec = 0.0
    generated_files: list[tuple[str, bytes]] = []

    for ch_idx, ch in enumerate(chapters_data, start=1):
        ch_tag = f"ch_{ch_idx:03d}"
        smil_tag = f"smil_{ch_idx:03d}"
        aud_tag = f"aud_{ch_idx:03d}"

        xhtml_rel = f"xhtml/chapter_{ch_idx:03d}.xhtml"
        smil_rel = f"smil/chapter_{ch_idx:03d}.smil"
        audio_rel = f"audio/audio_{ch_idx:03d}.mp3"

        ch_title_escaped = escape(ch["chapter_title"])
        de_lines: list[str] = ch["de_lines"]
        spans: list[tuple[float, float]] = ch["spans"]
        ch_duration = float(ch["duration_sec"])
        total_book_duration_sec += ch_duration

        # 1. XHTML страницы главы (только немецкий текст)
        paragraphs_xml: list[str] = []
        par_xml: list[str] = []

        for s_idx, (de_text, (t_start, t_end)) in enumerate(zip(de_lines, spans), start=1):
            sent_id = f"s{s_idx:04d}"
            par_id = f"par{s_idx:04d}"
            paragraphs_xml.append(
                f'    <p id="{sent_id}" class="sentence">{escape(de_text)}</p>'
            )
            par_xml.append(
                f'      <par id="{par_id}">\n'
                f'        <text src="../{xhtml_rel}#{sent_id}"/>\n'
                f'        <audio src="../{audio_rel}" clipBegin="{format_smil_clock(t_start)}" '
                f'clipEnd="{format_smil_clock(t_end)}"/>\n'
                f'      </par>'
            )

        xhtml_content = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<!DOCTYPE html>\n'
            '<html xmlns="http://www.w3.org/1999/xhtml" '
            'xmlns:epub="http://www.idpf.org/2007/ops" xml:lang="de" lang="de">\n'
            '<head>\n'
            '  <meta charset="UTF-8"/>\n'
            f'  <title>{ch_title_escaped}</title>\n'
            '  <link rel="stylesheet" type="text/css" href="../style.css"/>\n'
            '</head>\n'
            '<body>\n'
            '  <section epub:type="bodymatter chapter">\n'
            f'    <h1>{ch_title_escaped}</h1>\n'
            + "\n".join(paragraphs_xml) + "\n"
            '  </section>\n'
            '</body>\n'
            '</html>\n'
        )

        # 2. SMIL файл синхронизации главы
        smil_content = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<smil xmlns="http://www.w3.org/ns/SMIL" '
            'xmlns:epub="http://www.idpf.org/2007/ops" version="3.0">\n'
            '  <body>\n'
            f'    <seq id="seq_{ch_idx:03d}" epub:textref="../{xhtml_rel}">\n'
            + "\n".join(par_xml) + "\n"
            '    </seq>\n'
            '  </body>\n'
            '</smil>\n'
        )

        generated_files.append((f"OEBPS/{xhtml_rel}", xhtml_content.encode("utf-8")))
        generated_files.append((f"OEBPS/{smil_rel}", smil_content.encode("utf-8")))
        generated_files.append((f"OEBPS/{audio_rel}", Path(ch["mp3_path"]).read_bytes()))

        manifest_entries.append(
            f'<item id="{ch_tag}" href="{xhtml_rel}" media-type="application/xhtml+xml" '
            f'media-overlay="{smil_tag}"/>'
        )
        manifest_entries.append(
            f'<item id="{smil_tag}" href="{smil_rel}" media-type="application/smil+xml"/>'
        )
        manifest_entries.append(
            f'<item id="{aud_tag}" href="{audio_rel}" media-type="audio/mpeg"/>'
        )
        spine_entries.append(f'<itemref idref="{ch_tag}"/>')
        meta_duration_entries.append(
            f'<meta property="media:duration" refines="#{smil_tag}">'
            f'{format_smil_clock(ch_duration)}</meta>'
        )
        nav_li_entries.append(
            f'      <li><a href="{xhtml_rel}">{ch_title_escaped}</a></li>'
        )

    # 3. Оглавление (nav.xhtml)
    nav_content = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<!DOCTYPE html>\n'
        '<html xmlns="http://www.w3.org/1999/xhtml" '
        'xmlns:epub="http://www.idpf.org/2007/ops" xml:lang="de" lang="de">\n'
        '<head>\n'
        '  <meta charset="UTF-8"/>\n'
        f'  <title>{safe_book_title}</title>\n'
        '  <link rel="stylesheet" type="text/css" href="style.css"/>\n'
        '</head>\n'
        '<body>\n'
        '  <nav epub:type="toc" id="toc">\n'
        f'    <h1>{safe_book_title}</h1>\n'
        '    <ol>\n'
        + "\n".join(nav_li_entries) + "\n"
        '    </ol>\n'
        '  </nav>\n'
        '</body>\n'
        '</html>\n'
    )

    # 4. Пакетный документ (content.opf)
    opf_content = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="pub-id">\n'
        '  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">\n'
        f'    <dc:identifier id="pub-id">{book_uuid}</dc:identifier>\n'
        f'    <dc:title>{safe_book_title}</dc:title>\n'
        '    <dc:language>de</dc:language>\n'
        f'    <meta property="dcterms:modified">{modified_iso}</meta>\n'
        '    <meta property="media:active-class">-epub-media-overlay-active</meta>\n'
        f'    <meta property="media:duration">{format_smil_clock(total_book_duration_sec)}</meta>\n'
        '    ' + "\n    ".join(meta_duration_entries) + "\n"
        '  </metadata>\n'
        '  <manifest>\n'
        '    ' + "\n    ".join(manifest_entries) + "\n"
        '  </manifest>\n'
        '  <spine>\n'
        '    ' + "\n    ".join(spine_entries) + "\n"
        '  </spine>\n'
        '</package>\n'
    )

    container_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">\n'
        '  <rootfiles>\n'
        '    <rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>\n'
        '  </rootfiles>\n'
        '</container>\n'
    )

    with zipfile.ZipFile(epub_path, "w") as zf:
        # Первым файлом в EPUB строго обязан идти несжатый mimetype
        zf.writestr("mimetype", b"application/epub+zip", compress_type=zipfile.ZIP_STORED)
        zf.writestr("META-INF/container.xml", container_xml.encode("utf-8"), compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr("OEBPS/content.opf", opf_content.encode("utf-8"), compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr("OEBPS/nav.xhtml", nav_content.encode("utf-8"), compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr("OEBPS/style.css", EPUB_STYLESHEET.encode("utf-8"), compress_type=zipfile.ZIP_DEFLATED)
        for arc_name, data in generated_files:
            zf.writestr(arc_name, data, compress_type=zipfile.ZIP_DEFLATED)


# ==============================================================================
# ОРКЕСТРАЦИЯ СБОРКИ ПРОЕКТА
# ==============================================================================
def assemble_project(
    project_dir: Path,
    template_name: str,
    config: dict,
    build_epub: bool = True,
) -> list[Path]:
    project_dir = Path(project_dir)
    raw_dir = project_dir / "raw"
    if not raw_dir.exists():
        raise FileNotFoundError(f"Не найдена папка с сырьем: {raw_dir}")

    templates = config.get("templates", {})
    if template_name not in templates:
        raise KeyError(
            f"Шаблон '{template_name}' не найден в tts_config.json. "
            f"Доступные шаблоны: {', '.join(templates.keys())}"
        )

    items = load_project_items(project_dir, template_name)
    compiled_steps = parse_template_steps(templates[template_name])
    needed_layers = {str(val) for kind, val in compiled_steps if kind == "layer"}

    # Предварительная проверка наличия всех нужных клипов до начала кодирования
    for item in items:
        for clip_map in item["clips"]:
            for layer in needed_layers:
                clip_name = clip_map.get(layer)
                if not clip_name:
                    raise KeyError(f"В manifest.json отсутствует слой '{layer}' для '{item['source_file']}'")
                f_path = raw_dir / clip_name
                if not f_path.exists():
                    raise FileNotFoundError(f"Не хватает файла сырья: {f_path}")

    ffmpeg_exe = find_ffmpeg()
    if not ffmpeg_exe:
        print(
            "ВНИМАНИЕ: ffmpeg не найден (установите: pip install imageio-ffmpeg). "
            "Использую резервную склейку без перекодирования."
        )

    silence_cache: dict[float, bytes] = {}
    lead_in_pcm = make_comfort_silence_pcm(INITIAL_LEAD_IN_SEC)
    generated_files: list[Path] = []
    chapters_for_epub: list[dict] = []

    total_files = len(items)
    total_sentences = sum(int(it["sentences_count"]) for it in items)
    done_sentences_before_file = 0
    start_time = time.monotonic()

    print(
        f"\nСборка проекта '{project_dir.name}' по шаблону '{template_name}' "
        f"({total_files} файл(ов), {total_sentences} предл.):"
    )

    for file_idx, item in enumerate(items, start=1):
        output_path = project_dir / item["output_filename"]
        item_sent_count = int(item["sentences_count"])

        def on_sentence_done(sent_in_file: int) -> None:
            global_done = done_sentences_before_file + sent_in_file
            pct = int(global_done * 100 / max(1, total_sentences))
            bar_len = 20
            filled = int(bar_len * global_done / max(1, total_sentences))
            bar = "█" * filled + "░" * (bar_len - filled)

            elapsed = time.monotonic() - start_time
            if global_done >= 2 and elapsed >= 0.4:
                rate = global_done / elapsed
                eta_str = f"~{format_eta((total_sentences - global_done) / rate)}"
            else:
                eta_str = "расчёт..."

            print_progress_line(
                f"  [{bar}] {pct:3d}% | Файл {file_idx}/{total_files} | "
                f"Предл. {global_done}/{total_sentences} | "
                f"Прошло: {format_eta(elapsed)} | Осталось: {eta_str}"
            )

        on_sentence_done(0)

        spans, duration_sec = _render_clip_sequence(
            raw_dir=raw_dir,
            clips=item["clips"],
            compiled_steps=compiled_steps,
            output_path=output_path,
            ffmpeg_exe=ffmpeg_exe,
            silence_cache=silence_cache,
            lead_in_pcm=lead_in_pcm,
            progress_cb=on_sentence_done,
        )

        done_sentences_before_file += item_sent_count
        generated_files.append(output_path)

        chapters_for_epub.append(
            {
                "chapter_title": item["chapter_title"],
                "mp3_path": output_path,
                "de_lines": item["de_lines"],
                "spans": spans,
                "duration_sec": duration_sec,
            }
        )

    total_elapsed = time.monotonic() - start_time
    print_progress_line(
        f"  [████████████████████] 100% | Аудио готово ({total_sentences} предл.) "
        f"за {format_eta(total_elapsed)}",
        final=True,
    )

    for mp3_path in generated_files:
        size_mb = mp3_path.stat().st_size / (1024 * 1024)
        print(f"  -> MP3:  {mp3_path.name} ({size_mb:.2f} МБ)")

    if build_epub:
        print_progress_line("  Упаковка EPUB 3 (Media Overlays)...")
        epub_name = f"{sanitize_filename(project_dir.name)}_{sanitize_filename(template_name)}.epub"
        epub_path = project_dir / epub_name
        book_title = f"{project_dir.name} ({template_name})"
        build_epub3_book(epub_path, book_title, chapters_for_epub)
        epub_mb = epub_path.stat().st_size / (1024 * 1024)
        print_progress_line(f"  -> EPUB: {epub_path.name} ({epub_mb:.2f} МБ)", final=True)
        generated_files.append(epub_path)

    return generated_files


# ==============================================================================
# ИНТЕРАКТИВНОЕ МЕНЮ И ТОЧКА ВХОДА
# ==============================================================================
def discover_projects(config: dict) -> dict[str, tuple[Path, str]]:
    default_tpl = config.get("default_template", "learn as a kid")
    found: dict[str, tuple[Path, str]] = {}

    for name, entry in config.get("projects", {}).items():
        if isinstance(entry, dict):
            p_path = Path(entry.get("path", ""))
            p_tpl = entry.get("template", default_tpl)
        else:
            raw_root = Path(config.get("raw_root") or (Path.home() / "Downloads" / "TTS_Projects"))
            p_path = raw_root / name
            p_tpl = str(entry) if entry else default_tpl
        if p_path.exists():
            found[name] = (p_path, p_tpl)

    raw_root = Path(config.get("raw_root") or (Path.home() / "Downloads" / "TTS_Projects"))
    if raw_root.exists():
        for sub in sorted(raw_root.iterdir()):
            if sub.is_dir() and (sub / "raw").exists() and sub.name not in found:
                found[sub.name] = (sub, default_tpl)

    return found


def interactive_menu(config: dict, build_epub: bool = True) -> None:
    projects = discover_projects(config)
    if not projects:
        print("Проекты с сырьем пока не найдены. Сначала запустите synthesize.py.")
        return

    templates = list(config.get("templates", {}).keys())
    default_tpl = config.get("default_template", templates[0])

    proj_list = list(projects.items())
    print("\nДоступные проекты:")
    if config.get("projects"):
        print("  0. Собрать ВСЕ проекты из tts_config.json по их шаблонам")
    for i, (name, (path, tpl)) in enumerate(proj_list, 1):
        print(f"  {i}. {name} (шаблон в конфиге: {tpl}) -> {path}")

    choice = input("\nВыберите номер проекта [1]: ").strip() or "1"

    if choice == "0" and config.get("projects"):
        for name, entry in config["projects"].items():
            if isinstance(entry, dict):
                p_path = Path(entry["path"])
                p_tpl = entry.get("template", default_tpl)
            else:
                p_path = Path(config["raw_root"]) / name
                p_tpl = entry or default_tpl
            assemble_project(p_path, p_tpl, config, build_epub=build_epub)
        return

    idx = int(choice) - 1
    if not (0 <= idx < len(proj_list)):
        raise ValueError("Неверный номер проекта.")

    proj_name, (proj_path, proj_default_tpl) = proj_list[idx]

    print("\nДоступные шаблоны:")
    for i, tpl_name in enumerate(templates, 1):
        mark = " (по умолчанию)" if tpl_name == proj_default_tpl else ""
        print(f"  {i}. {tpl_name}{mark}")

    tpl_choice = input(f"\nВыберите номер шаблона [{proj_default_tpl}]: ").strip()
    if not tpl_choice:
        selected_tpl = proj_default_tpl
    elif tpl_choice.isdigit() and 1 <= int(tpl_choice) <= len(templates):
        selected_tpl = templates[int(tpl_choice) - 1]
    elif tpl_choice in templates:
        selected_tpl = tpl_choice
    else:
        raise ValueError("Неверный выбор шаблона.")

    assemble_project(proj_path, selected_tpl, config, build_epub=build_epub)


def main():
    base_dir = get_base_dir()
    config = load_or_create_config(base_dir / "tts_config.json")

    parser = argparse.ArgumentParser(
        description="Сборка итоговых MP3 и EPUB 3 (Media Overlays) из сырья по шаблонам tts_config.json."
    )
    parser.add_argument("-p", "--project", help="Имя проекта или полный путь к папке проекта")
    parser.add_argument("-t", "--template", help="Название шаблона из tts_config.json")
    parser.add_argument("--all", action="store_true", help="Собрать все проекты из секции projects в конфиге")
    parser.add_argument("--no-epub", action="store_true", help="Собрать только MP3 без генерации EPUB 3")
    args = parser.parse_args()

    default_tpl = config.get("default_template", "learn as a kid")
    build_epub = not args.no_epub

    if args.all:
        projects_cfg = config.get("projects", {})
        if not projects_cfg:
            print("В tts_config.json секция 'projects' пуста.")
            return
        for name, entry in projects_cfg.items():
            if isinstance(entry, dict):
                p_path = Path(entry["path"])
                p_tpl = args.template or entry.get("template", default_tpl)
            else:
                p_path = Path(config["raw_root"]) / name
                p_tpl = args.template or entry or default_tpl
            assemble_project(p_path, p_tpl, config, build_epub=build_epub)
        return

    if args.project:
        cand = Path(args.project)
        if cand.exists():
            proj_path = cand
            proj_name = cand.name
        else:
            projects = discover_projects(config)
            if args.project not in projects:
                raise FileNotFoundError(f"Проект '{args.project}' не найден.")
            proj_path, _ = projects[args.project]
            proj_name = args.project

        proj_entry = config.get("projects", {}).get(proj_name)
        proj_tpl = proj_entry.get("template") if isinstance(proj_entry, dict) else proj_entry
        target_tpl = args.template or proj_tpl or default_tpl
        assemble_project(proj_path, target_tpl, config, build_epub=build_epub)
        return

    interactive_menu(config, build_epub=build_epub)


if __name__ == "__main__":
    main()