import logging
import time
import random
from contextlib import suppress
from datetime import datetime, timedelta
from functools import cache
from typing import Callable, Optional

from instagrapi.exceptions import ClientConnectionError, LoginRequired

import database as db
from services import instagram_service as ig
from config import (
    INTER_FETCH_MIN_DELAY,
    INTER_FETCH_MAX_DELAY,
    LISTING_COMPLETE_SHARE,
    MAX_PERSON_CHECKS_PER_SCAN,
    MIN_SCAN_INTERVAL_MINUTES,
    SNAPSHOTS_TO_KEEP,
    SUSPICIOUS_LOSS_SHARE,
)

logger = logging.getLogger(__name__)


class ScanTooSoon(Exception):
    """Raised when the previous scan is too recent to safely run another."""


class EmptyFetch(Exception):
    """Raised when Instagram returns an empty list that should have entries."""


class IncompleteFetch(Exception):
    """Raised when the follower list came back far shorter than the profile says."""


def check_scan_allowed() -> None:
    """Refuse to enumerate the whole account again right after the last time.

    Instagram's "Daha Sonra Tekrar Dene" restriction is driven by how often an
    account performs an action, not by how many followers it has. Two full
    follower+following enumerations minutes apart is the shape it looks for.
    """
    if not MIN_SCAN_INTERVAL_MINUTES:
        return

    last = db.get_last_scan_time()
    if not last:
        return
    try:
        previous = datetime.fromisoformat(last)
    except ValueError:
        return

    earliest = previous + timedelta(minutes=MIN_SCAN_INTERVAL_MINUTES)
    remaining = earliest - db.utcnow()
    if remaining.total_seconds() > 0:
        minutes = max(1, round(remaining.total_seconds() / 60))
        raise ScanTooSoon(
            f"Instagram'ın hesabı kısıtlamaması için taramalar arasında en az "
            f"{MIN_SCAN_INTERVAL_MINUTES} dakika bekleniyor. "
            f"Yaklaşık {minutes} dakika sonra tekrar deneyin."
        )


def _reject_empty_fetch(label: str, fetched: list, previous: Optional[list],
                        profile_count: Callable[[], Optional[int]]) -> None:
    """Abort the scan when a list came back empty but should not be.

    An account really can follow nobody: an empty list is believed if the last
    scan's was empty too, or else if the profile says 0. In the first scan
    (previous is None) also if the profile cannot be read.
    """
    if fetched or previous == []:
        return
    expected = profile_count()
    if expected == 0 or (expected is None and previous is None):
        return
    raise EmptyFetch(
        f"Instagram {label} listesini boş döndürdü. Bu genellikle geçici bir "
        f"kısıtlama işaretidir; hiçbir veri kaydedilmedi. Lütfen daha sonra "
        f"tekrar deneyin."
    )


def _missing(fetched: int, expected: Optional[int]) -> int:
    """How many people a list lacks if it is well short of the count on the profile, else 0."""
    if expected is None or fetched >= LISTING_COMPLETE_SHARE * expected:
        return 0
    return expected - fetched


def run_scan() -> dict:
    """Run one scan while holding the Instagram client (see ig.exclusive).

    Raises ig.Busy at once if another operation holds it, and ScanTooSoon if the
    rate guard says no.
    """
    # Enforced here rather than only at the call sites, so no entry point can
    # start a full enumeration without passing the rate guard.
    check_scan_allowed()
    with ig.exclusive("yeni bir tarama"):
        # Checked again under the lock: two requests that both passed the
        # check above must not both scan.
        check_scan_allowed()
        db.close_interrupted_scans()
        return _run_scan()


def scan_history(limit: int, before: Optional[int] = None) -> list[dict]:
    """db.get_scan_history(), where "running" means that the scan really is.

    A scan holds the Instagram lock until it ends, here or in the CLI. A row that
    says "running" while the lock is free belongs to a process that was killed.
    """
    if db.get_current_scan():
        with suppress(ig.Busy), ig.exclusive("kontrol"):
            db.close_interrupted_scans()
    return db.get_scan_history(limit, before)


def summary(lost: int, new: int) -> str:
    return f"Tarama tamamlandı. {lost} kişi takibi bıraktı, {new} yeni takipçi var."


def _listing_looks_incomplete(lost: int, previous: int) -> bool:
    """Too many people missing at once to be ordinary departures."""
    return lost > MAX_PERSON_CHECKS_PER_SCAN and lost > SUSPICIOUS_LOSS_SHARE * previous


def _run_scan() -> dict:
    """
    Full scan, in two halves: everything that asks Instagram, then everything
    that writes.
    1. Fetch current followers + following
    2. Compare with the previous follower snapshot
    3. Work out why each missing person is missing (per-person checks)
    4. Save snapshots, refresh flags, record events
    Returns a summary dict.
    """
    scan_id = db.create_scan()
    events_created = 0
    reached_instagram = False
    # The counts on the profile, asked for in the first scan or if a list looks short, and once.
    profile_counts = cache(ig.get_own_counts)

    try:
        # ── 1. Fetch from Instagram ────────────────────────────────────────
        # Land on the feed first so the follower list is not the opening
        # request of the session.
        ig.open_app()
        reached_instagram = True

        is_first_scan = db.get_snapshot_count() == 0
        if is_first_scan:
            # No earlier list shows whether this one is whole; the profile does.
            # Asked before the lists: a refusal then costs one request, not all of them.
            profile_counts()

        logger.info("[Scan %d] Fetching followers...", scan_id)
        current_followers = ig.get_followers()

        # Pause between the two bulk enumerations so they don't read as one
        # back-to-back scraping burst.
        pause = random.uniform(INTER_FETCH_MIN_DELAY, INTER_FETCH_MAX_DELAY)
        logger.info("[Scan %d] Pausing %.1fs before fetching following...", scan_id, pause)
        time.sleep(pause)

        logger.info("[Scan %d] Fetching following...", scan_id)
        current_following = ig.get_following()

        # Build lookup sets
        current_follower_pks = {u["pk"] for u in current_followers}
        current_following_pks = {u["pk"] for u in current_following}

        # ── 2. Load previous snapshot for comparison ───────────────────────
        previous_followers = db.get_latest_follower_snapshot_users()  # Before saving new one
        previous_following = db.get_latest_following_snapshot_users()

        # ── 2b. Reject a fetch that came back suspiciously empty ───────────
        # A soft-blocked account gets HTTP 200 with an empty user array rather
        # than an error. Trusting that would be destructive: an empty follower
        # list makes *every* existing follower look like they unfollowed, and an
        # empty following list would clear every "Hala Takip Ediyorsunuz" flag.
        # As the first scan's baseline, it would make everyone a new follower.
        _reject_empty_fetch("takipçi", current_followers,
                            None if is_first_scan else previous_followers,
                            lambda: profile_counts().get("followers"))
        _reject_empty_fetch("takip edilen", current_following,
                            None if is_first_scan else previous_following,
                            lambda: profile_counts().get("following"))

        if is_first_scan:
            # A short list is still a baseline: whoever is in it can be missed from
            # now on. Refusing it would shut out an account whose profile counts
            # people that no list shows. But nobody else is a new follower just for
            # being in the next list, so remember how many it lacks (3c below).
            missing = _missing(len(current_followers), profile_counts().get("followers"))
            following_missing = _missing(len(current_following), profile_counts().get("following"))
            # One transaction: the baseline and the finished scan row land together.
            with db.transaction():
                db.save_follower_snapshot(scan_id, current_followers, missing=missing)
                db.save_following_snapshot(scan_id, current_following)
                db.sync_still_following(current_following_pks)
                logger.info(
                    "[Scan %d] First scan — baseline created, no comparison possible yet "
                    "(the lists lack %d followers and %d followed)", scan_id, missing, following_missing,
                )
                db.complete_scan(scan_id, 0, 0)
            message = ("İlk tarama tamamlandı! Takipçi listesi kaydedildi. "
                       "Bir sonraki taramada değişiklikler tespit edilecek.")
            if missing:
                message += (
                    f" Liste eksik geldi ({len(current_followers)} kişi; profil "
                    f"{len(current_followers) + missing} gösteriyor): eksik kalanlar sonraki "
                    f"taramalarda listeye girince yeni takipçi sayılmayacak."
                )
            if following_missing:
                message += (
                    f" Takip ettiklerinin listesi eksik geldi ({len(current_following)} kişi; profil "
                    f"{len(current_following) + following_missing} gösteriyor); sonraki taramada yeniden alınır."
                )
            return {
                "scan_id": scan_id,
                "status": "first_scan",
                "new_followers": 0,
                "lost_followers": 0,
                "events_created": 0,
                "message": message,
            }

        # ── 3. Detect changes ──────────────────────────────────────────────
        # Snapshot rows carry user_pk (TEXT NOT NULL); freshly fetched users
        # carry pk. Indexing rather than .get() makes a row with neither fail
        # loudly here instead of becoming a None pk checked against Instagram.
        previous_follower_map = {u.get("pk") or u["user_pk"]: u for u in previous_followers}
        previous_follower_pks = set(previous_follower_map)
        current_follower_map = {u["pk"]: u for u in current_followers}

        lost_pks = previous_follower_pks - current_follower_pks
        new_pks = current_follower_pks - previous_follower_pks

        logger.info("[Scan %d] Lost: %d | New: %d", scan_id, len(lost_pks), len(new_pks))

        # ── 3b. Is the list itself short? ──────────────────────────────────
        # Each missing person costs two individual lookups. When far more are
        # missing than ever leave at once, ask Instagram once how many
        # followers the profile has: a list well short of that is an
        # incomplete fetch, and checking every "missing" person would be hours
        # of scraping-shaped traffic over people who never left.
        if _listing_looks_incomplete(len(lost_pks), len(previous_follower_pks)):
            expected = profile_counts().get("followers")
            fetched = len(current_followers)
            if expected is None or fetched < LISTING_COMPLETE_SHARE * expected:
                shown = "okunamadı" if expected is None else f"{expected} takipçi gösteriyor"
                raise IncompleteFetch(
                    f"Instagram takipçi listesini eksik döndürdü: liste {fetched} kişi "
                    f"getirdi, önceki taramada {len(previous_follower_pks)} kişi vardı, "
                    f"profil ise {shown}. Bu genellikle geçici bir kısıtlama işaretidir; "
                    f"hiçbir veri kaydedilmedi ve kimse tek tek sorgulanmadı. Birkaç saat "
                    f"sonra tekrar deneyin."
                )
            logger.info(
                "[Scan %d] %d missing, but the list (%d) matches the profile count (%d): "
                "real departures", scan_id, len(lost_pks), fetched, expected,
            )

        # ── 3c. Was the list we compare with short? ────────────────────────
        # Only the first list can be (and those that replace it, until one is
        # whole). People who are in this one just because it is more complete are
        # not new followers; nothing tells them from those who are, so believe
        # whichever explains more of them.
        missing = db.get_latest_follower_snapshot_missing()
        unannounced = 0
        if missing:
            expected = profile_counts().get("followers")
            if expected is None:
                filled = len(new_pks)     # cannot tell; the next scan asks again
            else:
                filled = missing - _missing(len(current_followers), expected)
                missing -= filled
            if 2 * filled > len(new_pks):
                unannounced, new_pks = len(new_pks), set()

        # The same question for the following list, if anyone is missing from it.
        # Nobody is looked up because of this list, so a short one does not stop
        # the scan: it only proves nothing about the people it leaves out.
        previous_following_pks = {u["user_pk"] for u in previous_following}
        following_short_of = None   # the count on the profile, if the list is well short of it
        if previous_following_pks - current_following_pks:
            expected = profile_counts().get("following")
            if expected is not None and len(current_following) < LISTING_COMPLETE_SHARE * expected:
                following_short_of = expected
                logger.warning(
                    "[Scan %d] Following list is short: %d of %d; keeping the previous one",
                    scan_id, len(current_following), expected,
                )

        # At most MAX_PERSON_CHECKS_PER_SCAN people are looked up per scan. The
        # rest stay in the snapshot unverified, like a check that could not
        # answer, and a later scan meets them again. Random order, so people
        # whom Instagram keeps omitting cannot take every slot scan after scan.
        to_check = list(lost_pks)
        random.shuffle(to_check)
        deferred_pks = to_check[MAX_PERSON_CHECKS_PER_SCAN:]
        to_check = to_check[:MAX_PERSON_CHECKS_PER_SCAN]
        if deferred_pks:
            logger.info(
                "[Scan %d] Checking %d of %d missing people this scan; %d deferred",
                scan_id, len(to_check), len(lost_pks), len(deferred_pks),
            )

        # ── 4. Decide what each absence means ──────────────────────────────
        # Observe first, write afterwards. Nothing is stored until every
        # request to Instagram has answered, so a throttle or a crash halfway
        # through the checks leaves the database as it was, and the next scan
        # compares against the same baseline and meets the same people again.
        # Writing the snapshot first used to make a half-finished scan lose
        # whoever it had not reached yet.
        departures = []   # (user, event_type, status): to be recorded
        still_here = []   # Instagram confirmed they follow: kept as observed
        undecided = []    # the check could not answer: kept, flagged as assumed
        deferred = [previous_follower_map[pk] for pk in deferred_pks]  # not checked: same
        for pk in to_check:
            user = previous_follower_map[pk]
            username = user["username"]

            status = ig.check_user_status(pk, username)
            if status == "deactivated":
                departures.append((user, "deactivated", status))
                continue
            if status == "blocked":
                departures.append((user, "blocked", status))
                continue

            # The account is healthy and simply absent from the listing. That
            # is the one case where a single missed page looks exactly like an
            # unfollow, so ask Instagram outright before writing a record the
            # interface will present as fact.
            confirmed = ig.confirms_unfollow(pk, username)
            if confirmed is False:
                still_here.append(user)
                logger.info(
                    "[Scan %d] @%s is missing from the listing but still follows us "
                    "— kept in the snapshot, no event recorded", scan_id, username
                )
            elif confirmed is None:
                undecided.append(user)
                logger.warning(
                    "[Scan %d] Could not verify @%s — kept in the snapshot, "
                    "the next scan checks again", scan_id, username
                )
            else:
                departures.append((user, "unfollowed", status))

        # ── 5. Write ───────────────────────────────────────────────────────
        # People the listing missed but who are not known to have left stay in
        # the snapshot. Left out, they would vanish from the baseline: the next
        # scan would compare two lists that both lack them and never look again
        # (an unverified departure would go unrecorded for good), and once the
        # listing included them again they would be announced as new followers.
        def as_follower(user):
            return {
                "pk": user.get("pk") or user.get("user_pk"),
                "username": user["username"],
                "full_name": user.get("full_name"),
                "profile_pic_url": user.get("profile_pic_url"),
            }

        kept = [as_follower(u) for u in still_here + undecided + deferred]
        assumed_pks = frozenset(as_follower(u)["pk"] for u in undecided + deferred)
        # Everything from here to the finished scan row is one transaction
        # (db.transaction): a crash or Ctrl+C in between stores none of it, and
        # the next scan finds the same changes again instead of a snapshot
        # whose events were never written.
        with db.transaction():
            db.save_follower_snapshot(scan_id, current_followers + kept,
                                      assumed_pks=assumed_pks, missing=missing)
            if following_short_of is None:
                db.save_following_snapshot(scan_id, current_following)

            # Re-derive still_following for every past event: a single scan only
            # meets the people who changed during it, so an old event would
            # otherwise keep its original flag forever.
            changed = db.sync_still_following(current_following_pks, complete=following_short_of is None)
            if changed:
                logger.info("[Scan %d] Refreshed still_following on %d event(s)", scan_id, changed)

            # Close departures for anyone who is back. Whoever was in the previous
            # snapshot had come back by then, even if they are leaving again now:
            # nobody ever has two open departures.
            returned = db.sync_returned(current_follower_pks | previous_follower_pks)
            if returned:
                logger.info("[Scan %d] Closed %d departure event(s): back in the list", scan_id, returned)

            # People rename themselves: show every recorded person under the
            # name they have now, wherever the new lists show them.
            renamed = db.sync_usernames()
            if renamed:
                logger.info("[Scan %d] Updated names on %d event(s)", scan_id, renamed)

            for user, event_type, status in departures:
                pk = user.get("pk") or user.get("user_pk")
                still_following = pk in current_following_pks or (
                    following_short_of is not None and pk in previous_following_pks
                )
                db.save_event(
                    user_pk=pk,
                    username=user["username"],
                    full_name=user.get("full_name", ""),
                    profile_pic_url=user.get("profile_pic_url"),
                    event_type=event_type,
                    still_following=still_following,
                    details={"status_check": status},
                )
                events_created += 1
                logger.info(
                    "[Scan %d] [%s] @%s | still_following=%s",
                    scan_id, event_type.upper(), user["username"], still_following
                )

            for pk in new_pks:
                user = current_follower_map[pk]
                db.save_event(
                    user_pk=pk,
                    username=user["username"],
                    full_name=user.get("full_name", ""),
                    profile_pic_url=user.get("profile_pic_url"),
                    event_type="new_follower",
                    still_following=pk in current_following_pks,
                )
                events_created += 1

            # Dates first, then pruning: an event's window is found in the old
            # snapshots, and once it is stored on the event they can go.
            db.record_window_starts()
            pruned = db.prune_snapshots(SNAPSHOTS_TO_KEEP)
            if pruned:
                logger.info("[Scan %d] Deleted %d old snapshot(s)", scan_id, pruned)

            # ── 6. Complete scan ───────────────────────────────────────────────
            # Count what was recorded, not everyone the listing missed: the two
            # differ whenever a check cleared someone or could not answer, and the
            # history table is read as fact.
            unconfirmed = len(still_here)
            unverified = len(undecided)
            lost_recorded = len(departures)
            db.complete_scan(scan_id, len(new_pks), lost_recorded)

        message = summary(lost_recorded, len(new_pks))
        if unannounced:
            message += (
                f" {unannounced} kişi listeye girdi ama önceki liste eksik geldiği için "
                f"yeni takipçi sayılmadı."
            )
        if returned:
            message += f" {returned} kişi geri döndüğü için kaydı kapatıldı."
        if unconfirmed:
            message += (
                f" {unconfirmed} kişi listede görünmedi ama Instagram hâlâ takip "
                f"ettiklerini söyledi; kayıt açılmadı."
            )
        if unverified:
            message += (
                f" {unverified} kişi doğrulanamadı; sonraki taramada yeniden "
                f"denetlenecek."
            )
        if deferred:
            message += (
                f" {len(deferred)} kişi bu taramada sorgulanmadı (tarama başına en "
                f"çok {MAX_PERSON_CHECKS_PER_SCAN} kişi); sonraki taramalarda "
                f"denetlenecek."
            )
        if following_short_of is not None:
            message += (
                f" Takip ettiklerinin listesi eksik geldi ({len(current_following)} kişi; "
                f"profil {following_short_of} gösteriyor): önceki liste ve “Hâlâ takip "
                f"ediyorsun” işaretleri olduğu gibi bırakıldı."
            )

        return {
            "scan_id": scan_id,
            "status": "completed",
            "new_followers": len(new_pks),
            "lost_followers": lost_recorded,
            "missing_but_following": unconfirmed,
            "unverified": unverified,
            "deferred": len(deferred),
            "returned": returned,
            "events_created": events_created,
            "message": message,
        }

    except Exception as e:
        reason = ig.describe(e)
        logger.error("[Scan %d] Error: %s", scan_id, e, exc_info=reason is None)
        # Without a connection nothing was asked of Instagram, so the next scan
        # need not keep its distance from this one.
        offline = isinstance(e, ClientConnectionError) and not reached_instagram
        db.fail_scan(scan_id, reason or str(e), status="offline" if offline else "failed")
        if isinstance(e, LoginRequired):
            # The token is dead: every later request would fail the same way.
            # Sign out locally (the device is kept) so the interface asks for a
            # login instead of offering scans that cannot work. Only now that the
            # failure is recorded: this leaves the account's own database.
            ig.invalidate_session()
        if reason:
            raise ig.InstagramError(reason) from e
        raise

    except BaseException:
        # Ctrl+C in the CLI (KeyboardInterrupt) or the process being told to
        # exit: not an error, but the scan is over and must not stay "running".
        db.fail_scan(scan_id, "Tarama yarıda kesildi.")
        raise
