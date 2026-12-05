"""One-click board master assembly & Jianying Pro / CapCut draft exporter.

Collects all completed raw video shot nodes on a board in story order,
normalises each shot at native 1.0x frame rate (no static-frame tpad clones,
no slow-motion), boosts speech by +4 dB with limiter, mixes instrumental BGM
from 0.0s with sidechain ducking, emits zero subtitles, writes a Jianying Pro
draft folder, and updates/creates the rightmost Master Video node on the board.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from sqlmodel import select

from flowboard import config
from flowboard.db import get_session
from flowboard.db.models import Board, Edge, Node
from flowboard.services import media as media_service
from flowboard.services.dry_run_media import resolve_ffmpeg
from flowboard.short_id import generate_unique_short_id
from flowboard.timestamps import utc_now_iso

logger = logging.getLogger(__name__)

_DEFAULT_BGM_CANDIDATES: tuple[Path, ...] = (
    Path.home() / "Desktop" / "短剧" / "BGM_FlowMusic" / "Classic_BGM.mp3",
    Path.home() / "studio-workspace" / "scripts" / "audio_assets" / "BGM.mp3",
    Path.home() / "flowboard" / "sample_FireCatKnight_EP01" / "FireCatKnight_EP01_BGM_epic_fairy_tale.mp3",
    Path.home() / "Documents" / "情感视频" / "BGM.mp3",
)

_DEFAULT_JIANYING_ROOT = (
    Path.home() / "Movies" / "JianyingPro" / "User Data" / "Projects" / "com.lveditor.draft"
)

_JIANYING_NEW_VERSION = "143.0.0"

_EMPTY_MATERIALS_KEYS: tuple[str, ...] = (
    "ai_translates",
    "audio_balances",
    "audio_effects",
    "audio_fades",
    "audio_pannings",
    "audio_pitch_shifts",
    "audio_track_indexes",
    "audios",
    "beats",
    "canvases",
    "chromas",
    "color_curves",
    "common_mask",
    "digital_human_model_dressing",
    "digital_humans",
    "drafts",
    "effects",
    "flowers",
    "green_screens",
    "handwrites",
    "hsl",
    "hsl_curves",
    "images",
    "log_color_wheels",
    "loudnesses",
    "manual_beautys",
    "manual_deformations",
    "material_animations",
    "material_colors",
    "multi_language_refs",
    "placeholder_infos",
    "placeholders",
    "plugin_effects",
    "primary_color_wheels",
    "realtime_denoises",
    "shapes",
    "smart_crops",
    "smart_relights",
    "sound_channel_mappings",
    "speeds",
    "stickers",
    "tail_leaders",
    "text_templates",
    "texts",
    "time_marks",
    "transitions",
    "video_effects",
    "video_radius",
    "video_shadows",
    "video_strokes",
    "video_trackings",
    "videos",
    "vocal_beautifys",
    "vocal_separations",
)


def _probe_media_details(ffmpeg_bin: str, path: Path) -> tuple[float, bool, int, int]:
    """Read (duration_sec, has_audio, width, height) via `ffmpeg -i` stderr without ffprobe."""
    proc = subprocess.run(
        [ffmpeg_bin, "-hide_banner", "-i", str(path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )
    info = proc.stderr or ""
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", info)
    dur = (
        int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
        if m
        else 8.0
    )
    dim_w, dim_h = 0, 0
    for line in info.splitlines():
        if "Video:" in line:
            dm = re.search(r"\b(\d{2,5})x(\d{2,5})\b", line)
            if dm:
                dim_w, dim_h = int(dm.group(1)), int(dm.group(2))
            break
    return max(0.2, dur), ("Audio:" in info), dim_w, dim_h


def _probe_media_ffmpeg(ffmpeg_bin: str, path: Path) -> tuple[float, bool]:
    """Read (duration_sec, has_audio) via `ffmpeg -i` stderr without ffprobe."""
    dur, has_audio, _, _ = _probe_media_details(ffmpeg_bin, path)
    return dur, has_audio


def _detect_speech_trim_window(
    ffmpeg_bin: str,
    path: Path,
    dur_s: float,
    has_audio: bool,
) -> tuple[float, float]:
    """Tighten shot pacing by trimming dead-air before speech and excess trailing silence.

    Keeps ~0.12s pre-roll before speech onset and ~0.58s P10 breath reaction hold
    after speech ends. Pure-silent / non-speech clips (lead + tail >= 85% of clip)
    are preserved untrimmed for visual storytelling and silent test safety.
    """
    if not has_audio or dur_s < 2.2:
        return 0.0, dur_s

    proc = subprocess.run(
        [
            ffmpeg_bin,
            "-hide_banner",
            "-i",
            str(path),
            "-af",
            "silencedetect=noise=-32dB:d=0.18",
            "-f",
            "null",
            "-",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )
    info = proc.stderr or ""
    starts = [float(x) for x in re.findall(r"silence_start:\s*([\d.]+)", info)]
    ends = [float(x) for x in re.findall(r"silence_end:\s*([\d.]+)", info)]
    if not starts:
        return 0.0, dur_s

    lead = ends[0] if (starts[0] <= 0.15 and ends) else 0.0
    tail = 0.0
    if len(starts) > len(ends) or (ends and ends[-1] >= dur_s - 0.15):
        tail = max(0.0, dur_s - starts[-1])

    if lead + tail >= dur_s * 0.85:
        return 0.0, dur_s

    cut_start = max(0.0, lead - 0.12) if lead > 0.25 else 0.0
    speech_end = dur_s - tail
    cut_end = min(dur_s, speech_end + 0.58) if tail > 0.72 else dur_s
    if cut_end - cut_start < 1.5:
        return 0.0, dur_s
    return round(cut_start, 3), round(cut_end, 3)


def _resolve_bgm(explicit_bgm: Optional[str]) -> Optional[Path]:
    if explicit_bgm:
        cand = Path(explicit_bgm).expanduser()
        if cand.is_file():
            return cand
    for cand in _DEFAULT_BGM_CANDIDATES:
        if cand.is_file():
            return cand
    return None


def _is_master_node(node: Node, incoming_edges: dict[int, list[Edge]], nodes_by_id: dict[int, Node]) -> bool:
    ndata = node.data or {}
    if ndata.get("isMasterNode") is True:
        return True
    title = str(ndata.get("title") or "")
    inc = incoming_edges.get(node.id, [])
    if inc and all((nodes_by_id.get(e.source_id) and nodes_by_id[e.source_id].type == "video") for e in inc):
        return True
    return ("总成片" in title or "Master" in title) and bool(inc)


def _default_function_assistant_info() -> dict[str, Any]:
    return {
        "auto_adjust": False,
        "auto_adjust_fixed": False,
        "auto_adjust_fixed_value": 50,
        "auto_adjust_segid_list": [],
        "auto_caption": False,
        "auto_caption_segid_list": [],
        "auto_caption_template_id": "",
        "audio_noise_segid_list": [],
        "caption_opt": False,
        "caption_opt_segid_list": [],
        "color_correction": False,
        "color_correction_fixed": False,
        "color_correction_fixed_value": 50,
        "color_correction_segid_list": [],
        "deflicker_segid_list": [],
        "enhande_voice": False,
        "enhande_voice_fixed": False,
        "enhance_quality": False,
        "enhance_quality_fixed": False,
        "enhance_quality_segid_list": [],
        "enhance_voice_segid_list": [],
        "eye_correction": False,
        "eye_correction_segid_list": [],
        "fixed_rec_applied": False,
        "fps": {"den": 1, "num": 0},
        "normalize_loudness": False,
        "normalize_loudness_audio_denoise_segid_list": [],
        "normalize_loudness_fixed": False,
        "normalize_loudness_segid_list": [],
        "retouch": False,
        "retouch_fixed": False,
        "retouch_segid_list": [],
        "smart_rec_applied": False,
        "smart_segid_list": [],
        "smooth_slow_motion": False,
        "smooth_slow_motion_fixed": False,
        "video_noise_segid_list": [],
    }


def _empty_segment_base(*, seg_id: str, material_id: str, render_index: int) -> dict[str, Any]:
    return {
        "caption_info": None,
        "cartoon": False,
        "color_correct_alg_result": "",
        "common_keyframes": [],
        "desc": "",
        "digital_human_template_group_id": "",
        "enable_adjust": True,
        "enable_adjust_mask": False,
        "enable_color_correct_adjust": False,
        "enable_color_curves": True,
        "enable_color_match_adjust": False,
        "enable_color_wheels": True,
        "enable_hsl": False,
        "enable_hsl_curves": True,
        "enable_lut": True,
        "enable_smart_color_adjust": False,
        "enable_video_mask": True,
        "group_id": "",
        "id": seg_id,
        "intensifies_audio": False,
        "is_loop": False,
        "is_placeholder": False,
        "is_tone_modify": False,
        "keyframe_refs": [],
        "last_nonzero_volume": 1.0,
        "lyric_keyframes": None,
        "material_id": material_id,
        "raw_segment_id": "",
        "render_index": render_index,
        "render_timerange": {"duration": 0, "start": 0},
        "responsive_layout": {
            "enable": False,
            "horizontal_pos_layout": 0,
            "size_layout": 0,
            "target_follow": "",
            "vertical_pos_layout": 0,
        },
        "reverse": False,
        "source": "segmentsourcenormal",
        "state": 0,
        "template_id": "",
        "template_scene": "default",
        "track_attribute": 0,
        "track_render_index": 0,
        "visible": True,
    }


def _build_jianying_draft(
    *,
    draft_dir: Path,
    draft_name: str,
    width: int,
    height: int,
    clips: list[dict[str, Any]],
    bgm_path: Optional[Path],
    total_dur_s: float,
    cover_bytes: Optional[bytes] = None,
    ffmpeg_bin: Optional[str] = None,
) -> dict[str, Any]:
    """Write a Jianying Pro 6.0+/11.4+ compatible draft folder (1.0x raw clips, +4dB, 0 subtitles)."""
    draft_dir.mkdir(parents=True, exist_ok=True)
    local_dir = draft_dir / "Resources" / "local"
    local_dir.mkdir(parents=True, exist_ok=True)

    draft_id = str(uuid.uuid4()).upper()
    has_cover = bool(cover_bytes)
    if cover_bytes:
        (draft_dir / "draft_cover.jpg").write_bytes(cover_bytes)

    ff_bin = ffmpeg_bin or resolve_ffmpeg()
    voice_linear_gain = 1.5849  # +4.0 dB

    video_materials: list[dict[str, Any]] = []
    video_segments: list[dict[str, Any]] = []
    audio_materials: list[dict[str, Any]] = []
    audio_fades: list[dict[str, Any]] = []
    speeds: list[dict[str, Any]] = []
    meta_draft_items: list[dict[str, Any]] = []
    total_material_bytes = 0
    cursor_us = 0

    for idx, clip in enumerate(clips):
        raw_dur_s = float(clip.get("raw_duration_s") or clip["duration_s"])
        raw_dur_us = int(round(raw_dur_s * 1_000_000))
        trim_start_us = max(0, int(round(float(clip.get("trim_start_s") or 0.0) * 1_000_000)))
        trim_dur_us = int(round(float(clip.get("trim_dur_s") or clip["duration_s"]) * 1_000_000))
        trim_dur_us = max(100_000, min(trim_dur_us, max(100_000, raw_dur_us - trim_start_us)))
        src_path = Path(clip["raw_path"])
        clip_ext = src_path.suffix or ".mp4"
        dest_clip = local_dir / f"{idx + 1}{clip_ext}"
        if src_path.is_file() and src_path.resolve() != dest_clip.resolve():
            shutil.copy2(src_path, dest_clip)
        mat_path = dest_clip if dest_clip.is_file() else src_path
        if mat_path.is_file():
            total_material_bytes += mat_path.stat().st_size

        clip_w = int(clip.get("width") or 0) or width
        clip_h = int(clip.get("height") or 0) or height
        mat_id = uuid.uuid4().hex
        seg_id = uuid.uuid4().hex
        speed_id = uuid.uuid4().hex
        speeds.append({"curve_speed": None, "id": speed_id, "mode": 0, "speed": 1.0, "type": "speed"})

        video_materials.append(
            {
                "audio_fade": None,
                "beauty_body_auto_preset": None,
                "beauty_body_preset_id": "",
                "beauty_face_auto_preset": {"name": "", "preset_id": "", "rate_map": "", "scene": ""},
                "beauty_face_auto_preset_infos": [],
                "beauty_face_preset_infos": [],
                "category_id": "",
                "category_name": "local",
                "check_flag": 63487,
                "crop": {
                    "lower_left_x": 0.0,
                    "lower_left_y": 1.0,
                    "lower_right_x": 1.0,
                    "lower_right_y": 1.0,
                    "upper_left_x": 0.0,
                    "upper_left_y": 0.0,
                    "upper_right_x": 1.0,
                    "upper_right_y": 0.0,
                },
                "crop_ratio": "free",
                "crop_scale": 1.0,
                "duration": raw_dur_us,
                "height": clip_h,
                "id": mat_id,
                "is_unified_beauty_mode": False,
                "local_material_id": "",
                "material_id": mat_id,
                "material_name": mat_path.name,
                "media_path": "",
                "path": str(mat_path),
                "type": "video",
                "width": clip_w,
            }
        )
        vseg = _empty_segment_base(seg_id=seg_id, material_id=mat_id, render_index=0)
        vseg.update(
            {
                "enable_adjust_mask": True,
                "speed": 1.0,
                "volume": voice_linear_gain,
                "source_timerange": {"start": trim_start_us, "duration": trim_dur_us},
                "target_timerange": {"start": cursor_us, "duration": trim_dur_us},
                "extra_material_refs": [speed_id],
                "clip": {
                    "alpha": 1.0,
                    "flip": {"horizontal": False, "vertical": False},
                    "rotation": 0.0,
                    "scale": {"x": 1.0, "y": 1.0},
                    "transform": {"x": 0.0, "y": 0.0},
                },
                "uniform_scale": {"on": True, "value": 1.0},
                "hdr_settings": {"intensity": 1.0, "mode": 1, "nits": 1000},
            }
        )
        video_segments.append(vseg)
        meta_draft_items.append(
            {
                "create_time": 0,
                "duration": raw_dur_us,
                "extra_info": mat_path.name,
                "file_Path": str(mat_path),
                "height": clip_h,
                "import_time": 0,
                "import_time_ms": 0,
                "item_source": 1,
                "md5": "",
                "metetype": "video",
                "roughcut_time_range": {"duration": raw_dur_us, "start": 0},
                "sub_time_range": {"duration": -1, "start": -1},
                "type": 0,
                "width": clip_w,
            }
        )
        cursor_us += trim_dur_us

    total_us = cursor_us or int(round(total_dur_s * 1_000_000))
    tracks: list[dict[str, Any]] = [
        {
            "attribute": 0,
            "flag": 0,
            "id": uuid.uuid4().hex,
            "is_default_name": False,
            "name": "Raw_Video_1x",
            "segments": video_segments,
            "type": "video",
        }
    ]

    if bgm_path is not None and bgm_path.is_file():
        dest_bgm = local_dir / bgm_path.name
        if bgm_path.resolve() != dest_bgm.resolve():
            shutil.copy2(bgm_path, dest_bgm)
        local_bgm = dest_bgm if dest_bgm.is_file() else bgm_path
        total_material_bytes += local_bgm.stat().st_size

        if ff_bin:
            bgm_actual_s, _, _, _ = _probe_media_details(ff_bin, local_bgm)
            bgm_actual_us = int(round(bgm_actual_s * 1_000_000))
        else:
            bgm_actual_us = total_us
        bgm_seg_us = min(bgm_actual_us, total_us)

        if bgm_seg_us > 0:
            bgm_mat_id = uuid.uuid4().hex
            bgm_seg_id = uuid.uuid4().hex
            bgm_speed_id = uuid.uuid4().hex
            fade_in_us = min(400_000, bgm_seg_us // 4)
            fade_out_us = min(1_500_000, bgm_seg_us // 3)
            fade_id = uuid.uuid4().hex

            speeds.append({"curve_speed": None, "id": bgm_speed_id, "mode": 0, "speed": 1.0, "type": "speed"})
            audio_fades.append(
                {
                    "fade_in_duration": fade_in_us,
                    "fade_out_duration": fade_out_us,
                    "fade_type": 0,
                    "id": fade_id,
                    "type": "audio_fade",
                }
            )
            audio_materials.append(
                {
                    "aigc_history_id": "",
                    "aigc_item_id": "",
                    "app_id": 0,
                    "category_id": "",
                    "category_name": "local",
                    "check_flag": 3,
                    "copyright_limit_type": "none",
                    "duration": bgm_actual_us,
                    "effect_id": "",
                    "formula_id": "",
                    "id": bgm_mat_id,
                    "intensifies_path": "",
                    "is_ai_clone_tone": False,
                    "is_text_edit_overdub": False,
                    "is_ugc": False,
                    "local_material_id": bgm_mat_id,
                    "music_id": bgm_mat_id,
                    "name": local_bgm.name,
                    "path": str(local_bgm),
                    "query": "",
                    "resource_id": "",
                    "search_id": "",
                    "source_from": "",
                    "source_platform": 0,
                    "team_id": "",
                    "text_id": "",
                    "tone_category_id": "",
                    "tone_category_name": "",
                    "tone_effect_id": "",
                    "tone_effect_name": "",
                    "tone_platform": "",
                    "tone_second_category_id": "",
                    "tone_second_category_name": "",
                    "tone_speaker": "",
                    "tone_type": "",
                    "type": "extract_music",
                    "video_id": "",
                    "wave_points": [],
                }
            )
            aseg = _empty_segment_base(seg_id=bgm_seg_id, material_id=bgm_mat_id, render_index=1)
            aseg.update(
                {
                    "speed": 1.0,
                    "volume": 0.25,
                    "source_timerange": {"start": 0, "duration": bgm_seg_us},
                    "target_timerange": {"start": 0, "duration": bgm_seg_us},
                    "extra_material_refs": [bgm_speed_id, fade_id],
                    "clip": None,
                    "hdr_settings": None,
                }
            )
            tracks.append(
                {
                    "attribute": 0,
                    "flag": 0,
                    "id": uuid.uuid4().hex,
                    "is_default_name": False,
                    "name": "BGM_Continuous",
                    "segments": [aseg],
                    "type": "audio",
                }
            )
            meta_draft_items.append(
                {
                    "create_time": 0,
                    "duration": bgm_actual_us,
                    "extra_info": local_bgm.name,
                    "file_Path": str(local_bgm),
                    "height": 0,
                    "import_time": 0,
                    "import_time_ms": 0,
                    "item_source": 1,
                    "md5": "",
                    "metetype": "music",
                    "roughcut_time_range": {"duration": bgm_actual_us, "start": 0},
                    "sub_time_range": {"duration": -1, "start": -1},
                    "type": 0,
                    "width": 0,
                }
            )

    materials_dict: dict[str, list[Any]] = {k: [] for k in _EMPTY_MATERIALS_KEYS}
    materials_dict["videos"] = video_materials
    materials_dict["audios"] = audio_materials
    materials_dict["audio_fades"] = audio_fades
    materials_dict["speeds"] = speeds

    now_us = int(datetime.now(timezone.utc).timestamp() * 1_000_000)
    content = {
        "canvas_config": {"height": height, "ratio": "original", "width": width},
        "color_space": -1,
        "config": {
            "adjust_max_index": 1,
            "attachment_info": [],
            "bgm_ducking": True,
            "combination_max_index": 1,
            "extract_audio_last_index": 1,
            "lyrics_recognition_id": "",
            "lyrics_sync": True,
            "lyrics_taskinfo": [],
            "maintrack_adsorb": True,
            "material_save_mode": 0,
            "multi_language_current": "none",
            "multi_language_list": [],
            "multi_language_main": "none",
            "multi_language_mode": "none",
            "original_sound_last_index": 1,
            "record_audio_last_index": 1,
            "sticker_max_index": 1,
            "subtitle_enabled": False,
            "subtitle_recognition_id": "",
            "subtitle_sync": True,
            "subtitle_taskinfo": [],
            "system_font_list": [],
            "use_float_render": False,
            "video_mute": False,
            "voice_gain_db": 4.0,
        },
        "create_time": 0,
        "draft_type": "video",
        "duration": total_us,
        "fps": 24.0,
        "free_render_index_mode_on": False,
        "function_assistant_info": _default_function_assistant_info(),
        "id": draft_id,
        "is_drop_frame_timecode": False,
        "keyframe_graph_list": [],
        "keyframes": {
            "adjusts": [],
            "audios": [],
            "effects": [],
            "filters": [],
            "handwrites": [],
            "stickers": [],
            "texts": [],
            "videos": [],
        },
        "last_modified_platform": {
            "app_id": 3704,
            "app_source": "lv",
            "app_version": "9.0.1",
            "device_id": "",
            "hard_disk_id": "",
            "mac_address": "",
            "os": "windows",
            "os_version": "",
        },
        "lyrics_effects": [],
        "materials": materials_dict,
        "name": draft_name,
        "new_version": _JIANYING_NEW_VERSION,
        "path": "",
        "platform": {
            "app_id": 0,
            "app_source": "",
            "app_version": "",
            "device_id": "",
            "hard_disk_id": "",
            "mac_address": "",
            "os": "",
            "os_version": "",
        },
        "relationships": [],
        "render_index_track_mode_on": True,
        "smart_ads_info": {"draft_url": "", "page_from": "", "routine": ""},
        "source": "default",
        "static_cover_image_path": "",
        "tracks": tracks,
        "uneven_animation_template_info": {
            "composition": "",
            "content": "",
            "order": "",
            "sub_template_info_list": [],
        },
        "update_time": 0,
        "version": 360000,
    }

    meta = {
        "cloud_package_completed_time": "",
        "draft_cloud_capcut_purchase_info": "",
        "draft_cloud_last_action_download": False,
        "draft_cloud_materials": [],
        "draft_cloud_purchase_info": "",
        "draft_cloud_template_id": "",
        "draft_cloud_tutorial_info": "",
        "draft_cloud_videocut_purchase_info": "",
        "draft_cover": "draft_cover.jpg" if has_cover else "",
        "draft_deeplink_url": "",
        "draft_enterprise_info": {
            "draft_enterprise_extra": "",
            "draft_enterprise_id": "",
            "draft_enterprise_name": "",
            "enterprise_material": [],
        },
        "draft_fold_path": str(draft_dir),
        "draft_id": draft_id,
        "draft_is_ai_packaging_used": False,
        "draft_is_ai_shorts": False,
        "draft_is_article_video_draft": False,
        "draft_is_from_deeplink": "false",
        "draft_is_invisible": False,
        "draft_materials": [
            {"type": 0, "value": meta_draft_items},
            {"type": 1, "value": []},
            {"type": 2, "value": []},
            {"type": 3, "value": []},
            {"type": 6, "value": []},
            {"type": 7, "value": []},
            {"type": 8, "value": []},
        ],
        "draft_materials_copied_info": [],
        "draft_name": draft_name,
        "draft_new_version": _JIANYING_NEW_VERSION,
        "draft_removable_storage_device": "",
        "draft_root_path": str(draft_dir.parent),
        "draft_segment_extra_info": [],
        "draft_timeline_materials_size_": total_material_bytes,
        "draft_type": "",
        "tm_draft_cloud_completed": "",
        "tm_draft_cloud_modified": 0,
        "tm_draft_create": now_us,
        "tm_draft_modified": now_us,
        "tm_draft_removed": 0,
        "tm_duration": total_us,
    }

    content_text = json.dumps(content, ensure_ascii=False, indent=2)
    meta_text = json.dumps(meta, ensure_ascii=False, indent=2)
    (draft_dir / "draft_info.json").write_text(content_text, encoding="utf-8")
    (draft_dir / "draft_content.json").write_text(content_text, encoding="utf-8")
    (draft_dir / "draft_meta_info.json").write_text(meta_text, encoding="utf-8")
    return content


def _register_in_jianying_root_meta(
    *,
    root_dir: Path,
    draft_dir: Path,
    draft_name: str,
    draft_id: str,
    total_us: int,
    materials_size: int,
    has_cover: bool,
) -> None:
    """Atomically upsert the draft into Jianying Pro's `root_meta_info.json` registry."""
    root_meta_path = root_dir / "root_meta_info.json"
    if not root_meta_path.is_file():
        return
    try:
        payload = json.loads(root_meta_path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        logger.warning("skip root_meta_info.json registration (unreadable): %s", exc)
        return
    store = payload.setdefault("all_draft_store", [])
    if not isinstance(store, list):
        return

    now_us = int(datetime.now(timezone.utc).timestamp() * 1_000_000)
    draft_fold_path = str(draft_dir)
    existing = next(
        (
            item
            for item in store
            if isinstance(item, dict)
            and (
                item.get("draft_fold_path") == draft_fold_path
                or item.get("draft_id") == draft_id
            )
        ),
        None,
    )
    entry: dict[str, Any] = dict(existing) if existing else {
        "cloud_draft_cover": False,
        "cloud_draft_sync": False,
        "draft_cloud_last_action_download": False,
        "draft_cloud_purchase_info": "",
        "draft_cloud_template_id": "",
        "draft_cloud_tutorial_info": "",
        "draft_cloud_videocut_purchase_info": "",
        "draft_is_ai_shorts": False,
        "draft_is_cloud_temp_draft": False,
        "draft_is_invisible": False,
        "draft_is_web_article_video": False,
        "draft_type": "",
        "draft_web_article_video_enter_from": "",
        "tm_draft_cloud_completed": "",
        "tm_draft_cloud_entry_id": -1,
        "tm_draft_cloud_modified": 0,
        "tm_draft_cloud_parent_entry_id": -1,
        "tm_draft_cloud_space_id": -1,
        "tm_draft_cloud_user_id": -1,
    }
    entry.update(
        {
            "draft_cover": str(draft_dir / "draft_cover.jpg") if has_cover else "",
            "draft_fold_path": draft_fold_path,
            "draft_id": draft_id,
            "draft_json_file": str(draft_dir / "draft_info.json"),
            "draft_name": draft_name,
            "draft_new_version": _JIANYING_NEW_VERSION,
            "draft_root_path": str(root_dir),
            "draft_timeline_materials_size": materials_size,
            "streaming_edit_draft_ready": True,
            "tm_draft_create": int(entry.get("tm_draft_create") or now_us),
            "tm_draft_modified": now_us,
            "tm_draft_removed": 0,
            "tm_duration": total_us,
        }
    )
    if existing is None:
        store.insert(0, entry)

    fd, tmp_path = tempfile.mkstemp(dir=str(root_dir), prefix=".root_meta_", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as wf:
            json.dump(payload, wf, ensure_ascii=False)
        os.replace(tmp_path, root_meta_path)
    except Exception:  # noqa: BLE001
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise


def assemble_board_master(
    board_id: int,
    *,
    export_jianying: bool = True,
    copy_to_jianying_dir: bool = True,
    jianying_draft_root: Optional[Path] = None,
    bgm_path: Optional[str] = None,
    trim_dead_air: bool = True,
) -> dict[str, Any]:
    """Assemble all completed video shots on a board into a 24fps zero-subtitle master MP4."""
    ffmpeg_bin = resolve_ffmpeg()
    if not ffmpeg_bin:
        raise RuntimeError("ffmpeg is not installed on the agent host")

    with get_session() as s:
        board = s.get(Board, board_id)
        if not board:
            raise LookupError("board not found")
        board_name = board.name
        nodes = s.exec(select(Node).where(Node.board_id == board_id)).all()
        edges = s.exec(select(Edge).where(Edge.board_id == board_id)).all()

    nodes_by_id = {n.id: n for n in nodes if n.id is not None}
    incoming_edges: dict[int, list[Edge]] = {}
    for e in edges:
        incoming_edges.setdefault(e.target_id, []).append(e)

    existing_master: Optional[Node] = None
    shot_candidates: list[Node] = []
    for n in nodes:
        if n.type != "video":
            continue
        if _is_master_node(n, incoming_edges, nodes_by_id):
            existing_master = n
            continue
        if n.status != "done":
            continue
        ndata = n.data or {}
        mid = ndata.get("mediaId")
        if not (isinstance(mid, str) and mid.strip()):
            raw_ids = ndata.get("mediaIds") or []
            mid = next((m for m in raw_ids if isinstance(m, str) and m.strip()), None)
        if not mid:
            continue
        p = media_service.cached_path(mid)
        if p is not None and p.is_file():
            shot_candidates.append(n)

    if not shot_candidates:
        raise ValueError("画布上暂无已完成且本地有缓存的视频分镜，无法合成总成片")

    # Sort top-to-bottom by canvas rows (~80px row band), then left-to-right.
    shot_candidates.sort(key=lambda n: (round(n.y / 80.0), n.x, n.id or 0))

    first_aspect = str((shot_candidates[0].data or {}).get("aspectRatio") or "")
    is_portrait = "PORTRAIT" in first_aspect.upper()
    out_w, out_h = (1080, 1920) if is_portrait else (1920, 1080)
    vid_aspect = "VIDEO_ASPECT_RATIO_PORTRAIT" if is_portrait else "VIDEO_ASPECT_RATIO_LANDSCAPE"

    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    export_dir = config.STORAGE_DIR / "exports" / f"board_{board_id}_{ts}"
    staging_dir = export_dir / "_staging"
    staging_dir.mkdir(parents=True, exist_ok=True)
    master_out_path = staging_dir / "成片_无字幕版.mp4"

    resolved_bgm = _resolve_bgm(bgm_path)
    clip_records: list[dict[str, Any]] = []

    with tempfile.TemporaryDirectory(prefix="fb_assemble_") as tmp:
        tmp_dir = Path(tmp)
        concat_list = tmp_dir / "concat.txt"
        concat_lines: list[str] = []

        clip_idx = 0
        for sn in shot_candidates:
            ndata = sn.data or {}
            raw_ids = [
                str(m).strip()
                for m in (ndata.get("mediaIds") or [])
                if isinstance(m, str) and str(m).strip()
            ]
            if not raw_ids:
                single_mid = str(ndata.get("mediaId") or "").strip()
                if single_mid:
                    raw_ids = [single_mid]
            # Deduplicate while preserving order within a multi-shot video card
            seen_in_node: set[str] = set()
            node_mids: list[str] = []
            for m in raw_ids:
                if m not in seen_in_node and media_service.cached_path(m) is not None:
                    seen_in_node.add(m)
                    node_mids.append(m)

            for mid in node_mids:
                clip_idx += 1
                src_path = media_service.cached_path(mid)
                assert src_path is not None
                dur_s, has_audio, clip_w, clip_h = _probe_media_details(ffmpeg_bin, src_path)
                cut_start, cut_end = (
                    _detect_speech_trim_window(ffmpeg_bin, src_path, dur_s, has_audio)
                    if trim_dead_air
                    else (0.0, dur_s)
                )
                norm_path = tmp_dir / f"norm_{clip_idx:03d}.mp4"
                trim_args = (
                    ["-ss", f"{cut_start:.3f}", "-to", f"{cut_end:.3f}"]
                    if (cut_start > 0.01 or cut_end < dur_s - 0.05)
                    else []
                )

                vf = (
                    f"scale={out_w}:{out_h}:force_original_aspect_ratio=decrease,"
                    f"pad={out_w}:{out_h}:(ow-iw)/2:(oh-ih)/2,fps=24,format=yuv420p"
                )
                if has_audio:
                    cmd = [
                        ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error",
                        "-i", str(src_path),
                        *trim_args,
                        "-vf", vf,
                        "-af", "aresample=44100,aformat=channel_layouts=stereo",
                        "-c:v", "libx264", "-preset", "fast", "-crf", "18",
                        "-c:a", "aac", "-b:a", "192k",
                        str(norm_path),
                    ]
                else:
                    cmd = [
                        ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error",
                        "-i", str(src_path),
                        *trim_args,
                        "-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100",
                        "-shortest",
                        "-vf", vf,
                        "-c:v", "libx264", "-preset", "fast", "-crf", "18",
                        "-c:a", "aac", "-b:a", "192k",
                        str(norm_path),
                    ]
                proc = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, check=False)
                if proc.returncode != 0 or not norm_path.is_file():
                    err_tail = (proc.stderr or b"").decode("utf-8", "replace")[-300:]
                    raise RuntimeError(f"ffmpeg normalise failed on clip #{clip_idx}: {err_tail}")

                norm_dur_s, _ = _probe_media_ffmpeg(ffmpeg_bin, norm_path)
                concat_lines.append(f"file '{str(norm_path).replace(chr(39), chr(39) + chr(92) + chr(39))}'")
                clip_records.append(
                    {
                        "node_id": sn.id,
                        "short_id": sn.short_id,
                        "raw_path": src_path,
                        "duration_s": norm_dur_s,
                        "raw_duration_s": dur_s,
                        "trim_start_s": cut_start,
                        "trim_dur_s": norm_dur_s,
                        "has_audio": has_audio,
                        "width": clip_w or out_w,
                        "height": clip_h or out_h,
                    }
                )

        concat_list.write_text("\n".join(concat_lines) + "\n", encoding="utf-8")
        voice_concat = tmp_dir / "voice_concat.mp4"
        proc_cat = subprocess.run(
            [
                ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error",
                "-f", "concat", "-safe", "0", "-i", str(concat_list),
                "-c", "copy",
                str(voice_concat),
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            check=False,
        )
        if proc_cat.returncode != 0 or not voice_concat.is_file():
            err_tail = (proc_cat.stderr or b"").decode("utf-8", "replace")[-300:]
            raise RuntimeError(f"ffmpeg concat failed: {err_tail}")

        total_dur_s, _ = _probe_media_ffmpeg(ffmpeg_bin, voice_concat)

        if resolved_bgm is not None:
            fade_d = min(1.5, max(0.3, total_dur_s * 0.15))
            fade_start = max(0.0, total_dur_s - fade_d)
            fc = (
                f"[0:a]volume=4dB,alimiter=limit=0.89,asplit=2[voice_main][voice_sc];"
                f"[1:a]aresample=44100,aformat=channel_layouts=stereo,"
                f"atrim=0:{total_dur_s:.3f},asetpts=PTS-STARTPTS,"
                f"volume=0.35,afade=t=out:st={fade_start:.3f}:d={fade_d:.3f}[bgm];"
                f"[bgm][voice_sc]sidechaincompress=threshold=0.04:ratio=4:attack=30:release=350[bgm_duck];"
                f"[voice_main][bgm_duck]amix=inputs=2:duration=first:dropout_transition=2:normalize=0,"
                f"alimiter=limit=0.92[aout]"
            )
            mix_cmd = [
                ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error",
                "-i", str(voice_concat),
                "-stream_loop", "-1", "-i", str(resolved_bgm),
                "-filter_complex", fc,
                "-map", "0:v", "-map", "[aout]",
                "-c:v", "copy",
                "-c:a", "aac", "-b:a", "192k",
                "-shortest", "-movflags", "+faststart",
                str(master_out_path),
            ]
        else:
            mix_cmd = [
                ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error",
                "-i", str(voice_concat),
                "-c:v", "copy",
                "-af", "volume=4dB,alimiter=limit=0.89",
                "-c:a", "aac", "-b:a", "192k",
                "-movflags", "+faststart",
                str(master_out_path),
            ]

        proc_mix = subprocess.run(mix_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, check=False)
        if proc_mix.returncode != 0 or not master_out_path.is_file():
            err_tail = (proc_mix.stderr or b"").decode("utf-8", "replace")[-300:]
            raise RuntimeError(f"ffmpeg mix failed: {err_tail}")

        # Extract a clean cover frame around 50% of the master video so the
        # master card always has an instant high-res thumbnail on canvas load.
        thumb_jpg = tmp_dir / "master_cover.jpg"
        seek_s = max(0.1, min(total_dur_s * 0.5, max(0.1, total_dur_s - 0.2)))
        thumb_bytes: Optional[bytes] = None
        proc_thumb = subprocess.run(
            [
                ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error",
                "-ss", f"{seek_s:.2f}", "-i", str(master_out_path),
                "-frames:v", "1", "-q:v", "2",
                str(thumb_jpg),
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            check=False,
        )
        if proc_thumb.returncode == 0 and thumb_jpg.is_file() and thumb_jpg.stat().st_size > 0:
            thumb_bytes = thumb_jpg.read_bytes()

    # ── MANDATORY POST-GEN HARD GATE (3-Directory Physical Isolation) ──
    gate_script = Path.home() / "cornerstone-stories" / "post_gen_gate.py"
    gate_receipt_path: Optional[Path] = None
    gate_mode = "short" if is_portrait else "long"
    if gate_script.is_file():
        gate_proc = subprocess.run(
            [
                sys.executable,
                str(gate_script),
                "--video",
                str(master_out_path),
                "--work-root",
                str(export_dir),
                "--mode",
                gate_mode,
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if gate_proc.returncode != 0:
            fail_json = export_dir / "_quarantine" / f"{master_out_path.stem}_AUDIT_FAIL.json"
            raise RuntimeError(
                f"POST_GEN_MANDATORY_AUDIT BLOCKED master (exit={gate_proc.returncode}); "
                f"video quarantined at {export_dir / '_quarantine' / master_out_path.name}; "
                f"inspect {fail_json} for exact clipping timestamps and redraw instructions."
            )
        master_out_path = export_dir / "_ready_to_publish" / master_out_path.name
        gate_receipt_path = export_dir / "_ready_to_publish" / f"{master_out_path.stem}_AUDIT_PASS.json"

    master_mid = str(uuid.uuid4())
    if not media_service.ingest_inline_bytes(
        master_mid, master_out_path.read_bytes(), kind="video", mime="video/mp4"
    ):
        raise RuntimeError("failed to ingest master video into media cache")

    thumb_mid: Optional[str] = None
    if thumb_bytes:
        cand_thumb = str(uuid.uuid4())
        if media_service.ingest_inline_bytes(
            cand_thumb, thumb_bytes, kind="image", mime="image/jpeg"
        ):
            thumb_mid = cand_thumb

    jianying_draft_dir: Optional[Path] = None
    jianying_installed_path: Optional[Path] = None
    if export_jianying:
        safe_name = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff_-]+", "_", board_name).strip("_") or f"Board_{board_id}"
        draft_folder_name = f"Flowboard_{safe_name}_{ts}"
        jianying_draft_dir = export_dir / "jianying_draft" / draft_folder_name
        _build_jianying_draft(
            draft_dir=jianying_draft_dir,
            draft_name=draft_folder_name,
            width=out_w,
            height=out_h,
            clips=clip_records,
            bgm_path=resolved_bgm,
            total_dur_s=total_dur_s,
            cover_bytes=thumb_bytes,
            ffmpeg_bin=ffmpeg_bin,
        )
        root_dir = jianying_draft_root if jianying_draft_root is not None else _DEFAULT_JIANYING_ROOT
        if copy_to_jianying_dir and root_dir.is_dir():
            dest = root_dir / draft_folder_name
            _build_jianying_draft(
                draft_dir=dest,
                draft_name=draft_folder_name,
                width=out_w,
                height=out_h,
                clips=clip_records,
                bgm_path=resolved_bgm,
                total_dur_s=total_dur_s,
                cover_bytes=thumb_bytes,
                ffmpeg_bin=ffmpeg_bin,
            )
            dest_meta = json.loads((dest / "draft_meta_info.json").read_text(encoding="utf-8"))
            _register_in_jianying_root_meta(
                root_dir=root_dir,
                draft_dir=dest,
                draft_name=draft_folder_name,
                draft_id=str(dest_meta["draft_id"]),
                total_us=int(dest_meta["tm_duration"]),
                materials_size=int(dest_meta.get("draft_timeline_materials_size_", 0)),
                has_cover=bool(dest_meta.get("draft_cover")),
            )
            jianying_installed_path = dest

    now_iso = utc_now_iso()
    avg_y = sum(n.y for n in shot_candidates) / len(shot_candidates)
    max_x = max(n.x for n in shot_candidates)
    master_title = f"🎬 完整短片总成片（{len(clip_records)}镜 · {total_dur_s:.1f}s 无字幕）"

    with get_session() as s:
        if existing_master is not None:
            master = s.get(Node, existing_master.id)
            assert master is not None
            merged = dict(master.data or {})
            merged.update(
                {
                    "title": master_title,
                    "mediaId": master_mid,
                    "mediaIds": [master_mid],
                    "variantCount": 1,
                    "aspectRatio": vid_aspect,
                    "renderedAt": now_iso,
                    "isMasterNode": True,
                    "mediaProvider": "master_assemble",
                    "error": None,
                }
            )
            if thumb_mid:
                merged["thumbnailMediaId"] = thumb_mid
            merged.pop("error", None)
            master.data = merged
            master.status = "done"
            s.add(master)
            s.commit()
            s.refresh(master)
        else:
            master = Node(
                board_id=board_id,
                short_id=generate_unique_short_id(s, board_id),
                type="video",
                x=max_x + 440.0,
                y=round(avg_y, 1),
                w=320.0,
                h=225.0,
                status="done",
                data={
                    "title": master_title,
                    "prompt": board_name,
                    "mediaId": master_mid,
                    "mediaIds": [master_mid],
                    "variantCount": 1,
                    "aspectRatio": vid_aspect,
                    "renderedAt": now_iso,
                    "isMasterNode": True,
                    "mediaProvider": "master_assemble",
                    **({"thumbnailMediaId": thumb_mid} if thumb_mid else {}),
                },
            )
            s.add(master)
            s.commit()
            s.refresh(master)

        existing_sources = {
            e.source_id
            for e in s.exec(
                select(Edge).where(
                    (Edge.board_id == board_id) & (Edge.target_id == master.id)
                )
            ).all()
        }
        for sn in shot_candidates:
            if sn.id is not None and sn.id not in existing_sources:
                s.add(
                    Edge(
                        board_id=board_id,
                        source_id=sn.id,
                        target_id=master.id,
                        kind="ref",
                    )
                )
        s.commit()
        s.refresh(master)
        master_id = master.id

    return {
        "board_id": board_id,
        "master_node_id": master_id,
        "master_media_id": master_mid,
        "thumbnail_media_id": thumb_mid,
        "clip_count": len(clip_records),
        "duration_s": round(total_dur_s, 2),
        "width": out_w,
        "height": out_h,
        "bgm_used": str(resolved_bgm) if resolved_bgm else None,
        "master_file_path": str(master_out_path),
        "gate_receipt_path": str(gate_receipt_path) if gate_receipt_path else None,
        "jianying_draft_path": str(jianying_draft_dir) if jianying_draft_dir else None,
        "jianying_installed_path": str(jianying_installed_path) if jianying_installed_path else None,
    }
