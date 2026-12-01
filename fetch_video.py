#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""海外 runner 取件：有字幕直接取字幕，无字幕下载音轨并在本地转写，结果用 Contents API 写回仓库。

环境变量：
  TARGET_URL  视频链接
  MODE        auto（默认）/ audio（强制语音识别，用于验证无字幕路径）
  ASR_MODEL   whisper 模型（tiny/base/small/medium），默认 small
"""
import os, re, sys, json, time, base64, subprocess, pathlib, urllib.request, urllib.error

API  = "https://api.github.com"
TOK  = os.environ.get("GITHUB_TOKEN", "")
REPO = os.environ.get("GITHUB_REPOSITORY", "gp758181143/video-text-bot")
URL  = os.environ["TARGET_URL"].strip()
MODE = os.environ.get("MODE", "auto").lower()
ASR_MODEL = os.environ.get("ASR_MODEL", "base")
ASR_LANG = os.environ.get("ASR_LANG", "auto")
T0 = time.time()
HDRS = {"Authorization": f"Bearer {TOK}", "Accept": "application/vnd.github+json",
        "User-Agent": "video-text-bot"}


def log(*a):
    print(f"[{time.time()-T0:6.1f}s]", *a, flush=True)


def sh(cmd, timeout=1800):
    log("RUN", cmd[:160])
    p = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=timeout)
    if p.stdout.strip():
        print("OUT:", p.stdout.strip()[-1200:], flush=True)
    if p.returncode != 0:
        print("STDERR:", p.stderr[-1500:], file=sys.stderr, flush=True)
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



def is_youtube(u):
    return ("youtube.com" in u) or ("youtu.be" in u)


def yt_id(u):
    m = re.search(r"(?:v=|youtu\.be/|/shorts/|/embed/)([0-9A-Za-z_-]{11})", u)
    return m.group(1) if m else ""


def cookies_args():
    b64 = os.environ.get("COOKIES_B64", "").strip()
    if not b64:
        return ""
    p = pathlib.Path("/tmp/cookies.txt")
    p.write_bytes(base64.b64decode(b64))
    return f'--cookies "{p}"'


def try_ytdlp_subs(u):
    """依次换客户端身份试：默认 → tv → android_vr → mweb（YouTube 封机房 IP 时的常见解法）。"""
    for client in ["", "tv", "android_vr", "mweb"]:
        for f in pathlib.Path(".").glob("*.vtt"):
            f.unlink()
        for f in pathlib.Path(".").glob("*.srt"):
            f.unlink()
        for f in pathlib.Path(".").glob("info.json"):
            f.unlink()
        ea = f'--extractor-args "youtube:player_client={client}"' if client else ""
        p = sh(f'yt-dlp --no-warnings --skip-download --write-subs --write-auto-subs {cookies_args()} '
               f'{ea} --sub-langs "en.*,zh.*,zh-Hans.*,zh-Hant.*,en-orig" --sub-format "vtt/srt/best" '
               f'--print-json -o "%(id)s.%(ext)s" "{u}" > info.json')
        info = {}
        try:
            info = json.loads(pathlib.Path("info.json").read_text(encoding="utf-8", errors="ignore") or "{}")
        except Exception:
            info = {}
        cands = sorted([f for f in pathlib.Path(".").glob("*.vtt")] + [f for f in pathlib.Path(".").glob("*.srt")],
                       key=lambda f: f.stat().st_size, reverse=True)
        log(f"客户端[{client or 'default'}] 字幕:", [f.name for f in cands], "| info:", bool(info))
        if cands:
            return info, cands[0]
    return info if "info" in dir() else {}, None


def try_transcript_api(u):
    """YouTube 专用：不下载视频，直接拿官方字幕。"""
    vid = yt_id(u)
    if not vid:
        return []
    sh("python3 -m pip install -q --disable-pip-version-check youtube-transcript-api", timeout=300)
    code = """
import json
from youtube_transcript_api import YouTubeTranscriptApi
vid = "__VID__"
items = None
try:
    api = YouTubeTranscriptApi()
    for t in api.list(vid):
        try:
            items = [{"t": s.text} for s in t.fetch()]
            print("OK", t.language_code); break
        except Exception as e:
            print("skip", t.language_code, e)
except Exception as e:
    print("legacy", e)
    try:
        for t in YouTubeTranscriptApi.list_transcripts(vid):
            try:
                items = [{"t": s["text"]} for s in t.fetch()]
                print("OK", t.language_code); break
            except Exception as e2:
                print("skip2", e2)
    except Exception as e3:
        print("FAIL", e3)
print("JSON::", json.dumps(items or [], ensure_ascii=False))
""".replace("__VID__", vid)
    pathlib.Path("t.py").write_text(code)
    r = sh("python3 t.py")
    m = re.search(r"JSON::\s*(\[.*\])", r.stdout, re.S)
    if not m:
        return []
    try:
        items = json.loads(m.group(1))
    except Exception:
        return []
    return [it["t"].strip() for it in items if it.get("t", "").strip()]


PIPED = ["https://pipedapi.kavin.rocks", "https://pipedapi.adminforge.de", "https://api.piped.private.coffee"]


def try_piped(u):
    """YouTube 专用备用通道：公共服务实例，能取字幕和音频直链。"""
    vid = yt_id(u)
    if not vid:
        return [], None
    for base in PIPED:
        try:
            req = urllib.request.Request(f"{base}/streams/{vid}", headers={"User-Agent": "Mozilla/5.0"})
            j = json.loads(urllib.request.urlopen(req, timeout=20).read())
            subs = j.get("subtitles") or []
            if subs:
                su = subs[0].get("url", "")
                if su.startswith("/"):
                    su = base + su
                try:
                    r2 = urllib.request.Request(su, headers={"User-Agent": "Mozilla/5.0"})
                    data = urllib.request.urlopen(r2, timeout=25).read().decode("utf-8", "ignore")
                    pathlib.Path("piped.vtt").write_text(data, encoding="utf-8")
                    cues = parse_vtt("piped.vtt")
                    log(f"piped {base} 字幕段:", len(cues))
                    if cues:
                        return cues, None
                except Exception as e:
                    log("piped 字幕拉取失败", e)
            auds = j.get("audioStreams") or []
            if auds:
                for a in auds:
                    try:
                        ar = urllib.request.Request(a["url"], headers={"User-Agent": "Mozilla/5.0", "Referer": base})
                        with urllib.request.urlopen(ar, timeout=120) as resp:
                            ext = ".m4a"
                            pathlib.Path("audio" + ext).write_bytes(resp.read())
                        log(f"piped {base} 音频下载成功", pathlib.Path("audio.m4a").stat().st_size // 1024, "KB")
                        return [], pathlib.Path("audio.m4a")
                    except Exception as e:
                        log("piped 音频失败", e)
        except Exception as e:
            log(f"piped {base} 不可用:", e)
    return [], None




INV_FIXED = ["https://inv.nadeko.net", "https://yt.chocolatemoo53.com"]


def http_get(url, timeout=15, hdr=None):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0", **(hdr or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def inv_instances():
    out = list(INV_FIXED)
    try:
        lst = json.loads(http_get("https://api.invidious.io/instances.json?pretty=1", timeout=12).decode())
        for name, meta in lst:
            if not isinstance(meta, dict):
                continue
            uri = meta.get("uri", "")
            if not uri or not uri.startswith("https"):
                continue
            api = (meta.get("api") or True) is not False
            if api and uri not in out:
                out.append(uri)
            if len(out) >= 10:
                break
    except Exception as e:
        log("实例列表拉取失败", e)
    return out


INV_USED = {"base": None}


def try_invidious(u):
    """YouTube 备用通道：Invidious 公共实例（带 local=true 代理，绕过机房 IP 封锁）。"""
    vid = yt_id(u)
    if not vid:
        return [], None
    for base in inv_instances():
        base = base.rstrip("/")
        try:
            caps = json.loads(http_get(f"{base}/api/v1/captions/{vid}", timeout=12).decode()).get("captions") or []
        except Exception as e:
            log(f"invidious {base} 字幕列表失败:", str(e)[:60])
            caps = []
        if caps:
            best = next((c for c in caps if (c.get("languageCode") or "").startswith("en")), None)
            best = best or next((c for c in caps if (c.get("languageCode") or "").startswith("zh")), None) or caps[0]
            cu = best.get("url", "")
            if cu.startswith("/"):
                cu = base + cu
            try:
                raw = http_get(cu, timeout=25).decode("utf-8", "ignore")
                pathlib.Path("inv.vtt").write_text(raw, encoding="utf-8")
                cues = parse_vtt("inv.vtt")
                if cues:
                    log(f"invidious {base} 字幕成功:", len(cues), best.get("label"))
                    INV_USED["base"] = base
                    return cues, None
            except Exception as e:
                log(f"invidious {base} 字幕下载失败:", str(e)[:60])
        # 没字幕 → 取音轨（local=true 走实例代理）
        try:
            vj = json.loads(http_get(f"{base}/api/v1/videos/{vid}", timeout=20).decode())
            auds = [f for f in vj.get("adaptiveFormats", [])
                    if "audio" in (f.get("type") or "") and f.get("url")]
            if not auds:
                continue
            auds.sort(key=lambda f: f.get("bitrate") or 0, reverse=True)
            au = auds[0]["url"] + ("&local=true" if "?" in auds[0]["url"] else "?local=true")
            with urllib.request.urlopen(urllib.request.Request(au, headers={"User-Agent": "Mozilla/5.0"}),
                                        timeout=180) as resp:
                pathlib.Path("audio.m4a").write_bytes(resp.read())
            log(f"invidious {base} 音轨成功:", pathlib.Path("audio.m4a").stat().st_size // 1024, "KB")
            return [], pathlib.Path("audio.m4a")
        except Exception as e:
            log(f"invidious {base} 音轨失败:", str(e)[:60])
    return [], None


def probe(u):
    """一次性诊断：哪些第三方通道在该机房 IP 上真的可用。"""
    import urllib.error
    vid = yt_id(u) or "aircAruvnKk"
    UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131 Safari/537.36"}

    def get(url, data=None, hdr=None, timeout=12):
        req = urllib.request.Request(url, data=(json.dumps(data).encode() if data else None),
                                     headers={**UA, **(hdr or {})})
        return urllib.request.urlopen(req, timeout=timeout).read().decode("utf-8", "ignore")

    def report(name, ok, extra=""):
        print(f"PROBE {name}: {'OK' if ok else 'FAIL'} {extra}"[:300], flush=True)

    # 1 notegpt
    try:
        r = get(f"https://notegpt.io/api/v2/video-transcript?platform=youtube&video_id={vid}")
        j = json.loads(r); n = len(j.get("data", {}).get("transcripts", {}).get("transcripts", []) or [])
        report("notegpt", n > 0, f"seg={n}")
    except Exception as e:
        report("notegpt", False, str(e)[:80])

    # 2 tactiq
    try:
        r = get("https://tactiq-apps-prod.tactiq.io/transcript",
                data={"videoUrl": f"https://www.youtube.com/watch?v={vid}", "langCode": "en"})
        n = len(json.loads(r).get("captions", []) or [])
        report("tactiq", n > 0, f"seg={n}")
    except Exception as e:
        report("tactiq", False, str(e)[:80])

    # 3 kome
    try:
        r = get("https://kome.ai/api/transcript", data={"video_id": f"https://www.youtube.com/watch?v={vid}", "format": True},
                hdr={"Content-Type": "application/json"})
        report("kome", len(r) > 200, f"len={len(r)}")
    except Exception as e:
        report("kome", False, str(e)[:80])

    # 4 cobalt 实例（只要音轨）
    for inst in ["https://cobalt-api.kwiatekmiki.com", "https://co.eepy.today", "https://api.cobalt.tools"]:
        try:
            r = get(inst + "/", data={"url": f"https://www.youtube.com/watch?v={vid}", "downloadMode": "audio"},
                    hdr={"Content-Type": "application/json", "Accept": "application/json"})
            j = json.loads(r); report(f"cobalt:{inst}", j.get("status") in ("tunnel", "redirect", "stream"), str(j.get("status")) + " " + str(j.get("url", ""))[:40])
        except Exception as e:
            report(f"cobalt:{inst}", False, str(e)[:80])

    # 5 invidious 实例字幕
    try:
        lst = json.loads(get("https://api.invidious.io/instances.json?pretty=1", timeout=15))
        ok = 0
        for name, meta in lst[:12]:
            try:
                base = meta.get("uri") if isinstance(meta, dict) else None
                if not base:
                    continue
                r = get(f"{base}/api/v1/captions/{vid}", timeout=8)
                if "captions" in r or len(r) > 50:
                    ok += 1
                    report(f"invidious:{base}", True, f"len={len(r)}")
                    if ok >= 2:
                        break
            except Exception:
                continue
        report("invidious-total", ok > 0, f"ok={ok}")
    except Exception as e:
        report("invidious-list", False, str(e)[:80])

    # 6 直接 timedtext
    try:
        r = get(f"https://www.youtube.com/api/timedtext?lang=en&v={vid}")
        report("timedtext", len(r) > 100, f"len={len(r)}")
    except Exception as e:
        report("timedtext", False, str(e)[:80])


def main():
    work = pathlib.Path("/tmp/work"); work.mkdir(exist_ok=True); os.chdir(work)
    sh("python3 -m pip install -q --disable-pip-version-check yt-dlp", timeout=600)

    info, cues, engine, audio = {}, [], "", None

    if MODE == "env":
        sh("python3 -V; which python3; python3 -m pip -V")
        r = sh("python3 -m pip install faster-whisper 2>&1 | tail -25", timeout=900)
        print("RC", r.returncode)
        sh("python3 -c 'import faster_whisper, sys; print(\"IMPORT OK\", sys.executable)'")
        return

    if MODE == "probe":
        probe(URL)
        return

    if MODE in ("auto", "subs"):
        if is_youtube(URL):
            cues = try_transcript_api(URL)          # 最快：官方字幕接口
            if cues:
                engine = "yt-transcript-api"
                log("transcript-api 成功，段数:", len(cues))
        if not cues and is_youtube(URL):
            log("试 Invidious 公共实例")
            cues, audio = try_invidious(URL)
            if cues:
                engine = "invidious:subs"
        if not cues:
            info, subfile = try_ytdlp_subs(URL)
            if subfile:
                cues = parse_vtt(subfile) if subfile.suffix == ".vtt" else parse_srt(subfile)
                engine = f"subtitles:{subfile.name}"
        if not cues and is_youtube(URL):
            log("试 Piped 公共实例")
            cues, audio = try_piped(URL)
            if cues:
                engine = "piped:subs"

    if not cues and MODE != "subs":
        log("走音轨 + 语音识别")
        if audio is None and is_youtube(URL):
            c2, a2 = try_invidious(URL)      # YouTube 先走实例代理，避开被封的机房 IP
            if c2:
                cues, engine = c2, "invidious:subs"
            if a2:
                audio = a2
        if audio is None and not cues:
            for client in ["", "tv", "android_vr", "mweb"]:
                ea = f'--extractor-args "youtube:player_client={client}"' if client else ""
                sh(f'yt-dlp --no-warnings -f "bestaudio/best" --no-playlist '
                   f'--concurrent-fragments 16 --retries 5 {cookies_args()} {ea} '
                   f'-o "audio.%(ext)s" "{URL}"')
                audio = next(iter(sorted(pathlib.Path(".").glob("audio.*"))), None)
                if audio:
                    log(f"音轨成功 客户端[{client or 'default'}]")
                    break
        if audio is None and is_youtube(URL):
            _, audio = try_invidious(URL)
        if audio is None and is_youtube(URL):
            _, audio = try_piped(URL)
        if audio is None:
            raise SystemExit("音轨下载失败（该平台在海外机器上也拿不到）")
        log("音频:", audio.name, f"{audio.stat().st_size/1e6:.1f}MB")
        venv = "/tmp/venv"
        sh(f"python3 -m venv {venv}", timeout=300)
        sh(f"{venv}/bin/pip install -q --upgrade pip", timeout=300)
        sh(f"{venv}/bin/pip install -q faster-whisper \"av<16\"", timeout=900)
        pathlib.Path("asr.py").write_text('''
import json, sys
from faster_whisper import WhisperModel
audio, model, lang = sys.argv[1], sys.argv[2], sys.argv[3]
m = WhisperModel(model, device="cpu", compute_type="int8", cpu_threads=4)
kw = {} if lang == "auto" else {"language": lang}
segs, info = m.transcribe(audio, vad_filter=True, beam_size=1, condition_on_previous_text=False, **kw)
out = [s.text.strip() for s in segs if s.text.strip()]
json.dump({"lang": getattr(info, "language", "?"), "segs": out}, open("asr.json", "w"), ensure_ascii=False)
print("ASR_SEGS", len(out), "LANG", getattr(info, "language", "?"))
''')
        r = sh(f'{venv}/bin/python asr.py "{audio}" {ASR_MODEL} {ASR_LANG}', timeout=7200)
        if r.returncode != 0:
            raise SystemExit("语音识别失败")
        j = json.loads(pathlib.Path("asr.json").read_text(encoding="utf-8"))
        cues = j["segs"]
        engine = f"whisper:{ASR_MODEL}:{j.get('lang')}"
        log("识别段数:", len(cues), "语言:", j.get("lang"))

    if not cues:
        raise SystemExit("没有拿到文本")

    vid = str(info.get("id") or "").strip()
    if not info.get("title") and INV_USED["base"]:
        try:
            vj = json.loads(http_get(f"{INV_USED['base']}/api/v1/videos/{vid}", timeout=12).decode())
            info = {"id": vid, "title": vj.get("title") or "", "uploader": vj.get("author") or "",
                    "duration": vj.get("lengthSeconds")}
        except Exception as e:
            log("元信息补齐失败", e)
    if not vid:
        vid = yt_id(URL) or re.sub(r"\W+", "", URL.rstrip("/").split("/")[-1])[:24] or "video"

    text = re.sub(r"\s+", " ", " ".join(dedupe(cues))).strip()
    body = paragraphs(sentences(text))

    meta = {"id": vid, "url": URL, "title": info.get("title") or "",
            "author": info.get("uploader") or info.get("channel") or "",
            "duration": info.get("duration"), "engine": engine,
            "chars": len(body), "words": len(body.split()),
            "elapsed_s": round(time.time() - T0, 1)}
    msg = f"fetch: {vid}"
    api_put(f"out/{vid}/subtitle.txt", body.encode("utf-8"), msg)
    api_put(f"out/{vid}/meta.json", json.dumps(meta, ensure_ascii=False, indent=2).encode(), msg)
    log("完成", json.dumps(meta, ensure_ascii=False))
    print("DONE_JSON " + json.dumps(meta, ensure_ascii=False))


if __name__ == "__main__":
    main()
