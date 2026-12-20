import os, re, subprocess, sys, tempfile
from pathlib import Path
from urllib.parse import urlparse, unquote

CODEC = os.getenv("CODEC", "libx265")
CRF = {"libx265": {1080: 25, 720: 25}, "libx264": {1080: 20, 720: 21}}
SIZES = {1080: (1920, 1080), 720: (1280, 720)}
FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
LIMIT = 2000 * 1024 * 1024  # سقف حجم فایل برای ربات تلگرام


def download(url, dest):
    if not url.startswith(("http://", "https://")):
        raise ValueError(f"فقط لینک مستقیم http/https پذیرفته می‌شود: {url}")
    subprocess.run(["curl", "-fL", "--retry", "3", "-sS", "-o", str(dest), url], check=True)


def download_magnet(url, dest):
    """دانلود تورنت از لینک مگنت و انتخاب فایل ویدیویی اصلی."""
    if not url.lower().startswith("magnet:?"):
        raise ValueError(f"لینک مگنت معتبر نیست: {url}")

    torrent_dir = dest.parent / "torrent"
    torrent_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "aria2c",
            "--dir", str(torrent_dir),
            "--seed-time=0",
            "--file-allocation=none",
            "--summary-interval=30",
            "--console-log-level=notice",
            url,
        ],
        check=True,
    )

    archive_extensions = {".zip", ".rar", ".7z"}
    video_extensions = {".mkv", ".mp4", ".avi", ".mov", ".webm", ".m4v", ".ts", ".mpg", ".mpeg"}

    # آرشیوها را استخراج می‌کند؛ آرشیوهای تو در تو نیز بررسی می‌شوند.
    extracted_archives = set()
    while True:
        archives = [
            path for path in torrent_dir.rglob("*")
            if path.is_file()
            and path.suffix.lower() in archive_extensions
            and path not in extracted_archives
        ]
        if not archives:
            break

        for archive in archives:
            extracted_archives.add(archive)
            extract_dir = archive.parent / f"{archive.stem}_extracted"
            extract_dir.mkdir(parents=True, exist_ok=True)

            if archive.suffix.lower() == ".rar":
                command = [
                    "unar", "-quiet", "-force-overwrite",
                    "-output-directory", str(extract_dir), str(archive),
                ]
            else:
                command = ["7z", "x", "-y", f"-o{extract_dir}", str(archive)]

            subprocess.run(command, check=True)

    videos = [
        path for path in torrent_dir.rglob("*")
        if path.is_file() and path.suffix.lower() in video_extensions
    ]
    if not videos:
        raise ValueError("دانلود تورنت تمام شد، اما فایل ویدیویی در فایل‌های دانلودشده یا آرشیوهای ZIP/RAR/7z پیدا نشد")

    # اگر چند فایل ویدیویی وجود داشته باشد، بزرگ‌ترین فایل انتخاب می‌شود.
    source = max(videos, key=lambda path: path.stat().st_size)
    source.replace(dest)


def download_video(url, dest):
    if url.lower().startswith("magnet:?"):
        download_magnet(url, dest)
    else:
        download(url, dest)


def to_utf8(path):
    """زیرنویس‌های فارسی قدیمی معمولاً cp1256 هستند."""
    raw = path.read_bytes()
    for enc in ("utf-8-sig", "utf-16" if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else "utf-8", "cp1256"):
        try:
            path.write_text(raw.decode(enc), encoding="utf-8")
            return
        except UnicodeError:
            continue
    raise ValueError("کدگذاری زیرنویس شناخته نشد")


def encode(src, sub, out, height, watermark_file):
    w, h = SIZES[height]
    vf = (
        f"scale=w='min({w},iw)':h='min({h},ih)':force_original_aspect_ratio=decrease:"
        "force_divisible_by=2,"
        f"drawtext=fontfile={FONT}:textfile={watermark_file}:expansion=none:"
        "fontsize=h/40:fontcolor=white@0.55:shadowcolor=black@0.5:shadowx=1:shadowy=1:"
        "x=w-tw-h/50:y=h/50"
    )
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "warning", "-stats", "-y", "-i", str(src)]
    if sub:
        cmd += ["-i", str(sub)]
    cmd += ["-map", "0:V:0", "-map", "0:a?"]
    if sub:
        cmd += ["-map", "1:0", "-c:s", "copy" if sub.suffix == ".ass" else "srt",
                "-metadata:s:s:0", "language=per", "-disposition:s:0", "default"]
    cmd += ["-vf", vf, "-c:v", CODEC, "-crf", str(CRF[CODEC][height]), "-preset", "faster",
            "-pix_fmt", "yuv420p", "-c:a", "copy", str(out)]
    subprocess.run(cmd, check=True)


def process(line, client, chat, watermark_file):
    video_url, sub_url, name = ([p.strip() for p in line.split("|")] + ["", ""])[:3]
    name = name or Path(unquote(urlparse(video_url).path)).stem or "video"
    name = re.sub(r'[\\/:*?"<>|]+', "_", name)[:100]

    with tempfile.TemporaryDirectory(dir=".") as tmp:
        tmp = Path(tmp).resolve()
        src = tmp / "source"
        download_video(video_url, src)

        sub = None
        if sub_url and sub_url != "-":
            ext = Path(urlparse(sub_url).path).suffix.lower()
            sub = tmp / f"sub{ext if ext in ('.srt', '.ass', '.vtt') else '.srt'}"
            download(sub_url, sub)
            to_utf8(sub)

        for height in (1080, 720):
            out = tmp / f"{name}.{height}p.mkv"
            encode(src, sub, out, height, watermark_file)
            if out.stat().st_size > LIMIT:
                raise ValueError(f"{out.name} بزرگ‌تر از 2GB است؛ مقدار CRF را بیشتر کنید")
            client.send_file(chat, str(out), caption=f"{name} | {height}p", force_document=True)
            out.unlink()


def main():
    from telethon.sync import TelegramClient
    from telethon.sessions import StringSession

    single = os.getenv("VIDEO_URL", "").strip()
    if single:  # اجرای تک فایل از صفحه‌ی Actions
        lines = ["|".join([single, os.getenv("SUBTITLE_URL", ""), os.getenv("FILE_NAME", "")])]
    else:
        lines = [l.strip() for l in Path("jobs.txt").read_text(encoding="utf-8-sig").splitlines()]
        lines = [l for l in lines if l and not l.startswith("#")]
    if not lines:
        print("jobs.txt خالی است")
        return

    chat = os.environ["TELEGRAM_CHAT_ID"]
    chat = int(chat) if chat.lstrip("-").isdigit() else chat
    wm = Path("watermark.txt").resolve()
    wm.write_text(os.environ["WATERMARK"], encoding="utf-8")

    failed = 0
    session = os.getenv("TELEGRAM_SESSION", "").strip()
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    client = TelegramClient(StringSession(session), int(os.environ["TELEGRAM_API_ID"]), os.environ["TELEGRAM_API_HASH"])
    client.connect()
    if not client.is_user_authorized():
        if not token:
            sys.exit("TELEGRAM_SESSION معتبر نیست و TELEGRAM_BOT_TOKEN هم تنظیم نشده است")
        client.sign_in(bot_token=token)
    with client:
        if not client.is_bot():
            client.get_dialogs()  # برای شناختن کانال از روی شناسه‌ی عددی
        for i, line in enumerate(lines, 1):
            print(f"--- {i}/{len(lines)} ---", flush=True)
            try:
                process(line, client, chat, wm)
            except Exception as e:
                failed += 1
                print(f"خطا در مورد {i}: {e}", flush=True)
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
