# -*- coding: utf-8 -*-
"""
在 GitHub Actions 上跑：把一条视频链接的「音轨」或「字幕」取下来，存进 out/ 目录。
云端（国内机器）不通 X / YouTube，但 GitHub 的 runner 通，所以让 runner 做取件这一步。

用法（workflow 里调用）：
    python fetch_video.py "<视频链接>"
产出：
    out/<id>/meta.json       标题/时长/作者/是否有字幕
    out/<id>/subtitle.txt    若平台有字幕，直接给文字（不用识别）
    out/<id>/audio.mp3       若没有字幕，给压缩后的音轨（云端再转写）
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys

OUT = "out"


def run(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, check=True, text=True, capture_output=True, **kw)


def main(url: str) -> int:
    os.makedirs(OUT, exist_ok=True)

    run(["python", "-m", "pip", "install", "-q", "-U", "yt-dlp"])

    # 1) 先只探元信息，不下载
    probe = subprocess.run(
        ["yt-dlp", "--no-warnings", "--skip-download", "-J", url],
        text=True, capture_output=True,
    )
    if probe.returncode != 0:
        print("PROBE_FAILED")
        print(probe.stderr[-2000:])
        return 1
    info = json.loads(probe.stdout)

    vid = str(info.get("id") or "video")
    vid = re.sub(r"[^0-9A-Za-z_-]", "", vid) or "video"
    d = os.path.join(OUT, vid)
    os.makedirs(d, exist_ok=True)

    meta = {
        "id": vid,
        "url": info.get("webpage_url") or url,
        "title": info.get("title") or "",
        "author": info.get("uploader") or info.get("channel") or "",
        "duration": info.get("duration") or 0,
        "thumbnail": info.get("thumbnail") or "",
        "subtitles": list((info.get("subtitles") or {}).keys()),
        "auto_captions": list((info.get("automatic_captions") or {}).keys()),
    }
    with open(os.path.join(d, "meta.json"), "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)

    # 2) 有字幕就直接抓字幕（最快、最准）
    has_sub = bool(meta["subtitles"] or meta["auto_captions"])
    if has_sub:
        run([
            "yt-dlp", "--no-warnings", "--skip-download",
            "--write-subs", "--write-auto-subs",
            "--sub-langs", "zh-Hans,zh-CN,zh,en,en-US,ja,ko",
            "--sub-format", "vtt", "--convert-subs", "vtt",
            "-o", os.path.join(d, "sub"), url,
        ])
        vtts = [f for f in os.listdir(d) if f.endswith(".vtt")]
        if vtts:
            from_parse = parse_vtt(os.path.join(d, vtts[0]))
            if from_parse.strip():
                with open(os.path.join(d, "subtitle.txt"), "w", encoding="utf-8") as f:
                    f.write(from_parse)
                print("SUBTITLE_OK")

    # 3) 没字幕就取音轨（32k 单声道，33 分钟大约 8MB）
    if not os.path.exists(os.path.join(d, "subtitle.txt")):
        run([
            "yt-dlp", "--no-warnings", "-f", "bestaudio/best",
            "-x", "--audio-format", "mp3", "--audio-quality", "7",
            "--postprocessor-args", "-ac 1 -ar 16000 -b:a 32k",
            "-o", os.path.join(d, "audio.%(ext)s"), url,
        ])
        print("AUDIO_OK")

    return 0


def parse_vtt(path: str) -> str:
    txt = open(path, encoding="utf-8", errors="ignore").read().replace("\r", "\n")
    blocks = re.split(r"\n\s*\n", txt)
    lines: list[str] = []
    prev = ""
    for b in blocks:
        if "-->" not in b:
            continue
        body = [ln for ln in b.split("\n") if ln.strip() and "-->" not in ln and not ln.strip().isdigit()]
        text = re.sub(r"<[^>]+>", "", " ".join(body))
        text = re.sub(r"\s+", " ", text).strip()
        if not text or text == prev:
            continue
        if prev and text.startswith(prev):  # 滚动字幕重复部分
            text = text[len(prev):].strip()
        if not text:
            continue
        lines.append(text)
        prev = text
    return "\n".join(lines)


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("usage: python fetch_video.py <url>")
        sys.exit(2)
    sys.exit(main(sys.argv[1]))
