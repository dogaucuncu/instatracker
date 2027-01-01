#!/usr/bin/env python3
"""
InstaTracker CLI — Terminal arayüzü
Kullanım: python cli.py <komut>
"""
import logging
import logging.handlers
import sys
from datetime import datetime, timezone, tzinfo
from pathlib import Path
from typing import NoReturn, Optional

# Add backend dir to path
sys.path.insert(0, str(Path(__file__).parent))

import click
from rich.console import Console
from rich.markup import escape
from rich.table import Table
from rich.panel import Panel
from rich import box
from rich.prompt import Prompt, Confirm

import config
import database as db
from services import instagram_service as ig
from services import tracker_service

console = Console()

# Times are stored in UTC and shown in this zone; None is the computer's own.
_DISPLAY_TZ: Optional[tzinfo] = None

# Exit status of a command interrupted with Ctrl+C, as shells report it.
_INTERRUPTED = 130


def _fail(message: str) -> NoReturn:
    """Print an error and end the command with a non-zero exit status.

    Scripts and scheduled tasks read the exit status, so a failed scan must not
    end with the 0 of a successful one.
    """
    console.print(f"[red]✗ {escape(message)}[/]")
    raise SystemExit(1)


def _local(iso: Optional[str], with_time: bool = True) -> str:
    """A stored UTC timestamp in local time, e.g. 18.12.2026 14:05."""
    if not iso:
        return "—"
    try:
        moment = datetime.fromisoformat(iso)
    except ValueError:
        return iso
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    moment = moment.astimezone(_DISPLAY_TZ)
    return moment.strftime("%d.%m.%Y %H:%M" if with_time else "%d.%m.%Y")


def _window(start_iso: Optional[str], end_iso: Optional[str]) -> str:
    """When an event happened, as the span between two scans.

    Instagram records no moment for an unfollow, only who follows an account
    now: the honest answer is "after the scan that last saw them, by the one
    that noticed". Same as the web interface's date column.
    """
    if not end_iso:
        return "—"
    if not start_iso or start_iso >= end_iso:
        return f"en geç {_local(end_iso, with_time=False)}"
    start_day, end_day = _local(start_iso, False), _local(end_iso, False)
    if start_day == end_day:
        return f"{start_day} {_local(start_iso)[-5:]}–{_local(end_iso)[-5:]}"
    return f"{start_day} – {end_day}"


def _setup_logging() -> None:
    """Send the services' log records to data/cli.log, not the terminal.

    Without a handler Python prints warnings and errors on the terminal, a scan
    error as an English log line with a full traceback over the message meant
    for the user. The file keeps them for when something needs looking into.
    """
    root = logging.getLogger()
    path = config.DATA_DIR / "cli.log"
    for old in [h for h in root.handlers if getattr(h, "_instatracker_cli", False)]:
        if Path(getattr(old, "baseFilename", "")) == path:
            return
        root.removeHandler(old)  # the data directory moved (tests do this)
        old.close()
    handler = logging.handlers.RotatingFileHandler(
        path, maxBytes=1_000_000, backupCount=1, encoding="utf-8",
    )
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    setattr(handler, "_instatracker_cli", True)
    root.addHandler(handler)
    root.setLevel(logging.INFO)


def _require_saved_login() -> None:
    """For commands that only read records: is there a signed-in account?

    Decided from session.json alone, without asking Instagram: showing what is
    already stored needs no network, and every check would be one more request
    from the account.
    """
    if not click.get_current_context().obj.get("signed_in"):
        _fail("Giriş yapılmamış. Lütfen önce 'python cli.py login' komutunu çalıştırın.")


def _require_live_login() -> None:
    """For commands that talk to Instagram: a session Instagram still accepts.

    Call it while holding ig.exclusive(): it asks Instagram.
    """
    try:
        if ig.is_logged_in() or ig.load_session():
            return
    except ig.InstagramError as e:
        _fail(str(e))
    _fail("Giriş yapılmamış ya da oturum sona ermiş. Lütfen 'python cli.py login' komutunu çalıştırın.")


@click.group()
@click.pass_context
def cli(ctx: click.Context):
    """🔍 InstaTracker — Instagram Takipçi Takip Sistemi"""
    _setup_logging()
    db.init_db()
    # Each account has its own database: open the signed-in one's, so commands
    # that only read records show that account's.
    ctx.ensure_object(dict)["signed_in"] = ig.use_saved_account()


# ── Sign-in ──────────────────────────────────────────────────────────────────

def _ask_code(result: dict) -> dict:
    """Ask for the 2FA code; one retry if it was mistyped."""
    if result.get("message"):
        console.print(f"[yellow]{escape(result['message'])}[/]")
    else:
        console.print("[yellow]📱 2FA doğrulaması gerekiyor.[/]")
    outcome: dict = {}
    for attempt in range(2):
        code = Prompt.ask("Doğrulama kodunu girin").strip().replace(" ", "")
        with console.status("[bold green]Kod doğrulanıyor..."):
            outcome = ig.verify_2fa(code)
        if outcome["status"] == "ok" or attempt == 1:
            break
        console.print(f"[yellow]{escape(outcome.get('message') or 'Kod kabul edilmedi.')}[/]")
    return outcome


def _wait_for_approval() -> dict:
    """Instagram wants the sign-in approved on the phone: wait for the user."""
    console.print(
        "[yellow]📲 Instagram bu girişin telefondan onaylanmasını istiyor. "
        "Telefonundaki Instagram bildirimini onayla.[/]"
    )
    while True:
        if not Confirm.ask("Onayladın mı? (Hayır dersen giriş iptal edilir)", default=True):
            return {"status": "cancelled"}
        with console.status("[bold green]Onay denetleniyor..."):
            outcome = ig.retry_challenge()
        if outcome["status"] != "challenge_still_pending":
            return outcome
        console.print(f"[yellow]{escape(outcome.get('message') or 'Instagram henüz onaylamadı.')}[/]")


@cli.command()
def login():
    """Instagram hesabınıza giriş yapın."""
    try:
        with ig.exclusive("giriş"):
            _login()
    except ig.Busy as e:
        _fail(str(e))


def _login() -> None:
    # A saved session Instagram still accepts is reused: a password login
    # when none is needed is one of the strongest bot signals there is.
    try:
        with console.status("[bold green]Kayıtlı oturum denetleniyor..."):
            reused = ig.load_session()
    except ig.InstagramError as e:
        _fail(f"{e} (Kayıtlı oturumun duruyor; yerine şifreyle yeni giriş yapmak istersen "
              f"önce 'python cli.py logout'.)")
    if reused:
        account = db.get_account() or ig.save_signed_in_account()
        console.print(
            f"[green]✓ Zaten giriş yapılmış: @{escape(account['username'])}. "
            f"Başka hesaba geçmek için önce 'python cli.py logout'.[/]"
        )
        return

    console.print(Panel("[bold magenta]InstaTracker — Giriş[/]", box=box.ROUNDED))
    username = Prompt.ask("📧 Instagram kullanıcı adı").strip().lstrip("@")
    password = Prompt.ask("🔑 Şifre", password=True)
    if not username or not password:
        _fail("Kullanıcı adı ve şifre gerekli.")

    with console.status("[bold green]Giriş yapılıyor..."):
        result = ig.login(username, password)

    # Approval and code can follow each other (approval, then an SMS code), so
    # keep answering until Instagram says yes or no.
    for _ in range(4):
        if result["status"] == "challenge_required":
            result = _wait_for_approval()
        elif result["status"] == "2fa_required":
            result = _ask_code(result)
        else:
            break

    if result["status"] == "cancelled":
        console.print("[dim]Giriş iptal edildi.[/]")
        return
    if result["status"] != "ok":
        _fail(f"Giriş başarısız: {result.get('message') or 'bilinmeyen hata'}")

    try:
        info = ig.save_signed_in_account()
    except Exception as e:
        _fail(f"Giriş yapıldı ama hesap bilgileri alınamadı: {e}")
    console.print(f"[bold green]✓ Giriş başarılı! Hoş geldiniz, @{escape(info['username'])}[/]")


@cli.command()
def logout():
    """Çıkış yapın."""
    try:
        with ig.exclusive("çıkış"):
            ig.logout()
    except ig.Busy as e:
        _fail(str(e))
    console.print("[green]✓ Çıkış yapıldı.[/]")


@cli.command()
def status():
    """Giriş durumunu ve hesap bilgilerini göster."""
    _require_saved_login()
    account = db.get_account()
    stats = db.get_dashboard_stats()
    name = f"@{escape(account['username'])}" if account else "(hesap bilgisi henüz kaydedilmedi)"
    full_name = escape(account.get("full_name") or "") if account else ""
    last_scan = _local(stats["last_scan"]) if stats.get("last_scan") else "Henüz yok"
    console.print(Panel(
        f"[bold]👤 {name}[/]\n"
        f"[dim]{full_name}[/]\n\n"
        f"👥 Takipçi: [cyan]{stats['follower_count']}[/]  |  "
        f"👣 Takip: [cyan]{stats['following_count']}[/]\n"
        f"📊 Toplam tarama: [cyan]{stats['total_scans']}[/]\n"
        f"🕐 Son tarama: [cyan]{last_scan}[/]\n\n"
        f"[dim]Oturumun Instagram'da hâlâ geçerli olup olmadığı bir sonraki "
        f"taramada ya da girişte denetlenir.[/]",
        title="[magenta]Hesap Durumu[/]",
        box=box.ROUNDED,
    ))


# ── Scan ─────────────────────────────────────────────────────────────────────

@cli.command()
def scan():
    """Takipçi listesini tara ve değişiklikleri tespit et."""
    try:
        tracker_service.check_scan_allowed()
    except tracker_service.ScanTooSoon as e:
        console.print(f"[yellow]⏳ {escape(str(e))}[/]")
        raise SystemExit(1)
    try:
        with ig.exclusive("tarama"):
            _require_live_login()
    except ig.Busy as e:
        _fail(str(e))

    console.print(Panel("[bold cyan]🔍 Tarama Başlatılıyor...[/]", box=box.ROUNDED))
    console.print("[dim]Bu işlem hesabınızdaki takipçi sayısına bağlı olarak birkaç dakika sürebilir. "
                  "Ctrl+C ile durdurabilirsiniz.[/]\n")

    try:
        with console.status("[bold green]Takipçiler ve takip edilenler çekiliyor..."):
            result = tracker_service.run_scan()
    except KeyboardInterrupt:
        console.print("[yellow]Tarama durduruldu.[/]")
        raise SystemExit(_INTERRUPTED)
    except Exception as e:
        _fail(f"Tarama hatası: {e}")

    console.print(f"[bold green]✓ {escape(result['message'])}[/]\n")

    if result["status"] == "completed":
        table = Table(box=box.SIMPLE_HEAVY)
        table.add_column("Metrik", style="bold")
        table.add_column("Değer", style="cyan")
        table.add_row("🆕 Yeni Takipçi", str(result["new_followers"]))
        table.add_row("👋 Takipten Çıkan", str(result["lost_followers"]))
        table.add_row("📝 Yeni Kayıt", str(result["events_created"]))
        for key, label in (
            ("missing_but_following", "👀 Listede yok ama takip ediyor"),
            ("unverified", "❔ Doğrulanamadı (sonra denenecek)"),
            ("deferred", "⏭  Bu taramada sorgulanmadı"),
        ):
            if result.get(key):
                table.add_row(label, str(result[key]))
        console.print(table)


# ── Lists ────────────────────────────────────────────────────────────────────

@cli.command()
def unfollowers():
    """Sizi takipten çıkan kullanıcıları listele."""
    _require_saved_login()
    _print_event_table("👋 Takipten Çıkanlar", "unfollowed")


@cli.command()
def blockers():
    """Sizi engelleyen kullanıcıları listele."""
    _require_saved_login()
    _print_event_table("🚫 Engelleyenler", "blocked")


@cli.command()
def deactivated():
    """Hesabını kapatan/devre dışı bırakan kullanıcıları listele."""
    _require_saved_login()
    _print_event_table("⛔ Hesap Kapatanlar", "deactivated")


@cli.command()
def new_followers():
    """Yeni takipçileri listele."""
    _require_saved_login()
    _print_event_table("🆕 Yeni Takipçiler", "new_follower")


def _print_event_table(title: str, event_type: str):
    events = db.get_events(event_type=event_type, limit=-1)
    if not events:
        console.print(f"[yellow]Henüz kayıtlı {title.lower()} yok.[/]")
        return

    departure = event_type in ("unfollowed", "blocked", "deactivated")
    table = Table(title=title, box=box.ROUNDED, show_lines=True)
    table.add_column("#", style="dim", min_width=4)
    table.add_column("Kullanıcı Adı", style="bold magenta")
    table.add_column("Ad Soyad", style="white")
    table.add_column("Ne zaman (iki tarama arası)", style="dim")
    if departure:
        table.add_column("Hala Takip?", style="bold")

    for i, ev in enumerate(events, 1):
        # Names come from Instagram and may hold anything, brackets included:
        # escaped, or rich would read "[/]" in a name as markup and fail.
        row = [
            str(i),
            f"@{escape(ev['username'])}",
            escape(ev.get("full_name") or ""),
            _window(ev.get("window_start"), ev["detected_at"]),
        ]
        if departure:
            row.append("[bold yellow]⚠ Evet[/]" if ev["still_following"] else "[green]Hayır[/]")
        table.add_row(*row)

    console.print(table)
    console.print(f"[dim]Toplam: {len(events)} kayıt[/]")


# ── Actions ──────────────────────────────────────────────────────────────────

def _ask_instagram_who(username: str) -> Optional[dict]:
    """Look the name up on Instagram (one request), holding the client."""
    try:
        with ig.exclusive("kullanıcı arama"):
            _require_live_login()
            with console.status(f"[bold green]@{escape(username)} Instagram'da aranıyor..."):
                return ig.find_user_by_username(username)
    except ig.Busy as e:
        _fail(str(e))
    except Exception as e:
        _fail(f"Instagram'da arama yapılamadı: {ig.describe(e) or e}")


def _resolve_person(username: str) -> dict:
    """The one person `username` means, from the records or, if need be, Instagram.

    Records first: a single match is that person, whatever they are called now,
    because the pk on the record never changes. Instagram is asked only when
    the records know nobody by that name (renamed since the last scan) or more
    than one person (a name passed from one account to another): its answer
    names who holds the username today.
    """
    people = db.find_people_by_username(username)
    if len(people) == 1:
        return people[0]

    found = _ask_instagram_who(username)
    if found is None:
        _fail(f"@{username} kayıtlarda da Instagram'da da bulunamadı.")
    # The records may know them under their old name.
    record = next(iter(db.find_people_by_pk(found["pk"])), None)
    person = {
        "user_pk": found["pk"],
        "username": found["username"],
        "full_name": found["full_name"],
        "followed": bool(record and record["followed"]),
        "recorded": record is not None,
    }
    if record and record["username"].lower() != found["username"].lower():
        console.print(f"[dim]Kayıtlarda @{escape(record['username'])} adıyla geçiyor; "
                      f"adını değiştirmiş.[/]")
    if len(people) > 1:
        console.print(f"[dim]@{escape(username)} adı kayıtlarda {len(people)} farklı kişide geçiyor; "
                      f"Instagram'a göre şu an bu kişinin.[/]")
    return person


@cli.command()
@click.argument("username")
def unfollow(username: str):
    """Belirli bir kullanıcıyı takipten çık.\n\nÖrnek: python cli.py unfollow kullanici_adi"""
    _require_saved_login()
    username = username.strip().lstrip("@")
    if not ig.is_valid_username(username):
        _fail(f"Geçersiz kullanıcı adı: @{username} (yalnızca harf, rakam, nokta ve alt çizgi).")

    person = _resolve_person(username)
    who = f"@{escape(person['username'])}"
    if person.get("full_name"):
        who += f" ({escape(person['full_name'])})"
    if person.get("recorded") is False:
        console.print("[yellow]Bu kişi kayıtlarında hiç geçmiyor; doğru kişi olduğundan emin ol.[/]")
    elif not person["followed"]:
        console.print("[dim]Not: son taramada takip ettiklerin arasında değildi.[/]")
    if not Confirm.ask(f"[yellow]{who}[/] kullanıcısını takipten çıkmak istediğinizden emin misiniz?"):
        console.print("[dim]İptal edildi.[/]")
        return

    try:
        with ig.exclusive("takipten çıkma"):
            _require_live_login()
            with console.status(f"[yellow]{who} takipten çıkılıyor..."):
                success = ig.unfollow_user(person["user_pk"])
    except (ig.Busy, ig.InstagramError) as e:
        _fail(str(e))

    if not success:
        _fail(f"@{person['username']} takipten çıkarılırken hata oluştu.")
    db.update_event_still_following(person["user_pk"], False)
    console.print(f"[bold green]✓ {who} takipten çıkarıldı.[/]")


@cli.command()
def stats():
    """Genel istatistikleri göster."""
    _require_saved_login()
    data = db.get_dashboard_stats()

    table = Table(title="📊 InstaTracker İstatistikleri", box=box.ROUNDED)
    table.add_column("Metrik", style="bold white")
    table.add_column("Değer", style="bold cyan", justify="right")

    table.add_row("👥 Mevcut Takipçi", str(data["follower_count"]))
    table.add_row("👣 Takip Ettiklerim", str(data["following_count"]))
    table.add_row("─" * 20, "─" * 10)
    table.add_row("👋 Takipten Çıkanlar", str(data["unfollowed"]))
    table.add_row("🚫 Engelleyenler", str(data["blocked"]))
    table.add_row("⛔ Hesap Kapatanlar", str(data["deactivated"]))
    table.add_row("🆕 Yeni Takipçiler", str(data["new_followers"]))
    table.add_row("─" * 20, "─" * 10)
    table.add_row("⚠  Hala Takip Ettiklerim", str(data["still_following_count"]))
    table.add_row("─" * 20, "─" * 10)
    table.add_row("🔍 Toplam Tarama", str(data["total_scans"]))
    table.add_row("🕐 Son Tarama", _local(data["last_scan"]) if data.get("last_scan") else "Henüz yok")

    console.print(table)


if __name__ == "__main__":
    cli()
