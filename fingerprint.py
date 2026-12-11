"""縮圖指紋（pHash）：判斷盜版站的縮圖是不是 JAOfilm 的片，標題改掉也抓得到。

參考庫：從 WORK_MAIN 各作品的輸出資料夾（正片、預告、社群片段）每秒取 4 格，每格存 4 種裁切，
算 64 位元感知雜湊存進 fingerprints.db（獨立檔）。只增不重算（檔案路徑＋大小＋修改時間沒變就跳過）。
比對：候選縮圖算同樣的雜湊，跟參考庫比漢明距離，<= MATCH_BITS 算同一部。
只用 numpy＋PIL＋ffmpeg，不用 AI 看畫面。

  python3 fingerprint.py build     建或補參考庫（第一次會跑很久，用 jao-job 跑）
  python3 fingerprint.py stats     每部作品幾格
  python3 fingerprint.py match <圖片網址或檔案>
"""
import io
import re
import subprocess
import sys
from pathlib import Path

import numpy as np
import requests
from PIL import Image

import sqlite3

ROOT = Path("/Volumes/WORK_MAIN/02_PROJECTS")
FFMPEG = "/opt/homebrew/bin/ffmpeg"
FPS = 4                 # 2026-12-11 實測：快剪的片縮圖跟參考格差半秒就對不上，每秒 4 格才夠
MATCH_BITS = 10         # 第一關：指紋差 10 位元內入圍（單靠指紋會誤判：細節少的畫面跟什麼都像）
VERIFY_NCC = 0.75       # 第二關：回母檔抓那一格比像素相關度。2026-12-11 實測真的 0.80 到 0.98、不是的最高 0.55
MIN_STD = 10            # 幾乎單色的格（黑畫面、淡出）跟什麼都像，不收
VIDEO_EXT = {".mp4", ".mov", ".m4v"}
MIN_BYTES = 5 * 1024 * 1024
UA = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"}


FP_DB = Path(__file__).parent / "fingerprints.db"   # 獨立檔（約兩百萬筆），不撐大 tracker.db；*.db 已 gitignore


def _conn():
    c = sqlite3.connect(FP_DB, timeout=60)
    c.row_factory = sqlite3.Row
    return c


def _query(sql, args=()):
    with _conn() as c:
        return c.execute(sql, args).fetchall()


def _init():
    with _conn() as c:
        c.execute("CREATE TABLE IF NOT EXISTS fp_files (path TEXT PRIMARY KEY, size INTEGER, mtime REAL, code TEXT, frames INTEGER)")
        c.execute("CREATE TABLE IF NOT EXISTS fingerprints (code TEXT, path TEXT, t REAL, hash TEXT)")
        c.execute("CREATE INDEX IF NOT EXISTS fp_path ON fingerprints(path)")


# ── pHash ────────────────────────────────────────────────────────────────────
_N = 32
_DCT = np.array([[np.cos(np.pi * (2 * x + 1) * u / (2 * _N)) for x in range(_N)] for u in range(_N)])


def phash_gray32(px):
    """px：32×32 灰階陣列 → 64 位元雜湊（int）。DCT 取左上 8×8（去掉直流），比中位數。"""
    d = _DCT @ np.asarray(px, dtype=float) @ _DCT.T
    low = d[:8, :8].flatten()[1:]
    bits = low > np.median(low)
    bits = np.concatenate([[False], bits])
    return int("".join("1" if b else "0" for b in bits), 2)


def phash_image(img):
    return phash_gray32(np.asarray(img.convert("L").resize((_N, _N), Image.BICUBIC)))


def phash_variants(img):
    """候選縮圖：原圖＋去黑邊版。裁切的情況由參考庫那一側處理（REF_CROPS）。"""
    g = img.convert("L")
    w, h = g.size
    out = [g]
    box = g.point(lambda v: 255 if v > 24 else 0).getbbox()
    if box and (box[2] - box[0]) * (box[3] - box[1]) < w * h * 0.95:
        out.append(g.crop(box))
    return [phash_image(x) for x in out]


# 參考格另外存幾種裁切：縮圖常是原畫面中央裁 5%／10%，或 16:9 裁成 4:3（寬度剩 75%）
REF_CROPS = {"full": (0, 0), "c5": (0.05, 0.05), "c10": (0.10, 0.10), "w75": (0.125, 0)}
_GRAB = 128


def ref_hashes(px):
    """px：128×128 灰階（原畫面壓成正方形）→ {裁切名: 雜湊}。"""
    img = Image.fromarray(px)
    out = {}
    for name, (rx, ry) in REF_CROPS.items():
        c = img.crop((int(_GRAB * rx), int(_GRAB * ry), int(_GRAB * (1 - rx)), int(_GRAB * (1 - ry))))
        out[name] = phash_image(c)
    return out


# ── 參考庫 ───────────────────────────────────────────────────────────────────
def work_code(folder):
    """資料夾名 → 作品代號。JF_No10、TB_No15 直接用；舊資料夾「JAOfilm No4」「The boys-No10」換算。"""
    n = folder.strip()
    if re.fullmatch(r"(JF|TB)_No\d+.*", n):
        return n
    if n.lower() == "inappropriate-bts":
        return "BK_INAPPROPRIATE_BTS"
    m = re.fullmatch(r"(?i)jaofilm\s*no\.?\s*(\d+)(-bts)?", n)
    if m:
        return f"JF_No{m.group(1)}" + ("_BTS" if m.group(2) else "")
    m = re.fullmatch(r"(?i)the\s*boys-?\s*no\.?\s*(\d+)", n)
    if m:
        return f"TB_No{m.group(1)}"
    return None


def reference_videos():
    """回傳 [(代號, 影片路徑)]：各作品輸出資料夾（03_EXPORT 或 02-EXPORT）底下所有影片。"""
    out = []
    for base in [ROOT, ROOT / "PROJECT_ARCHIVE"]:
        if not base.exists():
            continue
        for d in sorted(base.iterdir()):
            code = work_code(d.name) if d.is_dir() else None
            if not code:
                continue
            for exp in ("03_EXPORT", "02-EXPORT"):
                for f in (d / exp).rglob("*") if (d / exp).exists() else []:
                    if f.suffix.lower() in VIDEO_EXT and not f.name.startswith("._") and f.stat().st_size >= MIN_BYTES:
                        out.append((code, f))
    return out


def frames(path):
    """ffmpeg 每秒取 FPS 格，縮成 128×128 灰階。回傳 [(秒, 陣列)]。"""
    cmd = [FFMPEG, "-v", "error", "-hwaccel", "videotoolbox", "-i", str(path),
           "-vf", f"fps={FPS},scale={_GRAB}:{_GRAB}:flags=bicubic", "-f", "rawvideo", "-pix_fmt", "gray", "-"]
    raw = subprocess.run(cmd, capture_output=True, timeout=3600).stdout
    n = len(raw) // (_GRAB * _GRAB)
    arr = np.frombuffer(raw[: n * _GRAB * _GRAB], dtype=np.uint8).reshape(n, _GRAB, _GRAB)
    return [(i / FPS, arr[i]) for i in range(n) if arr[i].std() >= MIN_STD]


def _another_build_running():
    """另一支 build 在跑（jao-job 或每週）就不要同時算：鎖檔＋找行程（舊版沒鎖檔的也擋得到）。"""
    import fcntl
    import os
    global _lock_fh
    _lock_fh = open(FP_DB.with_suffix(".lock"), "w")
    try:
        fcntl.flock(_lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return True
    r = subprocess.run(["pgrep", "-f", "fingerprint.py build"], capture_output=True, text=True)
    return any(int(x) != os.getpid() for x in r.stdout.split())


_lock_fh = None


def build(verbose=True):
    if _another_build_running():
        if verbose:
            print("另一支 build 正在跑，這次跳過")
        return
    _init()
    done = {r["path"]: (r["size"], r["mtime"]) for r in _query("SELECT path, size, mtime FROM fp_files")}
    vids = reference_videos()
    todo = [(c, f) for c, f in vids if done.get(str(f)) != (f.stat().st_size, f.stat().st_mtime)]
    if verbose:
        print(f"{len(vids)} 支影片，{len(todo)} 支要算")
    for i, (code, f) in enumerate(todo, 1):
        try:
            fr = frames(f)
        except Exception as e:
            print(f"  ✗ {f.name}: {e}")
            continue
        conn_rows = [(code, str(f), t, format(h, "016x")) for t, px in fr for h in set(ref_hashes(px).values())]
        with _conn() as conn:
            conn.execute("DELETE FROM fingerprints WHERE path=?", (str(f),))
            conn.executemany("INSERT INTO fingerprints (code, path, t, hash) VALUES (?,?,?,?)", conn_rows)
            st = f.stat()
            conn.execute("INSERT OR REPLACE INTO fp_files (path, size, mtime, code, frames) VALUES (?,?,?,?,?)",
                         (str(f), st.st_size, st.st_mtime, code, len(fr)))
        if verbose:
            print(f"  [{i}/{len(todo)}] {code} {f.name}: {len(fr)} 格", flush=True)


# ── 比對 ─────────────────────────────────────────────────────────────────────
_POP = np.array([bin(i).count("1") for i in range(256)], dtype=np.uint8)
_cache = None


def _refs():
    global _cache
    if _cache is None:
        _init()
        rows = _query("SELECT code, MIN(path) path, MIN(t) t, hash FROM fingerprints GROUP BY code, hash")
        hashes = np.array([int(r["hash"], 16) for r in rows], dtype=np.uint64)
        _cache = (hashes, rows)
    return _cache


def match_hash(h):
    """回傳 (距離, 代號, 影片路徑, 秒) 或 None（參考庫是空的）。"""
    hashes, rows = _refs()
    if not len(hashes):
        return None
    x = (hashes ^ np.uint64(h)).view(np.uint8).reshape(-1, 8)
    dist = _POP[x].sum(axis=1)
    i = int(dist.argmin())
    return int(dist[i]), rows[i]["code"], rows[i]["path"], rows[i]["t"]


def _gray(img, n=48):
    return np.asarray(img.convert("L").resize((n, n), Image.BILINEAR), dtype=float)


def _ncc(a, b):
    a = a - a.mean()
    b = b - b.mean()
    d = np.sqrt((a * a).sum() * (b * b).sum())
    return float((a * b).sum() / d) if d else 0.0


def verify(img, path, t):
    """第二關：從母檔抓第 t 秒那格，跟縮圖比像素相關度（含幾種裁切），回傳最高值；母檔不在回 None。"""
    if not Path(path).exists():
        return None
    png = subprocess.run([FFMPEG, "-v", "error", "-ss", str(t), "-i", str(path), "-frames:v", "1",
                          "-f", "image2", "-vcodec", "png", "-"], capture_output=True, timeout=60).stdout
    if not png:
        return None
    ref = Image.open(io.BytesIO(png))
    w, h = ref.size
    g = _gray(img)
    return max(_ncc(g, _gray(ref.crop((int(w * rx), int(h * ry), int(w * (1 - rx)), int(h * (1 - ry))))))
               for rx, ry in REF_CROPS.values())


def match_image_url(url, timeout=15):
    """下載縮圖（只收圖片、最多 3 MB）比對。回傳 {code, dist, ncc, match, path, t} 或 None。"""
    try:
        if url.startswith("http"):
            r = requests.get(url, headers=UA, timeout=timeout, stream=True)
            if r.status_code != 200 or not r.headers.get("content-type", "").startswith("image/"):
                return None
            data = r.raw.read(3 * 1024 * 1024 + 1, decode_content=True)
            if len(data) > 3 * 1024 * 1024:
                return None
            img = Image.open(io.BytesIO(data))
            img.load()
        else:
            img = Image.open(url)
        ms = sorted({m for m in (match_hash(h) for h in phash_variants(img)) if m})
    except Exception:
        return None
    if not ms:
        return None
    best = {"dist": ms[0][0], "code": ms[0][1], "path": ms[0][2], "t": ms[0][3], "ncc": None, "match": False}
    for dist, code, path, t in ms:
        if dist > MATCH_BITS:
            break
        try:
            n = verify(img, path, t)
        except Exception:
            n = None
        if n is not None and (best["ncc"] is None or n > best["ncc"]):
            best = {"dist": dist, "code": code, "path": path, "t": t, "ncc": round(n, 3), "match": n >= VERIFY_NCC}
    return best


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "stats"
    if cmd == "build":
        build()
    elif cmd == "match":
        print(match_image_url(sys.argv[2]))
    else:
        _init()
        for r in _query("SELECT code, COUNT(*) n, COUNT(DISTINCT path) v FROM fingerprints GROUP BY code ORDER BY code"):
            print(f"{r['code']:24} {r['n']:6} 格  {r['v']} 支影片")
