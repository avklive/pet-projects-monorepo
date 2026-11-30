import argparse
import array
import json
from pathlib import Path
import random
import re
import shutil
import subprocess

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


def make_comfort_silence_pcm(duration_sec: float, sample_rate: int = SAMPLE_RATE, amp: int = COMFORT_NOISE_AMP) -> bytes:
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


def load_project_items(project_dir: Path, template_name: str) -> list[dict]:
    """
    Загружает список сборочных единиц из manifest.json:
    - Новый формат ('items'): поддерживает как multi_file (<stem>_<project>.mp3),
      так и single_file (<project>_<template>.mp3).
    - Старый формат (без 'items'): обратная совместимость с de_0001.mp3.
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
                clips = item.get("clips", [])
                resolved.append(
                    {
                        "index": item.get("index", idx),
                        "source_file": item.get("source_file", f"item_{idx}"),
                        "output_filename": sanitize_filename(out_name),
                        "sentences_count": len(clips),
                        "clips": clips,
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
            return [
                {
                    "index": 1,
                    "source_file": "source.txt",
                    "output_filename": default_single_out,
                    "sentences_count": count,
                    "clips": legacy_clips,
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
    return [
        {
            "index": 1,
            "source_file": "raw",
            "output_filename": default_single_out,
            "sentences_count": count,
            "clips": legacy_clips,
        }
    ]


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
) -> None:
    """Собирает один итоговый MP3-файл из списка клипов по шагам шаблона."""
    if not ffmpeg_exe:
        with open(output_path, "wb") as out:
            for clip_map in clips:
                for kind, payload in compiled_steps:
                    if kind == "pause":
                        sec = float(payload)
                        if sec > 0:
                            num_frames = max(1, round(sec / (576 / 24000)))
                            out.write((b"\xff\xf3\x64\xc0" + b"\x00" * 140) * num_frames)
                    else:
                        layer_path = raw_dir / clip_map[str(payload)]
                        out.write(strip_mp3_headers_fallback(layer_path.read_bytes()))
        return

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
    try:
        proc.stdin.write(lead_in_pcm)
        for clip_map in clips:
            pcm_cache: dict[str, bytes] = {}
            for kind, payload in compiled_steps:
                if kind == "pause":
                    sec = float(payload)
                    if sec not in silence_cache:
                        silence_cache[sec] = make_comfort_silence_pcm(sec)
                    proc.stdin.write(silence_cache[sec])
                else:
                    layer = str(payload)
                    if layer not in pcm_cache:
                        layer_path = raw_dir / clip_map[layer]
                        pcm_cache[layer] = decode_mp3_to_pcm(ffmpeg_exe, layer_path)
                    proc.stdin.write(pcm_cache[layer])
    finally:
        proc.stdin.close()
        ret = proc.wait()
        if ret != 0:
            raise RuntimeError(f"ffmpeg завершился с ошибкой (код {ret})")


def assemble_project(project_dir: Path, template_name: str, config: dict) -> list[Path]:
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

    print(f"\nСборка проекта '{project_dir.name}' по шаблону '{template_name}' ({len(items)} файл(ов)):")
    for item in items:
        output_path = project_dir / item["output_filename"]
        _render_clip_sequence(
            raw_dir=raw_dir,
            clips=item["clips"],
            compiled_steps=compiled_steps,
            output_path=output_path,
            ffmpeg_exe=ffmpeg_exe,
            silence_cache=silence_cache,
            lead_in_pcm=lead_in_pcm,
        )
        size_mb = output_path.stat().st_size / (1024 * 1024)
        print(f"  -> {output_path.name} ({item['sentences_count']} предл., {size_mb:.2f} МБ)")
        generated_files.append(output_path)

    return generated_files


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


def interactive_menu(config: dict) -> None:
    projects = discover_projects(config)
    if not projects:
        print("Проекты с сырьем пока не найдены. Сначала запустите synthesize local.py.")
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
            assemble_project(p_path, p_tpl, config)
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

    assemble_project(proj_path, selected_tpl, config)


def main():
    base_dir = get_base_dir()
    config = load_or_create_config(base_dir / "tts_config.json")

    parser = argparse.ArgumentParser(description="Сборка итоговых MP3 из сырья по шаблонам tts_config.json.")
    parser.add_argument("-p", "--project", help="Имя проекта или полный путь к папке проекта")
    parser.add_argument("-t", "--template", help="Название шаблона из tts_config.json")
    parser.add_argument("--all", action="store_true", help="Собрать все проекты из секции projects в конфиге")
    args = parser.parse_args()

    default_tpl = config.get("default_template", "learn as a kid")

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
            assemble_project(p_path, p_tpl, config)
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
        assemble_project(proj_path, target_tpl, config)
        return

    interactive_menu(config)


if __name__ == "__main__":
    main()