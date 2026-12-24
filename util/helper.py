import random
import importlib.util
import inspect
from collections.abc import Callable
from pathlib import Path


def preset_for(encoder, default: list = []) -> list:
    if "nvenc" in encoder: return ["-preset", "p4"]
    if "qsv" in encoder:   return ["-preset", "medium"]
    if "amf" in encoder:   return ["-quality", "balanced"]
    return default


def energy_effective(encoders: list[str], decoders: list[str]) -> tuple[list[str], list[str]]:
    effective_encoders = []
    for encoder in encoders:
        if "qsv" in encoder:
            effective_encoders.append(encoder)
        elif "amf" in encoder:
            effective_encoders.append(encoder)
    effective_decoders = []
    for decoder in decoders:
        if "qsv" in decoder:
            effective_decoders.append(decoder)
        elif "amf" in decoder:
            effective_decoders.append(decoder)

    return effective_encoders, effective_decoders

def add_suffix_to_filename(filename: str, suffix: str):
    parts = filename.split(".")
    parts[-2] += suffix
    return ".".join(parts)


def get_aspect_ratio(width: int, height: int) -> str:
    if width == height:
        return 'square'
    elif height > width:
        return 'vertical'
    else:
        return 'horizontal'


def calculate_resolution_for_format(height: int, aspect_ratio: str) -> tuple[int, int]:
    if aspect_ratio == 'vertical':
        width = int(height * 9 / 16)
    elif aspect_ratio == 'square':
        width = height
    else:
        width = int(height * 16 / 9)
    # Выравниваем до чётного (требование большинства кодеков)
    width = width if width % 2 == 0 else width + 1
    height = height if height % 2 == 0 else height + 1
    return (width, height)

def get_bitrate(height: int, width: int, fps: int, bpp: float):
    return height * width * fps * bpp

def chance(numberator: int, denominator: int) -> bool:
    return random.randint(1, denominator) <= numberator

def get_top_level_functions(py_file: str | Path) -> dict[str, Callable]:
    path = Path(py_file).resolve()
    spec = importlib.util.spec_from_file_location(path.stem, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Не удалось загрузить модуль из {path}")

    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    funcs = {
        obj.__name__: obj
        for obj in vars(module).values()
        if inspect.isfunction(obj) and obj.__module__ == module.__name__
    }
    return funcs
