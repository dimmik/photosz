#!/usr/bin/env python3
"""Шаг 3: сборка альбома. Без ИИ.

  python3 tools/build.py "<папка альбома>" [--title "..."]

Читает work/meta.json, work/sections.json, work/picks.json (выбор + подписи) и
необязательный work/overrides.json (ручные правки, имеют приоритет над picks.json).
Дополнения: work/signs.json (таблички + снимки объекта, см. extras.py) и work/people.json
({id: {"ru": "Маша", "en": "Masha"}} — кто на фото, со слов пользователя).
Цвет: work/grade.json — {"<id>": 1.0, …}: «сочные» виды (уровни, вибрация цвета, контраст, резкость);
число — сила (0.5 мягко, 1 обычно, 1.5 сильно). Сменили силу — файл пересоберётся сам.
Пишет <папка>/album/index.html, album/album.json, album/media/*.
"""
import argparse, threading, html, json, os, re, subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import numpy as np
from PIL import Image, ImageEnhance, ImageFilter, ImageOps

try:                                     # HEIC/HEIF (iPhone)
    from pillow_heif import register_heif_opener
    register_heif_opener()
except ImportError:
    pass

FULL, THUMB = 2048, 720
MAX_VIDEO = 24 * 1024 * 1024   # Cloudflare Pages: файл ≤ 25 МБ
MONTHS = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа",
          "сентября", "октября", "ноября", "декабря"]
MONTHS_NOM = ["январь", "февраль", "март", "апрель", "май", "июнь", "июль", "август",
              "сентябрь", "октябрь", "ноябрь", "декабрь"]
TPL = os.path.join(os.path.dirname(__file__), "template.html")


MONTHS_EN = ["January", "February", "March", "April", "May", "June", "July", "August", "September",
             "October", "November", "December"]


def fmt_day_en(t):
    return f"{MONTHS_EN[t.month - 1]} {t.day}"


def en(d, key="caption"):
    """Английский вариант текстового поля (тексты двуязычные: <поле> и <поле>_en)."""
    return {key + "_en": d[key + "_en"]} if d.get(key + "_en") else {}


TRANSLIT = dict(zip("абвгдеёжзийклмнопрстуфхцчшщъыьэюя",
                    ["a", "b", "v", "g", "d", "e", "e", "zh", "z", "i", "y", "k", "l", "m", "n", "o", "p", "r", "s",
                     "t", "u", "f", "kh", "ts", "ch", "sh", "shch", "", "y", "", "e", "yu", "ya"]))


def translit(s):
    return "".join(TRANSLIT.get(c.lower(), c).capitalize() if c.isupper() else TRANSLIT.get(c, c) for c in s)


def with_names(cap, names):
    if all(n[:-1] in cap for n in re.split(" и | and ", names)):   # имя уже в подписи, в любом падеже
        return cap
    return f"{cap} — {names}" if cap else names


def fmt_day(t):
    return f"{t.day} {MONTHS[t.month - 1]}"


GRADE = {}        # id → сила «сочного» цвета (из work/grade.json)


def vivid(im, k=1.0):
    """Виды «как с хорошей камеры»: уровни без сдвига оттенка, вибрация (бледные цвета сильнее,
    уже яркие и кожа почти не трогаются), лёгкий S-контраст и резкость после уменьшения."""
    im = ImageOps.autocontrast(im, cutoff=(0.3, 0.6), preserve_tone=True)
    a = np.asarray(im, dtype=np.float32) / 255.0
    lum = a @ np.array([0.299, 0.587, 0.114], dtype=np.float32)
    sat = a.max(axis=2) - a.min(axis=2)
    gain = 1 + k * (0.10 + 0.35 * (1 - sat) ** 2)            # вибрация: чем бледнее, тем сильнее
    w = np.clip((sat - 0.04) / 0.10, 0, 1)                   # почти серое (снег, облака) не красим в синеву
    gain = 1 + (gain - 1) * w * w * (3 - 2 * w)
    a = lum[..., None] + (a - lum[..., None]) * gain[..., None]
    a = np.clip(a, 0, 1)
    a = a + 0.10 * k * (a - a * a) * (2 * a - 1) * 2          # мягкий S: глубже тени, плотнее света
    im = Image.fromarray((np.clip(a, 0, 1) * 255 + 0.5).astype(np.uint8))
    im = ImageEnhance.Contrast(im).enhance(1 + 0.04 * k)
    return im


def photo_job(src, dst_dir, fid):
    full, thumb = os.path.join(dst_dir, fid + ".jpg"), os.path.join(dst_dir, fid + "_t.jpg")
    if not (os.path.exists(full) and os.path.exists(thumb)):
        im = ImageOps.exif_transpose(Image.open(src)).convert("RGB")   # EXIF (и GPS) не переносим
        im.thumbnail((FULL, FULL), Image.LANCZOS)
        if GRADE.get(fid):
            im = vivid(im, GRADE[fid]).filter(ImageFilter.UnsharpMask(radius=1.2, percent=55, threshold=2))
        im.save(full, quality=84, optimize=True, progressive=True)
        im.thumbnail((THUMB, THUMB), Image.LANCZOS)
        im.save(thumb, quality=80, optimize=True, progressive=True)
    with Image.open(full) as im:
        return im.size


VIDEO_SLOTS = threading.Semaphore(2)   # ffmpeg тяжёлый: больше двух сразу — нехватка памяти (SIGKILL)


def video_job(src, dst_dir, fid):
    with VIDEO_SLOTS:
        return _video_job(src, dst_dir, fid)


def _video_job(src, dst_dir, fid):
    out, poster = os.path.join(dst_dir, fid + ".mp4"), os.path.join(dst_dir, fid + "_p.jpg")
    if not os.path.exists(out):                          # пишем во временный файл: оборванный не примем за готовый
        tmp = out + ".part.mp4"
        # длинная сторона ≤ 1280 (и у вертикальных), ≤ 30 к/с, битрейт с потолком; файл ≤ 24 МБ (Cloudflare берёт ≤ 25 МБ)
        vf = "scale='if(gte(iw,ih),min(1280,iw),-2)':'if(gte(iw,ih),-2,min(1280,ih))',fps='min(30,source_fps)'"
        enc = lambda rate: subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", src, "-vf", vf,
                        "-c:v", "libx264", "-crf", "26", "-preset", "medium", "-pix_fmt", "yuv420p",
                        "-maxrate", rate, "-bufsize", f"{2 * int(rate[:-1])}k",
                        "-c:a", "aac", "-b:a", "96k", "-movflags", "+faststart", "-map_metadata", "-1",
                        tmp], check=True)
        enc("3000k")
        if os.path.getsize(tmp) > MAX_VIDEO:             # длинный ролик: целимся в размер
            dur = float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", src],
                                       capture_output=True, text=True).stdout.strip() or 60)
            enc(f"{int(MAX_VIDEO * 8 * 0.85 / dur / 1000) - 96}k")
        os.replace(tmp, out)
    if not os.path.exists(poster):
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", "0.5", "-i", out, "-frames:v", "1",
                        "-q:v", "4", poster], check=True)
    with Image.open(poster) as im:
        return im.size


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("root")
    ap.add_argument("--title", default=None)
    a = ap.parse_args()
    root, work = a.root, os.path.join(a.root, "work")
    meta = {r["id"]: r for r in json.load(open(os.path.join(work, "meta.json")))}
    sections = json.load(open(os.path.join(work, "sections.json")))
    picks = json.load(open(os.path.join(work, "picks.json")))
    ov_p = os.path.join(work, "overrides.json")
    overrides = json.load(open(ov_p)) if os.path.exists(ov_p) else {}
    media = os.path.join(root, "album", "media")
    os.makedirs(media, exist_ok=True)
    load = lambda name: json.load(open(os.path.join(work, name))) if os.path.exists(os.path.join(work, name)) else {}
    signs, people = load("signs.json"), load("people.json")
    smap = load(os.path.join("extras", "signs_map.json"))
    GRADE.update({k: float(v) for k, v in load("grade.json").items() if not k.startswith("_")})
    done_p = os.path.join(work, "graded.json")               # с какой силой собран каждый файл в media/
    done = json.load(open(done_p)) if os.path.exists(done_p) else {}
    for fid in set(done) | set(GRADE):
        if done.get(fid) != GRADE.get(fid):
            for suf in (".jpg", "_t.jpg"):
                if os.path.exists(os.path.join(media, fid + suf)):
                    os.remove(os.path.join(media, fid + suf))
    with open(done_p, "w") as f:
        json.dump({k: v for k, v in GRADE.items() if v}, f)

    chapters, jobs, chapter_years = [], [], []
    for s in sections:
        key = f"s{s['n']:02d}"
        p = {**picks.get(key, {}), **overrides.get(key, {})}
        if p.get("drop") or not (p.get("photos") or p.get("videos")):
            continue
        items = []
        for ph in p["photos"]:
            fid = ph.get("id") or s["candidates"][ph["n"] - 1]
            items.append({"id": fid, "type": "photo", "caption": ph.get("caption", ""), **en(ph),
                          "hero": ph.get("n") == p.get("hero") or ph.get("id") == p.get("hero")})
        for ph in p.get("fun", []):                         # «моменты» — сверх основного лимита
            fid = ph.get("id") or (s["candidates"][ph["id_main"] - 1] if "id_main" in ph
                                   else s["fun_candidates"][ph["n"] - 1])
            if any(it["id"] == fid for it in items):             # уже среди основных — просто помечаем
                items = [it for it in items if it["id"] != fid]
            items.append({"id": fid, "type": "photo", "caption": ph.get("caption", ""), **en(ph), "fun": True})
        for ph in p.get("way", []):                         # «в пути»: как добрались — сверх лимита, без значка
            fid = ph.get("id") or s["way_candidates"][ph["n"] - 1]
            if not any(it["id"] == fid for it in items):
                items.append({"id": fid, "type": "photo", "caption": ph.get("caption", ""), **en(ph)})
        for v in p.get("videos", []):
            fid = v.get("id") or s.get("cand_videos", s["videos"])[v["v"] - 1]
            items.append({"id": fid, "type": "video", "caption": v.get("caption", ""), **en(v), "fun": bool(v.get("fun"))})
        # смешная серия (из sections.json, её выбрал проход по сериям) — сверх лимита, отдельной строкой
        if p.get("series", True):
            for fs in s.get("fun_series", []):
                items = [it for it in items if it["id"] not in fs["ids"]]
                for i, fid in enumerate(fs["ids"]):
                    items.append({"id": fid, "type": "photo", "caption": fs["caption"], **en(fs), "fun": True,
                                  "series": fs["key"], "sidx": i})
        # табличка с описанием + 1–2 снимка самого объекта — одной строкой, текст под ней
        if p.get("signs", True):
            for n, sg in sorted(signs.items()):
                m = smap.get(n)
                if sg.get("skip") or not m or m["section"] != key:
                    continue
                ids = [m["sign"]] + [m["objects"][i - 1] for i in sg.get("objects", [])[:2]]
                items = [it for it in items if it["id"] not in ids]
                for i, fid in enumerate(ids):
                    it = {"id": fid, "type": "photo", "caption": sg["title"], "caption_en": sg.get("title_en", ""),
                          "info": True, "series": "info" + n, "sidx": i, "_t": meta[m["sign"]]["time"]}
                    if i == 0:
                        it.update(note=sg.get("text", ""), note_en=sg.get("text_en", ""))
                    items.append(it)
        for it in items:                                 # кто на фото (со слов пользователя)
            who = people.get(it["id"])
            if who:
                it["caption"] = with_names(it["caption"], who["ru"])
                it["caption_en"] = with_names(it.get("caption_en", ""), who.get("en") or translit(who["ru"]))
        # герой открывает главу, остальное — по времени (табличка — вместе со своими снимками)
        items.sort(key=lambda it: (not it.get("hero"), it.pop("_t", None) or meta[it["id"]]["time"], it.get("sidx", 0)))
        for it in items:
            src = os.path.join(root, "src", meta[it["id"]]["file"])
            fn = photo_job if it["type"] == "photo" else video_job
            jobs.append((it, fn, src))
        t0 = datetime.fromisoformat(s["start"])
        chapter_years.append(t0.year)
        chapters.append({"title": p.get("title", ""), "desc": p.get("desc", ""), "day": p.get("day") or fmt_day(t0),
                         **en(p, "title"), **en(p, "desc"), "day_en": p.get("day_en") or fmt_day_en(t0),
                         "time": p["time"] if "time" in p else t0.strftime("%H:%M"),   # day/time в правках — если дата неточная "place": p.get("place") or place_label(s["place"]),
                         "place_en": p.get("place_en") or place_label(s.get("place_en") or s["place"]),
                         "items": items, **({"dayn": s["day"]} if "day" in s else {}),
                         **({"lat": round(s["lat"], 4), "lon": round(s["lon"], 4)} if s.get("lat") else {}),
                         **{k: s[k] for k in ("part", "part_en", "part_dates", "part_dates_en") if k in s}})

    with ThreadPoolExecutor(max_workers=os.cpu_count()) as ex:
        sizes = list(ex.map(lambda j: j[1](j[2], media, j[0]["id"]), jobs))
    for (it, _, _), (w, h) in zip(jobs, sizes):
        m = meta[it["id"]]
        it.update(w=w, h=h, time=datetime.fromisoformat(m["time"]).strftime("%H:%M"))
        if overrides.get("item_dates"):                      # кадры за разные годы: месяц и год вместо даты главы
            t = datetime.fromisoformat(m["time"])
            it.update(date="" if m.get("no_date") else f"{MONTHS_NOM[t.month - 1]} {t.year}",
                      date_en="" if m.get("no_date") else f"{MONTHS_EN[t.month - 1]} {t.year}")
        if m.get("lat") and not m.get("gps_inferred"):          # для ссылки на карту (≈10 м)
            it.update(lat=round(m["lat"], 4), lon=round(m["lon"], 4))
        if it["type"] == "video":
            it["duration"] = m["duration"]

    # медиа, которых больше нет в альбоме, удаляем (иначе они уедут и в публикацию)
    keep = {it["id"] for it, _, _ in jobs}
    for f in os.listdir(media):
        stem = f.rsplit(".", 1)[0]                       # <id>.jpg, <id>_t.jpg, <id>_p.jpg, <id>.mp4
        if stem not in keep and stem.rsplit("_", 1)[0] not in keep:
            os.remove(os.path.join(media, f))

    # глава по плану бывает не по порядку времени; сравниваем по местному времени (пояс есть не у всех)
    local = lambda t: datetime.fromisoformat(t).replace(tzinfo=None)
    t_first = datetime.fromisoformat(min((s["start"] for s in sections), key=local))
    t_last = datetime.fromisoformat(max((s["end"] for s in sections), key=local))
    dates = (f"{t_first.day}–{fmt_day(t_last)} {t_last.year}" if t_first.month == t_last.month
             else f"{fmt_day(t_first)} – {fmt_day(t_last)} {t_last.year}")
    dates_en = (f"{fmt_day_en(t_first)}–{t_last.day}, {t_last.year}" if t_first.month == t_last.month
                else f"{fmt_day_en(t_first)} – {fmt_day_en(t_last)}, {t_last.year}")
    cover = overrides.get("cover") or picked_cover(picks, sections) or pick_cover(chapters)
    if cover not in keep:                                # обложка не из глав — её файл тоже нужен
        photo_job(os.path.join(root, "src", meta[cover]["file"]), media, cover)
    # обложка не повторяется в главе (если в главе останется ≥ 3 фото)
    for c in chapters:
        ph = [it for it in c["items"] if it["type"] == "photo"]
        if any(it["id"] == cover for it in ph) and len(ph) > 3 and not overrides.get("cover_in_chapter"):
            c["items"] = [it for it in c["items"] if it["id"] != cover]
            if not any(it.get("hero") for it in c["items"]):
                land = [it for it in c["items"] if it["type"] == "photo" and it["w"] > it["h"]]
                if land:
                    max(land, key=lambda it: it["w"] * it["h"])["hero"] = True
                    c["items"].sort(key=lambda it: (not it.get("hero"), it["time"]))
    if t_first.date() == t_last.date():                  # один день: «21 ноября 2026», а не «21–21 ноября»
        dates, dates_en = f"{fmt_day(t_last)} {t_last.year}", f"{fmt_day_en(t_last)}, {t_last.year}"
    if t_first.year != t_last.year:                      # альбом на несколько лет: год и у дат, и у глав
        dates = f"{fmt_day(t_first)} {t_first.year} – {fmt_day(t_last)} {t_last.year}"
        dates_en = f"{fmt_day_en(t_first)}, {t_first.year} – {fmt_day_en(t_last)}, {t_last.year}"
        for c, y in zip(chapters, chapter_years):
            if str(y) not in c["day"]:                   # дата из правок может уже содержать год
                c["day"] += f" {y}"
                c["day_en"] += f", {y}"
    dates, dates_en = overrides.get("dates") or dates, overrides.get("dates_en") or dates_en   # если начало неточное
    album = {"title": a.title or picks.get("album_title") or os.path.basename(os.path.abspath(root)), "dates": dates,
             "title_en": picks.get("album_title_en") or a.title or picks.get("album_title") or "", "dates_en": dates_en,
             "cover": cover,
             "chapters": chapters}
    with open(os.path.join(root, "album", "album.json"), "w") as f:
        json.dump(album, f, ensure_ascii=False, indent=1)
    page = open(TPL, encoding="utf-8").read()
    page = page.replace("{{TITLE}}", html.escape(album["title"]))
    page = page.replace("{{CFG}}", json.dumps({"mode": "plain", "album": album},
                                              ensure_ascii=False).replace("</", "<\\/"))
    with open(os.path.join(root, "album", "index.html"), "w", encoding="utf-8") as f:
        f.write(page)
    n_ph = sum(it["type"] == "photo" for c in chapters for it in c["items"])
    n_v = sum(it["type"] == "video" for c in chapters for it in c["items"])
    print(f"{len(chapters)} разделов, {n_ph} фото, {n_v} видео → {os.path.join(root, 'album', 'index.html')}")


def place_label(p):
    city = p.get("city") or p.get("town") or ""
    spot = p.get("tourism") or p.get("leisure") or p.get("neighbourhood") or p.get("suburb") or ""
    return " · ".join(x for x in (spot, city) if x)


def picked_cover(picks, sections):
    """Обложка, выбранная ИИ: picks["cover"] = {"s": номер раздела, "n": номер кандидата}."""
    c = picks.get("cover")
    if not c:
        return None
    s = next((s for s in sections if s["n"] == c["s"]), None)
    return s and s["candidates"][c["n"] - 1]


def pick_cover(chapters):
    """Обложка: самое широкое горизонтальное фото альбома."""
    best = max((it for c in chapters for it in c["items"] if it["type"] == "photo"),
               key=lambda it: it["w"] / it["h"] if it["w"] / it["h"] < 2.2 else 0)
    return best["id"]


if __name__ == "__main__":
    main()
