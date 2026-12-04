#!/usr/bin/env python3
"""Параллельная загрузка файлов с Hugging Face по диапазонам (Range) с докачкой и проверкой sha256.

Зачем: до HF скорость режется на соединение (gpu-сервер: 1.2 МБ/с на поток, 39 МБ/с на 8 потоках),
а hf download качает один файл одним потоком, xet там вообще стоит.

    pdl.py REPO REV DEST_DIR FILE [FILE...] [--conns 16]

Каждый FILE — путь в репозитории; кладётся в DEST_DIR/FILE. Размер и sha256 берутся из API HF на REV,
готовые куски отмечаются в DEST_DIR/FILE.parts, так что повторный запуск докачивает. Только stdlib.
"""
import argparse
import concurrent.futures as cf
import hashlib
import json
import os
import sys
import time
import urllib.parse
import urllib.request

CHUNK = 64 * 1024 * 1024
RETRIES = 8
HF = "https://huggingface.co"


def file_info(repo, rev, path):
    url = f"{HF}/api/models/{repo}/paths-info/{rev}"
    data = urllib.parse.urlencode({"paths": path}).encode()
    with urllib.request.urlopen(urllib.request.Request(url, data=data), timeout=60) as r:
        items = json.load(r)
    if not items:
        raise SystemExit(f"нет файла {path} в {repo}@{rev}")
    lfs = items[0].get("lfs") or {}
    return items[0]["size"], lfs.get("oid")


def fetch_chunk(url, fd, start, end):
    for attempt in range(RETRIES):
        try:
            req = urllib.request.Request(url, headers={"Range": f"bytes={start}-{end}"})
            with urllib.request.urlopen(req, timeout=120) as r:
                if r.status != 206:
                    raise IOError(f"HTTP {r.status} вместо 206")
                pos = start
                while True:
                    buf = r.read(1 << 20)
                    if not buf:
                        break
                    os.pwrite(fd, buf, pos)
                    pos += len(buf)
            if pos != end + 1:
                raise IOError(f"кусок {start}: получено {pos - start} из {end - start + 1}")
            return start
        except Exception as exc:  # сеть рвётся: повтор с паузой
            if attempt == RETRIES - 1:
                raise
            print(f"  повтор {start}: {exc}", file=sys.stderr)
            time.sleep(2 * (attempt + 1))


def sha256_of(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for buf in iter(lambda: f.read(16 << 20), b""):
            h.update(buf)
    return h.hexdigest()


def download(repo, rev, dest_dir, path, conns):
    size, sha = file_info(repo, rev, path)
    dest = os.path.join(dest_dir, path)
    done_marker = dest + ".ok"
    if os.path.exists(done_marker) and os.path.getsize(dest) == size:
        print(f"{path}: уже скачан")
        return
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    parts_file = dest + ".parts"
    done = set()
    if os.path.exists(parts_file) and os.path.exists(dest):
        with open(parts_file) as f:
            done = {int(x) for x in f.read().split()}
    fd = os.open(dest, os.O_RDWR | os.O_CREAT, 0o644)
    os.ftruncate(fd, size)
    todo = [s for s in range(0, size, CHUNK) if s not in done]
    url = f"{HF}/{repo}/resolve/{rev}/{urllib.parse.quote(path)}"
    t0, got = time.time(), 0
    print(f"{path}: {size / 2**30:.2f} GiB, осталось кусков {len(todo)}, потоков {conns}")
    with open(parts_file, "a") as pf, cf.ThreadPoolExecutor(conns) as pool:
        futs = [pool.submit(fetch_chunk, url, fd, s, min(s + CHUNK, size) - 1) for s in todo]
        for fut in cf.as_completed(futs):
            s = fut.result()
            pf.write(f"{s}\n")
            pf.flush()
            got += min(CHUNK, size - s)
            rate = got / max(time.time() - t0, 1e-3) / 1e6
            print(f"  {path}: {got / 2**30:.1f}/{size / 2**30:.1f} GiB, {rate:.0f} МБ/с", flush=True)
    os.close(fd)
    if sha:
        actual = sha256_of(dest)
        if actual != sha:
            os.remove(parts_file)
            raise SystemExit(f"{path}: sha256 не совпал ({actual} != {sha}), файл перекачать")
    os.remove(parts_file)
    open(done_marker, "w").close()
    print(f"{path}: готово, sha256 {'сверен' if sha else 'не задан в HF'}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("repo")
    ap.add_argument("rev")
    ap.add_argument("dest_dir")
    ap.add_argument("files", nargs="+")
    ap.add_argument("--conns", type=int, default=16)
    a = ap.parse_args()
    for path in a.files:
        download(a.repo, a.rev, a.dest_dir, path, a.conns)


if __name__ == "__main__":
    main()
