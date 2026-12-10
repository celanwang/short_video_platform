"""Draw portable, silent camping clips as repeatable H.264 fixtures."""

from functools import lru_cache
from pathlib import Path
import subprocess
from tempfile import NamedTemporaryFile

from imageio_ffmpeg import get_ffmpeg_exe
from PIL import Image, ImageDraw, ImageFont

from .catalog import VIDEOS, media_dir

WIDTH, HEIGHT, FPS = 360, 640, 15
PALETTES = {
    "A": ("#233c33", "#567b63", "#efbd68", "RAIN SHELTER"),
    "B": ("#292b24", "#626045", "#f1ba85", "TRAIL KIT"),
    "C": ("#24383c", "#497079", "#a3dbc5", "TARP COMPARISON"),
    "D": ("#352c27", "#755643", "#ffbe80", "STAKE CLOSE-UP"),
    "R": ("#293043", "#53577a", "#f4ca82", "GUYLINE TENSION"),
}


@lru_cache
def font(size):
    return ImageFont.load_default(size=size)


def text(draw, xy, value, size, color="#fff5df"):
    draw.text(xy, value, font=font(size), fill=color)


def tarp(draw, x, y, width, color, left_rise=53):
    mid = x + width // 2
    end = x + width
    draw.line([(x + 9, y + 9), (x - 11, y + 37)], "#f3dcab", width=2)
    draw.line([(end - 9, y + 9), (end + 11, y + 37)], "#f3dcab", width=2)
    draw.line([(mid, y - left_rise), (mid, y + 23)], "#ead7a4", width=5)
    draw.polygon([(x, y + 12), (mid, y - left_rise), (end, y + 12)], fill=color)
    draw.polygon([(mid, y - left_rise), (mid + 23, y + 12), (end, y + 12)], fill="#c68a48")


def draw_shelter(draw, frame, accent, action_start_ms):
    time_ms = frame * 1000 / FPS
    rise = max(0, min(46, int((time_ms - action_start_ms) * 46 / 1500)))
    tarp(draw, 54, 333, 252, accent, 14 + rise)
    for index in range(34):
        x = (index * 67 + frame * 2) % WIDTH
        y = 164 + (index * 31 + frame * 9) % 251
        draw.line([(x, y), (x - 5, y + 11)], "#b1c8b6", width=1)
    return ("Read the wind and pick a high spot" if time_ms < 18_000 else
            "Lay out the ridge line and corners" if time_ms < action_start_ms else
            "Raise the rain tarp first" if time_ms < 48_000 else
            "Tension the corners and check runoff")


def draw_kit(draw, frame, accent):
    lift = (frame // 4) % 16
    y = 234 - min(lift, 16 - lift)
    draw.ellipse((72, 211, 288, 429), outline=accent, width=2)
    draw.rounded_rectangle((107, y + 20, 253, y + 177), 33, fill="#aa6c4b")
    draw.rounded_rectangle((117, y + 12, 243, y + 145), 26, fill=accent)
    draw.rounded_rectangle((133, y + 99, 227, y + 162), 10, fill="#483729")
    for x in (143, 208):
        draw.line((x, y + 28, x, y + 112), fill="#6f4d3b", width=8)
    draw.rounded_rectangle((151, y - 5, 209, y + 24), 10, outline=accent, width=5)
    return "Pack the tarp, stakes and line"


def draw_comparison(draw, frame, accent):
    draw.line((180, 229, 180, 393), fill="#769898", width=2)
    tarp(draw, 28, 330, 121, accent, 69)
    tarp(draw, 212, 330, 121, "#efbd68", 33)
    slide = (frame * 4) % 24
    draw.line((82 - slide, 297 + slide // 2, 78 - slide, 302 + slide // 2), accent, 3)
    text(draw, (39, 377), "HIGH RIDGE", 16)
    text(draw, (227, 377), "LOW PITCH", 16)
    return "Compare clearance and rain runoff"


def draw_stake(draw, frame, accent):
    phase = frame % 60
    depth = 13 if phase >= 28 else 0
    draw.ellipse((45, 323, 328, 428), fill="#a67e5c")
    draw.line((57, 279, 166, 322 + depth), fill="#f3dcab", width=5)
    draw.line((160, 295 + depth, 217, 394 + depth), fill="#372c27", width=15)
    draw.line((151, 303 + depth, 174, 290 + depth), fill=accent, width=9)
    lift = abs(phase - 28)
    y = 277 - lift * 2
    draw.line((188, y, 281, y - 44), fill="#bf8964", width=13)
    draw.rounded_rectangle((149, y - 21, 208, y + 9), 5, fill=accent)
    return "Angle the stake away from the tarp"


def draw_guyline(draw, frame, accent):
    fraction = max(0, min(1, (frame / FPS - 4) / 10))
    tarp(draw, 35, 320, 122, "#a88cc3", 67)
    draw.line((282, 327, 300, 392), "#bd9179", width=11)
    buckle = (210 + 45 * fraction, 360 - 44 * fraction)
    draw.line([(123, 296), buckle, (285, 331)], fill="#f3dcab", width=5)
    x, y = buckle
    draw.rounded_rectangle((x - 13, y - 9, x + 13, y + 9), 4, outline=accent, width=4)
    draw.line(((x, y + 9), (x - 22 - 17 * fraction, y + 33)), fill=accent, width=3)
    return "Pull the line through the sliding buckle"


def make_frame(video_id, frame, count, action_start_ms, heading=None):
    background, forest, accent, title = PALETTES[video_id]
    image = Image.new("RGB", (WIDTH, HEIGHT), background)
    draw = ImageDraw.Draw(image)
    draw.rectangle((19, 146, 341, 468), outline=forest, width=2)
    draw.ellipse((238, 175, 304, 241), fill=forest)
    draw.polygon([(21, 333), (104, 219), (190, 347), (255, 265), (339, 341),
                  (339, 465), (21, 465)], fill=forest)
    for x, y in ((33, 383), (303, 397), (76, 442), (257, 453)):
        draw.line((x, y, x + 29, y), fill=background, width=2)
    if video_id == "A":
        caption = draw_shelter(draw, frame, accent, action_start_ms)
    else:
        caption = SCENES[video_id](draw, frame, accent)
    text(draw, (21, 32), f"FIELD NOTES  /  {video_id}", 17, accent)
    text(draw, (21, 65), heading or title, 28)
    text(draw, (21, 485), caption, 19)
    text(draw, (21, 547), f"00:{frame // FPS:02}", 35)
    draw.rectangle((21, 600, 339, 604), fill=forest)
    draw.rectangle((21, 600, 21 + 318 * (frame + 1) // count, 604), fill=accent)
    return image


SCENES = {"B": draw_kit, "C": draw_comparison, "D": draw_stake, "R": draw_guyline}


def generate_video(video_id, media_key, duration_ms, *, action_start_ms=35_000, heading=None):
    output = media_dir()
    output.mkdir(parents=True, exist_ok=True)
    target = output / media_key
    if target.exists():
        return
    frame_count = duration_ms * FPS // 1000
    with NamedTemporaryFile(dir=output, suffix=".mp4", delete=False) as temporary:
        staging = Path(temporary.name)
    try:
        with subprocess.Popen(
            [get_ffmpeg_exe(), "-y", "-loglevel", "error", "-f", "rawvideo",
             "-pix_fmt", "rgb24", "-s", f"{WIDTH}x{HEIGHT}", "-r", str(FPS),
             "-i", "-", "-c:v", "libx264", "-threads", "2", "-pix_fmt", "yuv420p",
             "-preset", "fast", "-crf", "24", "-movflags", "+faststart", str(staging)],
            stdin=subprocess.PIPE,
        ) as ffmpeg:
            for frame in range(frame_count):
                image = make_frame(video_id, frame, frame_count, action_start_ms, heading)
                ffmpeg.stdin.write(image.tobytes())
            ffmpeg.stdin.close()
            if ffmpeg.wait():
                raise RuntimeError(f"FFmpeg could not generate {media_key}")
        staging.replace(target)
    finally:
        staging.unlink(missing_ok=True)


def generate_media():
    for video_id, _, media_key, duration, _ in VIDEOS:
        generate_video(video_id, media_key, duration)
