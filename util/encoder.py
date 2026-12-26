import platform
import subprocess
from util.helper import preset_for

TEST_SETTINGS = "testsrc2=size=400x300:rate=1:duration=1"

codec_aliases = {
    "cuda": "nvenc"
}
def get_gpus_ffmpeg():
    cmd = ["ffmpeg", "-hide_banner", "-hwaccels"]
    result = subprocess.run(cmd, capture_output=True, text=True)
    str_lines = result.stdout
    lines = str_lines.split("\n")
    lines = [line for line in lines if line.strip()]
    lines.pop(0)
    return lines

def get_hw_encoders():
    cmd = ["ffmpeg", "-hide_banner", "-encoders"]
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

def _test(encoder: str):
    def ext_for(encoder):
        ext_map = {"h264": "h264", "hevc": "hevc", "av1": "ivf", "vp9": "webm", "vp8": "webm", "mpeg4": "m4v"}
        for codec, ext in ext_map.items():
            if encoder.startswith(codec):
                return ext
        return "mkv"

    def hw_setup(encoder):
        if "vaapi" in encoder:
            if platform.system() == "Windows":
                return None
            return (["-init_hw_device", "vaapi=hw:/dev/dri/renderD128", "-filter_hw_device", "hw"],
                    ["-vf", "format=nv12,hwupload"])
        if "qsv" in encoder:
            return (["-init_hw_device", "qsv=hw", "-filter_hw_device", "hw"],
                    ["-vf", "format=nv12,hwupload"])
        if "d3d12va" in encoder:
            return (["-init_hw_device", "d3d12va=hw"], ["-vf", "format=nv12,hwupload"])
        if "vulkan" in encoder:
            return (["-init_hw_device", "vulkan=hw"], ["-vf", "format=nv12,hwupload"])
        return ([], [])
    setup = hw_setup(encoder)
    if setup is None:
        return False
    dev_args, vf_args = setup
    src = TEST_SETTINGS
    cmd = ["ffmpeg", "-hide_banner", "-y", *dev_args,
           "-f", "lavfi", "-i", src, *vf_args,
           "-c:v", encoder, *preset_for(encoder), "-b:v", "8M",
           "-f", "null", "-"]
    enc = subprocess.run(cmd, capture_output=True, text=True)
    return enc.returncode == 0


def get_available_encoders():
    aenc = []
    try:
        encoders = get_hw_encoders()
        for encoder in encoders:
            if _test(encoder):
                aenc.append(encoder)
    except FileNotFoundError as e:
        print("Not found:", e.filename)
    return aenc