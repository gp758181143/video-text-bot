#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""无字幕视频的分段并行转写：prep（切片）/ asr（单片识别）/ merge（合并出稿）。

环境变量：
  STAGE=prep|asr|merge
  TARGET_URL        视频链接
  CHUNK_INDEX       仅 asr 阶段，切片序号
  ASR_MODEL         默认按语言自动选（en→base.en，其他→small）
  ASR_LANG          en / zh / auto
  CHUNK_SEC         每片目标秒数，默认 300（5 分钟）
"""
import os, re, json, time, base64, pathlib, subprocess, sys, urllib.request

API  = "https://api.github.com"
TOK  = os.environ.get("GITHUB_TOKEN", "")
REPO = os.environ.get("GITHUB_REPOSITORY", "gp758181143/video-text-bot")
URL  = os.environ.get("TARGET_URL", "").strip()
STAGE = os.environ.get("STAGE", "prep").lower()
IDX  = os.environ.get("CHUNK_INDEX", "0")
LANG = os.environ.get("ASR_LANG", "auto").lower()
MODEL = os.environ.get("ASR_MODEL", "")
CHUNK_SEC = int(os.environ.get("CHUNK_SEC", "200"))
ASR_MAX = int(os.environ.get("ASR_MAX", "20"))
T0 = time.time()
HDRS = {"Authorization": f"Bearer {TOK}", "Accept": "application/vnd.github+json",
        "User-Agent": "video-text-bot"}


def log(*a):
    print(f"[{time.time()-T0:6.1f}s]", *a, flush=True)


def sh(cmd, timeout=1800):
    log("RUN", cmd[:150])
    p = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=timeout)
    if p.stdout.strip():
        print("OUT:", p.stdout.strip()[-600:], flush=True)
    if p.returncode != 0:
        print("STDERR:", p.stderr[-1200:], file=sys.stderr, flush=True)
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
    for _ in range(3):
        try:
            req = urllib.request.Request(f"{API}/repos/{REPO}/contents/{path}",
                                         data=json.dumps(body).encode(), method="PUT",
                                         headers={**HDRS, "Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read())
        except Exception:
            time.sleep(1)


def yt_id(u):
    m = re.search(r"(?:v=|youtu\.be/|/shorts/)([0-9A-Za-z_-]{11})", u)
    return m.group(1) if m else ""


def is_youtube(u):
    return ("youtube.com" in u) or ("youtu.be" in u)


def video_key():
    vid = yt_id(URL)
    if vid:
        return vid
    m = re.search(r"/status/(\d+)", URL)          # X：用推文 ID 前半段
    if m:
        return m.group(1)[-12:]
    return re.sub(r"\W+", "", URL.rstrip("/").split("/")[-1])[:24] or "video"


def clean(t):
    t = re.sub(r"<[^>]+>", "", t)
    return re.sub(r"\s+", " ", t).strip()


# ---------------- prep ----------------
def stage_prep():
    import wave
    work = pathlib.Path("/tmp/work"); work.mkdir(exist_ok=True); os.chdir(work)
    sh("python3 -m pip install -q --break-system-packages yt-dlp 'av<16'", timeout=600)

    # 1) 下音轨
    audio = None
    for client in ["", "tv", "android_vr", "mweb"]:
        ea = f'--extractor-args "youtube:player_client={client}"' if client else ""
        sh(f'yt-dlp --no-warnings -f "bestaudio/best" --no-playlist --concurrent-fragments 16 '
           f'--retries 5 {ea} -o "audio.%(ext)s" "{URL}"')
        audio = next(iter(sorted(pathlib.Path(".").glob("audio.*"))), None)
        if audio:
            break
    if audio is None and is_youtube(URL):
        audio = inv_audio()
    if audio is None:
        raise SystemExit("音轨下载失败")

    meta = {"id": video_key(), "url": URL, "engine": "whisper-parallel"}
    sh(f'yt-dlp --no-warnings --skip-download --print-json "{URL}" > info.json')
    try:
        j = json.loads(pathlib.Path("info.json").read_text(encoding="utf-8", errors="ignore") or "{}")
        meta.update({"title": j.get("title") or "", "author": j.get("uploader") or "",
                     "duration": j.get("duration")})
    except Exception:
        pass

    # 2) 在独立 venv 里解码成 16k 单声道 PCM 并按时间切片（系统 python 未必装得上 av）
    venv = "/tmp/venv"
    sh(f"python3 -m venv {venv}", timeout=300)
    sh(f"{venv}/bin/pip install -q --upgrade pip", timeout=300)
    sh(f'{venv}/bin/pip install -q "av<16" numpy faster-whisper', timeout=900)
    pathlib.Path("decode.py").write_text('''
import sys, wave, pathlib
import av
def fb(f):
    try:
        return f.to_ndarray().tobytes()
    except Exception:
        return bytes(f.planes[0])
src, chunk_sec = sys.argv[1], int(sys.argv[2])
pcm = bytearray()
with av.open(src) as container:
    st = container.streams.audio[0]
    rs = av.AudioResampler(format="s16", layout="mono", rate=16000)
    for frame in container.decode(st):
        for f in rs.resample(frame):
            pcm += fb(f)
    for f in rs.resample(None):
        pcm += fb(f)
total = len(pcm) // 2
dur = total / 16000
n = max(1, min(int(__import__("os").environ.get("ASR_MAX", "20")), -(-int(dur) // chunk_sec)))
per = -(-total // n)
pathlib.Path("chunks").mkdir(exist_ok=True)
for i in range(n):
    a, b = i * per, min((i + 1) * per, total)
    w = wave.open(f"chunks/chunk_{i:03d}.wav", "wb")
    w.setnchannels(1); w.setsampwidth(2); w.setframerate(16000)
    w.writeframes(bytes(pcm[a * 2:b * 2]))
    w.close()
print(f"DUR {dur:.1f} N {n} PER {dur/n:.1f}")
''')
    r = sh(f'{venv}/bin/python decode.py "{audio}" {CHUNK_SEC}', timeout=1800)
    if r.returncode != 0 or not re.search(r"DUR ", r.stdout):
        raise SystemExit("音轨解码/切片失败")
    m = re.search(r"DUR ([\d.]+) N (\d+) PER ([\d.]+)", r.stdout)
    dur, n = float(m.group(1)), int(m.group(2))
    meta["duration"] = meta.get("duration") or round(dur, 1)
    log("音频时长:", round(dur, 1), "秒，切", n, "片，每片约", round(dur / n, 1), "秒")
    pathlib.Path("chunks/meta.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    pathlib.Path("chunks/index.json").write_text(json.dumps(list(range(n))), encoding="utf-8")
    log("切片完成:", n, "片，每片约", round(dur / n, 1), "秒")

    # 3) 预下载 ASR 模型，随 artifact 分发（省掉每个并行 job 各下一遍模型）
    mpath = pathlib.Path("/tmp/model"); mpath.mkdir(exist_ok=True)
    pathlib.Path("dl_model.py").write_text('''
import sys, shutil, pathlib
name, dst = sys.argv[1], sys.argv[2]
try:
    from faster_whisper.utils import download_model
    p = download_model(name, cache_dir="/tmp/hfcache")
    for f in pathlib.Path(p).rglob("*"):
        if f.is_file(): shutil.copy2(f, dst)
    print("MODEL_OK", p)
except Exception as e:
    print("MODEL_FAIL", str(e)[:200])
''')
    want = MODEL or ("distil-small.en" if LANG == "en" else "small")
    sh(f'{venv}/bin/python dl_model.py "{want}" "{mpath}"', timeout=900)
    if not any(mpath.iterdir()):
        sh(f'{venv}/bin/python dl_model.py "small" "{mpath}"', timeout=900)
    log("模型预下载完成:", want, "文件数", len(list(mpath.iterdir())))

    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a") as f:
            f.write(f"chunks={json.dumps(list(range(n)))}\n")
            f.write(f"meta={meta['id']}\n")


def inv_audio():
    """YouTube 音轨：Invidious 实例代理。"""
    base_list = ["https://inv.nadeko.net", "https://yt.chocolatemoo53.com"]
    vid = yt_id(URL)
    for base in base_list:
        try:
            r = urllib.request.Request(f"{base}/api/v1/videos/{vid}", headers={"User-Agent": "Mozilla/5.0"})
            j = json.loads(urllib.request.urlopen(r, timeout=20).read())
            auds = [f for f in j.get("adaptiveFormats", []) if "audio" in (f.get("type") or "") and f.get("url")]
            if not auds:
                continue
            auds.sort(key=lambda f: f.get("bitrate") or 0, reverse=True)
            u = auds[0]["url"] + ("&local=true" if "?" in auds[0]["url"] else "?local=true")
            with urllib.request.urlopen(urllib.request.Request(u, headers={"User-Agent": "Mozilla/5.0"}),
                                        timeout=300) as resp:
                pathlib.Path("audio.m4a").write_bytes(resp.read())
            log("invidious 音轨成功", base)
            return pathlib.Path("audio.m4a")
        except Exception as e:
            log("invidious 音轨失败", base, str(e)[:80])
    return None


# ---------------- asr ----------------
def stage_asr():
    work = pathlib.Path("/tmp/work"); work.mkdir(exist_ok=True); os.chdir(work)
    i = int(IDX)
    log("CPUS", os.cpu_count())
    wav = pathlib.Path(f"chunks/chunk_{i:03d}.wav")
    if not wav.exists():
        log(f"缺切片 {wav}，本片跳过"); raise SystemExit(0)
    venv = "/tmp/venv"
    sh(f"python3 -m venv {venv}", timeout=300)
    sh(f"{venv}/bin/pip install -q --upgrade pip", timeout=300)
    sh(f"{venv}/bin/pip install -q faster-whisper 'av<16'", timeout=600)
    model = "/tmp/model" if pathlib.Path("/tmp/model/model.bin").exists() else (MODEL or "small")
    pathlib.Path("run_asr.py").write_text('''
import json, sys
from faster_whisper import WhisperModel
wav, model, lang = sys.argv[1], sys.argv[2], sys.argv[3]
import os
m = WhisperModel(model, device="cpu", compute_type="int8", cpu_threads=min(4, os.cpu_count() or 1))
kw = {} if lang == "auto" else {"language": lang}
segs, info = m.transcribe(wav, vad_filter=False, beam_size=1, condition_on_previous_text=False, **kw)
out = [s.text.strip() for s in segs if s.text.strip()]
json.dump({"lang": getattr(info, "language", "?"), "segs": out},
          open("part.json", "w", encoding="utf-8"), ensure_ascii=False)
print("SEGS", len(out), "LANG", getattr(info, "language", "?"))
''')
    r = sh(f'{venv}/bin/python run_asr.py "{wav}" {model} {LANG}', timeout=1800)
    if r.returncode != 0:
        raise SystemExit("识别失败")
    j = json.loads(pathlib.Path("part.json").read_text(encoding="utf-8"))
    pathlib.Path("parts").mkdir(exist_ok=True)
    pathlib.Path(f"parts/chunk_{i:03d}.txt").write_text("\n".join(j["segs"]), encoding="utf-8")
    log("第", i, "片完成，段数", len(j["segs"]), "语言", j.get("lang"))


# ---------------- merge ----------------
def sentences(text, min_words=7):
    words = text.split()
    sents, buf = [], []
    for k, w in enumerate(words):
        buf.append(w)
        nxt = words[k + 1] if k + 1 < len(words) else ""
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


def stage_merge():
    work = pathlib.Path("/tmp/work"); work.mkdir(exist_ok=True); os.chdir(work)
    meta = {}
    mp = pathlib.Path("chunks/meta.json")
    if mp.exists():
        meta = json.loads(mp.read_text(encoding="utf-8"))
    parts = sorted(pathlib.Path("parts").glob("chunk_*.txt"))
    if not parts:
        log("无识别片段，跳过合并"); return
    lines = []
    for f in parts:
        lines += [clean(x) for x in f.read_text(encoding="utf-8").splitlines() if x.strip()]
    # 去相邻重复（片与片之间有重叠）
    ded = []
    for x in lines:
        if not ded or x != ded[-1]:
            ded.append(x)
    text = re.sub(r"\s+", " ", " ".join(ded)).strip()
    body = paragraphs(sentences(text))
    vid = meta.get("id") or video_key()
    out = {"id": vid, "url": URL, "title": meta.get("title", ""), "author": meta.get("author", ""),
           "duration": meta.get("duration"), "engine": meta.get("engine", "whisper-parallel"),
           "parts": len(parts), "chars": len(body), "words": len(body.split()),
           "elapsed_s": round(time.time() - T0, 1)}
    api_put(f"out/{vid}/subtitle.txt", body.encode("utf-8"), f"fetch-asr: {vid}")
    api_put(f"out/{vid}/meta.json", json.dumps(out, ensure_ascii=False, indent=2).encode(), f"fetch-asr: {vid}")
    log("合并完成", json.dumps(out, ensure_ascii=False))
    print("DONE_JSON " + json.dumps(out, ensure_ascii=False))


if __name__ == "__main__":
    {"prep": stage_prep, "asr": stage_asr, "merge": stage_merge}[STAGE]()
