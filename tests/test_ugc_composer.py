import struct
import subprocess
import wave

import pytest
from PIL import Image

from app.models.ugc_schema import DedupRecipe, UGCTaskRequest
from app.services.ugc.clip_composer import (
    display_ratio,
    mix,
    normalize_clip_to_portrait,
)
from app.services.ugc.media import ffmpeg, ffprobe
from app.services.ugc.tts_align import VoiceTrack


def test_nonportrait_recording_keeps_an_undistorted_center(tmp_path):
    source = tmp_path / "my 'screen', [take 2].mkv"
    ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "color=black:s=320x180:r=24,drawbox=140:70:40:40:color=white:t=fill",
        "-frames:v",
        "2",
        source,
    )
    out = normalize_clip_to_portrait(source, tmp_path / "part.mp4", 9, 1.2)
    stream = ffprobe("-show_streams", out)["streams"][0]
    assert stream["nb_frames"] == "9" and stream["avg_frame_rate"] == "30/1"
    assert stream["sample_aspect_ratio"] == "1:1"
    frame = tmp_path / "check.png"
    ffmpeg("-i", out, "-frames:v", "1", frame)
    with Image.open(frame) as image:
        # The source's 40x40 marker scales by 1040/320 on both axes.
        bright = image.convert("L").point(lambda value: 255 if value >= 128 else 0)
        x1, y1, x2, y2 = bright.getbbox()
        assert abs(x2 - x1 - 130) <= 2 and abs(y2 - y1 - 130) <= 2
        assert abs(x1 + x2 - 1080) <= 4 and abs(y1 + y2 - 1920) <= 4


def test_rotation_and_nonsquare_pixels_are_applied_once(tmp_path):
    src, rotated = tmp_path / "src.mp4", tmp_path / "rotated.mov"
    ffmpeg("-f", "lavfi", "-i", "color=s=160x180:r=10,setsar=2", "-frames:v", "1", src)
    ffmpeg("-display_rotation", "90", "-i", src, "-c", "copy", rotated)
    assert display_ratio(rotated) == 9 / 16
    out = normalize_clip_to_portrait(rotated, tmp_path / "part.mp4", 6)
    assert display_ratio(out) == 9 / 16
    assert ffprobe("-show_streams", out)["streams"][0]["nb_frames"] == "6"


def test_reject_playlist_disguised_as_a_movie(tmp_path):
    disguised = tmp_path / "recording.mp4"
    disguised.write_text("ffconcat version 1.0\nfile hidden.mp4\n")
    with pytest.raises(subprocess.CalledProcessError) as failure:
        display_ratio(disguised)
    assert "whitelist" in failure.value.stderr


def test_music_loops_and_fades_without_changing_voice_length(tmp_path):
    bgm, silent, video = (
        tmp_path / "music.wav",
        tmp_path / "voice.mp3",
        tmp_path / "clip.mp4",
    )
    ffmpeg("-f", "lavfi", "-i", "sine=frequency=500:duration=0.1", bgm)
    ffmpeg("-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo", "-t", "1", silent)
    ffmpeg("-f", "lavfi", "-i", "color=s=1080x1920:r=30:d=0.5", video)
    voice = VoiceTrack(silent, 380, 500, 500, [])
    recipe = DedupRecipe(
        variant_index=1,
        tts_rate_multiplier=1.0,
        hook_motion_direction="pan_left",
        crop_offset_pct=0.015,
        brightness_delta=0,
        contrast_delta=1,
        product_speed=1.15,
        unique_seed="test",
        bgm_file=str(bgm),
    )
    request = UGCTaskRequest(
        product_name="Scan",
        pain_point="missing files",
        product_clips=[str(video)],
        bgm_volume=0.3,
        subtitle_enabled=False,
        dry_run=True,
    )
    out = mix(video, video, voice, recipe, request, None, tmp_path / "out.mp4")
    streams = ffprobe("-show_streams", out)["streams"]
    assert streams[0]["nb_frames"] == "30" and float(streams[1]["duration"]) == 1.0
    pcm = tmp_path / "check.wav"
    ffmpeg("-i", out, "-vn", "-ac", "1", "-c:a", "pcm_s16le", pcm)
    with wave.open(str(pcm)) as audio:

        def peak(time):
            audio.setpos(round(time * 44100))
            return max(
                abs(v) for (v,) in struct.iter_unpack("<h", audio.readframes(440))
            )

        normal = peak(0.4)
        assert normal > 500
        assert 0.35 * normal < peak(0.75) < 0.65 * normal
        assert peak(0.97) < 0.1 * normal
