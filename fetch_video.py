#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""海外 runner 取件：有字幕直接取字幕，无字幕下载音轨并在本地转写，结果用 Contents API 写回仓库。

环境变量：
  TARGET_URL  视频链接
  MODE        auto（默认）/ audio（强制语音识别，用于验证无字幕路径）
  ASR_MODEL   whisper 模型（tiny/base/small/medium），默认 small
"""
import os, re, sys, json, time, base64, subprocess, pathlib, urllib.request

API  = "https://api.github.com"
TOK  = os.environ.get("GITHUB_TOKEN", "")
REPO = os.environ.get("GITHUB_REPOSITORY", "gp758181143/video-text-bot")
URL  = os.environ["TARGET_URL"].strip()
MODE = os.environ.get("MODE", "auto").lower()
ASR_MODEL = os.environ.get("ASR_MODEL", "small")
T0 = time.time()
HDRS = {"Authorization": f"Bearer {TOK}", "Accept": "application/vnd.github+json",
        "User-Agent": "video-text-bot"}


def log(*a):
    print(f"[{time.time()-T0:6.1f}s]", *a, flush=True)


def sh(cmd, timeout=1800):
    log("RUN", cmd[:160])
    p = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=timeout)
    if p.returncode != 0:
        print("STDERR:", p.stderr[-3000:], file=sys.stderr, flush=True)
    return p


def api_put(path, data: bytes, msg: str):
    sha = None
    try:
        req = urllib.request.Request(f"{API}/repos/{REPO}/contents/{path}", headers=HDRS)
        with urllib.request.urlopen(req, timeout=20) as r:
            sha = json.loads(r.read())["sha"]
    except Exception:
        pass
    body = {"message": msg, "content": base64.b64encode(data).decode(), "branch": "main"}
    if sha:
        body["sha"] = sha
    payload = json.dumps(body).encode()
    for attempt in range(3):
        try:
            req = urllib.request.Request(f"{API}/repos/{REPO}/contents/{path}", data=payload,
                                         method="PUT", headers={**HDRS, "Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read())
        except Exception as e:
            if attempt == 2:
                raise
            time.sleep(1)


def clean(text):
    text = re.sub(r"<[^>]+>", "", text)
    text = (text.replace("&amp;", "&").replace("&gt;", ">").replace("&lt;", "<")
                .replace("&#39;", "'").replace("&quot;", '"').replace("\u200b", ""))
    return re.sub(r"\s+", " ", text).strip()


def parse_vtt(path):
    raw = pathlib.Path(path).read_text(encoding="utf-8", errors="ignore").replace("\r", "\n")
    cues, cur = [], []
    for line in raw.splitlines():
        s = line.strip()
        if not s or s.startswith(("WEBVTT", "NOTE", "Kind:", "Language:")):
            continue
        if "-->" in s:
            if cur:
                cues.append(" ".join(cur)); cur = []
            continue
        if re.fullmatch(r"\d+", s):
            continue
        cur.append(s)
    if cur:
        cues.append(" ".join(cur))
    return [c for c in (clean(x) for x in cues) if c]


def parse_srt(path):
    raw = pathlib.Path(path).read_text(encoding="utf-8", errors="ignore").replace("\r", "\n")
    cues = []
    for b in re.split(r"\n\s*\n", raw):
        lines = [l.strip() for l in b.splitlines() if l.strip()]
        keep = [l for l in lines if "-->" not in l and not re.fullmatch(r"\d+", l)]
        if keep:
            c = clean(" ".join(keep))
            if c:
                cues.append(c)
    return cues


def dedupe(cues):
    out = []
    for c in cues:
        if not out:
            out.append(c); continue
        prev = out[-1]
        if c == prev or c in prev:
            continue
        if prev in c:                      # 滚动重复：只留增量
            inc = c.replace(prev, "", 1).strip()
            out[-1] = c
            continue
        out.append(c)
    return out


def sentences(text, min_words=7):
    words = text.split()
    sents, buf = [], []
    for i, w in enumerate(words):
        buf.append(w)
        nxt = words[i + 1] if i + 1 < len(words) else ""
        if len(buf) >= min_words and nxt[:1].isupper():
            sents.append(" ".join(buf)); buf = []
    if buf:
        sents.append(" ".join(buf))
    return [s if re.search(r"[.!?]$", s) else s + "." for s in sents]


def paragraphs(sents, per=4):
    out, cur = [], []
    for s in sents:
        cur.append(s)
        if len(cur) >= per:
            out.append(" ".join(cur)); cur = []
    if cur:
        out.append(" ".join(cur))
    return "\n\n".join(out)


def main():
    work = pathlib.Path("/tmp/work"); work.mkdir(exist_ok=True); os.chdir(work)
    sh("python3 -m pip install -q --disable-pip-version-check yt-dlp", timeout=600)

    info, subfile, cues, engine = {}, None, [], ""

    if MODE == "auto":
        sub_langs = "en.*,zh.*,zh-Hans.*,zh-Hant.*,en-orig"
        sh(f'yt-dlp --no-warnings --skip-download --write-subs --write-auto-subs '
           f'--sub-langs "{sub_langs}" --sub-format "vtt/srt/best" '
           f'--print-json -o "%(id)s.%(ext)s" "{URL}" > info.json')
        try:
            info = json.loads(pathlib.Path("info.json").read_text(encoding="utf-8", errors="ignore") or "{}")
        except Exception:
            info = {}
        cands = sorted([f for f in pathlib.Path(".").glob("*.vtt")] + [f for f in pathlib.Path(".").glob("*.srt")],
                       key=lambda f: f.stat().st_size, reverse=True)
        log("字幕候选:", [f.name for f in cands])
        if cands:
            subfile = cands[0]
            cues = parse_vtt(subfile) if subfile.suffix == ".vtt" else parse_srt(subfile)
            engine = f"subtitles:{subfile.name}"

    if not cues:
        log("走音轨 + 语音识别")
        sh(f'yt-dlp --no-warnings -f "bestaudio/best" --no-playlist -o "audio.%(ext)s" "{URL}"')
        audio = next(iter(sorted(pathlib.Path(".").glob("audio.*"))), None)
        if audio is None:
            raise SystemExit("音频下载失败")
        log("音频:", audio.name, f"{audio.stat().st_size/1e6:.1f}MB")
        sh("python3 -m pip install -q --disable-pip-version-check faster-whisper", timeout=900)
        from faster_whisper import WhisperModel
        m = WhisperModel(ASR_MODEL, device="cpu", compute_type="int8", cpu_threads=4)
        segs, meta_info = m.transcribe(str(audio), vad_filter=True, beam_size=1,
                                       condition_on_previous_text=False)
        cues = []
        for s in segs:
            t = s.text.strip()
            if t:
                cues.append(t)
        engine = f"whisper:{ASR_MODEL}"
        log("识别段数:", len(cues), "语言:", getattr(meta_info, "language", "?"))

    if not cues:
        raise SystemExit("没有拿到文本")

    vid = str(info.get("id") or "").strip()
    if not vid:
        vid = re.sub(r"\W+", "", URL.rstrip("/").split("/")[-1])[:24] or "video"

    text = re.sub(r"\s+", " ", " ".join(dedupe(cues))).strip()
    body = paragraphs(sentences(text))

    meta = {
        "id": vid, "url": URL,
        "title": info.get("title") or "",
        "author": info.get("uploader") or info.get("channel") or "",
        "duration": info.get("duration"),
        "engine": engine,
        "chars": len(body), "words": len(body.split()),
        "elapsed_s": round(time.time() - T0, 1),
    }
    msg = f"fetch: {vid}"
    api_put(f"out/{vid}/subtitle.txt", body.encode("utf-8"), msg)
    api_put(f"out/{vid}/meta.json", json.dumps(meta, ensure_ascii=False, indent=2).encode(), msg)
    log("完成", json.dumps(meta, ensure_ascii=False))
    print("DONE_JSON " + json.dumps(meta, ensure_ascii=False))


if __name__ == "__main__":
    main()
