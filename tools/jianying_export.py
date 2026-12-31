#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
CineVlog-Agent -> 剪映专业版草稿 (JianYing draft) 导出器

把 CineVlog 的剪辑清单（auto_edl_dayN.json + workspace 里的 _vo_cache/*.wav、
generated_bgm.wav）翻译成一份可继续细调的剪映草稿：

  视频轨「镜头主轨」 : 每个 shot 一个独立片段，按原片入点/时长/变速/音量摆好
  音频轨「BGM」     : 整首 BGM（独立可替换/调音量）
  音频轨「旁白」     : 每个 vo_block 一段独立音频，按与成片一致的起点摆放
  文本轨「章节标题」 : EDL 里的 chap（两行）转成可编辑文字
  文本轨「字幕」     : EDL 里的 sub 转成可编辑字幕
  （可选）--include-tags 再把 tag 时间戳也转成文字

关键点
  * 只引用原始素材的绝对路径，不把 12GB 素材复制进草稿目录
  * 还原 pipeline 里的"旁白把镜头时长撑到节拍整数倍"的逻辑，
    保证草稿时间轴和 CineVlog 成片一致
  * 草稿直接建在剪映当前使用的草稿库根目录（自动从 root_meta_info.json 探测），
    并写入独立 draft_id / draft_name / draft_meta_info

用法（用带 pyJianYingDraft 的 Python 运行）：
  python tools/jianying_export.py \
      --edl "K:/AI剪辑/川西之旅2024/workspace/auto_edl_day2.json" \
      --workspace "K:/AI剪辑/川西之旅2024/workspace" \
      --name "成都漫游记-Day2-初剪" \
      [--cover ".../成片/成都漫游记-Day2-20240729_Cover.jpg"] \
      [--no-transitions] [--no-subtitles] [--no-tags] [--no-bgm] [--no-vo]
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import wave
from pathlib import Path
from typing import Any

import pyJianYingDraft as dft
from pyJianYingDraft import trange

US = 1_000_000


# --------------------------------------------------------------------------- #
# 基础工具
# --------------------------------------------------------------------------- #
def us(seconds: float) -> int:
    return int(round(float(seconds) * US))


def wav_duration(path: str) -> float:
    with wave.open(path, "rb") as w:
        return w.getnframes() / float(w.getframerate())


def snap_to_beat(duration_sec: float, bpm: float = 120.0, min_sec: float = 2.0) -> float:
    """与 cinevlog.pipeline.snap_to_beat 完全一致。"""
    beat_unit = 60.0 / float(bpm)
    val = max(float(min_sec), float(duration_sec))
    steps = int((val - 1e-6) / beat_unit)
    if steps * beat_unit < val - 1e-6:
        steps += 1
    return round(steps * beat_unit, 3)


def detect_draft_root() -> Path:
    """从剪映自己的索引里找当前真正在用的草稿根目录（最近修改的那条草稿所在目录）。"""
    env = os.environ.get("JIANYING_DRAFT_ROOT")
    if env:
        return Path(env)
    local = os.environ.get("LOCALAPPDATA")
    if not local:
        return Path.home() / "AppData" / "Local" / "JianyingPro" / "User Data" / "Projects" / "com.lveditor.draft"
    index = Path(local) / "JianyingPro" / "User Data" / "Projects" / "com.lveditor.draft" / "root_meta_info.json"
    if index.is_file():
        try:
            data = json.loads(index.read_text(encoding="utf-8"))
            entries = data.get("all_draft_store") or []
            if entries:
                latest = max(entries, key=lambda e: int(int(e.get("tm_draft_modified") or 0)))
                root = latest.get("draft_root_path")
                if root and Path(root).is_dir():
                    return Path(root)
                fold = latest.get("draft_fold_path")
                if fold and Path(fold).parent.is_dir():
                    return Path(fold).parent
        except Exception:
            pass
    return Path(local) / "JianyingPro" / "User Data" / "Projects" / "com.lveditor.draft"


# --------------------------------------------------------------------------- #
# EDL 解析：还原成片时间轴
# --------------------------------------------------------------------------- #
def build_timeline(edl: dict[str, Any], workspace: Path) -> dict[str, Any]:
    """返回和 pipeline.render_edl_project 一致的镜头时长 / 起点 / 旁白时间线。"""
    shots = [dict(s) for s in edl.get("shots", [])]
    if not shots:
        raise ValueError("EDL 里没有 shots")

    bpm = float(edl.get("bpm", 120.0))
    vo_dir = workspace / "_vo_cache"

    # 1) 旁白音频与时长
    vo_durs: dict[str, float] = {}
    vo_wavs: dict[str, str] = {}
    vo_text: dict[str, str] = {}
    missing_vo: list[str] = []
    for vb in edl.get("vo_blocks", []) or []:
        vid = str(vb["id"])
        vo_text[vid] = str(vb.get("text", ""))
        cand = None
        if vb.get("wav"):
            p = Path(vb["wav"])
            cand = p if p.is_absolute() else workspace / p
        if cand is None or not cand.is_file():
            cand = vo_dir / f"{vid}.wav"
        if cand.is_file():
            vo_durs[vid] = wav_duration(str(cand))
            vo_wavs[vid] = str(cand)
        else:
            missing_vo.append(vid)

    # 2) 旁白把同组镜头撑到节拍整数倍（复刻 pipeline 第 2 步）
    groups: dict[str, list[int]] = {}
    for idx, s in enumerate(shots):
        grp = s.get("vo_group")
        if grp:
            groups.setdefault(grp, []).append(idx)
        elif s.get("vo"):
            groups.setdefault(f"_auto_{s['vo']}_{idx}", []).append(idx)

    for _key, indices in groups.items():
        vo_id = next((shots[i].get("vo") for i in indices if shots[i].get("vo")), None)
        if not vo_id or vo_id not in vo_durs:
            continue
        base_sum = sum(float(shots[i].get("dur", 3.0)) for i in indices)
        breathing = float(edl.get("vo_breathing_sec", 0.75))
        needed = snap_to_beat(max(base_sum, vo_durs[vo_id] + breathing), bpm=bpm, min_sec=2.0)
        if needed > base_sum:
            ratio = needed / max(0.1, base_sum)
            allocated = 0.0
            for pos, s_idx in enumerate(indices):
                if pos < len(indices) - 1:
                    d_i = round(float(shots[s_idx].get("dur", 3.0)) * ratio, 2)
                    shots[s_idx]["dur"] = d_i
                    allocated += d_i
                else:
                    shots[s_idx]["dur"] = round(max(0.5, needed - allocated), 2)

    # 3) 计算每个镜头的成片起点
    cur = 0.0
    for s in shots:
        s["_t0"] = round(cur, 4)
        s["_dur"] = float(s.get("dur", 3.0))
        cur += s["_dur"]
    total = round(cur, 4)

    # 4) 旁白时间线（复刻 pipeline._build_vo_timeline）
    vo_timeline: list[dict[str, Any]] = []
    active_group = None
    active_vo_id = None
    cur_t = 0.0
    for s in shots:
        group_id = s.get("vo_group")
        vo_id = s.get("vo")
        if group_id:
            if group_id != active_group:
                active_group = group_id
                active_vo_id = None
            if active_vo_id is None and vo_id in vo_wavs:
                vo_timeline.append({
                    "id": vo_id,
                    "start": round(cur_t + 0.15, 2),
                    "dur": vo_durs[vo_id],
                    "wav": vo_wavs[vo_id],
                    "text": vo_text.get(vo_id, ""),
                })
                active_vo_id = vo_id
        else:
            active_group = None
            active_vo_id = None
            if vo_id in vo_wavs:
                vo_timeline.append({
                    "id": vo_id,
                    "start": round(cur_t + 0.15, 2),
                    "dur": vo_durs[vo_id],
                    "wav": vo_wavs[vo_id],
                    "text": vo_text.get(vo_id, ""),
                })
        cur_t += float(s.get("dur", 3.0))

    return {
        "shots": shots,
        "total_dur": total,
        "vo_timeline": vo_timeline,
        "missing_vo": missing_vo,
        "bpm": bpm,
        "width": int(edl.get("width", 1920)),
        "height": int(edl.get("height", 1080)),
        "fps": int(edl.get("fps", 30)),
    }


# --------------------------------------------------------------------------- #
# 导出主流程
# --------------------------------------------------------------------------- #
def export(
    edl_path: Path,
    workspace: Path,
    draft_root: Path,
    name: str,
    *,
    cover: Path | None = None,
    bgm_override: Path | None = None,
    include_transitions: bool = True,
    include_subtitles: bool = True,
    include_tags: bool = False,
    include_bgm: bool = True,
    include_vo: bool = True,
    orig_volume: float = 0.35,
    bgm_volume: float | None = None,
    vo_volume: float = 1.0,
) -> dict[str, Any]:
    edl = json.loads(Path(edl_path).read_text(encoding="utf-8"))
    plan = build_timeline(edl, workspace)
    shots = plan["shots"]
    total = plan["total_dur"]
    width, height, fps = plan["width"], plan["height"], plan["fps"]

    # 0) 创建草稿
    folder = dft.DraftFolder(str(draft_root))
    script = folder.create_draft(name, width, height, fps, allow_replace=False)

    tracks = [
        dft.TrackSpec(dft.TrackType.video, "镜头主轨"),
        dft.TrackSpec(dft.TrackType.audio, "BGM"),
        dft.TrackSpec(dft.TrackType.audio, "旁白"),
        dft.TrackSpec(dft.TrackType.text, "章节标题"),
        dft.TrackSpec(dft.TrackType.text, "字幕"),
    ]
    if include_tags:
        tracks.append(dft.TrackSpec(dft.TrackType.text, "时间标签"))
    script.append_tracks(tracks)

    stats = {"shots": len(shots), "skipped_shots": 0, "vo": 0, "chap": 0, "sub": 0, "tags": 0, "transitions": 0}
    notes: list[str] = []

    # 1) 视频主轨：先筛出素材存在的镜头
    mat_cache: dict[str, Any] = {}
    valid: list[tuple[int, dict[str, Any], Path]] = []
    for i, s in enumerate(shots):
        src = s.get("video")
        if not src:
            notes.append(f"镜头 {i} 没有 video 路径，跳过")
            stats["skipped_shots"] += 1
            continue
        p = Path(src)
        if not p.is_absolute():
            cand = workspace / p
            p = cand if cand.is_file() else p
        if not p.is_file():
            notes.append(f"镜头 {i} 素材不存在：{p}，跳过")
            stats["skipped_shots"] += 1
            continue
        valid.append((i, s, p))

    # EDL 的 flash 是「这个镜头开头白闪 3 帧」→ 剪映里对应前一镜头的「闪白」转场
    flash_boundaries = {k for k, (_i, s, _p) in enumerate(valid) if k > 0 and s.get("flash")}
    tt = None
    if include_transitions and flash_boundaries:
        try:
            tt = dft.TransitionType["闪白"]
        except Exception as exc:
            notes.append(f"转场类型不可用：{exc}")

    added_shots: list[dict[str, Any]] = []
    for k, (_i, s, p) in enumerate(valid):
        key = str(p.resolve()).lower()
        if key not in mat_cache:
            mat_cache[key] = dft.VideoMaterial(str(p))
        mat = mat_cache[key]

        speed = float(s.get("speed", 1.0) or 1.0)
        dur = float(s["_dur"])
        src_start = float(s.get("start", s.get("s", 0.0)) or 0.0)
        src_dur = dur * speed

        # 入点超出素材时夹紧到素材末尾（同成片一样截断到可用长度）
        mat_dur_sec = mat.duration / US
        if src_start >= mat_dur_sec - 0.05:
            src_start = max(0.0, mat_dur_sec - dur * speed)
        if src_start + src_dur > mat_dur_sec:
            src_dur = max(0.1, mat_dur_sec - src_start)
            dur = round(src_dur / speed, 4)

        seg = dft.VideoSegment(
            mat,
            trange(us(s["_t0"]), us(dur)),
            source_timerange=trange(us(src_start), us(src_dur)),
            speed=speed,
            volume=orig_volume,
        )
        # add_transition 必须在 add_segment 之前调用，才会登记到 materials.transitions
        if tt is not None and (k + 1) in flash_boundaries:
            seg.add_transition(tt, duration="0.2s")
            stats["transitions"] += 1
        script.add_segment(seg, "镜头主轨")
        added_shots.append({"seg": seg, "shot": s, "dur": dur})

    # 2) 旁白轨
    vo_n = 0
    if include_vo:
        for vt in plan["vo_timeline"]:
            try:
                amat = dft.AudioMaterial(vt["wav"])
                # wav 头算出的时长可能比 mediainfo 的素材时长多几微秒，夹紧到素材实际长度
                dur_us = min(us(vt["dur"]), amat.duration)
                aseg = dft.AudioSegment(
                    amat,
                    trange(us(vt["start"]), int(dur_us)),
                    volume=vo_volume,
                )
                script.add_segment(aseg, "旁白")
                vo_n += 1
            except Exception as exc:
                notes.append(f"旁白 {vt['id']} 添加失败：{exc}")
    stats["vo"] = vo_n

    # 3) BGM 轨
    bgm_path: Path | None = bgm_override
    if bgm_path is None and edl.get("bgm_wav"):
        cand = Path(edl["bgm_wav"])
        bgm_path = cand if cand.is_absolute() else workspace / cand
    if bgm_path is None:
        bgm_path = workspace / "_temp_render" / "generated_bgm.wav"
    if include_bgm and bgm_path.is_file():
        try:
            bmat = dft.AudioMaterial(str(bgm_path))
            b_dur = min(total, bmat.duration / US)
            vol = bgm_volume if bgm_volume is not None else (0.30 if vo_n else 0.65)
            fade_out = min(1.5, max(0.0, b_dur - 0.5))
            bseg = dft.AudioSegment(bmat, trange(0, us(b_dur)), volume=vol)
            if b_dur > 1.0:
                bseg.add_fade(us(min(0.5, b_dur / 4)), us(fade_out))
            script.add_segment(bseg, "BGM")
        except Exception as exc:
            notes.append(f"BGM 添加失败：{exc}")
    elif include_bgm:
        notes.append(f"未找到 BGM 音频：{bgm_path}（跳过 BGM 轨）")

    # 4) 文本：章节标题 / 字幕 / 时间标签
    def add_text(track: str, text: str, start: float, dur: float, *, size: float, bold: bool, y: float = 0.0,
                 border: bool = True) -> bool:
        if not text.strip():
            return False
        style = dft.TextStyle(size=size, bold=bold, align=1)
        border_obj = dft.TextBorder(width=30.0, alpha=1.0) if border else None
        seg = dft.TextSegment(
            text,
            trange(us(start), us(dur)),
            style=style,
            clip_settings=dft.ClipSettings(transform_y=y),
            border=border_obj,
        )
        script.add_segment(seg, track)
        return True

    for item in added_shots:
        s, t0, dur = item["shot"], item["shot"]["_t0"], item["dur"]
        chap = s.get("chap")
        if chap:
            lines = [str(x).strip() for x in chap[:2] if str(x).strip()]
            if add_text("章节标题", "\n".join(lines), t0, dur, size=12.0, bold=True, y=0.0):
                stats["chap"] += 1
        if include_subtitles and s.get("sub"):
            if add_text("字幕", str(s["sub"]).strip(), t0, dur, size=7.0, bold=False, y=-0.80):
                stats["sub"] += 1
        if include_tags and s.get("tag"):
            if add_text("时间标签", str(s["tag"]).strip(), t0, dur, size=5.0, bold=False, y=0.85, border=False):
                stats["tags"] += 1

    # 5) 保存 + 清理悬空引用 + 身份 + 封面
    script.save()
    draft_dir = Path(script.save_path).parent

    # pyJianYingDraft 的文本片段会带一个未登记的 speed 引用，剪映打开时属脏数据，这里清掉
    try:
        content_path = draft_dir / "draft_content.json"
        data = json.loads(content_path.read_text(encoding="utf-8"))
        known = {
            m.get("id")
            for pool in (data.get("materials") or {}).values()
            if isinstance(pool, list)
            for m in pool
            if isinstance(m, dict)
        }
        for t in data.get("tracks", []):
            for seg in t.get("segments", []):
                refs = seg.get("extra_material_refs")
                if isinstance(refs, list):
                    seg["extra_material_refs"] = [r for r in refs if r in known]
        content_path.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    except Exception as exc:
        notes.append(f"悬空引用清理失败：{exc}")

    # 先放封面，再写 meta，这样 draft_meta_info 里的 draft_cover 才会指向它
    if cover and Path(cover).is_file():
        try:
            from PIL import Image
            with Image.open(cover) as im:
                im.convert("RGB").save(draft_dir / "draft_cover.jpg", format="JPEG", quality=92)
        except Exception as exc:
            notes.append(f"封面写入失败：{exc}")

    try:
        from jianying_tool.metadata import write_draft_meta_info
        write_draft_meta_info(draft_dir, root=draft_root)
    except Exception as exc:
        notes.append(f"draft_meta_info 身份写入失败（不影响打开）：{exc}")

    return {
        "draft_dir": str(draft_dir),
        "name": name,
        "total_dur": round(total, 2),
        "stats": stats,
        "missing_vo": plan["missing_vo"],
        "notes": notes,
        "vo_timeline": plan["vo_timeline"],
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="CineVlog EDL -> 剪映草稿导出器")
    ap.add_argument("--edl", required=True, help="auto_edl_dayN.json 路径")
    ap.add_argument("--workspace", required=True, help="EDL 所属 workspace（含 _vo_cache / _temp_render）")
    ap.add_argument("--name", default=None, help="草稿名（默认 <EDL title>-初剪）")
    ap.add_argument("--draft-root", default=None, help="剪映草稿库根目录（默认自动探测）")
    ap.add_argument("--cover", default=None, help="草稿封面图 JPG")
    ap.add_argument("--bgm", default=None, help="覆盖 EDL 的 BGM 音频文件")
    ap.add_argument("--no-transitions", action="store_true", help="不写 flash→闪白 转场")
    ap.add_argument("--no-subtitles", action="store_true", help="不写 sub 字幕")
    ap.add_argument("--include-tags", action="store_true", help="把 tag 时间标签也转成文字")
    ap.add_argument("--no-bgm", action="store_true", help="不添加 BGM 轨")
    ap.add_argument("--no-vo", action="store_true", help="不添加旁白轨")
    ap.add_argument("--orig-volume", type=float, default=0.35, help="视频原声音量（成片里是 0.35）")
    ap.add_argument("--bgm-volume", type=float, default=None, help="BGM 音量（默认有旁白 0.30 / 无旁白 0.65）")
    args = ap.parse_args(argv)

    edl_path = Path(args.edl).expanduser().resolve()
    workspace = Path(args.workspace).expanduser().resolve()
    draft_root = Path(args.draft_root).expanduser().resolve() if args.draft_root else detect_draft_root()
    name = args.name
    if not name:
        title = json.loads(edl_path.read_text(encoding="utf-8")).get("title", edl_path.stem)
        name = f"{str(title).replace(' ', '')}-初剪"

    res = export(
        edl_path=edl_path,
        workspace=workspace,
        draft_root=draft_root,
        name=name,
        cover=Path(args.cover) if args.cover else None,
        bgm_override=Path(args.bgm) if args.bgm else None,
        include_transitions=not args.no_transitions,
        include_subtitles=not args.no_subtitles,
        include_tags=args.include_tags,
        include_bgm=not args.no_bgm,
        include_vo=not args.no_vo,
        orig_volume=args.orig_volume,
        bgm_volume=args.bgm_volume,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())