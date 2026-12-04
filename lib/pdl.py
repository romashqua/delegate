#!/usr/bin/env python3
"""Параллельная загрузка файлов с Hugging Face по диапазонам (Range) с докачкой и проверкой sha256.

Зачем: напрямую из РФ HF режет каждое соединение (~0.3–5 МБ/с, плавает), xet стоит; hf download качает
файл одним потоком. С M3 16 потоков дали 4.8 МБ/с, 64 — 44 МБ/с.

    pdl.py REPO REV DEST_DIR FILE [FILE...] [--conns 32] [--chunk-mb 16]

Каждый FILE — путь в репозитории, кладётся в DEST_DIR/FILE. Размер и sha256 — из API HF на REV.
Куски всех файлов идут одним пулом (нет хвоста из одного куска в конце файла). Соединение, которое
ползёт медленнее MIN_RATE, рвётся и докачивается с того же байта. Готовые диапазоны пишутся
в DEST_DIR/FILE.parts строками «start end» (старый формат «start» = кусок 64 МБ), повторный запуск
докачивает. Только stdlib.
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import hashlib
import json
import os
import sys
import threading
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass

HF = "https://huggingface.co"
LEGACY_CHUNK = 64 * 1024 * 1024
SOCKET_TIMEOUT = 30
STALL_WINDOW = 30  # с: окно, за которое соединение должно отдать хотя бы MIN_RATE
MIN_RATE = 64 * 1024  # байт/с: медленнее — рвём и повторяем с того же байта
RETRIES = 100


class Stalled(IOError):
    pass


@dataclass(frozen=True)
class Remote:
    path: str
    dest: str
    size: int
    sha: str | None
    url: str


def file_infos(repo: str, rev: str, paths: list[str]) -> dict[str, tuple[int, str | None]]:
    url = f"{HF}/api/models/{repo}/paths-info/{rev}"
    data = urllib.parse.urlencode([("paths", p) for p in paths]).encode()
    with urllib.request.urlopen(urllib.request.Request(url, data=data), timeout=60) as r:
        items = json.load(r)
    found = {i["path"]: (i["size"], (i.get("lfs") or {}).get("oid")) for i in items}
    missing = [p for p in paths if p not in found]
    if missing:
        raise SystemExit(f"нет в {repo}@{rev}: {missing}")
    return found


def load_done(parts_file: str) -> list[tuple[int, int]]:
    """Готовые диапазоны [start, end] включительно; старый формат — одно число на 64-МБ кусок."""
    if not os.path.exists(parts_file):
        return []
    done = []
    with open(parts_file) as f:
        for line in f:
            nums = [int(x) for x in line.split()]
            if len(nums) == 2:
                done.append((nums[0], nums[1]))
            elif len(nums) == 1:
                done.append((nums[0], nums[0] + LEGACY_CHUNK - 1))
    return done


def missing_ranges(size: int, done: list[tuple[int, int]], chunk: int) -> list[tuple[int, int]]:
    """Дополнение готовых диапазонов до [0, size), нарезанное кусками не больше chunk."""
    out, pos = [], 0
    for start, end in sorted(done) + [(size, size)]:
        start, end = max(start, 0), min(end, size - 1)
        while pos < start:
            stop = min(pos + chunk, start) - 1
            out.append((pos, stop))
            pos = stop + 1
        pos = max(pos, end + 1)
    return out


def fetch_range(url: str, fd: int, start: int, end: int) -> None:
    pos = start  # повтор докачивает с pos, а не с начала куска
    for attempt in range(RETRIES):
        if pos > end:  # кусок уже весь записан (обрыв пришёлся на последний буфер)
            return
        try:
            req = urllib.request.Request(url, headers={"Range": f"bytes={pos}-{end}"})
            with urllib.request.urlopen(req, timeout=SOCKET_TIMEOUT) as r:
                if r.status != 206:
                    raise IOError(f"HTTP {r.status} вместо 206")
                win_t, win_b = time.monotonic(), 0
                while pos <= end:
                    buf = r.read(1 << 20)
                    if not buf:
                        break
                    os.pwrite(fd, buf, pos)
                    pos += len(buf)
                    win_b += len(buf)
                    now = time.monotonic()
                    if pos <= end and now - win_t >= STALL_WINDOW:
                        if win_b / (now - win_t) < MIN_RATE:
                            raise Stalled(f"{win_b / (now - win_t) / 1024:.0f} КБ/с")
                        win_t, win_b = now, 0
            if pos == end + 1:
                return
            raise IOError(f"оборвалось на {pos - start} из {end - start + 1}")
        except Exception as exc:  # сеть рвётся или ползёт: повтор с того же байта
            if attempt == RETRIES - 1:
                raise
            print(f"  повтор {start}+{pos - start}: {exc}", file=sys.stderr, flush=True)
            time.sleep(min(2 * (attempt + 1), 20))


def sha256_of(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for buf in iter(lambda: f.read(16 << 20), b""):
            h.update(buf)
    return h.hexdigest()


def finish(remote: Remote, parts_file: str) -> None:
    if remote.sha and sha256_of(remote.dest) != remote.sha:
        os.remove(parts_file)
        raise SystemExit(f"{remote.path}: sha256 не совпал, файл перекачать")
    os.remove(parts_file)
    open(remote.dest + ".ok", "w").close()
    print(f"{remote.path}: готово, sha256 {'сверен' if remote.sha else 'не задан в HF'}", flush=True)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("repo")
    ap.add_argument("rev")
    ap.add_argument("dest_dir")
    ap.add_argument("files", nargs="+")
    ap.add_argument("--conns", type=int, default=32)
    ap.add_argument("--chunk-mb", type=int, default=16)
    a = ap.parse_args()
    chunk = a.chunk_mb * 1024 * 1024

    infos = file_infos(a.repo, a.rev, a.files)
    jobs, fds, left, lock = [], {}, {}, threading.Lock()
    for path in a.files:
        size, sha = infos[path]
        dest = os.path.join(a.dest_dir, path)
        remote = Remote(path, dest, size, sha, f"{HF}/{a.repo}/resolve/{a.rev}/{urllib.parse.quote(path)}")
        if os.path.exists(dest + ".ok") and os.path.getsize(dest) == size:
            print(f"{path}: уже скачан")
            continue
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        parts_file = dest + ".parts"
        done = load_done(parts_file) if os.path.exists(dest) else []
        fd = os.open(dest, os.O_RDWR | os.O_CREAT, 0o644)
        os.ftruncate(fd, size)
        todo = missing_ranges(size, done, chunk)
        fds[path] = fd
        left[path] = len(todo)
        print(f"{path}: {size / 2**30:.2f} GiB, осталось {sum(e - s + 1 for s, e in todo) / 2**30:.2f} GiB", flush=True)
        jobs += [(remote, parts_file, s, e) for s, e in todo]
        if not todo:
            os.close(fd)
            finish(remote, parts_file)

    total = sum(e - s + 1 for _, _, s, e in jobs)
    t0, got = time.time(), 0
    with cf.ThreadPoolExecutor(a.conns) as pool:
        futs = {pool.submit(fetch_range, r.url, fds[r.path], s, e): (r, pf, s, e) for r, pf, s, e in jobs}
        for fut in cf.as_completed(futs):
            remote, parts_file, s, e = futs[fut]
            fut.result()
            with lock:
                with open(parts_file, "a") as pf:
                    pf.write(f"{s} {e}\n")
                got += e - s + 1
                left[remote.path] -= 1
                rate = got / max(time.time() - t0, 1e-3) / 1e6
                print(f"  {got / 2**30:.1f}/{total / 2**30:.1f} GiB, {rate:.0f} МБ/с", flush=True)
                if left[remote.path] == 0:
                    os.close(fds[remote.path])
                    finish(remote, parts_file)


if __name__ == "__main__":
    main()
