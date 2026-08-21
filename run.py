#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
=====================================================================
 YOUTUBE VIDEO & MUSIC DOWNLOADER
 Author  : @mr.quixter
 Version : 2.2.0
=====================================================================
Tool CLI untuk mengunduh video maupun musik (audio) dari YouTube.

Fitur:
  - Mode interaktif (menu) & mode non-interaktif (argumen CLI)
  - Satuan (1 link) maupun massal (banyak link lewat file link.txt)
  - Pilihan kualitas video/audio (divalidasi, termasuk di CLI)
  - Playlist opsional — di-expand ke video individual SEBELUM diunduh,
    jadi statistik berhasil/gagal selalu akurat per-video
  - Skip otomatis video yang sudah pernah diunduh (download_archive
    berbasis ID, bukan sekadar nama file)
  - Download paralel (multi-worker, default aman 2, maksimum 4)
  - Retry 2 lapis: retry aplikasi (backoff) + retry internal yt-dlp
    (fragment/extractor/network level)
  - failed.txt otomatis dibuat saat ada kegagalan + --retry-failed
    untuk mengulang khusus yang gagal
  - Preferensi tersimpan (config.json); override CLI bersifat sekali
    pakai kecuali --save-config disertakan
  - Log kesalahan ke download/error.log
  - Tampilan progres real-time (rich)

Instalasi dependensi:
    pip install -r requirements.txt

FFmpeg wajib terpasang & tersedia di PATH untuk fitur konversi
musik ke MP3 dan penggabungan video pada kualitas terbaik.
Cek dengan: ffmpeg -version
"""

import argparse
import json
import logging
import os
import re
import shutil
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from threading import Lock
from typing import List, Optional, Tuple

try:
    import yt_dlp
except ImportError:
    print("[!] Modul 'yt-dlp' belum terpasang.")
    print("    Jalankan: pip install -r requirements.txt")
    sys.exit(1)

try:
    from rich.console import Console
    from rich.panel import Panel
    from rich.table import Table
    from rich.progress import (
        Progress,
        SpinnerColumn,
        TextColumn,
        BarColumn,
        TaskProgressColumn,
        DownloadColumn,
        TransferSpeedColumn,
        TimeRemainingColumn,
    )
    from rich.prompt import Prompt, Confirm, IntPrompt
    from rich.align import Align
    from rich.text import Text
    from rich import box
except ImportError:
    print("[!] Modul 'rich' belum terpasang.")
    print("    Jalankan: pip install -r requirements.txt")
    sys.exit(1)


# =====================================================================
# KONFIGURASI GLOBAL
# =====================================================================
APP_TITLE = "YOUTUBE VIDEO & MUSIC DOWNLOADER"
AUTHOR = "@mr.quixter"
VERSION = "2.2.0"

BASE_DIR = Path(__file__).resolve().parent
DOWNLOAD_DIR = BASE_DIR / "download"
VIDEO_DIR = DOWNLOAD_DIR / "video"
MUSIC_DIR = DOWNLOAD_DIR / "musik"
LINK_FILE = BASE_DIR / "link.txt"
CONFIG_FILE = BASE_DIR / "config.json"
LOG_FILE = DOWNLOAD_DIR / "error.log"
FAILED_FILE = DOWNLOAD_DIR / "failed.txt"
ARCHIVE_VIDEO_FILE = DOWNLOAD_DIR / "archive_video.txt"
ARCHIVE_MUSIC_FILE = DOWNLOAD_DIR / "archive_musik.txt"

YOUTUBE_PATTERN = re.compile(
    r"^(https?://)?(www\.|m\.|music\.)?(youtube\.com|youtu\.be)/",
    re.IGNORECASE,
)
PLAYLIST_HINT_PATTERN = re.compile(r"[?&]list=", re.IGNORECASE)

ICON_OK = "✓"
ICON_FAIL = "✗"
ICON_WARN = "⚠"
ICON_SKIP = "⏭"
ICON_VIDEO = "▶"
ICON_MUSIC = "♪"
ICON_ARROW = "➤"
ICON_BULLET = "▸"
ICON_DECOR = "⬡"

console = Console()
print_lock = Lock()
archive_lock = Lock()

VIDEO_QUALITY_PRESETS = {
    "1": ("Terbaik (otomatis)", "best"),
    "2": ("1080p", "1080"),
    "3": ("720p", "720"),
    "4": ("480p", "480"),
    "5": ("360p", "360"),
}
AUDIO_QUALITY_PRESETS = {
    "1": ("320 kbps", "320"),
    "2": ("192 kbps (default)", "192"),
    "3": ("128 kbps", "128"),
}
ALLOWED_VIDEO_QUALITIES = {"best", "1080", "720", "480", "360"}
ALLOWED_AUDIO_QUALITIES = {"320", "192", "128"}
MAX_WORKERS_HARD_CAP = 4  # lebih dari ini berisiko rate-limit / ban sementara dari YouTube

DEFAULT_CONFIG = {
    "video_quality": "best",
    "audio_quality": "192",
    "workers": 2,
    "max_retries": 3,
    "download_playlists": False,
    "skip_existing": True,
}


# =====================================================================
# KONFIGURASI PENGGUNA (tersimpan antar sesi)
# =====================================================================
def load_config() -> dict:
    if CONFIG_FILE.exists():
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            cfg = dict(DEFAULT_CONFIG)
            cfg.update({k: v for k, v in data.items() if k in DEFAULT_CONFIG})
            cfg["workers"] = max(1, min(MAX_WORKERS_HARD_CAP, int(cfg["workers"])))
            return cfg
        except Exception:
            pass
    return dict(DEFAULT_CONFIG)


def save_config(cfg: dict):
    try:
        with open(CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2, ensure_ascii=False)
    except Exception:
        pass  # kegagalan simpan preferensi tidak boleh menghentikan aplikasi


# =====================================================================
# UTILITAS
# =====================================================================
def ensure_folders():
    VIDEO_DIR.mkdir(parents=True, exist_ok=True)
    MUSIC_DIR.mkdir(parents=True, exist_ok=True)


def setup_logging():
    ensure_folders()
    logging.basicConfig(
        filename=str(LOG_FILE),
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        encoding="utf-8",
    )


def check_ffmpeg() -> bool:
    return shutil.which("ffmpeg") is not None


def is_valid_youtube_url(url: str) -> bool:
    return bool(YOUTUBE_PATTERN.match(url.strip()))


def looks_like_playlist(url: str) -> bool:
    return bool(PLAYLIST_HINT_PATTERN.search(url))


def clear_screen():
    os.system("cls" if os.name == "nt" else "clear")


def format_duration(seconds):
    if not seconds:
        return "-"
    seconds = int(seconds)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def format_number(n):
    if n is None:
        return "-"
    return f"{n:,}".replace(",", ".")


def truncate(text, length=42):
    text = text or ""
    return text if len(text) <= length else text[: length - 1] + "…"


def validate_quality(mode: str, quality: str) -> bool:
    if mode == "video":
        return quality in ALLOWED_VIDEO_QUALITIES
    return quality in ALLOWED_AUDIO_QUALITIES


def get_video_format(quality: str = "best") -> str:
    """Pilih format sesuai kualitas; hindari kebutuhan merge jika FFmpeg tak ada."""
    has_ffmpeg = check_ffmpeg()
    if quality == "best":
        if has_ffmpeg:
            return "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best"
        return "best[ext=mp4]/best"

    height = quality
    if has_ffmpeg:
        return (
            f"bestvideo[ext=mp4][height<={height}]+bestaudio[ext=m4a]/"
            f"best[ext=mp4][height<={height}]/best[height<={height}]/best"
        )
    return f"best[ext=mp4][height<={height}]/best[height<={height}]/best"


# =====================================================================
# ARSIP (skip video yang sudah pernah diunduh) & daftar gagal
# =====================================================================
def archive_path_for(mode: str) -> Path:
    return ARCHIVE_VIDEO_FILE if mode == "video" else ARCHIVE_MUSIC_FILE


def is_already_archived(mode: str, extractor: str, video_id: str) -> bool:
    path = archive_path_for(mode)
    if not video_id or not path.exists():
        return False
    target = f"{extractor.lower()} {video_id}"
    try:
        with archive_lock, open(path, "r", encoding="utf-8") as f:
            return any(line.strip() == target for line in f)
    except Exception:
        return False


def write_failed_file(failed: List[Tuple[str, str]]):
    ensure_folders()
    try:
        if failed:
            with open(FAILED_FILE, "w", encoding="utf-8") as f:
                f.write("# Link yang gagal diunduh pada percobaan terakhir\n")
                for url, _err in failed:
                    f.write(url + "\n")
        elif FAILED_FILE.exists():
            FAILED_FILE.unlink()  # bersihkan jika semua sukses
    except Exception:
        pass


def read_failed_file() -> List[str]:
    if not FAILED_FILE.exists():
        return []
    with open(FAILED_FILE, "r", encoding="utf-8") as f:
        return [line.strip() for line in f if line.strip() and not line.strip().startswith("#")]


# =====================================================================
# TAMPILAN (UI)
# =====================================================================
def print_banner():
    clear_screen()

    ffmpeg_ok = check_ffmpeg()
    ffmpeg_display = (
        f"[bold green]{ICON_OK} terpasang[/bold green]"
        if ffmpeg_ok
        else f"[bold red]{ICON_FAIL} tidak ditemukan[/bold red]"
    )

    title_text = Text("YOUTUBE VIDEO & MUSIC DOWNLOADER", style="bold cyan", justify="center")
    subtitle_text = Text("Unduh video maupun musik langsung dari CMD", style="dim italic", justify="center")

    info = Table.grid(padding=(0, 2))
    info.add_column(justify="right")
    info.add_column(justify="left")
    info.add_row(f"{ICON_BULLET} Author", f"[bold magenta]{AUTHOR}[/bold magenta]")
    info.add_row(f"{ICON_BULLET} Version", f"[bold yellow]{VERSION}[/bold yellow]")
    info.add_row(f"{ICON_BULLET} FFmpeg", ffmpeg_display)

    inner = Table.grid()
    inner.add_row(Align.center(title_text))
    inner.add_row(Align.center(subtitle_text))
    inner.add_row("")
    inner.add_row(Align.center(info))

    panel = Panel(
        inner,
        box=box.DOUBLE,
        border_style="cyan",
        padding=(1, 4),
        title=f"[bold white]{ICON_DECOR} MR.QUIXTER TOOLS {ICON_DECOR}[/bold white]",
        subtitle="[dim]YouTube Downloader CLI[/dim]",
    )
    console.print(panel)
    console.print()


def loading_sequence():
    steps = [
        "Menyiapkan modul...",
        "Memeriksa dependensi sistem...",
        "Menyiapkan struktur folder unduhan...",
    ]
    with console.status("[cyan]Memulai...[/cyan]", spinner="dots") as status:
        for step in steps:
            status.update(f"[cyan]{step}[/cyan]")
            time.sleep(0.35)
    ensure_folders()


def main_menu() -> str:
    table = Table(show_header=False, box=box.ROUNDED, border_style="cyan", padding=(0, 2))
    table.add_column(style="bold cyan", width=3, justify="center")
    table.add_column()
    table.add_row("1", f"{ICON_VIDEO}  Download Video")
    table.add_row("2", f"{ICON_MUSIC}  Download Musik")
    table.add_row("3", "⚙  Pengaturan")
    table.add_row("4", "↻  Ulangi link yang gagal (failed.txt)")
    table.add_row("0", f"{ICON_FAIL}  Keluar", style="dim")
    console.print(Panel(table, title="[bold]MENU UTAMA[/bold]", border_style="cyan", box=box.ROUNDED))
    return Prompt.ask("Pilih menu", choices=["0", "1", "2", "3", "4"], show_choices=False)


def sub_menu(label: str) -> str:
    table = Table(show_header=False, box=box.ROUNDED, border_style="cyan", padding=(0, 2))
    table.add_column(style="bold cyan", width=3, justify="center")
    table.add_column()
    table.add_row("1", "Satuan   (1 link)")
    table.add_row("2", "Massal   (dari link.txt)")
    table.add_row("0", f"{ICON_ARROW}  Kembali", style="dim")
    console.print(Panel(table, title=f"[bold]DOWNLOAD {label.upper()}[/bold]", border_style="cyan", box=box.ROUNDED))
    return Prompt.ask("Pilih menu", choices=["0", "1", "2"], show_choices=False)


def settings_menu(cfg: dict) -> dict:
    table = Table(show_header=False, box=box.ROUNDED, border_style="cyan", padding=(0, 2))
    table.add_column(justify="right", style="bold cyan")
    table.add_column()
    table.add_row("Kualitas video", cfg["video_quality"])
    table.add_row("Kualitas audio", f"{cfg['audio_quality']} kbps")
    table.add_row("Worker paralel (mode massal)", f"{cfg['workers']} (maks {MAX_WORKERS_HARD_CAP})")
    table.add_row("Percobaan ulang jika gagal", str(cfg["max_retries"]))
    table.add_row("Unduh seluruh playlist otomatis", "Ya" if cfg["download_playlists"] else "Tidak")
    table.add_row("Lewati video yang sudah pernah diunduh", "Ya" if cfg["skip_existing"] else "Tidak")
    console.print(Panel(table, title="[bold]PENGATURAN SAAT INI[/bold]", border_style="cyan", box=box.ROUNDED))

    if not Confirm.ask("Ubah pengaturan?", default=False):
        return cfg

    console.print("\n[bold]Kualitas video:[/bold]")
    for key, (label, _) in VIDEO_QUALITY_PRESETS.items():
        console.print(f"  {key}. {label}")
    vq = Prompt.ask("Pilih", choices=list(VIDEO_QUALITY_PRESETS.keys()), default="1")
    cfg["video_quality"] = VIDEO_QUALITY_PRESETS[vq][1]

    console.print("\n[bold]Kualitas audio (MP3):[/bold]")
    for key, (label, _) in AUDIO_QUALITY_PRESETS.items():
        console.print(f"  {key}. {label}")
    aq = Prompt.ask("Pilih", choices=list(AUDIO_QUALITY_PRESETS.keys()), default="2")
    cfg["audio_quality"] = AUDIO_QUALITY_PRESETS[aq][1]

    workers = IntPrompt.ask(
        f"Jumlah worker paralel untuk mode massal (1-{MAX_WORKERS_HARD_CAP}, disarankan 2-3)",
        default=cfg["workers"],
    )
    cfg["workers"] = max(1, min(MAX_WORKERS_HARD_CAP, workers))

    cfg["max_retries"] = IntPrompt.ask("Jumlah percobaan ulang jika gagal (0-5)", default=cfg["max_retries"])
    cfg["max_retries"] = max(0, min(5, cfg["max_retries"]))

    cfg["download_playlists"] = Confirm.ask(
        "Jika link mengandung playlist, unduh seluruh playlist?", default=cfg["download_playlists"]
    )
    cfg["skip_existing"] = Confirm.ask(
        "Lewati video yang sudah pernah diunduh sebelumnya?", default=cfg["skip_existing"]
    )

    save_config(cfg)
    console.print(f"\n[bold green]{ICON_OK} Pengaturan disimpan.[/bold green]")
    return cfg


def show_video_info(info: dict):
    table = Table.grid(padding=(0, 2))
    table.add_column(justify="right")
    table.add_column(justify="left", style="bold")
    table.add_row("Judul", truncate(info.get("title", "-"), 60))
    table.add_row("Channel", info.get("uploader", "-") or "-")
    table.add_row("Durasi", format_duration(info.get("duration")))
    table.add_row("Ditonton", f"{format_number(info.get('view_count'))}x")
    console.print(Panel(table, title="Informasi Video", border_style="cyan", box=box.ROUNDED))


# =====================================================================
# LOGIKA DOWNLOAD (yt-dlp)
# =====================================================================
def fetch_info(url: str, allow_playlist: bool = False) -> dict:
    opts = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "noplaylist": not allow_playlist,
    }
    with yt_dlp.YoutubeDL(opts) as ydl:
        return ydl.extract_info(url, download=False)


def expand_to_video_items(url: str, allow_playlist: bool) -> List[Tuple[str, Optional[str], Optional[str]]]:
    """
    Ubah 1 URL menjadi daftar (watch_url, title, video_id).
    Jika URL adalah playlist dan allow_playlist=True, semua video di
    dalamnya di-expand satu per satu SEBELUM diunduh — ini kunci agar
    statistik berhasil/gagal akurat per video, bukan per playlist.
    """
    if not (allow_playlist and looks_like_playlist(url)):
        return [(url, None, None)]

    try:
        opts = {
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
            "extract_flat": "in_playlist",
            "noplaylist": False,
        }
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
    except Exception as e:
        logging.error("Gagal expand playlist %s: %s", url, e)
        # fallback: perlakukan sebagai 1 video tunggal daripada gagal total
        return [(url, None, None)]

    entries = info.get("entries") or []
    items = []
    for entry in entries:
        if not entry:
            continue
        vid = entry.get("id")
        watch_url = entry.get("url") or (f"https://www.youtube.com/watch?v={vid}" if vid else None)
        if not watch_url:
            continue
        items.append((watch_url, entry.get("title"), vid))

    return items if items else [(url, None, None)]


def build_progress_hook(progress: Progress, task_id):
    def hook(d):
        status = d.get("status")
        if status == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate")
            downloaded = d.get("downloaded_bytes", 0)
            if total:
                progress.update(task_id, total=total, completed=downloaded)
            else:
                progress.update(task_id, completed=downloaded)
        elif status == "finished":
            downloaded = d.get("downloaded_bytes") or d.get("total_bytes")
            if downloaded:
                progress.update(task_id, total=downloaded, completed=downloaded)
    return hook


def build_postprocessor_hook(progress: Progress, task_id, base_description: str, mode: str = "video"):
    """
    Dipanggil oleh yt-dlp SETELAH file mentah selesai didownload, saat FFmpeg
    memproses hasilnya (convert ke MP3 untuk audio, atau merge video+audio).
    Ini bukan proses download lagi — tidak ada total_bytes untuk dilacak,
    jadi bar dibuat indeterminate (total=None) supaya jelas beda dari
    "download 100%" murni, dan tidak terkesan macet.
    """
    label = "Mengonversi ke MP3" if mode == "musik" else "Menggabungkan video+audio"

    def hook(d):
        try:
            status = d.get("status")
            if status == "started":
                progress.update(
                    task_id,
                    total=None,  # bar jadi indeterminate, bukan nyangkut di 100%
                    description=f"{base_description} [yellow]· {label}... (bisa lama untuk video/audio panjang)[/yellow]",
                )
            elif status == "finished":
                progress.update(
                    task_id,
                    total=1,
                    completed=1,
                    description=f"[green]{ICON_OK}[/green] {base_description}",
                )
        except Exception:
            pass
    return hook


def base_retry_opts(max_retries: int) -> dict:
    """Retry granular internal yt-dlp (fragment/extractor/network), terpisah
    dari retry aplikasi (download_with_retry) yang mengulang seluruh proses."""
    return {
        "retries": max(3, max_retries * 3),
        "fragment_retries": max(3, max_retries * 3),
        "extractor_retries": max(2, max_retries),
        "socket_timeout": 30,
    }


def download_video_file(url: str, description: str, progress: Progress, task_id,
                         quality: str = "best", max_retries: int = 3, skip_existing: bool = True):
    opts = {
        "format": get_video_format(quality),
        "merge_output_format": "mp4",
        "outtmpl": str(VIDEO_DIR / "%(title)s.%(ext)s"),
        "progress_hooks": [build_progress_hook(progress, task_id)],
        "postprocessor_hooks": [build_postprocessor_hook(progress, task_id, description, mode="video")],
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "noplaylist": True,  # item di sini SELALU video tunggal (playlist sudah di-expand sebelumnya)
        "windowsfilenames": True,
        "overwrites": True,  # cegah FFmpeg diam-diam menunggu konfirmasi [y/N] kalau file sudah ada
        **base_retry_opts(max_retries),
    }
    if skip_existing:
        opts["download_archive"] = str(ARCHIVE_VIDEO_FILE)
    with yt_dlp.YoutubeDL(opts) as ydl:
        ydl.download([url])


def download_audio_file(url: str, description: str, progress: Progress, task_id,
                         quality: str = "192", max_retries: int = 3, skip_existing: bool = True):
    opts = {
        "format": "bestaudio/best",
        "outtmpl": str(MUSIC_DIR / "%(title)s.%(ext)s"),
        "postprocessors": [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": quality,
            }
        ],
        "progress_hooks": [build_progress_hook(progress, task_id)],
        "postprocessor_hooks": [build_postprocessor_hook(progress, task_id, description, mode="musik")],
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "noplaylist": True,
        "windowsfilenames": True,
        "overwrites": True,  # cegah FFmpeg diam-diam menunggu konfirmasi [y/N] kalau file sudah ada
        **base_retry_opts(max_retries),
    }
    if skip_existing:
        opts["download_archive"] = str(ARCHIVE_MUSIC_FILE)
    with yt_dlp.YoutubeDL(opts) as ydl:
        ydl.download([url])


def download_with_retry(fn, *args, max_retries: int = 3, **kwargs):
    """Retry tingkat aplikasi (mengulang seluruh ydl.download) dengan backoff.
    Bekerja bersama retry internal yt-dlp (base_retry_opts) — bukan pengganti."""
    last_err = None
    for attempt in range(1, max_retries + 2):
        try:
            fn(*args, **kwargs)
            return
        except Exception as e:
            last_err = e
            logging.warning("Percobaan %d gagal: %s", attempt, e)
            if attempt <= max_retries:
                time.sleep(min(2 ** attempt, 15))
            else:
                break
    raise last_err


def run_download(raw_items, mode: str, cfg: dict, batch: bool = False):
    """
    raw_items: list of (url, title_or_None). Setiap item di-expand dulu
    (playlist -> video individual) sebelum dihitung statistiknya, supaya
    "Berhasil/Gagal" selalu mencerminkan jumlah video sesungguhnya.
    """
    allow_playlist = cfg["download_playlists"]
    quality = cfg["video_quality"] if mode == "video" else cfg["audio_quality"]
    max_retries = cfg["max_retries"]
    skip_existing = cfg["skip_existing"]
    workers = min(cfg["workers"], MAX_WORKERS_HARD_CAP) if batch else 1

    # --- Tahap 1: expand semua URL (playlist jadi video individual) ---
    items: List[Tuple[str, Optional[str], Optional[str]]] = []
    with console.status("[cyan]Menyiapkan daftar unduhan...[/cyan]", spinner="dots"):
        for url, known_title in raw_items:
            expanded = expand_to_video_items(url, allow_playlist)
            # expand_to_video_items hanya kembalikan >1 item jika ini playlist —
            # dalam kasus itu known_title (judul video tunggal) tidak relevan.
            if len(expanded) == 1 and known_title:
                u, _t, vid = expanded[0]
                expanded = [(u, known_title, vid)]
            items.extend(expanded)

    total_items = len(items)
    if total_items > len(raw_items):
        console.print(
            f"[dim]{ICON_ARROW} {len(raw_items)} link di-expand menjadi {total_items} video "
            f"(termasuk isi playlist).[/dim]"
        )

    success = 0
    skipped = 0
    failed: List[Tuple[str, str]] = []

    columns = [
        SpinnerColumn(spinner_name="dots", style="cyan"),
        TextColumn("[bold]{task.description}", justify="left"),
        BarColumn(bar_width=26, complete_style="green", finished_style="green"),
        TaskProgressColumn(),
        DownloadColumn(),
        TransferSpeedColumn(),
        TimeRemainingColumn(),
    ]

    def process_item(idx, url, known_title, known_id, progress: Progress):
        prefix = f"[{idx}/{total_items}] " if total_items > 1 else ""
        title, video_id = known_title, known_id

        if title is None or video_id is None:
            try:
                info = fetch_info(url, allow_playlist=False)
                title = title or info.get("title", url)
                video_id = video_id or info.get("id")
            except Exception as e:
                logging.error("Gagal ambil info %s: %s", url, e)
                with print_lock:
                    console.print(f"[bold red]{ICON_FAIL} {prefix}Gagal ambil info: {truncate(url, 50)}[/bold red]")
                return ("failed", url, str(e))

        description = f"{prefix}{truncate(title, 38)}"

        if skip_existing and video_id and is_already_archived(mode, "youtube", video_id):
            task_id = progress.add_task(f"[dim]{ICON_SKIP} {description} (sudah ada)[/dim]", total=1)
            progress.update(task_id, completed=1)
            return ("skipped", url, None)

        task_id = progress.add_task(description, total=None)
        try:
            fn = download_video_file if mode == "video" else download_audio_file
            download_with_retry(
                fn, url, description, progress, task_id,
                quality=quality, max_retries=max_retries, skip_existing=skip_existing,
            )
            return ("success", url, None)
        except Exception as e:
            progress.update(task_id, description=f"[red]{ICON_FAIL} {description}[/red]")
            logging.error("Gagal unduh %s: %s", url, e)
            return ("failed", url, str(e))

    console.print()
    with Progress(*columns, console=console) as progress:
        if workers <= 1:
            for idx, (url, title, vid) in enumerate(items, start=1):
                status, u, err = process_item(idx, url, title, vid, progress)
                if status == "success":
                    success += 1
                elif status == "skipped":
                    skipped += 1
                else:
                    failed.append((u, err))
        else:
            with ThreadPoolExecutor(max_workers=workers) as executor:
                futures = {
                    executor.submit(process_item, idx, url, title, vid, progress): url
                    for idx, (url, title, vid) in enumerate(items, start=1)
                }
                for future in as_completed(futures):
                    status, u, err = future.result()
                    if status == "success":
                        success += 1
                    elif status == "skipped":
                        skipped += 1
                    else:
                        failed.append((u, err))

    write_failed_file(failed)

    console.print()
    result_style = "green" if not failed else "yellow"
    summary = Table.grid(padding=(0, 2))
    summary.add_column(justify="right")
    summary.add_column(justify="left")
    summary.add_row(f"[green]{ICON_OK} Berhasil[/green]", str(success))
    summary.add_row(f"[dim]{ICON_SKIP} Dilewati (sudah ada)[/dim]", str(skipped))
    summary.add_row(f"[red]{ICON_FAIL} Gagal[/red]", str(len(failed)))
    summary.add_row("Folder", str(VIDEO_DIR if mode == "video" else MUSIC_DIR))
    console.print(Panel(summary, title="Ringkasan Unduhan", border_style=result_style, box=box.ROUNDED))

    if failed:
        console.print(f"\n[yellow]Rincian kegagalan (lengkap di {LOG_FILE.name}):[/yellow]")
        for url, err in failed:
            console.print(f"  {ICON_FAIL} {truncate(url, 60)}")
            console.print(f"    [dim]{truncate(err, 90)}[/dim]")
        console.print(
            f"\n[dim]{len(failed)} link disimpan ke {FAILED_FILE.name}. "
            f"Jalankan ulang dengan --retry-failed atau menu 4.[/dim]"
        )

    # Penanda tegas bahwa TIDAK ADA proses lain berjalan di background —
    # tahap ini baru tercapai setelah download & konversi FFmpeg benar-benar tuntas.
    console.print(f"\n[bold green]{ICON_OK} Semua proses selesai — tidak ada unduhan yang masih berjalan.[/bold green]")


# =====================================================================
# ALUR (FLOW) — MODE INTERAKTIF
# =====================================================================
def flow_single(mode: str, cfg: dict):
    if mode == "musik" and not check_ffmpeg():
        console.print(
            f"\n[bold red]{ICON_FAIL} FFmpeg tidak ditemukan.[/bold red] "
            "Download musik butuh FFmpeg untuk konversi ke MP3."
        )
        return

    console.print()
    url = Prompt.ask(f"{ICON_ARROW} Masukkan link YouTube").strip()
    if not url or not is_valid_youtube_url(url):
        console.print(f"[bold red]{ICON_FAIL} Link tidak valid / bukan link YouTube.[/bold red]")
        return

    allow_playlist = cfg["download_playlists"]
    if looks_like_playlist(url) and not cfg["download_playlists"]:
        allow_playlist = Confirm.ask(
            f"{ICON_WARN} Link ini terdeteksi sebagai bagian dari playlist. "
            "Unduh seluruh playlist?", default=False,
        )

    try:
        with console.status("[cyan]Mengambil informasi video...[/cyan]", spinner="dots"):
            info = fetch_info(url, allow_playlist=False)
    except Exception as e:
        console.print(f"[bold red]{ICON_FAIL} Gagal mengambil info video: {e}[/bold red]")
        logging.error("Gagal fetch_info %s: %s", url, e)
        return

    console.print()
    show_video_info(info)

    label = "video" if mode == "video" else "musik (MP3)"
    if not Confirm.ask(f"\nUnduh sebagai {label}?", default=True):
        console.print("[yellow]Dibatalkan.[/yellow]")
        return

    title = info.get("title", url)
    run_cfg = dict(cfg)
    run_cfg["download_playlists"] = allow_playlist
    run_download([(url, title)], mode, run_cfg)


def flow_batch(mode: str, cfg: dict):
    if mode == "musik" and not check_ffmpeg():
        console.print(
            f"\n[bold red]{ICON_FAIL} FFmpeg tidak ditemukan.[/bold red] "
            "Download musik butuh FFmpeg untuk konversi ke MP3."
        )
        return

    if not LINK_FILE.exists():
        console.print(f"\n[bold red]{ICON_FAIL} File link.txt tidak ditemukan.[/bold red]")
        console.print("[dim]Buat file link.txt di folder berikut, isi 1 link YouTube per baris:[/dim]")
        console.print(f"[dim]  {BASE_DIR}[/dim]")
        return

    with open(LINK_FILE, "r", encoding="utf-8") as f:
        raw_links = [line.strip() for line in f if line.strip() and not line.strip().startswith("#")]

    links = [l for l in raw_links if is_valid_youtube_url(l)]
    invalid_count = len(raw_links) - len(links)

    if not links:
        console.print(f"\n[bold red]{ICON_FAIL} Tidak ada link YouTube yang valid dalam link.txt.[/bold red]")
        return

    console.print()
    console.print(f"[bold cyan]{len(links)}[/bold cyan] link valid ditemukan di link.txt")
    if invalid_count:
        console.print(f"[yellow]{ICON_WARN} {invalid_count} baris diabaikan karena bukan link YouTube.[/yellow]")
    if cfg["workers"] > 1:
        console.print(f"[dim]Mode paralel aktif: {cfg['workers']} worker sekaligus.[/dim]")

    if not Confirm.ask(f"\nLanjutkan unduh {len(links)} {mode}?", default=True):
        console.print("[yellow]Dibatalkan.[/yellow]")
        return

    items = [(url, None) for url in links]
    run_download(items, mode, cfg, batch=True)


def flow_retry_failed(cfg: dict):
    links = read_failed_file()
    if not links:
        console.print(f"\n[yellow]Tidak ada link gagal tersimpan ({FAILED_FILE.name} kosong/tidak ada).[/yellow]")
        return
    console.print(f"\n[bold cyan]{len(links)}[/bold cyan] link gagal ditemukan di {FAILED_FILE.name}")
    mode = Prompt.ask("Ulangi sebagai", choices=["video", "musik"], default="video")
    if mode == "musik" and not check_ffmpeg():
        console.print(f"[bold red]{ICON_FAIL} FFmpeg tidak ditemukan.[/bold red]")
        return
    if not Confirm.ask(f"Lanjutkan mengulang {len(links)} link?", default=True):
        console.print("[yellow]Dibatalkan.[/yellow]")
        return
    items = [(url, None) for url in links]
    run_download(items, mode, cfg, batch=True)


# =====================================================================
# MODE NON-INTERAKTIF (CLI)
# =====================================================================
def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="YouTube Video & Music Downloader — mode non-interaktif.",
    )
    parser.add_argument("--url", help="1 link YouTube untuk diunduh")
    parser.add_argument("--batch", action="store_true", help="Unduh massal dari link.txt")
    parser.add_argument("--retry-failed", action="store_true", help="Unduh ulang khusus link di failed.txt")
    parser.add_argument("--mode", choices=["video", "musik"], default="video", help="Jenis unduhan")
    parser.add_argument("--quality", help="video: best/1080/720/480/360 — musik: 320/192/128")
    parser.add_argument("--workers", type=int, help=f"Jumlah worker paralel (1-{MAX_WORKERS_HARD_CAP})")

    playlist_group = parser.add_mutually_exclusive_group()
    playlist_group.add_argument("--playlist", action="store_true", help="Unduh seluruh playlist jika terdeteksi")
    playlist_group.add_argument("--no-playlist", action="store_true", help="Paksa hanya unduh 1 video, abaikan config")

    parser.add_argument("--no-skip-existing", action="store_true", help="Unduh ulang meski video sudah pernah diunduh")
    parser.add_argument("--save-config", action="store_true", help="Simpan override di atas sebagai preferensi baru")
    parser.add_argument("--yes", action="store_true", help="Lewati semua konfirmasi (dicadangkan untuk pengembangan lanjutan)")
    return parser


def run_cli(args) -> int:
    setup_logging()
    ensure_folders()
    cfg = load_config()

    if args.quality:
        if not validate_quality(args.mode, args.quality):
            allowed = ALLOWED_VIDEO_QUALITIES if args.mode == "video" else ALLOWED_AUDIO_QUALITIES
            console.print(f"[bold red]{ICON_FAIL} Kualitas tidak valid.[/bold red]")
            console.print(f"[dim]Pilihan untuk --mode {args.mode}: {', '.join(sorted(allowed))}[/dim]")
            return 1
        if args.mode == "video":
            cfg["video_quality"] = args.quality
        else:
            cfg["audio_quality"] = args.quality

    if args.workers:
        if args.workers < 1 or args.workers > MAX_WORKERS_HARD_CAP:
            console.print(f"[bold red]{ICON_FAIL} --workers harus antara 1-{MAX_WORKERS_HARD_CAP}.[/bold red]")
            return 1
        cfg["workers"] = args.workers

    if args.playlist:
        cfg["download_playlists"] = True
    elif args.no_playlist:
        cfg["download_playlists"] = False

    if args.no_skip_existing:
        cfg["skip_existing"] = False

    if args.save_config:
        save_config(cfg)
        console.print(f"[dim]{ICON_OK} Preferensi di atas disimpan sebagai default baru.[/dim]")

    if args.mode == "musik" and not check_ffmpeg():
        console.print(f"[bold red]{ICON_FAIL} FFmpeg tidak ditemukan. Diperlukan untuk konversi MP3.[/bold red]")
        return 1

    if args.retry_failed:
        links = read_failed_file()
        if not links:
            console.print(f"[yellow]Tidak ada link gagal tersimpan di {FAILED_FILE.name}.[/yellow]")
            return 1
        items = [(url, None) for url in links]
        run_download(items, args.mode, cfg, batch=True)
        return 0

    if args.batch:
        if not LINK_FILE.exists():
            console.print(f"[bold red]{ICON_FAIL} link.txt tidak ditemukan di {BASE_DIR}.[/bold red]")
            return 1
        with open(LINK_FILE, "r", encoding="utf-8") as f:
            raw_links = [line.strip() for line in f if line.strip() and not line.strip().startswith("#")]
        links = [l for l in raw_links if is_valid_youtube_url(l)]
        if not links:
            console.print(f"[bold red]{ICON_FAIL} Tidak ada link valid di link.txt.[/bold red]")
            return 1
        items = [(url, None) for url in links]
        run_download(items, args.mode, cfg, batch=True)
        return 0

    if args.url:
        if not is_valid_youtube_url(args.url):
            console.print(f"[bold red]{ICON_FAIL} Link tidak valid.[/bold red]")
            return 1
        run_download([(args.url, None)], args.mode, cfg)
        return 0

    console.print("[yellow]Tidak ada --url, --batch, atau --retry-failed diberikan. Gunakan --help untuk bantuan.[/yellow]")
    return 1


# =====================================================================
# MAIN
# =====================================================================
def main():
    setup_logging()
    loading_sequence()
    cfg = load_config()
    print_banner()

    if not check_ffmpeg():
        console.print(
            Panel(
                f"[yellow]{ICON_WARN} FFmpeg tidak ditemukan di sistem.[/yellow]\n"
                "Fitur konversi ke MP3 dan penggabungan video kualitas terbaik\n"
                "membutuhkan FFmpeg. Unduh di ffmpeg.org lalu tambahkan ke PATH.",
                border_style="yellow",
                title="Peringatan",
                box=box.ROUNDED,
            )
        )
        console.print()

    while True:
        choice = main_menu()
        if choice == "0":
            console.print(f"\n[cyan]Sampai jumpa! — {AUTHOR}[/cyan]")
            break

        if choice == "3":
            cfg = settings_menu(cfg)
            console.print()
            print_banner()
            continue

        if choice == "4":
            flow_retry_failed(cfg)
            console.print()
            if not Confirm.ask("Kembali ke menu utama?", default=True):
                console.print(f"\n[cyan]Sampai jumpa! — {AUTHOR}[/cyan]")
                break
            print_banner()
            continue

        mode = "video" if choice == "1" else "musik"
        sub = sub_menu(mode)

        if sub == "0":
            print_banner()
            continue
        elif sub == "1":
            flow_single(mode, cfg)
        elif sub == "2":
            flow_batch(mode, cfg)

        console.print()
        if not Confirm.ask("Kembali ke menu utama?", default=True):
            console.print(f"\n[cyan]Sampai jumpa! — {AUTHOR}[/cyan]")
            break
        print_banner()


if __name__ == "__main__":
    try:
        parser = build_arg_parser()
        parsed_args = parser.parse_args()
        if parsed_args.url or parsed_args.batch or parsed_args.retry_failed:
            sys.exit(run_cli(parsed_args))
        else:
            main()
    except KeyboardInterrupt:
        console.print("\n\n[yellow]Program dihentikan oleh pengguna.[/yellow]")
        sys.exit(0)
    except Exception as e:
        console.print(f"\n[bold red]{ICON_FAIL} Terjadi kesalahan tak terduga: {e}[/bold red]")
        logging.exception("Kesalahan tak terduga")
        sys.exit(1)
