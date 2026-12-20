def preset_for(encoder):
    if "nvenc" in encoder: return ["-preset", "p4"]
    if "qsv" in encoder:   return ["-preset", "medium"]
    if "amf" in encoder:   return ["-quality", "balanced"]
    return []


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