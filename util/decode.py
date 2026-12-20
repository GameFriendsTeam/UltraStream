import platform
import subprocess
import tempfile
from pathlib import Path

TEST_SETTINGS = "testsrc2=size=400x300:rate=1:duration=1"

codec_aliases = {
    "cuda": "cuvid"
}
def get_gpus_ffmpeg():
    cmd = ["ffmpeg", "-hide_banner", "-hwaccels"]
    result = subprocess.run(cmd, capture_output=True, text=True)
    str_lines = result.stdout
    lines = str_lines.split("\n")
    lines = [line for line in lines if line.strip()]
    lines.pop(0)
    return lines

def get_hw_decoders():
    cmd = ["ffmpeg", "-hide_banner", "-decoders"]
    result = subprocess.run(cmd, capture_output=True, text=True)
    str_lines = result.stdout
    lines = str_lines.split("\n")
    lines = [line.lstrip(" ") for line in lines]

    gpus = get_gpus_ffmpeg()
    codecs_of_gpus = []
    for gpu in gpus:
        codecs_of_gpus.append(codec_aliases.get(gpu, gpu))

    encoders = []
    for line in lines:
        line = line.lower()
        for codec in codecs_of_gpus:
            if line.find(codec) >= 0:
                encoders.append(line)
    encoders = [line.split("  ") for line in encoders]
    encoders0 = []
    for slines in encoders:
        encoders0.append([sline for sline in slines if sline.strip()])
    encoders1 = []
    for slines in encoders0:
        encoders1.append([line.lstrip(" ") for line in slines])
    encoders = [line[0] for line in encoders1]
    encoders = [line.split(" ") for line in encoders]
    encoders = [line[1] for line in encoders]

    return encoders

def _test(decoder: str) -> bool:
    def ext_for(name):
        ext_map = {"h264": "h264", "hevc": "hevc", "av1": "ivf", "vp9": "webm",
                   "vp8": "webm", "mjpeg": "mjpeg", "mpeg2": "mpeg2video"}
        for codec, ext in ext_map.items():
            if name.startswith(codec):
                return ext
        return None

    def sw_encoder_for(name):
        sw_map = {"h264": "libx264", "hevc": "libx265", "av1": "libaom-av1",
                  "vp9": "libvpx-vp9", "vp8": "libvpx", "mjpeg": "mjpeg", "mpeg2": "mpeg2video"}
        for codec, enc in sw_map.items():
            if name.startswith(codec):
                return enc
        return None

    def hw_setup(name):
        if "vaapi" in name:
            if platform.system() == "Windows":
                return None
            return ["-init_hw_device", "vaapi=hw:/dev/dri/renderD128", "-filter_hw_device", "hw"]
        if "qsv" in name:
            return ["-init_hw_device", "qsv=hw", "-filter_hw_device", "hw"]
        if "cuvid" in name:
            return []
        return []
    tmp = Path(tempfile.gettempdir())
    ext = ext_for(decoder)
    sw_enc = sw_encoder_for(decoder)
    if ext is None or sw_enc is None:
        return False  # unknown codec family, nothing to build a sample with

    sample = tmp / f"_hwdec_sample.{ext}"
    enc = subprocess.run(["ffmpeg", "-hide_banner", "-y", "-f", "lavfi",
                           "-i", TEST_SETTINGS,
                           "-c:v", sw_enc, "-frames:v", "10",
                           "-f", ext, str(sample)], capture_output=True, text=True)
    if enc.returncode != 0:
        sample.unlink(missing_ok=True)
        return False  # sample build failed, not the hw decoder's fault, can't test it either

    dev_args = hw_setup(decoder)
    if dev_args is None:
        sample.unlink(missing_ok=True)
        return False

    dec = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                           *dev_args, "-c:v", decoder, "-i", str(sample),
                           "-f", "null", "-"], capture_output=True, text=True)
    sample.unlink(missing_ok=True)
    return dec.returncode == 0


def get_available_decoders():
    encoders = get_hw_decoders()
    aenc = []
    for encoder in encoders:
        if _test(encoder):
            aenc.append(encoder)
    return aenc